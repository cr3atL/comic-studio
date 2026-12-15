"""Run from the source directory: python -m unittest discover -s tests -p test_workspace_session.py -v"""
import copy
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QTimer, pyqtSignal
from PyQt6.QtGui import QPixmap, QTextCursor
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QWidget

from comicstudio_version import APP_VERSION
from config import DEFAULT_SETTINGS, write_json_atomic
from desktop.main_app import ComicStudioMainWindow
from engines.project_store import create_project, make_blank_panel, rename_series


class DeferredBrowser(QWidget):
    """Exercise the browser callback boundary with deterministic delays and failures."""
    screenshot_captured = pyqtSignal(QPixmap)
    status_message = pyqtSignal(str)

    def __init__(self, profile_dir, parent, *, import_batch, data_dir, project_id):
        super().__init__(parent)
        self.profile_dir = profile_dir
        self.busy = False
        self.defer = False
        self.closed = False
        self.callbacks = []

    def restore_workspace(self, state):
        self.state = copy.deepcopy(state)

    def snapshot_workspace(self, callback):
        state = copy.deepcopy(self.state)
        if self.defer:
            self.callbacks.append(lambda: callback(state))
        else:
            QTimer.singleShot(0, lambda: callback(state))

    def has_running_task(self):
        return self.busy

    def owned_process_ids(self):
        return []

    def reload_translator_settings(self):
        pass

    def close_workspace(self):
        self.closed = True


