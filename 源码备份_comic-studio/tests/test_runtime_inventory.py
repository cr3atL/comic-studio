"""Offline build tests. Staging directories contain only disposable generated fixtures."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import build_portable_bundle as builder
from portable_update import APP, LAUNCHER, asset_names
import release_inventory as release
import runtime_inventory as runtime


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_fixture(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_zip(path, files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)


class RuntimeInventoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="便携输入-")))
        self.manifest = self.root / "reviewed.sha256"
        self.files = {n: n.encode() for n in runtime.REQUIRED_RUNTIME | {"_internal/Qt/icons/test@2x.png"}}
        self.license = "licenses/PyQt6/pyqt.dist-info/licenses/LICENSE"
        self.files[self.license] = b"license from distribution"
        for name, body in self.files.items():
            write_fixture(self.root / name, body)
        self.rows = "".join(f"{sha(data)}  {name}\n" for name, data in sorted(self.files.items()))
        self.manifest.write_text(self.rows, encoding="utf8")
        self.enterContext(patch.object(runtime, "RUNTIME_MANIFEST", self.manifest))
        self.enterContext(patch.object(builder, "ROOT", self.root))
        self.enterContext(patch.object(release, "ROOT", self.root))
        self.update = {APP: b"program"}
        for name in runtime.GUIDES:
            self.update[name] = name.encode()
            write_fixture(self.root / "docs" / "writing" / Path(name).name, self.update[name])
        self.migration = {**self.update, **{name: name.encode() for name in release.MIGRATION}}
        self.extra = {"CHANGELOG.md": b"release notes", release.CATALOG: b'{"version":"test"}'}
        for name, body in self.extra.items():
            write_fixture(self.root / name, body)

    def add_runtime(self, writer, components=release.PATCH_FILES):
        runtime.add_runtime(writer, self.root, components, runtime.runtime_files())

    def test_reviewed_runtime_excludes_only_generated_writing_guides(self):
        files = runtime.runtime_files(Path(runtime.__file__).with_name("portable_runtime.sha256"))
        baseline = json.loads(release.BASE_FILE.read_bytes())["groups"]
        for prefix in ("_internal", "licenses"):
            count = sum(n.startswith(prefix + "/") for n in files)
            self.assertEqual(count, baseline[prefix]["files"])
        self.assertFalse(files.keys() & runtime.GUIDES)

    def test_stale_guide_copies_are_never_shipped(self):
        for n in runtime.GUIDES:
            write_fixture(self.root / n, b"old input guide")
        output = self.root / "runtime.zip"
        with zipfile.ZipFile(output, "w") as writer:
            self.add_runtime(writer)
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(set(archive.namelist()), self.files.keys() - {self.license})
            for name in archive.namelist():
                self.assertEqual(archive.read(name), self.files[name])
        with self.assertRaisesRegex(ValueError, "写作指南"):
            self.add_runtime(release.Inventory(), {APP})

    def test_missing_changed_and_unreviewed_inputs_block_both_modes(self):
        required = self.root / "_internal/python312.dll"
        original = required.read_bytes()
        for change in ("missing", "changed", "writing/unreviewed.md", "__pycache__/junk.pyc", "foreign.dll"):
            with self.subTest(change=change):
                if change == "missing":
                    required.unlink()
                elif change == "changed":
                    required.write_bytes(b"x" * len(original))
                else:
                    write_fixture(self.root / "_internal" / change, b"unexpected")
                with self.assertRaises(ValueError):
                    release.current_groups(self.root)
                with zipfile.ZipFile(self.root / "runtime.zip", "w") as writer, self.assertRaises(ValueError):
                    builder.add_base_files(writer, {"packs": {}}, release.PATCH_FILES, self.root)
                required.write_bytes(original)
                if change not in ("missing", "changed"):
                    (self.root / "_internal" / change).unlink()
                    if change.startswith("__pycache__/"):
                        (self.root / "_internal/__pycache__").rmdir()

    def test_directory_link_is_rejected_before_descent(self):
        target = self.root / "scratch"
        target.mkdir()
        link = self.root / "_internal" / "writing"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        try:
            with self.assertRaisesRegex(ValueError, "目录联接"):
                self.add_runtime(release.Inventory())
        finally:
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()

    def test_unreviewed_and_changed_runtime_overlays_are_denied(self):
        name = "_internal/python312.dll"
        components = release.PATCH_FILES | {name}
        with self.assertRaisesRegex(ValueError, "未审核"):
            self.add_runtime(release.Inventory(), components | {"_internal/injected.dll"})
        (self.root / name).write_bytes(b"bad runtime")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.add_runtime(release.Inventory(), components)
        signed = self.signed()
        signed[name] = {"sha256": sha(b"other"), "size": 5}
        with self.assertRaisesRegex(ValueError, "运行库"):
            builder.check_signed_inputs(signed)

    def test_bad_manifest_rejected(self):
        for name in ("_internal/Base_Library.zip", "_internal/../secret", "_internal/AUX.txt",
                     "_internal/ads:stream", "_internal/invalid.", "data/local", next(iter(runtime.GUIDES))):
            self.manifest.write_text(self.rows + f"{sha(b'x')}  {name}\n", encoding="utf8")
            with self.subTest(name=name), self.assertRaises(ValueError):
                runtime.runtime_files()
        self.manifest.write_text("", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "缺少"):
            runtime.runtime_files()

    def test_generated_licenses_require_matching_distribution_and_digest(self):
        member = Path(self.license.split("/", 2)[2])
        license_file = self.root / self.license
        provided = [member]
        def distribution(name):
            return SimpleNamespace(files=provided if name == "PyQt6" else (),
                                   locate_file=lambda member: license_file)

        with patch.object(builder.metadata, "distribution", side_effect=distribution):
            inventory = release.Inventory()
            builder.add_licenses(inventory, runtime.runtime_files())
            self.assertEqual(set(inventory.entries), {self.license})
            license_file.write_bytes(b"substituted license")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                builder.add_licenses(release.Inventory(), runtime.runtime_files())
            provided.clear()
            with self.assertRaisesRegex(ValueError, "缺少依赖许可证"):
                builder.add_licenses(release.Inventory(), runtime.runtime_files())
            provided.append(Path("other/LICENSE"))
            with self.assertRaisesRegex(ValueError, "未审核"):
                builder.add_licenses(release.Inventory(), runtime.runtime_files())

    def signed(self):
        return {name: {"size": len(body), "sha256": sha(body)} for name, body in self.update.items()}

    def compare(self, *, full=None, migration=None, update=None):
        paths = [self.root / f"{kind}.zip" for kind in ("full", "migration", "update")]
        write_zip(paths[0], {**self.migration, **self.files, **self.extra, **(full or {})})
        write_zip(paths[1], {**self.migration, **(migration or {})})
        write_zip(paths[2], {**self.update, **(update or {})})
        return release.archive_groups(*paths, self.signed())

    def test_three_archives_match_both_names_and_bytes(self):
        self.assertEqual(self.compare()["_internal"]["files"], len(self.files) - 1)
        for where, name in [("full", APP), ("migration", LAUNCHER), ("update", APP),
                            ("full", self.license), ("full", "_internal/python312.dll"),
                            ("full", "_internal/extra.dll")]:
            with self.subTest(where=where, name=name), self.assertRaisesRegex(ValueError, "不一致"):
                self.compare(**{where: {name: b"changed"}})
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.compare(full={APP: b"changed"}, migration={APP: b"changed"}, update={APP: b"changed"})

    def test_signed_guide_still_has_to_match_source(self):
        guide = next(iter(runtime.GUIDES))
        write_fixture(self.root / "docs" / "writing" / Path(guide).name, b"new guide")
        with self.assertRaisesRegex(ValueError, "写作指南"):
            self.compare()

    def test_full_release_overlay_remains_part_of_the_next_patch_base(self):
        baseline = self.compare()
        overlay = "_internal/python312.dll"
        self.update[overlay] = self.migration[overlay] = self.files[overlay]
        self.assertEqual(self.compare(), baseline)
        self.update[overlay] = self.migration[overlay] = b"unreviewed"
        with self.assertRaisesRegex(ValueError, "运行库"):
            self.compare(full={overlay: b"unreviewed"})

    def test_staging_remains_private_until_runtime_and_archives_match(self):
        # Isolate the builder from unrelated signing and tool inputs. All ZIPs
        # and the checked runtime are real temporary files.
        version = builder.APP_VERSION
        output = self.root / release.base_assets(version)[0]
        update, signed, _, migration = (self.root / n for n in asset_names(version))
        key = self.root / "unused.pub"
        key.write_bytes(b"unused")
        write_zip(migration, self.migration)
        signed.write_text(json.dumps({"files": self.signed()}), encoding="utf8")
        write_fixture(self.root / "assets/jianying_templates.json", b"{}")
        member = Path(self.license.split("/", 2)[2])

        def distribution(name):
            return SimpleNamespace(files=[member] if name == "PyQt6" else (),
                                   locate_file=lambda member: self.root / self.license)

        self.enterContext(patch.object(builder.metadata, "distribution", side_effect=distribution))
        self.enterContext(patch.object(builder, "read_manifest", return_value={"version": version, "packs": {}}))
        self.enterContext(patch.object(release, "read_manifest", builder.read_manifest))
        self.enterContext(patch.object(builder, "release_notes", return_value="notes"))
        self.enterContext(patch.object(builder, "add_tools"))
        self.enterContext(patch.object(builder, "verify_bundle"))
        self.enterContext(patch("Crypto.PublicKey.RSA.import_key"))

        def build():
            builder.build(self.root, key, "head", output, self.root)

        write_zip(update, {**self.update, APP: b"wrong"})
        with self.assertRaisesRegex(ValueError, "增量包"):
            build()
        self.assertFalse(output.exists())
        write_zip(update, self.update)
        source = self.root / "_internal/python312.dll"
        source.write_bytes(b"unsigned")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            build()
        self.assertFalse(output.exists())
        source.write_bytes(self.files["_internal/python312.dll"])
        build()
        groups = release.archive_groups(output, migration, update, self.signed())
        self.assertEqual(groups, release.current_groups(self.root))
        with self.assertRaises(FileExistsError):
            build()
        overlay = "_internal/python312.dll"
        self.assertEqual(groups, release.current_groups(self.root, release.PATCH_FILES | {overlay}))
        with self.assertRaisesRegex(ValueError, "未审核"):
            release.current_groups(self.root, release.PATCH_FILES | {"_internal/unknown.dll"})


if __name__ == "__main__":
    unittest.main()
