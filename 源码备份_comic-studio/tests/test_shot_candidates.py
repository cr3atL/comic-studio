"""Synthetic artwork only. Exercise slicing, framing and both offline UI entry paths."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image, ImageDraw
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QPushButton

from desktop.browser_pane import BrowserPane, _AutoScrollConfigDialog
from desktop.shot_editor import ShotEditorDialog
from desktop.slice_review_dialog import SliceReviewDialog
from engines.shot_candidates import FULL, analyze_shot, cuts_region, pixel_box, work_image
from engines.slicer import slice_long_comic_array


def artwork(count=2, bubble=False):
    image = Image.new("RGB", (640, 840), "white")
    draw = ImageDraw.Draw(image)
    if count:
        draw.ellipse((55, 300, 240, 552), fill="#bd6e2b")
    if count > 1:
        draw.ellipse((352, 265, 600, 521), fill="#2a4d65")
    if bubble:
        draw.ellipse((130, 33, 510, 237), fill="white", outline="black", width=8)
        for x in range(235, 430, 32):
            draw.rectangle((x, 90, x+14, 162), fill="black")
    return image


def panel(image):
    return dict(image=image, width=image.width, height=image.height, recommended=True)


class LocalFramingTests(unittest.TestCase):
    def test_no_height_fallback_in_a_continuous_action(self):
        drawing = Image.new("RGB", (320, 4000), "white")
        draw = ImageDraw.Draw(drawing)
        draw.line((5, 0, 315, 4000), fill="#1e4c89", width=40)
        draw.line((315, 0, 5, 4000), fill="#632f23", width=40)
        frame = np.asarray(drawing)
        panels = slice_long_comic_array(frame)
        self.assertEqual(len(panels), 1)
        self.assertTrue(np.array_equal(np.asarray(panels[0]["image"]), frame))
        analysis = analyze_shot(panels[0]["image"])
        self.assertTrue(analysis["long"])
        self.assertEqual(len(analysis["candidates"]), 1)
        self.assertIn("疑似连续动作", analysis["warnings"])
        self.assertGreater(len(slice_long_comic_array(frame, preserve_continuous=False)), 1)

    def test_recognizes_clear_horizontal_and_vertical_boundaries(self):
        rng = np.random.default_rng(22)
        tile = rng.integers(10, 210, (250, 240, 3), dtype=np.uint8)
        row = np.hstack([tile, np.full((250, 14, 3), 255, np.uint8), tile])
        chapter = np.vstack([row, np.full((24, row.shape[1], 3), 255, np.uint8), row])
        self.assertEqual(len(slice_long_comic_array(chapter)), 4)
        self.assertEqual(len(slice_long_comic_array(chapter, split_side_by_side=False)), 2)

    def test_off_center_subject_and_two_subjects_stay_intact(self):
        for count in (1, 2):
            image = artwork(count)
            panels = slice_long_comic_array(image)
            self.assertEqual(len(panels), 1)
            self.assertEqual(panels[0]["image"], image)
            result = analyze_shot(image)
            self.assertEqual(len(result["regions"]), count)
            self.assertEqual(result["candidates"][0]["box"], list(FULL))
            self.assertEqual(sum(c["kind"] == "subject" for c in result["candidates"]), count)
            self.assertEqual(any(c["kind"] == "group" for c in result["candidates"]), count > 1)
            self.assertTrue(result["long"])
            self.assertFalse(analyze_shot(image, "9:16")["long"])

    def test_suggestions_fit_target_and_do_not_cut_speech_bubbles(self):
        image = artwork(bubble=True)
        result = analyze_shot(image)
        self.assertIn("疑似对白", result["warnings"])
        bubble, = [r for r in result["regions"] if r["kind"] == "dialogue"]
        self.assertGreater(len(result["candidates"]), 1)
        for item in result["candidates"][1:]:
            l, t, r, b = pixel_box(item["box"], image.size)
            self.assertAlmostEqual((r-l)/(b-t), 4/3, delta=.02)
            self.assertFalse(cuts_region(item["box"], bubble["box"]))

    def test_blank_and_low_information_are_not_force_cropped(self):
        blank = artwork(0)
        result = analyze_shot(blank)
        self.assertEqual(result["regions"], [])
        self.assertIn("近乎空白", result["warnings"])
        self.assertFalse(slice_long_comic_array(blank)[0]["recommended"])
        faint = np.broadcast_to(np.linspace(200, 248, 324, dtype=np.uint8)[None, :, None], (450, 324, 3))
        sparse, = slice_long_comic_array(faint)
        self.assertEqual(sparse["tag"], "画面信息极少")
        self.assertTrue(sparse["recommended"])
        image = Image.new("RGB", (160, 3000), "#e0e0e0")
        ImageDraw.Draw(image).line((3, 0, 154, 2980), fill="black")
        self.assertEqual(len(analyze_shot(image)["candidates"]), 1)

    def test_metadata_no_back_reference_or_duplicate_original(self):
        image = artwork()
        analysis = analyze_shot(image)
        first = work_image(image, 9, analysis, (.15, .1, .85, .5), manual=True)
        last = work_image(image, 9, analysis, (0, .5, 1, 1), manual=True)
        self.assertIs(first.info["comic_source"], image)
        self.assertIs(last.info["comic_source"], image)
        self.assertEqual(first.info["comic_index"], 9)
        self.assertTrue(last.info["comic_manual"])
        self.assertEqual(last.info["comic_crop"], [0., .5, 1., 1.])
        self.assertNotIn("comic_source", image.info)
        first.info["comic_regions"][0]["box"][0] = .99
        self.assertNotEqual(first.info["comic_regions"], last.info["comic_regions"])
        full = work_image(image, 9, analysis)
        self.assertNotIn("comic_source", full.info)
        self.assertFalse(full.info["comic_manual"])
        self.assertEqual(full.info["comic_crop"], list(FULL))
        with self.assertRaises(ValueError):
            work_image(image, 9, analysis, (0, .7, 1, .2))


class FramingDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.image = artwork(bubble=True)
        self.batch = Mock(return_value=True)
        self.review = SliceReviewDialog(self.image, initial_panels=[panel(self.image), panel(artwork(1))],
                                        import_batch=self.batch)
        self.addCleanup(self.review.close)
        self.review.show()
        QTest.qWait(5)

    def test_original_number_after_filtering_and_no_implicit_cuts(self):
        self.assertEqual(len(self.review.cards), 2)
        self.review.cards[0].chk.click()
        self.review.btn_import.click()
        shots = self.batch.call_args.args[0]
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0].info["comic_index"], 2)
        self.assertFalse(shots[0].info["comic_manual"])

    def test_drag_lock_move_restore_and_add_another_framing(self):
        editor = ShotEditorDialog(self.review.panels[0], "4:3", self.review)
        self.addCleanup(editor.close)
        editor.show()
        QTest.qWait(10)
        canvas = editor.canvas
        start, end = QPoint(30, 80), QPoint(210, 196)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(canvas, end)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=end)
        l, t, r, b = pixel_box(canvas.box, self.image.size)
        self.assertAlmostEqual((r-l)/(b-t), 4/3, delta=.02)
        selected = canvas.box
        pos = canvas._rect(selected).center().toPoint()
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=pos)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=pos + QPoint(14, 25))
        self.assertGreater(canvas.box[0], selected[0])
        editor._append()
        self.assertEqual(len(editor.crops), 2)
        self.assertTrue(editor.apply.isEnabled())
        editor._remove()
        self.assertEqual(len(editor.crops), 1)
        next(b for b in editor.findChildren(QPushButton) if b.text() == "恢复原格").click()
        self.assertEqual(canvas.box, FULL)

    def test_deliberate_multi_shot_edits_unroll_consecutively_in_original_coordinates(self):
        def choose(dialog):
            dialog._update(dialog.options.itemData(1))
            dialog._append()
            return QDialog.DialogCode.Accepted

        with patch.object(ShotEditorDialog, "exec", choose):
            self.review.cards[0].edit.click()
        self.assertEqual([p["number"] for p in self.review.panels], [1, 1, 2])
        self.review.btn_import.click()
        shots = self.batch.call_args.args[0]
        self.assertEqual([s.info["comic_index"] for s in shots], [1, 1, 2])
        for shot in shots[:2]:
            self.assertIs(shot.info["comic_source"], self.image)
            self.assertTrue(shot.info["comic_manual"])
            self.assertEqual(shot.info["comic_regions"], shots[0].info["comic_regions"])
        self.assertNotEqual(shots[0].info["comic_crop"], shots[1].info["comic_crop"])

    def test_original_manual_split_merge_undo_and_compact_grid(self):
        self.review.resize(440, 420)
        QTest.qWait(10)
        self.assertEqual(self.review._columns, 1)
        self.assertEqual(self.review.scroll.horizontalScrollBar().maximum(), 0)
        self.review._split_panel(0)
        a, b, other = self.review.panels
        self.assertEqual(a["number"], b["number"])
        self.assertEqual(a["height"] + b["height"], self.image.height)
        self.review._merge_with_prev(1)
        self.assertEqual(self.review.panels[0]["crop"], FULL)
        self.review.btn_undo.click()
        self.assertEqual(len(self.review.panels), 3)
        self.review.btn_undo.click()
        self.assertEqual(len(self.review.panels), 2)
        self.review._merge_with_prev(1)
        self.assertEqual(self.review.panels[0]["image"].height, 2*self.image.height)
        self.review.btn_undo.click()
        self.review.aspect.setCurrentText("9:16")
        self.assertFalse(self.review.panels[0]["analysis"]["long"])


    def test_declining_import_or_cancelling_edit_keeps_selection(self):
        with patch.object(ShotEditorDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            self.review.cards[0].edit.click()
        self.assertFalse(self.review.btn_undo.isEnabled())
        self.batch.return_value = False
        self.review.btn_import.click()
        self.assertTrue(self.review.isVisible())
        self.assertEqual(self.review.selected_flags, [True, True])

    def test_local_crops_outlive_the_temporary_stitch(self):
        pane = QDialog()
        self.addCleanup(pane.close)
        pane._import_batch = self.batch
        pane._apply_scroll_slices = BrowserPane._apply_scroll_slices.__get__(pane)

        def split_and_accept(dialog):
            dialog._split_panel(0)
            dialog._confirm_import()
            return dialog.result()

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "artwork.png"
            self.image.save(path)
            with patch.object(SliceReviewDialog, "exec", split_and_accept):
                BrowserPane._slice_local_comic_tab(pane, SimpleNamespace(image_paths=[path]))
        first, second = self.batch.call_args.args[0]
        self.assertIs(first.info["comic_source"], second.info["comic_source"])
        self.assertEqual(first.info["comic_source"], self.image)
        self.assertEqual(first.tobytes() + second.tobytes(), self.image.tobytes())

    def test_browser_offers_both_entry_paths_and_local_page_is_reviewable(self):
        config = _AutoScrollConfigDialog()
        self.assertTrue(config.get_options()["auto_import"])
        next(b for b in config.findChildren(QPushButton) if "筛选" in b.text()).click()
        self.assertFalse(config.get_options()["auto_import"])
        with tempfile.TemporaryDirectory() as temp:
            paths = [Path(temp) / name for name in ("01.png", "02.png")]
            self.image.save(paths[0])
            self.image.resize((320, 420)).save(paths[1])
            seen = []

            def capture(image, *args, **kwargs):
                seen.append((image.shape, kwargs))

            pane = SimpleNamespace(_apply_scroll_slices=capture)
            BrowserPane._slice_local_comic_tab(pane, SimpleNamespace(image_paths=paths))
            self.assertEqual(seen, [((1680, 640, 3), {"auto_import": False, "local": True})])
        pane = SimpleNamespace(_import_batch=self.batch)
        with patch("desktop.browser_pane.slice_long_comic_array",
                   return_value=[dict(panel(self.image), recommended=False), panel(artwork(1))]):
            BrowserPane._apply_scroll_slices(pane, self.image, "standard", "测试", auto_import=True)
        shot, = self.batch.call_args.args[0]
        self.assertEqual(shot.info["comic_index"], 2)
        self.assertFalse(shot.info["comic_manual"])
        self.assertTrue(shot.info["comic_regions"])
