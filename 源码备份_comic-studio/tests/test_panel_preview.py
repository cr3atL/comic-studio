import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageDraw
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton

from config import DEFAULT_SETTINGS, write_json_atomic
from desktop.eraser_dialog import EraserDialog
from desktop.panel_preview import PanelPreviewDialog
from desktop.storyboard_pane import StoryboardPane
from engines.inpaint import inpaint_image
from engines.project_store import create_project


class PanelPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="分镜预览-")))
        doc = create_project(root / "projects", "预览分镜", "测试")
        self.directory = root / "projects" / doc["id"]
        self.project_file = self.directory / "project.json"
        self.first, _, self.third = [p["id"] for p in doc["panels"]]
        self.first_file = self.directory / "images" / "第一镜.png"
        self.third_file = self.directory / "images" / "第三镜.png"
        original = self.directory / "backups" / "第一镜原图.png"
        pixels = Image.new("RGB", (1000, 1400), "#f6e4cf")
        pixels.save(original)
        ImageDraw.Draw(pixels).rectangle((486, 686, 514, 714), fill="black")
        pixels.save(self.first_file)
        pixels.save(self.third_file)
        doc["panels"][0].update(image_rel="images/第一镜.png", backup_rel="backups/第一镜原图.png")
        doc["panels"][2].update(image_rel="images/第三镜.png")
        write_json_atomic(self.project_file, doc)
        self.enterContext(patch("desktop.storyboard_pane.load_settings",
                                return_value={**DEFAULT_SETTINGS, "data_dir": str(root)}))
        self.board = StoryboardPane()
        self.board.resize(930, 850)
        self.board.show()
        self.addCleanup(self.close_board)
        QTest.qWait(35)

    def close_board(self):
        self.board.close()
        self.board.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def run_modal(self, expected, show, check):
        errors = []
        def inspect():
            dialog = QApplication.activeModalWidget()
            try:
                self.assertIsInstance(dialog, expected)
                check(dialog)
            except BaseException as exc:
                errors.append(exc)
            finally:
                if dialog and dialog.isVisible():
                    dialog.reject()
        QTimer.singleShot(30, inspect)
        show()
        if errors:
            raise errors[0]

    def test_thumbnail_zoom_pan_and_keyboard_comparison(self):
        def check(dialog):
            self.assertEqual(self.board.selected_panel_id, self.first)
            view = dialog.view
            canvas = view.viewport()
            center = canvas.rect().center()
            self.assertTrue(view.fit)
            self.assertEqual(view.image.pixmap().height(), 1400)
            self.assertEqual(view.image.pixmap().toImage().pixelColor(500, 700).name(), "#000000")
            view.setFocus()
            QTest.keyClick(view, Qt.Key.Key_Space)
            self.assertTrue(dialog.compare.isChecked())
            self.assertEqual(view.image.pixmap().toImage().pixelColor(500, 700).name(), "#f6e4cf")
            QTest.keyClick(view, Qt.Key.Key_Space)
            self.assertFalse(dialog.compare.isChecked())

            QTest.mouseDClick(canvas, Qt.MouseButton.LeftButton, pos=center)
            self.assertEqual(view.zoom, 1.0)
            QTest.mouseDClick(canvas, Qt.MouseButton.LeftButton, pos=center)
            self.assertTrue(view.fit)
            QTest.mouseDClick(canvas, Qt.MouseButton.LeftButton, pos=center)
            horizontal, vertical = view.horizontalScrollBar(), view.verticalScrollBar()
            before = QPoint(horizontal.value(), vertical.value())
            QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=center)
            QTest.mouseMove(canvas, center - QPoint(50, 60), delay=10)
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=center - QPoint(50, 60))
            self.assertGreater(horizontal.value(), before.x())
            self.assertGreater(vertical.value(), before.y())

            for delta, limit in ((120, 5.0), (-120, .20)):
                for _ in range(22):
                    wheel = QWheelEvent(QPointF(center), QPointF(canvas.mapToGlobal(center)), QPoint(), QPoint(0, delta),
                                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                        Qt.ScrollPhase.NoScrollPhase, False)
                    self.app.sendEvent(canvas, wheel)
                self.assertEqual(view.zoom, limit)
            QTest.keyClick(view, Qt.Key.Key_Right)
            self.assertTrue(dialog.status.text().startswith("分镜 3"))
            self.assertFalse(dialog.compare.isEnabled())
            QTest.keyClick(dialog.previous, Qt.Key.Key_Left)
            self.assertTrue(dialog.status.text().startswith("分镜 1"))

        self.run_modal(PanelPreviewDialog, lambda: QTest.mouseClick(self.board.row_widgets[self.first].lbl_thumb,
                                                                   Qt.MouseButton.LeftButton), check)
        self.assertNotIn("_edit_history", json.loads(self.project_file.read_text(encoding="utf-8")))

    def test_preview_erases_current_id_and_refreshes_saved_version(self):
        previous = self.first_file.read_bytes()
        original = self.third_file.read_bytes()

        def edit(editor):
            editor.cmb_engine.setCurrentIndex(editor.cmb_engine.findData("fast"))
            image_center = QPoint(editor.canvas.width() // 2, editor.canvas.height() // 2)
            QTest.mouseClick(editor.canvas, Qt.MouseButton.LeftButton, pos=image_center)
            editor.btn_run.click()
            for _ in range(250):
                if not editor._busy and not editor._thread.isRunning():
                    break
                QTest.qWait(20)
            self.assertIn("擦除完成", editor.lbl_status.text())
            next(b for b in editor.findChildren(QPushButton) if b.text() == "完成").click()

        def check(dialog):
            QTest.keyClick(dialog.view, Qt.Key.Key_Right)
            self.run_modal(EraserDialog, dialog.erase.click, edit)
            self.assertTrue(dialog.status.text().startswith("分镜 3"))
            now = dialog.view.image.pixmap().toImage().pixelColor(500, 700).name()
            self.assertNotEqual(now, "#000000")
            dialog.compare.click()
            self.assertEqual(dialog.view.image.pixmap().toImage().pixelColor(500, 700).name(), "#000000")

        def local_backend(source, mask, output, engine):
            return inpaint_image(source, Path(mask).read_bytes(), output, "", engine=engine)

        # Exercise the real OpenCV operation without depending on the optional portable worker.
        if not os.environ.get("COMICSTUDIO_TEST_NATIVE_INPAINT"):
            self.enterContext(patch("desktop.eraser_dialog.run_lama_inpaint_subprocess", local_backend))
        self.run_modal(PanelPreviewDialog, self.board.row_widgets[self.first].lbl_thumb.click, check)
        doc = json.loads(self.project_file.read_text(encoding="utf-8"))
        panel = doc["panels"][2]
        self.assertEqual(doc["panels"][0]["image_rel"], "images/第一镜.png")
        self.assertEqual(self.first_file.read_bytes(), previous)
        self.assertEqual(self.third_file.read_bytes(), original)
        self.assertEqual((self.directory / panel["backup_rel"]).read_bytes(), original)
        self.assertTrue((self.directory / panel["image_rel"]).is_file())
        self.assertEqual(len(doc["_edit_history"]["steps"]), 1)
        self.board.undo_action.trigger()
        self.assertEqual(self.board._find_panel(self.third)[1]["image_rel"], "images/第三镜.png")
        self.board.redo_action.trigger()
        self.assertEqual(self.board._find_panel(self.third)[1]["image_rel"], panel["image_rel"])
