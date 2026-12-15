"""Public interchange fields. Apply the same allowlist on both sides of the ZIP."""
import math
from pathlib import PureWindowsPath
import re
import uuid


class HandoffError(ValueError):
    def __init__(self, issues):
        self.issues = (issues,) if isinstance(issues, str) else tuple(issues)
        super().__init__("\n".join(self.issues))


def _text(value):
    if not isinstance(value, str):
        raise ValueError("应为文字")
    return value


def _label(value):
    value = _text(value)
    if re.match(r"(?i)^(?:[a-z]:[\\/]|[\\/]|(?:https?|file)://)", value.strip()):
        raise ValueError("属性不能包含本地路径或网址")
    return value


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("数值无效")
    return value


def _positive(value):
    if value in (None, ""):
        return 3.5
    if isinstance(value, str):
        value = float(value)
    if _number(value) <= 0:
        raise ValueError("时长必须大于零")
    return value


def _boolean(value):
    if not isinstance(value, bool):
        raise ValueError("应为开关值")
    return value


def _pair(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("坐标无效")
    return [_number(n) for n in value]


# Never forward arbitrary dictionaries from imported drafts or caption providers.
_XY = {"x": _number, "y": _number}
_TRACK = {"property_type": _label, "points": [_pair]}
_NATIVE = {
    "aspect": _label, "duration_us": _number,
    "clip": {"alpha": _number, "rotation": _number, "scale": _XY, "transform": _XY,
             "flip": {"horizontal": _boolean, "vertical": _boolean}},
    "keyframes": [{
        "id": _label, "material_id": _label, "property_type": _label,
        "keyframe_list": [{"id": _label, "curveType": _label, "graphID": _label,
                           "left_control": _XY, "right_control": _XY,
                           "time_offset": _number, "values": [_number]}],
    }],
}
def _box(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("取景范围无效")
    return [_number(v) for v in value]


_MOTION = {"scale": _number, "tx": _number, "ty": _number, "keyframes": [_TRACK]}
_EVENT = {"time": _number, "duration": _number, "label": _label, "key": _label}
_REGION = {"box": _box, "label": _label, "kind": _label, "confidence": _number}
_OPTIONAL = {
    "source_rect": _box, "source_image_id": _label, "source_number": _number,
    "original_order": _number, "focus_regions": [_REGION], "source_manual": _boolean,
    "draft_regions": [_REGION], "shot_role": _label, "shot_note": _label,
    "direction_plan": {
        "boss_style": _boolean, "edit_variant": _label,
        "cues": [{"text": _text, "start": _number, "end": _number}],
        "edit_hash": _label, "basis": _label, "version": _number, "aspect": _label, "width": _number, "height": _number,
        "duration": _number, "segments": [{"start": _number, "end": _number, "mode": _label, "motion": _MOTION}],
        "events": {"effect": [_EVENT], "sfx": [_EVENT]},
    },
    "subject_fx": _number, "subject_fy": _number, "subject_override": _pair,
    "motion_plan": _MOTION,
    "sfx_key": _label, "duration_source": _label, "gap_before": _number,
    "jianying_motion": _NATIVE, "caption_source_text": _text,
    "caption_cues": [{"text": _text, "start": _number, "end": _number}],
    "framing_review": _label, "track_subject": _boolean, "audio_duration": _number,
    "direction_locks": [_label],
}


def _select(value, schema):
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            raise ValueError("属性对象无效")
        return {k: _select(value[k], spec) for k, spec in schema.items() if value.get(k) is not None}
    if isinstance(schema, list):
        if not isinstance(value, (list, tuple)):
            raise ValueError("属性列表无效")
        return [_select(item, schema[0]) for item in value]
    return schema(value)


def public_panel(row):
    data = _select(row, _OPTIONAL)
    data.update(
        id="p_" + uuid.uuid4().hex[:8],
        width=_number(row.get("width") or 0), height=_number(row.get("height") or 0),
        text=_text(row.get("text") or ""), keyframe=_label(row.get("keyframe") or "default"),
        duration=_positive(row.get("duration")), upscaled=bool(row.get("upscaled")),
    )
    for name in ("effect", "transition", "sfx"):
        data[name] = _label(row.get(name) or "点击选择")
    return data


def public_project(project, importing=False):
    if not isinstance(project, dict) or not isinstance(project.get("panels"), list):
        raise HandoffError("交接包缺少有效的分镜列表。")
    name = project.get("name") or ("导入的项目" if importing else "未命名漫剧")
    try:
        data = {"name": _label(name), "default_duration": _positive(project.get("default_duration"))}
        if isinstance(project.get("smart_direction"), dict):
            data["smart_direction"] = _select(project["smart_direction"], {"aspect": _label, "speed_scale": _number, "boss_style": _boolean, "edit_variant": _label})
        if project.get("series"):
            data["series"] = _label(project["series"])
        master_name = project.get("master_audio_name")
        data["master_audio_name"] = PureWindowsPath(_text(master_name)).name if master_name else None
        return data
    except (ValueError, OverflowError) as exc:
        raise HandoffError(f"工程信息异常 · {exc}") from exc
