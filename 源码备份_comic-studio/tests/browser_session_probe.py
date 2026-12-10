"""Real isolated browser lifetimes and an optional public-site smoke check."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtCore import QUrl
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton
from desktop.browser_pane import BrowserPane
from desktop.chrome_pipe import installed_chrome


def window_for_process(pid, title):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    windows = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def check(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buffer, len(buffer))
            if title in buffer.value:
                windows.append(hwnd)
        return True
    user32.EnumWindows(check, 0)
    return windows[0] if windows else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--sites", action="store_true")
    parser.add_argument("--windows-ime", action="store_true")
    parser.add_argument("--external-chrome", action="store_true",
                        help="Start a separate windowed Chrome with a temporary personal profile")
    parser.add_argument("--ime-engine", choices=("chrome", "qt"), default="chrome")
    parser.add_argument("--llama-server", type=Path)
    parser.add_argument("--model", type=Path)
    args = parser.parse_args()
    app = QApplication([sys.executable])
    test_dir = tempfile.TemporaryDirectory(prefix="comic-profile-probe-", ignore_cleanup_errors=True)
    root = Path(test_dir.name) / "中文数据"
    root.mkdir()
    page = root / "独立漫画.html"
    page.write_text("<!doctype html><title>隔离验证</title><body style='height:5000px'>漫画", encoding="utf-8")
    url = QUrl.fromLocalFile(str(page))
    panes = []
    report = {}

    def wait(test, timeout=6):
        start = time.monotonic()
        while time.monotonic()-start < timeout:
            if test():
                return
            QTest.qWait(20)
        raise AssertionError("等待浏览器响应超时")

    def pane(pid):
        instance = BrowserPane(root / "browser_profiles" / pid, import_batch=lambda images: False,
                               data_dir=root, project_id=pid)
        panes.append(instance)
        instance.resize(760, 650)
        instance.show()
        events = []
        def trace(msg):
            method = msg.get("method", "")
            if method.startswith("Page.") and method != "Page.screencastFrame":
                events.append(method)
        if instance.chrome:
            instance.chrome.message.connect(trace)
        instance.restore_workspace({"tabs": [{"kind": "web", "url": url.toString()}]})
        try:
            wait(lambda: instance.tabs.currentWidget()._workspace_loaded, timeout=15)
        except AssertionError:
            view = instance.tabs.currentWidget()
            print("load state", type(view).__name__, view.url().toString(), js(view, "[location.href,document.readyState,document.title]"),
                  getattr(view,"_load_complete",None), getattr(view,"_failed", None), events)
            raise
        return instance

    def js(view, expr):
        got = []
        view.page().runJavaScript(expr, got.append)
        wait(lambda: bool(got))
        return got[0]

    def close(instance):
        instance.close_workspace()
        instance.hide()
        panes.remove(instance)
        instance.deleteLater()
        app.processEvents()

    os.environ["COMICSTUDIO_BROWSER"] = "chrome"
    external = None
    external_title = "独立浏览器验收"
    try:
        if args.external_chrome:
            standalone = root / "外部窗口.html"
            standalone.write_text(f"<!doctype html><meta charset=utf-8><title>{external_title}</title>", encoding="utf-8")
            external = subprocess.Popen([str(installed_chrome()), f"--user-data-dir={root / '独立普通配置'}",
                                         "--no-first-run", "--no-default-browser-check", "--disable-background-mode",
                                         "--disable-background-networking", standalone.as_uri()])
            wait(lambda: window_for_process(external.pid, external_title), timeout=20)
        a, b = pane("episode_A"), pane("episode_B")
        va, vb = a.tabs.currentWidget(), b.tabs.currentWidget()
        apid, bpid = a.owned_process_ids(), b.owned_process_ids()
        assert apid and bpid and apid != bpid
        if external:
            assert external.pid not in apid + bpid
        js(va, "localStorage.setItem('progress','A'); scrollTo(0,420)")
        assert js(vb, "localStorage.getItem('progress')") is None
        js(vb, "localStorage.setItem('progress','B'); scrollTo(0,830)")
        snapshots = []
        a.snapshot_workspace(snapshots.append)
        wait(lambda: bool(snapshots))
        assert snapshots[0]["tabs"][0]["position"]["y"] == 420
        proc = a.chrome.pipe.process
        js(va, "setTimeout(()=>window.scrollTo(0,1700),400)")
        close(a)
        assert proc.poll() is not None
        assert b.owned_process_ids() == bpid
        assert js(vb, "localStorage.getItem('progress')") == "B"
        a = pane("episode_A")
        a.restore_workspace(snapshots[0])
        va = a.tabs.currentWidget()
        wait(lambda: va._workspace_loaded and js(va, "scrollY") == 420)
        assert js(va, "localStorage.getItem('progress')") == "A"
        assert js(vb, "scrollY") == 830
        report["isolated_profiles"] = {"separate_processes": True, "A_scroll": 420, "B_scroll": 830,
                                       "A_reopened": True, "B_survived_A_close": True,
                                       "version": a.chrome.pipe.version}
        if args.windows_ime:
            from ctypes import byref, create_unicode_buffer, windll, wintypes
            from PyQt6.QtCore import QPoint, QRect, Qt
            from PyQt6.QtWidgets import QWidget
            user32, imm = windll.user32, windll.imm32
            user32.GetFocus.restype = wintypes.HWND
            user32.GetKeyboardLayout.restype = wintypes.HANDLE
            imm.ImmGetContext.restype = wintypes.HANDLE
            os.environ["COMICSTUDIO_BROWSER"] = args.ime_engine
            tested = pane("ime_reference") if args.ime_engine == "qt" else a
            ime_view = tested.tabs.currentWidget()
            tested.activateWindow()
            tested.raise_()
            QTest.qWait(200)
            js(ime_view, """(()=>{const i=document.createElement('input');i.id='ime';
              i.style='position:fixed;left:4px;top:4px;width:200px;height:40px';
              document.body.append(i);window.stages=[];for(const s of ['compositionstart','compositionupdate',
              'compositionend']) i.addEventListener(s,e=>stages.push(s));})()""")
            QTest.mouseClick(ime_view.focusProxy() or ime_view, Qt.MouseButton.LeftButton, pos=QPoint(50,20))
            wait(lambda: js(ime_view, "document.activeElement.id") == "ime")
            hwnd = wintypes.HWND(user32.GetFocus())
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, byref(owner))
            assert owner.value == os.getpid(), "测试窗口没有系统焦点"
            context = wintypes.HANDLE(imm.ImmGetContext(hwnd))
            layout = wintypes.HANDLE(user32.GetKeyboardLayout(0))
            result = report["windows_ime"] = {"engine": args.ime_engine, "layout": hex(layout.value & 0xffffffff),
                                              "ime_active": bool(imm.ImmIsIME(layout)), "context": bool(context)}
            if context:
                previous = imm.ImmGetOpenStatus(context)
                try:
                    imm.ImmSetOpenStatus(context, True)
                    for char in "NIHAO ":
                        key = ord(char)
                        scan = user32.MapVirtualKeyW(key, 0) << 16
                        # Post only to this test's verified HWND. Never redirect system-wide input.
                        user32.PostMessageW(hwnd, 0x100, key, 1 | scan)
                        user32.PostMessageW(hwnd, 0x101, key, 0xc0000001 | scan)
                        QTest.qWait(100)
                    QTest.qWait(240)
                    result["value"] = js(ime_view, "ime.value")
                    result["composition_events"] = js(ime_view, "stages")
                    js(ime_view, "ime.value='';stages=[]")
                    native_text = create_unicode_buffer("漫画")
                    result["imm_set_composition"] = bool(imm.ImmSetCompositionStringW(
                        context, 9, native_text, 4, None, 0))
                    QTest.qWait(150)
                    result["imm_complete"] = bool(imm.ImmNotifyIME(context, 0x15, 1, 0))
                    QTest.qWait(200)
                    result["imm_value"] = js(ime_view, "ime.value")
                    result["imm_events"] = js(ime_view, "stages")
                    js(ime_view, "ime.value=''")
                    for char in "漫画":
                        user32.PostMessageW(hwnd, 0x286, ord(char), 1)
                    QTest.qWait(180)
                    result["wm_ime_char_value"] = js(ime_view, "ime.value")
                finally:
                    imm.ImmSetOpenStatus(context, previous)
                    imm.ImmReleaseContext(hwnd, context)
            visual_page = root / "滚轮计时.html"
            visual_page.write_text("""<!doctype html><body style="margin:0;background:white;height:5000px">
                <div style="height:12px;background:rgb(210,20,10)"></div>""", encoding="utf-8")
            def red():
                pixel = QWidget.grab(ime_view, QRect(10, 5, 1, 1)).toImage().pixelColor(0, 0)
                return pixel.red() > 150 and pixel.green() < 60
            def until_pixel(want):
                deadline = time.perf_counter()+4
                while time.perf_counter()<deadline:
                    app.processEvents()
                    if red() == want:
                        return
                    time.sleep(.001)
                raise AssertionError("视口颜色未按预期改变")
            started = time.perf_counter()
            ime_view.setUrl(QUrl.fromLocalFile(str(visual_page)))
            until_pixel(True)
            result["navigation_to_first_visible_ms"] = round((time.perf_counter()-started)*1000,1)
            samples = []
            for _ in range(5):
                # Allow the previous native smooth wheel animation to settle.
                QTest.qWait(300)
                js(ime_view, "scrollTo(0,0)")
                until_pixel(True)
                # WM_MOUSEWHEEL uses signed screen coordinates in lParam.
                cursor = ime_view.mapToGlobal(QPoint(40,60))
                coords = (cursor.x() & 65535) | ((cursor.y() & 65535) << 16)
                started = time.perf_counter()
                user32.PostMessageW(hwnd, 0x20A, (-120 & 65535) << 16, coords)
                until_pixel(False)
                samples.append(round((time.perf_counter()-started)*1000,1))
            result["native_wheel_to_visible_ms"] = samples
            if tested is not a:
                close(tested)
            os.environ["COMICSTUDIO_BROWSER"] = "chrome"
        if args.llama_server and args.model:
            with socket.socket() as sock:
                sock.bind(("127.0.0.2", 0))
                port = sock.getsockname()[1]
            base = f"http://127.0.0.2:{port}"
            local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with open(root / "inference.log", "wb") as log, subprocess.Popen(
                [str(args.llama_server), "-m", str(args.model), "--alias", "comic-probe", "--threads", "4",
                 "--host", "127.0.0.2", "--port", str(port), "--ctx-size", "3072"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW) as inference:
                try:
                    def ready():
                        try:
                            with local_http.open(base + "/health", timeout=1) as response:
                                return response.status == 200
                        except OSError:
                            return False
                    wait(ready, timeout=60)
                    os.environ["NO_PROXY"] = os.environ.get("NO_PROXY", "") + ",127.0.0.2"
                    a._kanfan_cfg.update(kind="local_fast", source_lang="en", model="comic-probe",
                                         base_url=base + "/v1/chat/completions", timeout_sec=90)
                    js(va, """(()=>{document.body.innerHTML='<h1 style="font: bold 46px Arial;border:3px solid black;padding:30px">Hello, my friend!</h1><p style="font:32px Arial;padding:35px">Where are you going?</p>';scrollTo(0,0);})()""")
                    QTest.qWait(200)
                    a.btn_kanfan_once.click()
                    wait(lambda: not a._kanfan_busy, timeout=110)
                    result = js(va, "[...document.querySelectorAll('.__mc_kf_b')].map(d=>d.textContent)")
                    report["real_translation"] = {"model_file": args.model.name, "translated": result,
                                                  "status": a.lbl_kanfan_status.text()}
                    assert result and any(any('\u4e00' <= c <= '\u9fff' for c in item) for item in result)
                finally:
                    inference.terminate()
                    inference.wait(timeout=10)
        if args.sites:
            sites = report["public_sites"] = {}
            for site in ("https://www.kuaikanmanhua.com/", "https://ac.qq.com/"):
                loaded = []
                va.loadFinished.connect(loaded.append)
                va.setUrl(QUrl(site))
                try:
                    wait(lambda: bool(loaded), timeout=15)
                except AssertionError:
                    pass
                sites[site] = {"load_finished": loaded[-1] if loaded else None,
                               "title": js(va, "document.title"), "url": va.url().toString(),
                               "loaded_images": js(va, "[...document.images].filter(i=>i.naturalWidth).length")}
                va.loadFinished.disconnect(loaded.append)
        close(a)
        close(b)
        if external:
            assert external.poll() is None and window_for_process(external.pid, external_title)
            report["external_chrome"] = {"normal_window": True, "dedicated_test_profile": True,
                                         "pid_excluded_from_workspaces": True, "window_survived_both_closed": True}
        with patch("desktop.chrome_pipe.installed_chrome", return_value=None), \
                patch("desktop.browser_pane.installed_chrome", return_value=None):
            fallback = pane("episode_missing")
            assert fallback.chrome is None and not fallback.owned_process_ids()
            assert any(btn.text() == "安装 Chrome" for btn in fallback.findChildren(QPushButton))
            assert js(fallback.tabs.currentWidget(), "document.title") == "隔离验证"
            report["missing_chrome_simulated"] = "兼容浏览器可阅读，显示官方安装入口"
            close(fallback)
    finally:
        for instance in list(panes):
            close(instance)
        if external and external.poll() is None:
            from ctypes import windll, wintypes
            hwnd = window_for_process(external.pid, external_title)
            if hwnd:
                windll.user32.PostMessageW(wintypes.HWND(hwnd), 0x10, 0, 0)
            try:
                external.wait(timeout=4)
            except subprocess.TimeoutExpired:
                external.terminate()
                external.wait(timeout=4)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        test_dir.cleanup()
    print(json.dumps(report, ensure_ascii=True))


if __name__ == "__main__":
    main()
