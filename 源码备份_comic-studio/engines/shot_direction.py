"""Compile semantic guidance into bounded camera segments and approved media events."""
import math
import re

from engines.direction_plan import MODES, camera_segment, install_plan, viewport
from engines.shot_sources import FULL, checked_box, local_region, regions
from engines.smart_director import (ASPECT_MAP, get_local_visual, get_sfx_file_path,
                                    load_jianying_templates)

NON_ACTION = re.compile(r"别想|别再|没有|并未|并没|并不|不曾|没能|不许|不要|差点|险些|仿佛|犹如|好像|假如|如果|要是|想象")


def media_catalog():
    tpl = load_jianying_templates()
    names = {}
    for kind, key in (("transition", "transitions"), ("effect", "video_effects")):
        names[kind] = list(tpl.get(key, {}))
        names[kind] += [name for name in tpl["local_visuals"].get(kind, {}) if get_local_visual(kind, name)]
    names["sfx"] = {v["label"]: k for k, v in tpl["sfx_catalog"].items() if get_sfx_file_path(k)[0]}
    return names


def mark(panel, message):
    notes = [p for p in (panel.get("framing_review") or "").split(" · ") if p]
    if message and message not in notes:
        notes.append(message)
    panel["framing_review"] = " · ".join(notes)


def _index(n, items):
    return items[n-1] if type(n) is int and 1 <= n <= len(items) else None


def _subject(subjects, index, rect):
    entry = _index(index, subjects)
    if not entry or entry["kind"] in ("dialogue", "bubble", "title", "advert") or entry["confidence"] < .6:
        return None
    return local_region(entry["box"], rect)


def match_cues(subjects, cues, visible):
    """Names from earlier visual analysis remain useful after script edits."""
    events = []
    for num, cue in enumerate(cues, 1):
        names = [(len(subjects[i-1]["label"]), i) for i in visible
                 if subjects[i-1]["label"] and subjects[i-1]["label"] in cue["text"]]
        if names:
            events.append(dict(cue=num, region=max(names)[1], motion="hold"))
    if not events and len(visible) == 1:
        events = [dict(cue=1, region=next(iter(visible)), motion="push")]
    return events


def compile_camera(panel, cues, instructions, aspect, speed, multi=True, fast=True):
    subjects = regions(panel.get("focus_regions"))
    rect = checked_box(panel.get("source_rect")) or FULL
    duration = float(panel.get("duration") or 3.5)
    actual = cues or [dict(start=0., text="")]
    entries = []
    for event in instructions:
        cue = _index(event.get("cue"), actual)
        focus = _subject(subjects, event.get("region"), rect)
        mode = event.get("motion")
        if not cue or not focus or not isinstance(mode, str) or mode not in MODES:
            mark(panel, "字幕与取景区域需核对")
            continue
        if NON_ACTION.search(cue["text"]) and mode in ("fast", "action", "follow"):
            mode = "hold"
        if MODES[mode].startswith("fast_") and not fast:
            mode = "push"
        if MODES[mode].startswith("fast_"):
            fast = False
        destination = None
        if mode in ("follow", "action") and event.get("to"):
            destination = _subject(subjects, event["to"], rect)
            if not destination:
                mark(panel, "动作终点超出取景")
        start = float(cue["start"])
        if entries and start <= entries[-1][0]:
            mark(panel, "字幕顺序需核对")
            continue
        if entries and (not multi or (entries[-1][1] == focus and mode == entries[-1][2] and not destination)):
            continue
        if entries and (start - entries[-1][0] < .12 or duration-start < .12):
            mark(panel, "字幕间隔过短")
            continue
        entries.append((start if entries else 0., focus, mode, destination))
    if not entries:
        return []
    output = []
    for i, (start, focus, mode, dest) in enumerate(entries):
        end = entries[i+1][0] if i+1 < len(entries) else duration
        if end <= start:
            return []
        seg = camera_segment(panel, start, end, mode, focus, aspect, speed, dest)
        # Keep the requested subject visible at both endpoints. If the requested
        # pan would leave it, hold the composition instead.
        for when, point in ((0., focus), (end-start, dest or focus)):
            l, t, r, b = viewport(seg["motion"], when, panel["width"], panel["height"], aspect)
            if not (l <= point[0] <= r and t <= point[1] <= b):
                seg = camera_segment(panel, start, end, "hold", focus, aspect, speed)
                mark(panel, "重点靠近画面边缘")
                break
        output.append(seg)
    return output


