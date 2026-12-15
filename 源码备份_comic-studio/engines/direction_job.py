"""Run the two editorial stages on a private copy. The GUI owns the final commit."""
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from engines.antigravity_client import AntigravityClient, AntigravityError, VisionError
from engines.codex_client import CodexClient
from engines.boss_style import SOUNDS, apply_boss_style
from engines.captions import panel_cues
from engines.direction_plan import frame_at, image_hash, install_plan, motion_segments, timed_events
from engines.shot_candidates import analyze_shot
from engines.shot_direction import apply_guidance, compile_camera, mark, media_catalog, padded_crop
from engines.shot_sources import FULL, apply_crop, box_pixels, regions, source_path
from engines.smart_director import auto_direct_panels
from engines.vision_analysis import BATCH, REVIEW, VisionSession, jpeg
from engines.v2_adapter import direct_v2

VARIANTS = {"dev": "开发版", "v2": "V2 版", "fusion": "融合升级版"}


@dataclass
class DirectionResult:
    project: dict
    ids: list
    created: list = field(default_factory=list)
    cues: dict = field(default_factory=dict)
    warning: str = ""
    calls: int = 0
    hits: int = 0

    def discard(self):
        for path in self.created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        self.created.clear()


def _review(session, panel, cues, settings):
    aspect = settings["aspect"]
    iw, ih = panel["width"], panel["height"]
    segments = motion_segments(panel, iw, ih, panel["duration"], aspect)
    if not segments or not cues:
        return
    with Image.open(source_path(session.directory, panel)) as source:
        images = [jpeg(source, 1200)]
    with Image.open(source_path(session.directory, panel, original=False)) as image:
        for cue in cues[:8]:
            rect = frame_at(segments, cue["start"], iw, ih, aspect)
            images.append(jpeg(image.crop(box_pixels(rect, image.size)), 600))
    def validate(obj):
        if obj.get("verdict") not in ("通过", "修正", "待核"):
            raise ValueError
        if obj["verdict"] == "修正":
            camera = obj.get("camera")
            if not isinstance(camera, list) or not 1 <= len(camera) <= 48 or not all(isinstance(c, dict) for c in camera):
                raise ValueError
        return obj
    response = session.request(REVIEW, {"cues": cues[:8], "regions": panel.get("focus_regions", [])},
                               images, validate)
    if response["verdict"] == "通过" and len(cues) <= 8:
        panel["framing_review"] = ""
    elif (response["verdict"] == "修正" and len(cues) <= 8 and not panel.get("subject_override")
          and not panel.get("jianying_motion") and "keyframe" not in (panel.get("direction_locks") or [])):
        fixed = compile_camera(panel, cues, response["camera"], aspect, settings["speed_scale"],
                               settings["multi"], settings["fast_frame_density"] > 0)
        if fixed:
            panel["keyframe"] = fixed[0]["mode"]
            previous = panel["direction_plan"]
            install_plan(panel, aspect, fixed, previous["events"])
            for key in ("cues", "boss_style", "edit_variant"):
                if key in previous:
                    panel["direction_plan"][key] = previous[key]
            panel["framing_review"] = "已调整，请核对"
    else:
        mark(panel, "请核对字幕与画面")


def _draft(panel, answer, index, result, directory, settings):
    if answer is None:
        return
    human = bool((panel.get("text") or "").strip() or panel.get("audio_rel") or
                 panel.get("caption_cues") or panel.get("duration_source") in ("subtitle", "voice"))
    panel.setdefault("original_order", index+1)
    panel.pop("draft_regions", None)
    panel.update(focus_regions=answer["regions"], shot_note=answer["note"])
    if not human:
        panel.update(text=answer["text"], shot_role=answer["role"])
        if answer["anchor"]:
            panel["shot_anchor"] = answer["anchor"]
        else:
            panel.pop("shot_anchor", None)
    if answer["needs_review"] or answer["confidence"] < .7 or answer["role"] == "待核":
        mark(panel, answer["note"] or "初稿待核")
        return
    # Never silently replace an existing retouch, voice-aligned shot, chosen
    # composition, or a working image from an older edit of this storyboard.
    if (not settings["crop"] or human or panel.get("source_manual") or panel.get("direction_locks")
            or panel.get("subject_override") or panel.get("jianying_motion") or panel.get("motion_plan")
            or panel.get("upscaled") or panel.get("cleanup_revision") or panel.get("backup_rel")
            or answer["role"] in ("建议删", "空文案")):
        return
    original = source_path(directory, panel)
    with Image.open(original) as im:
        box = padded_crop(answer["crop"], answer["regions"], im.size, settings["aspect"])
    if box:
        panel["source_image_id"] = image_hash(original)
        apply_crop(panel, directory, box, result.created)


