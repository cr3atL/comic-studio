"""Exercise the desktop's own windows with disposable local data and render evidence.

Run with the build environment's Python. The output directory is supplied by the caller.
The application's main() applies its normal font, stylesheet and startup layout.
"""
import argparse
import ast
from collections import Counter
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import traceback
from types import SimpleNamespace
from unittest.mock import patch
import wave

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
sys.dont_write_bytecode = True


def inventory():
    found = []
    for path in sorted((SOURCE / "desktop").glob("*.py")):
        raw = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(raw)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Call, ast.ClassDef)):
                continue
            if isinstance(node, ast.ClassDef):
                name = "/".join(ast.unparse(b) for b in node.bases)
                if name not in ("QMainWindow", "QDialog"):
                    continue
            else:
                name = ast.unparse(node.func)
                if not (name in ("QMenu", "QDialog", "QMessageBox", "_EpisodePickerDialog",
                                 "TranslatorSettingsDialog", "EraserDialog", "_AutoScrollConfigDialog",
                                 "SliceReviewDialog", "_ZoomPreviewDialog", "SnipOverlay", "SmartSnapOverlay")
                        or name.startswith(("QMessageBox.", "QInputDialog.", "QFileDialog.", "QToolTip.showText",
                                            "QDesktopServices.openUrl", "os.startfile"))
                        or name.endswith((".addMenu", ".createStandardContextMenu"))):
                    continue
            cur, scope = node, []
            while cur in parents:
                cur = parents[cur]
                if isinstance(cur, (ast.FunctionDef, ast.ClassDef)):
                    scope.insert(0, cur.name)
            excerpt = ast.get_source_segment(raw, node) if isinstance(node, ast.Call) else node.name
            item=dict(file=path.name, line=node.lineno, scope=".".join(scope), kind=name,
                      call=" ".join(excerpt.split())[:420])
            if isinstance(node,ast.Call) and name.startswith(("QFileDialog.","QMessageBox.")):
                def sample(arg):
                    if isinstance(arg,ast.Constant): return str(arg.value)
                    if isinstance(arg,ast.JoinedStr): return "".join(sample(v) for v in arg.values)
                    if isinstance(arg,ast.BinOp) and isinstance(arg.op,ast.Add): return sample(arg.left)+sample(arg.right)
                    return "验收样本"
                item["caption"]=sample(node.args[1])
                item["sample"]=sample(node.args[2]) if len(node.args)>2 else ""
                if name.startswith("QFileDialog.") and len(node.args)>3:
                    item["filter"]=sample(node.args[3])
            found.append(item)
    return sorted(found, key=lambda r: (r["file"], r["line"]))


