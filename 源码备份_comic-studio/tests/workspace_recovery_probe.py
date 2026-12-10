"""Windows integration check using copied episode data and a loopback comic site.

python tests/workspace_recovery_probe.py --project ../data/projects/proj_slfs_ch01 --browser chrome
"""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
IDS = ("proj_probe_a", "proj_probe_b")


class Reader(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def probe(args):
    from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
    from PyQt6.QtGui import QFont, QWheelEvent
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QFileDialog
    from unittest.mock import patch
    import config

    root = args.root / "测试数据"
    config.SETTINGS_FILE = str(root / "settings.json")
    config.DEFAULT_SETTINGS.update(data_dir=str(root), jianying_drafts_dir=str(root / "草稿"))
    from desktop import browser_pane
    from desktop.main_app import ComicStudioMainWindow
    from comicstudio_version import APP_VERSION

    app = QApplication([sys.executable])
    app.setFont(QFont("Microsoft YaHei", 9))
    app.setApplicationVersion(APP_VERSION)
    app.setQuitOnLastWindowClosed(False)
    browser_pane.DEFAULT_PAGE = "about:blank"
    win = ComicStudioMainWindow()
    ready = []
    win.startup_ready.connect(lambda: ready.append(True))
    win.resize(1520, 900)
    win.show()

    def wait(predicate, what, timeout=12):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                raise AssertionError(f"{args.phase} timed out: {what}")
            QTest.qWait(20)

    wait(lambda: ready, "startup self-check")
    assert win.stack.currentWidget() is win.lobby_pane

    def opened(i):
        print(f"  {args.phase}: opening {IDS[i]}", flush=True)
        win.lobby_pane.open_project_requested.emit(IDS[i])
        wait(lambda: win.workspace and win.workspace.pid == IDS[i], "open episode")
        assert bool(win.browser_pane.chrome) == (args.browser == "chrome"), "unexpected renderer"
        return win.browser_pane, win.storyboard_pane

    def script(view, js):
        result = []
        view.page().runJavaScript(js, result.append)
        wait(lambda: result, "page script")
        return result[0]

    def leave(close=False):
        if close:
            win.close()
        else:
            win.storyboard_pane.return_to_lobby.emit()
        wait(lambda: win.workspace is None, "save to lobby")
        assert win.isVisible() and win.stack.currentWidget() is win.lobby_pane

    def file(i, name="workspace.json"):
        return root / "projects" / IDS[i] / name

    def read(i):
        return json.loads(file(i).read_text(encoding="utf-8"))

    def positions(i):
        current = read(i)["browser"]
        return {r["kind"]: r for r in current["tabs"] if r.get("kind") == "local" or r.get("url") == args.url}

    def reader_tabs(pane, i):
        return pane.tabs.widget(2 if i else 0), pane.tabs.widget(1)

    def see_web(view, i):
        wait(lambda: getattr(view, "_workspace_loaded", False), "reader loaded")
        wait(lambda: not view._restore_pending, "anchor restored")
        assert abs(view.zoomFactor() - (1 + .25*i)) < .01
        assert script(view, "localStorage.getItem('episode')") == IDS[i]
        offset = script(view, f"-document.images[{i+1}].getBoundingClientRect().top")
        assert abs(offset - (31+i*19)) <= 2, (i, offset)

    def verify(i):
        pane, board = opened(i)
        expected = json.loads((args.root / f"expected{i}").read_text(encoding="utf-8"))
        assert board.workspace_position() == expected, (board.workspace_position(), expected)
        assert pane.tabs.count() == 2+i and pane.tabs.currentIndex() == i
        if i:
            assert pane.tabs.widget(0).url().toString() == args.url + "?appendix"
        web, local = reader_tabs(pane, i)
        pane.tabs.setCurrentWidget(web)
        see_web(web, i)
        pane.tabs.setCurrentIndex(1)
        QTest.qWait(80)
        rec = local.snapshot_position(pane.project_dir)
        assert (rec["index"], rec["offset"], rec["zoom"]) == (i+1, 27+i, 1.0+i*.2), rec
        assert all("relative" in entry for entry in rec["images"])
        pane.tabs.setCurrentIndex(i)
        return web, local

    if args.phase == "seed":
        for i in (0, 1):
            pane, board = opened(i)
            assert pane.tabs.count() == 1 and board.selected_panel_id == board.project["panels"][0]["id"]
            web = pane.tabs.currentWidget()
            pane.open_url_in_current_or_new(args.url)
            wait(lambda: script(web, "document.images.length === 6 && Array.from(document.images).every(i=>i.complete && i.naturalWidth)"), "six web images")
            print(f"  {args.phase}: reading site in {type(web).__name__}", flush=True)
            web.setZoomFactor(1 + .25*i)
            QTest.qWait(100)
            assert script(web, "localStorage.getItem('episode')") is None
            script(web, f"localStorage.setItem('episode','{IDS[i]}'); scrollTo(0,document.images[{i+1}].offsetTop+{31+i*19});")
            files = sorted(file(i, "阅读图").glob("*.png"))
            with patch.object(QFileDialog, "getOpenFileNames", return_value=([str(p) for p in files], "")):
                pane.open_local_comic_tab()
            local = pane.tabs.currentWidget()
            local.set_zoom(1 + i*.2)
            QTest.qWait(120)
            local.verticalScrollBar().setValue(local.labels[i+1].y() + 27+i)
            if i:
                appendix = pane.add_web_tab(args.url + "?appendix")
                wait(lambda: appendix._workspace_loaded, "second episode appendix")
                pane.tabs.tabBar().moveTab(2, 0)
                pane.tabs.tabBar().moveTab(1, 2)
            pane.tabs.setCurrentIndex(i)
            pid = board.project["panels"][11-i]["id"]
            row = board.row_widgets[pid]
            row.txt_script.setFocus()
            board._select_row(pid)
            cursor = row.txt_script.textCursor()
            cursor.setPosition(4+i)
            row.txt_script.setTextCursor(cursor)
            top = board.row_widgets[board.project["panels"][3+i]["id"]]
            board.scroll.verticalScrollBar().setValue(top.y()+19+i)
            (args.root / f"expected{i}").write_text(json.dumps(board.workspace_position()), encoding="utf-8")
            print(f"  {args.phase}: saving {IDS[i]}", flush=True)
            leave(close=bool(i))
            assert positions(i)["web"]["position"]["index"] == i+1, positions(i)
            assert positions(i)["local"]["index"] == i+1 and positions(i)["local"]["offset"] == 27+i, positions(i)
        for i in (0, 1):
            verify(i)
            leave()
    elif args.phase == "cold":
        from engines.project_store import rename_series
        rename_series(root / "projects", IDS, "副本", "改名后的副本")
        verify(0)
        leave()
        verify(1)
        callbacks = []
        def handoff(message):
            callbacks.append(message or "handoff")
            win._quit_for_install()
        win._save_for_install(handoff)
        wait(lambda: not win.isVisible(), "update handoff and exit")
        assert callbacks == ["handoff"], callbacks
    elif args.phase == "offline":
        for i in (0, 1):
            original = positions(i)
            missing = file(i, "阅读图") / f"{i+1}.png"
            moved = missing.with_suffix(".hidden")
            missing.rename(moved)
            try:
                pane, _ = opened(i)
                web, local = reader_tabs(pane, i)
                pane.tabs.setCurrentWidget(web)
                QTest.qWait(1300)
                assert not web._workspace_loaded and local.pixmaps[i+1].isNull()
                pane.tabs.setCurrentIndex(i)
                leave()
                retained = positions(i)
                assert retained["web"]["position"] == original["web"]["position"]
                assert retained["local"]["index"] == i+1 and retained["local"]["offset"] == 27+i
            finally:
                moved.rename(missing)
    elif args.phase in ("retry", "early"):
        if args.phase == "early":
            pane, _ = opened(1)
            web, _ = reader_tabs(pane, 1)
            pane.tabs.setCurrentWidget(web)
            wait(lambda: script(web, "document.images.length >= 5 && document.images[0].naturalWidth > 0"), "partial page")
            assert not web._workspace_loaded
        else:
            verify(1)
            leave()
            pane, _ = opened(0)
            web = pane.tabs.widget(0)
            wait(lambda: script(web, "!!window.__comicReadRestore"), "delayed restore armed")
        before = script(web, "window.scrollY")
        point = QPoint(160, 180)
        event = QWheelEvent(QPointF(web.mapTo(win, point)), QPointF(web.mapToGlobal(point)),
                            QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        app.sendEvent(win.windowHandle(), event)
        QTest.qWait(450)
        y = script(web, "window.scrollY")
        assert y > before
        wait(lambda: web._workspace_loaded and not web._restore_pending, "manual scroll takeover")
        observed = script(web, "window.scrollY")
        assert abs(observed - y) <= 2, (args.phase, "manual", y, "after restore", observed)
        if args.phase == "early":
            leave()
            win.close()
            print(f"{args.browser} {args.phase}: PASS", flush=True)
            return
        # Switch while an old page still has an outstanding navigation.
        pane.open_url_in_current_or_new(args.url + "?delayed")
        opened(1)
        QTest.qWait(1800)
        web, _ = reader_tabs(win.browser_pane, 1)
        win.browser_pane.tabs.setCurrentWidget(web)
        see_web(web, 1)
        leave()
    elif args.phase == "changed":
        pane, _ = opened(1)
        web, _ = reader_tabs(pane, 1)
        pane.tabs.setCurrentWidget(web)
        wait(lambda: web._workspace_loaded and not web._restore_pending, "changed chapter fallback")
        replacement = script(web, "document.images[2].getAttribute('src')")
        offset = script(web, "-document.images[2].getBoundingClientRect().top")
        assert replacement == "3.png" and abs(offset-50) <= 2, (replacement, offset)
        leave()
    win.close()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    print(f"{args.browser} {args.phase}: PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--browser", choices=("qt", "chrome"), default="chrome")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--url")
    parser.add_argument("--phase")
    args = parser.parse_args()
    if args.phase:
        probe(args)
        return
    if not args.project:
        parser.error("--project is required")
    from PIL import Image

    with tempfile.TemporaryDirectory(prefix="工作区实测-") as tmp:
        root = Path(tmp)
        site = root / "阅读页"
        site.mkdir()
        for i, pid in enumerate(IDS):
            folder = root / "测试数据" / "projects" / pid
            shutil.copytree(args.project, folder)
            path = folder / "project.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc.update(id=pid, name=f"副本 - 第{i+1}集", series="副本")
            path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            photos = [folder / p["image_rel"] for p in doc["panels"] if p.get("image_rel")]
            (folder / "阅读图").mkdir()
            for n, photo in enumerate(photos[:6]):
                with Image.open(photo) as im:
                    sample = im.convert("RGB").resize((350, 760))
                    sample.save(folder / "阅读图" / f"{n}.png")
                    if not i:
                        sample.save(site / f"{n}.png")
        html = "<style>*{margin:0}img{display:block;width:320px;height:740px;margin:auto}</style>"
        (site / "index.html").write_text(html + "".join(f'<img src="{i}.png">' for i in range(6)))

        class Handler(Reader):
            def do_GET(self):
                if self.path.endswith(("?delayed", "?slow")):
                    time.sleep(2)
                try:
                    super().do_GET()
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    if not self.path.endswith(("?delayed", "?slow")):
                        raise

        handler = partial(Handler, directory=str(site))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for phase in ("seed", "cold", "offline", "retry", "changed", "early"):
                if phase == "offline":
                    server.shutdown()
                    server.server_close()
                elif phase == "retry":
                    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                elif phase == "changed":
                    (site / "index.html").write_text(html + '<header style="height:120px"></header>' +
                        "".join(f'<img src="{i}.png">' for i in (0, 1, 3, 4, 5)))
                elif phase == "early":
                    with (site / "index.html").open("a") as page:
                        page.write('<img style="display:none" src="0.png?slow">')
                env = {**os.environ, "COMICSTUDIO_BROWSER": args.browser, "PYTHONIOENCODING": "utf-8"}
                # Exercise real Chromium processes across cold starts.
                subprocess.run([sys.executable, "-X", "faulthandler", str(Path(__file__).resolve()), "--root", str(root),
                                "--browser", args.browser, "--phase", phase, "--url",
                                f"http://127.0.0.1:{port}/index.html"], env=env, check=True, timeout=100)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
