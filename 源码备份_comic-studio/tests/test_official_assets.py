import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave
import zipfile

from official_assets import MANIFEST, ROOT, build_archive, checked_bytes, read_manifest, verify_archive


class OfficialAssetsTests(unittest.TestCase):
    def test_catalog_and_source_checkout(self):
        manifest = read_manifest(MANIFEST)
        catalog = json.loads((ROOT / "assets/commercial_assets.json").read_bytes())
        media = set()
        for directory, catalog_items in [("sfx", catalog["sfx_catalog"]),
                                         ("effects", catalog["local_visuals"]["effect"]),
                                         ("transitions", catalog["local_visuals"]["transition"])]:
            for item in catalog_items.values():
                self.assertEqual(item["source"]["license"], "CC0-1.0")
                self.assertTrue(item["source"]["original"])
                media.add(f"assets/{directory}/{item['filename']}")
        self.assertEqual({e["path"] for e in manifest["packs"]["media"]},
                         media | {"assets/commercial_assets.json", "assets/素材授权说明.md"})
        for entries in manifest["packs"].values():
            for entry in entries:
                if not entry["path"].endswith((".mov", ".onnx")):
                    checked_bytes(ROOT, entry)

    def test_pack_is_reproducible_and_ignores_unlisted_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            assets = root / "assets"
            assets.mkdir()
            (assets / "sfx.wav").write_bytes(b"sound")
            (assets / "private.wav").write_bytes(b"keep local")
            notes = assets / "素材授权说明.md"
            notes.write_bytes(b"credit\r\n")
            entries = [{"path": "assets/sfx.wav", "size": 5, "sha256": hashlib.sha256(b"sound").hexdigest()},
                       {"path": "assets/素材授权说明.md", "size": 7, "sha256": hashlib.sha256(b"credit\n").hexdigest()}]
            archive = root / "media.zip"
            build_archive(root, archive, entries)
            first = archive.read_bytes()
            notes.write_bytes(b"credit\n")
            build_archive(root, archive, list(reversed(entries)))
            self.assertEqual(first, archive.read_bytes())
            with zipfile.ZipFile(archive) as pack:
                self.assertEqual(set(pack.namelist()), {e["path"] for e in entries})

            (assets / "sfx.wav").write_bytes(b"other")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                build_archive(root, archive, entries)
            self.assertEqual(first, archive.read_bytes())
            (assets / "sfx.wav").unlink()
            with self.assertRaises(FileNotFoundError):
                build_archive(root, archive, entries)
            self.assertEqual(first, archive.read_bytes())

    def test_archive_verification_rejects_extra_or_changed_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "assets").mkdir()
            entry = {"path": "assets/sfx.wav", "size": 5, "sha256": hashlib.sha256(b"sound").hexdigest()}
            (root / entry["path"]).write_bytes(b"sound")
            archive = root / "media.zip"
            build_archive(root, archive, [entry])
            original = archive.read_bytes()
            pinned = {"size": len(original), "sha256": hashlib.sha256(original).hexdigest()}
            with zipfile.ZipFile(archive, "a") as pack:
                pack.comment = b"unexpected extra payload"
            with self.assertRaisesRegex(ValueError, "Archive size or SHA-256"):
                verify_archive(archive, [entry], pinned)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify_archive(archive, [{**entry, "sha256": "0" * 64}])
            with zipfile.ZipFile(archive, "a") as pack:
                pack.writestr("data/private.wav", b"private")
            with self.assertRaisesRegex(ValueError, "extra"):
                verify_archive(archive, [entry])

    def test_manifest_rejects_out_of_scope_paths_and_case_collisions(self):
        entry = {"path": "assets/sfx/one.wav", "size": 1, "sha256": "f" * 64}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "manifest.json"
            for name in ("assets/../data/photo", "data/photo", "assets/C:audio", "assets/sfx/ONE.wav"):
                with self.subTest(name=name):
                    candidate = {"version": "1.1.0", "packs": {"ocr": [], "media": [entry, {**entry, "path": name}]}}
                    path.write_text(json.dumps(candidate), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "path"):
                        read_manifest(path)

    @unittest.skipUnless(os.environ.get("COMICSTUDIO_ASSET_PACK_DIR"), "Set COMICSTUDIO_ASSET_PACK_DIR for runtime verification")
    def test_release_packs_in_application_engines(self):
        from PIL import Image, ImageDraw, ImageFont
        import config
        from engines import local_ocr, smart_director

        self.assertEqual(Path(config.ASSETS_DIR).resolve(), ROOT / "assets")
        manifest = read_manifest(MANIFEST)
        directory = Path(os.environ["COMICSTUDIO_ASSET_PACK_DIR"])
        with tempfile.TemporaryDirectory() as folder:
            install = Path(folder)
            for pack, entries in manifest["packs"].items():
                path = directory / f"comicstudio-{pack}-v{manifest['version']}.zip"
                verify_archive(path, entries, manifest["archives"][pack])
                with zipfile.ZipFile(path) as archive:
                    archive.extractall(install)
            assets = install / "assets"
            shutil.copyfile(ROOT / "assets/jianying_templates.json", assets / "jianying_templates.json")
            with (patch.object(smart_director, "ASSETS_DIR", str(assets)),
                  patch.object(smart_director, "_TEMPLATES_CACHE", None),
                  patch.object(config, "ASSETS_DIR", str(assets))):
                catalog = json.loads((assets / "commercial_assets.json").read_bytes())
                for kind, items in catalog["local_visuals"].items():
                    for label, item in items.items():
                        visual = smart_director.get_local_visual(kind, label)
                        self.assertTrue(Path(visual["path"]).is_relative_to(assets))
                        stream = json.loads(subprocess.check_output([
                            config.FFPROBE_EXE, "-v", "error", "-count_frames", "-show_entries",
                            "stream=width,height,pix_fmt,nb_read_frames,duration", "-of", "json", visual["path"],
                        ]))["streams"][0]
                        self.assertEqual((stream["width"], stream["height"]), (item["width"], item["height"]))
                        self.assertIn("yuva", stream["pix_fmt"])
                        self.assertGreater(int(stream["nb_read_frames"]), 0)
                        self.assertAlmostEqual(float(stream["duration"]), item["duration"], delta=0.002)
                for label, item in catalog["sfx_catalog"].items():
                    path, _ = smart_director.get_sfx_file_path(label)
                    self.assertTrue(Path(path).is_relative_to(assets))
                    with wave.open(path) as wav:
                        self.assertEqual((wav.getframerate(), wav.getsampwidth()), (48000, 2))
                        frames = wav.getnframes()
                        self.assertEqual(len(wav.readframes(frames)), frames * wav.getnchannels() * 2)
                        self.assertAlmostEqual(frames / wav.getframerate(), item["duration"], delta=0.002)
                ocr = local_ocr.LocalComicOCR()
                self.assertEqual(Path(ocr.models_dir), assets / "ocr_models")
                for lang, phrase in [("en", "Hello2026"), ("ja", "日本語"), ("ko", "한국어")]:
                    with self.subTest(lang=lang):
                        image = Image.new("RGB", (460, 150), "white")
                        font = ImageFont.truetype(str(Path(config.FONTS_DIR) / f"{lang}.ttf"), 52)
                        ImageDraw.Draw(image).text((25, 20), phrase, font=font, fill="black")
                        result = ocr.scan_image_bubbles(image, source_lang=lang)
                        self.assertEqual([b["src"] for b in result["bubbles"]], [phrase])
