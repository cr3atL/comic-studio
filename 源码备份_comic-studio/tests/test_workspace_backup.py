"""End-to-end backup tests use synthetic, temporary workspaces only."""
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from engines.project_history import HISTORY_KEY, ProjectHistory
from engines.project_store import archive_projects, create_project, list_projects, restore_latest
from engines.workspace_backup import BackupError, create_backup, restore_backup, verify_backup


class WorkspaceBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "工作区"
        self.projects = self.data / "projects"
        self.archive = self.root / "离线备份.zip"
        self.target = self.root / "恢复"
        self.doc = create_project(self.projects, "第一集", "漫画")
        self.project = self.projects / self.doc["id"]
        self.manifest = self.project / "project.json"

    @staticmethod
    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def save(self):
        self.manifest.write_text(json.dumps(self.doc, ensure_ascii=False), encoding="utf-8")

    def test_missing_library_cannot_be_published_as_voices_only_backup(self):
        self.write(self.data / "voices" / "sample.wav", b"voice")
        self.projects.rename(self.root / "断开")
        with self.assertRaisesRegex(BackupError, "projects"):
            create_backup(self.data, self.archive)
        self.assertFalse(self.archive.exists())

    def test_move_then_load_undo_redo_with_audio_and_previous_import(self):
        row = self.doc["panels"][0]
        original = self.project / "images" / "初稿.png"
        newest = self.project / "images" / "成稿.png"
        original.write_bytes(b"old")
        newest.write_bytes(b"x" * 2_300_000)
        (self.project / "audio" / "main.wav").write_bytes(b"voice")
        (self.project / "backups" / "original.png").write_bytes(b"original")
        row.update(image_path=str(original), audio_path=str(self.project / "audio" / "main.wav"),
                   backup_rel="backups/original.png")
        self.save()
        snapshot = self.project / "backups" / "project_before_import_abcd.json"
        snapshot.write_bytes(self.manifest.read_bytes())
        history = ProjectHistory(self.doc, selected=row["id"])
        row.update(image_path=str(newest), image_rel="images/成稿.png",
                   cleanup_revision=["images/成稿.png", newest.stat().st_size, newest.stat().st_mtime_ns])
        self.doc["master_audio_rel"] = "audio/main.wav"
        change = history.change(self.doc, row["id"], "换图")
        self.doc[HISTORY_KEY] = history.payload(*history.appended(change))
        self.save()
        events = []
        progress = lambda *args: events.append(args)
        report = create_backup(self.data, self.archive, progress)
        self.assertEqual((report.projects, report.file_count, report.external, report.missing), (1, 6, (), ()))
        self.data.rename(self.root / "旧位置离线")
        self.assertEqual(report, verify_backup(self.archive))
        self.assertEqual(report, restore_backup(self.archive, self.target, progress))
        for stage in ("写入备份", "校验备份", "恢复工作区"):
            self.assertIn((stage, report.total_bytes, report.total_bytes), events)
            self.assertTrue(any(s == stage and 0 < done < total for s, done, total in events))
        projects = self.target / "projects"
        self.assertEqual(list_projects(projects)[0]["name"], "第一集")
        new = projects / self.doc["id"]
        restored = json.loads((new / "project.json").read_bytes())
        history = ProjectHistory(restored, restored.pop(HISTORY_KEY))
        before, _, history.cursor, _ = history.target(restored, False)
        resumed, _, _, _ = history.target(before, True)
        self.assertEqual(Path(before["panels"][0]["image_path"]), new / "images" / "初稿.png")
        self.assertEqual(Path(before["panels"][0]["audio_path"]).read_bytes(), b"voice")
        self.assertEqual(Path(resumed["panels"][0]["image_path"]), new / "images" / "成稿.png")
        self.assertEqual((new / resumed["master_audio_rel"]).read_bytes(), b"voice")
        self.assertEqual((new / row["image_rel"]).stat().st_mtime_ns, row["cleanup_revision"][2])
        old = json.loads((new / "backups" / snapshot.name).read_bytes())
        self.assertEqual(Path(old["panels"][0]["image_path"]).read_bytes(), b"old")

    def test_recycle_bin_voices_drafts_and_privacy(self):
        pid = self.doc["id"]
        (self.project / "images" / "a.png").write_bytes(b"a")
        self.doc["panels"][0]["image_path"] = str(self.project / "images" / "a.png")
        self.save()
        for name in ("settings.json", "translator_config.json", "logs/crash.log", "browser_profile/prefs",
                     "browser_profiles/pid/Cookies", "cache/image.png", "private/photo.jpg",
                     f"projects/{pid}/workspace.json", f"projects/{pid}/.new-tmp/file",
                     f"projects/{pid}/cache/p.png", f"projects/{pid}/config.key"):
            self.write(self.data / name, b"private-sentinel")
        archive_projects(self.projects, [pid])
        draft = self.data / "JianyingPro_Drafts" / "工程"
        self.write(draft / "media" / "file.mp3", b"music")
        self.write(draft / "draft_content.json", json.dumps({
            "audios": [{"path": (draft / "media/file.mp3").as_posix()}]}).encode())
        self.write(draft / "draft_info.json", b"\x81opaque draft")
        self.write(self.data / "剪映草稿" / "test.jypack", b"opaque")
        self.write(self.data / "voices" / "voice.wav", b"voice")
        report = create_backup(self.data, self.archive)
        self.assertEqual((report.projects, report.file_count, report.missing, report.external), (0, 7, (), ()))
        self.assertNotIn(b"private-sentinel", self.archive.read_bytes())
        restore_backup(self.archive, self.target)
        self.assertEqual(restore_latest(self.target / "projects"), 1)
        restored = list_projects(self.target / "projects")[0]
        self.assertEqual(restored["panels"][0]["image_rel"], "images/a.png")
        new = self.target / "JianyingPro_Drafts/工程"
        self.assertEqual((new / "draft_info.json").read_bytes(), b"\x81opaque draft")
        self.assertEqual((self.target / "剪映草稿/test.jypack").read_bytes(), b"opaque")
        self.assertEqual((self.target / "voices/voice.wav").read_bytes(), b"voice")
        path = json.loads((new / "draft_content.json").read_bytes())["audios"][0]["path"]
        self.assertEqual(path, (new / "media/file.mp3").as_posix())

    def test_missing_external_and_parent_traversal_are_reported_and_isolated(self):
        outside = self.root / "external.wav"
        outside.write_bytes(b"unrelated")
        self.doc["panels"][0].update(image_rel="images/missing.png", audio_path=str(outside),
                                     backup_rel="../../../../external.wav")
        self.save()
        original = self.manifest.read_bytes()
        report = create_backup(self.data, self.archive)
        self.assertEqual((len(report.missing), len(report.external)), (1, 2))
        self.assertNotIn(b"unrelated", self.archive.read_bytes())
        self.assertEqual(report, restore_backup(self.archive, self.target))
        panel = list_projects(self.target / "projects")[0]["panels"][0]
        self.assertIsNone(panel["audio_path"])
        self.assertIsNone(panel["backup_rel"])
        self.assertTrue(Path(panel["image_path"]).is_relative_to(self.target))
        self.assertEqual(self.manifest.read_bytes(), original)


    def test_previous_drive_requires_same_project_and_full_local_path(self):
        image = self.project / "images" / "same.jpg"
        image.write_bytes(b"local")
        old = "Q:/old/data/projects/"
        self.doc["panels"][0]["image_path"] = old + self.project.name + "/images/same.jpg"
        self.doc["panels"][1]["image_path"] = old + "other/images/same.jpg"
        self.doc["panels"][2]["image_path"] = old + self.project.name + "/other/same.jpg"
        self.save()
        self.write(self.projects / "incomplete/images/keep.jpg", b"recoverable")
        report = create_backup(self.data, self.archive)
        self.assertEqual(report.missing, ("projects/incomplete/project.json",))
        self.assertEqual(len(report.external), 2)
        restore_backup(self.archive, self.target)
        first, second, last = list_projects(self.target / "projects")[0]["panels"]
        self.assertEqual(Path(first["image_path"]).read_bytes(), b"local")
        self.assertEqual(first["image_rel"], "images/same.jpg")
        self.assertFalse(second["image_path"] or last["image_path"])

    def test_truncated_archive_leaves_no_directory(self):
        create_backup(self.data, self.archive)
        self.archive.write_bytes(self.archive.read_bytes()[:-15])
        with self.assertRaises((BackupError, zipfile.BadZipFile)):
            restore_backup(self.archive, self.target)
        self.assertEqual(set(self.root.iterdir()), {self.data, self.archive})

    def test_target_exists_or_is_inside_source(self):
        self.archive.write_bytes(b"existing")
        with self.assertRaises(BackupError):
            create_backup(self.data, self.archive)
        self.assertEqual(self.archive.read_bytes(), b"existing")
        with self.assertRaises(BackupError):
            create_backup(self.data, self.data / "backup.zip")
        good = self.root / "good.zip"
        create_backup(self.data, good)
        self.target.mkdir()
        for target in (self.target, self.archive, self.data / "nested"):
            with self.assertRaises(BackupError):
                restore_backup(good, target)
        self.assertFalse((self.data / "nested").exists())

    def test_cancel_change_and_destination_race_leave_no_partial_output(self):
        def cancel(label, done, total):
            if done:
                raise InterruptedError("cancelled")

        with self.assertRaises(InterruptedError):
            create_backup(self.data, self.archive, cancel)

        def edit(label, done, total):
            if label == "校验备份":
                (self.project / "images" / "new.png").write_bytes(b"new")

        with self.assertRaisesRegex(BackupError, "变动"):
            create_backup(self.data, self.archive, edit)
        self.assertEqual(list(self.root.iterdir()), [self.data])
        create_backup(self.data, self.archive)
        with self.assertRaises(InterruptedError):
            restore_backup(self.archive, self.target, cancel)
        self.assertEqual(set(self.root.iterdir()), {self.data, self.archive})

        def race(label, done, total):
            if done == total:
                self.target.mkdir()
                (self.target / "user").write_bytes(b"untouched")

        with self.assertRaises(BackupError):
            restore_backup(self.archive, self.target, race)
        self.assertEqual((self.target / "user").read_bytes(), b"untouched")
        self.assertEqual(set(self.root.iterdir()), {self.data, self.archive, self.target})

    def test_corrupt_history_and_short_disk_space(self):
        self.doc[HISTORY_KEY] = {"steps": [{"delta": "YWJj"}]}
        self.save()
        with self.assertRaises(BackupError):
            create_backup(self.data, self.archive)
        self.assertFalse(self.archive.exists())
        self.doc.pop(HISTORY_KEY)
        self.save()
        create_backup(self.data, self.archive)
        with patch("engines.workspace_backup.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaisesRegex(BackupError, "空间不足"):
                restore_backup(self.archive, self.target)
        self.assertFalse(self.target.exists())

    def test_hardlinks_are_refused(self):
        outside = self.root / "private"
        outside.write_bytes(b"x")
        try:
            os.link(outside, self.project / "images" / "alias")
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(BackupError):
            create_backup(self.data, self.archive)
        self.assertFalse(self.archive.exists())

    def test_no_unexpected_zip_members_or_unsafe_paths_even_with_valid_crc(self):
        self.write(self.data / "voices" / "sample.wav", b"abc")
        create_backup(self.data, self.archive)
        with zipfile.ZipFile(self.archive) as src:
            originals = {name: src.read(name) for name in src.namelist()}
        damaged = self.root / "broken.zip"
        original = "voices/sample.wav"
        for kind in ("digest", "extra", "link", "duplicate", "voices/../escape", "voices/C:alt",
                     "voices/nul.txt", "voices/sample.wav.", "voices\\escape", "/outside"):
            with self.subTest(kind=kind):
                members = dict(originals)
                doc = json.loads(members["manifest.json"])
                if kind == "digest":
                    members["data/" + original] = b"xyz"  # new ZIP CRC, wrong SHA-256
                elif kind == "extra":
                    members["data/unlisted"] = b"x"
                elif kind == "link":
                    link = zipfile.ZipInfo("data/" + original)
                    link.external_attr = stat.S_IFLNK << 16
                    members[link] = members.pop("data/" + original)
                elif kind == "duplicate":
                    doc["files"]["voices/SAMPLE.WAV"] = doc["files"][original]
                    members["data/voices/SAMPLE.WAV"] = b"abc"
                else:
                    doc["files"][kind] = doc["files"].pop(original)
                    members["data/" + kind] = members.pop("data/" + original)
                members["manifest.json"] = json.dumps(doc).encode()
                with zipfile.ZipFile(damaged, "w") as out:
                    for name, content in members.items():
                        out.writestr(name, content)
                for action in (verify_backup, lambda path: restore_backup(path, self.target)):
                    with self.assertRaises(BackupError):
                        action(damaged)
                self.assertFalse(self.target.exists())
                self.assertFalse((self.root / "escape").exists())
                self.assertFalse(list(self.root.glob(".comic-restore-*")))


if __name__ == "__main__":
    unittest.main()
