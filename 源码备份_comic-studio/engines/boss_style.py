"""Optional V2 editing pass. Work only on the pending direction result, in display order."""
from engines.direction_plan import TRACKS, rebind_plan, viewport
from engines.smart_director import ASPECT_MAP, get_sfx_file_path, load_jianying_templates
from engines.shot_direction import mark

SOUNDS = ("咚_重音震惊", "预设_轻甩入", "呼_甩镜", "预设_轻转折", "冲击转场", "唰_闪切", "拍打_打脸")
PAIRS = (("up", "down"), ("right", "left"), ("zoom_in", "zoom_out"))


def is_boss(panel):
    plan = panel.get("direction_plan")
    return isinstance(plan, dict) and plan.get("boss_style") is True


def sound_volume(panel, info, default):
    if not is_boss(panel) or "sfx" in (panel.get("direction_locks") or []):
        return default
    raw = float((info or {}).get("volume") or 1.)
    return round(max(.42, min(.52, raw*.42)), 2) if raw > .60 else raw


def _movement(panel, aspect, mode, focus, duration, speed):
    w, h = panel["width"], panel["height"]
    cw, ch = ASPECT_MAP[aspect]
    fit = min(cw/w, ch/h)
    cover = max(cw/w, ch/h) / fit
    ratios = (w*fit/cw, h*fit/ch)
    fx, fy = focus
    center = (1-2*fx, 2*fy-1)
    snap = min(.13, duration*.22)

    def pose(time, scale):
        xy = []
        for axis in range(2):
            extent = scale*ratios[axis]
            limit = max(0., extent - 1.004)
            xy.append(max(-limit, min(limit, center[axis]*extent)))
        return [time, *xy, scale, scale]

    if mode == "fast_slam_zoom":
        mid = 1.24*cover
        # Very tall strips already need more than 5x to cover the canvas.
        start = max(mid, min(16., max(5., mid*2.35)))
        end = max(1.06*cover, mid - .055*speed*(duration-snap))
        poses = [pose(0., start), pose(snap, mid), pose(duration, end)]
    elif mode in PAIRS[2]:
        low = 1.06*cover
        high = low + min(.38*cover, max(.11*cover, .055*speed*duration))
        a, b = (low, high) if mode == "zoom_in" else (high, low)
        poses = [pose(0., a), pose(duration, b)]
    else:
        axis = int(mode in ("up", "down", "fast_drop_y"))
        velocity = (.065, .085)[axis]*speed
        fast = mode.startswith("fast_")
        travel = min((.90, 1.05)[axis], velocity*duration)
        scale = (cover*(1.24 if axis else 1.38) if fast else
                 max(1.12*cover, (1.004+travel/1.80)/ratios[axis]))
        point = pose(0., scale)
        anchor = point[axis+1]
        # Bound both endpoints, including the initial whip, to the current subject.
        extent = ratios[axis]*scale
        subject = center[axis]*extent
        lo = max(1.004-extent, subject-.98)
        hi = min(extent-1.004, subject+.98)
        if lo > hi:
            lo = hi = anchor
        if fast:
            sign = -1 if anchor < (hi+lo)/2 else 1
            jump = min(.65, (hi-lo)*.62)
            drift = min(.28, velocity*1.15*(duration-snap), hi-lo-jump)
            mid = (max(lo+drift, min(anchor, hi-jump)) if sign < 0 else
                   max(lo+jump, min(anchor, hi-drift)))
            values = [(0., mid-sign*jump), (snap, mid), (duration, mid+sign*drift)]
        else:
            span = min(travel, hi-lo)
            first = max(lo, min(anchor-span/2, hi-span))
            last = first+span
            if mode in ("down", "left"):
                first, last = last, first
            values = [(0., first), (duration, last)]
        poses = []
        for time, value in values:
            sample = pose(time, scale)
            sample[axis+1] = value
            poses.append(sample)
    tracks = [dict(property_type=key, points=[[p[0], p[i]] for p in poses])
              for i, key in enumerate(TRACKS, 1)]
    return dict(scale=poses[0][3], tx=poses[0][1], ty=poses[0][2], keyframes=tracks)


def _remember(segments, previous):
    for seg in segments:
        mode = seg["mode"]
        if mode in ("fast_drop_y", "fast_whip_x"):
            axis = int(mode == "fast_whip_x")
            name = TRACKS[1-axis]
            pts = next((k["points"] for k in seg["motion"]["keyframes"]
                        if k["property_type"] == name), [])
            if len(pts) > 1:
                previous[axis] = PAIRS[axis][int(pts[-1][1] < pts[0][1])]
        for axis, pair in enumerate(PAIRS):
            if mode in pair:
                previous[axis] = mode


