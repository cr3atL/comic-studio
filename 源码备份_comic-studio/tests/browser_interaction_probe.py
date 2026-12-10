"""Extended checks for browser_capture_probe.py --extended. Uses only its project copy."""
import json
import hashlib
from pathlib import Path
import time
from unittest.mock import patch

from PyQt6.QtCore import QPoint, QPointF, Qt, QTimer
from PyQt6.QtGui import QInputMethodEvent, QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QLineEdit, QMessageBox, QWidget


def exercise(window, view, evaluate, wait_for, report, output, captures, project, images):
    from desktop import browser_pane as module
    pane = window.browser_pane
    app = QApplication.instance()
    checks = report["checks"] = {}
    chrome = type(view).__name__ == "ChromeView"
    dialogs = report["unexpected_dialogs"] = []
    watchdog = QTimer(window)
    def dismiss_error():
        dialog = app.activeModalWidget()
        if isinstance(dialog, QMessageBox):
            dialogs.append(dialog.windowTitle() + " " + dialog.text())
            dialog.reject()
    watchdog.timeout.connect(dismiss_error)
    watchdog.start(120)

    def check(name, procedure):
        try:
            checks[name] = {"pass": True, "observed": procedure()}
        except Exception as exc:
            checks[name] = {"pass": False, "error": str(exc) or type(exc).__name__}
        print(name, json.dumps(checks[name], ensure_ascii=True), flush=True)
        (output / "checks.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8")

    def snap():
        QTest.mouseClick(pane.btn_snap, Qt.MouseButton.LeftButton)
        wait_for(pane.snap_overlay.isVisible)
        boxes = pane.snap_overlay.boxes_phys
        assert boxes, "吸格没有找到候选框"
        box = max(boxes, key=lambda b: (b[2]-b[0])*(b[3]-b[1]))
        point = pane.snap_overlay._phys_to_logical_rect(box).center()
        QTest.mouseClick(pane.snap_overlay, Qt.MouseButton.LeftButton, pos=point)
        wait_for(lambda: len(captures) >= 2)
        captures[-1].save(str(output / "f3.png"))
        return {"candidates": len(boxes), "captured": [captures[-1].width(), captures[-1].height()]}

    def stitch():
        geometry = evaluate("(()=>{const i=document.images[2];return [i.offsetTop,i.offsetWidth,i.offsetHeight]})()")
        if hasattr(pane, "snapshot_workspace"):
            evaluate("""(()=>{const i=document.images[2], src=i.src;let started=false;
          i.style.height=i.offsetHeight+'px';i.removeAttribute('src');
          const load=()=>{if(!started && i.getBoundingClientRect().top < innerHeight+20) {
            started=true;setTimeout(()=>{i.src=src;window.probeLazyLoaded=true},460);
          }};addEventListener('scroll',load);load();})()""")
        QTimer.singleShot(60, lambda: app.activeModalWidget().accept())
        original = pane._apply_scroll_slices
        results = []

        def record(im, *args, **kw):
            from PIL import Image
            snapshot = Image.fromarray(im)
            snapshot.save(output / "stitched.png")
            results.append(list(snapshot.size))
            return original(im, *args, **kw)

        before = len(window.storyboard_pane.project["panels"])
        options = {"from_top": True, "sensitivity": "standard", "delay_ms": 120, "max_screens": 14,
                   "avoid_fixed": True, "auto_import": True}
        with patch.object(module._AutoScrollConfigDialog, "get_options", return_value=options), \
                patch.object(pane, "_apply_scroll_slices", record):
            pane.start_auto_scroll_capture()
            wait_for(lambda: bool(results), timeout=50)
        count = len(window.storyboard_pane.project["panels"]) - before
        assert count > 0
        if hasattr(pane, "snapshot_workspace"):
            assert evaluate("!!window.probeLazyLoaded")
        from PIL import Image, ImageChops, ImageStat
        with Image.open(output / "stitched.png") as stitched, Image.open(project / images[2]) as raw:
            scale = stitched.width / geometry[1]
            top = round(geometry[0]*scale)
            expected = raw.convert("RGB").resize((stitched.width,round(geometry[2]*scale)), Image.Resampling.BILINEAR)
            strip = expected.crop((8,30,expected.width-8,expected.height-30))
            actual = stitched.convert("RGB").crop((8,top+30,expected.width-8,top+expected.height-30))
            error = round(sum(ImageStat.Stat(ImageChops.difference(actual,strip)).mean)/3,2)
            assert error < 16, f"延迟加载图像与原图的像素差过大：{error}"
        return {"stitched": results[0], "received_panels": count, "delayed_image_pixel_difference": error}

    def save_originals():
        pane._export_dir = str(project / "导出复验")
        exported = []
        def capture(result):
            pane._reset_chapter_export_ui()
            exported.append(result)
        with patch.object(pane, "_on_chapter_export_done", capture):
            pane.btn_save_chapter.click()
            wait_for(lambda: bool(exported), timeout=30)
        result = exported[0]
        raw = sorted(Path(result["raw_dir"]).iterdir())
        assert len(raw) == len(images), result
        for a, b in zip(raw, images):
            assert hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256((project / b).read_bytes()).digest()
        return {"originals_hash_matched": len(raw), "sheets": result["sheet_count"], "mode": result["mode"]}

    def overlay():
        evaluate("scrollTo(0,0)")
        return_value = {"bubbles": [{"left": 120, "top": 130, "right": 420, "bottom": 250,
                                     "zh": "测试译文", "src": "probe", "type": "speech"}]}
        with patch.object(module, "translate_manhwa_image", return_value=return_value):
            pane.btn_kanfan_once.click()
            wait_for(lambda: not pane._kanfan_busy)
        assert evaluate("document.getElementById('__mc_kanfan_layer')?.textContent.includes('测试译文')")
        pane.btn_kanfan_vis.click()
        assert evaluate("getComputedStyle(document.getElementById('__mc_kanfan_layer')).visibility") == "hidden"
        pane.btn_kanfan_vis.click()
        assert evaluate("getComputedStyle(document.getElementById('__mc_kanfan_layer')).visibility") == "visible"
        pane.clear_kanfan_overlays()
        return "本地固定译文，真实抓图、送入工作线程、DOM 覆盖与显隐"

    def scroll():
        evaluate("scrollTo(0,0)")
        QTest.qWait(180)
        region = view if chrome else view.focusProxy() or view
        times = []
        for n in range(5):
            start = time.perf_counter()
            pos = QPointF(200, 300) if chrome else QPointF(view.mapTo(window, QPoint(200, 300)))
            event = QWheelEvent(pos,
                                QPointF(view.mapToGlobal(QPoint(200, 300))), QPoint(), QPoint(0, -120),
                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                Qt.ScrollPhase.NoScrollPhase, False)
            app.sendEvent(view if chrome else window.windowHandle(), event)
            previous = 0 if not n else last
            wait_for(lambda: evaluate("scrollY") > previous + 4, timeout=2)
            last = evaluate("scrollY")
            times.append(round(1000 * (time.perf_counter()-start), 1))
        return {"observed_scroll_ms": times, "scroll_y": last}

    def frame_sample():
        from PyQt6.QtCore import QRect
        evaluate("""(()=>{scrollTo(0,0);let n=0;const box=document.createElement('div');box.id='motionProbe';
        box.style='position:fixed;left:5px;top:5px;width:32px;height:32px;z-index:99999';document.body.append(box);
        const start=performance.now();function frame(t){n++;box.style.background='rgb('+((n*9)%250)+',0,0)';
        scrollTo(0,Math.min((t-start)*.7,1000));if(t-start<1600)requestAnimationFrame(frame);}
        requestAnimationFrame(frame)})()""")
        start = time.perf_counter()
        seen = []
        while time.perf_counter()-start < 1.45:
            pixel = QWidget.grab(view, QRect(12, 12, 1, 1)).toImage().pixelColor(0, 0).red()
            if not seen or seen[-1] != pixel:
                seen.append(pixel)
            QTest.qWait(15)
        evaluate("motionProbe.remove();scrollTo(0,0)")
        assert len(seen) > 4, seen
        return {"observed_changes": len(seen), "sample_seconds": 1.45}

    def input_commit():
        evaluate("""(()=>{const i=document.createElement('input');i.id='probeInput';
          i.style='position:fixed;z-index:999999;top:10px;left:10px;width:240px;height:40px';
          document.body.append(i)})()""")
        region = view if chrome else view.focusProxy() or view
        other = QLineEdit()
        other.setWindowTitle("切窗复验")
        other.show()
        other.activateWindow()
        QTest.qWait(120)
        other.close()
        window.raise_()
        window.activateWindow()
        QTest.qWait(100)
        QTest.mouseClick(region, Qt.MouseButton.LeftButton, pos=QPoint(60, 28))
        wait_for(lambda: evaluate("document.activeElement.id") == "probeInput", timeout=3)
        preedit = QInputMethodEvent("man", [])
        app.sendEvent(region, preedit)
        commit = QInputMethodEvent()
        commit.setCommitString("漫画")
        app.sendEvent(region, commit)
        wait_for(lambda: evaluate("probeInput.value") == "漫画", timeout=3)
        evaluate("probeInput.remove()")
        return "Qt 输入法预编辑、提交，网页输入框收到「漫画」"

    def resizing():
        sizes = window.splitter.sizes()
        handle = window.splitter.handle(1)
        start = handle.rect().center()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(handle, start + QPoint(100, 0))
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start)
        QTest.qWait(200)
        assert window.splitter.sizes()[0] > sizes[0]+30, "分隔条拖动没有改变左栏宽度"
        shifted = [view.width(), evaluate("innerWidth")]
        assert abs(shifted[0]-shifted[1]) < 3
        pane._adjust_zoom(.25)
        QTest.qWait(100)
        zoomed = evaluate("innerWidth")
        assert abs(view.width()/1.25-zoomed) < 3
        pane._adjust_zoom(-.25)
        window.splitter.setSizes(sizes)
        return {"splitter_width": shifted, "zoom_125_percent_css_width": zoomed}

    def shortcuts():
        window.activateWindow()
        window.raise_()
        QTest.qWait(120)
        view.setFocus()
        region = view if chrome else view.focusProxy() or view
        keys = []
        for key, layer in ((Qt.Key.Key_F2, pane.snip_overlay), (Qt.Key.Key_F3, pane.snap_overlay)):
            QTest.keyClick(region, key)
            wait_for(layer.isVisible, timeout=2)
            layer.hide()
            keys.append(key.name)
        with patch.object(pane, "translate_current_screen") as invoked:
            QTest.keyClick(region, Qt.Key.Key_F4)
            assert invoked.called, "F4 未到达翻译入口"
        return keys + ["Key_F4"]

    def popup():
        start = pane.tabs.count()
        evaluate("""(()=>{const a=document.createElement('a'); a.target='_blank';a.href=location.href;
          a.textContent='打开';a.style='position:fixed;z-index:100000;left:6px;top:6px;width:100px;height:40px';
          document.body.append(a)})()""")
        region = view if chrome else view.focusProxy() or view
        QTest.mouseClick(region, Qt.MouseButton.LeftButton, pos=QPoint(50, 22))
        wait_for(lambda: pane.tabs.count() == start+1, timeout=4)
        pane._close_tab(pane.tabs.currentIndex())
        return pane.tabs.currentWidget() is view

    def download():
        dest = project / "download-probe.txt"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(dest), "")):
            evaluate("""(()=>{const a=document.createElement('a');a.download='sample.txt';
              a.href=URL.createObjectURL(new Blob(['漫画下载']));a.click()})()""")
            wait_for(dest.is_file, timeout=5)
        assert dest.read_text(encoding="utf-8") == "漫画下载"
        (output / "download.txt").write_bytes(dest.read_bytes())
        return "字节一致"

    def state():
        view.setZoomFactor(1.25)
        QTest.qWait(200)
        evaluate("scrollTo(0,650)")
        actual = evaluate("scrollY")
        pane._add_local_files([str(project / p) for p in images])
        QTest.qWait(100)
        local = pane.tabs.currentWidget()
        local.set_zoom(.8)
        QTest.qWait(50)
        local.verticalScrollBar().setValue(820)
        record = []
        pane.snapshot_workspace(record.append)
        wait_for(lambda: bool(record))
        before = record[0]
        assert before["tabs"][0]["position"]["y"] == actual
        assert all("relative" in v for v in before["tabs"][1]["images"])
        pane.restore_workspace(before)
        QTest.qWait(2400)
        after = []
        pane.snapshot_workspace(after.append)
        wait_for(lambda: bool(after))
        assert before["active"] == after[0]["active"]
        assert before["tabs"][1] == after[0]["tabs"][1], (before["tabs"][1], after[0]["tabs"][1])
        assert abs(before["tabs"][0]["position"]["y"] - after[0]["tabs"][0]["position"]["y"]) <= 2
        return {"web_y": actual, "web_zoom": 1.25, "local_index": before["tabs"][1]["index"],
                "local_offset": before["tabs"][1]["offset"], "local_zoom": before["tabs"][1]["zoom"]}

    check("smart_snap", snap)
    check("scroll_stitch", stitch)
    if chrome:
        check("original_chapter", save_originals)
    check("translation_overlay", overlay)
    check("splitter_zoom", resizing)
    check("wheel_latency", scroll)
    check("visible_scroll_frames", frame_sample)
    check("chinese_commit", input_commit)
    check("shortcuts", shortcuts)
    check("new_tab", popup)
    if chrome:
        check("download", download)
    if hasattr(pane, "snapshot_workspace"):
        check("position_roundtrip", state)
    watchdog.stop()
