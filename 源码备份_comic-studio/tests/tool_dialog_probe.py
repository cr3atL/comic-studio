"""Real lobby/workbench entry points on a disposable episode. TOOL_DIALOG_SHOTS optionally saves captures."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL.ImageQt import fromqimage
from PyQt6.QtCore import QEvent, QPoint, QRect, Qt, QTimer
from PyQt6.QtGui import QColor, QContextMenuEvent, QFont, QFontDatabase, QPainter, QPixmap
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialogButtonBox, QLineEdit, QMenu, QPushButton

import config
from comicstudio_version import APP_VERSION
from desktop import browser_pane
from desktop.main_app import ComicStudioMainWindow
from desktop.eraser_dialog import EraserDialog
from desktop.slice_review_dialog import SliceReviewDialog
from desktop.translator_dialog import TranslatorSettingsDialog
from engines.manhwa_translator import load_translator_config, make_korean_test_image, save_translator_config
from engines.project_store import create_project


def contrast(foreground, background):
    def luminance(color):
        rgb = QColor(color).getRgbF()[:3]
        linear = [c / 12.92 if c <= 0.04045 else ((c + .055) / 1.055) ** 2.4 for c in rgb]
        return sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))
    lo, hi = sorted([luminance(foreground), luminance(background)])
    return (hi + .05) / (lo + .05)


class ToolDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([sys.executable])
        cls.app.setApplicationVersion(APP_VERSION)
        cls.app.setQuitOnLastWindowClosed(False)
        if os.name == "nt" and cls.app.platformName() == "offscreen":
            for font in ("msyh.ttc", "msyhbd.ttc", "malgun.ttf", "seguisym.ttf"):
                QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / font))
        cls.app.setFont(QFont("Microsoft YaHei UI", 9))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="工具弹窗-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(config, "SETTINGS_FILE", str(self.root / "settings.json")))
        self.enterContext(patch.dict(config.DEFAULT_SETTINGS, data_dir=str(self.root),
                                     jianying_drafts_dir=str(self.root / "草稿")))
        self.enterContext(patch.object(browser_pane, "DEFAULT_PAGE", "about:blank"))
        self.enterContext(patch.dict(os.environ, COMICSTUDIO_BROWSER="qt"))
        ep = create_project(self.root / "projects", "第 01 集", "临时作品")
        self.pid = ep["id"]
        self.window = ComicStudioMainWindow()
        self.window.resize(1200, 740)
        self.window.show()
        self.addCleanup(self.close_window)
        QTest.qWait(40)

    def close_window(self):
        if self.window.workspace:
            self.window._return_to_lobby()
            for _ in range(150):
                if self.window.workspace is None:
                    break
                QTest.qWait(20)
            self.assertIsNone(self.window.workspace)
        self.window.close()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QTest.qWait(100)

    def modal(self, open_dialog, inspect):
        failures = []

        def inside():
            dialog = self.app.activeModalWidget()
            try:
                self.assertIsNotNone(dialog)
                inspect(dialog)
            except BaseException as exc:
                failures.append(exc)
            finally:
                if dialog and dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(40, inside)
        open_dialog()
        if failures:
            raise failures[0]

    def shot(self, dialog, name, popup=None):
        folder = os.environ.get("TOOL_DIALOG_SHOTS")
        if not folder:
            return
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        # Qt popups are separate native windows. Include only this app's widgets.
        pixmap = dialog.grab()
        if popup:
            pos = dialog.mapFromGlobal(popup.mapToGlobal(QPoint()))
            bounds = dialog.rect().united(QRect(pos, popup.size()))
            composite = QPixmap(bounds.size() * pixmap.devicePixelRatio())
            composite.setDevicePixelRatio(pixmap.devicePixelRatio())
            composite.fill(Qt.GlobalColor.transparent)
            painter = QPainter(composite)
            painter.drawPixmap(-bounds.topLeft(), pixmap)
            painter.drawPixmap(pos - bounds.topLeft(), popup.grab())
            painter.end()
            pixmap = composite
        self.assertTrue(pixmap.save(str(folder / (name + ".png"))))
        if name.endswith("-设置"):
            context = self.window.grab()
            painter = QPainter(context)
            painter.drawPixmap(self.window.mapFromGlobal(dialog.mapToGlobal(QPoint())), pixmap)
            painter.end()
            self.assertTrue(context.save(str(folder / (name + "-来源.png"))))

    def test_translator_from_both_entries(self):
        save_translator_config(str(self.root), {"font_scale": 1.3, "local_option": "preserve"})

        def inspect(dialog, lobby):
            origin = "大厅" if lobby else "工作台"
            face = "#212528" if lobby else "#ffffff"
            self.assertEqual(dialog.grab().toImage().pixelColor(3, 3).name(), face)
            self.assertFalse(dialog.edit_key.isEnabled())
            self.assertFalse(dialog.btn_eye.isEnabled())
            self.assertTrue(dialog.cmb_preset.currentText())
            self.assertGreater(dialog.cmb_model.count(), 1)
            disabled = dialog.edit_key.palette()
            self.assertGreaterEqual(contrast(disabled.placeholderText().color(), disabled.base().color()), 4.5)
            for b in dialog.findChildren(QPushButton):
                if b.isVisible() and b.text():
                    self.assertGreaterEqual(b.width(), b.fontMetrics().horizontalAdvance(b.text()) + 4)
                    self.assertGreaterEqual(b.height(), b.fontMetrics().height() + 4)
            self.assertEqual(dialog.scroll.horizontalScrollBar().maximum(), 0)
            dialog.cmb_preset.setFocus()
            self.shot(dialog, origin + "-设置")
            QTest.keyClick(dialog.cmb_preset, Qt.Key.Key_Tab)
            self.assertIs(self.app.focusWidget(), dialog.edit_url)
            dialog.cmb_preset.setFocus()
            QTest.keyClick(dialog.cmb_preset, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
            QTest.qWait(30)
            view = dialog.cmb_preset.view()
            self.assertTrue(view.isVisible())
            for row in range(view.model().rowCount()):
                index = view.model().index(row, 0)
                self.assertGreaterEqual(view.visualRect(index).width(),
                                        view.fontMetrics().horizontalAdvance(index.data()) + 16)
            roles = view.palette()
            self.assertGreaterEqual(contrast(roles.text().color(), roles.base().color()), 4.5)
            self.assertGreaterEqual(contrast(roles.highlightedText().color(), roles.highlight().color()), 4.5)
            self.shot(dialog, origin + "-下拉", view.window())
            QTest.keyClick(view, Qt.Key.Key_Escape)
            dialog.cmb_preset.setCurrentIndex(dialog.cmb_preset.findData("custom_openai"))
            self.assertTrue(dialog.edit_key.isEnabled())
            self.assertFalse(dialog.btn_detect_ollama.isVisible())
            dialog.btn_eye.click()
            self.assertEqual(dialog.edit_key.echoMode(), QLineEdit.EchoMode.Normal)
            dialog.cmb_preset.setCurrentIndex(dialog.cmb_preset.findData("local_fast"))
            self.assertEqual(dialog.edit_key.echoMode(), QLineEdit.EchoMode.Password)
            dialog.cmb_preset.setCurrentIndex(dialog.cmb_preset.findData("custom_openai"))
            dialog.btn_test.click()
            self.assertFalse(dialog.btn_test.isEnabled())
            self.assertTrue(dialog._test_worker.wait(5000))
            QTest.qWait(30)
            self.assertTrue(dialog.btn_test.isEnabled())
            result = dialog.lbl_test_out
            self.assertTrue(result.isReadOnly())
            self.assertEqual(result.property("state"), "error")
            self.assertIn("尚未填写 API Key", result.toPlainText())
            self.assertGreaterEqual(contrast(result.palette().text().color(), result.palette().base().color()), 4.5)
            self.assertTrue(dialog.rect().contains(result.mapTo(dialog, result.rect().bottomRight())))
            self.shot(dialog, origin + "-连接错误")
            details = "\n".join(f"错误明细 <{i}>" for i in range(25))
            dialog._on_test_fail(details)
            self.assertGreater(result.verticalScrollBar().maximum(), 0)
            result.selectAll()
            self.assertEqual(result.textCursor().selectedText().replace("\u2029", "\n"), "测试失败\n" + details)
            if lobby:
                dialog.cmb_preset.setCurrentIndex(dialog.cmb_preset.findData("local_fast"))
                dialog.cmb_model.setEditText("qwen3-vl:4b-instruct-custom")
                dialog.txt_glossary.setPlainText("名称=示例")
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
            else:
                self.assertEqual(dialog.txt_glossary.toPlainText(), "名称=示例")

        menu = self.window.lobby_pane.tools_button.menu()
        action = next(a for a in menu.actions() if a.text() == "翻译设置")
        self.modal(action.trigger, lambda d: inspect(d, True))
        self.window._enter_project(self.pid)
        self.assertIsNotNone(self.window.workspace)
        self.modal(self.window.browser_pane.btn_kanfan_cfg.click, lambda d: inspect(d, False))
        saved = load_translator_config(str(self.root))
        self.assertEqual(saved["preset_id"], "local_fast")
        self.assertEqual(saved["model"], "qwen3-vl:4b-instruct-custom")
        self.assertEqual(saved["font_scale"], 1.3)
        self.assertEqual(saved["local_option"], "preserve")

    def test_connection_result_over_loopback(self):
        received = []

        class SampleEndpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                bubble = dict(bbox=[50, 100, 200, 300], src="안녕", zh="你好")
                response = {"choices": [{"message": {"content": json.dumps({"bubbles": [bubble]})}}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), SampleEndpoint) as endpoint:
            listener = Thread(target=endpoint.serve_forever, daemon=True)
            listener.start()
            try:
                dialog = TranslatorSettingsDialog({}, self.window.lobby_pane)
                dialog.cmb_preset.setCurrentIndex(dialog.cmb_preset.findData("custom_openai"))
                dialog.edit_url.setText(f"http://127.0.0.1:{endpoint.server_port}/v1/chat/completions")
                dialog.edit_key.setText("temporary-loopback-test")
                dialog.btn_test.click()
                self.assertTrue(dialog._test_worker.wait(5000))
                QTest.qWait(20)
                payload = received[0]["messages"][-1]["content"]
                self.assertTrue(payload[-1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
                self.assertEqual(dialog.lbl_test_out.property("state"), "success")
                self.assertIn("안녕 → 你好", dialog.lbl_test_out.toPlainText())
                self.assertTrue(dialog.btn_test.isEnabled())
                dialog.reject()
            finally:
                endpoint.shutdown()
                listener.join()

    def test_editor_context_menus_from_both_entries(self):
        # main() sets this white menu background before creating the main window.
        previous = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, previous)
        self.app.setStyleSheet(previous + " QMenu {background:#ffffff;} "
                               "QMenu::item:selected {background:#e0f2fe;color:#0369a1;}")

        def inspect(dialog, lobby):
            origin = "大厅" if lobby else "工作台"
            dialog.txt_glossary.setPlainText("名称=示例")
            for name, editor in (("接口地址", dialog.edit_url), ("固定词表", dialog.txt_glossary)):
                dialog.scroll.ensureWidgetVisible(editor)
                editor.setFocus()
                editor.selectAll()
                target = editor if isinstance(editor, QLineEdit) else editor.viewport()
                pos = QPoint(12, target.height() // 2)
                event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, target.mapToGlobal(pos))
                self.app.sendEvent(target, event)
                QTest.qWait(20)
                menu = self.app.activePopupWidget()
                self.assertIsInstance(menu, QMenu)
                try:
                    actions = [a for a in menu.actions() if a.isVisible() and not a.isSeparator()]
                    enabled = [a for a in actions if a.isEnabled()]
                    disabled = next(a for a in actions if not a.isEnabled())
                    selected, normal = enabled[:2]
                    menu.setActiveAction(selected)
                    self.assertEqual(menu.activeAction(), selected)
                    self.shot(dialog, origin + "-" + name + "-右键", menu)
                    background = "#292f33" if lobby else "#ffffff"
                    for action, bg, fg in (
                        (normal, background, "#f1f5f2" if lobby else "#23313b"),
                        (disabled, background, "#aeb8b8" if lobby else "#52616d"),
                        (selected, "#395b50" if lobby else "#d2eae1", "#f1faf5" if lobby else "#184d40"),
                    ):
                        with self.subTest(origin=origin, editor=name, action=action.text()):
                            self.assert_menu_row(menu, action, bg, fg)
                finally:
                    menu.close()

        menu = self.window.lobby_pane.tools_button.menu()
        action = next(a for a in menu.actions() if a.text() == "翻译设置")
        self.modal(action.trigger, lambda d: inspect(d, True))
        self.window._enter_project(self.pid)
        self.modal(self.window.browser_pane.btn_kanfan_cfg.click, lambda d: inspect(d, False))

    def assert_menu_row(self, menu, action, bg, fg):
        # Check rendered text and fill, including disabled actions which use a separate style state.
        rect = menu.actionGeometry(action).adjusted(12, 2, -8, -2)
        pixels = fromqimage(menu.grab(rect).toImage()).convert("RGB")
        counts = pixels.getcolors(pixels.width * pixels.height)
        self.assertEqual(max(counts)[1], QColor(bg).getRgb()[:3])
        foreground = QColor(fg).getRgb()[:3]
        ink = sum(count for count, rgb in counts
                  if max(abs(a - b) for a, b in zip(rgb, foreground)) <= 20
                  and contrast(QColor(*rgb), bg) >= 4.5)
        self.assertGreater(ink, 3, f"{action.text()} has no legible text in {fg} on {bg}")

    def test_workbench_image_tools(self):
        self.window._enter_project(self.pid)
        sample = make_korean_test_image()
        path = self.root / "样图.png"
        sample.save(path)
        eraser = EraserDialog(str(path), self.window.storyboard_pane)
        eraser.show()
        QTest.qWait(20)
        self.assertEqual(eraser.grab().toImage().pixelColor(3, 3).name(), "#ffffff")
        self.assertFalse(eraser.history_actions[0].isEnabled())
        self.shot(eraser, "工作台-擦除")
        QTest.mouseClick(eraser.canvas, Qt.MouseButton.LeftButton, pos=QPoint(32, 28))
        self.assertTrue(eraser.history_actions[0].isEnabled())
        eraser.history_actions[0].trigger()
        self.assertFalse(eraser.canvas.strokes)
        eraser.reject()
        panel = dict(image=sample, width=sample.width, height=sample.height, recommended=True)
        review = SliceReviewDialog(sample, parent=self.window.browser_pane,
                                   initial_panels=[dict(panel), dict(panel, recommended=False, tag="碎条")])
        review.show()
        QTest.qWait(20)
        self.assertEqual(review.grab().toImage().pixelColor(3, 3).name(), "#ffffff")
        self.assertEqual(review.selected_flags, [True, False])
        self.shot(review, "工作台-切格筛选")
        review.resize(440, 420)
        QTest.qWait(20)
        self.assertEqual(review._columns, 1)
        self.assertEqual(review.scroll.horizontalScrollBar().maximum(), 0)
        review.cards[0].chk.click()
        self.assertFalse(review.btn_import.isEnabled())
        review.cards[1].chk.click()
        self.assertTrue(review.btn_import.isEnabled())
        self.modal(lambda: review._preview_panel(1), lambda d: self.assertEqual(
            d.grab().toImage().pixelColor(3, 3).name(), "#ffffff"))
        review.btn_import.click()
        self.assertEqual(review.result_images, [sample])


if __name__ == "__main__":
    unittest.main(verbosity=2)
