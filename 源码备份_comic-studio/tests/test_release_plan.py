"""A patch must reuse a validated full installation, even after skipped releases."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from portable_update import APP, asset_names
import publish_release as publisher
import release_inventory as ri
import release_plan as rp


class InventoryTests(unittest.TestCase):
    def test_fingerprints_are_order_independent_and_include_content_and_paths(self):
        def summary(entries):
            index = ri.Inventory()
            for k, data in entries:
                index.writestr(k, data)
            return index.summary()
        original = [("_internal/python.dll", b"python"), ("tools/fonts/a", b"one")]
        base = summary(original)
        self.assertEqual(base, summary(reversed(original)))
        for suffix in ([], [("tools/fonts/a", b"two")], [("tools/fonts/b", b"one")],
                       [original[1], ("tools/fonts/b", b"extra")]):
            self.assertEqual(ri.compare_groups(base, summary(original[:1] + suffix)), ["tools/fonts"])
        with self.assertRaisesRegex(ValueError, "重复"):
            summary(original + [("Tools/fonts/A", b"one")])

    def test_only_catalog_version_and_changelog_are_ignored(self):
        def index(version, sha):
            result = ri.Inventory()
            result.writestr(ri.CATALOG, json.dumps(dict(version=version, archives={"ocr": sha})))
            result.writestr("CHANGELOG.md", version)
            with result.open("tools/lama_model/a", "w") as f:
                f.write(b"ab")
                f.write(b"cd")
            return result.summary()
        self.assertEqual(index("1.3.0", "a"), index("1.3.1", "a"))
        self.assertNotEqual(index("1.3.0", "a"), index("1.3.1", "b"))

    def test_pinned_contract_and_component_changes_stop_the_patch(self):
        base = rp.load_base()
        ri.check_base(base, base["groups"])
        with self.assertRaisesRegex(ValueError, "启动器"):
            ri.check_base({**base, "contracts": {}}, base["groups"])
        with self.assertRaisesRegex(ValueError, "其他文件"):
            ri.check_base(base, {**base["groups"], "其他文件": {}})
        with self.assertRaisesRegex(ValueError, "不完整"):
            ri.check_base({**base, "assets": {}}, base["groups"])

    def test_full_bundle_cannot_substitute_unsigned_app(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        full, migration = root / "full.zip", root / "migration.zip"
        for path, body in ((full, b"other"), (migration, b"app")):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(APP, body)
        with self.assertRaisesRegex(ValueError, "不一致"):
            ri.archive_groups(full, migration)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = rp.load_base()
        self.version = "1.99.0"
        self.core = [self.root / n for n in asset_names(self.version)]
        self.link = ri.asset_url(self.base["version"], ri.base_assets(self.base["version"])[0])
        for p in self.core:
            p.write_bytes(b"fixture")
        self.signed = dict(notes=self.link, files={APP: {}, **{
            name: ri.metadata(ri.ROOT / "docs" / "writing" / Path(name).name) for name in ri.GUIDES}})
        self.groups = self.enterContext(patch("release_plan.current_groups", return_value=self.base["groups"]))

    def run_plan(self, **kwargs):
        self.core[1].write_text(json.dumps(self.signed), encoding="utf-8")
        return rp.plan(self.root, self.version, "head", self.root, **kwargs)

    def test_core_only_without_building_any_optional_zip(self):
        files, report = self.run_plan()
        self.assertEqual(files, self.core)
        self.assertEqual(report["bytes"], sum(p.stat().st_size for p in self.core))
        self.assertEqual(report["base_commit"], self.base["commit"])
        self.assertEqual(set(report["reused"]), set(self.base["assets"]))
        self.assertEqual(report["mode"], "patch")
        for name in ri.base_assets(self.version)[:-1]:
            (self.root / name).write_bytes(b"old optional archive")
        self.assertEqual(self.run_plan(extras=[self.root / ri.base_assets(self.version)[0]])[0], self.core)
        with self.assertRaisesRegex(ValueError, "附加文件"):
            self.run_plan(extras=[self.root / "settings.json"])

    def test_never_fall_back_to_unannounced_full_upload(self):
        self.groups.return_value = {**self.base["groups"], "tools/ffmpeg": {"files": 0}}
        with self.assertRaisesRegex(ValueError, "ffmpeg"):
            self.run_plan()
        self.groups.return_value = self.base["groups"]
        self.signed["files"]["_internal/new.dll"] = {}
        with self.assertRaisesRegex(ValueError, "更新文件集合"):
            self.run_plan()

    def test_link_and_writing_guide_required_before_publishing(self):
        self.signed["notes"] = "new version"
        with self.assertRaisesRegex(ValueError, "首次安装"):
            self.run_plan()
        self.signed["notes"] = self.link
        self.signed["files"][next(iter(ri.GUIDES))] = {}
        with self.assertRaisesRegex(ValueError, "写作指南"):
            self.run_plan()

    def test_explicit_full_mode_requires_all_assets(self):
        with self.assertRaises((FileNotFoundError, ValueError)):
            self.run_plan(full=True)

    def test_remote_tag_digest_and_public_url_are_required(self):
        _, report = self.run_plan()
        tag = "v" + self.base["version"]
        refs = {f"refs/tags/{tag}^{{}}": self.base["commit"]}
        assets = [dict(name=k, size=v["size"], digest="sha256:" + v["sha256"], url=v["url"],
                       state="uploaded") for k, v in report["reused"].items()]
        reply = dict(tagName=tag, isDraft=False, isPrerelease=False, assets=assets)
        with patch("release_plan.subprocess.check_output", side_effect=lambda *a, **kw: json.dumps(reply)), \
                patch("release_plan.request.build_opener") as factory:
            with self.assertRaisesRegex(ValueError, "标签"):
                rp.check_remote("gh", report, {})
            opener = factory.return_value
            opener.open.side_effect = OSError("offline")
            with self.assertRaisesRegex(ValueError, "匿名访问"):
                rp.check_remote("gh", report, refs)
            def response(req, timeout):
                self.assertEqual(req.get_header("Range"), "bytes=0-0")
                item = next(i for i in assets if i["url"] == req.full_url)
                result = io.BytesIO(b"x")
                result.status = 206
                result.headers = {"Content-Range": f"bytes 0-0/{item['size']}"}
                return result
            opener.open.side_effect = response
            rp.check_remote("gh", report, refs)
            assets[0]["digest"] = "changed"
            with self.assertRaisesRegex(ValueError, "变化"):
                rp.check_remote("gh", report, refs)

    def test_offline_plan_does_not_push_or_call_github(self):
        def local_git(*args):
            if args == ("rev-parse", "HEAD"):
                return "head"
            if args == ("remote", "get-url", "origin"):
                return "https://github.com/cr3atL/comic-studio.git"
            self.fail(args)
        notes = self.signed["notes"]
        self.run_plan()
        proof = [self.root / name for name in ("proof.json", "proof.sig")]
        for item in proof:
            item.write_bytes(b"verified")
        with patch.object(publisher, "APP_VERSION", self.version), patch.object(publisher, "git", local_git), \
                patch.object(publisher, "verify_attestation", return_value=proof) as attestation, \
                patch.object(publisher, "release_notes", return_value=notes), \
                patch.object(publisher, "verify_bundle") as verify, patch.object(publisher, "draft_release") as draft, \
                patch.object(publisher, "check_remote") as remote, contextlib.redirect_stdout(io.StringIO()) as output:
            publisher.publish("gh", self.root, ri.BASE_FILE.with_name("release_public_key.pem"), [],
                              False, plan_only=True)
            report = json.loads(output.getvalue())
            self.assertEqual(report["mode"], "patch")
            self.assertEqual(set(report["upload"]), {p.name for p in self.core + proof})
            attestation.assert_called_once()
            verify.assert_called_once()
            draft.assert_not_called()
            remote.assert_not_called()

    def test_large_download_retries_only_failed_range_and_checks_entire_digest(self):
        path = self.root / "portable.zip"
        path.write_bytes(b"abcdefghij")
        expected = ri.digest(path)
        requests = []

        def transfer(args, **kwargs):
            requests.append(args[-1])
            data = [b"abcd", b"ef", b"efgh", b"ij"][len(requests) - 1]
            return publisher.subprocess.CompletedProcess(args, 0, data)

        with patch.object(publisher, "PART_SIZE", 4), patch.object(publisher.time, "sleep"), \
                patch.object(publisher.subprocess, "run", side_effect=transfer):
            publisher.verify_ranges("gh", path, 33, expected)
            self.assertEqual([r.split("=")[1] for r in requests], ["0-3", "4-7", "4-7", "8-9"])
            requests.clear()
            with self.assertRaisesRegex(SystemExit, "复核失败"):
                publisher.verify_ranges("gh", path, 33, "wrong")

    def _mixed_draft(self, corrupt):
        large, small = self.root / "portable.zip", self.root / "update.zip"
        large.write_bytes(b"abcdefghij")
        small.write_bytes(b"abc")
        expected = {p.name: ri.metadata(p) for p in (large, small)}
        events = []
        assets = [dict(name=p.name, state="uploaded", id=i, size=p.stat().st_size,
                       updatedAt="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                       digest="sha256:" + ri.digest(p)) for i, p in enumerate((large, small), 20)]

        def gh(args, **kwargs):
            if args[1] == "api" and "-H" in args:
                start, end = map(int, args[-1].split("=")[1].split("-"))
                body = large.read_bytes()[start:end+1]
                if corrupt and start == 4:
                    body = b"oops"
            elif args[1] == "api":
                body = json.dumps([dict(id=123, tag_name="v1.99.0", draft="edit" not in events,
                                        prerelease=False, body="test", assets=assets)])
            elif args[2] == "view":
                body = json.dumps(dict(databaseId=123, tagName="v1.99.0", isDraft="edit" not in events,
                                       isPrerelease=False, body="test", assets=assets))
            elif args[2] == "download":
                self.assertEqual(args[args.index("--pattern") + 1], small.name)
                (Path(args[-1]) / small.name).write_bytes(small.read_bytes())
                events.append("download")
                body = ""
            else:
                events.append(args[2])
                body = ""
            return publisher.subprocess.CompletedProcess(args, 0, body)

        with patch.object(publisher, "PART_SIZE", 4), patch.object(publisher.subprocess, "run", side_effect=gh):
            result = self.assertRaisesRegex(SystemExit, "偏移 4") if corrupt else contextlib.redirect_stdout(io.StringIO())
            with result:
                publisher.draft_release("gh", "v1.99.0", "test", [large, small], True, expected=expected,
                                        before_publish=lambda: events.append("recheck"))
        return events

    def test_corruption_in_mixed_draft_blocks_release(self):
        self.assertEqual(self._mixed_draft(True), [])

    def test_mixed_draft_rechecks_before_promotion(self):
        self.assertEqual(self._mixed_draft(False), ["download", "recheck", "edit"])
