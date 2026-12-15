import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QFileDialog

import config
from desktop import tool_health_dialog as ui
from engines.tool_health import TOOL_PATHS


class ToolHealthDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        defaults = {**config.DEFAULT_SETTINGS, "jianying_drafts_dir": str(self.root), "data_dir": str(self.root),
                    **{k: str(self.root / v) for k, v in TOOL_PATHS.items()}}
        self.enterContext(patch.multiple(config, BASE_DIR=str(self.root), ASSETS_DIR=str(self.root / "assets"),
                                        IS_FROZEN=True, DEFAULT_SETTINGS=defaults,
                                        SETTINGS_FILE=str(self.root / "settings.json"), _session_data_dir=None))
        self.install = Mock()
        self.rollback = Mock()
        self.dialog = ui.ToolHealthDialog(install=self.install, rollback=self.rollback)
        self.addCleanup(self.dialog.close)
        self.dialog.show()
        self.app.processEvents()

    def select(self, group):
        self.dialog.table.setCurrentCell(self.dialog.groups.index(group), 0)
        self.app.processEvents()

    def test_component_actions_are_disabled_for_ocr_and_route_to_correct_group(self):
        dlg = self.dialog
        self.assertEqual(dlg.group, "ocr")
        self.assertFalse(dlg.rows[0][2].isVisible())
        self.assertTrue(all(not b.isEnabled() for b in dlg.actions))
        self.select("lama_worker")
        self.assertTrue(dlg.rows[0][2].isVisible())
        for action, callback in zip(dlg.actions, (self.install, self.rollback)):
            action.click()
            callback.assert_called_once_with(dlg, "lama_worker")
        standalone = ui.ToolHealthDialog()
        self.addCleanup(standalone.close)
        self.assertEqual(standalone.actions, [])

    def test_select_custom_tool_then_restore_automatic_location(self):
        dlg = self.dialog
        self.select("ffmpeg")
        tool = self.root / "自定义 程序.exe"
        tool.write_bytes(b"MZfixture")
        changes = QSignalSpy(dlg.settings_changed)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(tool), "*.exe")), \
                patch("subprocess.run", side_effect=AssertionError), patch("subprocess.Popen", side_effect=AssertionError):
            dlg.rows[0][2].click()
        self.assertEqual(dlg.rows[0][1].text(), str(tool))
        dlg.reset.click()
        self.assertEqual(dlg.rows[0][1].text(), str(self.root / TOOL_PATHS["ffmpeg_exe"]))
        self.assertEqual(len(changes), 2)

    def test_deep_check_is_background_only_and_reports_modified_official_files(self):
        dlg = self.dialog
        self.select("ffmpeg")
        name = TOOL_PATHS["ffmpeg_exe"]
        path = self.root / name
        path.parent.mkdir(parents=True)
        path.write_bytes(b"MZchanged")
        expected = hashlib.sha256(b"MZoriginal").hexdigest()
        ocr_name = "assets/ocr_models/sample.onnx"
        with patch.object(ui, "read_tool_manifest", return_value={name: expected}), \
                patch.object(ui, "read_ocr_manifest", return_value={ocr_name: expected}), \
                patch("engines.tool_packages.GROUPS", ("ffmpeg",)):
            dlg.verify.click()
            self.assertFalse(dlg.reset.isEnabled())
            self.assertTrue(dlg.worker.wait(5000))
            QTest.qWait(25)
        self.assertIsNone(dlg.worker)
        self.assertEqual(dlg.report[name], "modified")
        self.assertEqual(dlg.report[ocr_name], "missing")
        self.assertEqual(dlg.table.item(0, 3).text(), "1 项异常")
        self.assertIn("内容变化", dlg.details.text())
        self.assertTrue(dlg.reset.isEnabled())
        self.assertEqual(path.read_bytes(), b"MZchanged")
