import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from engines.captions import cues_from_words, panel_cues, split_caption
from engines.smart_director import ASPECT_MAP, compute_panel_keyframes, detect_subject_focus


class SubtitleTests(unittest.TestCase):
    def test_wraps_and_word_timestamps(self):
        text = "他喊了\n声放马过来吧。第二句！"
        self.assertEqual(split_caption(text), ["他喊了声放马过来吧。", "第二句！"])
        words = [dict(text="他喊了声放马过来吧", offset=1000000, duration=8000000),
                 dict(text="第二句", offset=16000000, duration=5000000)]
        cues = cues_from_words(text, words)
        self.assertEqual([c["start"] for c in cues], [.1, 1.6])
        self.assertAlmostEqual(cues[0]["end"], .9)
        self.assertEqual(cues_from_words("不同文案", words), [])

    def test_preserves_imported_gaps_and_recalculates_after_edit(self):
        panel = dict(text="第一句。第二句。", caption_source_text="第一句。第二句。",
                     caption_cues=[dict(text="第一句。", start=.08, end=.65),
                                   dict(text="第二句。", start=1.1, end=2.3)])
        self.assertEqual(panel_cues(panel, 3), panel["caption_cues"])
        panel["text"] = "新文案。下一句。"
        cues = panel_cues(panel, 2)
        self.assertEqual([c["text"] for c in cues], ["新文案。", "下一句。"])
        self.assertEqual(cues[0]["end"], cues[1]["start"])
        self.assertEqual(cues[-1]["end"], 2)


class CameraTests(unittest.TestCase):
    def test_does_not_average_subject_with_a_distant_empty_bubble(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "panel.png"
            im = Image.new("RGB", (240, 960), "white")
            draw = ImageDraw.Draw(im)
            draw.ellipse((8, 10, 230, 210), outline="black", width=3)
            draw.ellipse((35, 720, 202, 885), fill="#e3ad87", outline="#374050", width=8)
            draw.ellipse((80, 760, 102, 780), fill="#302735")
            im.save(path)
            focus = detect_subject_focus(path, "4:3", "他睁开了眼睛")
            self.assertGreater(focus["fy"], .72)

    def test_subject_and_canvas_coverage_on_short_and_long_clips(self):
        for iw, ih in ((780, 3200), (2800, 800), (500, 510)):
            for aspect, (cw, ch) in ASPECT_MAP.items():
                for duration in (.08, 15.):
                    for mode in ("up", "down", "left", "right", "zoom_out", "fast_drop_y",
                                 "fast_whip_x", "fast_slam_zoom", "none"):
                        fx, fy = .70, .78
                        plan = compute_panel_keyframes(iw, ih, duration, mode, aspect, fx, fy)
                        tracks = {t["property_type"]: t["points"] for t in plan["keyframes"]}
                        for i in range(len(tracks.get("KFTypeScaleX", [0]))):
                            def val(prop, fallback):
                                return tracks[prop][i][1] if prop in tracks else fallback
                            sc = val("KFTypeScaleX", plan["scale"])
                            tx = val("KFTypePositionX", plan["tx"])
                            ty = val("KFTypePositionY", plan["ty"])
                            fit = min(cw/iw, ch/ih)*sc
                            rw, rh = iw*fit/cw, ih*fit/ch
                            self.assertLessEqual(abs(tx), rw-1+1e-7)
                            self.assertLessEqual(abs(ty), rh-1+1e-7)
                            self.assertLess(abs((2*fx-1)*rw+tx), 1.)
                            self.assertLess(abs((2*fy-1)*rh-ty), 1.)
                        for points in tracks.values():
                            self.assertEqual(points[0][0], 0.)
                            self.assertEqual(points[-1][0], duration)


if __name__ == "__main__":
    unittest.main()
