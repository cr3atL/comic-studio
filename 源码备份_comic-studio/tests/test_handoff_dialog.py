"""Inspect the handoff dialog offscreen without modifying the user's clipboard."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QPlainTextEdit, QPushButton

from desktop.handoff_dialog import show_handoff_error
from engines.handoff_fields import HandoffError


class HandoffDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_error_list_is_read_only_complete_and_copyable(self):
        issues = [f"分镜 {n} · 缺少图片" for n in range(1, 101)]

        def inspect(dialog):
            details = dialog.findChild(QPlainTextEdit)
            self.assertTrue(details.isReadOnly())
            self.assertEqual(details.toPlainText(), "\n".join(issues))
            next(btn for btn in dialog.findChildren(QPushButton) if btn.text() == "复制详情").click()

        with patch.object(QDialog, "exec", inspect), patch.object(QApplication, "clipboard") as clipboard:
            show_handoff_error(None, "导出失败", HandoffError(issues))
            clipboard.return_value.setText.assert_called_once_with("\n".join(issues))

    def test_untrusted_filenames_are_plain_text(self):
        def inspect(dialog):
            label = dialog.findChild(QLabel)
            self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)
            self.assertEqual(label.text(), "<b>文件名</b>")

        with patch.object(QDialog, "exec", inspect):
            show_handoff_error(None, "导入失败", ValueError("<b>文件名</b>"))
