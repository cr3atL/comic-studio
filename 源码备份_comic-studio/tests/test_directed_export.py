"""Temporary, synthetic media only. Set COMICSTUDIO_TEST_FFMPEG to run the render check."""
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np
from PIL import Image

from engines import direction_plan as dp, jianying as jy, mp4_exporter as mp
from engines.directed_export import shot_ranges


FFMPEG = os.environ.get("COMICSTUDIO_TEST_FFMPEG") or shutil.which("ffmpeg")


def _audio(path, start, stop):
    times = np.arange(48000) / 48000
    samples = (10000 * np.sin(2 * math.pi * 660 * times) * (times >= start) * (times < stop))
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(48000)
        stream.writeframes(samples.astype("<i2").tobytes())
    return str(path)


def _ranges(doc, name):
    return [(seg["target_timerange"]["start"], seg["target_timerange"]["duration"])
            for track in doc["tracks"] if track["name"] == name for seg in track["segments"]]


class DirectedExportTests(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.root = Path(data.name)
        image = Image.new("RGB", (320, 120), "red")
        image.paste("blue", (160, 0, 320, 120))
        image.save(self.root / "source.png")
        self.panel = {
            "width": 320, "height": 120, "image_path": str(self.root / "source.png"),
            "duration": 1., "duration_source": "manual", "audio_duration": 1.,
            "audio_path": _audio(self.root / "voice.wav", .02, .13),
            "text": "demo", "caption_source_text": "demo",
            "caption_cues": [dict(text="demo", start=.15, end=.85)],
            "keyframe": "none", "track_subject": False, "direction_locks": ["transition"],
            "sfx": "tone", "sfx_key": "beep", "effect": "glow",
        }
        self.install()
        self.sfx = _audio(self.root / "tone.wav", 0., .5)
        self.effect = dict(width=160, height=120, filename="green.mov", label="glow",
                           duration=.75, path=str(self.root / "green.mov"))
        Path(self.effect["path"]).write_bytes(b"overlay")
        self.sfx_info = dict(duration=.5, label="tone", filename="tone.wav", offset_sec=-.1)
        self.enterContext(patch.object(jy, "load_jianying_templates", return_value={
            "video_effects": {"flash": {}, "fade": {}}, "transitions": {"join": {}}}))
        for module in (jy, mp):
            self.enterContext(patch.object(module, "get_local_visual", side_effect=self.visual))
            self.enterContext(patch.object(module, "get_sfx_file_path", return_value=(self.sfx, self.sfx_info)))

    def visual(self, kind, label):
        if (kind, label) == ("effect", "glow") or (kind, label) == ("transition", "wipe"):
            return self.effect

    def install(self):
        shots = [dp.camera_segment(self.panel, 0., .5, "push", (.2, .5), "4:3", 1.),
                 dp.camera_segment(self.panel, .5, 1., "pull", (.8, .5), "4:3", 1.)]
        events = {
            "sfx": [dict(time=t, duration=min(.15, 1-t), key="beep", label="tone") for t in (.25, .32, .89)],
            "effect": [dict(time=.125, duration=.125, label="glow", key=""),
                       dict(time=.7, duration=.25, label="flash+fade", key="")],
        }
        dp.install_plan(self.panel, "4:3", shots, events)

    def export(self, *more):
        result = jy.export_jianying_draft("demo", [self.panel, *more], str(self.root))
        path = Path(result["draft_dir"]) / "draft_content.json"
        return result, path, json.loads(path.read_text(encoding="utf-8"))

    def test_shared_photo_separate_camera_continuous_voice_and_timed_layers(self):
        self.panel["gap_before"] = .1
        following = dict(image_path=self.panel["image_path"], duration=1., transition="join",
                         track_subject=False, keyframe="none")
        result, path, doc = self.export(following)
        shots = doc["tracks"][0]["segments"]
        self.assertEqual((result["panel_count"], result["segment_count"], doc["duration"]), (2, 3, 2100000))
        self.assertEqual([seg["target_timerange"]["start"] for seg in shots], [100000, 600000, 1100000])
        self.assertEqual(shots[0]["material_id"], shots[1]["material_id"])
        self.assertNotEqual(shots[0]["id"], shots[1]["id"])
        self.assertEqual([len(seg["extra_material_refs"]) for seg in shots], [0, 1, 0])
        for seg in shots[:2]:
            self.assertEqual(seg["source_timerange"], {"start": 0, "duration": 500000})
            self.assertEqual(seg["common_keyframes"][0]["keyframe_list"][-1]["time_offset"], 500000)
        self.assertEqual(_ranges(doc, "分镜配音"), [(100000, 1000000)])
        self.assertEqual(sorted(_ranges(doc, "SFX")), [(350000, 150000), (420000, 150000), (990000, 110000)])
        self.assertEqual(len([t for t in doc["tracks"] if t["name"] == "SFX"]), 2)
        self.assertEqual(_ranges(doc, "本地特效"), [(225000, 125000)])
        self.assertEqual([seg["target_timerange"] for tr in doc["tracks"] if tr["type"] == "effect"
                          for seg in tr["segments"]], [{"start": 800000, "duration": 250000}] * 2)
        self.assertEqual([seg["target_timerange"] for tr in doc["tracks"] if tr["type"] == "text"
                          for seg in tr["segments"]], [{"start": 250000, "duration": 700000}])
        self.assertEqual(len(list((path.parent / "Resources").glob("sfx_*"))), 1)

    def test_pack_round_trip_rebinds_once(self):
        pack = self.root / "demo.jypack"
        jy.export_jianying_pack(pack, "demo", [self.panel])
        result = jy.import_jianying_draft(pack, self.root / "restored")
        self.assertEqual(result["imported_count"], 1)
        self.assertIsNone(result["master_audio_rel"])
        row = result["panels"][0]
        self.assertTrue(Path(row["audio_path"]).exists())
        self.assertEqual(len(dp.motion_segments(row, 320, 120, 1., "4:3")), 2)
        self.assertEqual(dp.timed_events(row, 1., "sfx"), self.panel["direction_plan"]["events"]["sfx"])
        self.assertEqual(row["direction_locks"], ["transition"])
        self.assertEqual(row["caption_cues"], self.panel["caption_cues"])

    def test_native_edits_and_old_drafts_stay_separate(self):
        for edit in ("time", "camera", "legacy", "replacement", "damaged"):
            with self.subTest(edit=edit):
                _, path, doc = self.export()
                shots = doc["tracks"][0]["segments"]
                if edit == "camera":
                    shots[1]["common_keyframes"][0]["keyframe_list"][0]["values"] = [.33]
                elif edit == "time":
                    shots[1]["target_timerange"]["duration"] = 350000
                elif edit == "replacement":
                    Image.new("RGB", (320, 120), "purple").save(doc["materials"]["videos"][0]["path"])
                elif edit == "damaged":
                    sidecar = path.parent / "comicstudio.json"
                    metadata = json.loads(sidecar.read_text(encoding="utf-8"))
                    metadata["rows"][shots[0]["id"]]["shot_count"] = 0
                    sidecar.write_text(json.dumps(metadata), encoding="utf-8")
                else:
                    (path.parent / "comicstudio.json").unlink()
                path.write_text(json.dumps(doc), encoding="utf-8")
                result = jy.import_jianying_draft(path.parent, self.root / edit)
                self.assertEqual(result["imported_count"], 2)
                self.assertIsNone(result["master_audio_rel"])
                self.assertNotIn("direction_plan", result["panels"][0])
                row = result["panels"][1]
                self.assertNotIn("direction_plan", row)
                self.assertEqual(row["jianying_motion"]["keyframes"], shots[1]["common_keyframes"])
                self.assertEqual(row["duration"], .35 if edit == "time" else .5)

    def test_muted_events_stale_plan_and_legacy_motion(self):
        self.panel["direction_plan"]["events"] = {"effect": [], "sfx": []}
        result, _, doc = self.export()
        self.assertEqual((result["effect_count"], result["sfx_count"]), (0, 0))
        self.assertEqual(mp._plan_local_overlays([(self.panel, 0, 24)]), [[]])
        self.panel["duration"] = 1.1
        self.panel["jianying_motion"] = {"clip": {"scale": {"x": 3., "y": 3.}}, "keyframes": []}
        result, _, doc = self.export()
        self.assertEqual((result["segment_count"], result["effect_count"], result["sfx_count"]), (1, 1, 1))
        self.assertEqual(doc["tracks"][0]["segments"][0]["clip"]["scale"]["x"], 3.)

    def test_transition_uses_whole_panels_and_cuts_round_only_once(self):
        following = dict(image_path=self.panel["image_path"], duration=1., transition="wipe",
                         track_subject=False, keyframe="none")
        _, _, doc = self.export(following)
        self.assertEqual(_ranges(doc, "本地转场"), [(625000, 750000)])
        overlays = mp._plan_local_overlays([(self.panel, 0, 24), (following, 24, 48)])
        self.assertEqual([item[1:4] for item in overlays[0]], [(0, 3, 3), (0, 15, 9)])
        self.assertEqual(overlays[1][0][1:4], (9, 0, 9))
        shots = [dict(end=t) for t in (.003, .14, .333, .426, 1.001)]
        self.assertEqual([(offset, count) for offset, count, _ in shot_ranges(shots, 24, 24)],
                         [(0, 3), (3, 5), (8, 2), (10, 14)])

    @unittest.skipUnless(FFMPEG, "Set COMICSTUDIO_TEST_FFMPEG to check actual frame and audio timing")
    def test_dense_tracks_single_frame_cuts_and_manual_rows(self):
        manual = dict(image_path=self.panel["image_path"], duration=.37, gap_before=.11,
                      keyframe="none", subject_override=(.2, .5))
        dense = dict(self.panel)
        shot = dp.camera_segment(dense, 0., 1., "push", (.8, .5), "4:3", 1.)
        for track in shot["motion"]["keyframes"]:
            (_, a), (_, b) = track["points"]
            track["points"] = [[n/127., a + (b-a)*n/127.] for n in range(128)]
        dp.install_plan(dense, "4:3", [shot], {"sfx": [], "effect": []})
        cuts = dict(self.panel)
        shots = [dp.camera_segment(cuts, i/24, (i+1)/24, "hold",
                                   (.8 if i % 2 else .2, .5), "4:3", 1.) for i in range(24)]
        dp.install_plan(cuts, "4:3", shots, {"sfx": [], "effect": []})
        output = str(self.root / "mixed.mp4")
        with patch.dict(mp.MP4_ASPECT_MAP, {"4:3": (160, 120)}):
            result = mp.export_mp4_video([manual, dense, cuts], output, ffmpeg_exe=FFMPEG,
                                         include_subtitles=False, master_voice_path=self.panel["audio_path"])
        self.assertEqual(result["panel_count"], 3)
        self.assertEqual(result["total_duration"], 2.5)
        pixels = subprocess.check_output([FFMPEG, "-v", "error", "-i", output, "-an", "-pix_fmt", "rgb24",
                                          "-f", "rawvideo", "-"], timeout=30,
                                         creationflags=0x08000000 if os.name == "nt" else 0)
        frames = np.frombuffer(pixels, dtype=np.uint8).reshape((-1, 120, 160, 3))
        self.assertEqual(len(frames), 60)
        self.assertEqual(frames[3:, 30, 80].argmax(axis=1).tolist(), [0]*9 + [2]*24 + [0, 2]*12)

    @unittest.skipUnless(FFMPEG, "Set COMICSTUDIO_TEST_FFMPEG to check actual frame and audio timing")
    def test_rendered_pixels_and_audio(self):
        def ffmpeg(*args):
            return subprocess.check_output([FFMPEG, "-v", "error", "-y", *args], timeout=30,
                                           creationflags=0x08000000 if os.name == "nt" else 0)
        ffmpeg("-f", "lavfi", "-i", "color=c=lime:s=160x120:r=24:d=0.75", self.effect["path"])
        output = str(self.root / "movie.mp4")
        with patch.dict(mp.MP4_ASPECT_MAP, {"4:3": (160, 120)}):
            result = mp.export_mp4_video([self.panel], output, ffmpeg_exe=FFMPEG)
        self.assertEqual(result["unsupported_effects"], ["flash+fade"])
        self.assertEqual(result["total_duration"], 1.)
        pixels = ffmpeg("-i", output, "-an", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        frames = np.frombuffer(pixels, dtype=np.uint8).reshape((-1, 120, 160, 3))
        self.assertEqual(len(frames), 24)
        self.assertEqual(frames[:, 30, 80].argmax(axis=1).tolist(), [0]*3 + [1]*3 + [0]*6 + [2]*12)
        audio = ffmpeg("-i", output, "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
        samples = np.frombuffer(audio, dtype="<i2")
        # One initial voice pulse, two overlapping events, no restarted voice at the cut.
        for t, loud in [(.08, True), (.19, False), (.30, True), (.45, True),
                        (.55, False), (.78, False), (.96, True)]:
            segment = samples[int((t-.01)*48000):int((t+.01)*48000)]
            self.assertEqual(float(np.abs(segment).mean()) > 300, loud, msg=f"time={t}")
