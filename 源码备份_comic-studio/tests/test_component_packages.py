import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from component_pack import build_component
from engines import tool_packages as packages
from engines.tool_health import read_tool_manifest


class OfflineComponentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "source"
        self.user = self.root / "installed"
        self.user.mkdir()
        self.output = self.root / "output"
        self.name = "tools/fonts/zh-hans.ttf"
        self.data = b"reviewed-font"
        self.original = self.user / self.name
        self.original.parent.mkdir(parents=True)
        self.original.write_bytes(b"original")
        path = self.source / self.name
        path.parent.mkdir(parents=True)
        path.write_bytes(self.data)
        (path.parent / "private.ttf").write_bytes(b"private")
        manifest = {self.name: hashlib.sha256(self.data).hexdigest()}
        self.enterContext(patch("component_pack.read_tool_manifest", return_value=manifest))
        self.enterContext(patch("engines.tool_packages.read_tool_manifest", return_value=manifest))
        self.zip = build_component(self.source, "fonts", self.output)

    def test_stage_activate_reuse_and_return_to_builtin(self):
        self.assertEqual(packages.active_tools(self.user), {})
        with zipfile.ZipFile(self.zip) as z:
            self.assertEqual(z.namelist(), [self.name])
        folder = packages.install(self.user, "fonts", self.zip)
        self.assertEqual(packages.active_tools(self.user), {"fonts_dir": folder})
        self.assertEqual((folder / "zh-hans.ttf").read_bytes(), self.data)
        self.assertEqual(packages.install(self.user, "fonts", self.zip), folder)
        packages.rollback(self.user, "fonts")
        self.assertTrue(folder.is_dir())
        self.assertEqual(packages.active_tools(self.user), {})
        self.assertEqual(self.original.read_bytes(), b"original")

    def test_extra_wrong_damaged_and_traversal_entries_leave_active_intact(self):
        folder = packages.install(self.user, "fonts", self.zip)
        for names in ({self.name: self.data, "config.json": b"test"}, {self.name: b"bad"},
                      {"tools/fonts/../../bad": b"escape"}, {"tools/other/tool": b"unknown"}):
            with zipfile.ZipFile(self.zip, "w") as z:
                for name, data in names.items():
                    z.writestr(name, data)
            with self.assertRaises(ValueError):
                packages.install(self.user, "fonts", self.zip)
            self.assertEqual(packages.active_tools(self.user), {"fonts_dir": folder})
            self.assertEqual(self.original.read_bytes(), b"original")
            self.assertFalse(list(self.user.rglob(".tmp-*")))
        self.assertFalse(list(self.user.rglob("bad")))

    def test_interrupted_switch_inactive_until_retry(self):
        with patch("engines.tool_packages.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                packages.install(self.user, "fonts", self.zip)
        self.assertEqual(packages.active_tools(self.user), {})
        folder = packages.install(self.user, "fonts", self.zip)
        packages.rollback(self.user, "fonts")
        (folder / "zh-hans.ttf").write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "校验失败"):
            packages.install(self.user, "fonts", self.zip)
        self.assertEqual(packages.active_tools(self.user), {})

    def test_wrong_marker_cannot_choose_a_path(self):
        folder = packages.install(self.user, "fonts", self.zip)
        (folder.parent / "active").write_bytes(b"../" + b"a" * 61)
        self.assertEqual(packages.active_directories(self.user), {})

    def test_unchanged_skipped_and_unapproved_content_rejected(self):
        self.assertIsNone(build_component(self.source, "fonts", self.output, previous="same"))
        (self.source / self.name).write_bytes(b"modified")
        other = self.root / "other"
        with self.assertRaisesRegex(ValueError, "清单"):
            build_component(self.source, "fonts", other)
        self.assertFalse(list(other.iterdir()))

    def test_component_boundaries_and_runtime_dependencies(self):
        manifest = read_tool_manifest()
        inventory = {group: packages.component_files(group, manifest) for group in packages.GROUPS}
        self.assertEqual(set().union(*inventory.values()),
                         set(manifest) | set(packages.PIPER_DLLS) | {"tools/ffmpeg/SOURCE.txt"})
        for member, source in packages.PIPER_DLLS.items():
            self.assertEqual(inventory["piper"][member], manifest[source])
        with self.assertRaises(ValueError):
            packages.component_files("ocr", manifest)
        with self.assertRaises(ValueError):
            packages.rollback(self.user, "../other")