def _cues(project, result, master, ffmpeg):
    offset = 0.
    for panel in project["panels"]:
        if not any(panel.get(k) for k in ("text", "image_path", "audio_path")):
            continue
        offset += max(0., float(panel.get("gap_before") or 0.))
        dur = float(panel.get("duration") or project.get("default_duration") or 3.5)
        if dur == 3.5 and not panel.get("duration_source") and not panel.get("audio_path"):
            dur = float(project.get("default_duration") or dur)
        if panel["id"] in result.ids:
            panel["duration"] = dur
            result.cues[panel["id"]] = panel_cues(panel, dur, master, offset, ffmpeg)
        offset += dur


def _run(result, directory, options, master, ffmpeg, session, progress):
    project = result.project
    draft = options["stage"] == "draft"
    selected = set(result.ids)
    indexed = [(i, p) for i, p in enumerate(project["panels"]) if p["id"] in selected]
    total = len(indexed)
    catalog = media_catalog() if not draft and session.client else {}
    if catalog and options.get("boss_style"):
        catalog["sfx"] = {label: key for label, key in catalog["sfx"].items() if key in SOUNDS}
    aspect = options["aspect"]
    variant = options.get("edit_variant")
    if not draft:
        progress("读取配音与字幕", 0, total)
        _cues(project, result, master, ffmpeg)
        session.check()
        original = {i: deepcopy(p) for i, p in indexed}
        def local_done(n):
            session.check()
            progress("本地取景", n, total)
        keys = ("aspect", "speed_scale", "enable_subject", "fast_frame_density",
                "enable_fx", "enable_transitions", "enable_sfx", "preserve_manual")
        common = {k: options[k] for k in keys}
        if not options.get("single"):
            project["smart_direction"] = dict(common, edit_variant="dev")
        if variant == "v2":
            direct_v2(project, selected, options, result.cues, session.check, progress)
            if not options.get("single"):
                project["smart_direction"].update(edit_variant="v2", boss_style=True)
            session.check()
            return
        auto_direct_panels(project["panels"], selected_ids=selected, progress_cb=local_done, **common)
    context = ""
    if session.client and not draft and total > BATCH:
        progress("梳理整集剧情", 0, total)
        try:
            context = session.context([{"index": i+1, "text": p.get("text", "")} for i, p in indexed])
        except VisionError as exc:
            result.warning = str(exc)
    recent = {}
    preserved = set()
    pending_review = []
    for start in range(0, total, BATCH):
        session.check()
        batch = indexed[start:start+BATCH]
        answers = {}
        if session.client and not result.warning:
            rows = [dict(id=p["id"], number=i+1, text=p.get("text", ""), cues=result.cues.get(p["id"], []),
                         rect=p.get("source_rect") or FULL,
                         regions=regions(p.get("draft_regions", p.get("focus_regions"))))
                    for i, p in batch]
            progress("连续读图与初稿" if draft else "按字幕匹配画面", start, total)
            try:
                neighbors = []
                if start:
                    neighbors.append(("上一格", indexed[start-1][1]))
                if start + len(batch) < total:
                    neighbors.append(("下一格", indexed[start+len(batch)][1]))
                answers = session.analyze([p for _, p in batch], rows, draft,
                                          context, aspect, catalog, neighbors)
            except VisionError as exc:
                result.warning = str(exc)
            if draft and answers:
                context = "\n".join(item["text"] for item in answers.values() if item["text"])[-300:]
        for pos, (i, panel) in enumerate(batch, start+1):
            session.check()
            pid = panel["id"]
            answer = answers.get(pid)
            if draft:
                if answer is None:
                    break
                _draft(panel, answer, i, result, directory, options)
            else:
                before = original[i]
                if result.warning and not answer and (before.get("direction_plan") or before.get("motion_plan")):
                    panel.clear()
                    panel.update(before)
                    preserved.add(pid)
                    mark(panel, "分析中断，保留原编排")
                    continue
                if not panel.get("focus_regions") and not answer and options["enable_subject"]:
                    with Image.open(panel["image_path"]) as im:
                        if im.height > 1.35*im.width and panel.get("source_rect", FULL) == FULL:
                            panel["focus_regions"] = analyze_shot(im, aspect)["regions"]
                cues = result.cues[pid]
                if answer and not panel.get("jianying_motion"):
                    # Output regions are editor data, never new inputs to the same cached request.
                    panel.setdefault("draft_regions", regions(before.get("focus_regions")))
                apply_guidance(panel, answer, cues, options, catalog, recent, i)
                if result.warning and not answer:
                    mark(panel, "使用本地编排")
                if answer and options["review"] and panel.get("framing_review") and not result.warning:
                    pending_review.append((panel, panel["framing_review"]))
                plan = panel.get("direction_plan")
                if plan and not panel.get("jianying_motion"):
                    plan["cues"] = cues
                    for kind, flag in (("effect", "enable_fx"), ("sfx", "enable_sfx")):
                        if not options[flag]:
                            existing = timed_events(before, panel["duration"], kind)
                            if existing is not None:
                                plan["events"][kind] = existing
            progress("整理结果", pos, total)
        if draft and result.warning:
            # Keep only validated caches. Partial narration must never shift rows.
            session.check()
            raise AntigravityError(result.warning + " 初稿未写入，重新分析可复用已完成的批次。")
    if not draft and options.get("boss_style"):
        session.check()
        apply_boss_style(project, selected - preserved, options)
        if not options.get("single"):
            project["smart_direction"].update(edit_variant="fusion", boss_style=True)
    # Evaluate the actual styled frames. A corrected camera takes precedence over
    # the opening preset, without clearing later diagnostics (e.g. missing sound).
    for pos, (panel, framing) in enumerate(pending_review, 1):
        if result.warning:
            break
        session.check()
        progress("复核实际取景", pos, len(pending_review))
        extra = panel["framing_review"].removeprefix(framing).removeprefix(" · ")
        try:
            _review(session, panel, result.cues[panel["id"]], options)
            if extra and extra not in panel["framing_review"]:
                mark(panel, extra)
        except VisionError as exc:
            result.warning = str(exc)
            mark(panel, "复核中断")
    result.calls, result.hits = session.calls, session.hits
    session.check()