def padded_crop(proposal, subjects, size, aspect):
    """Retain motion headroom. Reject crops through any relevant subject."""
    box = checked_box(proposal)
    if not box or box == FULL:
        return None
    visible = [s for s in subjects if s["kind"] not in ("dialogue", "bubble", "title", "advert")]
    if not visible or any(s["confidence"] < .7 for s in visible):
        return None
    l, t, r, b = box
    for s in visible:
        x, y, xx, yy = s["box"]
        l, t, r, b = min(l, x), min(t, y), max(r, xx), max(b, yy)
    cw, ch = ASPECT_MAP[aspect]
    factor = size[0]*ch/(size[1]*cw)
    width = min(1., max(.55, (r-l)*1.08, (b-t)/factor))
    height = min(1., max((b-t)*1.15, width*factor*1.32))
    left = max(0., min(1.-width, (l+r-width)/2))
    top = max(0., min(1.-height, (t+b-height)/2))
    return [left, top, left+width, top+height]


def _events(panel, cues, kind, candidates, catalog, recent, index):
    length = float(panel.get("duration") or 3.5)
    output = []
    for item in candidates:
        name, start = item.get("label"), item.get("time")
        dur = item.get("duration", .55)
        if (not isinstance(name, str) or name not in catalog[kind] or type(start) not in (int, float)
                or not 0 <= start < length or type(dur) not in (int, float) or not math.isfinite(dur) or dur <= 0):
            mark(panel, "配效素材或时间无效")
            continue
        cue = next((c for c in cues if c["start"] <= start < c["end"]), None)
        if NON_ACTION.search(cue["text"] if cue else panel.get("text") or ""):
            continue
        if index - recent.get((kind, name), -10) == 1:
            continue
        output.append(dict(label=name, key=catalog[kind][name] if kind == "sfx" else name,
                           time=start, duration=min(length-start, dur)))
        recent[kind, name] = index
    output.sort(key=lambda x: x["time"])
    return output[:8]


def apply_guidance(panel, result, cues, options, catalog, recent, index):
    """Respect native tracks, explicit per-property locks and the author's focus point."""
    locks = set(panel.get("direction_locks") or [])
    if panel.get("jianying_motion"):
        return
    authoritative = result is not None and result["confidence"] >= .65
    if result and result.get("regions") and authoritative:
        panel["focus_regions"] = result["regions"]
    subjects = regions(panel.get("focus_regions"))
    # Dialogue and areas outside a manual crop are context, not camera subjects.
    rect = checked_box(panel.get("source_rect")) or FULL
    visible = {i: pt for i in range(1, len(subjects)+1)
               if (pt := _subject(subjects, i, rect)) is not None}
    camera = result["camera"] if authoritative else match_cues(subjects, cues, visible)
    aspect = options["aspect"]
    plan = panel.get("direction_plan") or {}
    segments = plan.get("segments", [])
    if (camera and "keyframe" not in locks and not panel.get("subject_override") and options["enable_subject"]):
        panel["framing_review"] = ""
        density = options["fast_frame_density"]
        allow_fast = density > 0 and index - recent.get("fast", -10000) >= max(2, round(.6/density))
        custom = compile_camera(panel, cues, camera, aspect, options["speed_scale"],
                                options["multi"], allow_fast)
        if custom:
            segments = custom
            panel["keyframe"] = segments[0]["mode"]
        else:
            mark(panel, "未匹配到当前画面")
    elif (len(visible) > 1 and not camera and not panel.get("subject_override")
          and "keyframe" not in locks and options["enable_subject"] and segments):
        # Multiple candidates need attention only when the shot actually leaves
        # one out. A shared composition is already a valid choice.
        for seg in segments:
            for time in (0., seg["end"] - seg["start"]):
                l, t, r, b = viewport(seg["motion"], time, panel["width"], panel["height"], aspect)
                if any(not (l <= x <= r and t <= y <= b) for x, y in visible.values()):
                    mark(panel, "多主体需核对")
    if any(seg["mode"].startswith("fast_") for seg in segments):
        recent["fast"] = index
    if authoritative and options["enable_subject"] and not camera and not panel.get("subject_override") and "keyframe" not in locks:
        mark(panel, "缺少取景建议")
    if result and (not authoritative or result.get("needs_review")):
        mark(panel, result.get("note") or "视觉分析置信度低")
    events = {}
    if authoritative:
        for kind, field, toggle in (("effect", "effects", "enable_fx"), ("sfx", "sounds", "enable_sfx")):
            if options[toggle] and kind not in locks:
                data = _events(panel, cues, kind, result[field], catalog, recent, index)
                events[kind] = data
                panel[kind] = data[0]["label"] if data else "无"
                if kind == "sfx":
                    panel["sfx_key"] = data[0]["key"] if data else ""
        if options["enable_transitions"] and "transition" not in locks:
            name = result["transition"]
            if index > 0 and name in catalog["transition"] and index-recent.get(("transition", name), -10) >= 3:
                panel["transition"] = name
                recent["transition", name] = index
            else:
                panel["transition"] = "无"
    if segments:
        install_plan(panel, aspect, segments, events)
