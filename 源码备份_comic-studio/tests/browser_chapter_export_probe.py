"""Exercise the V10.4 chapter controls with a loopback site and fixed OCR/model results."""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from threading import Event, Thread
import time
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def make_site(site):
    for name, count in (("short", 7), ("long", 65)):
        for i in range(count):
            image = Image.new("RGB", (400, 360), (30 + i, 100, 150))
            draw = ImageDraw.Draw(image)
            for x in range(25, 390, 25):
                draw.line((x, 20, 400 - x, 350), fill="black", width=3)
            y = 270 if i == 0 else 30 if i == 1 else 120
            draw.rectangle((52, y, 270, y + 56), fill="white")
            draw.text((70, y + 12), f"Comic panel {i}", fill="black")
            image.save(site / f"{name}-{i}.png")
        html = """<!doctype html><meta charset=utf-8>
        <style>*{margin:0}img{display:block;margin:auto;width:400px;height:%dpx}</style>
        <title>%s</title>""" % (360 if name == "short" else 530, name)
        tags = []
        for i in range(count):
            url = f"{name}-{i}.png"
            src = f'src="{url}"' if i < 2 else f'data-source="{url}"'
            margin = 'style="margin-top:-120px"' if name == "short" and i == 1 else ""
            tags.append(f"<img {src} {margin}>")
        html += "".join(tags) + """
        <script>
        const io=new IntersectionObserver(entries=>{
          for (const item of entries) {
            if (!item.isIntersecting) continue;
            const img=item.target;
            io.unobserve(img);
            setTimeout(()=>{img.src=img.dataset.source},img===document.images[document.images.length-1]?460:40);
          }
        });
        document.querySelectorAll('img[data-source]').forEach(img=>io.observe(img));
        </script>"""
        (site / f"{name}.html").write_text(html, encoding="utf-8")


