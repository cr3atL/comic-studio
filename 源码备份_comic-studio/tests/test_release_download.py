"""Publishing tests with isolated file caches and a strict simulated GitHub CLI."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import publish_release as publisher
from release_download import verify_chunks


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.root)))
        self.path = self.root / "large.zip"
        self.path.write_bytes(b"abcdefghij")
        self.sha = publisher.digest(self.path)
        self.reads = []

    def fetch(self, first, end):
        self.reads.append(first)
        return self.path.read_bytes()[first:end + 1]

    def test_resume_after_process_exit_checks_only_missing_ranges(self):
        # A second Python interpreter must not need the first process's state.
        code = """
import sys, tempfile
from pathlib import Path
from release_download import verify_chunks
p = Path(sys.argv[1])
tempfile.tempdir = str(p.parent)
def fetch(first, end):
    if first:
        raise SystemExit(33)
    return p.read_bytes()[first:end+1]
verify_chunks(p, sys.argv[2], ["draft", 12], 4, fetch)
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.path), self.sha],
                                cwd=Path(publisher.__file__).parent, timeout=15)
        self.assertEqual(result.returncode, 33)
        verify_chunks(self.path, self.sha, ["draft", 12], 4, self.fetch)
        self.assertEqual(self.reads, [4, 8])

    def test_corrupt_and_truncated_cache_reloads_affected_ranges(self):
        checkpoint = verify_chunks(self.path, self.sha, ["draft", 12], 4, self.fetch)
        data = checkpoint.read_bytes()
        checkpoint.write_bytes(data.replace(b"abcd", b"oops")[:-1])
        self.reads.clear()
        verify_chunks(self.path, self.sha, ["draft", 12], 4, self.fetch)
        self.assertEqual(self.reads, [0, 8])
        self.reads.clear()
        verify_chunks(self.path, self.sha, ["draft", 13], 4, self.fetch)
        self.assertEqual(self.reads, [0, 4, 8])

    @unittest.skipUnless(sys.platform == "win32", "Windows junctions")
    def test_cache_junction_rejected(self):
        import _winapi
        elsewhere = self.root / "other"
        elsewhere.mkdir()
        entry = self.root / "ComicStudio-release-checks"
        _winapi.CreateJunction(str(elsewhere), str(entry))
        try:
            with self.assertRaisesRegex(SystemExit, "联接"):
                verify_chunks(self.path, self.sha, ["draft", 12], 4, self.fetch)
            self.assertEqual(list(elsewhere.iterdir()), [])
        finally:
            entry.rmdir()


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.root)))
        self.enterContext(patch.object(publisher, "PART_SIZE", 4))
        self.enterContext(patch.object(publisher.time, "sleep"))
        self.enterContext(patch.object(publisher.subprocess, "run", side_effect=self.gh))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.large, self.small = self.root / "big.zip", self.root / "meta.sig"
        self.large.write_bytes(b"abcdefghij")
        self.small.write_bytes(b"abc")
        self.files = [self.large, self.small]
        self.tag = "v2.0.0"
        self.remote = {p.name: p.read_bytes() for p in self.files}
        self.issues = set()
        self.events = []
        self.id = 77
        self.body = "notes"
        self.published = False

    def gh(self, args, **kwargs):
        self.assertNotIn("--clobber", args)
        self.assertNotIn("delete", args)
        self.assertEqual(kwargs["env"]["GH_HOST"], "github.com")
        action = args[2] if args[1] == "release" else "range" if "-H" in args else "api"
        self.events.append(action)
        assets = [dict(name=name, state="uploaded", id=f"RA_{name}", updatedAt="day1", size=len(value),
                       digest="sha256:" + hashlib.sha256(value).hexdigest()) for name, value in self.remote.items()]
        output = ""
        if action == "view":
            if "missing" in self.issues or "auth" in self.issues:
                reason = "release not found" if "missing" in self.issues else "authorization failed"
                return subprocess.CompletedProcess(args, 1, "", reason)
            output = json.dumps(dict(databaseId=self.id, tagName=self.tag, isDraft=not self.published,
                                     targetCommitish="main", isPrerelease=False, body=self.body, assets=assets))
        elif action == "api":
            items = [dict(a, id=i, updated_at=a["updatedAt"]) for i, a in enumerate(assets, 1)]
            output = json.dumps([dict(id=self.id, tag_name=self.tag, target_commitish="main",
                                      draft=not self.published, prerelease=False, body=self.body, assets=items)])
        elif action == "upload":
            path = Path(args[4])
            self.assertNotIn(path.name, self.remote)
            if "miss" in self.issues:
                self.issues.remove("miss")
                raise subprocess.TimeoutExpired(args, 5)
            self.remote[path.name] = path.read_bytes()
            if "lost" in self.issues:
                raise subprocess.TimeoutExpired(args, 5)
        elif action == "range":
            first, end = map(int, args[-1].split("=")[1].split("-"))
            output = self.remote[self.large.name][first:end+1]
        elif action == "download":
            data = b"bad" if "bad" in self.issues else self.remote[self.small.name]
            (Path(args[-1]) / self.small.name).write_bytes(data)
        elif action == "edit":
            self.published = True
            if "change" in self.issues:
                self.id += 1
            if "lost" in self.issues:
                raise subprocess.TimeoutExpired(args, 5)
        else:
            self.fail(f"Unexpected write or command: {action}")
        return subprocess.CompletedProcess(args, 0, output)

    def draft(self, live=False, hook=None):
        publisher.draft_release("gh", self.tag, "notes", self.files, live, before_publish=hook)

    def test_failed_lookup_is_not_permission_to_create(self):
        self.issues.add("auth")
        with self.assertRaisesRegex(SystemExit, "停止创建"):
            self.draft()
        self.assertEqual(self.events, ["view"] * 3)

    def test_promotion_requires_preexisting_complete_draft(self):
        self.issues.add("missing")
        with self.assertRaisesRegex(SystemExit, "完整草稿"):
            self.draft(True)
        self.issues.clear()
        del self.remote[self.large.name]
        with self.assertRaisesRegex(SystemExit, "完整草稿"):
            self.draft(True)
        self.assertEqual(self.events, ["view", "view"])

    def test_upload_rechecks_after_timeout_and_never_replaces(self):
        del self.remote[self.large.name]
        self.issues.update(("miss", "lost"))
        self.draft()
        self.assertEqual(self.events[:7], ["view", "view", "upload", "view", "view", "upload", "view"])
        self.assertEqual(self.events.count("upload"), 2)
        self.assertNotIn("edit", self.events)
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_same_size_conflict_stops_before_any_write(self):
        del self.remote[self.large.name]
        self.remote[self.small.name] = b"bad"
        with self.assertRaisesRegex(SystemExit, "未覆盖"):
            self.draft()
        self.assertEqual(self.events, ["view"])

    def test_corrupt_small_file_blocks_promotion_even_after_large_file_passes(self):
        self.issues.add("bad")
        with self.assertRaisesRegex(SystemExit, "复核失败"):
            self.draft(True)
        self.assertNotIn("edit", self.events)
        self.assertEqual(self.events.count("range"), 3)
        self.issues.clear()
        self.draft(True)
        self.assertEqual(self.events.count("range"), 3)
        self.assertEqual(self.events.count("download"), 2)
        self.assertEqual(self.events.count("edit"), 1)

    def test_mutation_during_final_check_aborts(self):
        with self.assertRaisesRegex(SystemExit, "说明"):
            self.draft(True, lambda: setattr(self, "body", "changed"))
        self.assertNotIn("edit", self.events)
        self.body = "notes"
        with self.assertRaisesRegex(SystemExit, "本地附件"):
            self.draft(True, lambda: self.small.write_bytes(b"xyz"))
        self.assertNotIn("edit", self.events)

    def test_changed_release_after_promotion_is_not_reported_as_success(self):
        self.issues.update(("change", "lost"))
        with self.assertRaisesRegex(SystemExit, "正式版"):
            self.draft(True)
        self.assertEqual(self.events.count("edit"), 1)

    def test_lost_promotion_response_is_confirmed_without_second_edit(self):
        self.issues.add("lost")
        self.draft(True)
        self.assertEqual(self.events.count("edit"), 1)
        self.assertEqual(self.events[-1], "view")
