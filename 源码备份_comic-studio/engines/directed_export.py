"""Shared timing for Jianying (microseconds) and local rendering (frames)."""

from engines import direction_plan


def shot_ranges(shots, total, rate):
    """Quantize boundaries only once, assigning any remainder to the last shot."""
    start = 0
    for index, shot in enumerate(shots):
        stop = total if index == len(shots) - 1 else min(total, round(shot["end"] * rate))
        if stop > start:
            yield start, stop - start, shot
            start = stop


def panel_events(panel, duration, kind):
    """An empty list explicitly silences this lane. Only None uses the legacy field."""
    events = direction_plan.timed_events(panel, duration, kind)
    if events is not None:
        for event in events:
            start = max(0.0, event["time"])
            length = min(duration - start, event["duration"])
            if length > 0:
                yield {**event, "time": start, "duration": length, "directed": True}
        return
    label = (panel.get(kind) or "").strip()
    key = (panel.get("sfx_key") or "").strip() if kind == "sfx" else ""
    if key or label not in ("", "点击选择", "无"):
        yield {"time": 0.0, "duration": duration, "label": label, "key": key, "directed": False}


def event_range(event, total, rate, media_duration):
    """Bound the event by the actual asset and by the original panel."""
    start = round(event["time"] * rate)
    stop = round((event["time"] + event["duration"]) * rate)
    length = min(total, stop, start + round(media_duration * rate)) - start
    return start, max(0, length)
