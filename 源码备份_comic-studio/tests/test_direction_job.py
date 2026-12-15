"""End-to-end editorial behavior with a deterministic vision double, never agy."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw

from engines.antigravity_client import AntigravityError
from engines.direction_job import run_direction
from engines.direction_plan import frame_at, motion_segments, timed_events
from engines.handoff import export_handoff_zip, import_handoff_zip
from engines.project_store import create_project, make_blank_panel
from engines.shot_direction import media_catalog
from engines.smart_director import panel_motion


SETTINGS = dict(stage="final", ai=True, model="fake", aspect="4:3", speed_scale=1.,
                enable_subject=True, fast_frame_density=.1, enable_fx=True, enable_transitions=True,
                enable_sfx=True, preserve_manual=True, multi=True, review=False, crop=True)


def region(top, label):
    return dict(label=label, box=[.28, top, .73, top+.09], kind="subject", confidence=.96)


def data(prompt):
    return json.loads(prompt.split("\n素材数据\n")[-1])


def answer(row):
    return dict(id=row["id"], confidence=.95, regions=[region(.1, "星星"), region(.78, "月亮")],
                camera=[dict(cue=1, region=1, motion="push"), dict(cue=2, region=2, motion="hold")])


class DirectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.doc = create_project(self.root / "projects", "镜头")
        self.directory = self.root / "projects" / self.doc["id"]
        self.doc["panels"] = []
        self.client = Mock()
        self.client.request.side_effect = self.response
        self.row = self.add()

    def add(self, text="星星\n月亮"):
        row = make_blank_panel(text, 4.)
        rel = "images/" + row["id"] + ".png"
        image = Image.new("RGB", (400, 1400), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((100, 110, 300, 280), fill="red")
        draw.rectangle((100, 1060, 300, 1200), fill="blue")
        image.save(self.directory / rel)
        row.update(image_rel=rel, image_path=str(self.directory/rel), width=400, height=1400)
        if text:
            row.update(caption_source_text=text, caption_cues=[
                dict(text="星星", start=0., end=1.2), dict(text="月亮", start=2.125, end=4.)])
        self.doc["panels"].append(row)
        return row

    def response(self, prompt, images):
        if not images:
            return {"summary": "上下两个画面"}
        return {"panels": [answer(r) for r in data(prompt)["rows"]]}

    def run_job(self, **kwargs):
        return run_direction(self.doc, self.directory, {**SETTINGS, **kwargs}, client=self.client)

    def test_final_uses_real_gap_and_one_row_two_views(self):
        original = copy.deepcopy(self.doc)
        out = self.run_job()
        self.assertEqual(original, self.doc)
        self.assertEqual(len(out.project["panels"]), 1)
        edited = out.project["panels"][0]
        cuts = motion_segments(edited, 400, 1400, 4., "4:3")
        self.assertEqual([s["start"] for s in cuts], [0., 2.125])
        self.assertLess(frame_at(cuts, 2.124, 400, 1400, "4:3")[3], .5)
        self.assertGreater(frame_at(cuts, 2.125, 400, 1400, "4:3")[1], .5)
        with patch("engines.smart_director.detect_subject_focus", side_effect=AssertionError):
            self.assertEqual(panel_motion(edited, 400, 1400, 4., "4:3")[1], cuts[0]["motion"])
        for changed in ({"text": "精修"}, {"subject_override": [.3, .3]}, {"caption_cues": []}):
            self.assertFalse(motion_segments({**edited, **changed}, 400, 1400, 4., "4:3"))
        self.assertFalse(motion_segments(edited, 400, 1400, 3., "4:3"))
        self.assertFalse(motion_segments(edited, 400, 1400, 4., "9:16"))
        Image.new("RGB", (400, 1400), "green").save(edited["image_path"])
        self.assertFalse(motion_segments(edited, 400, 1400, 4., "4:3"))

    def test_handoff_preserves_approved_segments_after_relocation(self):
        out = self.run_job()
        archive = self.root / "交接.zip"
        export_handoff_zip(out.project, archive, project_dir=self.directory)
        copy_doc = import_handoff_zip(archive, self.root / "restored")
        p = copy_doc["panels"][0]
        self.assertEqual(len(motion_segments(p, 400, 1400, 4., "4:3")), 2)
        self.assertNotIn(".direction-cache", archive.read_bytes().decode("ascii", "ignore"))

    def test_model_supplies_multiple_timed_effects_and_negation_suppresses_false_hits(self):
        label = next(iter(media_catalog()["sfx"]))
        r = answer(self.row)
        r.update(sounds=[dict(time=.2, label=label), dict(time=2.4, label=label)],
                 effects=[dict(time=.3, label="震动")])
        self.client.request.side_effect = lambda *_: {"panels": [r]}
        p = self.run_job().project["panels"][0]
        self.assertEqual([e["time"] for e in timed_events(p, 4., "sfx")], [.2, 2.4])
        self.assertEqual(timed_events(p, 4., "effect")[0]["time"], .3)
        self.row["caption_cues"][0]["text"] = "别想着偷偷逃跑"
        p = self.run_job().project["panels"][0]
        self.assertEqual([e["time"] for e in timed_events(p, 4., "sfx")], [2.4])
        self.assertEqual(timed_events(p, 4., "effect"), [])

    def test_manual_locks_selected_scope_and_native_tracks_survive(self):
        self.row.update(direction_locks=["effect", "keyframe"], keyframe="zoom_out",
                        effect="震动", subject_override=[.3, .85])
        other = self.add()
        out = run_direction(self.doc, self.directory, SETTINGS, selected_id=self.row["id"], client=self.client)
        p = out.project["panels"][0]
        self.assertEqual((p["keyframe"], p["effect"]), ("zoom_out", "震动"))
        self.assertEqual(out.project["panels"][1], other)
        self.assertNotIn(other["id"], self.client.request.call_args.args[0])
        self.row["jianying_motion"] = {"clip": {"rotation": 1}}
        self.assertEqual(self.run_job().project["panels"][0], self.row)

    def test_cache_reused_for_unchanged_images_and_text_only(self):
        self.assertEqual(self.run_job().calls, 1)
        self.assertEqual(self.run_job().hits, 1)
        self.row["text"] = "改完的文案"
        self.assertEqual(self.run_job().calls, 1)
        self.assertEqual(self.client.request.call_count, 2)
        self.assertNotIn(str(self.directory), self.client.request.call_args.args[0])
        for blob in self.client.request.call_args.args[1]:
            with Image.open(io.BytesIO(blob)) as thumb:
                self.assertEqual(thumb.format, "JPEG")
                self.assertFalse(thumb.getexif())

    def test_approved_result_is_still_cached_and_single_row_keeps_project_settings(self):
        self.add()
        self.doc = self.run_job().project
        self.assertEqual(self.run_job().hits, 1)
        self.assertEqual(self.client.request.call_count, 1)
        self.assertEqual(self.doc["panels"][0]["direction_plan"]["cues"], self.row["caption_cues"])
        result = run_direction(self.doc, self.directory, dict(SETTINGS, aspect="9:16", speed_scale=1.8),
                               selected_id=self.row["id"], client=self.client)
        self.assertEqual(self.doc["smart_direction"], result.project["smart_direction"])
        self.assertEqual(result.project["panels"][0]["direction_plan"]["aspect"], "4:3")
        self.assertEqual(result.project["panels"][1], self.doc["panels"][1])

    def test_dialogue_and_hidden_subjects_do_not_trigger_multi_subject_warning(self):
        self.row.update(source_rect=[0., 0., 1., .55], focus_regions=[
            dict(region(.01, "对白"), kind="dialogue"), region(.22, "人物"), region(.78, "其他")])
        p = self.run_job(ai=False).project["panels"][0]
        self.assertFalse(p["framing_review"])
        self.assertEqual(p["keyframe"], "zoom_in")

    def test_disabled_sound_lane_keeps_approved_timing(self):
        label = next(iter(media_catalog()["sfx"]))
        r = dict(answer(self.row), sounds=[dict(label=label, time=1.02), dict(label=label, time=2.4)])
        self.client.request.side_effect = lambda *_: {"panels": [r]}
        self.doc = self.run_job().project
        row = self.run_job(ai=False, enable_sfx=False).project["panels"][0]
        self.assertEqual([e["time"] for e in timed_events(row, 4., "sfx")], [1.02, 2.4])

    def test_reframing_a_legacy_jpeg_keeps_a_reusable_original(self):
        from engines.shot_sources import apply_crop
        path = self.directory/"images/old.jpg"
        Image.new("RGB", (400, 1400), "pink").save(path)
        p = dict(self.row, image_rel="images/old.jpg", image_path=str(path))
        created = []
        self.assertTrue(apply_crop(p, self.directory, [0., 0., 1., .4], created, manual=True))
        self.assertTrue(apply_crop(p, self.directory, [0., .5, 1., 1.], created, manual=True))
        self.assertEqual(p["height"], 700)

    def test_bad_result_never_shifts_draft_or_replaces_manual_script(self):
        self.client.request.side_effect = lambda *_: {"panels": [dict(id="unknown")]}
        with self.assertRaises(AntigravityError):
            self.run_job(stage="draft")
        self.assertEqual(self.row["text"], "星星\n月亮")
        final = self.run_job()
        self.assertTrue(final.warning)
        self.assertTrue(final.project["panels"][0]["direction_plan"])

    def test_original_number_and_anchored_empty_rows_survive_delete(self):
        middle = self.add("")
        last = self.add("")
        first = self.row
        first.update(text="", caption_cues=[])
        def draft(*_):
            return {"panels": [
                dict(id=p["id"], role="主镜" if p is middle else "空文案",
                     text="可我明天就要走了啊" if p is middle else "", anchor=middle["id"],
                     crop=[.1, .04, .9, .3], confidence=.94, regions=[region(.1, "主角")])
                for p in (last, middle, first)]}
        self.client.request.side_effect = draft
        out = self.run_job(stage="draft")
        rows = out.project["panels"]
        self.assertEqual([p["text"] for p in rows], ["", "可我明天就要走了啊", ""])
        self.assertEqual(rows[0]["shot_anchor"], middle["id"])
        self.assertEqual(rows[1]["original_order"], 2)
        self.assertLess(rows[1]["height"], 1400)
        self.assertTrue((self.directory / rows[1]["backup_rel"]).is_file())
        self.doc = out.project
        self.doc["panels"] = [rows[1]]
        rows[1]["text"] = "我明天就走"
        self.client.request.side_effect = self.response
        final = self.run_job()
        self.assertEqual(final.ids, [middle["id"]])
        payload = data(self.client.request.call_args.args[0])["rows"]
        self.assertEqual((payload[0]["number"], payload[0]["text"]), (1, "我明天就走"))
        self.assertEqual(self.doc["panels"][0]["original_order"], 2)
        out.discard()
        self.assertTrue(Path(middle["image_path"]).is_file())

    def test_interrupted_draft_can_retry_from_validated_batch(self):
        for _ in range(4):
            self.add("")
        def partial(prompt, images):
            items = data(prompt)["rows"]
            refs = data(prompt)["neighbors"]
            self.assertEqual(len(refs), 1)
            self.assertEqual(refs[0]["side"], "上一格" if items[0]["number"] == 5 else "下一格")
            self.assertEqual(refs[0]["image"], len(images))
            if items[0]["number"] == 5 and self.client.request.call_count == 2:
                raise AntigravityError("模拟中断")
            return dict(panels=[dict(id=p["id"], role="主镜", text="测试", confidence=.9) for p in items])
        self.client.request.side_effect = partial
        with self.assertRaises(AntigravityError):
            self.run_job(stage="draft")
        self.assertEqual(self.doc["panels"][1]["text"], "")
        result = self.run_job(stage="draft")
        self.assertEqual((result.calls, result.hits), (1, 1))
        self.assertEqual(result.project["panels"][0]["text"], "星星\n月亮")

    def test_three_algorithms_are_independent_choices(self):
        self.add()
        self.add()
        before = copy.deepcopy(self.doc)
        with self.assertRaises(ValueError):
            self.run_job(edit_variant="compare")
        for variant in ("dev", "v2", "fusion"):
            out = self.run_job(edit_variant=variant)
            doc = out.project
            self.assertEqual(self.doc, before)
            self.assertFalse(hasattr(out, "variants"))
            self.assertEqual(doc["smart_direction"]["edit_variant"], variant)
            self.assertEqual([p["id"] for p in doc["panels"]], out.ids)
            self.assertEqual([p["text"] for p in doc["panels"]], [p["text"] for p in self.doc["panels"]])
            for p in doc["panels"]:
                cuts = motion_segments(p, 400, 1400, 4., "4:3")
                self.assertEqual(len(cuts), 1 if variant=="v2" else 2)
                self.assertEqual(p["direction_plan"].get("boss_style", False), variant != "dev")
            if variant == "v2":
                self.assertEqual([p["keyframe"] for p in doc["panels"][:2]], ["fast_slam_zoom", "fast_drop_y"])
                self.assertEqual(doc["panels"][1]["transition"], "放射")
                self.assertEqual(out.calls, 0)
        # The regular and fusion catalogs differ. V2 itself remains fully offline.
        self.assertEqual(self.client.request.call_count, 2)

    def test_transition_sides_never_exceed_source(self):
        from engines.smart_director import transition_sides
        for unit, ticks in ((1000000, 533333), (1000000, 533335), (24, 7)):
            a, b, split = transition_sides({"duration": ticks/unit}, unit, unit, unit)
            self.assertEqual(a+b, ticks)
            self.assertLessEqual(split+b, ticks)

    def test_v2_no_ai_and_manual_settings_remain_locked(self):
        self.row.update(direction_locks=["keyframe","effect"], keyframe="down", effect="震动")
        with patch("engines.direction_job.CodexClient", side_effect=AssertionError), \
                patch("engines.direction_job.auto_direct_panels", side_effect=AssertionError):
            out = run_direction(self.doc, self.directory, dict(SETTINGS, platform="codex", edit_variant="v2"))
        self.assertFalse(out.calls)
        row=out.project["panels"][0]
        self.assertEqual((row["effect"], row["keyframe"]), ("震动", "down"))
        self.assertEqual(len(motion_segments(row, 400, 1400, 4., "4:3")), 1)

    def test_v2_keeps_short_cues_and_original_order(self):
        self.row.update(duration=.4, duration_source="subtitle", caption_cues=[])
        self.add()
        self.add()
        for p in self.doc["panels"]:
            Image.new("RGB",(600,320),"green").save(p["image_path"])
        out = self.run_job(edit_variant="v2", ai=False)
        panels = out.project["panels"]
        self.assertEqual(panels[1]["keyframe"], "fast_whip_x")
        self.assertEqual(len(motion_segments(panels[0],600,320,.4,"4:3")), 1)
        one = run_direction(self.doc, self.directory, dict(SETTINGS, edit_variant="v2"),
                            selected_id=panels[1]["id"])
        self.assertEqual(one.project["panels"][1]["keyframe"], panels[1]["keyframe"])
        self.assertEqual(one.project["panels"][0], self.row)

    def test_codex_dispatch_default_then_explicit_model_and_boss_review(self):
        from engines.boss_style import SOUNDS
        with patch("engines.direction_job.CodexClient", return_value=self.client) as factory, \
                patch("engines.direction_job.AntigravityClient", side_effect=AssertionError):
            settings = dict(SETTINGS, platform="codex", model="默认", stage="draft")
            self.client.request.side_effect = lambda *_: {"panels": [
                dict(id=self.row["id"], role="主镜", text="初稿", confidence=.99)]}
            out = run_direction(self.doc, self.directory, settings)
            factory.assert_called_once_with(model="", cancelled=None)
            self.assertEqual(out.project["panels"][0]["text"], self.row["text"])
            def answer_boss(prompt, images):
                if "任务为复核" in prompt:
                    return dict(verdict="修正", camera=answer(self.row)["camera"])
                self.assertTrue(set(data(prompt)["catalog"]["sfx"].values()) <= set(SOUNDS))
                return {"panels": [dict(answer(self.row), needs_review=True,
                                        camera=[dict(cue=1, region=1, motion="push")])]}
            self.client.request.side_effect = answer_boss
            settings.update(stage="final", model="from-cli", boss_style=True, review=True)
            out = run_direction(self.doc, self.directory, settings)
            factory.assert_called_with(model="from-cli", cancelled=None)
            plan = out.project["panels"][0]["direction_plan"]
            self.assertTrue(plan["boss_style"])
            self.assertEqual(len(plan["cues"]), 2)
            self.assertEqual([s["start"] for s in plan["segments"]], [0., 2.125])
            self.assertIn("已调整", out.project["panels"][0]["framing_review"])

    def test_review_uses_rendered_cue_crops(self):
        def response(prompt, images):
            if "任务为复核" in prompt:
                self.assertEqual(len(images), 3)
                with Image.open(io.BytesIO(images[2])) as crop:
                    self.assertAlmostEqual(crop.width / crop.height, 4/3, delta=.02)
                return {"verdict": "通过"}
            return {"panels": [dict(answer(self.row), needs_review=True)]}
        self.client.request.side_effect = response
        row = self.run_job(review=True).project["panels"][0]
        self.assertFalse(row["framing_review"])
        self.assertEqual(self.client.request.call_count, 2)

    def test_cancel_does_not_change_project(self):
        with self.assertRaises(InterruptedError):
            run_direction(self.doc, self.directory, SETTINGS, cancelled=lambda: True, client=self.client)
        self.client.request.assert_not_called()
        self.assertNotIn("direction_plan", self.row)
