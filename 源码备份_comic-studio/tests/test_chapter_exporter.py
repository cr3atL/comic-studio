import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from engines.chapter_exporter import (
    export_chapter_package_from_images, export_chapter_package_from_scroll_frames,
    export_translated_chapter_for_ai, render_translated_bubbles_on_image,
)


def bubble(text, left, top, width=85, height=40, **metadata):
    return {"zh": text, "lx": left, "ly": top, "lw": width, "lh": height, **metadata}


class TranslatedChapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="译整话验收-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "漫画图片"

    def image(self, color, size=(200, 600)):
        image = Image.new("RGB", size, color)
        self.addCleanup(image.close)
        return image

    def test_order_original_pixels_burned_positions_and_three_columns(self):
        backgrounds = [(24, 60, 95), (55, 87, 66), (91, 42, 50)]
        images = [self.image(color) for color in backgrounds]
        result = export_translated_chapter_for_ai([
            {"pil": images[0], "bubbles": [
                bubble("明白。", 45, 563, 115, 60, bubble_id=5, x=900, y=2400),
                bubble("左边。", 5, 70),
                bubble("右边。", 105, 70),
                bubble("开始。", 45, 12),
            ]},
            {"pil": images[1], "bubbles": [
                bubble("明白。", 45, -14, 115, 56, bubble_id=5),
                bubble("明白。", 45, 150, bubble_id=6),
            ]},
            {"pil": images[2], "bubbles": [
                {"zh": "结束。", "x": 25, "y": 90, "w": 100, "h": 35},
                bubble("无效位置", 400, 160),
                bubble("无效数字", 35, float("nan")),
            ]},
        ], self.root, "第 07 集", "https://example.invalid/07")

        self.assertEqual((result["raw_count"], result["sheet_count"], result["bubble_count"], result["mode"]),
                         (3, 1, 6, "translated_ai"))
        package = Path(result["chapter_dir"])
        self.assertEqual(package.name, "第_07_集_已译给AI")
        self.assertEqual({p.name for p in package.iterdir()},
                         {"01_原图", "02_译文版图", "03_AI读图页", "04_整话台词译文.txt", "info.json"})
        ordered = sorted(Path(result["raw_dir"]).iterdir())
        self.assertEqual([p.name for p in ordered], ["001.png", "002.png", "003.png"])
        for original, path in zip(images, ordered):
            with Image.open(path) as saved:
                self.assertEqual(saved.size, original.size)
                self.assertEqual(saved.tobytes(), original.tobytes())
        for number, bgcolor, near_box in zip(range(1, 4), backgrounds, [(44, 598), (45, 0), (25, 95)]):
            with Image.open(Path(result["translated_dir"]) / f"{number:03d}.png") as translated:
                self.assertEqual(translated.getpixel((199, 50)), bgcolor)
                self.assertIn(translated.getpixel(near_box), [(255, 255, 255), (148, 163, 184)])
                self.assertIn((15, 23, 42), [color for _, color in translated.getcolors(1024)])
        with Image.open(Path(result["sheets_dir"]) / "sheet_01.jpg") as sheet:
            self.assertEqual(sheet.size, (3 * 680 + 4 * 12, 2040 + 34 + 24))
            for i, color in enumerate(backgrounds):
                actual = sheet.getpixel((45 + i * 692, 1000))
                self.assertTrue(all(abs(a - b) < 5 for a, b in zip(actual, color)))
        lines = Path(result["transcript_txt"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[2:], [
            "[图001]", "  - 开始。", "  - 左边。", "  - 右边。", "  - 明白。", "",
            "[图002]", "  - 明白。", "", "[图003]", "  - 结束。",
        ])
        meta = json.loads((package / "info.json").read_bytes())
        self.assertEqual(meta["source_url"], "https://example.invalid/07")
        self.assertEqual(meta["translated_count"], 3)
        self.assertEqual(meta["folder_name"], package.name)

    def test_same_dialogue_suppressed_only_at_matching_document_position(self):
        first = self.image("#777777", (200, 200))
        second = self.image("#777777", (400, 400))
        result = export_translated_chapter_for_ai([
            {"pil": first, "x": 50, "y": 0, "w": 200, "h": 200,
             "bubbles": [bubble("站住！", 20, 155, src="Stop!")]},
            {"pil": second, "x": 50, "y": 150, "w": 200, "h": 200,
             "bubbles": [bubble("站住！", 40, 10, 170, 80, src="Stop!"),
                         bubble("站住！", 40, 150, 170, 80, src="Stop!")]},
            {"pil": first, "bubbles": [bubble("站住！", 20, 155, src="Stop!")]},
        ], self.root, "重复")
        lines = Path(result["transcript_txt"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines.count("  - 站住！"), 3)
        self.assertEqual(result["bubble_count"], 3)
        with Image.open(Path(result["translated_dir"]) / "002.png") as image:
            self.assertEqual(image.getpixel((40, 10)), (255, 255, 255))
            self.assertEqual(image.getpixel((40, 150)), (255, 255, 255))

    def test_same_name_preserved_and_partial_export_cleaned_up(self):
        sample = [{"pil": self.image("#587264"), "bubbles": [bubble("记录。", 15, 20)]}]
        first = export_translated_chapter_for_ai(sample, self.root, r"..\CON")
        self.assertEqual(Path(first["chapter_dir"]).name, "漫画_CON_已译给AI")
        present = Path(first["chapter_dir"]) / "existing.txt"
        present.write_text("保留我", encoding="utf-8")
        before = sorted(p.relative_to(self.root) for p in self.root.rglob("*"))
        with patch("engines.chapter_exporter._build_ai_reading_sheets", side_effect=OSError("写图失败")):
            with self.assertRaisesRegex(OSError, "写图失败"):
                export_translated_chapter_for_ai(sample, self.root, r"..\CON")
        self.assertEqual(before, sorted(p.relative_to(self.root) for p in self.root.rglob("*")))
        second = export_translated_chapter_for_ai(sample, self.root, r"..\CON")
        self.assertEqual(Path(second["chapter_dir"]).name, Path(first["chapter_dir"]).name + " (2)")
        self.assertEqual(present.read_text(encoding="utf-8"), "保留我")
        self.assertEqual(present.parent.parent, self.root)

    def test_missing_images_fails_without_publishing(self):
        with self.assertRaisesRegex(ValueError, "未能成功保存"):
            export_translated_chapter_for_ai([{"pil": None}], self.root, "空章")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bubble_renderer_keeps_input_open_and_clips_boundary(self):
        source = self.image("#6c322a", (120, 85))
        with render_translated_bubbles_on_image(source, [bubble("边缘气泡", -9, -2, 95, 36)]) as result:
            self.assertEqual(result.getpixel((2, 2)), (255, 255, 255))
            self.assertEqual(result.getpixel((110, 70)), source.getpixel((110, 70)))
            self.assertIn((15, 23, 42), [color for _, color in result.getcolors(1024)])
        self.assertEqual(source.getpixel((2, 2)), (108, 50, 42))

    def test_existing_original_and_rolling_previews(self):
        image = self.image("#071009", (80, 200))
        drawing = ImageDraw.Draw(image)
        for i in range(image.height):
            drawing.line((0, i, 79, i), ((i * 71) % 250, (i * 11) % 230, (i * 3) % 170))
        self.root.mkdir()
        paths = [self.root / f"frame{i}.png" for i in range(2)]
        for y, path in zip((0, 72), paths):
            with image.crop((0, y, 80, y + 128)) as crop:
                crop.save(path)

        ordinary = export_chapter_package_from_images(paths, self.root, "常规")
        self.assertEqual(Path(ordinary["sheets_dir"]).name, "02_AI读图页")
        self.assertEqual((Path(ordinary["raw_dir"]) / "001.png").read_bytes(), paths[0].read_bytes())
        capture = {"positions": [0, 72]}
        rolled = export_chapter_package_from_scroll_frames(paths, [72], 1, self.root, "滚屏", "",
                                                          "scroll_capture", capture)
        self.assertEqual(rolled["scroll_capture"], capture)
        self.assertTrue((Path(rolled["chapter_dir"]) / "整话长图.jpg").is_file())
        with Image.open(Path(rolled["raw_dir"]) / "001.png") as saved:
            self.assertEqual(saved.size, image.size)
            self.assertEqual(saved.tobytes(), image.tobytes())

    def test_tall_panel_populates_successive_columns(self):
        image = self.image((163, 42, 27), (100, 700))
        ImageDraw.Draw(image).rectangle((0, 353, 99, 699), fill=(28, 137, 51))
        result = export_translated_chapter_for_ai([{"pil": image}], self.root, "长漫画")
        self.assertEqual(result["bubble_count"], 0)
        with Image.open(Path(result["sheets_dir"]) / "sheet_01.jpg") as sheet:
            self.assertEqual(sheet.size, (2 * 680 + 3 * 12, 2400 + 34 + 24))
            first = sheet.getpixel((50, 1200))
            second = sheet.getpixel((742, 1200))
            self.assertGreater(first[0], first[1])
            self.assertGreater(second[1], second[0])


if __name__ == "__main__":
    unittest.main()