def _set_camera(panel, number, options, previous):
    plan = panel["direction_plan"]
    segments = plan["segments"]
    if (len(segments) != 1 or "keyframe" in (panel.get("direction_locks") or [])
            or panel.get("subject_override")):
        return
    seg = segments[0]
    if seg["mode"] == "none" and seg["motion"]["keyframes"]:
        return  # A semantic action follows two different anchors.
    ar = panel["width"]/panel["height"]
    axis = 0 if ar < 1.18 else 1 if ar > 1.28 else 2
    a, b = PAIRS[axis]
    mode = b if previous.get(axis) == a else a
    fast = options.get("fast_frame_density", .1) > 0
    if fast and number == 0:
        mode = "fast_slam_zoom"
    elif fast and number == 1:
        mode = "fast_drop_y" if ar <= 1.18 else "fast_whip_x"
    elif fast and seg["mode"].startswith("fast_") and number-previous.get("fast", -100) >= (4 if number < 15 else 6):
        mode = seg["mode"]
    aspect = plan["aspect"]
    box = viewport(seg["motion"], 0., panel["width"], panel["height"], aspect)
    focus = ((box[0]+box[2])/2, (box[1]+box[3])/2)
    motion = _movement(panel, aspect, mode, focus, seg["end"], options.get("speed_scale", 1.))
    plan["segments"] = [dict(seg, mode=mode, motion=motion)]
    panel.update(keyframe=mode, motion_plan=motion)
    if not rebind_plan(panel, aspect):
        raise ValueError("编排素材已变化，请重新核对原图。")


def _sound(panel, number, previous, catalog):
    events = panel["direction_plan"].setdefault("events", {})
    by_label = {catalog[k]["label"]: k for k in SOUNDS if k in catalog}
    if number < 2:
        candidates = [dict(key=SOUNDS[number])]
    elif number-previous.get("sfx", -10) < 3:
        candidates = []
    else:
        candidates = events.get("sfx", [dict(key=panel.get("sfx_key"), label=panel.get("sfx"))])
    chosen = []
    for item in candidates:
        key = item.get("key") or by_label.get(item.get("label"))
        if not key and item.get("label") in SOUNDS:
            key = item["label"]
        if key not in SOUNDS or key not in catalog:
            continue
        if not get_sfx_file_path(key)[0]:
            mark(panel, "本机缺少音效 " + catalog[key]["label"])
            continue
        start = item.get("time", 0.)
        length = min(panel["direction_plan"]["duration"]-start, item.get("duration", catalog[key]["duration"]))
        if length > 0:
            chosen.append(dict(key=key, label=catalog[key]["label"], time=start, duration=length))
    events["sfx"] = chosen
    panel["sfx"] = chosen[0]["label"] if chosen else "无"
    panel["sfx_key"] = chosen[0]["key"] if chosen else ""
    if chosen:
        previous["sfx"] = number


def apply_boss_style(project, selected_ids, options):
    """Apply V2 in place after guidance. Never change ids, cue boundaries, text or row order."""
    if not options.get("boss_style"):
        return
    selected = set(selected_ids) if selected_ids is not None else None
    previous = {}
    catalog = load_jianying_templates()["sfx_catalog"]
    for number, panel in enumerate(p for p in project["panels"] if p.get("image_path")):
        plan = panel.get("direction_plan") or {}
        segments = plan.get("segments") or []
        if (segments and not panel.get("jianying_motion")
                and (selected is None or panel["id"] in selected)):
            _set_camera(panel, number, options, previous)
            plan = panel["direction_plan"]
            plan["boss_style"] = True
            locks = panel.get("direction_locks") or []
            if options.get("enable_sfx", True) and "sfx" not in locks:
                _sound(panel, number, previous, catalog)
            for kind, toggle, opening in (("effect", "enable_fx", "震动+幻影 II"),
                                          ("transition", "enable_transitions", "放射")):
                if not options.get(toggle, True) or kind in locks:
                    continue
                if number == 1 or number == 0 or number-previous.get(kind, -10) < 4:
                    panel[kind] = opening if number == 1 else "无"
                    if kind == "effect":
                        plan.setdefault("events", {})["effect"] = [
                            dict(label=opening, key=opening, time=0., duration=min(.67, plan["duration"]))
                        ] if number == 1 else []
        segments = plan.get("segments") or []
        _remember(segments, previous)
        if any(s["mode"].startswith("fast_") for s in segments):
            previous["fast"] = number
        for kind in ("effect", "transition", "sfx"):
            if panel.get(kind) not in (None, "", "无", "点击选择"):
                previous[kind] = number
