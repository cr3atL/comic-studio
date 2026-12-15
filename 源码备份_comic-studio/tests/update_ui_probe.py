"""Two frozen Qt programs, real UpdateController, one click, local HTTPS-free fixture.

Run from the source directory: python tests/update_ui_probe.py. All binaries, keys,
project data, events and screenshots are created under a new system temp directory.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))


def fixture(version):
    import comicstudio_version
    import portable_update as u
    from PyQt6.QtCore import QTimer
    from PyQt6.QtGui import QFontDatabase, QImage
    from PyQt6.QtWidgets import QApplication, QTextEdit
    comicstudio_version.APP_VERSION = version
    from desktop import main_app
    from engines.mp4_exporter import export_mp4_video
    from engines.project_store import create_project

    root = Path(sys.executable).parent
    data = root / "自定义数据"
    u.API = os.environ["COMIC_TEST_RELEASE_SOURCE"]
    u.asset_credential = lambda: "test-read-only"
    def event(text):
        with (root / "events.txt").open("a", encoding="utf-8") as out:
            out.write(text + "\n")

    class ObservedWindow(main_app.ComicStudioMainWindow):
        def connect_updates(self):
            # The offscreen platform has no native Windows font discovery.
            font_dir = Path(os.environ["SystemRoot"]) / "Fonts"
            for font in ("msyh.ttc", "msyhbd.ttc"):
                if (font_dir / font).is_file():
                    QFontDatabase.addApplicationFont(str(font_dir / font))
            super().connect_updates()
            self.clicked = False
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.observe)
            self.timer.start(100)
            self.last = None
            QTimer.singleShot(60000, lambda: QApplication.instance().exit(3))
            event("lobby " + version)

        def observe(self):
            c = self.updater
            status = self.lobby_pane.update_button.toolTip()
            if status and self.last != status:
                self.last = status
                event("status " + status)
            if not self.clicked and version == "1.1.0" and c.phase == "idle" and c.release:
                self.clicked = True
                event("one click")
                self.lobby_pane.update_button.click()
                self.start_export()
            box = c.notes_box
            if box and box.isVisible():
                event("notes " + box.findChild(QTextEdit).toPlainText())
                assert self.stack.currentWidget() is self.lobby_pane
                box.grab().save(str(root / "notes.png"))
                box.close()
                if (root / "replay").exists():
                    event("recalled offline")
                    pf = next((data / "projects").glob("*/project.json"))
                    self._enter_project(pf.parent.name)
                    board = self.storyboard_pane
                    assert board.selected_panel_id == board.project["panels"][1]["id"]
                    local = self.browser_pane.tabs.currentWidget()
                    assert Path(local.image_paths[0]) == pf.parent / "images/page.png" and local.zoom == 1.1
                    event("episode restored")
                    self._return_to_lobby()
                QTimer.singleShot(500, lambda: QApplication.instance().exit(0))
            elif (root / "replay").exists() and c.receipt and not self.clicked:
                self.clicked = True
                event("manual recall")
                self.lobby_pane.notes_button.click()

        def start_export(self):
            p = create_project(data / "projects", "更新验收 - 第 01 集", "更新验收")
            pid = p["id"]
            directory = data / "projects" / pid
            image = QImage(600, 1100, QImage.Format.Format_RGB32)
            image.fill(0xff336655)
            assert image.save(str(directory / "images" / "page.png"))
            for row in p["panels"]:
                row.update(image_rel="images/page.png", image_path=str(directory / "images/page.png"), duration=2)
            (directory / "project.json").write_text(json.dumps(p), encoding="utf-8")
            record = {"version": 1, "project_id": pid, "browser": {"active": 0, "tabs": [
                {"kind":"local", "images":[{"relative":"images/page.png"}], "zoom":1.1}]}}
            (directory / "workspace.json").write_text(json.dumps(record), encoding="utf-8")
            self._enter_project(pid)
            board = self.storyboard_pane
            board._select_row(p["panels"][1]["id"])
            def render(progress, count, row_updated):
                event("export running")
                export_mp4_video(board.project["panels"], str(data / "result.mp4"),
                                 default_duration=2, include_subtitles=False,
                                 ffmpeg_exe=board.cfg["ffmpeg_exe"])
                event("export complete")
                return "MP4 导出完成"
            board._run_bg("mp4-export", render, modifies_project=False)

        def _save_for_install(self, done):
            def saved(error):
                event("save error " + error if error else "saved")
                done(error)
            super()._save_for_install(saved)

        def _quit_for_install(self):
            event("old exited")
            super()._quit_for_install()

    main_app.ComicStudioMainWindow = ObservedWindow
    return main_app.main()


def main():
    from Crypto.PublicKey import RSA
    import portable_update as u
    from rebuild_portable import build_launcher, rebuild
    from release_assets import build
    from test_portable_update import test_source, wait_for

    scratch = Path(tempfile.mkdtemp(prefix="comic-qt-update-"))
    root = scratch / "中文 便携"
    root.mkdir()
    fixture_source = Path(__file__).read_text(encoding="utf-8").split("\ndef main():")[0]
    # The frozen main is loaded from its embedded archive, independent of cwd or Git.
    fixture_source = fixture_source.replace('SOURCE = Path(__file__).resolve().parents[1]', 'SOURCE = Path(sys.executable).parent')
    key = RSA.generate(3072)
    pub = scratch / "test.pub"
    pub.write_bytes(key.public_key().export_key())
    program = scratch / "program"
    program.mkdir()
    build_launcher(pub, program / u.LAUNCHER)
    original = SOURCE.parent / "漫创工坊.exe.v10-original.bak"
    for version, directory in (("1.1.0", root), ("1.2.0", program)):
        entry = scratch / (version + ".py")
        entry.write_text(fixture_source + f"\nsys.exit(fixture('{version}'))\n", encoding="utf-8")
        rebuild(original, directory / u.APP, entry=entry)
    shutil.copy2(program / u.LAUNCHER, root / u.LAUNCHER)
    shutil.copytree(SOURCE.parent / "_internal", root / "_internal")
    data = root / "自定义数据"
    (data / "projects").mkdir(parents=True)
    (data / "自备素材.bin").write_bytes(b"sentinel")
    settings = json.dumps({"data_dir": str(data)})
    (root / "settings.json").write_text(settings, encoding="utf-8")
    shutil.copytree(SOURCE.parent / "tools/ffmpeg", root / "tools/ffmpeg")
    dist = scratch / "release"
    notes = "这是测试 Release 的真实更新记录。"
    build(program, dist, key, "1.2.0", notes, "fixture-head")
    print(scratch, flush=True)
    def events():
        path = root / "events.txt"
        return path.read_text(encoding="utf-8") if path.exists() else ""
    with test_source(dist, "1.2.0", notes) as (_server, url):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", COMIC_TEST_RELEASE_SOURCE=url)
        # The frozen client and launcher must not depend on Python, Git, or gh on PATH.
        env["PATH"] = os.path.join(os.environ["SystemRoot"], "System32")
        subprocess.run([root / u.LAUNCHER], cwd=root, env=env, check=True, timeout=15)
        wait_for(lambda: "notes " + notes in events(), 90)
    time.sleep(1)
    before_replay = events()
    assert before_replay.count("one click") == 1
    for marker in ("export running", "等待当前任务完成", "export complete", "saved", "old exited", "lobby 1.2.0", "notes " + notes):
        assert marker in before_replay, marker
    assert (data / "自备素材.bin").read_bytes() == b"sentinel"
    assert (root / "settings.json").read_text(encoding="utf-8") == settings
    assert (data / "result.mp4").stat().st_size > 1024
    project = next((data / "projects").glob("*/project.json"))
    workspace = json.loads(project.with_name("workspace.json").read_bytes())
    assert workspace["storyboard"]["selected"] == json.loads(project.read_bytes())["panels"][1]["id"]
    assert workspace["browser"]["tabs"][0]["images"][0] == {"relative": "images/page.png"}
    (root / "replay").touch()
    subprocess.run([root / u.LAUNCHER, "--ui-probe"], cwd=root, env=env, check=True, timeout=30)
    wait_for(lambda: "recalled offline" in events(), 15)
    assert events().count("manual recall") == 1
    wait_for(lambda: "episode restored" in events(), 10)
    time.sleep(1)
    # An actual v1.0-style overlay starts at the public entry and displays the
    # signed local notes on first launch, with the fixture release source offline.
    migration = scratch / "首次迁移"
    migration.mkdir()
    with zipfile.ZipFile(dist / u.asset_names("1.2.0")[3]) as archive:
        archive.extractall(migration)
    shutil.copytree(root / "_internal", migration / "_internal", copy_function=os.link)
    (migration / "自定义数据/projects").mkdir(parents=True)
    subprocess.run([migration / u.LAUNCHER, "--ui-probe"], cwd=migration, env=env, check=True, timeout=30)
    wait_for(lambda: (migration / "notes.png").exists(), 15)
    for large_copy in (root / "_internal", migration / "_internal", root / "tools"):
        target = u.safe_path(large_copy)
        if not target.is_relative_to(scratch.resolve()):
            raise ValueError("测试副本路径越界")
        shutil.rmtree(target)
    print("PASS frozen one-click, task wait, save/exit/restart, confirmed notes, offline recall and first migration", flush=True)


if __name__ == "__main__":
    main()
