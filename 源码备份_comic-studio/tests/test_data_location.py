"""All libraries and update records in these tests are disposable local fixtures."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

import config
from desktop import data_location as locations, main_app
from portable_update import STATE


class DataLocationTests(unittest.TestCase):
    trial = "a" * 32

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="作品库 启动-")))
        self.root = temp / "便携版"
        self.root.mkdir()
        self.default = self.root / "data"
        self.external = temp / "外接盘" / "data"
        self.settings = self.root / "settings.json"
        self.state = self.root / STATE / "state.json"
        self.enterContext(patch.multiple(
            config, IS_FROZEN=True, BASE_DIR=str(self.root), SETTINGS_FILE=str(self.settings),
            DEFAULT_DATA_DIR=str(self.default), _session_data_dir=None,
            DEFAULT_SETTINGS={**config.DEFAULT_SETTINGS, "data_dir": str(self.default),
                              "jianying_drafts_dir": str(temp)},
        ))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(locations.TRIAL_ENV, None)

    def library(self, path):
        folder = path / "projects" / "proj_1"
        folder.mkdir(parents=True)
        (folder / "project.json").write_text('{"id":"proj_1","name":"测试"}', encoding="utf-8")

    def settings_for(self, data):
        self.settings.write_text(json.dumps({"data_dir": data, "other": "preserve"}), encoding="utf-8")
        return self.settings.read_bytes()

    def journal(self, **fields):
        self.state.parent.mkdir(exist_ok=True)
        self.state.write_text(json.dumps(fields), encoding="utf-8")

    def start(self):
        config._session_data_dir = None
        return locations.prepare_startup_location()

    def test_first_run_creation_is_explicitly_deferred_until_startup(self):
        self.assertEqual(config.load_settings()["data_dir"], str(self.default))
        self.assertFalse(self.default.exists())
        self.assertEqual(self.start(), str(self.default))
        self.assertTrue((self.default / "projects").is_dir())
        self.assertFalse(self.settings.exists())

    def test_custom_data_folder_and_relative_setting_ignore_working_directory(self):
        portable = self.root / "我的作品" / "data"
        for path, value in [(self.external, str(self.external)), (portable, "我的作品/data")]:
            self.library(path)
            before = self.settings_for(value)
            with patch.object(locations, "_ask_startup", side_effect=AssertionError):
                self.assertEqual(self.start(), str(path))
                self.assertEqual(config.load_settings()["data_dir"], str(path))
            self.assertEqual(self.settings.read_bytes(), before)
            self.assertFalse(self.default.exists())

    def test_missing_disk_no_fallback_creation_or_changes_then_retry(self):
        before = self.settings_for(str(self.external))
        self.assertEqual(config.load_settings()["data_dir"], str(self.external))
        with patch.object(locations, "_ask_startup", return_value=None):
            self.assertIsNone(self.start())
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertFalse(self.default.exists())
        self.assertFalse(self.external.exists())

        def reconnect(*args):
            self.library(self.external)
            return "retry"

        with patch.object(locations, "_ask_startup", side_effect=reconnect):
            self.assertEqual(self.start(), str(self.external))
        self.assertEqual(self.settings.read_bytes(), before)
        self.external.rename(self.external.with_name("disconnected"))
        with self.assertRaises(FileNotFoundError):
            config.load_settings()
        with self.assertRaises(FileNotFoundError):
            config.ensure_projects_root(str(self.external))
        with self.assertRaises(FileNotFoundError):
            config.save_settings({"port": 2345})
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertFalse(self.external.exists())

    def test_unreadable_configuration_cannot_be_overwritten(self):
        for bad in (b"[", b"[]", b"\xff"):
            self.settings.write_bytes(bad)
            with self.assertRaises(ValueError):
                self.start()
            with self.assertRaises(ValueError):
                config.save_settings({"port": 1234})
            self.assertEqual(self.settings.read_bytes(), bad)
            self.assertFalse(self.default.exists())
        for value in (None, 42, "", " \n", "bad\0path"):
            before = self.settings_for(value)
            with patch.object(locations, "_ask_startup", return_value=None) as dialog:
                self.assertIsNone(self.start())
                dialog.assert_called_once()
            self.assertEqual(self.settings.read_bytes(), before)

    def test_existing_disk_with_missing_projects_requires_explicit_creation(self):
        before = self.settings_for(str(self.external))
        self.external.mkdir(parents=True)
        with patch.object(locations, "_ask_startup", return_value=None):
            self.assertIsNone(self.start())
        self.assertFalse((self.external / "projects").exists())
        with patch.object(locations.QFileDialog, "getExistingDirectory", return_value=str(self.external)), \
                patch.object(QMessageBox, "question", side_effect=[QMessageBox.StandardButton.No,
                                                                 QMessageBox.StandardButton.Yes]):
            self.assertIsNone(locations.choose_data_location(None, self.external))
            self.assertFalse((self.external / "projects").exists())
            self.assertEqual(self.settings.read_bytes(), before)
            self.assertEqual(locations.choose_data_location(None, self.external), str(self.external))
        self.assertTrue((self.external / "projects").is_dir())
        self.assertEqual(self.start(), str(self.external))

    def test_real_dialog_shows_two_libraries_and_remembers_selection(self):
        self.library(self.default)
        self.library(self.external)
        before = self.settings_for(str(self.external))
        shown = []

        def click_button(text):
            box = QApplication.activeModalWidget()
            shown.append(box.text())
            next((button for button in box.buttons() if button.text() == text), box.escapeButton()).click()

        QTimer.singleShot(0, lambda: click_button("取消"))
        self.assertIsNone(self.start())
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertIn(str(self.default), shown[0])
        self.assertIn(str(self.external), shown[0])
        self.assertEqual(shown[0].count("1 个工程 · 最近修改"), 2)
        QTimer.singleShot(0, lambda: click_button("使用设置目录"))
        self.assertEqual(self.start(), str(self.external))
        with patch.object(locations, "_ask_startup", side_effect=AssertionError):
            self.assertEqual(self.start(), str(self.external))
        self.assertEqual(config.read_user_settings()["other"], "preserve")

    def test_invalid_trial_fails_before_settings_ipc_or_dialog(self):
        os.environ[locations.TRIAL_ENV] = self.trial
        with patch.object(config, "read_user_settings", side_effect=AssertionError), \
                patch.object(locations, "_ask_startup", side_effect=AssertionError):
            for pending, path in [("b" * 32, self.external), (self.trial, "relative/data"),
                                  (self.trial, self.external)]:
                self.journal(pending=pending, dataDir=str(path))
                with self.assertRaises((ValueError, OSError)):
                    self.start()
            self.external.mkdir(parents=True)
            self.journal(pending=self.trial, dataDir=str(self.external))
            with patch.object(main_app, "QApplication", return_value=self.app), \
                    patch.object(main_app, "qInstallMessageHandler"), \
                    patch.object(main_app, "QLocalSocket", side_effect=AssertionError), \
                    patch.object(QMessageBox, "critical", side_effect=AssertionError), \
                    self.assertLogs("comicstudio", "ERROR"):
                self.assertEqual(main_app.main(), 1)
            self.assertFalse((self.external / "projects").exists())
            self.assertFalse(self.default.exists())
        os.environ.pop(locations.TRIAL_ENV)
        with self.assertRaises(ValueError):
            self.start()

    def test_trial_instance_key_uses_actual_directory_before_opening_lobby(self):
        self.library(self.external)
        before = self.settings_for(str(self.default))
        self.journal(pending=self.trial, dataDir=str(self.external))
        os.environ[locations.TRIAL_ENV] = self.trial
        with patch.object(main_app, "QApplication", return_value=self.app), \
                patch.object(main_app, "qInstallMessageHandler"), \
                patch.object(main_app, "QLocalSocket") as socket, \
                patch.object(main_app, "ComicStudioMainWindow", side_effect=AssertionError):
            socket.return_value.waitForConnected.return_value = True
            self.assertEqual(main_app.main(), 1)
        actual = os.path.normcase(os.path.realpath(self.external))
        key = hashlib.sha256(os.fsencode(actual)).hexdigest()[:16]
        socket.return_value.connectToServer.assert_called_once_with(f"ComicStudio_SingleInstance_{key}")
        socket.return_value.write.assert_not_called()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertFalse(self.default.exists())

    def test_readonly_trial_cannot_confirm_or_create_missing_library(self):
        self.library(self.external)
        self.journal(pending=self.trial, dataDir=str(self.external))
        os.environ[locations.TRIAL_ENV] = self.trial
        with patch.object(tempfile, "TemporaryFile", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.start()
        self.assertFalse((self.state.parent / "data-location.json").exists())
        self.assertFalse(self.settings.exists())

    def test_trial_preserves_actual_library_until_explicit_choice_after_commit(self):
        old = self.root / "作品"
        self.library(old)
        self.library(self.external)
        before = self.settings_for(str(self.external))
        self.journal(pending=self.trial, dataDir=str(old))
        os.environ[locations.TRIAL_ENV] = self.trial
        with patch.object(locations, "_ask_startup", side_effect=AssertionError):
            self.assertEqual(self.start(), str(old))
        os.environ.pop(locations.TRIAL_ENV)
        self.assertEqual(config.load_settings()["data_dir"], str(old))
        self.assertEqual(before, self.settings.read_bytes())
        self.assertFalse(self.default.exists())
        self.journal(installed={"id": self.trial})
        with patch.object(locations, "_ask_startup", return_value=None) as dialog:
            self.assertIsNone(self.start())
            self.assertIn(old, dialog.call_args.args[1].values())
            self.assertIn(self.external, dialog.call_args.args[1].values())
        self.assertEqual(before, self.settings.read_bytes())
        with patch.object(locations, "_ask_startup", return_value=old):
            self.assertEqual(self.start(), str(old))
        self.assertEqual(config.read_user_settings()["data_dir"], "作品")
        with patch.object(locations, "_ask_startup", side_effect=AssertionError):
            self.assertEqual(self.start(), str(old))

    def test_rollback_ignores_uncommitted_data_directory(self):
        old = self.root / "作品"
        self.library(old)
        self.library(self.external)
        self.settings_for(str(self.external))
        self.journal(pending=self.trial, dataDir=str(old))
        os.environ[locations.TRIAL_ENV] = self.trial
        self.assertEqual(self.start(), str(old))
        os.environ.pop(locations.TRIAL_ENV)
        self.journal(failed={"id": self.trial}, installed={"id": "b" * 32})
        with patch.object(locations, "_ask_startup", side_effect=AssertionError):
            self.assertEqual(self.start(), str(self.external))

    def test_portable_library_still_follows_the_app_after_commit_and_move(self):
        self.settings_for("data")
        self.library(self.default)
        self.journal(pending=self.trial, dataDir=str(self.default))
        os.environ[locations.TRIAL_ENV] = self.trial
        self.assertEqual(self.start(), str(self.default))
        os.environ.pop(locations.TRIAL_ENV)
        self.journal(installed={"id": self.trial})
        moved = self.root.rename(self.root.with_name("新目录"))
        with patch.multiple(config, BASE_DIR=str(moved), SETTINGS_FILE=str(moved / "settings.json"),
                            DEFAULT_DATA_DIR=str(moved / "data")), \
                patch.object(locations, "_ask_startup", side_effect=AssertionError):
            self.assertEqual(self.start(), str(moved / "data"))
            self.assertEqual(config.read_user_settings()["data_dir"], "data")
        self.assertFalse(self.root.exists())

    def test_second_failed_update_preserves_first_unresolved_conflict(self):
        old = self.root / "已使用的作品"
        self.library(old)
        self.library(self.external)
        self.settings_for(str(self.external))
        self.journal(pending=self.trial, dataDir=str(old))
        os.environ[locations.TRIAL_ENV] = self.trial
        self.assertEqual(self.start(), str(old))
        os.environ.pop(locations.TRIAL_ENV)
        self.journal(installed={"id": self.trial})
        self.assertEqual(config.save_settings({"data_dir": str(old), "port": 2345})["data_dir"], str(old))
        self.assertEqual(config.read_user_settings()["data_dir"], str(self.external))
        second = "b" * 32
        self.journal(installed={"id": self.trial}, pending=second, dataDir=str(self.external))
        os.environ[locations.TRIAL_ENV] = second
        self.assertEqual(self.start(), str(self.external))
        os.environ.pop(locations.TRIAL_ENV)
        self.journal(installed={"id": self.trial}, failed={"id": second})
        with patch.object(locations, "_ask_startup", return_value=None) as dialog:
            self.assertIsNone(self.start())
            self.assertIn(old, dialog.call_args.args[1].values())

    def test_restored_directory_requires_confirmation_and_only_changes_next_run(self):
        self.library(self.default)
        self.library(self.external)
        before = self.settings_for("data")
        self.assertEqual(self.start(), str(self.default))
        with patch.object(locations.QFileDialog, "getExistingDirectory", return_value=str(self.external)) as picker, \
                patch.object(QMessageBox, "question", side_effect=[QMessageBox.StandardButton.No,
                                                                 QMessageBox.StandardButton.Yes]):
            choose = lambda: locations.choose_data_location(None, self.default, initial=self.external)
            self.assertIsNone(choose())
            self.assertEqual(picker.call_args.args[2], str(self.external))
            self.assertEqual(self.settings.read_bytes(), before)
            self.assertEqual(choose(), str(self.external))
        self.assertEqual(config.save_settings({"port": 2345})["data_dir"], str(self.default))
        self.assertEqual(config.read_user_settings()["data_dir"], str(self.external))
        self.assertEqual(self.start(), str(self.external))

    def test_backup_blocks_exit_and_installs(self):
        window = SimpleNamespace(lobby_pane=SimpleNamespace(backup_running=True), _show_status=Mock())
        event = Mock()
        self.assertTrue(main_app.ComicStudioMainWindow.has_running_task(window))
        main_app.ComicStudioMainWindow.closeEvent(window, event)
        event.ignore.assert_called_once()
        window._show_status.assert_called_once()

    def test_disk_disconnect_while_entering_workspace(self):
        window = SimpleNamespace(_show_status=Mock())
        with patch.object(main_app, "QSplitter") as splitter, \
                patch.object(main_app, "StoryboardPane", side_effect=FileNotFoundError("已断开")), \
                self.assertLogs("comicstudio", "ERROR"):
            self.assertFalse(main_app.ComicStudioMainWindow._open_workspace(window, "episode"))
        splitter.return_value.deleteLater.assert_called_once()
        window._show_status.assert_called_once()


if __name__ == "__main__":
    unittest.main()
