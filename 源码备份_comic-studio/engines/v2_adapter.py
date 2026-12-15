"""Bridge the V2 single-shot algorithm to the editor's non-destructive timeline."""
from pathlib import Path

from engines import v2_baseline
from engines.direction_plan import TRACKS, install_plan, motion_segments, timed_events
from engines.shot_direction import mark
from engines.smart_director import get_sfx_file_path


def _align(motion, duration):
    # V2's whip has two scale points and three position points. Insert points on
    # existing lines so the editor's four tracks share the same native timestamps.
    tracks = {track["property_type"]: track["points"] for track in motion["keyframes"]}
    if not tracks:
        return motion
    times = sorted({t for points in tracks.values() for t, _ in points})
    def value(points, t):
        for (a, x), (b, y) in zip(points, points[1:]):
            if t <= b:
                return x if t == a else y if t == b else x+(y-x)*(t-a)/(b-a)
        return points[-1][1]
    # The original script uses a 0.6 s floor. Keep shorter user cues intact.
    ratio = duration / times[-1]
    aligned = [{"property_type": name, "points": [[t*ratio, value(tracks[name], t)] for t in times]}
               for name in TRACKS]
    x, y, scale, _ = [track["points"][0][1] for track in aligned]
    return dict(tx=x, ty=y, scale=scale, keyframes=aligned)


def direct_v2(project, selected, options, cues, check, progress):
    aspect = options["aspect"]
    originals = [p for p in project["panels"] if p.get("image_path") and Path(p["image_path"]).is_file()]
    calculated = []
    def inputs():
        for i, p in enumerate(originals, 1):
            check()
            progress("V2 编排", i, len(originals))
            row = {k: p.get(k) for k in ("image_path", "text", "duration")}
            calculated.append(row)
            yield row
            if len(selected) == 1 and p["id"] in selected:
                break
    v2_baseline.auto_direct_panels(inputs(), aspect, options["speed_scale"], options["fast_frame_density"])
    for p, v2 in zip(originals, calculated):
        check()
        if p["id"] not in selected:
            continue
        if not options["preserve_manual"]:
            for k in ("direction_locks", "jianying_motion", "subject_override"):
                p.pop(k, None)
        if p.get("jianying_motion"):
            continue
        locks = p.get("direction_locks") or []
        duration = p["duration"]
        events = {}
        for field, flag in (("effect", "enable_fx"), ("transition", "enable_transitions"), ("sfx", "enable_sfx")):
            if field in locks or not options[flag]:
                previous = timed_events(p, duration, field)
                if previous is not None:
                    events[field] = previous
                continue
            p[field] = v2[field]
            if field == "sfx":
                p["sfx_key"] = v2["sfx_key"]
        p.update(width=v2["width"], height=v2["height"], framing_review="")
        if "sfx" not in locks and options["enable_sfx"] and p["sfx_key"]:
            path, info = get_sfx_file_path(p["sfx_key"])
            events["sfx"] = []
            if path:
                start = max(0., float(info.get("offset_sec") or 0))
                if start < duration:
                    events["sfx"].append(dict(key=p["sfx_key"], label=p["sfx"], time=start,
                                              duration=min(duration-start, float(info.get("duration") or 1.2))))
            else:
                mark(p, "本机缺少音效 " + p["sfx"])
        manual = "keyframe" in locks or p.get("subject_override")
        saved = motion_segments(p, p["width"], p["height"], duration, aspect) if manual else []
        if not saved:
            mode = (p.get("keyframe") or "none") if "keyframe" in locks else v2["keyframe"]
            focus = p.get("subject_override") or (v2["subject_fx"], v2["subject_fy"])
            if not options["enable_subject"] and not manual:
                focus = (.5, .5)
            motion = v2["motion_plan"]
            if manual or not options["enable_subject"]:
                motion = v2_baseline.compute_panel_keyframes(p["width"], p["height"], duration, mode,
                                                             aspect, *focus, options["speed_scale"])
            p.update(subject_fx=focus[0], subject_fy=focus[1], keyframe=mode,
                     track_subject=bool(options["enable_subject"]))
            saved = [dict(start=0., end=duration, mode=mode, motion=_align(motion, duration))]
        install_plan(p, aspect, saved, events)
        p["direction_plan"].update(cues=cues[p["id"]], boss_style=True, edit_variant="v2")
        if not motion_segments(p, p["width"], p["height"], duration, aspect):
            raise ValueError("V2 运镜超出当前画面或时长，请核对分镜。")