def exercise(args, root, site, base):
    from PyQt6.QtCore import QUrl, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QMessageBox
    import config
    from comicstudio_version import APP_VERSION
    from desktop import browser_pane
    from desktop.main_app import ComicStudioMainWindow

    os.environ.pop("COMICSTUDIO_BROWSER", None)
    if args.qt:
        os.environ["COMICSTUDIO_BROWSER"] = "qt"
    for episode in ("clip_a", "clip_b"):
        project = root / "projects" / episode
        shutil.copytree(args.project, project)
        path = project / "project.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "id": episode, "name": episode}, ensure_ascii=False), encoding="utf-8")
    config.SETTINGS_FILE = str(root / "settings.json")
    config.DEFAULT_SETTINGS.update(data_dir=str(root), jianying_drafts_dir=str(root / "草稿"))
    browser_pane.DEFAULT_PAGE = "about:blank"

    app = QApplication([sys.executable])
    app.setApplicationVersion(APP_VERSION)
    win = ComicStudioMainWindow()
    win.resize(1520, 900)
    win.show()
    win.activateWindow()
    output = root / "漫画导出"
    choices, dialogs, clipboard = [], [], []
    translations = []
    gate, unblock = Event(), Event()
    block = {"failure": None}

    class OCR:
        def is_ready(self):
            return True

        def scan_image_bubbles(self, image, **kwargs):
            i = image.convert("RGB").getpixel((0, 0))[0] - 30
            y = 270 if i == 0 else 30 if i == 1 else 120
            return {"bubbles": [{"x1": 52, "y1": y, "x2": 270, "y2": y + 56, "type": "speech",
                                 "src": "Please wait here" if i < 2 else f"This is chapter panel {i}"}]}

    class Clipboard:
        def setText(self, value):
            clipboard.append(value)

    def fixed_translation(texts, *_):
        translations.extend(texts)
        if block["failure"] is not None:
            gate.set()
            if not unblock.wait(12):
                raise AssertionError("test did not release model")
            if block["failure"]:
                raise ValueError("late stale test failure")
        return ["请在这里等我" if text == "Please wait here" else f"这是画格{text.split()[-1]}" for text in texts]

    def fixed_vision(image, *_args, **_kwargs):
        boxes = OCR().scan_image_bubbles(image)["bubbles"]
        return {"bubbles": [
            {**b, "left": b["x1"] / image.width * 1000, "right": b["x2"] / image.width * 1000,
             "top": b["y1"] / image.height * 1000, "bottom": b["y2"] / image.height * 1000,
             "zh": fixed_translation([b["src"]])[0]}
            for b in boxes
        ]}

    def message(box):
        dialogs.append((box.windowTitle(), box.text()))
        selected = choices.pop(0) if choices else "确定"
        button = next((b for b in box.buttons() if b.text() == selected), None)
        if button is None:
            raise AssertionError(f"unexpected dialog {box.windowTitle()}: {box.text()}, looking for {selected}")
        button.click()
        return 0

    def warning(_parent, title, text):
        dialogs.append((title, text))
        return QMessageBox.StandardButton.Ok

    def wait(predicate, label, timeout=40):
        until = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= until:
                raise AssertionError(f"{label}: {dialogs[-3:]} / {win.statusBar().currentMessage()}")
            QTest.qWait(20)

    def js(view, code):
        result = []
        view.page().runJavaScript(code, result.append)
        wait(lambda: result, "page script")
        return result[0]

    def open_episode(episode):
        win.lobby_pane.open_project_requested.emit(episode)
        wait(lambda: win.workspace and win.workspace.pid == episode, "open project")
        pane = win.browser_pane
        pane._export_dir = str(output)
        pane._kanfan_cfg.update(kind="local_fast", model="fixed-probe")
        assert bool(pane.chrome) is not args.qt
        return pane

    def load(view, name):
        view.setUrl(QUrl(f"{base}/{name}.html"))
        wait(lambda: view._workspace_loaded and js(view, "document.title") == name, "chapter load")

    def saved(pane, previous):
        wait(lambda: len(clipboard) > previous or not pane.has_running_task(), "chapter export")
        assert len(clipboard) == previous + 1, dialogs[-3:]
        wait(lambda: not pane.has_running_task(), "chapter worker shutdown")
        path = Path(clipboard[-1])
        return path, json.loads((path / "info.json").read_text(encoding="utf-8"))

    def f6(pane):
        view = pane.tabs.currentWidget()
        win.activateWindow()
        view.setFocus()
        wait(win.isActiveWindow, "F6 window activation")
        QTest.keyClick(view, Qt.Key.Key_F6)
        assert pane.has_running_task(), (
            "F6 did not start the real chapter action", win.statusBar().currentMessage(),
            view._workspace_loaded, win.isActiveWindow(), win.workspace.leaving, win.stack.isEnabled())

    report = {}
    with (
        patch("engines.local_ocr.get_local_ocr", return_value=OCR()),
        patch("engines.manhwa_translator.translate_texts_batch_fast", fixed_translation),
        patch.object(QMessageBox, "exec", message),
        patch.object(QMessageBox, "warning", warning),
        patch.object(QApplication, "clipboard", return_value=Clipboard()),
    ):
        try:
            pane = open_episode("clip_a")
            view = pane.tabs.currentWidget()
            load(view, "short")
            assert js(view, "document.images[6].naturalWidth") == 0
            QTest.mouseClick(pane.btn_kanfan_export_ai, Qt.MouseButton.LeftButton)
            package, info = saved(pane, 0)
            assert info["raw_count"] == info["translated_count"] == 7
            assert info["sheet_count"] and info["bubble_count"] == 6
            assert js(view, "document.querySelectorAll('.__mc_kf_b').length") == 6
            assert sorted(p.name for p in package.iterdir()) == [
                "01_原图", "02_译文版图", "03_AI读图页", "04_整话台词译文.txt", "info.json"]
            text = (package / info["transcript_txt"]).read_text(encoding="utf-8")
            assert text.count("请在这里等我") == 1 and "这是画格6" in text
            for i in range(7):
                with (
                    Image.open(site / f"short-{i}.png") as src,
                    Image.open(package / info["raw_dir"] / f"{i + 1:03d}.png") as original,
                    Image.open(package / info["translated_dir"] / f"{i + 1:03d}.png") as translated,
                ):
                    assert ImageChops.difference(src, original.convert("RGB")).getbbox() is None
                    assert ImageChops.difference(src, translated.convert("RGB")).getbbox()
            report["ai_export"] = {"inputs": 7, "burned_images": 7, "sheets": info["sheet_count"],
                                   "transcript_lines": 6, "overlap_transcript_occurrences": 1}

            call_count = len(translations)
            QTest.mouseClick(pane.btn_kanfan_export_ai, Qt.MouseButton.LeftButton)
            saved(pane, 1)
            assert len(translations) == call_count
            choices.append("原图与译文")
            f6(pane)
            _, info = saved(pane, 2)
            assert info["mode"] == "translated_ai" and len(translations) == call_count
            choices.append("仅原图")
            f6(pane)
            _, info = saved(pane, 3)
            assert info["mode"] in ("chrome_images", "complete_html") and info["raw_count"] == 7
            report["cached_choices"] = ["translated_ai", info["mode"]]

            load(view, "long")
            assert pane._cached_translation(view) is None
            js(view, "scrollTo(0,318)")
            assert js(view, "document.images[64].naturalWidth") == 0
            f6(pane)
            package, info = saved(pane, 4)
            assert info["mode"] in ("chrome_images", "complete_html") and info["raw_count"] == 65
            assert js(view, "scrollY") == 318
            if not args.qt:
                originals = sorted((package / info["raw_dir"]).glob("*.png"))
                assert all(p.read_bytes() == (site / f"long-{i}.png").read_bytes() for i, p in enumerate(originals))
                assert len(originals) == 65
            report["long_f6"] = {"originals": 65, "mode": info["mode"], "restored_y": 318}

            load(view, "short")
            before = len(dialogs), len(clipboard)
            f6(pane)
            assert pane._chapter_preload is not None
            QTest.keyClick(view, Qt.Key.Key_Escape)
            assert not pane.has_running_task()
            for fail in (False, True):
                block["failure"] = fail
                gate.clear()
                unblock.clear()
                QTest.mouseClick(pane.btn_kanfan_export_ai, Qt.MouseButton.LeftButton)
                wait(gate.is_set, "model reached")
                win.storyboard_pane.return_to_lobby.emit()
                assert win.workspace.pid == "clip_a", "running translation should block leave"
                next_view = pane.add_web_tab("about:blank")
                unblock.set()
                wait(lambda: not pane.has_running_task(), "cancelled worker drains")
                QTest.qWait(100)
                assert len(dialogs) == before[0] and len(clipboard) == before[1]
                assert pane._cached_translation(next_view) is None
                pane.tabs.setCurrentWidget(view)
                assert pane._cached_translation(view) is None
            block["failure"] = None
            assert not choices
            win.storyboard_pane.return_to_lobby.emit()
            wait(lambda: win.workspace is None, "return to lobby")
            pane = open_episode("clip_b")
            view = pane.tabs.currentWidget()
            load(view, "short")
            assert pane._cached_translation(view) is None
            before = len(clipboard)
            f6(pane)
            _, info = saved(pane, before)
            assert info["mode"] in ("chrome_images", "complete_html"), "separate episode inherited translation"
            assert len(dialogs) == before + 3  # two choice dialogs in the first episode
            report["isolation"] = {"escape_aborted_preload": True, "stale_success_ignored": True,
                                   "stale_failure_ignored": True, "lobby_and_other_episode": True}
            pane._kanfan_cfg["kind"] = "ollama"
            with patch.object(browser_pane, "translate_manhwa_image", fixed_vision):
                QTest.mouseClick(pane.btn_kanfan_chapter, Qt.MouseButton.LeftButton)
                wait(lambda: not pane.has_running_task(), "regular chapter translation")
            cache = pane._cached_translation(view)
            assert cache and cache["entries"][1]["y"] == 240
            assert "bubble_id" not in cache["entries"][0]["bubbles"][0]
            choices.append("原图与译文")
            before = len(clipboard)
            f6(pane)
            package, info = saved(pane, before)
            transcript = (package / info["transcript_txt"]).read_text(encoding="utf-8")
            assert transcript.count("请在这里等我") == 1 and info["bubble_count"] == 6
            report["vision_overlap_transcript_occurrences"] = 1

            from engines import chapter_exporter
            real_export = chapter_exporter.export_translated_chapter_for_ai
            finished = []
            gate.clear()
            unblock.clear()

            def held_export(*a, **kw):
                gate.set()
                assert unblock.wait(12), "test did not release export"
                result = real_export(*a, **kw)
                finished.append(result)
                return result

            with patch.object(chapter_exporter, "export_translated_chapter_for_ai", held_export):
                before = len(dialogs), len(clipboard)
                QTest.mouseClick(pane.btn_kanfan_export_ai, Qt.MouseButton.LeftButton)
                wait(gate.is_set, "translated export reached")
                pane.add_web_tab("about:blank")
                unblock.set()
                wait(lambda: not pane.has_running_task(), "translated export after switch")
                assert len(dialogs) == before[0] and len(clipboard) == before[1]
                assert finished and Path(finished[0]["chapter_dir"]).is_dir()
                report["isolation"]["stale_export_popup_and_clipboard_ignored"] = True
            win.storyboard_pane.project_switch_requested.emit("clip_a")
            wait(lambda: win.workspace and win.workspace.pid == "clip_a", "switch episode in workbench")
            pane = win.browser_pane
            pane._export_dir = str(output)
            view = pane.tabs.currentWidget()
            wait(lambda: view._workspace_loaded and not view._restore_pending, "restored chapter")
            assert js(view, "document.title") == "short" and pane._cached_translation(view) is None
            report["isolation"]["direct_episode_switch"] = True
            before = len(clipboard)
            pane.start_save_chapter(force_mode="scroll")
            package, info = saved(pane, before)
            assert info["mode"] == "scroll_capture" and info["sheet_count"] > 0
            assert (package / "整话长图.jpg").is_file()
            report["scroll_frame_export"] = info["scroll_capture"]
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False))
        finally:
            unblock.set()
            if win.workspace:
                win.browser_pane.cancel_active_capture_if_any()
                wait(lambda: not win.browser_pane.has_running_task(), "clean up")
                win._dispose_workspace()
            win.hide()
            app.processEvents()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--qt", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="comic-chapter-probe-", ignore_cleanup_errors=True) as temp:
        site = Path(temp) / "章节"
        site.mkdir()
        make_site(site)

        class Handler(SimpleHTTPRequestHandler):
            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(site))) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                exercise(args, Path(temp) / "工程", site, f"http://127.0.0.1:{server.server_port}")
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
