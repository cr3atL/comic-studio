"""Multiple real processes, one disposable library, no desktop or user directories."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from engines import project_store as store


class ProjectConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="同一作品库-")))
        self.root = self.temp / "data" / "projects"
        self.pid = store.create_project(self.root, "第1集", "作品")["id"]
        self.directory = self.root / self.pid
        self.path = self.directory / "project.json"

    def test_cross_process_writers_cannot_both_commit(self):
        code = """
from engines.project_store import load_project, save_project, ProjectConflict
from pathlib import Path
import sys, time
root, pid, token = sys.argv[1:]
doc, revision = load_project(root, pid)
doc['name'] = token
marker = Path(root).parent
(marker/token).touch()
deadline = time.monotonic()+10
while not (marker/'go').exists():
    if time.monotonic()>deadline:
        raise RuntimeError('timeout')
    time.sleep(.01)
try:
    save_project(root, doc, revision)
except ProjectConflict:
    print('conflict')
else:
    print('saved')
"""
        def run(token):
            return subprocess.run(
                [sys.executable, "-B", "-c", code, self.root, self.pid, token],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20,
            ).stdout.strip()

        with ThreadPoolExecutor(max_workers=2) as pool:
            writers = [pool.submit(run, name) for name in ("A", "B")]
            deadline = time.monotonic() + 10
            while not all((self.root.parent / name).exists() for name in ("A", "B")):
                if time.monotonic() > deadline:
                    self.fail("writers did not start")
                time.sleep(.01)
            (self.root.parent / "go").touch()
            self.assertCountEqual([p.result() for p in writers], ["saved", "conflict"])
        self.assertIn(store.load_project(self.root, self.pid)[0]["name"], ("A", "B"))

    def test_revision_compares_content_and_does_not_add_schema_fields(self):
        raw = {"id": self.pid, "name": "旧工程", "panels": [], "custom": {"values": [1, 2]}}
        self.path.write_text(json.dumps(raw), encoding="utf-8-sig")
        document, token = store.load_project(self.root, self.pid)
        document["name"] = "新工程"
        updated = store.save_project(self.root, document, token)
        self.assertNotEqual(updated, token)
        self.assertEqual(store.load_project(self.root, self.pid), (document, updated))
        self.assertEqual(json.loads(self.path.read_bytes()), {**raw, "name": "新工程"})
        with self.assertRaises(store.ProjectConflict):
            store.save_project(self.root, raw, token)
        self.assertEqual(store.load_project(self.root, self.pid)[0], document)

    def test_damaged_records_are_reported_not_overwritten(self):
        valid = store.create_project(self.root, "好工程")
        expected, token = store.load_project(self.root, self.pid)
        for content in [b"{", b'{"id":"x","id":"x"}', b"\xff", b"[]",
                        json.dumps({**expected, "panels": [None]}).encode(),
                        json.dumps({**expected, "panels": [{"id": "x"}] * 2}).encode(),
                        json.dumps({**expected, "_edit_history": {"version": 99}}).encode()]:
            self.path.write_bytes(content)
            errors, revisions = {}, {}
            with self.assertLogs("comicstudio", "ERROR"):
                self.assertEqual(store.list_projects(self.root, failures=errors, revisions=revisions), [valid])
            self.assertEqual(set(errors), {self.pid})
            self.assertEqual(set(revisions), {valid["id"]})
            with self.assertRaises(store.ProjectConflict):
                store.save_project(self.root, expected, token)
            self.assertEqual(self.path.read_bytes(), content)

    def test_deletion_rename_and_position_checks_use_the_same_revision(self):
        doc, token = store.load_project(self.root, self.pid)
        revisions = {self.pid: token}
        store.rename_episode(self.root, self.pid, doc["name"], "新集名", revisions=revisions)
        self.assertNotEqual(token, revisions[self.pid])
        with self.assertRaises(store.ProjectConflict):
            store.archive_projects(self.root, [self.pid], expected_revisions={self.pid: token})
        with store.workspace_position_path(self.root, self.pid) as path:
            self.assertEqual(path, self.directory / "workspace.json")
        store.archive_projects(self.root, [self.pid], expected_revisions=revisions)
        with store.workspace_position_path(self.root, self.pid) as path:
            self.assertIsNone(path)
        with self.assertRaises(store.ProjectConflict):
            store.save_project(self.root, doc, token)
        self.assertFalse(self.directory.exists())
        self.assertEqual(store.restore_latest(self.root), 1)
        self.assertEqual(store.load_project(self.root, self.pid)[0]["name"], "新集名")

    def test_failure_during_json_replace_rolls_back_new_media_only(self):
        doc, token = store.load_project(self.root, self.pid)
        previous = self.path.read_bytes()
        old = self.directory / "images" / "old.png"
        old.write_bytes(b"old")
        new = self.directory / "images" / "new.png"
        with patch("config.os.fsync", side_effect=[None, OSError("disk full")]):
            with self.assertRaises(OSError):
                store.save_project(self.root, doc, token, media={"images/new.png": old})
        self.assertFalse(new.exists())
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(old.read_bytes(), b"old")
        with self.assertRaises(FileExistsError):
            store.save_project(self.root, doc, token, media={"images/old.png": old})
        self.assertEqual(old.read_bytes(), b"old")

    def test_detached_library_never_resurrected(self):
        doc, token = store.load_project(self.root, self.pid)
        self.root.parent.rename(self.temp / "offline")
        for action in (
            lambda: store.create_project(self.root, "test", require_existing=True),
            lambda: store.save_project(self.root, doc, token),
            lambda: store.archive_projects(self.root, [self.pid]),
            lambda: store.restore_latest(self.root),
        ):
            with self.assertRaises(OSError):
                action()
            self.assertFalse(self.root.parent.exists())
