import os
import copy
import hashlib
import struct
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
import json
import time
import uuid
import shutil
from PIL import Image
from config import FFPROBE_EXE, write_json_atomic
from diagnostics import LOGGER
from engines.jianying_recovery import (
    DRAFT_DOCUMENTS,
    DRAFT_ROOT_MARKER as _DRAFT_ROOT_MARKER,
    DraftDecodeError,
    read_draft_json,
    stage_recovered_documents,
)
from engines.captions import panel_cues, split_caption
from engines.boss_export import export_cues, original_captions, prepare_sound, validate_draft
from engines.boss_style import SOUNDS, is_boss, sound_volume
from engines.mp4_exporter import panel_duration
from engines import direction_plan
from engines.directed_export import event_range, panel_events, shot_ranges
from engines.typeset_tts import audio_duration_seconds

from engines.smart_director import (
    ASPECT_MAP,
    panel_motion,
    get_local_visual,
    load_jianying_templates,
    get_sfx_file_path,
    transition_sides,
)


def _uid():
    return str(uuid.uuid4()).upper()


def _us(seconds):
    """秒 -> 剪映微秒时间戳"""
    return int(round(float(seconds) * 1_000_000))


def _make_kf_track(prop_name, points):
    """支持 2 点匀速关键帧或 3+ 点快速帧"""
    return {
        "id": _uid(),
        "keyframe_list": [
            {
                "curveType": "Line",
                "graphID": "",
                "id": _uid(),
                "left_control": {"x": 0.0, "y": 0.0},
                "right_control": {"x": 0.0, "y": 0.0},
                "time_offset": _us(t_sec),
                "values": [round(float(val), 4)],
            }
            for t_sec, val in points
        ],
        "material_id": "",
        "property_type": prop_name,
    }


def _separate_lanes(segments):
    """Jianying rejects overlaps within one track. Do not push cues later."""
    lanes = []
    for segment in sorted(segments, key=lambda seg: seg["target_timerange"]["start"]):
        for lane in lanes:
            previous = lane[-1]["target_timerange"]
            if previous["start"] + previous["duration"] <= segment["target_timerange"]["start"]:
                lane.append(segment)
                break
        else:
            lanes.append([segment])
    return lanes


def _shot_digest(group, aspect, material):
    # File paths can change in a handoff. Compare the actual camera and timeline fields.
    keys = ("id", "material_id", "source_timerange", "target_timerange", "clip", "common_keyframes", "speed")
    shots = [{key: segment.get(key) for key in keys} for segment in group]
    fields = [aspect, material.get("width"), material.get("height"), material.get("crop"), shots]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()


def _original_panels(segments, rows, materials, aspect, resolve_image):
    """Fold back only complete, unchanged shot groups from our own sidecar."""
    index = 0
    while index < len(segments):
        first = segments[index]
        row = rows.get(first.get("id")) if isinstance(rows, dict) else None
        row = row if isinstance(row, dict) else {}
        count = row.get("shot_count")
        if (type(count) is int and 0 < count <= len(segments) - index
                and isinstance(row.get("direction_plan"), dict)
                and isinstance(row["direction_plan"].get("segments"), list)
                and count == len(row["direction_plan"]["segments"])):
            group = segments[index:index + count]
            material = materials.get(first.get("material_id"), {})
            source = resolve_image(material)
            if (source and row.get("shot_digest") == _shot_digest(group, aspect, material)
                    and row.get("image_digest") == direction_plan.image_hash(source)):
                trange = first["target_timerange"]
                length = sum(seg["target_timerange"]["duration"] for seg in group)
                yield dict(first, target_timerange=dict(trange, duration=length)), row
                index += count
                continue
        if "direction_plan" in row:
            # Native keyframes and cuts take priority after a Jianying edit or damaged sidecar.
            row = {}
        yield first, row
        index += 1


