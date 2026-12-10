"""Render the separate Flask client and observe the launcher's native failure dialog."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import zipfile

from window_theme_audit import SOURCE
from window_theme_native import observe_dialog


def audit(out, root):
    from PyQt6.QtCore import QTimer,QUrl
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication,QDialog
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from PyQt6.QtWebEngineCore import QWebEngineProfile,QWebEnginePage
    from werkzeug.serving import make_server
    import config
    config.SETTINGS_FILE=str(root/"settings.json")
    config.DEFAULT_SETTINGS.update(data_dir=str(root),jianying_drafts_dir=str(root))
    import app as legacy
    from PIL import Image
    project=legacy._ensure_default_project()[0]
    picture=Path(legacy._project_dir(project["id"]))/"images"/"sample.png"
    Image.new("RGB",(240,360),"#a4c7bc").save(picture)
    panel=legacy._add_panel_record(project,str(picture),text="临时工程验收")
    legacy._save_project(project)
    server=make_server("127.0.0.1",0,legacy.app)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    print("临时 Flask 工程已启动",flush=True)
    q=QApplication([sys.executable])
    view=QWebEngineView()
    # An unnamed off-the-record profile keeps this old web client out of the user's profile.
    profile=QWebEngineProfile(view)
    page=QWebEnginePage(profile,view)
    view.setPage(page)
    view.resize(1360,768)
    view.show()
    def wait(test):
        for _ in range(200):
            QTest.qWait(30)
            if test(): return
        raise RuntimeError("等待页面或弹窗超时")
    def js(expression):
        result=[]
        page.runJavaScript(expression,result.append)
        wait(lambda:result)
        return result[0]
    def painted():
        # WebEngine updates the DOM before the compositor supplies the new Qt frame.
        js("window.auditPainted=false;requestAnimationFrame(()=>requestAnimationFrame(()=>window.auditPainted=true))")
        wait(lambda:js("window.auditPainted"))
        QTest.qWait(250)
    records=[]
    def add(item):
        records.append(item)
        print(item.get("key") or item.get("title"),flush=True)
        (out/"external.json").write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding="utf-8")
    loaded=[]
    view.loadFinished.connect(loaded.append)
    view.setUrl(QUrl(f"http://127.0.0.1:{server.server_port}/"))
    wait(lambda:loaded)
    assert loaded[-1]
    wait(lambda:js("document.getElementById('projectSelect').value") or False)
    tabs=js("Array.from(document.querySelectorAll('.nav-item[data-tab]'),e=>e.dataset.tab)")
    for key in tabs:
        nav=f"document.querySelector('.nav-item[data-tab={key}]')"
        js(nav+".click()")
        assert js("document.querySelector('.tab-panel.active').id")=="tab-"+key
        painted()
        shot="legacy-"+key+".png"
        assert view.grab().save(str(out/shot))
        add(dict(kind="Flask 页面内标签",key=key,title=js(nav+".innerText"),screenshot=shot,
                 body_background=js("getComputedStyle(document.body).backgroundColor")))
    for key,code in (
        ("new-project","document.getElementById('btnNewProject').click()"),
        ("paste-script","document.getElementById('btnImportScript').click()"),
        ("delete-project","document.getElementById('btnDelProject').click()"),
        ("delete-panel",f"deletePanel({json.dumps(panel['id'])})"),
    ):
        seen=[]
        def capture():
            dialog=q.activeModalWidget()
            if isinstance(dialog,QDialog):
                shot="legacy-"+key+".png"
                assert dialog.grab().save(str(out/shot))
                add(dict(kind="网页 JavaScript 的浏览器对话框",key=key,widget=dialog.metaObject().className(),
                         title=dialog.windowTitle(),screenshot=shot))
                seen.append(True)
                dialog.reject()
        QTimer.singleShot(200,capture)
        page.runJavaScript(code)
        wait(lambda:seen)
    from engines.handoff import export_handoff_zip
    package=root/"验收交接包.zip"
    export_handoff_zip(project,str(package),project_dir=legacy._project_dir(project["id"]))
    html=root/"分镜图文对照表.html"
    with zipfile.ZipFile(package) as archive: html.write_bytes(archive.read(html.name))
    loaded.clear()
    view.setUrl(QUrl.fromLocalFile(str(html)))
    wait(lambda:loaded)
    assert loaded[-1]
    for key,action in (("table","document.querySelector('tbody tr') !== null"),
                       ("lightbox","document.querySelector('tbody img').click();document.getElementById('lb').classList.contains('show')"),
                       ("completed","document.getElementById('lb').click();document.querySelector('tbody input[type=checkbox]').click();document.querySelector('tbody tr').classList.contains('is-done')")):
        assert js(action),key
        shot="handoff-"+key+".png"
        painted()
        rendered=view.grab()
        tone=rendered.toImage().pixelColor(round(60*rendered.devicePixelRatio()),round(250*rendered.devicePixelRatio())).lightness()
        assert (tone<80)==(key=="lightbox"),(key,tone)
        assert rendered.save(str(out/shot))
        add(dict(kind="交接包内的独立离线 HTML",key=key,screenshot=shot,body_background=js("getComputedStyle(document.body).backgroundColor")))
    view.close()
    server.shutdown()
    server.server_close()
    # This isolated launcher deliberately lacks the companion app. No update/installation is run.
    src=SOURCE/"update_launcher.cs"
    compiler=Path(os.environ["SystemRoot"])/"Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    binary=root/"故障提示验收.exe"
    subprocess.run([compiler,"/nologo","/target:winexe","/platform:x64","/reference:System.Web.Extensions.dll",
                    "/reference:System.Windows.Forms.dll","/out:"+str(binary),str(src)],check=True)
    proc=subprocess.Popen([binary],cwd=root)
    try:
        native=observe_dialog("漫创工坊",lambda:proc.wait(timeout=15),out/"launcher-warning.png",pid=proc.pid)
        assert native.get("win32_class") and proc.returncode==1,native
        add(dict(kind="独立更新启动器；临时目录缺少主程序",exit_code=proc.returncode,
                 source_sha256=hashlib.sha256(src.read_bytes()).hexdigest(),**native))
    finally:
        if proc.poll() is None: proc.terminate()


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out",type=Path,required=True)
    opts=ap.parse_args()
    opts.out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="comic-external-windows-",ignore_cleanup_errors=True) as tmp:
        audit(opts.out.resolve(),Path(tmp))
