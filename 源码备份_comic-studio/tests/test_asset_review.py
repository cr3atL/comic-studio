"""Exercise source evidence and CI exit behavior without network or installed binaries."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import asset_review as audit


class AssetReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "src"
        self.source.mkdir()
        for name in ("portable_tools.sha256", "portable_runtime.sha256", "release_base.json"):
            shutil.copyfile(audit.SOURCE / name, self.source / name)
        self.manifest = self.root / "assets/official_assets.json"
        self.catalog = self.root / audit.CATALOG
        self.official = json.loads((audit.ROOT / "assets/official_assets.json").read_bytes())
        names = {"assets/official_assets.json", "assets/jianying_templates.json"}
        for entries in self.official["packs"].values():
            names.update(entry["path"] for entry in entries if not entry["path"].endswith((".mov", ".onnx")))
        for name in names:
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(audit.ROOT / name, dest)

    def review(self):
        return audit.review(self.root, self.source)

    def reseal(self, path, data):
        """Supply a coherent digest to test semantic checks independently from byte checks."""
        path.write_bytes(data)
        for entries in self.official["packs"].values():
            for item in entries:
                if self.root / item["path"] == path:
                    item.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.manifest.write_text(json.dumps(self.official), encoding="utf-8")

    def test_extra_pack_checks_require_both_approved_archives(self):
        directory = self.root / "attachments"
        directory.mkdir()
        missing = audit.review(self.root, self.source, pack_dir=directory)
        self.assertFalse(missing["checks_passed"])
        self.assertIn("official/binaries", {entry["scope"] for entry in missing["needs_review"]})
        with patch.object(audit, "verify_archive") as check:
            result = audit.review(self.root, self.source, pack_dir=directory)
        self.assertEqual(check.call_count, 2)
        self.assertTrue(result["checks_passed"])
        self.assertEqual(result["official"]["verified_files"], 89)
        self.assertNotIn("official/binaries", {entry["scope"] for entry in result["needs_review"]})
        self.assertIn("tools/fonts", {entry["scope"] for entry in result["needs_review"]})

    def test_source_only_check_records_what_was_and_was_not_examined(self):
        report = self.review()
        self.assertTrue(report["checks_passed"], report["errors"])
        self.assertEqual(report["commercial"]["counts"], {"effect": 12, "transition": 12, "sfx": 52})
        self.assertEqual(report["commercial"]["rules"], 19)
        self.assertEqual(report["official"]["verified_files"], 61)
        self.assertEqual(len(report["official"]["not_in_source"]), 28)
        self.assertEqual(len(report["ocr"]["licenses"]), 3)
        self.assertEqual(len(report["inventories"]["runtime_notice_groups"]), 9)
        self.assertNotIn(str(self.root), json.dumps(report, ensure_ascii=False))
        pending = {item["scope"]: item for item in report["needs_review"]}
        self.assertEqual(len(pending["legacy/audio"]["sfx"]), 15)
        self.assertEqual(len(pending["legacy/audio"]["bgm"]), 2)
        self.assertEqual(len(pending["legacy/jianying"]["effects"]), 9)
        self.assertIn("tools/lama_model/big-lama.pt", pending["tools/lama_model"]["selected_files"])
        self.assertIn("tools/piper/models/zh_CN-huayan-medium.onnx", pending["tools/piper"]["selected_files"])
        self.assertIn("runtime", pending)

    def test_wrong_license_or_source_fails_even_after_refreshing_catalog_hash(self):
        for key, value in (("creator", "unknown"), ("url", "file:///asset"), ("license", "unknown"),
                           ("original", "../unrelated.png")):
            with self.subTest(key=key):
                doc = json.loads((audit.ROOT / audit.CATALOG).read_bytes())
                first = next(iter(doc["local_visuals"]["effect"].values()))
                first["source"][key] = value
                self.reseal(self.catalog, json.dumps(doc).encode())
                self.assertIn("来源", str(self.review()["errors"]))

    def test_missing_media_unregistered_replacement_and_stale_rule(self):
        wav = next((self.root / "assets/sfx").glob("*.wav"))
        previous = wav.read_bytes()
        wav.write_bytes(b"broken")
        self.assertFalse(self.review()["checks_passed"])
        wav.write_bytes(previous)
        doc = json.loads(self.catalog.read_bytes())
        first = next(iter(doc["sfx_catalog"].values()))
        first["filename"] = "旧音效.wav"
        self.reseal(self.catalog, json.dumps(doc).encode())
        self.assertIn("媒体包和来源目录", str(self.review()["errors"]))
        doc["director_rules"][0]["transition"] = "未登记"
        self.reseal(self.catalog, json.dumps(doc).encode())
        self.assertIn("编排规则", str(self.review()["errors"]))

    def test_ocr_requires_real_licenses_and_pinned_model_references(self):
        doc = self.root / audit.OCR_NOTES
        self.reseal(doc, doc.read_bytes().replace(b"ch_PP-OCRv4_det_mobile.onnx", b"unknown.onnx"))
        self.assertIn("OCR 来源", str(self.review()["errors"]))
        self.reseal(doc, (audit.ROOT / audit.OCR_NOTES).read_bytes())
        license_path = self.root / "assets/licenses/PaddleOCR-LICENSE.txt"
        self.reseal(license_path, b"placeholder")
        self.assertIn("许可文件", str(self.review()["errors"]))
        license_path.unlink()
        self.assertFalse(self.review()["checks_passed"])

    def test_optional_binary_if_present_is_not_exempt_from_hash_check(self):
        path = self.root / next(row["path"] for row in self.official["packs"]["ocr"]
                                if row["path"].endswith(".onnx"))
        path.write_bytes(b"invalid model")
        self.assertFalse(self.review()["checks_passed"])

    def test_inventory_detects_duplicate_tool_and_missing_license_group(self):
        tools = self.source / "portable_tools.sha256"
        raw = tools.read_bytes()
        tools.write_bytes(raw.rstrip() + b"\n" + raw.splitlines()[0] + b"\n")
        self.assertIn("重复", str(self.review()["errors"]))
        tools.write_bytes(raw)
        runtime = self.source / "portable_runtime.sha256"
        runtime.write_bytes(b"\n".join(line for line in runtime.read_bytes().splitlines()
                                       if b"  licenses/PyQt6/" not in line))
        self.assertIn("PyQt6", str(self.review()["errors"]))

    def test_same_version_release_pin_detects_archive_and_catalog_digest_changes(self):
        base = self.source / "release_base.json"
        pin = json.loads(base.read_bytes())
        self.assertEqual(self.review()["official"]["matched_base"]["version"], pin["version"])
        name = f"comicstudio-media-v{pin['version']}.zip"
        for key in (name, "official_assets.json"):
            modified = json.loads(base.read_bytes())
            modified["assets"][key]["sha256"] = "0" * 64
            base.write_text(json.dumps(modified), encoding="utf-8")
            self.assertIn("同版本基线不符", str(self.review()["errors"]))
            base.write_text(json.dumps(pin), encoding="utf-8")
        pin["version"] = "1.0.0"
        base.write_text(json.dumps(pin), encoding="utf-8")
        report = self.review()
        self.assertTrue(report["checks_passed"], report["errors"])
        self.assertIn("official/base", [i["scope"] for i in report["needs_review"]])

    def test_cli_exports_utf8_evidence_and_distinguishes_ci_failures(self):
        expected = self.review()
        with patch.object(audit, "review", return_value=expected):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(audit.main([]), 0)
                self.assertEqual(json.loads(output.getvalue()), expected)
            report = self.root / "证据.json"
            self.assertEqual(audit.main(["--strict", "--output", str(report)]), 2)
            self.assertEqual(json.loads(report.read_text(encoding="utf-8")), expected)
            expected["checks_passed"] = False
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main([]), 1)
