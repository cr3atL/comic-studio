"""Capture the same copied project with either source tree. Run on a Windows desktop."""
import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--extended", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(args.source.resolve()))
    from PyQt6.QtCore import QPoint, Qt, QUrl
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication
    import config

    # Keep every write, including the receiving storyboard and browser profile, in a copy.
    test_directory = tempfile.TemporaryDirectory(prefix="comic-browser-", ignore_cleanup_errors=True)
    scratch = Path(test_directory.name) / "测试数据"
    project = scratch / "projects" / args.project.name
    shutil.copytree(args.project, project)
    config.SETTINGS_FILE = str(scratch / "settings.json")
    config.DEFAULT_SETTINGS.update(data_dir=str(scratch), jianying_drafts_dir=str(scratch / "草稿"))
    from desktop import main_app
    from desktop.browser_pane import BrowserPane
    from unittest.mock import patch

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    book = json.loads((project / "project.json").read_text(encoding="utf-8"))
    images = [row["image_rel"] for row in book["panels"] if row.get("image_rel")][:3]
    html = project / "样本.html"
    html.write_text('<!doctype html><meta charset="utf-8"><title>采集样本</title>'
                    '<style>*{margin:0}body{background:white}img{display:block;width:440px;margin:0 auto 20px}</style>'
                    + ''.join(f'<img src="{p}">' for p in images), encoding="utf-8")
    local_url = QUrl.fromLocalFile(str(html)).toString()
    original = BrowserPane.add_web_tab

    def local_home(pane, url=None, *a, **kw):
        return original(pane, local_url if url and url.startswith("https://www.kuaikanmanhua.com") else url, *a, **kw)

    started = {}
    def sized_window(window):
        started.update(app=QApplication.instance(), window=window)
        window.resize(1520, 900)
        window.show()

    with patch.object(BrowserPane, "add_web_tab", local_home):
        # Execute the real application entry, including its global stylesheet.
        # QTest drives Qt's event loop explicitly for each check below.
        with patch.object(main_app.ComicStudioMainWindow, "showMaximized", sized_window), \
                patch.object(QApplication, "exec", lambda self: 0):
            assert main_app.main() == 0
        window, app = started["window"], started["app"]
        window._enter_project(book["id"])
        pane = window.browser_pane
        view = pane.tabs.currentWidget()
        pane.open_url_in_current_or_new(local_url)

        def wait_for(test, timeout=15):
            end = time.monotonic() + timeout
            while not test() and time.monotonic() < end:
                QTest.qWait(20)
            if not test():
                raise RuntimeError("Browser probe timed out")

        def evaluate(script):
            result = []
            view.page().runJavaScript(script, result.append)
            wait_for(lambda: bool(result))
            return result[0]

        wait_for(lambda: evaluate("Array.from(document.images).filter(i=>i.complete&&i.naturalWidth).length") == len(images))
        QTest.qWait(400)
        assert window.grab().save(str(output / "workbench.png"))
        assert view.grab().save(str(output / "viewport.png"))
        captures = []
        pane.screenshot_captured.connect(captures.append)
        view.setFocus()
        QTest.mouseClick(pane.btn_snip, Qt.MouseButton.LeftButton)
        wait_for(pane.snip_overlay.isVisible)
        point = view.mapTo(pane.tabs, QPoint(150, 100))
        QTest.mousePress(pane.snip_overlay, Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseMove(pane.snip_overlay, point + QPoint(222, 176))
        QTest.mouseRelease(pane.snip_overlay, Qt.MouseButton.LeftButton, pos=point + QPoint(222, 176))
        wait_for(lambda: bool(captures))
        assert captures[0].save(str(output / "f2.png"))
        from PIL import Image, ImageChops, ImageStat
        dpr = view.devicePixelRatioF()
        with Image.open(output / "viewport.png") as viewport, Image.open(output / "f2.png") as capture:
            x, y = int(150*dpr), int(100*dpr)
            expected = viewport.convert("RGB").crop((x, y, x+capture.width, y+capture.height))
            diff = ImageChops.difference(capture.convert("RGB"), expected)
            sample_error = round(sum(ImageStat.Stat(diff).mean)/3, 3)
            if type(view).__name__ == "ChromeView":
                assert sample_error == 0, f"框选结果与 Chrome 原始视口的像素不同：{sample_error}"
        receiver = window.storyboard_pane.project["panels"][0]
        assert (project / receiver["image_rel"]).name.startswith("cap_")
        report = {"project": book["id"], "window": [window.width(), window.height()],
                  "splitter": window.splitter.sizes(), "viewport": [view.width(), view.height()],
                  "renderer": evaluate("navigator.userAgent"), "view_class": type(view).__name__,
                  "dpr": view.devicePixelRatioF(), "f2_pixels": [captures[0].width(), captures[0].height()],
                  "f2_viewport_mean_difference": sample_error, "received": Path(receiver["image_rel"]).name}
        if args.extended:
            from browser_interaction_probe import exercise
            exercise(window, view, evaluate, wait_for, report, output, captures, project, images)
        (output / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=True))
        if hasattr(pane, "close_workspace"):
            pane.close_workspace()
        window.hide()
        app.processEvents()
    test_directory.cleanup()


if __name__ == "__main__":
    main()
