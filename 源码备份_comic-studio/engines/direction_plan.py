"""One time base for the editor, the frame inspector and both exporters."""
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path

from engines.smart_director import ASPECT_MAP, compute_panel_keyframes

MODES = {"hold": "none", "push": "zoom_in", "pull": "zoom_out", "cut": "none",
         "follow": "none", "action": "none", "fast": "fast_slam_zoom",
         **{name: name for name in ("up", "down", "left", "right", "zoom_in", "zoom_out",
                                    "none", "fast_slam_zoom", "fast_whip_x", "fast_drop_y")}}
TRACKS = ("KFTypePositionX", "KFTypePositionY", "KFTypeScaleX", "KFTypeScaleY")
INVALID = (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, OSError)


@lru_cache(maxsize=2048)
def _file_hash(name, identity):
    with open(name, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def image_hash(path):
    path = Path(path).absolute()
    stat = path.stat()
    return _file_hash(str(path), (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino))


def _edit_fields(panel):
    fields = ("text", "caption_cues", "caption_source_text", "audio_duration",
              "keyframe", "subject_override", "track_subject")
    return [panel.get(k) for k in fields]


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def needs_replan(panel):
    """Check edits without re-reading media files on the UI thread."""
    plan = panel.get("direction_plan")
    if not plan:
        return False
    try:
        return (plan.get("edit_hash") != _digest(_edit_fields(panel))
                or abs(plan["duration"] - float(panel.get("duration") or 3.5)) > .0015)
    except INVALID:
        return True


def _basis(panel):
    # Changes to text, cue times, voice or pixels invalidate only this row. A moved
    # project retains the plan because no absolute path or drive name is persisted.
    data = _edit_fields(panel)
    data.append(image_hash(panel["image_path"]))
    audio = panel.get("audio_path")
    data.append(image_hash(audio) if audio and Path(audio).is_file() else None)
    return _digest(data)


def rebind_plan(panel, aspect):
    plan = panel.get("direction_plan")
    if not isinstance(plan, dict) or plan.get("version") != 1 or aspect not in ASPECT_MAP:
        return False
    try:
        plan = dict(plan, basis=_basis(panel), edit_hash=_digest(_edit_fields(panel)),
                    aspect=aspect, width=int(panel["width"]),
                    height=int(panel["height"]), duration=float(panel.get("duration") or 3.5))
    except INVALID:
        return False
    panel["direction_plan"] = plan
    return True


def _num(x):
    return type(x) in (float, int) and math.isfinite(x)


def _live(panel, duration):
    plan = panel.get("direction_plan")
    if (isinstance(plan, dict) and plan.get("version") == 1 and _num(plan.get("duration"))
            and _num(duration) and duration > 0 and abs(plan["duration"] - duration) <= .0015
            and plan.get("basis") == _basis(panel)):
        return plan
    return {}


def _valid_motion(motion, duration, iw, ih, aspect, slam=False):
    if not isinstance(motion, dict) or not all(_num(motion.get(k)) for k in ("scale", "tx", "ty")):
        return False
    cw, ch = ASPECT_MAP[aspect]
    fit = min(cw/iw, ch/ih)
    cover = max(cw/iw, ch/ih) / fit
    # Only the V2 opening zoom may start at 5x on an almost canvas-shaped image.
    limit = max(5., cover * 4) if slam else cover * 4
    def safe(x, y, scale):
        return (cover - 1e-5 <= scale <= limit
                and abs(x) <= iw*fit*scale/cw - 1 + 1e-5
                and abs(y) <= ih*fit*scale/ch - 1 + 1e-5)
    if not safe(motion["tx"], motion["ty"], motion["scale"]):
        return False
    tracks = motion["keyframes"]
    if not isinstance(tracks, list) or len(tracks) not in (0, 4):
        return False
    if not tracks:
        return True
    series = {t["property_type"]: t["points"] for t in tracks}
    if set(series) != set(TRACKS):
        return False
    xs, ys, scales, sy = [series[key] for key in TRACKS]
    if not 1 <= len(xs) <= 128 or not len(xs) == len(ys) == len(scales) == len(sy):
        return False
    last = -1.
    for row in zip(xs, ys, scales, sy):
        if not all(len(p) == 2 and _num(p[0]) and _num(p[1]) and p[0] == row[0][0] for p in row):
            return False
        t = row[0][0]
        if not last < t <= duration + .0015 or t < 0 or row[2][1] != row[3][1]:
            return False
        if not safe(row[0][1], row[1][1], row[2][1]):
            return False
        last = t
    return True


def motion_segments(panel, iw, ih, duration, aspect):
    """Return a complete, checked partition or let the caller use its legacy path."""
    if panel.get("jianying_motion") or not iw or not ih or aspect not in ASPECT_MAP:
        return []
    try:
        plan = _live(panel, duration)
        if plan.get("aspect") != aspect or plan["width"] != iw or plan["height"] != ih:
            return []
        sections = plan["segments"]
        if not isinstance(sections, list) or not 1 <= len(sections) <= 48:
            return []
        cursor = 0.
        for seg in sections:
            start, end = seg["start"], seg["end"]
            if not (_num(start) and _num(end) and abs(cursor-start) < 1e-6 and end > start >= 0
                    and seg["mode"] in MODES and _valid_motion(
                        seg["motion"], end-start, iw, ih, aspect,
                        slam=plan.get("boss_style") is True and seg["mode"] == "fast_slam_zoom")):
                return []
            cursor = end
        if abs(cursor-duration) > .0015 or duration <= sections[-1]["start"]:
            return []
        return [*sections[:-1], dict(sections[-1], end=duration)]
    except INVALID:
        return []


def timed_events(panel, duration, kind):
    if kind not in ("sfx", "effect") or kind in (panel.get("direction_locks") or []):
        return None
    try:
        events = _live(panel, duration).get("events", {}).get(kind)
        if not isinstance(events, list) or len(events) > 12:
            return None
        for event in events:
            t, length = event["time"], event["duration"]
            if not (_num(t) and _num(length) and 0 <= t < duration and 0 < length <= duration-t+.0015
                    and all(isinstance(event[k], str) and len(event[k]) <= 120 for k in ("key", "label"))):
                return None
        if events and panel.get(kind) != events[0]["label"]:
            return None
        return events
    except INVALID:
        return None


def install_plan(panel, aspect, segments, events=None):
    panel["motion_plan"] = segments[0]["motion"]
    panel["direction_plan"] = {"version": 1, "segments": segments, "events": events or {}}
    if not rebind_plan(panel, aspect):
        panel.pop("direction_plan", None)
        raise ValueError("无法核对分镜素材，请检查图片或音频。")


def camera_segment(panel, start, end, mode, focus, aspect, speed, destination=None):
    iw, ih = panel["width"], panel["height"]
    duration = end - start
    mode = MODES.get(mode, "none")
    motion = compute_panel_keyframes(iw, ih, duration, mode, aspect, *focus, speed)
    if destination:
        final = compute_panel_keyframes(iw, ih, duration, "none", aspect, *destination, speed)
        motion["keyframes"] = [
            {"property_type": track, "points": [[0., motion[field]], [duration, final[field]]]}
            for track, field in zip(TRACKS, ("tx", "ty", "scale", "scale"))]
    return dict(start=start, end=end, mode=mode, motion=motion)


def viewport(motion, seconds, iw, ih, aspect):
    """Normalized crop rectangle at an exact instant, including holds between cues."""
    cw, ch = ASPECT_MAP[aspect]
    values = dict(zip(TRACKS, (motion["tx"], motion["ty"], motion["scale"], motion["scale"])))
    for track in motion["keyframes"]:
        points = track["points"]
        value = points[-1][1]
        for (a, x), (b, y) in zip(points, points[1:]):
            if seconds <= b:
                value = x + (y-x)*max(0., (seconds-a)/(b-a))
                break
        values[track["property_type"]] = value
    x, y, sx, sy = [values[n] for n in TRACKS]
    fit = min(cw/iw, ch/ih)
    w, h = cw/(fit*iw*sx), ch/(fit*ih*sy)
    l, t = (1-w*(1+x))/2, (1-h*(1-y))/2
    return tuple(max(0., min(1., v)) for v in (l, t, l+w, t+h))


def frame_at(segments, seconds, iw, ih, aspect):
    segment = next((s for s in segments if seconds < s["end"]), segments[-1])
    return viewport(segment["motion"], max(0., seconds-segment["start"]), iw, ih, aspect)