def wait_until(predicate, timeout=5000):
    deadline = time.monotonic() + timeout / 1000
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for workspace operation")
        QTest.qWait(10)


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setApplicationVersion(APP_VERSION)
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="分集恢复-")
        self.addCleanup(temp.cleanup)
        seed = Path(temp.name) / "原件"
        self.root = Path(temp.name) / "便携副本" / "projects"
        self.ids = []
        for name in ["A", "B"]:
            doc = create_project(seed, f"连载 - {name}", "连载")
            doc["panels"] = [make_blank_panel(f"{name}镜头文案😀{i}") for i in range(18)]
            self.ids.append(doc["id"])
            write_json_atomic(seed / doc["id"] / "project.json", doc)
        shutil.copytree(seed, self.root)
        cfg = {**DEFAULT_SETTINGS, "data_dir": str(self.root.parent)}
        for module in ("config", "desktop.storyboard_pane", "desktop.lobby_pane"):
            self.enterContext(patch(module + ".load_settings", return_value=cfg))
        self.enterContext(patch("desktop.main_app.BrowserPane", DeferredBrowser))
        self.windows = []
        self.addCleanup(self.cleanup_windows)
        self.win = self.window()

    def window(self):
        win = ComicStudioMainWindow()
        self.windows.append(win)
        ready = []
        win.startup_ready.connect(lambda: ready.append(True))
        win.resize(1360, 768)
        win.show()
        wait_until(lambda: ready)
        self.assertIs(win.stack.currentWidget(), win.lobby_pane)
        return win

    def cleanup_windows(self):
        for win in self.windows:
            if win.workspace:
                if win.workspace.leaving:
                    wait_until(lambda: not win.workspace or not win.workspace.leaving)
                if win.workspace:
                    win.browser_pane.defer = win.browser_pane.busy = False
                    win._return_to_lobby()
                    wait_until(lambda: win.workspace is None)
            win.close()
            win.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def open(self, index):
        pid = self.ids[index]
        self.win.lobby_pane.open_project_requested.emit(pid)
        wait_until(lambda: self.win.workspace and self.win.workspace.pid == pid)
        QTest.qWait(15)
        return self.win.storyboard_pane

    def document(self, pid, name="project.json"):
        return json.loads((self.root / pid / name).read_text(encoding="utf-8"))

    def place(self, index):
        board = self.win.storyboard_pane
        rows = board.project["panels"]
        selected = rows[12-index*3]["id"]
        row = board.row_widgets[selected]
        row.txt_script.setFocus()
        board._select_row(selected)
        cursor = row.txt_script.textCursor()
        cursor.setPosition(1 + index)
        cursor.setPosition(4 + index, QTextCursor.MoveMode.KeepAnchor)
        row.txt_script.setTextCursor(cursor)
        top = board.row_widgets[rows[3+index*2]["id"]]
        board.scroll.verticalScrollBar().setValue(top.y() + 17)
        state = board.workspace_position()
        self.assertEqual(state["top"], top.panel_id)
        self.assertEqual(state["offset"], 17)
        self.assertEqual(state["selected"], selected)
        self.win.browser_pane.state = {"current": index, "tabs": [
            {"url": "https://example.invalid/同一章", "y": 400 + index * 750, "zoom": 1 + index / 4},
            {"files": ["images/A.png", "images/B.png"], "image": index, "offset": 17 + index}]}
        return state, copy.deepcopy(self.win.browser_pane.state)

    def test_two_episodes_window_close_rename_cold_start(self):
        saved = []
        profiles = []
        for index in (0, 1):
            self.open(index)
            saved.append(self.place(index))
            profiles.append(self.win.browser_pane.profile_dir)
            if index:
                self.win.close()
            else:
                self.win.storyboard_pane.return_to_lobby.emit()
            wait_until(lambda: self.win.workspace is None)
            self.assertTrue(self.win.isVisible())
            self.assertIs(self.win.stack.currentWidget(), self.win.lobby_pane)
            self.assertNotIn("_edit_history", self.document(self.ids[index]))
        self.assertNotEqual(*profiles)
        rename_series(self.root, self.ids, "连载", "改名了")
        for index in (0, 1):
            board = self.open(index)
            self.assertEqual(board.workspace_position(), saved[index][0])
            self.assertEqual(self.win.browser_pane.state, saved[index][1])
        self.win.close()
        wait_until(lambda: self.win.workspace is None)
        self.win.close()
        self.assertFalse(self.win.isVisible())
        self.win = self.window()
        self.assertEqual(self.open(0).workspace_position(), saved[0][0])

    def test_combo_waits_for_final_capture_and_discards_stale_project_callback(self):
        board = self.open(0)
        browser = self.win.browser_pane
        self.place(0)
        browser.defer = True
        self.win.workspace._checkpoint()
        board.cmb_projects.setCurrentIndex(board.cmb_projects.findData(self.ids[1]))
        self.assertEqual(self.win.workspace.pid, self.ids[0])
        self.assertFalse(browser.closed)
        stale, final = browser.callbacks
        final()
        wait_until(lambda: self.win.workspace.pid == self.ids[1])
        self.assertTrue(browser.closed)
        stale()
        self.assertFalse(self.win.browser_pane.state)
        self.assertFalse((self.root / self.ids[1] / "workspace.json").exists())

    def test_reordered_and_deleted_rows_fallback(self):
        self.open(0)
        state, _ = self.place(0)
        self.win._return_to_lobby()
        wait_until(lambda: not self.win.workspace)
        doc = self.document(self.ids[0])
        doc["panels"].reverse()
        path = self.root / self.ids[0] / "project.json"
        write_json_atomic(path, doc)
        board = self.open(0)
        self.assertEqual(board.selected_panel_id, state["selected"])
        self.assertEqual(board.workspace_position()["top"], state["top"])
        self.win._return_to_lobby()
        wait_until(lambda: not self.win.workspace)
        index = next(i for i, p in enumerate(doc["panels"]) if p["id"] == state["selected"])
        del doc["panels"][index]
        write_json_atomic(path, doc)
        self.assertEqual(self.open(0).selected_panel_id, doc["panels"][index]["id"])

    def test_conflict_preserves_pending_text_for_autosave_and_exit(self):
        from engines.project_store import load_project, save_project
        board = self.open(0)
        pid = self.ids[0]
        changed, revision = load_project(self.root, pid)
        changed["panels"][0]["text"] = "网页端已保存"
        save_project(self.root, changed, revision)
        editor = board.row_widgets[board.selected_panel_id].txt_script
        editor.setPlainText("桌面端未保存")
        with patch("desktop.project_conflict.resolve_conflict") as resolve:
            self.assertFalse(board.flush_pending_save())
            resolve.assert_called_once()
            self.assertTrue(board._project_dirty)
            with self.assertLogs(level="ERROR"):
                self.win._return_to_lobby()
                wait_until(lambda: not self.win.workspace.leaving)
            self.assertTrue(board.isEnabled())
            self.assertEqual(editor.toPlainText(), "桌面端未保存")
            self.assertEqual(self.document(pid)["panels"][0]["text"], "网页端已保存")
            board._project_dirty = False
            board._save_timer.stop()

    def test_archive_while_reading_does_not_recreate_workspace(self):
        from engines.project_store import archive_projects
        self.open(0)
        archive_projects(self.root, [self.ids[0]])
        self.win._return_to_lobby()
        wait_until(lambda: self.win.workspace is None)
        self.assertFalse((self.root / self.ids[0]).exists())

    def test_disk_error_blocks_switch_and_preserves_text_for_retry(self):
        board = self.open(0)
        pid = board.selected_panel_id
        board.row_widgets[pid].txt_script.setPlainText("刚刚修改")
        with self.assertLogs(level="ERROR"), patch(
                "desktop.workspace_session.write_json_atomic", side_effect=OSError("测试磁盘写满")):
            self.win._enter_project(self.ids[1])
            wait_until(lambda: not self.win.workspace.leaving)
            self.assertIn("测试磁盘写满", self.win.lbl_msg.text())
            self.assertTrue(board.isEnabled())
            self.assertEqual(self.win.workspace.pid, self.ids[0])
        self.win._enter_project(self.ids[1])
        wait_until(lambda: self.win.workspace.pid == self.ids[1])
        doc = self.document(self.ids[0])
        self.assertEqual(doc["panels"][0]["text"], "刚刚修改")
        self.assertEqual(len(doc["_edit_history"]["steps"]), 1)

    def test_position_failure_after_project_write_keeps_existing_position_and_undo(self):
        board = self.open(0)
        self.place(0)
        session = self.win.workspace
        session._checkpoint()
        path = self.root / self.ids[0] / "workspace.json"
        wait_until(lambda: path.exists() and session._writer is None)
        previous = path.read_bytes()
        board.row_widgets[board.selected_panel_id].txt_script.setPlainText("重试时保留此文案")

        def fail_position(path, document):
            if path.name == "workspace.json":
                raise OSError("位置文件被占用")
            write_json_atomic(path, document)

        with self.assertLogs(level="ERROR"), patch("desktop.workspace_session.write_json_atomic", fail_position):
            self.win.close()
            wait_until(lambda: not session.leaving)
            self.assertIn("位置文件被占用", self.win.lbl_msg.text())
            self.assertEqual(path.read_bytes(), previous)
        self.assertTrue(board.isEnabled())
        self.win.close()
        wait_until(lambda: self.win.workspace is None)
        self.assertEqual(len(self.document(self.ids[0])["_edit_history"]["steps"]), 1)

    def test_empty_legacy_project_gets_a_stable_first_row(self):
        path = self.root / self.ids[0] / "project.json"
        legacy = self.document(self.ids[0])
        legacy["panels"] = []
        path.write_text(json.dumps(legacy), encoding="utf-8-sig")
        selected = self.open(0).selected_panel_id
        self.win.close()
        wait_until(lambda: self.win.workspace is None)
        self.assertEqual(self.open(0).selected_panel_id, selected)
        self.assertNotIn("_edit_history", self.document(self.ids[0]))

    def test_final_position_waits_for_previous_checkpoint_write(self):
        self.open(0)
        session = self.win.workspace
        started = threading.Event()
        release = threading.Event()

        def delayed(path, document):
            started.set()
            if not release.wait(2):
                raise TimeoutError("测试写入未释放")
            write_json_atomic(path, document)

        with patch("desktop.workspace_session.write_json_atomic", delayed):
            session._checkpoint()
            wait_until(started.is_set)
            state, _ = self.place(0)
            self.win.close()
            self.assertTrue(session.leaving and self.win.browser_pane is not None)
            release.set()
            wait_until(lambda: self.win.workspace is None)
        self.assertEqual(self.document(self.ids[0], "workspace.json")["storyboard"], state)

    def test_update_waits_for_worker_then_hands_off_before_exit(self):
        board = self.open(0)
        options = QDialog(board)
        options.setModal(True)
        options.show()
        self.assertTrue(self.win.has_running_task())
        options.close()
        state, _ = self.place(0)
        board._run_bg("测试导出", lambda *args: (time.sleep(0.35) or "完成"), modifies_project=False)
        results = []
        self.enterContext(patch("desktop.update_controller.UpdateController._startup", return_value=None))
        self.win.connect_updates()
        controller = self.win.updater
        self.enterContext(patch.object(controller, "_progress"))

        def handoff(message):
            results.append(message or self.document(self.ids[0], "workspace.json"))
            controller.quit_app()

        self.enterContext(patch.object(controller, "_saved", side_effect=handoff))
        controller._wait_for_tasks()
        self.assertFalse(results)
        self.assertTrue(self.win.has_running_task())
        wait_until(lambda: not self.win.isVisible())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["storyboard"], state)
        self.win = self.window()
        board = self.open(0)
        self.assertEqual(board.workspace_position(), state)
        self.assertFalse(self.win.has_running_task())

    def test_failed_update_handoff_resumes_same_editor(self):
        board = self.open(0)
        board.row_widgets[board.selected_panel_id].txt_script.setPlainText("一次编辑")
        results = []
        self.win._save_for_install(results.append)
        wait_until(lambda: results)
        self.assertEqual(results, [""])
        self.assertFalse(self.win.stack.isEnabled())
        self.win._resume_after_install_error()
        self.assertTrue(self.win.stack.isEnabled() and board.isEnabled())
        self.win.close()
        wait_until(lambda: self.win.workspace is None)
        self.assertEqual(len(self.document(self.ids[0])["_edit_history"]["steps"]), 1)

    def test_checkpoint_coalesces_and_timeout_allows_retry(self):
        self.open(0)
        self.place(0)
        session = self.win.workspace
        session._checkpoint()
        path = self.root / self.ids[0] / "workspace.json"
        wait_until(lambda: path.exists() and session._writer is None)
        stamp = path.stat().st_mtime_ns
        session._checkpoint()
        QTest.qWait(60)
        self.assertEqual(stamp, path.stat().st_mtime_ns)
        browser = self.win.browser_pane
        browser.defer = True
        session._deadline.setInterval(30)
        self.win.close()
        wait_until(lambda: not session.leaving)
        self.assertIn("超时", self.win.lbl_msg.text())
        self.assertFalse(browser.closed)
        browser.callbacks.pop()()
        browser.defer = False
        self.win.close()
        wait_until(lambda: self.win.workspace is None)


if __name__ == "__main__":
    unittest.main()
