import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageDraw
from PyQt6.QtCore import QEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QPushButton

from config import DEFAULT_SETTINGS, write_json_atomic
from desktop.storyboard_pane import StoryboardPane
from engines.auto_cleaner import clean_comic_panel_file
from engines.project_history import CLEANUP_LABEL, HISTORY_KEY
from engines.project_store import create_project


class StoryboardCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        doc = create_project(root / "projects", "清理测试", "清理测试")
        self.folder = root / "projects" / doc["id"]
        self.file = self.folder / "project.json"
        self.sources = []
        for i, row in enumerate(doc["panels"][:2]):
            path = self.folder / "images" / f"{i}.png"
            image = Image.new("RGB", (120, 100), "white" if i == 0 else "navy")
            ImageDraw.Draw(image).rectangle((12, 20, 107, 79), fill="navy")
            image.save(path)
            self.sources.append(path)
            row.update(image_rel=f"images/{i}.png", image_path=str(path))
        write_json_atomic(self.file, doc)
        self.enterContext(patch("desktop.storyboard_pane.load_settings",
                                return_value={**DEFAULT_SETTINGS, "data_dir": str(root)}))
        # The source-only checkout omits ONNX weights. These two solid rectangles
        # have no text. Keep real detection in the portable integration run.
        from engines.local_ocr import LocalComicOCR
        if not LocalComicOCR().is_ready():
            self.enterContext(patch.object(LocalComicOCR, "_detect_window", return_value=[]))
        self.board = StoryboardPane()
        self.addCleanup(self.close_board)
        self.confirm = self.enterContext(patch.object(QMessageBox, "question",
                                                     return_value=QMessageBox.StandardButton.Yes))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.critical = self.enterContext(patch.object(QMessageBox, "critical"))
        self.cleaner = self.enterContext(patch("desktop.storyboard_pane.clean_comic_panel_file",
                                              wraps=clean_comic_panel_file))
        self.button = next(b for b in self.board.findChildren(QPushButton) if b.text().strip() == "去白边清气泡")

    def close_board(self):
        self.board.close()
        self.board.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def run_cleanup(self):
        self.button.click()
        deadline = time.monotonic() + 15
        while self.board.has_running_task() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.has_running_task())

    def reload(self):
        self.assertTrue(self.board._open_project(self.board.project["id"]))

    def test_repeated_click_reopen_retouch_restore_and_same_path_replacement(self):
        original = self.sources[0].read_bytes()
        self.run_cleanup()
        doc = json.loads(self.file.read_text(encoding="utf-8"))
        a, b, _ = doc["panels"]
        self.assertEqual(self.cleaner.call_count, 2)
        self.assertEqual((a["width"], a["height"]), (96, 60))
        self.assertEqual((self.folder / a["backup_rel"]).read_bytes(), original)
        self.assertEqual(b["image_path"], str(self.sources[1]))
        self.assertEqual(len(doc[HISTORY_KEY]["steps"]), 1)
        self.board._restore_edit(False)
        self.assertEqual(self.board.project["panels"][0]["image_path"], str(self.sources[0]))
        self.assertNotIn("cleanup_revision", self.board.project["panels"][1])
        self.board._restore_edit(True)
        self.reload()
        before = self.file.read_bytes()
        self.run_cleanup()
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.confirm.call_count, 1)
        self.assertEqual(self.cleaner.call_count, 2)
        retouch = self.folder / "images" / "retouch.png"
        shutil.copy2(a["image_path"], retouch)
        self.assertTrue(self.board._apply_image_versions({a["id"]: (retouch, False)}, "擦除图片"))
        self.run_cleanup()
        self.assertEqual(self.cleaner.call_count, 2)
        self.board._revert_row(a["id"])
        Image.new("RGB", (90, 60), "purple").save(self.sources[1])
        self.run_cleanup()
        self.assertEqual(self.cleaner.call_count, 4)
        self.warning.assert_not_called()
        self.critical.assert_not_called()

    def test_failed_checkpoint_resumes_only_uncommitted_image(self):
        write = self.board._write_state

        def fail_second(project, steps, cursor):
            if "cleanup_revision" in project["panels"][1]:
                raise OSError("disk full")
            write(project, steps, cursor)

        with patch.object(self.board, "_write_state", side_effect=fail_second):
            self.run_cleanup()
        self.critical.assert_called_once()
        doc = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertIn("cleanup_revision", doc["panels"][0])
        self.assertNotIn("cleanup_revision", doc["panels"][1])
        self.reload()
        self.cleaner.reset_mock()
        self.run_cleanup()
        self.assertEqual([Path(c.args[0]) for c in self.cleaner.call_args_list], self.sources[1:])
        self.assertEqual(self.board.project["panels"][0]["image_rel"], doc["panels"][0]["image_rel"])

    def test_failed_image_is_retried_after_other_rows_succeed(self):
        self.sources[0].write_bytes(b"broken")
        self.run_cleanup()
        self.warning.assert_called_once()
        Image.new("RGB", (80, 60), "blue").save(self.sources[0])
        self.cleaner.reset_mock()
        self.run_cleanup()
        self.assertEqual([Path(c.args[0]) for c in self.cleaner.call_args_list], self.sources[:1])

    def test_legacy_batch_and_later_retouch_skip_only_the_earlier_images(self):
        rows = self.board.project["panels"]
        old_output = self.folder / "images" / "older-edit.png"
        shutil.copy2(self.sources[0], old_output)
        self.board._apply_image_versions({rows[0]["id"]: (old_output, False)}, CLEANUP_LABEL)
        retouch = self.folder / "images" / "retouch.png"
        shutil.copy2(old_output, retouch)
        self.board._apply_image_versions({rows[0]["id"]: (retouch, False)}, "擦除图片")
        new_image = self.folder / "images" / "new.png"
        shutil.copy2(self.sources[1], new_image)
        self.board.project["panels"][2].update(image_path=str(new_image), image_rel="images/new.png")
        self.board._save_project("截图入表")
        self.reload()
        self.run_cleanup()
        scanned = [Path(c.args[0]) for c in self.cleaner.call_args_list]
        self.assertEqual(scanned, [new_image] if hasattr(old_output.stat(), "st_birthtime_ns")
                         else [self.sources[1], new_image])
        self.assertTrue(all(p.get("cleanup_revision") for p in self.board.project["panels"]))
        self.assertEqual(self.board.project["panels"][0]["image_path"], str(retouch))
        self.critical.assert_not_called()
