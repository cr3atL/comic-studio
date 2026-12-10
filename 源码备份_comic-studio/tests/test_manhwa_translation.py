import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageChops, ImageDraw, ImageFont

import config
from engines import local_ocr, manhwa_translator as translator
from engines.chapter_exporter import export_translated_chapter_for_ai


def line(text, x, y, w, h):
    return dict(text=text, x1=x, y1=y, x2=x + w, y2=y + h, w=w, h=h,
                cx=x + w / 2, cy=y + h / 2, white_bg=True, conf=.99)


def bubble(text, x1, y1, x2, y2):
    return dict(src=text, x1=x1, y1=y1, x2=x2, y2=y2)


def response(translations):
    return {"choices": [{"message": {"content": json.dumps(translations)}}]}


class OcrTests(unittest.TestCase):
    def test_real_models_auto_and_explicit(self):
        models = local_ocr.LocalComicOCR()
        if not all((Path(models.models_dir) / name).is_file()
                   for name, _ in local_ocr._REC_MODELS.values()) or not models.is_ready():
            self.skipTest("requires the portable OCR models")
        cases = [
            ("en", "I CAN HEAR YOU CLEARLY!", "ICANHEARYOUCLEARLY!"),
            ("ja", "待ってください！", "待ってください!"),
            ("ko", "지금 나한테 무슨 말을 하는 거야?", "지금나한테무슨말을하는거야?"),
        ]
        for lang, phrase, expected in cases:
            with self.subTest(lang=lang):
                font_path = Path(config.FONTS_DIR) / f"{lang}.ttf"
                if not font_path.is_file():
                    self.skipTest("requires the portable Japanese, Korean and Latin font files")
                im = Image.new("RGB", (850, 150), "white")
                ImageDraw.Draw(im).text((24, 35), phrase, font=ImageFont.truetype(str(font_path), 48), fill="black")
                with patch.object(models, "recognize_crops", wraps=models.recognize_crops) as rec:
                    result = models.scan_image_bubbles(im, "auto")["bubbles"]
                    self.assertIn(lang, [c.kwargs["lang"] for c in rec.call_args_list if c.args[0]])
                    self.assertEqual([b["src"].replace(" ", "") for b in result], [expected])
                    rec.reset_mock()
                    self.assertTrue(models.scan_image_bubbles(im, lang)["bubbles"])
                    self.assertEqual([c.kwargs["lang"] for c in rec.call_args_list], [lang])

    def test_row_order_and_noise(self):
        lines = [
            line("下行", 40, 142, 58, 34),
            line("右半", 89, 116, 32, 12),
            line("左半", 36, 119, 49, 16),
            line("ASURA SCANS", 41, 250, 92, 16),
            line("surascan", 41, 300, 92, 16),
            line("o-or-", 41, 350, 92, 16),
            line("Lord Asura", 42, 405, 85, 16),
        ]
        result = local_ocr._group_lines_into_bubbles(lines, 400, 500)
        self.assertEqual([b["src"] for b in result], ["左半 右半 下行", "Lord Asura"])


