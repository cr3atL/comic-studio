"""Synthetic handoff fixtures. No installed library, browser or audio tools required."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import wave
import zipfile

from PIL import Image

from engines.handoff import HandoffError, export_handoff_zip, import_handoff_zip
from engines.project_store import list_projects


def png():
    data = io.BytesIO()
    Image.new("RGB", (18, 36), "navy").save(data, format="PNG")
    return data.getvalue()


def wav():
    data = io.BytesIO()
    with wave.open(data, "wb") as sound:
        sound.setparams((1, 2, 8000, 0, "NONE", ""))
        sound.writeframes(b"\0\0" * 80)
    return data.getvalue()


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.src = self.root / "工程"
        self.target = self.root / "projects"
        self.target.mkdir()
        for folder in ("audio", "images", "backups"):
            (self.src / folder).mkdir(parents=True)
        self.path = self.root / "交接.zip"

    def package(self, doc, entries=()):
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("project.json", json.dumps(doc, ensure_ascii=False))
            for name, data in entries:
                archive.writestr(name, data)

    def load(self):
        return import_handoff_zip(self.path, self.target)

    def export(self, doc, master=None):
        return export_handoff_zip(doc, self.path, master, self.src)

    def test_current_cut_round_trip_and_private_fields_stay_local(self):
        original, sound = png(), wav()
        for name in ("images/a.png", "backups/a.png"):
            (self.src / name).write_bytes(original)
        for name in ("audio/voice.wav", "audio/all.wav"):
            (self.src / name).write_bytes(sound)
        secret = "PRIVATE-SENTINEL"
        text = "旁白：</script><script>alert('!')</script>"
        row = {
            "id": "p_original", "text": text, "width": 18, "height": 36, "upscaled": True,
            "image_path": str(self.root / secret / "old.png"), "image_rel": "images/a.png",
            "audio_rel": "audio/voice.wav", "backup_rel": "backups/a.png",
            "duration": 1.75, "duration_source": "voice", "audio_duration": 1.5, "gap_before": .12,
            "effect": "幻影", "transition": "推近", "keyframe": "zoom_in", "sfx": "无", "sfx_key": "",
            "subject_override": [.4, .6], "subject_fx": .4, "subject_fy": .6,
            "track_subject": True, "framing_review": "核对主体", "direction_locks": ["keyframe", "sfx"],
            "caption_source_text": text, "caption_cues": [{"start": 0, "end": 1., "text": "旁白", "api_key": secret}],
            "motion_plan": {"scale": 2., "tx": 0, "ty": 1., "keyframes": [
                {"property_type": "KFTypeScaleX", "points": [(0, 1.), (1.75, 2.)], "path": secret}]},
            "jianying_motion": {
                "duration_us": 1750000, "aspect": "9:16", "clip": {"alpha": 1., "scale": {"x": 2, "y": 1}},
                "keyframes": [{"property_type": "KFTypeScaleX", "keyframe_list": [
                    {"values": [2.], "time_offset": 0, "curveType": "Line", "cookie": secret}]}],
                "browser_profile": secret,
            },
            "tts_key": secret, "cleanup_revision": [secret, 0, 1],
        }
        doc = {
            "name": "作品</script>", "series": "作品", "default_duration": 4.5,
            "panels": [row, {"text": "手写文案"}, {}], "master_audio_rel": "audio/all.wav",
            "master_audio_name": f"C:\\Users\\{secret}\\主音轨.wav",
            "_edit_history": {"steps": [secret]}, "api_key": secret, "workspace": secret,
            "jianying_recovered_pack_rel": secret,
        }
        before = deepcopy(doc)
        report = self.export(doc)
        self.assertEqual(doc, before)
        self.assertEqual((report["panel_count"], report["image_count"], report["audio_count"],
                          report["backup_count"], report["has_master_audio"]), (3, 1, 1, 1, True))
        with zipfile.ZipFile(self.path) as archive:
            self.assertEqual(set(archive.namelist()), {
                "project.json", "分镜图文对照表.html", "完整文案.txt", "audio/master_audio.wav",
                "images/000.png", "backups/000.png", "audio/000.wav",
            })
            for name in archive.namelist():
                data = archive.read(name)
                self.assertNotIn(secret.encode(), data)
                self.assertNotIn(str(self.src).encode(), data)
            html = archive.read("分镜图文对照表.html").decode()
            self.assertIn("data:image/jpeg;base64,", html)
            self.assertEqual(html.count("</script>"), 1)
            self.assertEqual(archive.read("完整文案.txt").decode(), text + "\n手写文案")
        self.src.rename(self.root / "原件离线")
        restored = self.load()
        self.assertEqual(list_projects(self.target), [restored])
        self.assertEqual(restored["series"], doc["series"])
        self.assertEqual(restored["default_duration"], doc["default_duration"])
        self.assertEqual(restored["master_audio_name"], "主音轨.wav")
        folder = self.target / restored["id"]
        self.assertEqual((folder / restored["master_audio_rel"]).read_bytes(), sound)
        first, script, blank = restored["panels"]
        self.assertEqual((script["text"], blank["text"]), ("手写文案", ""))
        self.assertEqual(Path(first["image_path"]).read_bytes(), original)
        self.assertTrue(Path(first["image_path"]).is_relative_to(folder))
        self.assertEqual((folder / first["backup_rel"]).read_bytes(), original)
        self.assertEqual(Path(first["audio_path"]).read_bytes(), sound)
        for field in ("text", "width", "height", "duration", "duration_source", "upscaled", "audio_duration",
                      "effect", "transition", "sfx", "sfx_key", "keyframe", "gap_before", "direction_locks",
                      "track_subject", "framing_review", "subject_override", "caption_source_text"):
            self.assertEqual(first[field], row[field], field)
        self.assertEqual(first["caption_cues"], [dict(start=0, end=1., text="旁白")])
        self.assertEqual(first["motion_plan"]["keyframes"][0]["points"], [[0, 1.], [1.75, 2.]])
        self.assertEqual(first["jianying_motion"]["keyframes"][0]["keyframe_list"][0],
                         dict(values=[2.], time_offset=0, curveType="Line"))

    def test_legacy_blank_script_and_conventional_master_name(self):
        self.package({"name": "旧稿", "panels": [{"text": "台词"}, {}, {"backup_rel": "backups/b.png"}]},
                     [("backups/b.png", png()), ("audio/master_audio.wav", wav())])
        doc = self.load()
        self.assertNotIn("series", doc)
        self.assertEqual(doc["panels"][0]["text"], "台词")
        self.assertIsNone(doc["panels"][2]["image_path"])
        self.assertEqual(doc["master_audio_rel"], "audio/master_audio.wav")
        self.assertTrue((self.target / doc["id"] / "backups/b.png").is_file())

    def test_missing_media_are_listed_together_without_overwriting_or_partial_import(self):
        outside = self.root / "missing.png"
        outside.write_bytes(png())
        doc = {"name": "旧稿", "panels": [{}, {"image_rel": "images/missing.png", "image_path": str(outside),
                                            "audio_rel": "audio/voice.wav", "backup_rel": "backups/orig.png"}],
               "master_audio_rel": "audio/master.wav"}
        self.path.write_bytes(b"old copy")
        for action in (lambda: self.export(doc), self.load):
            if action == self.load:
                self.package(doc)
            with self.assertRaises(HandoffError) as caught:
                action()
            self.assertEqual(len(caught.exception.issues), 4)
            for text in ("分镜 2", "图片", "配音", "原图备份", "主音轨", "missing.png", "master.wav"):
                self.assertIn(text, str(caught.exception))
            self.assertNotIn("分镜 1", str(caught.exception))
            if action != self.load:
                self.assertEqual(self.path.read_bytes(), b"old copy")
        self.assertFalse(list(self.target.iterdir()))
        self.assertFalse(list(self.root.glob(".handoff-*")))


    def test_old_absolute_only_paths_must_name_project_assets(self):
        image = self.src / "images/panel.png"
        image.write_bytes(png())
        audio = self.src / "audio/main.wav"
        audio.write_bytes(wav())
        doc = {"panels": [{"image_path": str(image)}]}
        self.export(doc, audio)
        loaded = self.load()
        self.assertTrue(loaded["master_audio_rel"])
        self.assertEqual(Path(loaded["panels"][0]["image_path"]).read_bytes(), image.read_bytes())
        outside = self.root / "external.png"
        outside.write_bytes(image.read_bytes())
        before = self.path.read_bytes()
        with self.assertRaisesRegex(HandoffError, "超出工程"):
            self.export({"panels": [{"image_path": str(outside)}]})
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_references_and_stale_audio_metadata_are_not_blanks(self):
        doc = {"panels": [{"image_rel": "../credentials.png"}, {"audio_rel": 1},
                          {"audio_duration": 1.5}, {"backup_rel": "images/a.png"}],
               "master_audio_name": "背景.wav"}
        with self.assertRaises(HandoffError) as caught:
            self.export(doc)
        self.assertEqual(len(caught.exception.issues), 5)
        self.assertFalse(self.path.exists())
        self.package(doc)
        with self.assertRaises(HandoffError):
            self.load()
        self.assertFalse(list(self.target.iterdir()))

    def test_corrupt_image_and_audio_inputs_are_not_reported_as_success(self):
        entries = [("images/a.png", b"bad"), ("audio/a.wav", b"not audio")]
        for name, data in entries:
            (self.src / name).write_bytes(data)
        doc = {"panels": [{"image_rel": "images/a.png", "audio_rel": "audio/a.wav"}]}
        with self.assertRaises(HandoffError) as caught:
            self.export(doc)
        self.assertEqual(len(caught.exception.issues), 2)
        self.assertFalse(self.path.exists())
        self.package(doc, entries)
        with self.assertRaises(HandoffError) as caught:
            self.load()
        self.assertEqual(len(caught.exception.issues), 2)
        self.assertFalse(list(self.target.iterdir()))

    def test_legacy_lost_images_have_dimensions_but_cleared_rows_do_not(self):
        self.package({"panels": [
            {"text": "文字占位", "width": 0, "height": 0, "upscaled": True},
            {"image_rel": None, "width": 640, "height": 480},
            {"audio_rel": None, "duration_source": "voice"},
        ]})
        with self.assertRaises(HandoffError) as caught:
            self.load()
        self.assertEqual(len(caught.exception.issues), 2)
        self.assertIn("分镜 2 · 图片", str(caught.exception))
        self.assertIn("分镜 3 · 配音", str(caught.exception))
        self.assertNotIn("分镜 1", str(caught.exception))
        self.assertFalse(list(self.target.iterdir()))

    def test_truncated_voice_and_damaged_offline_documents_are_not_accepted(self):
        self.package({"panels": [{"audio_rel": "audio/test.wav"}]}, [("audio/test.wav", wav()[:-5])])
        with self.assertRaisesRegex(HandoffError, "截断"):
            self.load()
        self.package({"panels": [{}]}, [("完整文案.txt", b"sample content")])
        self.path.write_bytes(self.path.read_bytes().replace(b"sample content", b"broken content"))
        with self.assertRaisesRegex(HandoffError, "损坏"):
            self.load()
        self.path.write_bytes(b"broken")
        with self.assertRaisesRegex(HandoffError, "损坏"):
            self.load()
        self.assertFalse(list(self.target.iterdir()))

    def test_archive_rejects_unexpected_members_aliases_links_and_duplicate_fields(self):
        link = zipfile.ZipInfo("images/file.png")
        link.external_attr = stat.S_IFLNK << 16
        for entry in ("workspace.json", "audio/key.pem", "images/../escape.png", "images/nul.png",
                      "images/p.png:stream", "PROJECT.JSON", link):
            with self.subTest(entry=entry):
                self.package({"panels": [{}]}, [(entry, b"forbidden")])
                with self.assertRaises(HandoffError):
                    self.load()
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("project.json", '{"panels": [], "panels": [{}]}')
        with self.assertRaisesRegex(HandoffError, "重名"):
            self.load()
        self.assertFalse(list(self.target.iterdir()))

    def test_source_link_is_never_shared(self):
        outside = self.root / "private.png"
        outside.write_bytes(png())
        try:
            os.link(outside, self.src / "images/alias.png")
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaisesRegex(HandoffError, "链接"):
            self.export({"panels": [{"image_rel": "images/alias.png"}]})
        self.assertFalse(self.path.exists())

    def test_interrupted_save_and_failed_zip_readback_leave_previous_output(self):
        self.path.write_bytes(b"keep")
        with patch("engines.handoff.zipfile.ZipFile.testzip", return_value="project.json"):
            with self.assertRaisesRegex(HandoffError, "校验失败"):
                self.export({"panels": [{}]})
        self.assertEqual(self.path.read_bytes(), b"keep")
        self.package({"panels": [{}]})
        with patch("engines.handoff.write_json_atomic", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.load()
        self.assertFalse(list(self.target.iterdir()))
        self.assertFalse(list(self.root.glob(".handoff-*")))


if __name__ == "__main__":
    unittest.main()
