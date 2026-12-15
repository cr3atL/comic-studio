"""Exercise the lobby and backup worker against temporary, disconnected libraries."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from config import DEFAULT_SETTINGS, write_json_atomic
from desktop.backup_dialog import BackupDialog
from desktop.lobby_pane import LobbyPane
from desktop.storyboard_pane import StoryboardPane
from engines.project_store import create_project


class BackupDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["backup-tests"])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="备份回归 ")))
        self.data = self.root / "旧库" / "data"
        self.archive = self.root / "离线备份.zip"
        self.project = create_project(self.data / "projects", "雨后", "春天")
        self.backend = "desktop.backup_dialog."
        self.dialog = BackupDialog(self.data)
        self.dialog.show()
        self.addCleanup(self.dispose, self.dialog)

    def dispose(self, widget):
        widget.close()
        widget.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def wait_for_job(self):
        limit = time.monotonic() + 10
        while self.dialog.running and time.monotonic() < limit:
            QTest.qWait(15)
        self.assertFalse(self.dialog.running)
        self.assertTrue(all(item.isEnabled() for item in self.dialog.actions))

    def create(self):
        with patch(self.backend + "QFileDialog.getSaveFileName", return_value=(str(self.archive), "")):
            self.dialog.actions[0].click()
        self.wait_for_job()
        self.assertIn("备份完成", self.dialog.status.text())
        self.assertTrue(self.archive.is_file())

    def test_restored_storyboard_opens_edits_undo_saves_and_reopens_without_source(self):
        doc = self.project
        folder = self.data / "projects" / doc["id"]
        image = folder / "images" / "画面.png"
        Image.new("RGB", (100, 200), "#457688").save(image)
        doc["panels"][0].update(image_rel="images/画面.png", image_path=str(image), text="原文")
        write_json_atomic(folder / "project.json", doc)
        self.create()
        self.data.rename(self.data.with_name("已断开"))
        with patch.object(self.dialog, "_pick_archive", return_value=str(self.archive)):
            self.dialog.actions[1].click()
            self.wait_for_job()
            self.assertIn("校验完成", self.dialog.status.text())
            with patch(self.backend + "QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                 patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                self.dialog.actions[2].click()
                self.wait_for_job()
        self.assertIn("恢复完成", self.dialog.status.text())
        self.assertTrue(self.dialog.use_restored.isVisible())
        target = self.dialog.result_path
        with patch("desktop.data_location.choose_data_location", return_value=None) as switch:
            self.dialog.use_restored.click()
            switch.assert_called_once_with(self.dialog, str(self.data), initial=str(target))
        self.assertEqual(self.dialog.data_dir, self.data)
        with patch("desktop.storyboard_pane.load_settings",
                   return_value={**DEFAULT_SETTINGS, "data_dir": str(target)}):
            board = StoryboardPane()
            pid = doc["panels"][0]["id"]
            self.assertEqual(Path(board.project["panels"][0]["image_path"]).read_bytes(),
                             (target / "projects" / doc["id"] / "images" / image.name).read_bytes())
            board.row_widgets[pid].txt_script.setPlainText("已修改")
            self.assertTrue(board.flush_pending_save())
            board._restore_edit(False)
            self.assertEqual(board.project["panels"][0]["text"], "原文")
            board._restore_edit(True)
            self.dispose(board)
            reopened = StoryboardPane()
            self.addCleanup(self.dispose, reopened)
            self.assertEqual(reopened.project["panels"][0]["text"], "已修改")
        self.assertFalse(self.data.exists())

    def test_missing_files_are_visible_and_restore_inside_active_library_is_blocked(self):
        doc = self.project
        doc["panels"][0]["image_rel"] = "images/缺图.png"
        write_json_atomic(self.data / "projects" / doc["id"] / "project.json", doc)
        self.create()
        self.assertIn("缺失", self.dialog.status.text())
        self.assertIn("缺图.png", self.dialog.details.toPlainText())
        with patch.object(self.dialog, "_pick_archive", return_value=str(self.archive)), \
             patch(self.backend + "QFileDialog.getExistingDirectory", return_value=str(self.data)), \
             patch.object(QMessageBox, "warning") as warning:
            self.dialog.actions[2].click()
            warning.assert_called_once()
        self.assertFalse(self.dialog.running)

    def test_worker_can_cancel_and_cannot_be_destroyed_by_escape(self):
        go = threading.Event()

        def hold(path, progress):
            go.wait(timeout=2)
            progress("校验备份", 2**35, 2**36)

        self.dialog._start("校验", hold, self.archive)
        QTest.keyClick(self.dialog, Qt.Key.Key_Escape)
        self.dialog.close()
        self.assertTrue(self.dialog.isVisible())
        self.assertFalse(any(item.isEnabled() for item in self.dialog.actions))
        self.dialog.close_button.click()
        go.set()
        self.wait_for_job()
        self.assertIn("已取消", self.dialog.status.text())
        self.assertFalse(self.dialog.use_restored.isVisible())

    def test_invalid_archive_can_retry(self):
        self.archive.write_bytes(b"not a backup")
        with patch.object(self.dialog, "_pick_archive", return_value=str(self.archive)):
            self.dialog.actions[1].click()
        self.wait_for_job()
        self.assertTrue(self.dialog.status.text())
        self.assertNotIn("完成", self.dialog.status.text())
        self.assertFalse(self.dialog.use_restored.isVisible())

    def test_lobby_backup_menu_disconnect_and_fixed_release_link(self):
        with patch("desktop.lobby_pane.load_settings", return_value={"data_dir": str(self.data)}):
            lobby = LobbyPane()
        self.addCleanup(self.dispose, lobby)
        seen = []

        def inspect():
            widget = QApplication.activeModalWidget()
            seen.append(widget)
            if widget:
                widget.reject()

        QTimer.singleShot(10, inspect)
        next(a for a in lobby.tools_button.menu().actions() if a.text() == "备份与恢复").trigger()
        self.assertIsInstance(seen[0], BackupDialog)
        self.assertFalse(lobby.backup_running)
        self.data.rename(self.data.with_name("断开"))
        with patch.object(QMessageBox, "warning") as warning:
            lobby.refresh_projects()
            lobby._create_and_open("误建", "误建")
        self.assertEqual(warning.call_count, 2)
        self.assertFalse(self.data.exists())
        self.assertIn("春天", lobby.cards)
        lobby.set_update_status("网络受限")
        lobby.show_release_download()
        self.assertFalse(lobby.download_button.isHidden())
        with patch("desktop.lobby_pane.QDesktopServices.openUrl", return_value=True) as opened:
            lobby.download_button.click()
        self.assertEqual(opened.call_args.args[0].toString(), "https://github.com/cr3atL/comic-studio/releases")
        lobby.set_update_status("已是最新版本")
        self.assertTrue(lobby.download_button.isHidden())