class TranslationTests(unittest.TestCase):
    def test_batches_retry_only_missing_rows_and_keep_indices(self):
        texts = ["HELLO", "待って日本語", "말", "already fine"] + [f"Phrase {i}" for i in range(8)]
        calls = []

        def mock_post(url, request, **_):
            raw = request["messages"][-1]["content"]
            sent = re.findall(r"^\d+\. (.+)$", raw, re.M)
            calls.append(sent)
            if len(calls) == 1:
                return response({"translations": {"1": "HELLO", "2": "待って日本語",
                                                   "3": None, **{str(i): "译文" for i in range(4, 11)}}})
            if len(calls) == 2:
                return response({"items": ["你好", "请等等", "말"]})
            return response({"1": "后句一", "2": "后句二"})

        cfg = {"kind": "openai", "base_url": "https://example.invalid/chat/completions"}
        with patch.object(translator, "_http_post_json", side_effect=mock_post):
            outputs = translator.translate_texts_batch_fast(texts, cfg)
        self.assertEqual(calls, [texts[:10], texts[:3], texts[10:]])
        self.assertEqual(outputs, ["你好", "请等等", "", *["译文"] * 7, "后句一", "后句二"])

    def test_adjacent_images_merge_and_return_exact_image_bounds(self):
        im = Image.new("RGB", (1001, 1510), "white")
        first = {"pil": im, "x": 12, "y": 100, "w": 500.5, "h": 755}
        second = {"pil": im, "x": 12, "y": 740, "w": 500.5, "h": 755}
        ocr = Mock()
        ocr.scan_image_bubbles.side_effect = [
            {"bubbles": [bubble("WE NEED", 302, 1420, 686, 1509),
                         bubble("Neighbor one", 50, 290, 180, 310), bubble("Neighbor two", 50, 315, 180, 333)]},
            {"bubbles": [bubble("WE NEED TO RUN", 297, 131, 695, 298), bubble("ASURASCANS", 1, 5, 201, 30),
                         bubble("not translated", 991, 1470, 1010, 1520)]},
        ]
        translated_sources, rendered = [], []

        def translate(sources, cfg, context):
            translated_sources.extend(sources)
            return ["" if src == "not translated" else "快跑" for src in sources]

        with patch.object(local_ocr, "get_local_ocr", return_value=ocr), \
                patch.object(translator, "is_image_mostly_blank", return_value=False), \
                patch.object(translator, "translate_texts_batch_fast", side_effect=translate):
            result = translator.translate_chapter_images_fast([first, second], {},
                on_batch_ready=lambda items, done, total: rendered.extend(items), batch_size=20)
        self.assertCountEqual(translated_sources, ["Neighbor one", "Neighbor two", "WE NEED TO RUN", "not translated"])
        self.assertEqual(result["total_bubbles"], 3)
        self.assertEqual(result["untranslated_bubbles"], 1)
        early = next(b for b in result["entries_bubbles"][0] if b["src"] == "WE NEED TO RUN")
        late, = result["entries_bubbles"][1]
        self.assertEqual(early, dict(lx=302, ly=1420, lw=384, lh=89, type="speech",
                                     src="WE NEED TO RUN", zh="快跑", bubble_id=late["bubble_id"]))
        self.assertEqual((late["lx"], late["ly"], late["lw"], late["lh"]), (297, 131, 398, 167))
        live = next(b for b in rendered if b["src"] == late["src"])
        self.assertEqual((live["x"], live["y"], live["w"], live["h"]), (160.5, 805.5, 199, 83.5))

    def test_complementary_cut_and_independent_entries(self):
        im = Image.new("RGB", (300, 200))
        scans = [{"bubbles": [bubble("Meet me at the", 45, 160, 125, 200)]},
                 {"bubbles": [bubble("at the station", 44, 0, 126, 29)]}]
        results = []
        for entries in ([{"pil": im, "y": 0}, {"pil": im, "y": 200}], [{"pil": im}, {"pil": im}]):
            ocr = Mock()
            ocr.scan_image_bubbles.side_effect = scans
            with patch.object(local_ocr, "get_local_ocr", return_value=ocr), \
                    patch.object(translator, "is_image_mostly_blank", return_value=False), \
                    patch.object(translator, "translate_texts_batch_fast",
                                 side_effect=lambda src, cfg, context: ["去车站见面"] * len(src)):
                results.append(translator.translate_chapter_images_fast(entries, {}))
        merged, separate = results
        self.assertEqual(merged["total_bubbles"], 1)
        for index in (0, 1):
            self.assertEqual(merged["entries_bubbles"][index][0]["src"], "Meet me at the station")
        self.assertEqual(separate["total_bubbles"], 2)
        with TemporaryDirectory() as temp:
            packed = [{"pil": im, "bubbles": merged["entries_bubbles"][i]} for i in (0, 1)]
            delivery = export_translated_chapter_for_ai(packed, temp, "跨屏测试")
            self.assertEqual(delivery["bubble_count"], 1)
            transcript = Path(delivery["transcript_txt"]).read_text(encoding="utf-8")
            self.assertEqual(transcript.count("去车站见面"), 1)
            # Export pads the OCR box by six pixels and clamps it to the capture.
            for i, expected in enumerate(((39, 154, 131, 200), (38, 0, 132, 35)), 1):
                with Image.open(Path(delivery["raw_dir"]) / f"{i:03}.png") as original:
                    self.assertIsNone(ImageChops.difference(im, original).getbbox())
                with Image.open(Path(delivery["translated_dir"]) / f"{i:03}.png") as exported:
                    self.assertEqual(ImageChops.difference(im, exported).getbbox(), expected)

    def test_chapter_caps_legacy_batch_size_and_single_screen_skips_failed_result(self):
        im = Image.new("RGB", (400, 400))
        bubbles = [bubble(f"Text {i}", 12, 10 + i * 18, 28, 24 + i * 18) for i in range(13)]
        cfg = {"kind": "local_fast", "model": "test"}
        ocr = Mock()
        ocr.scan_image_bubbles.return_value = {"bubbles": [
            {**b, "left": 30, "right": 70, "top": b["y1"] * 2.5,
             "bottom": b["y2"] * 2.5, "type": "speech"} for b in bubbles
        ]}
        sizes = []

        def translate(sources, cfg, context_lines=None):
            sizes.append(len(sources))
            return ["" if src == "Text 11" else "译文" for src in sources]

        with patch.object(local_ocr, "get_local_ocr", return_value=ocr), \
                patch.object(translator, "is_image_mostly_blank", return_value=False), \
                patch.object(translator, "translate_texts_batch_fast", side_effect=translate):
            result = translator.translate_chapter_images_fast([{"pil": im}], cfg, batch_size=20)
            self.assertEqual(sizes, [10, 3])
            self.assertEqual(result["total_bubbles"], 12)
            single = translator.translate_manhwa_image(im, cfg)
            self.assertEqual(len(single["bubbles"]), 12)
            self.assertNotIn("Text 11", [b["src"] for b in single["bubbles"]])