def export_jianying_draft(
    project_name,
    panels,
    drafts_root_dir,
    aspect="4:3",
    motion_mode="auto_smart",
    default_duration=3.5,
    include_subtitles=True,
    bgm_path=None,
    bgm_volume=0.08,
    master_voice_path=None,
    speed_scale=1.0,
    ffprobe_exe=None,
):
    """
    一键生成标准剪映 PC 草稿目录（支持 4:3/9:16/16:9）：
    - 精准写入无黑边匀速关键帧 & 3 点快速帧（优先读取每行已编排的 motion_plan）
    - 原生写入用户历史草稿提取的真实剪映特效轨 (video_effects)
    - 原生写入真实剪映转场 (transitions)
    - 自动复制并写入本地真实音效文件到独立 SFX 音轨
    """
    if not panels:
        raise ValueError("当前项目没有可导出的分镜图片")

    canvas_w, canvas_h = ASPECT_MAP.get(aspect, (1440, 1080))
    tpl = load_jianying_templates()
    vfx_tpls = tpl.get("video_effects") or {}
    tr_tpls = tpl.get("transitions") or {}

    safe_name = "".join(c for c in project_name if c not in r'\/:*?"<>|').strip() or "漫创工坊草稿"
    timestamp_tag = time.strftime("%m%d_%H%M%S")
    draft_folder_name = f"{safe_name}_{timestamp_tag}_{uuid.uuid4().hex[:4]}"
    draft_dir = os.path.join(drafts_root_dir, draft_folder_name)
    res_dir = os.path.join(draft_dir, "Resources")
    os.makedirs(res_dir, exist_ok=True)

    video_materials = []
    audio_materials = []
    text_materials = []
    vfx_materials = []
    transition_materials = []

    video_segments = []
    audio_segments = []
    sfx_segments = []
    effect_segments = []
    text_segments = []
    local_effect_segments = []
    local_transition_segments = []
    local_material_ids = {}

    def add_overlay(asset, segments, start, duration, source_start=0, is_transition=False):
        if duration <= 0:
            return
        path = asset["path"]
        mat_id = local_material_ids.get(path)
        if mat_id is None:
            mat_id = _uid()
            dest = os.path.join(res_dir, asset["filename"])
            shutil.copy2(path, dest)
            video_materials.append(dict(
                video_materials[-1], id=mat_id, local_material_id=mat_id,
                material_name=asset["label"], path=dest.replace("\\", "/"),
                type="video", duration=_us(asset["duration"]),
                width=asset["width"], height=asset["height"],
            ))
            local_material_ids[path] = mat_id

        width, height = asset["width"], asset["height"]
        fit = min(canvas_w / width, canvas_h / height)
        scale = max(canvas_w / width, canvas_h / height) / fit if is_transition else 1.0
        overlay = dict(
            video_segments[-1], id=_uid(), material_id=mat_id,
            common_keyframes=[], extra_material_refs=[], render_index=3 if is_transition else 2,
            track_render_index=2 if is_transition else 1,
            source="segmentsourcenormal",
            source_timerange={"duration": duration, "start": source_start},
            target_timerange={"duration": duration, "start": start}, volume=0.0,
            clip={"alpha": 1.0, "flip": {"horizontal": False, "vertical": False}, "rotation": 0.0,
                  "scale": {"x": scale, "y": scale}, "transform": {"x": 0.0, "y": 0.0}},
        )
        segments.append(overlay)

    cursor_us = 0
    has_main_track_gap = False
    sfx_copied_cache = {}  # src_path -> dst_path
    styled_sounds = {}
    studio_rows = {}
    styled_text_ids, styled_shot_ids = set(), set()
    previous_duration = 0

    for idx, panel in enumerate(panels):
        src_img = panel.get("image_path")
        if not src_img or not os.path.isfile(src_img):
            continue

        dur_sec = panel_duration(panel, default_duration)
        src_audio = panel.get("audio_path")
        voice_duration = 0.0
        if src_audio:
            if os.path.isfile(src_audio):
                voice_duration = float(panel.get("audio_duration") or 0)
                if not 0 < voice_duration < float("inf"):
                    voice_duration = audio_duration_seconds(src_audio, ffprobe_exe or FFPROBE_EXE)
                if panel.get("duration_source") == "voice":
                    dur_sec = max(dur_sec, voice_duration)
            else:
                LOGGER.warning("Jianying panel voice file missing; panel=%d", idx + 1)
                src_audio = None
        dur_us = max(1, _us(dur_sec))
        gap_us = _us(max(0, float(panel.get("gap_before") or 0)))
        has_main_track_gap |= gap_us > 0
        cursor_us += gap_us

        ext = os.path.splitext(src_img)[1] or ".png"
        dst_img = os.path.join(res_dir, f"panel_{idx+1:03d}{ext}")
        shutil.copy2(src_img, dst_img)

        with Image.open(dst_img) as im:
            iw, ih = im.size

        v_mat_id = _uid()
        video_materials.append(
            {
                "audio_fade": None,
                "category_id": "",
                "category_name": "local",
                "check_flag": 63487,
                "crop": {
                    "lower_left_x": 0.0,
                    "lower_left_y": 1.0,
                    "lower_right_x": 1.0,
                    "lower_right_y": 1.0,
                    "upper_left_x": 0.0,
                    "upper_left_y": 0.0,
                    "upper_right_x": 1.0,
                    "upper_right_y": 0.0,
                },
                "crop_ratio": "free",
                "crop_scale": 1.0,
                "duration": 10800000000,
                "extra_type_option": 0,
                "has_audio": False,
                "height": ih,
                "id": v_mat_id,
                "local_material_id": v_mat_id,
                "material_name": os.path.basename(dst_img),
                "path": dst_img.replace("\\", "/"),
                "source": 0,
                "source_platform": 0,
                "type": "photo",
                "width": iw,
            }
        )

        # 原生转场（挂在上一段与本段衔接处）
        previous_video = video_segments[-1] if video_segments else None
        tr_name = (panel.get("transition") or "").strip()
        if tr_name and tr_name not in ("点击选择", "无") and tr_name in tr_tpls and idx > 0:
            tr_obj = copy.deepcopy(tr_tpls[tr_name])
            tr_id = _uid()
            tr_obj["id"] = tr_id
            transition_materials.append(tr_obj)
            # 剪映把转场挂在前一个 video segment 的 extra_material_refs 上
            if video_segments:
                video_segments[-1]["extra_material_refs"].append(tr_id)

        shots = direction_plan.motion_segments(panel, iw, ih, dur_sec, aspect)
        directed = bool(shots)
        if not directed:
            mode, plan = panel_motion(panel, iw, ih, dur_sec, aspect, motion_mode, speed_scale, idx)
            shots = [{"mode": mode, "motion": plan, "end": dur_sec}]

        first = len(video_segments)
        for offset_us, shot_us, shot in shot_ranges(shots, dur_us, 1_000_000):
            segment_id = _uid()
            plan = shot["motion"]
            base_scale = plan["scale"]
            kf_list = [_make_kf_track(k["property_type"], k["points"]) for k in plan["keyframes"]]
            if directed:
                # Independent rounding of two boundaries can shorten the shot by 1 µs.
                for track in kf_list:
                    for kf in track["keyframe_list"]:
                        kf["time_offset"] = min(shot_us, kf["time_offset"])
            clip = {
                "alpha": 1.0, "flip": {"horizontal": False, "vertical": False}, "rotation": 0.0,
                "scale": {"x": base_scale, "y": base_scale}, "transform": {"x": plan["tx"], "y": plan["ty"]},
            }
            native_motion = None if directed else panel.get("jianying_motion")
            if isinstance(native_motion, dict) and native_motion.get("aspect") in (None, "", aspect):
                if isinstance(native_motion.get("clip"), dict):
                    clip = copy.deepcopy(native_motion["clip"])
                if isinstance(native_motion.get("keyframes"), list):
                    kf_list = copy.deepcopy(native_motion["keyframes"])
                    source_duration = native_motion.get("duration_us")
                    if isinstance(source_duration, (int, float)) and source_duration > 0:
                        for track in kf_list:
                            for kf in track.get("keyframe_list") or []:
                                kf["time_offset"] = round(
                                    kf.get("time_offset", 0) * dur_us / source_duration
                                )

            video_segments.append(
                {
                    "cartoon": False,
                    "clip": clip,
                    "common_keyframes": kf_list,
                    "enable_adjust": True,
                    "enable_color_curves": True,
                    "enable_color_wheels": True,
                    "enable_lut": True,
                    "enable_smart_color_adjust": False,
                    "extra_material_refs": [],
                    "group_id": "",
                    "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
                    "id": segment_id,
                    "intensifies_audio": False,
                    "is_placeholder": False,
                    "is_tone_modify": False,
                    "keyframe_refs": [],
                    "last_nonzero_volume": 1.0,
                    "material_id": v_mat_id,
                    "render_index": 0,
                    "reverse": False,
                    "source_timerange": {"duration": shot_us, "start": 0},
                    "speed": 1.0,
                    "target_timerange": {"duration": shot_us, "start": cursor_us + offset_us},
                    "template_id": "",
                    "template_scene": "default",
                    "track_attribute": 0,
                    "track_render_index": 0,
                    "uniform_scale": {"on": True, "value": 1.0},
                    "visible": True,
                    "volume": 1.0,
                }
            )

        # Keep one row per panel. Bypass the sidecar grouping if a native edit changed any shot.
        group = video_segments[first:]
        row = {
            "keyframe": panel.get("keyframe") or shots[0]["mode"],
            **{key: panel[key] for key in ("effect", "transition", "sfx", "sfx_key", "motion_plan",
                                          "subject_fx", "subject_fy", "subject_override", "track_subject",
                                          "framing_review", "direction_locks") if key in panel},
        }
        if directed and is_boss(panel):
            styled_shot_ids.update(s["id"] for s in group)
        if directed:
            row.update(direction_plan=panel["direction_plan"], shot_count=len(group),
                       image_digest=direction_plan.image_hash(src_img),
                       shot_digest=_shot_digest(group, aspect, video_materials[-1]))
        studio_rows[group[0]["id"]] = row

        local_transition = get_local_visual("transition", tr_name)
        if local_transition and previous_video and not gap_us:
            before, after, half = transition_sides(
                local_transition, previous_duration, dur_us, 1_000_000
            )
            if before and after:
                add_overlay(local_transition, local_transition_segments, cursor_us - before,
                            before + after, half - before, is_transition=True)

        previous_duration = dur_us
        for event in panel_events(panel, dur_sec, "effect"):
            fx_raw = event["label"]
            local_effect = get_local_visual("effect", fx_raw)
            if local_effect:
                offset_us, length = event_range(event, dur_us, 1_000_000, local_effect["duration"])
                add_overlay(local_effect, local_effect_segments, cursor_us + offset_us, length)
            fx_names = [x.strip() for x in fx_raw.split("+") if x.strip() in vfx_tpls]
            offset_us, fx_dur_us = event_range(event, dur_us, 1_000_000,
                                                event["duration"] if event["directed"] else 0.67)
            if not fx_dur_us:
                continue
            for f_idx, fx_name in enumerate(fx_names[:2]):
                fx_obj = copy.deepcopy(vfx_tpls[fx_name])
                fx_id = _uid()
                fx_obj["id"] = fx_id
                vfx_materials.append(fx_obj)
                effect_segments.append(
                    {
                        "enable_adjust": False,
                        "enable_adjust_mask": False,
                        "enable_hsl": False,
                        "enable_lut": False,
                        "extra_material_refs": [],
                        "id": _uid(),
                        "material_id": fx_id,
                        "render_index": 11060 + f_idx,
                        "source": "segmentsourcenormal",
                        "target_timerange": {"duration": fx_dur_us, "start": cursor_us + offset_us},
                        "track_attribute": 0,
                        "track_render_index": 1 + f_idx,
                        "visible": True,
                    }
                )

        # 原生本地音效轨（直接复制真实音效文件进草稿 Resources）
        for event in panel_events(panel, dur_sec, "sfx"):
            sfx_src, sfx_info = get_sfx_file_path(event["key"] or event["label"])
            style_sound = is_boss(panel) and event["directed"] and event["key"] in SOUNDS
            if style_sound and not (sfx_src and sfx_info):
                raise ValueError("V2 音效文件缺失，请恢复音效或重新编排。")
            if sfx_src and sfx_info:
                if style_sound:
                    if sfx_src not in styled_sounds:
                        dst_sfx = os.path.join(res_dir, f"sfx_v2_{len(styled_sounds)+1:02d}.wav")
                        styled_sounds[sfx_src] = (dst_sfx, prepare_sound(sfx_src, dst_sfx))
                    dst_sfx, media_duration = styled_sounds[sfx_src]
                else:
                    if sfx_src not in sfx_copied_cache:
                        dst_sfx = os.path.join(res_dir, f"sfx_{sfx_info['filename']}")
                        shutil.copy2(sfx_src, dst_sfx)
                        sfx_copied_cache[sfx_src] = dst_sfx
                    dst_sfx = sfx_copied_cache[sfx_src]
                    media_duration = sfx_info.get("duration") or 1.2
                offset_us, sfx_dur_us = event_range(event, dur_us, 1_000_000, media_duration)
                if not sfx_dur_us:
                    continue
                sfx_start_us = cursor_us + offset_us
                if not event["directed"]:
                    # Preserve legacy catalog lead-in and same-lane ordering.
                    sfx_start_us = max(0, cursor_us + _us(float(sfx_info.get("offset_sec") or 0.0)))
                    if sfx_segments:
                        prev = sfx_segments[-1]["target_timerange"]
                        sfx_start_us = max(sfx_start_us, prev["start"] + prev["duration"])
                s_mat_id = _uid()
                audio_materials.append(
                    {
                        "app_id": 0,
                        "category_id": "",
                        "category_name": "local",
                        "check_flag": 1,
                        "duration": sfx_dur_us,
                        "effect_id": "",
                        "formula_id": "",
                        "id": s_mat_id,
                        "intensifies_path": "",
                        "local_material_id": s_mat_id,
                        "music_id": s_mat_id,
                        "name": sfx_info.get("orig_name") or sfx_info["label"],
                        "path": dst_sfx.replace("\\", "/"),
                        "source_platform": 0,
                        "type": "sound",
                        "wave_points": [],
                    }
                )
                sfx_segments.append(
                    {
                        "clip": None,
                        "common_keyframes": [],
                        "enable_adjust": False,
                        "extra_material_refs": [],
                        "id": _uid(),
                        "material_id": s_mat_id,
                        "render_index": 0,
                        "source_timerange": {"duration": sfx_dur_us, "start": 0},
                        "speed": 1.0,
                        "target_timerange": {"duration": sfx_dur_us, "start": sfx_start_us},
                        "track_attribute": 0,
                        "track_render_index": 0,
                        "visible": True,
                        "volume": sound_volume(panel, sfx_info, float(sfx_info.get("volume") or 1.05)),
                    }
                )

        # 单镜配音轨
        if src_audio:
            ext = Path(src_audio).suffix.lower() or ".mp3"
            with open(src_audio, "rb") as audio_stream:
                prefix = audio_stream.read(12)
            if prefix.startswith(b"RIFF") and prefix[8:] == b"WAVE":
                ext = ".wav"
            dst_audio = os.path.join(res_dir, f"voice_{idx+1:03d}{ext}")
            shutil.copy2(src_audio, dst_audio)
            source_duration_us = _us(voice_duration) if voice_duration else dur_us
            play_duration_us = min(source_duration_us, dur_us)
            if source_duration_us > dur_us:
                LOGGER.warning("Jianying panel voice limited to panel duration; panel=%d voice_us=%d panel_us=%d",
                               idx + 1, source_duration_us, dur_us)
            a_mat_id = _uid()
            audio_materials.append(
                {
                    "app_id": 0,
                    "category_id": "",
                    "category_name": "local",
                    "check_flag": 1,
                    "duration": source_duration_us,
                    "effect_id": "",
                    "formula_id": "",
                    "id": a_mat_id,
                    "intensifies_path": "",
                    "local_material_id": a_mat_id,
                    "music_id": a_mat_id,
                    "name": os.path.basename(dst_audio),
                    "path": dst_audio.replace("\\", "/"),
                    "source_platform": 0,
                    "type": "extract_music",
                    "wave_points": [],
                }
            )
            audio_segments.append(
                {
                    "clip": None,
                    "common_keyframes": [],
                    "enable_adjust": False,
                    "extra_material_refs": [],
                    "id": _uid(),
                    "material_id": a_mat_id,
                    "render_index": 0,
                    "source_timerange": {"duration": play_duration_us, "start": 0},
                    "speed": 1.0,
                    "target_timerange": {"duration": play_duration_us, "start": cursor_us},
                    "track_attribute": 0,
                    "track_render_index": 0,
                    "visible": True,
                    "volume": 1.0,
                }
            )

        # 字幕轨
        cues = panel_cues(panel, dur_sec, master_voice_path, cursor_us / 1e6) if include_subtitles else []
        if directed and is_boss(panel) and cues:
            row.update(source_cues=cues, source_script=panel.get("text") or "")
        for cue in export_cues(panel, cues):
            caption = cue["text"]
            start_us, end_us = _us(cue["start"]), _us(cue["end"])
            if end_us <= start_us:
                continue
            t_mat_id = _uid()
            if is_boss(panel):
                styled_text_ids.add(t_mat_id)
            text_content = json.dumps(
                {
                    "styles": [
                        {
                            "fill": {
                                "alpha": 1.0,
                                "content": {"render_type": "solid", "solid": {"alpha": 1.0, "color": [1.0, 1.0, 1.0]}},
                            },
                            "font": {"id": "", "path": ""},
                            "range": [0, len(caption.encode("utf-16-le")) // 2],
                            "size": 8.0,
                            "strokes": [
                                {
                                    "content": {"solid": {"alpha": 1.0, "color": [0.0, 0.0, 0.0]}},
                                    "width": 0.08,
                                }
                            ],
                        }
                    ],
                    "text": caption,
                },
                ensure_ascii=False,
            )
            text_materials.append(
                {
                    "add_type": 0,
                    "alignment": 1,
                    "background_alpha": 1.0,
                    "background_color": "",
                    "background_height": 0.14,
                    "background_horizontal_offset": 0.0,
                    "background_round_radius": 0.0,
                    "background_style": 0,
                    "background_vertical_offset": 0.0,
                    "background_width": 0.14,
                    "bold_width": 0.0,
                    "border_alpha": 1.0,
                    "border_color": "#000000",
                    "border_width": 0.08,
                    "check_flag": 7,
                    "content": text_content,
                    "font_size": 8.0,
                    "id": t_mat_id,
                    "line_max_width": 0.82,
                    "recognize_type": 0,
                    "text_alpha": 1.0,
                    "text_color": "#FFFFFF",
                    "type": "subtitle",
                }
            )
            text_segments.append(
                {
                    "clip": {
                        "alpha": 1.0,
                        "flip": {"horizontal": False, "vertical": False},
                        "rotation": 0.0,
                        "scale": {"x": 1.0, "y": 1.0},
                        "transform": {"x": 0.0, "y": -0.78},
                    },
                    "common_keyframes": [],
                    "enable_adjust": False,
                    "extra_material_refs": [],
                    "id": _uid(),
                    "material_id": t_mat_id,
                    "render_index": 14000,
                    "source_timerange": None,
                    "speed": 1.0,
                    "target_timerange": {"duration": end_us-start_us, "start": cursor_us+start_us},
                    "track_attribute": 0,
                    "track_render_index": 0,
                    "visible": True,
                    "volume": 1.0,
                }
            )

        cursor_us += dur_us

    # 可选整段主配音轨（如用户导入的 AI 克隆 WAV / 已剪气口 WAV）
    master_voice_segments = []
    if master_voice_path and os.path.isfile(master_voice_path) and cursor_us > 0:
        ext = os.path.splitext(master_voice_path)[1] or ".wav"
        dst_mv = os.path.join(res_dir, f"master_voice{ext}")
        shutil.copy2(master_voice_path, dst_mv)
        mv_dur_us = cursor_us
        if ext.lower() == ".wav":
            try:
                import wave
                with wave.open(dst_mv, "rb") as wf:
                    mv_dur_us = int(round((wf.getnframes() / float(wf.getframerate())) * 1_000_000))
            except Exception:
                pass
        mv_id = _uid()
        audio_materials.append(
            {
                "app_id": 0,
                "category_id": "",
                "category_name": "local",
                "check_flag": 1,
                "duration": mv_dur_us,
                "effect_id": "",
                "formula_id": "",
                "id": mv_id,
                "intensifies_path": "",
                "local_material_id": mv_id,
                "music_id": mv_id,
                "name": os.path.basename(master_voice_path),
                "path": dst_mv.replace("\\", "/"),
                "source_platform": 0,
                "type": "extract_music",
                "wave_points": [],
            }
        )
        play_dur = min(mv_dur_us, cursor_us)
        master_voice_segments.append(
            {
                "clip": None,
                "common_keyframes": [],
                "enable_adjust": False,
                "extra_material_refs": [],
                "id": _uid(),
                "material_id": mv_id,
                "render_index": 0,
                "source_timerange": {"duration": play_dur, "start": 0},
                "speed": 1.0,
                "target_timerange": {"duration": play_dur, "start": 0},
                "track_attribute": 0,
                "track_render_index": 0,
                "visible": True,
                "volume": 1.0,
            }
        )

    # 可选整段音频 / BGM 音轨（支持自动按整片时长无缝循环，适合 20 分钟+ 漫剧长片！）
    bgm_segments = []
    if bgm_path and os.path.isfile(bgm_path) and cursor_us > 0:
        ext = os.path.splitext(bgm_path)[1] or ".mp3"
        dst_bgm = os.path.join(res_dir, f"bgm{ext}")
        shutil.copy2(bgm_path, dst_bgm)
        # 粗估或检测单曲时长用于无缝循环（内置两首 BGM 精确已知，自定义 BGM 默认按 150s 或不超整片循环）
        bn = os.path.basename(bgm_path).lower()
        if "this_far" in bn:
            loop_len_us = _us(135.0)
        elif "toji_march" in bn:
            loop_len_us = _us(112.0)
        else:
            loop_len_us = cursor_us
        cur_b = 0
        while cur_b < cursor_us:
            seg_d = min(loop_len_us, cursor_us - cur_b)
            b_mat_id = _uid()
            audio_materials.append(
                {
                    "app_id": 0,
                    "category_id": "",
                    "category_name": "local",
                    "check_flag": 1,
                    "duration": loop_len_us,
                    "id": b_mat_id,
                    "local_material_id": b_mat_id,
                    "music_id": b_mat_id,
                    "name": os.path.basename(dst_bgm),
                    "path": dst_bgm.replace("\\", "/"),
                    "source_platform": 0,
                    "type": "music",
                    "wave_points": [],
                }
            )
            bgm_segments.append(
                {
                    "clip": None,
                    "common_keyframes": [],
                    "enable_adjust": False,
                    "extra_material_refs": [],
                    "id": _uid(),
                    "material_id": b_mat_id,
                    "render_index": 0,
                    "source_timerange": {"duration": seg_d, "start": 0},
                    "speed": 1.0,
                    "target_timerange": {"duration": seg_d, "start": cur_b},
                    "track_attribute": 0,
                    "track_render_index": 0,
                    "visible": True,
                    "volume": float(bgm_volume),
                }
            )
            cur_b += seg_d

    tracks = [
        {"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "", "segments": video_segments, "type": "video"}
    ]
    for label, segments in (("本地特效", local_effect_segments), ("本地转场", local_transition_segments)):
        for lane in _separate_lanes(segments):
            tracks.append({"attribute": 0, "flag": 2, "id": _uid(), "is_default_name": False,
                           "name": label, "segments": lane, "type": "video"})
    for index, lane in enumerate(_separate_lanes(effect_segments)):
        for segment in lane:
            segment.update(render_index=11060 + index, track_render_index=1 + index)
        tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True,
                       "name": "", "segments": lane, "type": "effect"})
    if audio_segments:
        tracks.append(
            {"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": False, "name": "分镜配音", "segments": audio_segments, "type": "audio"}
        )
    if master_voice_segments:
        tracks.append(
            {"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "精剪配音", "segments": master_voice_segments, "type": "audio"}
        )
    for lane in _separate_lanes(sfx_segments):
        tracks.append(
            {"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "SFX", "segments": lane, "type": "audio"}
        )
    if bgm_segments:
        tracks.append(
            {"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "BGM", "segments": bgm_segments, "type": "audio"}
        )
    if text_segments:
        tracks.append(
            {"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "", "segments": text_segments, "type": "text"}
        )

    draft_id = _uid()
    now_us = int(time.time() * 1_000_000)

    draft_content = {
        "canvas_config": {"height": canvas_h, "ratio": aspect, "width": canvas_w},
        "color_space": 0,
        "config": {
            "adjust_max_index": 1,
            "attachment_info": [],
            "combination_max_index": 1,
            "export_range": None,
            "extract_audio_last_index": 1,
            "lyrics_recognition_id": "",
            "lyrics_sync": True,
            # Preserve gaps so the main video does not move ahead of its voice and subtitles.
            "maintrack_adsorb": not has_main_track_gap,
            "material_save_mode": 0,
            "original_sound_last_index": 1,
            "record_audio_last_index": 1,
            "sticker_max_index": 1,
            "subtitle_recognition_id": "",
            "subtitle_sync": True,
            "system_font_list": [],
            "video_mute": False,
            "zoom_info_params": None,
        },
        "cover": None,
        "create_time": 0,
        "duration": cursor_us,
        "extra_info": None,
        "fps": 30.0,
        "free_render_index_mode_on": False,
        "group_container": None,
        "id": draft_id,
        "keyframe_graph_list": [],
        "keyframes": {
            "adjusts": [],
            "audios": [],
            "effects": [],
            "filters": [],
            "handwrites": [],
            "stickers": [],
            "texts": [],
            "videos": [],
        },
        "last_modified_platform": {"app_id": 3704, "app_source": "lv", "app_version": "5.9.0", "os": "windows"},
        "materials": {
            "ai_translates": [],
            "audio_balances": [],
            "audio_effects": [],
            "audio_fades": [],
            "audio_track_indexes": [],
            "audios": audio_materials,
            "beats": [],
            "canvases": [],
            "chromas": [],
            "color_curves": [],
            "digital_humans": [],
            "drafts": [],
            "effects": [],
            "flowers": [],
            "green_screens": [],
            "handwrites": [],
            "hsl": [],
            "images": [],
            "log_color_wheels": [],
            "loudnesses": [],
            "manual_deformations": [],
            "masks": [],
            "material_animations": [],
            "material_colors": [],
            "placeholders": [],
            "plugin_effects": [],
            "primary_color_wheels": [],
            "realtime_denoises": [],
            "shapes": [],
            "smart_crops": [],
            "smart_relights": [],
            "sound_channel_mappings": [],
            "speeds": [],
            "stickers": [],
            "tail_leaders": [],
            "text_templates": [],
            "texts": text_materials,
            "time_marks": [],
            "transitions": transition_materials,
            "video_effects": vfx_materials,
            "video_trackings": [],
            "videos": video_materials,
            "vocal_beautifys": [],
            "vocal_separations": [],
        },
        "mutable_config": None,
        "name": draft_folder_name,
        "new_version": "110.0.0",
        "platform": {"app_id": 3704, "app_source": "lv", "app_version": "5.9.0", "os": "windows"},
        "relationships": [],
        "render_index_track_mode_on": False,
        "retouch_cover": None,
        "source": "default",
        "static_cover_image_path": "",
        "tracks": tracks,
        "update_time": 0,
        "version": 360000,
    }

    draft_meta = {
        "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False,
        "draft_cloud_materials": [],
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "",
        "draft_deeplink_url": "",
        "draft_enterprise_info": {"draft_enterprise_extra": "", "draft_enterprise_id": "", "draft_enterprise_name": ""},
        "draft_fold_path": draft_dir.replace("\\", "/"),
        "draft_id": draft_id,
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_article_video_draft": False,
        "draft_is_from_deeplink": "false",
        "draft_is_invisible": False,
        "draft_materials": [],
        "draft_materials_copied_info": [],
        "draft_name": draft_folder_name,
        "draft_new_version": "",
        "draft_removable_storage_device": "",
        "draft_root_path": drafts_root_dir.replace("\\", "/"),
        "draft_segment_extra_info": [],
        "draft_timeline_materials_size_": 0,
        "draft_type": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_modified": 0,
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": cursor_us,
    }

    quality = (validate_draft(draft_content, styled_text_ids, styled_shot_ids)
               if styled_shot_ids or styled_text_ids else None)
    with open(os.path.join(draft_dir, "draft_content.json"), "w", encoding="utf-8") as f:
        json.dump(draft_content, f, ensure_ascii=False, indent=2)

    with open(os.path.join(draft_dir, "draft_meta_info.json"), "w", encoding="utf-8") as f:
        json.dump(draft_meta, f, ensure_ascii=False, indent=2)

    with open(os.path.join(draft_dir, "draft_settings"), "w", encoding="utf-8") as f:
        f.write("[General]\ncloud_last_modify_platform=windows\ndraft_create_time=%d\n" % int(time.time()))

    write_json_atomic(os.path.join(draft_dir, "comicstudio.json"), {"rows": studio_rows})
    LOGGER.info("Jianying draft exported; rows=%d panel_voice=%d duration=%.3fs",
                len(studio_rows), len(audio_segments), cursor_us / 1e6)
    return {
        "draft_name": draft_folder_name,
        "draft_dir": draft_dir,
        "total_duration": round(cursor_us / 1_000_000.0, 2),
        "panel_count": len(studio_rows),
        "segment_count": len(video_segments),
        "audio_count": len(audio_segments),
        "sfx_count": len(sfx_segments),
        "effect_count": len(effect_segments) + len(local_effect_segments),
        "transition_count": len(transition_materials) + len(local_transition_segments),
        "subtitle_count": len(text_segments),
        **({"boss_quality": quality} if quality else {}),
    }


def _rewrite_pack_headers(path, source, target):
    """Convert the three record signatures of a single-volume Jianying ZIP container."""
    end_record = struct.Struct("<4s4H2LH")
    directory_entry = struct.Struct("<4s6H3L5H2L")
    with open(path, "r+b") as fp:
        fp.seek(0, os.SEEK_END)
        size = fp.tell()
        fp.seek(max(0, size - 65557))
        tail = fp.read()
        end = tail.rfind(source + b"\x05\x06")
        if end < 0 or end + end_record.size > len(tail):
            raise ValueError("无法读取剪映草稿包目录")
        _, disk, start_disk, records, total, directory_size, directory_offset, comment = (
            end_record.unpack_from(tail, end)
        )
        offset = size - len(tail) + end
        if (disk or start_disk or records != total or total == 65535
                or directory_offset + directory_size != offset
                or end + end_record.size + comment != len(tail)):
            raise ValueError("剪映草稿包目录格式不受支持")
        position = directory_offset
        for _ in range(total):
            fp.seek(position)
            header = fp.read(directory_entry.size)
            if len(header) != directory_entry.size:
                raise ValueError("剪映草稿包目录不完整")
            entry = directory_entry.unpack(header)
            local = entry[-1]
            if entry[0] != source + b"\x01\x02" or not 0 <= local < directory_offset:
                raise ValueError("剪映草稿包包含无效的文件记录")
            fp.seek(local)
            if fp.read(4) != source + b"\x03\x04":
                raise ValueError("剪映草稿包包含无效的文件头")
            fp.seek(local)
            fp.write(target)
            fp.seek(position)
            fp.write(target)
            position += directory_entry.size + sum(entry[10:13])
        if position != offset:
            raise ValueError("剪映草稿包目录长度不一致")
        fp.seek(offset)
        fp.write(target)


def export_jianying_pack(output_path, project_name, panels, **options):
    output = Path(output_path).absolute()
    with tempfile.TemporaryDirectory(prefix=".jianying-pack-", dir=output.parent) as tmp:
        stage = Path(tmp)
        result = export_jianying_draft(project_name, panels, str(stage), **options)
        folder = Path(result["draft_dir"])
        draft_path = folder / "draft_content.json"
        document = json.loads(draft_path.read_text(encoding="utf-8"))
        for materials in document["materials"].values():
            for material in materials:
                if material.get("path"):
                    path = Path(material["path"])
                    if path.is_relative_to(folder):
                        material["path"] = f"{_DRAFT_ROOT_MARKER}/{path.relative_to(folder).as_posix()}"
        write_json_atomic(draft_path, document)
        media_pack = stage / "package"
        try:
            with zipfile.ZipFile(media_pack, "w", zipfile.ZIP_DEFLATED, allowZip64=False) as archive:
                for path in sorted(folder.rglob("*")):
                    if path.is_file():
                        archive.write(path, path.relative_to(folder).as_posix())
        except zipfile.LargeZipFile as exc:
            raise ValueError("素材超过当前剪映草稿包的容量范围，请改用旧版草稿文件夹") from exc
        _rewrite_pack_headers(media_pack, b"PK", b"JY")
        media_pack.replace(output)
    result["draft_dir"] = str(output.parent)
    result["draft_name"] = output.stem
    result["package_path"] = str(output)
    LOGGER.info("Jianying package exported; rows=%d path=%s", result["panel_count"], output)
    return result


def _find_draft_timeline_file(draft_folder):
    """优先定位活动时间线，其次读取主草稿和其他子时间线。"""
    folder = Path(draft_folder).resolve()
    candidates = []
    names = ("draft_content.json", "draft_info.json", "template.json")
    layout_path = folder / "timeline_layout.json"
    if layout_path.is_file():
        try:
            active = json.loads(layout_path.read_text(encoding="utf-8-sig")).get("activeTimeline")
            if (isinstance(active, str) and active and active not in (".", "..")
                    and Path(active).name == active):
                candidates.extend(folder / "Timelines" / active / name
                                  for name in (*names, "draft_content.json.bak"))
        except (ValueError, OSError, AttributeError):
            LOGGER.debug("Could not read Jianying active timeline layout", exc_info=True)
    candidates.append(folder / "draft_content.json")
    candidates.extend(sorted(
        (path for name in names for path in folder.glob(f"Timelines/*/{name}") if path.is_file()),
        key=lambda f: f.stat().st_mtime, reverse=True,
    ))
    candidates.extend(folder / name for name in (
        "draft_info.json", "template.json", "draft_content.json.bak", "draft_info.json.bak", "template.json.bak",
    ))
    failed = []
    for fp in dict.fromkeys(candidates):
        if not fp.is_file():
            continue
        try:
            doc, encrypted = read_draft_json(fp, folder)
        except DraftDecodeError as exc:
            path = fp.relative_to(folder).as_posix()
            failed.append(path)
            LOGGER.warning("Jianying timeline decode failed; file=%s reason=%s", path, exc)
            continue
        except OSError:
            LOGGER.warning("Could not read Jianying timeline; name=%s", fp.name, exc_info=True)
            continue
        tracks = doc.get("tracks") or []
        if (isinstance(doc.get("materials"), dict)
                and any(track.get("type") == "video" and track.get("segments") for track in tracks)):
            LOGGER.info("Jianying timeline selected; file=%s encrypted=%s tracks=%d",
                        fp.relative_to(folder).as_posix(), encrypted, len(tracks))
            return doc, fp
    if failed:
        raise ValueError("无法读取剪映草稿的时间线。文件可能损坏或用了其他加密格式，请查看日志。")
    raise ValueError("草稿中没有含画面轨道的可读时间线")


def _write_recovered_jianying_pack(archive, entries, extracted, effect_sources, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "x", zipfile.ZIP_DEFLATED, allowZip64=False) as recovered:
        for name, info in entries.items():
            local = extracted / name
            if local.is_file():
                recovered.write(local, name)
            else:
                with archive.open(info) as src, recovered.open(name, "w") as dst:
                    shutil.copyfileobj(src, dst)
        for name, source in effect_sources.items():
            if name not in entries:
                recovered.write(source, name)
    _rewrite_pack_headers(destination, b"PK", b"JY")


def _import_jianying_pack(pack, target_project_dir, project_name):
    target = Path(target_project_dir).absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".jypack-", dir=target.parent) as tmp:
        stage = Path(tmp)
        archive_path = stage / "archive.zip"
        shutil.copyfile(pack, archive_path)
        with archive_path.open("rb") as f:
            native = f.read(4) == b"JY\x03\x04"
        LOGGER.info("Jianying package import started; bytes=%d native_container=%s", archive_path.stat().st_size, native)
        if native:
            _rewrite_pack_headers(archive_path, b"JY", b"PK")
        extracted = stage / "source"
        extracted.mkdir()
        file_count = 0
        with zipfile.ZipFile(archive_path) as archive:
            entries = {}
            seen = set()
            for item in archive.infolist():
                if item.is_dir():
                    continue
                path = PurePosixPath(item.filename)
                if (not path.parts or path.is_absolute() or ".." in path.parts or "\\" in item.filename
                        or any(Path(part).is_reserved() or part.endswith((".", " "))
                               or any(c in part for c in ':<>"|?*')
                               for part in path.parts)):
                    raise ValueError("剪映草稿包包含无效的路径")
                name = path.as_posix()
                normalized = name.casefold()
                if normalized in seen:
                    raise ValueError("剪映草稿包包含重复的文件路径")
                seen.add(normalized)
                entries[name] = item
                if (path.parts[0] not in ("Resources", "ImportedMaterials", "Timelines")
                        and name not in (*DRAFT_DOCUMENTS, "draft_meta_info.json",
                                         "timeline_layout.json", "comicstudio.json")):
                    continue
                destination = extracted.joinpath(*path.parts)
                if not destination.resolve().is_relative_to(extracted.resolve()):
                    raise ValueError("剪映草稿包包含无效的路径")
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as src, destination.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                file_count += 1
            LOGGER.info("Jianying package extracted; entries=%d imported_entries=%d", len(entries), file_count)
            encrypted, effect_sources = stage_recovered_documents(extracted)
            result = import_jianying_draft(extracted, target, project_name=project_name or pack.stem)
            if encrypted:
                recovered = Path("jianying") / "恢复草稿.jypack"
                staged_pack = stage / "recovered.jypack"
                _write_recovered_jianying_pack(archive, entries, extracted, effect_sources, staged_pack)
                final_pack = target / recovered
                final_pack.parent.mkdir(parents=True, exist_ok=True)
                staged_pack.replace(final_pack)
                result["recovered_pack_rel"] = recovered.as_posix()
                LOGGER.info("Jianying recovered package saved; bytes=%d effect_files=%d",
                            final_pack.stat().st_size, len(effect_sources))
            return result


def import_jianying_draft(draft_folder, target_project_dir, project_name=None):
    """
    反向导入剪映 PC 草稿到漫创工坊项目目录：
    - 读取主画面轨道、对应时间段的字幕文案与起点匹配的音频
    - 将可定位的图片/音频复制到项目目录内，并写入 image_rel / audio_rel 相对路径（换机不裂图）
    """
    IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
    AUD_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}

    folder = Path(draft_folder).resolve()
    if folder.is_file() and folder.suffix.lower() == ".jypack":
        return _import_jianying_pack(folder, target_project_dir, project_name)
    doc, tl_file = _find_draft_timeline_file(folder)
    studio_rows = {}
    sidecar = folder / "comicstudio.json"
    if sidecar.is_file():
        try:
            studio_rows = json.loads(sidecar.read_text(encoding="utf-8")).get("rows") or {}
        except (OSError, ValueError, AttributeError):
            LOGGER.warning("Could not read ComicStudio draft metadata", exc_info=True)

    images_dir = os.path.join(target_project_dir, "images")
    audio_dir = os.path.join(target_project_dir, "audio")
    os.makedirs(images_dir, exist_ok=True)
    os.makedirs(audio_dir, exist_ok=True)

    mats = {}
    for group in (doc.get("materials") or {}).values():
        if isinstance(group, list):
            for m in group:
                if isinstance(m, dict) and "id" in m:
                    mats[m["id"]] = m

    music_cache = Path(os.environ.get("LOCALAPPDATA", "")) / "JianyingPro/User Data/Cache/music"
    missing = []

    def _resolve_local_file(mat, allowed_exts):
        raw = (mat or {}).get("path") or ""
        if not raw:
            return None
        if raw.startswith(_DRAFT_ROOT_MARKER + "/"):
            raw = raw[len(_DRAFT_ROOT_MARKER) + 1:]
        p = Path(raw)
        cands = [
            p if p.is_absolute() else folder / p,
            tl_file.parent / p,
            folder / "Resources" / p.name,
            folder / "media" / p.name,
        ]
        if (mat or {}).get("type") == "sound":
            cands.append(music_cache / p.name)
        for cand in cands:
            if cand.is_file() and cand.suffix.lower() in allowed_exts:
                return str(cand)
        missing.append(p.name)
        return None

    texts = []
    audios = []
    tracks = doc.get("tracks") or []
    visual_track = next((t for t in tracks if t.get("type") == "video" and t.get("segments")), None)
    if not visual_track:
        raise ValueError("该剪映草稿中没有可导入的主画面轨道")
    segs = sorted(visual_track["segments"], key=lambda s: int((s.get("target_timerange") or {}).get("start", 0)))
    aspect = (doc.get("canvas_config") or {}).get("ratio")
    originals = list(_original_panels(segs, studio_rows, mats, aspect,
                                     lambda mat: _resolve_local_file(mat, IMG_EXTS)))
    first_duration = int((originals[0][0].get("target_timerange") or {}).get("duration", 0))
    master_source = None
    master_duration = 0
    for tr in tracks:
        ttype = tr.get("type")
        for seg in tr.get("segments") or []:
            trange = seg.get("target_timerange") or {}
            start_us = int(trange.get("start", 0))
            mat = mats.get(seg.get("material_id"), {})
            if ttype == "text":
                raw_content = mat.get("content", "")
                try:
                    t_str = json.loads(raw_content).get("text", "")
                except Exception:
                    t_str = str(raw_content or "")
                t_str = t_str.strip()
                if t_str:
                    texts.append((start_us, int(trange.get("duration", 0)), t_str))
            elif ttype == "audio":
                tr_name = (tr.get("name") or "").strip()
                if tr_name.lower() in ("音乐", "背景音乐", "bgm", "音效", "sfx"):
                    continue
                if mat.get("type") in ("sound", "music"):
                    continue
                af = _resolve_local_file(mat, AUD_EXTS)
                if af:
                    duration = int(trange.get("duration", 0))
                    full_voice = (tr_name in ("精剪配音", "主音频", "主配音") or
                                  (tr_name != "分镜配音" and len(originals) > 1 and start_us == 0
                                   and duration > first_duration + 150_000
                                   and len(tr.get("segments") or []) == 1))
                    if full_voice:
                        if master_source is None or duration > master_duration:
                            master_source, master_duration = af, duration
                    else:
                        audios.append((start_us, af))

    master_rel = None
    master_name = None
    if master_source:
        master_name = os.path.basename(master_source)
        master_dest = os.path.join(audio_dir, "master_voice" + Path(master_source).suffix)
        shutil.copy2(master_source, master_dest)
        master_rel = os.path.relpath(master_dest, target_project_dir).replace("\\", "/")

    panels = []
    last_end = 0
    for idx, (seg, remap) in enumerate(originals):
        trange = seg.get("target_timerange") or {}
        t_start = int(trange.get("start", 0))
        t_dur = int(trange.get("duration", 3_500_000))
        dur_sec = max(0.001, round(t_dur / 1_000_000.0, 3))
        gap_before = round(max(0, t_start - last_end) / 1_000_000.0, 3)
        last_end = t_start + t_dur

        mat = mats.get(seg.get("material_id"), {})
        src_img = _resolve_local_file(mat, IMG_EXTS)
        dst_img = ""
        img_rel = ""
        if src_img:
            ext = os.path.splitext(src_img)[1] or ".png"
            fname = f"jy_{idx + 1:03d}_{uuid.uuid4().hex[:6]}{ext}"
            dst_img = os.path.join(images_dir, fname)
            shutil.copy2(src_img, dst_img)
            img_rel = os.path.join("images", fname).replace("\\", "/")

        nearby = [(abs(at - t_start), index) for index, (at, _) in enumerate(audios)
                  if abs(at - t_start) <= 150_000]
        matched_audio = audios.pop(min(nearby)[1])[1] if nearby else None
        dst_aud = ""
        aud_rel = ""
        if matched_audio:
            aext = os.path.splitext(matched_audio)[1] or ".mp3"
            afname = f"jy_aud_{idx + 1:03d}_{uuid.uuid4().hex[:6]}{aext}"
            dst_aud = os.path.join(audio_dir, afname)
            shutil.copy2(matched_audio, dst_aud)
            aud_rel = os.path.join("audio", afname).replace("\\", "/")

        cues = [dict(text=tx, start=(at-t_start)/1e6, end=min(at+length-t_start, t_dur)/1e6)
                for at, length, tx in sorted(texts) if t_start <= at < t_start+t_dur and length > 0]
        panel_text = "\n".join(cue["text"] for cue in cues)
        cues, panel_text = original_captions(remap, cues, panel_text)
        native = {"clip": seg.get("clip"), "keyframes": seg.get("common_keyframes"),
                  "aspect": aspect, "duration_us": t_dur}

        panels.append(
            {
                "id": "p_" + uuid.uuid4().hex[:8],
                "image_path": dst_img,
                "image_rel": img_rel,
                "orig_image_path": dst_img,
                "text": panel_text,
                **({"caption_cues": cues, "caption_source_text": panel_text}
                   if len(cues) > 1 or (cues and (is_boss(remap) or len(split_caption(panel_text)) == 1)) else {}),
                "duration": dur_sec,
                "duration_source": "draft",
                "gap_before": gap_before,
                "width": mat.get("width", 0),
                "height": mat.get("height", 0),
                "audio_path": dst_aud,
                "audio_rel": aud_rel,
                "keyframe": "default",
                "effect": "点击选择",
                "transition": "点击选择",
                "sfx": "点击选择",
                "jianying_motion": native,
                **{key: remap[key] for key in ("keyframe", "effect", "transition", "sfx", "motion_plan",
                                              "sfx_key", "subject_fx", "subject_fy", "subject_override", "track_subject", "framing_review", "direction_locks") if key in remap},
            }
        )

        if "direction_plan" in remap:
            panel = panels[-1]
            panel.pop("jianying_motion")
            panel["direction_plan"] = remap["direction_plan"]
            if not (direction_plan.rebind_plan(panel, aspect) and
                    direction_plan.motion_segments(panel, panel["width"], panel["height"], dur_sec, aspect)):
                panel.pop("direction_plan", None)
                panel["jianying_motion"] = native

    final_name = (project_name or folder.name).strip() or "导入剪映草稿"
    LOGGER.info("Jianying storyboard import prepared; panels=%d missing_media=%d voice_track=%s",
                len(panels), len(set(missing)), bool(master_rel))
    return {
        "name": final_name,
        "panels": panels,
        "imported_count": len(panels),
        "missing_count": len(set(missing)),
        "timeline_file": tl_file.name,
        "master_audio_rel": master_rel,
        "master_audio_name": master_name,
    }
