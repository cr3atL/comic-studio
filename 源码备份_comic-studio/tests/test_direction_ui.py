from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication

import config
from desktop.direction_dialog import DirectionOptions, DirectionReview, start_direction
from desktop.shot_editor import ShotEditorDialog
from desktop.storyboard_pane import StoryboardPane
from engines.project_store import create_project, load_project
from engines.shot_candidates import work_image
from tests.test_direction_job import answer, data, region


class DirectionDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = create_project(root/"projects", "分镜验收")
        self.folder = root/"projects"/project["id"]
        cfg = {**config.DEFAULT_SETTINGS, "data_dir": str(root)}
        self.enterContext(patch("desktop.storyboard_pane.load_settings", return_value=cfg))
        self.board = StoryboardPane()
        self.addCleanup(self.close_board)
        self.board.resize(980, 720)
        self.board.show()
        self.original = Image.new("RGB", (400, 1400), "#f3f5fa")
        draw = ImageDraw.Draw(self.original)
        draw.ellipse((100, 105, 300, 305), fill="#db6356")
        draw.rectangle((110, 1070, 290, 1250), fill="#3868bd")
        self.info = dict(regions=[region(.1, "星星"), region(.78, "月亮")])
        self.enterContext(patch("desktop.direction_dialog.QMessageBox.warning",
                                side_effect=AssertionError("unexpected warning")))
        self.enterContext(patch("desktop.direction_dialog.QMessageBox.critical",
                                side_effect=AssertionError("unexpected error")))

    def close_board(self):
        self.board.close()
        self.board.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def saved(self):
        return load_project(self.folder.parent, self.folder.name)[0]["panels"]

    def test_input_scope_and_source_reframe_preserve_text_and_undo(self):
        work = work_image(self.original, 53, self.info, [0., 0., 1., .35], manual=True)
        self.assertTrue(self.board.receive_batch_images([work]))
        first = self.saved()[0]
        self.assertEqual(first["source_number"], 53)
        with Image.open(self.folder / first["backup_rel"]) as src:
            self.assertEqual(src.size, (400, 1400))
        self.board.row_widgets[first["id"]].txt_script.setPlainText("我的口播")
        def split(dlg):
            dlg.crops = [(0., 0., 1., .4), (0., .6, 1., 1.)]
            return 1
        with patch.object(ShotEditorDialog, "exec", split):
            self.board._reframe_row(first["id"])
        a, b = self.saved()[:2]
        self.assertEqual((a["text"], b["text"]), ("我的口播", ""))
        self.assertEqual(a["backup_rel"], b["backup_rel"])
        self.assertEqual(a["source_image_id"], b["source_image_id"])
        self.assertNotEqual(a["id"], b["id"])
        self.board._restore_edit(False)
        self.assertEqual(self.saved()[0]["source_rect"], first["source_rect"])
        self.assertFalse(self.saved()[1].get("image_rel"))

    def test_release_only_offers_single_algorithms_and_can_discard(self):
        from engines.direction_job import run_direction
        self.board.receive_batch_images([work_image(self.original, 53, self.info)])
        row = self.board.project["panels"][0]
        row.update(text="星星\n月亮", duration=4., caption_source_text="星星\n月亮",
                   caption_cues=[dict(text="星星", start=0., end=1.95), dict(text="月亮", start=2., end=4.)])
        opts = DirectionOptions(self.board)
        opts.edit_style.setCurrentIndex(opts.edit_style.findData("v2"))
        self.assertTrue(opts.engine.isHidden())
        self.assertEqual([opts.edit_style.itemData(i) for i in range(opts.edit_style.count())],
                         ["dev", "v2", "fusion"])
        for i, count in ((1,1), (2,2), (0,2)):
            opts.edit_style.setCurrentIndex(i)
            result = run_direction(self.board.project, self.folder, opts.settings())
            review = DirectionReview(self.board, result.project, "4:3", result)
            self.assertFalse(hasattr(review, "version"))
            review.slider.setValue(2222)
            self.assertEqual(review.row["id"], row["id"])
            self.assertEqual(review.caption.text(), "月亮")
            self.assertEqual(len(review.segments), count)
            review.reject()
        self.assertNotIn("direction_plan", row)
        opts.close()

    def test_editor_renders_both_segments_and_cancel_does_not_publish(self):
        work = work_image(self.original, 53, self.info)
        self.board.receive_batch_images([work])
        first = self.board.project["panels"][0]
        first.update(text="星星\n月亮", duration=4., caption_source_text="星星\n月亮",
                     caption_cues=[dict(text="星星", start=0., end=1.95), dict(text="月亮", start=2., end=4.)])
        self.board._save_project()
        before = (self.folder / "project.json").read_bytes()
        def setup(dialog):
            dialog.engine.setCurrentIndex(1)
            return 1
        def inspect(dlg):
            dlg.show()
            self.app.processEvents()
            self.assertEqual(len(dlg.segments), 2)
            self.assertEqual(dlg.caption.text(), "星星")
            dlg.slider.setValue(2100)
            self.assertEqual(dlg.caption.text(), "月亮")
            self.assertFalse(dlg.screen.pixmap().isNull())
            dlg.filter.setChecked(True)
            self.assertFalse(dlg.visible)
            dlg.filter.setChecked(False)
            self.assertEqual(dlg.visible[0]["id"], first["id"])
            dlg.hide()
            return 0
        def respond(prompt, images):
            return {"panels": [answer(row) for row in data(prompt)["rows"]]}
        with patch.object(DirectionOptions, "exec", setup), \
                patch("engines.direction_job.AntigravityClient.request", side_effect=respond):
            with patch.object(DirectionReview, "exec", inspect):
                start_direction(self.board)
            self.assertEqual((self.folder/"project.json").read_bytes(), before)
            with patch.object(DirectionReview, "exec", return_value=1):
                start_direction(self.board)
        self.assertIsNone(self.board._worker)
        self.assertEqual(len(self.saved()[0]["direction_plan"]["segments"]), 2)
        self.board._restore_edit(False)
        self.assertNotIn("direction_plan", self.saved()[0])
        self.board._restore_edit(True)
        editor = self.board.row_widgets[first["id"]]
        self.assertIn("×2", editor.btn_kf.text())
        editor.txt_script.setPlainText("精修后的新文案")
        self.assertIn("重新编排", editor.btn_kf.text())
        self.board._restore_edit(False)
        self.assertIn("×2", editor.btn_kf.text())
        review = DirectionReview(self.board, self.board.project, "4:3")
        review.slider.setValue(2400)
        self.assertEqual(review.caption.text(), "月亮")
        review.deleteLater()

    def test_local_has_no_cloud_opt_in_and_draft_is_explicit(self):
        self.board.receive_batch_images([self.original])
        options = DirectionOptions(self.board)
        self.assertFalse(options.settings()["ai"])
        options.aspect.setCurrentText("9:16")
        options.scope.setCurrentIndex(1)
        self.assertEqual(options.settings()["aspect"], "4:3")
        self.assertFalse(options.aspect.isEnabled())
        self.assertTrue(options.privacy.isHidden())
        draft = DirectionOptions(self.board, True)
        self.assertTrue(draft.settings()["ai"])
        self.assertFalse(draft.privacy.isHidden())
        with patch("engines.direction_job.AntigravityClient", side_effect=AssertionError), \
                patch.object(DirectionOptions, "exec", return_value=1), \
                patch.object(DirectionReview, "exec", return_value=1):
            start_direction(self.board)
        self.assertIn("direction_plan", self.saved()[0])