def run(out, root, extended):
    from PIL import Image, ImageDraw
    from PyQt6.QtCore import QPoint, Qt, QTimer, QUrl, QT_VERSION_STR, PYQT_VERSION_STR
    from PyQt6.QtGui import QContextMenuEvent, QDesktopServices, QPalette
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QComboBox,
                                 QDialog, QFileDialog, QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
                                 QPushButton, QSpinBox, QDoubleSpinBox, QTextEdit, QWidget, QToolTip,
                                 QStyle,QStyleOptionButton,QStyleOptionComboBox)
    import config
    root.mkdir(exist_ok=True)
    drafts = root / "草稿"
    drafts.mkdir()
    config.SETTINGS_FILE = str(root / "settings.json")
    config.DEFAULT_SETTINGS.update(data_dir=str(root), jianying_drafts_dir=str(drafts))
    from desktop import browser_pane, main_app
    from desktop.update_controller import UpdateController
    from engines.project_store import create_project
    browser_pane.DEFAULT_PAGE = "about:blank"
    out.mkdir(parents=True, exist_ok=True)
    rows, errors = [], []
    index = inventory()
    def write(file, data):
        (out / file).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    write("calls.json", index)
    sources = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((SOURCE / "desktop").glob("*.py"))}
    write("environment.json", dict(qt=QT_VERSION_STR, pyqt=PYQT_VERSION_STR, python=sys.version, sources=sources))
    page = Image.new("RGB", (370, 870), "white")
    drawing = ImageDraw.Draw(page)
    for y, color in [(28, "#bacad8"), (445, "#c2d8ca")]:
        drawing.rectangle((22,y,348,y+361), fill=color, outline="#394555", width=4)
        drawing.ellipse((113,y+51,208,y+157),fill="#62584c")
    img = root / "样图.png"
    page.save(img)
    wav = root / "配音.wav"
    with wave.open(str(wav),"wb") as sound:
        sound.setparams((1,2,8000,0,"NONE","not compressed"))
        sound.writeframes(bytes(16000))
    sub = root / "分镜.txt"
    sub.write_text("临时验收文案", encoding="utf-8")
    label = "列车与山间的长夜" * 12
    class Reader(BaseHTTPRequestHandler):
        def do_GET(self):
            payload=(b'<!doctype html><meta charset=utf-8><title>Window audit</title>'
                     b'<main style="height:4200px;background:repeating-linear-gradient(#cad6df 0px,#cad6df 360px,white 360px,white 410px)">'
                     b'<h2>Local comic fixture</h2></main>')
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        def log_message(self,*args): pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Reader)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    native=[]

    def templates(owner, file, *, file_dialogs=False):
        if not extended: return
        from window_theme_native import observe_dialog
        for issue in index:
            if issue["file"]!=file: continue
            kind=issue["kind"]
            key=f"template-{file[:-3]}-{issue['line']}"
            theme="深" if file=="lobby_pane.py" else "浅"
            where=f"{file}:{issue['line']} {issue['scope']}"
            name=kind.split(".")[-1]
            if kind.startswith("QFileDialog.") and file_dialogs:
                args=(owner,issue["caption"],str(root))
                if kind.endswith("getSaveFileName"): args=(owner,issue["caption"],str(root/"导出样本"))
                if issue.get("filter"): args+= (issue["filter"],)
                simple={"_import_handoff","_standalone_desensitize","_configure_jianying_dir","open_local_comic_tab",
                        "_choose_export_dir","_import_master_audio","_import_srt_subtitles","_export_handoff_package",
                        "_import_handoff_package","_download_script_txt","_download_images_zip","_export_srt_dialog"}
                method=issue["scope"].split(".")[-1]
                if method in simple or (method=="_standalone_audio_trim" and name=="getOpenFileName"):
                    native_fn=getattr(QFileDialog,name)
                    def run_native(parent,caption,initial="",*filters,**kw):
                        return native_fn(parent,caption,str(root/"导出样本") if name=="getSaveFileName" else str(root),*filters,**kw)
                    with patch.object(QFileDialog,name,side_effect=run_native):
                        actual=observe_dialog(issue["caption"],getattr(owner,method),out/(key+".png"))
                    verification="真实业务槽打开 Win32 原生窗，仅替换起始目录"
                else:
                    actual=observe_dialog(issue["caption"],lambda:getattr(QFileDialog,name)(*args),out/(key+".png"))
                    verification="原生模板实开；按原调用标题、类型和过滤器，起始目录隔离"
                actual.update(file=file,line=issue["line"],scope=issue["scope"],method=kind,
                              evidence=verification)
                native.append(actual)
                if "error" in actual: errors.append([key,actual["error"]])
                write("native.json",native)
            elif kind.startswith("QMessageBox.") and not file_dialogs:
                def open_message():
                    args=(owner,issue["caption"],issue["sample"])
                    if name=="question":
                        args+=(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)
                    getattr(QMessageBox,name)(*args)
                modal(key,where+" · 同父控件、原模板与示例参数",open_message,theme)

    def save_logs():
        write("windows.json", rows)
        write("errors.json", errors)

    def take(key, w, expected, route, *, inspect_children=True, settle=True):
        if settle: QTest.qWait(30)
        assert w is not None and w.isVisible(), (key, "未显示")
        name = key + ".png"
        pix = w.grab()
        assert not pix.isNull() and pix.save(str(out / name))
        im = pix.toImage()
        tones = Counter(im.pixelColor(x,y).name() for x in range(4,im.width()-3,max(1,im.width()//55))
                        for y in range(4,im.height()-3,max(1,im.height()//55)))
        row = dict(key=key, route=route, expected=expected, widget=w.metaObject().className(),
                   title=w.windowTitle(), size=[w.width(),w.height()], dpr=pix.devicePixelRatio(),
                   corner=im.pixelColor(min(6,im.width()-1), min(6,im.height()-1)).name(),
                   colors=tones.most_common(6), screenshot=name, controls=[], stack=[])
        for frame in inspect.stack(context=0):
            p=Path(frame.filename)
            if p.parent == SOURCE / "desktop":
                row["stack"].append(f"{p.name}:{frame.lineno} {frame.function}")
        for c in w.findChildren(QWidget) if inspect_children else ():
            if not c.isVisibleTo(w) or c.window() is not w.window():
                continue
            if not isinstance(c,(QAbstractButton,QLineEdit,QComboBox,QTextEdit,QPlainTextEdit,QSpinBox,QDoubleSpinBox,QAbstractItemView)):
                continue
            title = c.text() if isinstance(c,QAbstractButton) else (c.currentText() if isinstance(c,QComboBox) else c.accessibleName())
            palette=c.palette()
            group = QPalette.ColorGroup.Active if c.isEnabled() else QPalette.ColorGroup.Disabled
            colors={role.name:palette.color(group,role).name() for role in (
                QPalette.ColorRole.Base, QPalette.ColorRole.Text, QPalette.ColorRole.Button, QPalette.ColorRole.ButtonText,
                QPalette.ColorRole.Highlight,QPalette.ColorRole.HighlightedText)}
            item=dict(widget=c.metaObject().className(), name=c.objectName(), text=title,
                                        accessible=c.accessibleName(),tip=c.toolTip(),
                                        enabled=c.isEnabled(), read_only=getattr(c,"isReadOnly",lambda:None)(),
                                        selected=c.isChecked() if isinstance(c,QAbstractButton) and c.isCheckable() else None,
                                        focus=c.hasFocus(), focus_policy=c.focusPolicy().name, rect=c.geometry().getRect(),
                                        text_width=c.fontMetrics().horizontalAdvance(title), palette=colors)
            if isinstance(c,QPushButton) and title:
                opt=QStyleOptionButton()
                opt.initFrom(c)
                opt.text=title
                opt.icon=c.icon()
                opt.iconSize=c.iconSize()
                contents=c.style().subElementRect(QStyle.SubElement.SE_PushButtonContents,opt,c)
                item["contents_width"]=contents.width()
                item["icon_width"]=c.iconSize().width() if not c.icon().isNull() else 0
            if isinstance(c,QComboBox) and c.isEnabled() and c.width()>30:
                opt=QStyleOptionComboBox()
                opt.initFrom(c)
                opt.currentText=c.currentText()
                opt.editable=c.isEditable()
                r=c.style().subControlRect(QStyle.ComplexControl.CC_ComboBox,opt,QStyle.SubControl.SC_ComboBoxArrow,c)
                if r.isValid():
                    # The arrow should create a dark/light stroke in the centre of this subcontrol.
                    cp=c.grab()
                    px=cp.toImage()
                    x,y=r.center().x(),r.center().y()
                    s=cp.devicePixelRatio()
                    tones=[px.pixelColor(int(i*s),int(j*s)).lightness() for i in range(max(1,x-6),min(c.width()-1,x+7))
                           for j in range(max(1,y-5),min(c.height()-1,y+6))]
                    if tones: item["arrow_luma_range"]=max(tones)-min(tones)
            row["controls"].append(item)
        if isinstance(w,QMenu):
            row["actions"]=[dict(text=a.text(), enabled=a.isEnabled(), checked=a.isChecked()) for a in w.actions()]
        rows.append(row)
        print(key, w.metaObject().className(), row["corner"], flush=True)
        save_logs()

    def inspect_window(key,w,theme,route):
        take(key,w,theme,route,settle=not isinstance(w,QMenu))
        controls=[c for c in w.findChildren(QWidget) if c.isVisibleTo(w) and c.window() is w.window()]
        focus=next((c for c in controls if c.isEnabled() and c.focusPolicy() & Qt.FocusPolicy.TabFocus),None)
        if focus:
            focus.setFocus(Qt.FocusReason.TabFocusReason)
            QTest.keyClick(focus, Qt.Key.Key_Tab)
            target=QApplication.focusWidget()
            rows[-1]["tab_focus"]=target.metaObject().className() if target else None
            if target and key not in ("web-reader","local-reader"):
                target.grab().save(str(out/(key+"-focus.png")))
        for i,combo in enumerate(c for c in controls if isinstance(c,QComboBox) and c.isEnabled() and c.count()):
            view=combo.view()
            for _ in range(3):
                combo.showPopup()
                QTest.qWait(15)
                if view.isVisible() and view.window().isVisible(): break
                w.activateWindow()
            assert view.isVisible() and view.window().isVisible(),(key,"没有展开下拉列表")
            # Record the visible frame immediately, before an unrelated WindowDeactivate can close it.
            view.setCurrentIndex(combo.model().index(combo.currentIndex(), combo.modelColumn()))
            take(f"{key}-list{i+1}",view.window(),theme,route+" → 下拉（当前项选中）",inspect_children=False,settle=False)
            combo.hidePopup()
        save_logs()

    def modal(key, route, call, theme, inside=None, expected_type=QDialog, *, record_missing=True):
        seen=[]
        def visible():
            w=QApplication.activePopupWidget() if expected_type is QMenu else QApplication.activeModalWidget()
            if not isinstance(w,expected_type):
                w=next((item for item in QApplication.topLevelWidgets()
                        if isinstance(item,expected_type) and item.isVisible()),None)
            if not w: return
            seen.append(True)
            try:
                if isinstance(w,QMenu):
                    actions=[a for a in w.actions() if a.isEnabled() and not a.isSeparator()]
                    if actions: w.setActiveAction(actions[0])
                inspect_window(key,w,theme,route)
                if inside: inside(w)
            except Exception:
                errors.append([key,traceback.format_exc()])
            finally:
                if isinstance(w,QMessageBox):
                    cancel=next((b for b in w.buttons() if w.buttonRole(b)==QMessageBox.ButtonRole.RejectRole),None)
                    if cancel: cancel.click()
                    else: w.reject()
                elif isinstance(w,QDialog): w.reject()
                else: w.close()
        timer=QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(visible)
        timer.start(15 if expected_type is QMenu else 90)
        call()
        if not seen: QTest.qWait(120)
        timer.stop()
        if not seen and record_missing: errors.append([key,"入口没有按预期显示窗口"])
        save_logs()
        return bool(seen)

    def menu(key,route,call,theme):
        def submenus(w):
            for i,a in enumerate(w.actions()):
                sub=a.menu()
                if sub:
                    sub.popup(w.mapToGlobal(w.actionGeometry(a).topRight()))
                    sub.setActiveAction(next((v for v in sub.actions() if v.isEnabled()),None))
                    take(f"{key}-sub{i}",sub,theme,route+" → "+a.text())
                    sub.hide()
        for _ in range(3):
            if modal(key,route,call,theme,submenus,QMenu,record_missing=False): return
            parent=QApplication.activeModalWidget() or next((w for w in QApplication.topLevelWidgets()
                if w.isVisible() and isinstance(w,main_app.ComicStudioMainWindow)),None)
            if parent: parent.activateWindow()
            QTest.qWait(55)
        errors.append([key,"菜单在三次打开后均未形成可抓取的弹层"])

    def context(w):
        pt=w.rect().center()
        event=QContextMenuEvent(QContextMenuEvent.Reason.Keyboard,pt,w.mapToGlobal(pt))
        # Send to the editor's viewport for QAbstractScrollArea-derived editors.
        QApplication.sendEvent(w.viewport() if hasattr(w,"viewport") else w,event)

    def exercise(win):
        win.showNormal()
        win.resize(1520,900)
        app=QApplication.instance()
        app.setQuitOnLastWindowClosed(False)
        platform=dict(name=app.platformName(),style=app.style().objectName(),screen=app.primaryScreen().availableGeometry().getRect(),
                      dpr=win.devicePixelRatioF())
        write("platform.json",platform)
        lobby=win.lobby_pane
        take("lobby-empty",win,"深","启动 → 空作品库")
        pp=create_project(lobby.projects_root,"第 01 集",label)
        create_project(lobby.projects_root,"第 02 集",label)
        directory=Path(lobby.projects_root)/pp["id"]
        image=directory/"images"/img.name
        page.save(image)
        pp["panels"][0].update(image_path=str(image),image_rel="images/"+img.name,width=370,height=870,text="在月台等车。")
        config.write_json_atomic(directory/"project.json",pp)
        lobby.refresh_projects()
        QTest.qWait(100)
        take("lobby-library",win,"深","作品库 → 多集长名称")
        card=lobby.cards[label]
        win.activateWindow()
        QTest.qWait(70)
        lobby.edit_search.setFocus()
        card.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.qWait(65)
        tip=next((v for v in app.topLevelWidgets() if v.isVisible() and v.windowType()==Qt.WindowType.ToolTip),None)
        if tip: take("card-tooltip",tip,"深","长作品名 → Tab 聚焦 → 完整名称")
        else:
            # Native Windows tooltip widgets can disappear at activation. Reproduce the actual focus event.
            from PyQt6.QtCore import QEvent
            from PyQt6.QtGui import QFocusEvent
            card.focusInEvent(QFocusEvent(QEvent.Type.FocusIn,Qt.FocusReason.TabFocusReason))
            QTest.qWait(30)
            tip=next((v for v in app.topLevelWidgets() if v.isVisible() and v.windowType()==Qt.WindowType.ToolTip),None)
            if tip: take("card-tooltip",tip,"深","长作品名 → 控件真实键盘 focusInEvent")
            else: errors.append(["card-tooltip","键盘聚焦后未找到完整名称的工具提示",card.focus_label.text(),card.focus_label.full_text])
        QToolTip.hideText()
        menu("search-context","大厅 → 搜索框右键",lambda:context(lobby.edit_search),"深")
        lobby.edit_search.setText("不匹配的测试字串")
        take("lobby-no-match",win,"深","搜索 → 无结果")
        lobby.edit_search.clear()
        QTest.qWait(50)
        def all_menus(parent,prefix,origin):
            for idx,b in enumerate(parent.findChildren(QPushButton)):
                if b.menu() and b.isVisibleTo(parent):
                    menu(f"{prefix}-menu{idx}",origin+" → "+(b.text() or b.accessibleName()), b.showMenu,
                         "深" if prefix.startswith("lobby") else "浅")
        all_menus(lobby,"lobby","大厅")
        def translator(d,k,theme):
            combos=d.findChildren(QComboBox)
            preset=next((c for c in combos if c.findData("local_fast")>=0),None)
            if preset:
                for value,mode in (("local_fast","local"),("zhipu_free","cloud")):
                    i=preset.findData(value)
                    if i>=0:
                        preset.setCurrentIndex(i)
                        inspect_window(k+"-"+mode,d,theme,"翻译引擎 → "+preset.currentText())
            if hasattr(d,"_on_test_fail"):
                for state,fn in (("error",lambda:d._on_test_fail("临时测试源连接失败")),
                                 ("empty",lambda:d._on_test_ok({"elapsed_sec":1,"bubbles":[]})),
                                 ("success",lambda:d._on_test_ok({"elapsed_sec":1,"bubbles":[
                                     {"left":1,"top":2,"right":30,"bottom":40,"src":"안녕","zh":"你好"}]}))):
                    fn()
                    take(k+"-"+state,d,theme,"测试连接 → 确定性结果回调 "+state)
            for name,edit in (("address",d.edit_url),("glossary",d.txt_glossary)):
                menu(k+"-"+name+"-context","翻译设置 → "+name+" 右键",lambda:context(edit),theme)
        modal("lobby-translator","大厅 → 工具 → 翻译设置",lobby._open_translator_settings,"深",
              lambda d:translator(d,"lobby-translator","深"))
        def episode(d):
            all_menus(d,"lobby-episode","分集")
            ep=lobby._series_map[label][0]
            for key, call in (("add",d._create_next_episode),("rename",lambda:d._rename(ep)),("remove",lambda:d._delete_ep(ep))):
                modal("episode-"+key,"分集 → "+key,call,"深")
        modal("episodes","大厅 → 多集封面",lambda:lobby._on_card_open(label),"深",episode)
        for key, call in (("new",lobby.create_new_series_dialog),("add",lambda:lobby._on_add_episode(label)),
                          ("rename",lambda:lobby._on_rename_series(label)),("remove",lambda:lobby._on_delete_series(label))):
            modal("lobby-"+key,"大厅 → 作品管理 "+key,call,"深")
        with patch.object(QFileDialog,"getOpenFileName",return_value=(str(wav),"")):
            modal("lobby-trim","大厅 → 工具 → 剪气口 → 测试 WAV",lobby._standalone_audio_trim,"深")
        with patch.object(QFileDialog,"getOpenFileNames",return_value=([str(img)],"")), patch.object(QDesktopServices,"openUrl",return_value=True):
            modal("lobby-images","大厅 → 工具 → 图像处理结果",lobby._standalone_desensitize,"深")
        with patch.object(QFileDialog,"getOpenFileName",return_value=(str(sub),"")):
            modal("lobby-invalid-handoff","大厅 → 导入损坏的临时包",lobby._import_handoff,"深")
        with patch("desktop.lobby_pane.restore_latest",side_effect=OSError("验收模拟读取失败")):
            modal("lobby-restore-error","大厅 → 恢复最近删除 → 读取失败",lobby._restore_deleted,"深")
        templates(lobby,"lobby_pane.py")
        templates(lobby,"lobby_pane.py",file_dialogs=True)
        lobby._restore_deleted()
        take("lobby-status",win,"深","大厅 → 恢复最近删除 → 空回收站反馈")
        c=win.updater
        c.release=SimpleNamespace(version="1.2.0", notes="离线验收说明。\n修复文本显示。")
        c.installable=True
        c.notes()
        inspect_window("release-notes",c.notes_box,"深","大厅 → 更新说明")
        reader=c.notes_box.findChild(QTextEdit)
        reader.setFocus(Qt.FocusReason.TabFocusReason)
        reader.selectAll()
        take("notes-selection",c.notes_box,"深","更新说明 → 只读正文全选")
        menu("notes-context","更新说明 → 只读正文右键",lambda:context(reader),"深")
        c.notes_box.close()
        c.receipt={"version":"1.1.0","notes":"本机已安装版本的更新说明。"}
        c.notes(installed=True)
        inspect_window("installed-notes",c.notes_box,"深","大厅 → 当前版本更新记录")
        c.notes_box.close()
        for key,txt,n,total in (("download","正在下载更新包",26424115,41943040),("checking","正在校验",0,0),
                                ("waiting","等待当前任务完成",0,0),("saving","正在保存工作区",0,0),("installing","正在安装",0,0)):
            c._progress(txt,n,total)
            take("progress-"+key,c.progress_box,"深","大厅 → 更新进度 → "+txt)
            if hasattr(c,"percent"):
                rows[-1]["progress_percent"]=dict(text=c.percent.text(),visible=c.percent.isVisible(),
                    text_inside_bar=c.bar.isTextVisible(),label=c.percent.geometry().getRect(),bar=c.bar.geometry().getRect())
        c._fail("验收模拟更新失败，点击重试")
        take("update-failed",win,"深","更新 → 失败可重试侧栏")
        win._enter_project(pp["id"])
        QTest.qWait(250)
        board,browser=win.storyboard_pane,win.browser_pane
        assert board and browser
        browser._export_dir=str(root/"整话导出")
        web=browser.tabs.currentWidget()
        loaded=[]
        web.loadFinished.connect(loaded.append)
        web.setUrl(QUrl(f"http://127.0.0.1:{server.server_port}/reader"))
        for _ in range(100):
            QTest.qWait(25)
            if loaded: break
        assert loaded and loaded[-1],"本地验收章节没有载入"
        write("renderer.json",dict(type=web.metaObject().className(),requested=os.environ.get("COMICSTUDIO_BROWSER")))
        take("workspace",win,"浅","大厅 → 打开分集 → 本地 HTTP 章节及分镜")
        if hasattr(web,"createStandardContextMenu"):
            # This Chromium content menu belongs to the compatibility view. ChromeView has no Qt content menu.
            target=web.focusProxy() or web
            QTest.mouseClick(target,Qt.MouseButton.RightButton,Qt.KeyboardModifier.NoModifier,QPoint(50,50))
            QTest.qWait(150)
            popup=app.activePopupWidget()
            if isinstance(popup,QMenu):
                take("web-context",popup,"浅","兼容浏览器 → 网页右键")
                popup.close()
            else:
                standard=web.createStandardContextMenu()
                if standard:
                    menu("web-context","兼容浏览器 → 网页标准右键菜单（实际控件工厂）",
                         lambda:standard.exec(web.mapToGlobal(QPoint(50,50))),"浅")
        win._toggle_left_pane()
        take("workspace-single",win,"浅","工作台 → 收起采集面板")
        win._toggle_left_pane()
        menu("address-context","工作台 → 地址栏右键",lambda:context(browser.url_edit),"浅")
        inspect_window("board",board,"浅","分镜工作台 → 工程、批量运镜与转场下拉")
        all_menus(board,"board","工作台")
        all_menus(win.statusBar(),"logs","工作台 → 状态栏")
        modal("browser-translator","工作台 → 看翻 → 设置",browser.open_translator_settings,"浅",
              lambda d:translator(d,"browser-translator","浅"))
        modal("auto-scroll","工作台 → 网页滚屏切整话",browser.start_auto_scroll_capture,"浅")
        js=web.page()
        def scrolled(_script,callback): callback({"scrollTop":540,"vh":600,"height":4200})
        with patch.object(js,"runJavaScript",side_effect=scrolled):
            modal("translate-start","工作台 → 译整话 → 已滚动的章节 → 取消",browser.start_kanfan_chapter,"浅")
        def first_inspection(script,callback=None):
            if script==browser_pane._JS_INSPECT_PAGE:
                callback({"scrollTop":540,"vh":600,"height":4200})
        with patch.object(js,"runJavaScript",side_effect=first_inspection):
            browser.start_kanfan_chapter(from_top=False)
            take("translate-banner",browser,"浅","整话翻译 → 准备画面；以离线样本暂停图像提取")
            browser.stop_kanfan_chapter(return_to_start=False,finished=False)
        with patch.object(browser,"_on_scroll_inspected",return_value=None):
            QTimer.singleShot(100,lambda:app.activeModalWidget().accept())
            browser.start_auto_scroll_capture()
            take("scroll-banner",browser,"浅","网页切整话 → 准备采集；暂停网页读取")
            browser._finish_auto_scroll(cancelled=True)
            browser._start_scroll_save_chapter(web,keep_translation=False)
            take("save-banner",browser,"浅","滚屏保存整话 → 准备采集；暂停网页读取")
            browser._finish_auto_scroll(cancelled=True)
        modal("bookmark-name","工作台 → 收藏当前网址",browser._add_current_bookmark,"浅")
        menu("save-chapter-menu","工作台 → 存整话右键",lambda:browser._open_save_chapter_menu(QPoint(2,2)),"浅")
        browser.custom_bookmarks=[{"title":"临时章节","url":web.url().toString()}]
        browser._rebuild_bookmark_bar()
        bookmark=next(b for b in browser.findChildren(QPushButton) if "临时章节" in b.text())
        menu("bookmark-menu","工作台 → 自定义书签右键",lambda:bookmark.customContextMenuRequested.emit(QPoint(2,2)),"浅")
        modal("saved-chapter","存整话 → 完成反馈",lambda:browser._on_chapter_export_done({"mode":"local_images","raw_count":2}),"浅")
        modal("failed-chapter","存整话 → 失败反馈",lambda:browser._on_chapter_export_failed("验收模拟读取失败"),"浅")
        row=board.row_widgets[pp["panels"][0]["id"]]
        row.txt_script.setFocus(Qt.FocusReason.TabFocusReason)
        row.txt_script.selectAll()
        take("script-selection",row,"浅","工作台 → 选中第 1 镜 → 文案全选")
        for key,call in (("keyframe",row._pick_keyframe),("effect",row._pick_effect),("transition",row._pick_transition),
                         ("sfx",row._pick_sfx),("script-context",lambda:context(row.txt_script)),("export-menu",board._open_export_extra_menu)):
            menu("board-"+key,"工作台 → 分镜/导出 → "+key,call,"浅")
        board.master_audio_path=str(wav)
        for key,call in (("framing",row._edit_subject),("new-project",board._new_project),("rename-project",board._rename_project),
                         ("cleanup",board._batch_auto_clean),("upscale",board._batch_upscale),("trim",board._trim_master_audio_dialog),
                         ("tts",board._batch_generate_tts),("director",board._smart_direct_dialog),("jianying",board._export_jianying_dialog),
                         ("import-draft",board._import_jianying_draft_dialog),("cover",board._generate_cover_dialog),("mp4",board._export_mp4_dialog)):
            modal("board-"+key,"工作台 → "+call.__name__,call,"浅")
        with patch.object(QFileDialog,"getOpenFileName",return_value=(str(sub),"")):
            modal("subtitle-mode","分镜 → 解析字幕 → 非空工程导入方式",board._import_srt_subtitles,"浅")
        def eraser(d):
            modal("eraser-empty-mask","擦除 → 无遮罩执行",d._run_inpaint,"浅")
            d._set_busy(True)
            take("eraser-busy",d,"浅","擦除 → 操作中禁用工具栏")
            d._set_busy(False)
            templates(d,"eraser_dialog.py")
        modal("eraser","分镜 → 擦除",lambda:board._erase_row(pp["panels"][0]["id"]),"浅",eraser)
        with patch.object(QFileDialog,"getOpenFileNames",return_value=([str(img)],"")):
            browser.open_local_comic_tab()
        take("local-reader",browser,"浅","左栏 → 打开本地漫画")
        for key,start,overlay in (("snip",browser.start_snip,browser.snip_overlay),("snap",browser.start_smart_snap,browser.snap_overlay)):
            start()
            QTest.qWait(150)
            take(key,overlay,"内容遮罩","工作台 → 本地页 → "+key)
            browser.cancel_active_capture_if_any()
        def review(d):
            if d.cards:
                d._batch_select("none")
                take("slice-none",d,"浅","切格筛选 → 全不选")
                d._batch_select("all")
                take("slice-selected",d,"浅","切格筛选 → 全选")
                modal("slice-preview","切格 → 双击预览",lambda:d._preview_panel(0),"浅")
        modal("slice-review","本地漫画 → 切整话 → 筛选",browser.start_auto_scroll_capture,"浅",review)
        finish=threading.Event()
        def background(msg,count,update_row):
            msg("本地验收任务")
            count(3,5)
            finish.wait(4)
            return "验收任务已结束"
        board._run_bg("audit",background,modifies_project=False)
        try:
            QTest.qWait(100)
            take("board-busy",win,"浅","工作台 → 本地后台任务 3/5 → 禁用编辑与进度")
        finally: finish.set()
        for _ in range(40):
            if not board.has_running_task(): break
            QTest.qWait(25)
        for file,owner in (("browser_pane.py",browser),("storyboard_pane.py",board),("chrome_view.py",browser)):
            templates(owner,file)
            templates(owner,file,file_dialogs=True)
        with patch.object(win.workspace,"finish",side_effect=lambda done:done("验收模拟写入失败")):
            win._return_to_lobby()
            take("workspace-save-failed",win,"浅","工作台 → 返回大厅 → 模拟保存失败，保留编辑窗口")
        win._return_to_lobby()
        for _ in range(70):
            if not win.workspace: break
            QTest.qWait(30)
        assert win.stack.currentWidget() is lobby and not win.workspace
        take("lobby-return",win,"深","保存成功 → 返回大厅")

    class Window(main_app.ComicStudioMainWindow):
        def connect_updates(self):
            super().connect_updates()
            QTimer.singleShot(220,self.audit)
        def audit(self):
            try: exercise(self)
            except Exception: errors.append(["audit",traceback.format_exc()]); traceback.print_exc()
            finally:
                save_logs()
                if self.workspace: self._dispose_workspace()
                QTimer.singleShot(180, QApplication.instance().quit)

    with patch.object(main_app,"ComicStudioMainWindow",Window), patch.object(UpdateController,"_startup",lambda self:None):
        try: main_app.main()
        finally:
            server.shutdown()
            server.server_close()
    return bool(errors)


if __name__ == "__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--extended",action="store_true",help="Open each standard message/file dialog template with sample arguments.")
    opts=ap.parse_args()
    os.environ.setdefault("COMICSTUDIO_BROWSER","qt")
    with tempfile.TemporaryDirectory(prefix="comic-window-audit-",ignore_cleanup_errors=True) as temp:
        sys.exit(run(opts.out.resolve(),Path(temp),opts.extended))
