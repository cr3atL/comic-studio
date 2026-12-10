import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config import write_json_atomic
from engines.project_history import HISTORY_KEY, ProjectHistory
from engines.project_store import archive_projects, create_project, list_projects, rename_episode, rename_series, restore_latest


class LobbyProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "projects"
        self.ids = [create_project(self.root, f"作品 - 第{i}集", "作品")["id"] for i in (1, 2)]

    def document(self, pid):
        return json.loads((self.root / pid / "project.json").read_text(encoding="utf-8"))

    def test_series_rename_preserves_previous_edit_history(self):
        pid = self.ids[0]
        original = self.document(pid)
        row = original["panels"][0]
        history = ProjectHistory(original, selected=row["id"])
        row["text"] = "第一句。第二句。"
        history.record_text(row, row["id"])
        original[HISTORY_KEY] = history.payload(history.steps, history.cursor)
        write_json_atomic(self.root / pid / "project.json", original)

        rename_series(self.root, self.ids, "作品", "新作")
        doc = self.document(pid)
        self.assertEqual(doc["name"], "新作 - 第1集")
        history = ProjectHistory(doc, doc.pop(HISTORY_KEY))
        previous, _, history.cursor, _ = history.target(doc, False)
        self.assertEqual(previous["series"], "作品")
        previous, _, _, _ = history.target(previous, False)
        self.assertEqual(previous["panels"][0]["text"], "")

    def test_failed_second_rename_rolls_back_first(self):
        def fail_second(path, document):
            if path.parent.name == self.ids[1]:
                raise OSError("模拟写入失败")
            write_json_atomic(path, document)

        with patch("engines.project_store.write_json_atomic", side_effect=fail_second):
            with self.assertRaises(OSError):
                rename_series(self.root, self.ids, "作品", "新作")
        self.assertEqual({p["series"] for p in list_projects(self.root)}, {"作品"})
        self.assertNotIn(HISTORY_KEY, self.document(self.ids[0]))

    def test_legacy_episode_rename_keeps_group_id_and_undo(self):
        pid = self.ids[0]
        doc = self.document(pid)
        doc.pop("series")
        write_json_atomic(self.root / pid / "project.json", doc)
        rename_episode(self.root, pid, doc["name"], "独立集名")
        changed = self.document(pid)
        self.assertEqual((changed["id"], changed["series"], changed["name"]), (pid, doc["name"], "独立集名"))
        history = ProjectHistory(changed, changed.pop(HISTORY_KEY))
        before, _, _, _ = history.target(changed, False)
        self.assertEqual(before["name"], doc["name"])
        self.assertNotIn("series", before)
        self.assertEqual(before["panels"], doc["panels"])

    def test_mixed_stored_timestamps_sort_by_recent_edit(self):
        for pid, updated, created in zip(self.ids, ("10.5", "unknown"), (1, 9)):
            doc = self.document(pid)
            doc.update(updated_at=updated, created_at=created)
            write_json_atomic(self.root / pid / "project.json", doc)
        self.assertEqual([p["id"] for p in list_projects(self.root)], self.ids)

    def test_archive_and_restore_all_media_and_history_without_overwriting(self):
        first = self.root / self.ids[0]
        media = first / "images" / "sample.png"
        media.write_bytes(b"media")
        before = (first / "project.json").read_bytes()
        archive_projects(self.root, self.ids)
        self.assertFalse(list_projects(self.root))
        first.mkdir()
        with self.assertRaises(OSError):
            restore_latest(self.root)
        self.assertFalse((self.root / self.ids[1]).exists())
        first.rmdir()
        self.assertEqual(restore_latest(self.root), 2)
        self.assertEqual(media.read_bytes(), b"media")
        self.assertEqual((first / "project.json").read_bytes(), before)
        self.assertEqual(restore_latest(self.root), 0)

    def test_catalog_checks_ids_against_the_actual_directory(self):
        first = self.root / self.ids[0]
        doc = self.document(self.ids[0])
        doc["id"] = self.ids[1]
        write_json_atomic(first / "project.json", doc)
        with self.assertLogs(level="ERROR"):
            self.assertEqual([p["id"] for p in list_projects(self.root)], [self.ids[1]])