def run_direction(project, directory, settings, *, selected_id=None, master=None, ffmpeg=None,
                  progress=lambda *args: None, cancelled=None, client=None):
    """Run from a worker. Never mutate the live project object or remove a source file."""
    if settings["stage"] == "final" and "edit_variant" in settings:
        variant = settings["edit_variant"]
        if variant not in VARIANTS:
            raise ValueError("请选择剪辑方案。")
        settings = dict(settings, boss_style=variant == "fusion")
        if variant == "v2":
            settings.update(ai=False, review=False)
    copied = deepcopy(project)
    ids = [p["id"] for p in copied["panels"] if p.get("image_path") and Path(p["image_path"]).is_file()
           and (selected_id is None or p["id"] == selected_id)]
    if not ids:
        raise ValueError("当前范围内没有可用的分镜图片。")
    if selected_id is not None and settings["stage"] == "final":
        aspect = (project.get("smart_direction") or {}).get("aspect", "4:3")
        settings = dict(settings, single=True, aspect=aspect)
    if settings["stage"] == "draft" and not settings["ai"]:
        raise ValueError("生成初稿需要选择 AI 平台。")
    platform = settings.get("platform", "agy") if settings["ai"] else ""
    model = (settings.get("model") or "").strip()
    if model == "默认":
        model = ""
    if settings["ai"] and client is None:
        factory = {"agy": AntigravityClient, "codex": CodexClient}.get(platform)
        if not factory:
            raise ValueError("请选择可用的 AI 平台。")
        client = factory(model=model, cancelled=cancelled)
    session = VisionSession(client if settings["ai"] else None, directory, model, cancelled, platform)
    result = DirectionResult(copied, ids)
    try:
        _run(result, Path(directory), settings, master, ffmpeg, session, progress)
        return result
    except Exception:
        result.discard()
        raise
