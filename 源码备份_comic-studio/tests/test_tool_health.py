"""Offline coverage for component checks, custom paths and diagnostics."""
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import config
import diagnostics
from engines import manhwa_translator as translator
from engines import tool_health as health


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.digest = hashlib.sha256(b"contents").hexdigest()
        self.path = self.root / "reviewed.sha256"

    def test_embedded_hash_list_matches_source_contract(self):
        manifest = health.read_tool_manifest()
        name = "tools/ffmpeg/ffmpeg.exe"
        self.assertIn(name, manifest)
        self.assertEqual({n.split("/")[1] for n in manifest}, set(health.COMPONENTS) - {"ocr"})
        manifest.pop(name)
        self.assertIn(name, health.read_tool_manifest())
        embedded = types.SimpleNamespace(MANIFEST_TEXT=f"{self.digest}  {name}\n")
        self.path.write_text(f"{self.digest}  tools/piper/piper.exe\n")
        with patch.object(sys, "frozen", True, create=True), \
                patch.dict(sys.modules, {"engines._bundled_tools": embedded}):
            self.assertEqual(health.read_tool_manifest(), {name: self.digest})
            self.assertEqual(health.read_tool_manifest(self.path), {"tools/piper/piper.exe": self.digest})

    def test_manifest_cannot_escape_the_tree_or_use_ambiguous_names(self):
        for bad in ("../x", "tools/../x", "D:/tools/ffmpeg.exe", "tools/a/NUL.exe", "tools/a/sub\\file",
                    "tools/a/$name:stream", "tools/a./x", "TOOLS/a/b", "tools/foo/bar "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.path.write_text(f"{self.digest}  {bad}\n")
                health.read_tool_manifest(self.path)
        self.path.write_text(f"{self.digest}  tools/A/file\n{self.digest}  tools/a/file\n")
        with self.assertRaises(ValueError):
            health.read_tool_manifest(self.path)

    def test_deep_check_identifies_changes_and_leaves_extra_files_alone(self):
        names = ["tools/a/" + name for name in ("good", "missing", "changed")]
        folder = self.root / "tools" / "a"
        folder.mkdir(parents=True)
        (folder / "good").write_bytes(b"contents")
        (folder / "changed").write_bytes(b"not-reviewed")
        (folder / "extra").write_bytes(b"user")
        manifest = dict.fromkeys(names, self.digest)
        with patch.object(hashlib, "file_digest", side_effect=AssertionError):
            quick = health.check_tool_files(self.root, manifest)
        self.assertEqual(list(quick.values()), ["present", "missing", "present"])
        deep = health.check_tool_files(self.root, manifest, deep=True)
        self.assertEqual(list(deep.values()), ["verified", "missing", "modified"])
        self.assertEqual((folder / "extra").read_bytes(), b"user")
        with self.assertRaises(InterruptedError):
            health.check_tool_files(self.root, manifest, deep=True, cancelled=lambda: True)

    @unittest.skipUnless(sys.platform == "win32", "Windows junctions")
    def test_junction_is_not_followed(self):
        import _winapi
        (self.root / "tools").mkdir()
        other = self.root / "user"
        other.mkdir()
        (other / "file").write_bytes(b"contents")
        entry = self.root / "tools" / "a"
        _winapi.CreateJunction(str(other), str(entry))
        try:
            manifest = {"tools/a/file": self.digest}
            self.assertEqual(health.check_tool_files(self.root, manifest, deep=True),
                             {"tools/a/file": "unreadable"})
        finally:
            entry.rmdir()


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = self.root / "settings.json"
        defaults = {**config.DEFAULT_SETTINGS, "data_dir": str(self.root / "data"),
                    "jianying_drafts_dir": str(self.root),
                    **{k: str(self.root / v) for k, v in health.TOOL_PATHS.items()}}
        self.enterContext(patch.multiple(config, BASE_DIR=str(self.root), ASSETS_DIR=str(self.root / "assets"),
                                        IS_FROZEN=True, DEFAULT_SETTINGS=defaults, SETTINGS_FILE=str(self.settings),
                                        _session_data_dir=None))

    def write_tool(self, name, content=b"MZfixture"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_portable_mode_never_auto_selects_developer_machine_tools(self):
        legacy = self.write_tool("legacy/ffmpeg.exe")
        config.DEFAULT_SETTINGS["ffmpeg_exe"] = str(legacy)
        expected = str(self.root / "tools/ffmpeg/ffmpeg.exe")
        self.assertEqual(config._pick_path("tools/ffmpeg/ffmpeg.exe", str(legacy)), expected)
        self.assertEqual(config.load_settings()["ffmpeg_exe"], expected)
        self.assertEqual(config.save_settings({"ffmpeg_exe": str(legacy)})["ffmpeg_exe"], str(legacy))

    def test_custom_tool_wins_and_does_not_get_forgotten_after_detach(self):
        standard = self.write_tool(health.TOOL_PATHS["ffmpeg_exe"])
        self.write_tool(health.TOOL_PATHS["ffprobe_exe"])
        custom = self.write_tool("独立目录/my-ffmpeg.exe")
        other = self.write_tool("独立目录/worker.exe")
        self.write_tool(health.TOOL_PATHS["lama_worker_exe"])
        config.save_settings({"ffmpeg_exe": str(custom), "lama_worker_exe": str(other)})
        original = self.settings.read_bytes()
        self.assertEqual(config.load_settings()["lama_worker_exe"], str(other))
        self.assertEqual(config.load_settings()["ffmpeg_exe"], str(custom))
        self.assertTrue(config.get_tool_status()["components"]["ffmpeg"].custom)
        custom.unlink()
        self.assertEqual(config.load_settings()["ffmpeg_exe"], str(standard))
        self.assertEqual(self.settings.read_bytes(), original)
        self.write_tool("独立目录/my-ffmpeg.exe")
        self.assertEqual(config.load_settings()["ffmpeg_exe"], str(custom))
        self.assertEqual(config.save_settings({"ffmpeg_exe": ""})["ffmpeg_exe"], str(standard))

    def test_quick_check_does_not_execute_programs_or_hash_the_installation(self):
        for key in ("ffmpeg_exe", "piper_exe", "piper_model", "realesrgan_exe"):
            self.write_tool(health.TOOL_PATHS[key])
        self.write_tool("assets/ocr_models/ch_PP-OCRv4_det_mobile.onnx")
        with patch("subprocess.run", side_effect=AssertionError), patch("subprocess.Popen", side_effect=AssertionError), \
                patch.object(hashlib, "file_digest", side_effect=AssertionError), \
                patch.object(health, "read_tool_manifest", side_effect=AssertionError):
            status = config.get_tool_status()
        for key in ("ocr_ready", "piper_ready", "ffmpeg_ready", "lama_ready", "realesrgan_ready", "fonts_ready"):
            self.assertFalse(status[key])
        self.assertIn("korean_PP", status["components"]["ocr"].issues[0])
        self.assertIn("ffprobe", status["components"]["ffmpeg"].issues[0])
        self.assertFalse(self.settings.exists())
        self.write_tool("assets/ocr_models/korean_PP-OCRv4_rec_mobile.onnx")
        self.write_tool(health.TOOL_PATHS["ffprobe_exe"])
        status = config.get_tool_status()
        self.assertTrue(status["ffmpeg_ready"])
        self.assertTrue(status["ocr_ready"])

    def test_malformed_optional_paths_do_not_prevent_reading_settings(self):
        self.settings.write_text(json.dumps({"realesrgan_models": None, "ffmpeg_exe": "\x00", "fonts_dir": []}))
        status = config.get_tool_status()
        self.assertFalse(status["fonts_ready"])
        self.assertFalse(status["ffmpeg_ready"])
        self.assertEqual(status["settings"]["data_dir"], str(self.root / "data"))

    def test_component_activation_takes_precedence_only_over_defaults(self):
        from engines.tool_packages import component_digest, component_files
        group = "ffmpeg"
        manifest = health.read_tool_manifest()
        checksum = component_digest(component_files(group, manifest))
        base = self.root / ".components" / group
        base.mkdir(parents=True)
        marker = base / "active"
        marker.write_text(checksum)
        folder = base / checksum[:20]
        selected = self.write_tool(folder / "ffmpeg.exe")
        self.write_tool(folder / "ffprobe.exe")
        standard = self.write_tool(health.TOOL_PATHS["ffmpeg_exe"])
        custom = self.write_tool("my-tools/my-ffmpeg.exe")
        self.assertEqual(config.save_settings({"ffmpeg_exe": str(standard)})["ffmpeg_exe"], str(selected))
        self.assertTrue(config.get_tool_status()["components"][group].active)
        self.assertFalse(config.get_tool_status()["components"][group].custom)
        files = {"tools/ffmpeg/ffmpeg.exe": hashlib.sha256(selected.read_bytes()).hexdigest()}
        standard.write_bytes(b"alternate")
        result = health.check_tool_files(self.root, files, deep=True, active={group: folder})
        self.assertEqual(list(result.values()), ["verified"])
        self.assertEqual(config.save_settings({"ffmpeg_exe": str(custom)})["ffmpeg_exe"], str(custom))
        self.assertTrue(config.get_tool_status()["components"][group].custom)
        config.save_settings({"ffmpeg_exe": str(selected)})
        marker.unlink()
        self.assertEqual(config.load_settings()["ffmpeg_exe"], str(standard))


class PrivacyTests(unittest.TestCase):
    def test_formatter_filters_header_pairs_credentials_images_and_tracebacks(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(diagnostics._SafeFormatter("%(message)s"))
        logger = logging.Logger("test")
        logger.addHandler(handler)
        for message in ("Authorization: Bearer hidden", "Cookie: first=hidden; second=hidden",
                        '{"api_key": "hidden", "refresh_token": "hidden", "password":"hidden with spaces"}',
                        "https://name:hidden@example.org/status?key=hidden#hidden",
                        "data:image/jpeg;base64,hidden", "GH_TOKEN=hidden", "x-goog-api-key: hidden",
                        "Bearer hidden", "sk-proj-hidden0123456789"):
            logger.error("service %s", message)
        try:
            raise RuntimeError("Authorization: Basic hidden")
        except RuntimeError:
            logger.exception("HTTP 403")
        text = stream.getvalue()
        self.assertIn("HTTP 403", text)
        self.assertIn("example.org/status", text)
        self.assertNotIn("hidden", text)

    def test_translator_errors_do_not_include_raw_remote_content(self):
        url = "https://example.invalid?key=hidden"
        for exc in (HTTPError(url, 401, "hidden", {}, io.BytesIO(b"hidden")), URLError("hidden")):
            with patch.object(translator.urllib.request, "urlopen", side_effect=exc), \
                    self.assertRaises(RuntimeError) as caught:
                translator._http_post_json(url, {"prompt": "hidden"})
            self.assertNotIn("hidden", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
        with self.assertRaisesRegex(ValueError, "JSON") as caught:
            translator._extract_json_payload("hidden")
        self.assertNotIn("hidden", str(caught.exception))
