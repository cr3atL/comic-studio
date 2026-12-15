"""Run from the source directory with Python 3.12 and PyCryptodome on Windows."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib import error, request

from Crypto.PublicKey import RSA
import portable_update as u
from publish_release import draft_release
from rebuild_portable import build_launcher
from release_assets import build, verify_bundle


def wait_for(predicate, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError("Timed out waiting for " + str(predicate))


class SourceServer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.history.append((self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
        status, body = self.server.routes.get(self.path, (404, b"{}"))
        if self.server.private and not self.headers.get("Authorization"):
            status, body = 404, {}
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if status == 429:
            self.send_header("Retry-After", "60")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def test_source(directory=None, version="1.2.0", notes="真实的测试更新说明。"):
    server = ThreadingHTTPServer(("127.0.0.1", 0), SourceServer)
    server.routes = {"": (200, {}), "/": (200, {})}
    server.history = []
    server.private = bool(directory)
    assets = []
    if directory:
        for i, name in enumerate(u.asset_names(version)[:3], 10):
            body = (directory / name).read_bytes()
            assets.append(dict(id=i, size=len(body), name=name, state="uploaded"))
            server.routes[f"/releases/assets/{i}"] = (200, body)
    server.routes["/releases/latest"] = (200, dict(tag_name="v" + version, body=notes, assets=assets))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:" + str(server.server_port)
    try:
        with patch.object(u, "API", url), patch.object(u, "asset_credential", return_value="test-read-only"):
            yield server, url
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


class TransportTests(unittest.TestCase):
    def test_renamed_repository_preserves_installed_launcher_identity(self):
        import publish_release
        self.assertEqual(u.API, "https://api.github.com/repos/cr3atL/comic-studio")
        self.assertEqual(publish_release.REPO, u.GITHUB_REPO)
        self.assertEqual(u.REPO, "cr3atL/comic-studio-v10")

    def test_versions_and_path_boundary(self):
        self.assertGreater(u.version_key("v1.10.0"), u.version_key("v1.9.0"))
        self.assertEqual(u.version_key("v1.0"), (1, 0, 0))
        for name in ("data/projects/x", "settings.json", "../x", "_internal/../x", "_internal/AUX.txt",
                     "_internal/a:ads", "_internal/b\\c", "tools/models/m.pt", u.LAUNCHER):
            self.assertFalse(u.managed(name), name)

    def test_release_states_and_rate_limit(self):
        with test_source() as (server, _url):
            source = u.GithubReleaseSource()
            self.assertEqual(source.check("1.2.0")[1], "已是最新版本")
            self.assertIn("暂无适用", source.check("1.1.0")[1])
            server.routes["/releases/latest"][1]["prerelease"] = True
            self.assertIsNone(source.check("1.1.0")[0])
            server.routes["/releases/latest"] = (404, {})
            self.assertEqual(source.check("1.1.0")[1], "暂无正式版本")
            server.routes["/"] = (404, {})
            with self.assertRaisesRegex(u.UpdateError, "读取权限"):
                source.check("1.1.0")
            server.routes["/releases/latest"] = (429, {})
            with self.assertRaisesRegex(u.UpdateError, "60 秒"):
                source.check("1.1.0")
            with patch.object(u, "asset_credential", return_value=""):
                server.routes["/releases/latest"] = (200, {"tag_name": "v1.0"})
                self.assertEqual(source.check("1.0")[1], "已是最新版本")
                self.assertIsNone(server.history[-1][1])

    def test_redirect_and_bounded_retries(self):
        handler = u.AssetRedirect()
        req = request.Request(u.API, headers={"Authorization": "Bearer test-read-only"})
        target = handler.redirect_request(req, None, 302, "", {}, "https://release-assets.githubusercontent.com/test")
        self.assertNotIn("Authorization", dict(target.header_items()))
        for url in ("http://api.github.com/file", "https://githubusercontent.com.example.org/file"):
            with self.assertRaises(u.UpdateError):
                handler.redirect_request(req, None, 302, "", {}, url)
        source = u.GithubReleaseSource()
        with patch.object(source.opener, "open", side_effect=error.URLError("offline")) as open_url, \
                patch.object(u.time, "sleep"), patch.object(u, "asset_credential", return_value=""):
            with self.assertRaisesRegex(u.UpdateError, "网络"):
                source.check("1.0")
            self.assertEqual(open_url.call_count, 3)


class SaveFailureTests(unittest.TestCase):
    def test_window_destroyed_with_dialogs_and_background_check(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6 import sip
        from PyQt6.QtWidgets import QApplication, QWidget
        from desktop.update_controller import UpdateController
        app = QApplication.instance() or QApplication([sys.executable])
        with tempfile.TemporaryDirectory() as tmp:
            win = QWidget()
            ctrl = UpdateController(win, Mock(), lambda: False, Mock(), Mock(), root=Path(tmp))
            ctrl.receipt = {"version": "1.1.0", "notes": "离线记录"}
            ctrl.notes(installed=True)
            ctrl._progress("正在校验", 0, 0)
            finish = threading.Event()
            events = ctrl._events
            ctrl._run("check", lambda: (finish.wait(5), "offline"))
            sip.delete(win)
            finish.set()
            self.assertEqual(events.get(timeout=5), ("check", (True, "offline")))
            app.processEvents()
            ctrl._saved("关闭后到达的保存结果")

    def test_failed_save_releases_lock_and_resumes_window(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication, QWidget
        from desktop.update_controller import UpdateController
        app = QApplication.instance() or QApplication([sys.executable])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win, lobby = QWidget(), Mock()
            resume, quit_app = Mock(), Mock()
            c = UpdateController(win, lobby, lambda: False, lambda done: done("只读工程"), quit_app,
                                 root=root, handoff_failed=resume)
            c.stage = root / u.STATE / "staging"
            c.stage.mkdir(parents=True)
            c.lock = u.preparation_lock(root)
            c.lock.__enter__()
            c.phase = "waiting"
            c._wait_for_tasks()
            resume.assert_called_once_with()
            quit_app.assert_not_called()
            self.assertIsNone(c.worker)
            self.assertEqual(c.phase, "idle")
            with u.preparation_lock(root):
                self.assertFalse((root / u.STATE / "staging").exists())
            win.close()


class UpdateDialogTests(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6 import sip
        from PyQt6.QtWidgets import QApplication, QWidget
        from desktop.update_controller import UpdateController
        self.app = QApplication.instance() or QApplication([sys.executable])
        self.win = QWidget()
        self.addCleanup(sip.delete, self.win)
        # The main application stylesheet gives other menus a light appearance.
        self.win.setStyleSheet("QMenu {background:#ffffff;color:#1e293b}"
                               "QMenu::item:selected {background:#e0f2fe;color:#0369a1}")
        self.ctrl = UpdateController(self.win, Mock(), lambda: False, Mock(), Mock())

    def test_percentage_outside_bar_and_hidden_when_indeterminate(self):
        c = self.ctrl
        c._progress("正在下载更新包", 26424115, 41943040)
        self.app.processEvents()
        self.assertEqual(c.bar.value(), 63)
        self.assertFalse(c.bar.isTextVisible())
        self.assertEqual(c.percent.text(), "63%")
        self.assertEqual(c.amount.text(), "25.2 MB / 40.0 MB")
        self.assertTrue(c.percent.isVisible())
        self.assertLess(c.bar.geometry().right(), c.percent.geometry().left())
        self.assertLessEqual(abs(c.bar.geometry().center().y() - c.percent.geometry().center().y()), 1)
        c._progress("正在校验", 0, 0)
        self.assertEqual(c.bar.maximum(), 0)
        self.assertFalse(c.percent.isVisible())

    def test_right_click_uses_dark_menu_with_keyboard_selection(self):
        from PyQt6.QtCore import QPoint, Qt, QTimer
        from PyQt6.QtGui import QContextMenuEvent
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QMenu, QTextEdit
        self.ctrl.receipt = {"version": "1.1.0", "notes": "离线更新说明。"}
        self.ctrl.notes(installed=True)
        reader = self.ctrl.notes_box.findChild(QTextEdit)
        results = []

        def inspect_popup():
            popup = self.app.activePopupWidget()
            if not isinstance(popup, QMenu):
                return
            try:
                disabled = next(action for action in popup.actions() if not action.isEnabled() and not action.isSeparator())
                QTest.keyClick(popup, Qt.Key.Key_Down)
                active = popup.activeAction()
                snapshot = popup.grab()
                img, scale = snapshot.toImage(), snapshot.devicePixelRatio()
                disabled_row = popup.actionGeometry(disabled)
                selected_row = popup.actionGeometry(active)
                results.append((active.isEnabled(),
                                img.pixelColor(int((disabled_row.right() - 5) * scale),
                                               int(disabled_row.center().y() * scale)).name(),
                                img.pixelColor(int((selected_row.right() - 5) * scale),
                                               int(selected_row.center().y() * scale)).name()))
            except Exception as exc:
                results.append(exc)
            finally:
                popup.close()

        viewport = reader.viewport()
        point = QPoint(30, 30)
        QTimer.singleShot(30, inspect_popup)
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, viewport.mapToGlobal(point))
        self.app.sendEvent(viewport, event)
        if not results:
            QTest.qWait(60)
        self.assertEqual(results, [(True, "#262b2f", "#395b50")])


class InstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory(prefix="comic-update-tests-")
        cls.addClassCleanup(work.cleanup)
        # Windows TEMP can use an 8.3 alias. Pass the same long path that
        # Process.MainModule.FileName reports for the running fixture.
        cls.temp = Path(work.name).resolve()
        cls.key = RSA.generate(3072)
        pub = cls.temp / "release.pub"
        pub.write_bytes(cls.key.public_key().export_key())
        cls.program = cls.temp / "program"
        cls.program.mkdir()
        build_launcher(pub, cls.program / u.LAUNCHER)
        # Candidate exercises real process, replacement, rollback, and restart.
        # It reports readiness only when explicitly instructed by the fixture.
        code = cls.temp / "candidate.cs"
        code.write_text('''using System; using System.IO; using System.Threading;
class Fixture { static void Main() {
 string id = Environment.GetEnvironmentVariable("COMICSTUDIO_UPDATE_TRIAL");
 if (id == null) { File.AppendAllText("normal-runs", System.Diagnostics.Process.GetCurrentProcess().Id + "\\n"); if (File.Exists("hold-normal")) Thread.Sleep(60000); return; }
 File.WriteAllText("trial-pid", System.Diagnostics.Process.GetCurrentProcess().Id.ToString());
 if (File.Exists("fail-start")) return;
 if (!File.Exists("hold-start")) File.WriteAllText(Path.Combine(".comicstudio-update",id,"confirmed"), "1.2.0");
 Thread.Sleep(File.Exists("hold-start") ? 60000 : 500);
} }''', encoding="utf-8")
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        subprocess.run([compiler, "/nologo", "/target:winexe", "/out:" + str(cls.program / u.APP), code], check=True)
        cls.dist = cls.temp / "release"
        build(cls.program, cls.dist, cls.key, "1.2.0", "真实的测试更新说明。", "test-sha")

    def setUp(self):
        self.work = tempfile.TemporaryDirectory(dir=self.temp)
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name) / "中文 便携目录"
        self.root.mkdir()
        for name in (u.LAUNCHER, u.APP):
            shutil.copy2(self.program / name, self.root / name)
        # PE files can carry trailing bytes. Gives the old version a different hash.
        with (self.root / u.APP).open("ab") as output:
            output.write(b"original version")
        self.before = u.digest(self.root / u.APP)
        self.data = self.root / "自定位置"
        self.data.mkdir()
        self.sentinels = {}
        for rel in ("settings.json", "data/projects/a/project.json", "自定位置/分镜.png",
                    "tools/models/custom.onnx", "assets/user.wav", "导出/成片.mp4"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(rel.encode("utf-8"))
            self.sentinels[p] = u.digest(p)

    def tearDown(self):
        self.assertEqual({p: u.digest(p) for p in self.sentinels}, self.sentinels)
        # A restarted fixture may still own its PE image briefly after Main wrote
        # its observation. Wait on the process handle before deleting the copy.
        import _winapi
        runs = self.root / "normal-runs"
        if runs.exists():
            wait_for(lambda: runs.stat().st_size > 0)
            for pid in map(int, runs.read_text().splitlines()):
                try:
                    handle = _winapi.OpenProcess(0x00100000, False, pid)
                except OSError:
                    continue
                try:
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 5000), 0)
                finally:
                    _winapi.CloseHandle(handle)

    def staged(self):
        with test_source(self.dist) as (server, _url), u.preparation_lock(self.root):
            source = u.GithubReleaseSource()
            release, _ = source.check("1.1.0")
            stages = []
            stage = u.prepare(self.root, release, source, self.data, lambda *s: stages.append(s))
            self.assertTrue(any(n == total and n > 0 for _, n, total in stages))
            self.assertIsNone(server.history[0][1])
            self.assertTrue(all(auth == "Bearer test-read-only" for _, auth, _ in server.history[1:]))
            self.assertEqual(server.history[-1][2], "application/octet-stream")
            return stage

    def worker(self, stage):
        helper = u.external_launcher(self.root)
        self.assertFalse(helper.is_relative_to(self.root))
        # Pass a process handle from an isolated old instance, never a shared app.
        old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        proc = subprocess.Popen([helper, "--install", self.root, stage.name, "1.2.0", self.data, str(old.pid)],
                                cwd=helper.parent)
        try:
            wait_for(lambda: (stage / "ready").exists() or proc.poll() is not None)
        finally:
            old.terminate()
            old.wait()
        return proc

    def record(self):
        return json.loads((self.root / u.STATE / "state.json").read_bytes())

    def test_verified_update_and_migration_bundle(self):
        verify_bundle(self.dist, self.key.public_key(), "1.2.0", "真实的测试更新说明。", "test-sha")
        stage = self.staged()
        self.assertEqual(self.worker(stage).wait(timeout=20), 0)
        receipt = self.record()["installed"]
        self.assertEqual(receipt["notes"], "真实的测试更新说明。")
        self.assertEqual(u.digest(self.root / u.APP), u.digest(self.program / u.APP))
        time.sleep(.6)

    def test_start_failure_restores_old_files_and_restarts(self):
        (self.root / "fail-start").touch()
        stage = self.staged()
        self.assertEqual(self.worker(stage).wait(timeout=20), 2)
        wait_for(lambda: (self.root / "normal-runs").exists())
        self.assertEqual(self.before, u.digest(self.root / u.APP))
        self.assertIsNone(self.record()["installed"])
        self.assertIn("自检", self.record()["failed"]["reason"])

    def test_power_loss_recovery_at_stable_entry(self):
        (self.root / "hold-start").touch()
        stage = self.staged()
        proc = self.worker(stage)
        try:
            marker = self.root / "trial-pid"
            wait_for(lambda: proc.poll() is not None or (marker.exists() and marker.stat().st_size > 0))
            self.assertIsNone(proc.poll(), (stage / "error").read_text(encoding="utf-8")
                              if (stage / "error").is_file() else self.record().get("failed"))
            proc.kill()
            proc.wait()
            # End only the trial child recorded by this test to simulate a reboot.
            pid = int((self.root / "trial-pid").read_text())
            os.kill(pid, 15)
            time.sleep(.3)
            self.assertEqual(self.record()["pending"], stage.name)
            self.assertNotEqual(self.before, u.digest(self.root / u.APP))
            result = subprocess.run([self.root / u.LAUNCHER], timeout=20)
            self.assertEqual(result.returncode, 0)
            wait_for(lambda: (self.root / "normal-runs").exists())
            self.assertEqual(self.before, u.digest(self.root / u.APP))
            self.assertIn("中断", self.record()["failed"]["reason"])
            self.assertIsNone(self.record()["installed"])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_signature_space_path_and_lock_rejections(self):
        with test_source(self.dist) as (server, _url), u.preparation_lock(self.root):
            source = u.GithubReleaseSource()
            release, _ = source.check("1.1.0")
            args = (self.root, release, source, self.data, lambda *_: None)
            with self.assertRaisesRegex(u.UpdateError, "另一实例"), u.preparation_lock(self.root):
                pass
            with patch.object(shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1024, 1024, 0)):
                with self.assertRaisesRegex(u.UpdateError, "空间不足"):
                    u.prepare(*args)
            sig_url = "/releases/assets/12"
            status, sig = server.routes[sig_url]
            server.routes[sig_url] = (status, bytes(len(sig)))
            with self.assertRaisesRegex(u.UpdateError, "签名不符"):
                u.prepare(*args)
            server.routes[sig_url] = (status, sig)
            pkg_url = "/releases/assets/10"
            status, pkg = server.routes[pkg_url]
            server.routes[pkg_url] = (status, bytes(len(pkg)))
            with self.assertRaisesRegex(u.UpdateError, "SHA-256"):
                u.prepare(*args)
        self.assertEqual(self.before, u.digest(self.root / u.APP))

    def test_another_live_application_refuses_handoff(self):
        stage = self.staged()
        (self.root / "hold-normal").touch()
        sibling = subprocess.Popen([self.root / u.APP], cwd=self.root)
        try:
            wait_for(lambda: (self.root / "normal-runs").exists())
            self.assertNotEqual(self.worker(stage).wait(timeout=20), 0)
            self.assertFalse((stage / "ready").exists())
            self.assertIsNone(sibling.poll())
            self.assertEqual(self.before, u.digest(self.root / u.APP))
            self.assertIn("另一实例", self.record()["failed"]["reason"])
        finally:
            sibling.terminate()
            sibling.wait()

    def test_interruption_during_file_replacement(self):
        # Several individually journaled components leave an observable interval
        # strictly between the first replacement and completion of the file set.
        program = self.root.parent / "multi-program"
        shutil.copytree(self.program, program)
        (program / "_internal").mkdir()
        names = [f"_internal/official{i:03d}.dll" for i in range(64)]
        for name in names:
            (program / name).write_bytes(b"official runtime fixture")
        self.dist = self.root.parent / "multi-release"
        build(program, self.dist, self.key, "1.2.0", "真实的测试更新说明。", "test-sha", names)
        stage = self.staged()
        proc = self.worker(stage)
        try:
            wait_for(lambda: (stage / "applied.log").exists())
            proc.kill()
            proc.wait()
            count = len((stage / "applied.log").read_text().splitlines())
            self.assertGreaterEqual(count, 1)
            self.assertLess(count, len(names) + 1)
            self.assertNotEqual(u.digest(self.root / u.APP), self.before)
            self.assertEqual(subprocess.run([self.root / u.LAUNCHER], timeout=20).returncode, 0)
            wait_for(lambda: (self.root / "normal-runs").exists())
            self.assertEqual(u.digest(self.root / u.APP), self.before)
            self.assertTrue(all(not (self.root / name).exists() for name in names))
            self.assertIsNone(self.record()["installed"])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_reparse_point_rejected_before_writing(self):
        import _winapi
        junction = self.root / u.STATE
        _winapi.CreateJunction(str(self.data), str(junction))
        try:
            with self.assertRaisesRegex(u.UpdateError, "目录联接"), u.preparation_lock(self.root):
                pass
            self.assertFalse((self.data / "download.lock").exists())
        finally:
            junction.rmdir()

    def test_draft_upload_redownload_resume_and_corrupt_asset(self):
        remote = self.root / "private-draft"
        remote.mkdir()
        notes, tag = "真实的测试更新说明。", "v1.2.0"
        files = list(self.dist.iterdir())
        extra = self.root / "reviewed-media.zip"
        extra.write_bytes(b"package")
        files.append(extra)
        published, created = [], []
        def gh(args, **kwargs):
            mode = args[2]
            output = ""
            if mode == "view" and not created:
                return subprocess.CompletedProcess(args, 1, "", "release not found")
            if mode == "view":
                assets = [dict(name=p.name, size=p.stat().st_size, id=[f.name for f in files].index(p.name)+1, state="uploaded",
                               digest="sha256:" + u.digest(p), updatedAt="2026-01-01T00:00:00Z")
                          for p in remote.iterdir()]
                output = json.dumps(dict(databaseId=123, isDraft=not published, isPrerelease=False,
                                         tagName=tag, body=notes, assets=assets))
            elif mode == "create":
                self.assertIn("--draft", args)
                created.append(True)
            elif mode == "upload":
                shutil.copy2(args[4], remote)
            elif mode == "download":
                for path in remote.iterdir():
                    shutil.copy2(path, args[-1])
            elif mode == "edit":
                self.assertIn("--latest", args)
                published.append(True)
            return subprocess.CompletedProcess(args, 0, output)
        with patch("publish_release.subprocess.run", side_effect=gh), contextlib.redirect_stdout(io.StringIO()):
            draft_release("fixture-gh", tag, notes, files, False)
            self.assertFalse(published)
            (remote / extra.name).write_bytes(b"corrupt")
            with self.assertRaisesRegex(SystemExit, "复核失败"):
                draft_release("fixture-gh", tag, notes, files, True)
            self.assertFalse(published)
            shutil.copy2(extra, remote)
            draft_release("fixture-gh", tag, notes, files, True)
        self.assertEqual(len(created), 1)
        self.assertEqual(len(published), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
