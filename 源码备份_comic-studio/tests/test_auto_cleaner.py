from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from engines.auto_cleaner import clean_comic_panel_file, safe_white_margin_crop


class _NoText:
    def _detect_window(self, *_args, **_kwargs):
        return []


def panel():
    image = np.full((680, 480, 3), 255, dtype=np.uint8)
    image[32:552, 20:460] = (156, 104, 91)
    cv2.putText(image, "CLACK", (157, 621), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (30, 30, 30), 2, cv2.LINE_AA)
    return image


class WhiteMarginTests(unittest.TestCase):
    def test_isolated_monochrome_footer_crops_at_exact_last_artwork_row(self):
        source = panel()
        cropped, info = safe_white_margin_crop(source)
        np.testing.assert_array_equal(cropped, source[32:552, 20:460])
        self.assertEqual(info["cropped"], (440, 520))

    def test_protects_color_and_attached_or_ambiguous_artwork(self):
        for change in ("color", "attached", "inset", "colored sky"):
            with self.subTest(change=change):
                source = panel()
                if change == "color":
                    source[610, 175] = (149, 102, 74)
                elif change == "attached":
                    source[546:607, 169:172] = (32, 32, 32)
                elif change == "inset":
                    cv2.rectangle(source, (135, 588), (358, 631), (32, 32, 32), 2)
                else:
                    source[553:631, 45:435] = (255, 247, 234)
                cropped, _ = safe_white_margin_crop(source)
                self.assertGreaterEqual(cropped.shape[0], 590)

    def test_side_and_top_ink_and_blank_input(self):
        source = panel()[:552].copy()
        source[3:34, 233] = 0
        source[189, :25] = 0
        cropped, _ = safe_white_margin_crop(source)
        self.assertEqual(cropped[3, 233, 0], 0)
        self.assertEqual(cropped[189, 0, 0], 0)
        white = np.full((100, 90, 3), 255, dtype=np.uint8)
        np.testing.assert_array_equal(safe_white_margin_crop(white)[0], white)

    def test_atomic_output_failure_preserves_original_and_previous_file(self):
        with tempfile.TemporaryDirectory(prefix="图片裁边-") as folder:
            source = Path(folder) / "原图.png"
            previous = Path(folder) / "清理结果.png"
            encoded = cv2.imencode(".png", panel())[1].tobytes()
            source.write_bytes(encoded)
            previous.write_bytes(encoded)
            with patch("engines.auto_cleaner.os.replace", side_effect=PermissionError("file busy")):
                with self.assertRaises(PermissionError):
                    clean_comic_panel_file(str(source), str(previous), _NoText())
            self.assertEqual(source.read_bytes(), encoded)
            self.assertEqual(previous.read_bytes(), encoded)
            self.assertEqual(set(Path(folder).iterdir()), {source, previous})
            report = clean_comic_panel_file(str(source), str(previous), _NoText())
            self.assertTrue(report["trimmed"] and report["changed"])
            self.assertEqual((report["width"], report["height"]), (440, 520))
            self.assertEqual(source.read_bytes(), encoded)
