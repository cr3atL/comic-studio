"""V2 subtitle presentation and preflight checks for generated Jianying timelines."""
import json
import math
import re
import unicodedata
import wave

import numpy as np
from pathlib import Path

from engines.boss_style import is_boss


def prepare_sound(source, dest):
    """Write only a local export copy. The seven original samples are mono PCM."""
    try:
        with wave.open(str(source), "rb") as wav:
            channels, rate, frames = wav.getnchannels(), wav.getframerate(), wav.getnframes()
            if (channels not in (1, 2) or wav.getsampwidth() != 2 or not 0 < frames <= rate*30
                    or not 8000 <= rate <= 192000):
                raise ValueError("V2 音效需要 16 位单声道或双声道 PCM WAV。")
            pcm = np.frombuffer(wav.readframes(frames), dtype="<i2").reshape(frames, channels)
        if rate != 44100:
            times = np.arange(round(frames*44100/rate))*rate/44100
            pcm = np.stack([np.interp(times, np.arange(frames), c) for c in pcm.T], axis=1).astype("<i2")
        if channels == 1:
            pcm = pcm.repeat(2, axis=1)
        with wave.open(str(dest), "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(44100)
            out.writeframes(pcm.tobytes())
        return len(pcm)/44100
    except (wave.Error, EOFError) as exc:
        raise ValueError("V2 音效文件无法读取。") from exc


def _units(ch):
    # Twentieths of a visual character avoid floating-point drift at 14.
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 20
    return 9 if ch in " ·.,!?;:'\"-" else 12


def visual_width(text):
    return sum(map(_units, text))/20


def _lines(text):
    text = re.sub(r"\s+", " ", text).strip()
    cuts = [0]
    for ch in text:
        cuts.append(cuts[-1]+_units(ch))
    i = 0
    while cuts[-1]-cuts[i] > 280:
        # Balance the last pair instead of leaving one word on a flash frame.
        target = min(280, (cuts[-1]-cuts[i])/math.ceil((cuts[-1]-cuts[i])/280))
        choices = []
        for j in range(i+1, len(text)):
            span = cuts[j]-cuts[i]
            if span > 280:
                break
            cost = abs(target-span)
            if text[j-1] in " ，。？！；、,.!?":
                cost -= 36
            if text[j] in " ，。？！；、,.!?”）" or unicodedata.combining(text[j]):
                cost += 80
            if all(c.isascii() and c.isalnum() for c in text[j-1:j+1]):
                cost += 55
            if text.startswith(("但是", "然后", "只是", "突然", "所以", "因为", "却"), j):
                cost -= 24
            if cuts[-1]-cuts[i] <= 560 and cuts[-1]-cuts[j] > 280:
                cost += 1000
            choices.append((cost, j))
        j = min(choices)[1]
        yield text[i:j].strip()
        i = j
    if text[i:].strip():
        yield text[i:].strip()


def export_cues(panel, cues):
    if not is_boss(panel):
        return cues
    result = []
    for cue in cues:
        lines = [line for line in _lines(cue["text"]) if line]
        weights = [max(1, visual_width(line)) for line in lines]
        total = sum(weights)
        cursor = start = cue["start"]
        end = cue["end"]
        used = 0
        for i, line in enumerate(lines):
            used += weights[i]
            stop = end if i == len(lines)-1 else start+(end-start)*used/total
            result.append(dict(text=line, start=cursor, end=stop))
            cursor = stop
    return result


def original_captions(remap, displayed, script):
    """Restore the author's sentence timing only when Jianying subtitles still match."""
    original = remap.get("source_cues")
    if is_boss(remap) and isinstance(original, list) and isinstance(remap.get("source_script"), str):
        try:
            split = export_cues(remap, original)
            if displayed and len(split) == len(displayed) and all(
                a["text"] == b["text"] and all(abs(a[k]-b[k]) < .000002 for k in ("start", "end"))
                for a, b in zip(split, displayed)
            ):
                return original, remap["source_script"]
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return displayed, script


def validate_draft(doc, styled_text_ids, styled_shot_ids):
    """Check references, ordered tracks, native timings and subtitle widths before writing."""
    materials = doc["materials"]
    refs = {item["id"]: item for key in ("videos", "audios", "video_effects", "transitions", "texts")
            for item in materials[key]}
    for media in materials["videos"]+materials["audios"]:
        if not Path(media["path"]).is_file():
            raise ValueError("剪映草稿质检失败，素材文件缺失。")
    inspected = set()
    for track in doc["tracks"]:
        previous = 0
        for seg in track["segments"]:
            material = refs.get(seg["material_id"])
            if material is None or any(k not in refs for k in seg.get("extra_material_refs", [])):
                raise ValueError("剪映草稿质检失败，轨道引用了无效素材。")
            target = seg["target_timerange"]
            start, duration = target["start"], target["duration"]
            if start < previous or duration <= 0 or start+duration > doc["duration"]:
                raise ValueError("剪映草稿质检失败，轨道时间越界或出现重叠。")
            previous = start+duration
            source = seg.get("source_timerange")
            if source and (source["start"] < 0 or source["duration"] <= 0
                           or source["start"] + source["duration"] > material["duration"]):
                raise ValueError("剪映草稿质检失败，素材片段超过源文件时长。")
            if seg["material_id"] in styled_text_ids:
                text = json.loads(material["content"])["text"]
                if len(text.splitlines()) != 1 or visual_width(text) > 14:
                    raise ValueError("剪映草稿质检失败，字幕超过单行宽度。")
                inspected.add(seg["material_id"])
            if seg["id"] in styled_shot_ids:
                for curve in seg["common_keyframes"]:
                    last = -1
                    for point in curve["keyframe_list"]:
                        time = point["time_offset"]
                        if (not last < time <= duration or point["curveType"] != "Line"
                                or not all(math.isfinite(x) for x in point["values"])):
                            raise ValueError("剪映草稿质检失败，运镜关键帧或插值无效。")
                        last = time
                inspected.add(seg["id"])
    if inspected != styled_text_ids | styled_shot_ids:
        raise ValueError("剪映草稿质检失败，缺少编排镜头或字幕。")
    return {"checked_shots": len(styled_shot_ids), "checked_subtitles": len(styled_text_ids)}
