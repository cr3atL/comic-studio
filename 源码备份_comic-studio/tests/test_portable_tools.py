import hashlib
from pathlib import Path
import tempfile
import unittest
import zipfile

from build_portable_bundle import add_tools, PIPER_DLLS, REQUIRED_TOOLS, tool_files, TOOL_MANIFEST


class PortableToolsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.root / "tools.sha256"
        self.zip = self.root / "portable.zip"
        self.lines = {}
        for name in sorted(REQUIRED_TOOLS):
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(name.encode("utf8"))
            self.lines[name] = hashlib.sha256(file.read_bytes()).hexdigest() + "  " + name + "\n"
        self.manifest.write_text("".join(self.lines.values()), encoding="utf8")

    def test_reviewed_list_covers_offline_engines(self):
        names = set(tool_files(TOOL_MANIFEST))
        self.assertTrue(REQUIRED_TOOLS <= names)
        self.assertEqual({p.split("/")[1] for p in names}, {
            "lama_worker", "lama_model", "fonts", "ffmpeg", "realesrgan", "piper",
        })
        self.assertFalse(any(p.endswith(".pyc") or "__pycache__" in p for p in names))
        for model in ("realesrgan-x4plus-anime", "realesrgan-x4plus", "realesr-animevideov3-x2",
                      "realesr-animevideov3-x3", "realesr-animevideov3-x4"):
            for ext in (".bin", ".param"):
                self.assertIn("tools/realesrgan/models/" + model + ext, names)

    def test_only_reviewed_files_and_runtime_copies(self):
        (self.root / "tools/lama_model/personal.pt").write_bytes(b"private")
        with zipfile.ZipFile(self.zip, "w") as archive:
            add_tools(archive, self.root, self.manifest)
        with zipfile.ZipFile(self.zip) as archive:
            self.assertEqual(set(archive.namelist()), REQUIRED_TOOLS | PIPER_DLLS.keys())
            for target, source in PIPER_DLLS.items():
                self.assertEqual(archive.read(target), archive.read(source))

    def test_missing_or_changed_model_fails_build(self):
        path = self.root / "tools/lama_model/big-lama.pt"
        path.write_bytes(b"truncated")
        with zipfile.ZipFile(self.zip, "w") as archive, self.assertRaisesRegex(ValueError, "big-lama.pt"):
            add_tools(archive, self.root, self.manifest)
        path.unlink()
        with zipfile.ZipFile(self.zip, "w") as archive, self.assertRaises(FileNotFoundError):
            add_tools(archive, self.root, self.manifest)

    def test_rejects_missing_essential_duplicate_and_unsafe_path(self):
        model = self.lines.pop("tools/lama_model/big-lama.pt")
        for suffix in ("", model + model, model + model.replace("lama_model", "..")):
            self.manifest.write_text("".join(self.lines.values()) + suffix, encoding="utf8")
            with self.assertRaises(ValueError):
                tool_files(self.manifest)
