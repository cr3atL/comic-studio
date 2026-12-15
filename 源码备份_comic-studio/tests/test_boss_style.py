"""V2 integration tests, using only generated images and the bundled sound catalog."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

from PIL import Image

from engines import direction_plan as dp, jianying, mp4_exporter
from engines.boss_style import apply_boss_style, sound_volume, SOUNDS
from engines.boss_export import export_cues, validate_draft, visual_width
from engines.handoff_fields import public_panel
from engines.project_store import make_blank_panel

OPTS = dict(boss_style=True, aspect="4:3", speed_scale=1, fast_frame_density=.10,
            enable_sfx=True, enable_fx=True, enable_transitions=True)


class BossStyleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.doc = dict(panels=[])
        from engines.smart_director import load_jianying_templates
        catalog = load_jianying_templates()["sfx_catalog"]
        def resolve(key):
            return (str(self.root/"tone.wav"), catalog[key]) if key in SOUNDS else (None,None)
        with wave.open(str(self.root/"tone.wav"), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(48000)
            stream.writeframes(bytes(48000*2))
        for module in ("boss_style", "mp4_exporter", "jianying"):
            self.enterContext(patch("engines."+module+".get_sfx_file_path", side_effect=resolve))

    def row(self, size=(400, 300), mode="zoom_in"):
        w, h = size
        path = self.root / f"test{w}_{h}.png"
        if not path.exists():
            Image.new("RGB", size, "royalblue").save(path)
        row = make_blank_panel("我们原本约定在这座桥上一起看月亮却没想到那天下起了大雨", 4.)
        row.update(image_path=str(path), width=w, height=h, keyframe=mode,
                   caption_source_text=row["text"], caption_cues=[dict(start=.125, end=3.8, text=row["text"])])
        dp.install_plan(row, "4:3", [dp.camera_segment(row, 0., 4., mode, (.5, .5), "4:3", 1.)])
        self.doc["panels"].append(row)
        return row

    def apply(self, ids=None, **options):
        apply_boss_style(self.doc, ids, {**OPTS, **options})

    def test_opening_whitelist_and_axis_alternation(self):
        a, b = self.row(), self.row()
        regular = [self.row(dim) for dim in [(200, 360), (200, 360), (500, 240), (500, 240), (240, 200), (240, 200)]]
        regular[2].update(sfx_key="爆炸_撞击", sfx="爆炸")
        regular[3].update(sfx_key=SOUNDS[2])
        self.apply()
        self.assertEqual(a["keyframe"], "fast_slam_zoom")
        self.assertEqual(a["motion_plan"]["scale"], 5.)
        self.assertEqual(a["motion_plan"]["keyframes"][2]["points"][1][0], .13)
        self.assertEqual((b["keyframe"], b["effect"], b["transition"]),
                         ("fast_whip_x", "震动+幻影 II", "放射"))
        self.assertEqual([r["sfx_key"] for r in (a,b,regular[2],regular[3])], [SOUNDS[0],SOUNDS[1],"",SOUNDS[2]])
        self.assertEqual([p["keyframe"] for p in regular], ["up","down","left","right","zoom_in","zoom_out"])
        for i,row in enumerate(regular):
            axis = (1, 0, 2)[i//2]
            track = row["motion_plan"]["keyframes"][axis]
            p, q = track["points"]
            self.assertAlmostEqual(abs(p[1]-q[1])/4., (.085,.065,.055)[i//2])
        for row in self.doc["panels"]:
            self.assertTrue(dp.motion_segments(row, row["width"], row["height"], 4., "4:3"))
            self.assertTrue(public_panel(row)["direction_plan"]["boss_style"])

    def test_interrupted_and_preserved_plan_does_not_get_replaced(self):
        a = self.row()
        saved = copy.deepcopy(a)
        self.apply(ids=set())
        self.assertEqual(a, saved)

    def test_editor_job_applies_only_on_opt_in_and_can_go_back_to_standard(self):
        from engines.direction_job import run_direction
        self.row()
        self.row()
        opts = dict(OPTS, stage="final", ai=False, multi=True, enable_subject=True, preserve_manual=True)
        styled = run_direction(self.doc, self.root, opts)
        self.assertTrue(styled.project["smart_direction"]["boss_style"])
        self.assertEqual(styled.calls, 0)
        self.assertEqual(styled.project["panels"][0]["keyframe"], "fast_slam_zoom")
        standard = run_direction(styled.project, self.root, dict(opts, boss_style=False))
        self.assertNotIn("boss_style", standard.project["panels"][0]["direction_plan"])
        self.assertFalse(standard.project["smart_direction"].get("boss_style"))

    def test_v2_vertical_whip_and_long_strip(self):
        a, b = self.row((50, 1800)), self.row((200, 600))
        self.apply()
        self.assertEqual(b["keyframe"], "fast_drop_y")
        for p in (a,b):
            self.assertTrue(dp.motion_segments(p, p["width"], p["height"], 4., "4:3"))

    def test_disabled_style_noop_and_only_selected_row(self):
        a,b,c = self.row(), self.row(), self.row()
        before = copy.deepcopy(self.doc)
        self.apply(boss_style=False)
        self.assertEqual(self.doc,before)
        self.apply([c["id"]], enable_fx=False, enable_transitions=False, enable_sfx=False)
        self.assertEqual(self.doc["panels"][:2],before["panels"][:2])
        self.assertFalse(c["keyframe"].startswith("fast_"))
        self.assertNotIn("sfx", c["direction_plan"]["events"])

    def test_preserve_native_semantic_cuts_manual_locks_and_disabled_fast(self):
        a,b,c,d = self.row(), self.row(), self.row(), self.row()
        a.update(direction_locks=["keyframe","effect","sfx","transition"], effect="手动",
                 sfx_key="手动", transition="叠化")
        b.update(jianying_motion={"clip": {}})
        dp.install_plan(c, "4:3", [dp.camera_segment(c, start, end, "hold", focus, "4:3", 1.) for
                                    start,end,focus in [(0.,2.,(.2,.2)), (2.,4.,(.8,.8))]])
        d.update(subject_override=[.21,.34])
        before=copy.deepcopy(self.doc["panels"])
        self.apply()
        self.assertEqual(b,before[1])
        self.assertEqual((a["effect"],a["sfx_key"],a["transition"]), ("手动","手动","叠化"))
        for index in (0,2,3):
            self.assertEqual(self.doc["panels"][index]["direction_plan"]["segments"],
                             before[index]["direction_plan"]["segments"])
        self.doc = {"panels":[self.row()]}
        self.apply(fast_frame_density=0)
        self.assertFalse(self.doc["panels"][0]["keyframe"].startswith("fast_"))

    def test_missing_sound_marked_for_review_not_silently_substituted(self):
        row = self.row()
        with patch("engines.boss_style.get_sfx_file_path",return_value=(None,None)):
            self.apply()
        self.assertEqual(row["sfx"], "无")
        self.assertIn("缺少音效", row["framing_review"])

    def test_timed_sound_filter_and_mix(self):
        for _ in range(4):
            self.row()
        p=self.row()
        p["direction_plan"]["events"]["sfx"] = [
            dict(time=.34,duration=.35,key=SOUNDS[4]),dict(time=1.,duration=.35,key="未批准"),
            dict(time=2.,duration=.35,key=SOUNDS[5])]
        self.apply()
        self.assertEqual([e["time"] for e in dp.timed_events(p,4.,"sfx")],[.34,2.])
        self.assertEqual([sound_volume(p, dict(volume=v), .55) for v in (1.,1.25,.33)],[.42,.52,.33])

    def test_width_split_does_not_move_sentence_boundaries(self):
        p=self.row()
        cues=[dict(text="这是第一个测试字幕字幕测试字幕ABC 123.45 \n汉字测试",start=0.,end=.12),
              dict(text="新的字幕",start=1.23,end=1.5)]
        self.assertIs(export_cues(p,cues),cues)
        self.apply()
        parts=export_cues(p,cues)
        self.assertEqual(parts[-1],cues[1])
        self.assertEqual((parts[0]["start"],parts[-2]["end"]),(0.,.12))
        self.assertTrue(all(a["end"]==b["start"] for a,b in zip(parts,parts[1:-1])))
        self.assertTrue(all(visual_width(s["text"])<=14 and "\n" not in s["text"] for s in parts))

    def test_reopen_keeps_original_sentence_and_checks_references(self):
        a,b = self.row(), self.row((240,340))
        self.apply()
        out=jianying.export_jianying_draft("风格", [a,b], str(self.root))
        self.assertEqual(out["boss_quality"]["checked_shots"],2)
        folder=Path(out["draft_dir"])
        doc=json.loads((folder/"draft_content.json").read_bytes())
        tracks=doc["tracks"]
        sounds=[s["volume"] for tr in tracks if tr["name"]=="SFX" for s in tr["segments"]]
        self.assertEqual(sounds,[.52,.44])
        sound = doc["materials"]["audios"][0]
        self.assertEqual(sound["duration"], 1000000)
        self.assertTrue(Path(sound["path"]).name.isascii())
        with wave.open(sound["path"]) as stream:
            self.assertEqual((stream.getframerate(),stream.getnchannels(),stream.getsampwidth()), (44100,2,2))
        self.assertEqual((out["effect_count"],out["transition_count"]),(2,1))
        self.assertEqual(mp4_exporter.export_srt_file([a,b],str(self.root/"a.srt"))["count"],out["subtitle_count"])
        rows=jianying.import_jianying_draft(folder,self.root/"reopen")["panels"]
        self.assertEqual([p["text"] for p in rows],[a["text"],b["text"]])
        self.assertEqual(rows[0]["caption_cues"],a["caption_cues"])
        shots={s["id"] for s in tracks[0]["segments"]}
        texts={t["id"] for t in doc["materials"]["texts"]}
        for bad in ("素材", "字幕", "音频", "插值"):
            copy_doc=copy.deepcopy(doc)
            if bad=="素材":
                copy_doc["materials"]["videos"][0]["path"]=str(self.root/"missing.png")
            elif bad=="字幕":
                copy_doc["materials"]["texts"][0]["content"]=json.dumps({"text":"长"*15})
            elif bad=="音频":
                copy_doc["materials"]["audios"][0]["duration"]=1
            else:
                copy_doc["tracks"][0]["segments"][0]["common_keyframes"][0]["keyframe_list"][0]["curveType"]="Bezier"
            with self.assertRaises(ValueError):
                validate_draft(copy_doc,texts,shots)

    @unittest.skipUnless(os.environ.get("COMICSTUDIO_TEST_FFMPEG"), "requires ffmpeg")
    def test_mp4_real_export(self):
        p,q = self.row(),self.row((200,360))
        self.apply()
        dest = self.root/"trial.mp4"
        mp4_exporter.export_mp4_video([p,q], str(dest), ffmpeg_exe=os.environ["COMICSTUDIO_TEST_FFMPEG"])
        self.assertGreater(dest.stat().st_size,1024)
