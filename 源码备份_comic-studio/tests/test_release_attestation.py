"""Local release checks with disposable keys and synthetic files. No GitHub or real executables."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from Crypto.PublicKey import RSA
from portable_update import APP, GITHUB_REPO, LAUNCHER, REPO, asset_names
import release_assets as assets
import release_attestation as att
from release_inventory import asset_url, base_assets


class ReleaseAttestationTests(unittest.TestCase):
    version, base = "1.99.1", "1.99.0"
    notes = "测试版本。"
    head = "a" * 40

    @classmethod
    def setUpClass(cls):
        cls.key = RSA.generate(3072)
        cls.public = cls.key.public_key()
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        program = Path(temp.name)
        cls.dist = program / "release"
        (program / APP).write_bytes(b"demo program")
        (program / LAUNCHER).write_bytes(b"demo launcher")
        with patch.object(assets.subprocess, "run") as launcher:
            assets.build(program, cls.dist, cls.key, cls.version, cls.notes, cls.head)
        launcher.assert_called_once()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "release"
        shutil.copytree(self.dist, self.out)
        self.files = [self.out / name for name in asset_names(self.version)]
        self.sidecars = [self.out / name for name in att.attestation_names(self.version)]
        self.report = {
            "version": self.version, "commit": self.head, "mode": "patch",
            "base": self.base, "base_commit": "b" * 40,
            "reused": {name: {"size": 100, "sha256": "1" * 64, "url": asset_url(self.base, name)}
                       for name in base_assets(self.base)},
        }
        self.update_plan()

    def update_plan(self):
        self.report["upload"] = {p.name: assets.metadata(p) for p in self.files}
        self.report["bytes"] = sum(item["size"] for item in self.report["upload"].values())

    def write(self):
        return att.write_attestation(self.out, self.key, self.notes, self.files, self.report)

    def verify(self):
        return att.verify_attestation(self.out, self.public, self.notes, self.files, self.report)

    def legacy(self):
        assets.verify_bundle(self.out, self.public, self.version, self.notes, self.head)

    def resign(self, raw):
        self.files[1].write_bytes(raw)
        self.files[2].write_bytes(assets.sign(self.key, raw))

    def test_patch_binds_original_uploads_and_reused_source_without_client_changes(self):
        original = {p: p.read_bytes() for p in self.files}
        report = deepcopy(self.report)
        (self.out / "preflight.json").write_bytes(b"report")
        (self.out / base_assets(self.base)[0]).write_bytes(b"older baseline")
        self.assertEqual(self.write(), self.sidecars)
        self.assertEqual(self.report, report)
        self.assertEqual(original, {p: p.read_bytes() for p in self.files})
        self.legacy()
        with patch("release_attestation.sign", side_effect=AssertionError("verification must be offline")):
            self.assertEqual(self.verify(), self.sidecars)
        raw = json.loads(self.sidecars[0].read_bytes())
        self.assertEqual((raw["repo"], raw["client_repo"]), (GITHUB_REPO, REPO))
        self.assertEqual(raw["notes_sha256"], hashlib.sha256(self.notes.encode()).hexdigest())
        self.assertEqual(raw["reused"], report["reused"])
        self.assertEqual(set(raw["upload"]), set(report["upload"]))
        for p in self.files:
            expected = {**report["upload"][p.name], "url": asset_url(self.version, p.name)}
            self.assertEqual(raw["upload"][p.name], expected)

    def test_reject_stale_notes_plan_assets_or_signature(self):
        self.write()
        original = deepcopy(self.report)
        name = base_assets(self.base)[0]
        for field, value in (("commit", "c" * 40), ("base_commit", "d" * 40), ("mode", "full")):
            self.report = {**original, field: value}
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify()
        for field, value in (("size", 101), ("sha256", "f" * 64), ("url", "file:///untrusted")):
            self.report = deepcopy(original)
            self.report["reused"][name][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify()
        self.report = original
        with self.assertRaises(ValueError):
            att.verify_attestation(self.out, self.public, "different", self.files, self.report)
        self.files[2].write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.verify()
        self.update_plan()
        with self.assertRaisesRegex(ValueError, "不符"):
            self.verify()
        self.sidecars[1].write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.verify()

    def test_missing_partial_existing_and_unexpected_files_are_never_overwritten(self):
        with self.assertRaises(FileNotFoundError):
            self.verify()
        first, second = self.sidecars
        first.write_bytes(b"existing")
        for method in (self.write, self.verify):
            with self.assertRaisesRegex(ValueError, "成对"):
                method()
        self.assertFalse(second.exists())
        second.write_bytes(b"other")
        with self.assertRaises(FileExistsError):
            self.write()
        self.assertEqual([p.read_bytes() for p in self.sidecars], [b"existing", b"other"])

    def test_reject_unlisted_archive_duplicate_name_and_source_substitution(self):
        extra = self.out / base_assets(self.version)[0]
        extra.write_bytes(b"not part of this patch")
        with self.assertRaisesRegex(ValueError, "未列明"):
            self.write()
        extra.unlink()
        duplicate = self.root / self.files[0].name
        shutil.copyfile(self.files[0], duplicate)
        self.files.append(duplicate)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.write()
        self.files[0] = self.files.pop()
        with self.assertRaisesRegex(ValueError, "来源"):
            self.write()
        self.assertFalse(any(p.exists() for p in self.sidecars))

    def test_failed_publication_removes_only_newly_created_files(self):
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            stage = Path(temp)
            (stage / "first").write_bytes(b"one")
            with self.assertRaises(FileNotFoundError):
                assets.publish_files(stage, self.out, ("first", "absent"))
            self.assertFalse((self.out / "first").exists())
            self.assertTrue(all(p.exists() for p in self.files))

    def full(self):
        portable, media, ocr, catalog = base_assets(self.version)
        for name in (portable, media, ocr):
            path = self.out / name
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("assets/file", b"sample")
            self.files.append(path)
        source = self.root / "assets" / catalog
        source.parent.mkdir()
        source.write_bytes(b"{}")
        self.enterContext(patch.object(att, "MANIFEST", source))
        self.files.append(source)
        self.report = {"version": self.version, "commit": self.head, "mode": "full", "reused": {}}
        self.update_plan()

    def test_complete_release_includes_the_repository_catalog_and_each_pack(self):
        self.full()
        self.write()
        self.verify()
        doc = json.loads(self.sidecars[0].read_bytes())
        self.assertEqual((len(doc["upload"]), doc["reused"]), (8, {}))
        self.files[-1].write_bytes(b"changed")
        self.update_plan()
        with self.assertRaises(ValueError):
            self.verify()

    def test_full_release_rejects_links_even_when_digest_matches_the_plan(self):
        self.full()
        entry = zipfile.ZipInfo("tools/fonts/file")
        entry.external_attr = stat.S_IFLNK << 16
        with zipfile.ZipFile(self.files[4], "w") as archive:
            archive.writestr(entry, "alias")
        self.update_plan()
        with self.assertRaisesRegex(ValueError, "ZIP"):
            self.write()


    def test_legacy_rejects_duplicate_fields_case_collisions_and_non_integer_sizes(self):
        raw = self.files[1].read_bytes()
        self.resign(raw.replace(b'"schema": 1', b'"schema": 1, "schema": 1'))
        with self.assertRaisesRegex(ValueError, "重复"):
            self.legacy()
        for size in (True, -1, 2.0, 1 << 31):
            doc = json.loads(raw)
            doc["files"][APP]["size"] = size
            self.resign(assets.encode(doc))
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, "大小"):
                self.legacy()
        for first, second in (("_internal/File", "_internal/file"), ("_internal/File", "_internal/file/sub")):
            doc = json.loads(raw)
            doc["files"][first] = doc["files"][second] = doc["files"][APP]
            self.resign(assets.encode(doc))
            with self.assertRaisesRegex(ValueError, "重复|重名"):
                self.legacy()

    def test_legacy_rejects_signed_but_unsafe_or_incomplete_migration(self):
        path = self.files[3]
        with zipfile.ZipFile(path) as archive:
            clean = {name: archive.read(name) for name in archive.namelist()}
        for kind in ("symlink", "reparse", "duplicate", "empty", "extra", "parent", "malformed_signature"):
            with self.subTest(kind=kind):
                with zipfile.ZipFile(path, "w") as archive:
                    for name, data in clean.items():
                        info = zipfile.ZipInfo(name)
                        if name == LAUNCHER:
                            if kind == "symlink":
                                info.external_attr = stat.S_IFLNK << 16
                            elif kind == "reparse":
                                info.external_attr = stat.FILE_ATTRIBUTE_REPARSE_POINT
                            elif kind == "empty":
                                data = b""
                        if kind == "malformed_signature" and name == assets.FIRST_RUN + ".sig":
                            data = b"bad"
                        archive.writestr(info, data)
                    if kind == "duplicate":
                        archive.writestr(APP.upper(), b"case collision")
                    elif kind == "extra":
                        archive.writestr("unlisted", b"not listed")
                    elif kind == "parent":
                        archive.writestr("../escape", b"not listed")
                doc = json.loads(self.files[1].read_bytes())
                doc["migration"] = assets.metadata(path)
                self.resign(assets.encode(doc))
                with self.assertRaises(ValueError):
                    self.legacy()

    def test_legacy_limits_fit_installed_client_and_protect_against_oversized_zips(self):
        with patch.object(assets, "MAX_MANIFEST", 8), self.assertRaisesRegex(ValueError, "大小"):
            self.legacy()
        with patch.object(assets, "MAX_UNPACKED", 4), self.assertRaisesRegex(ValueError, "大小"):
            self.legacy()
        with zipfile.ZipFile(self.files[0]) as archive:
            archive.getinfo(APP).header_offset = archive.start_dir - 1
            with self.assertRaisesRegex(ValueError, "范围"):
                assets.check_zip_entries(archive)


if __name__ == "__main__":
    unittest.main()
