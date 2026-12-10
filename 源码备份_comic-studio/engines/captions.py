"""Build panel-relative subtitle cues for all timeline exporters."""
import math
import os
import re
import subprocess

import numpy as np

from config import FFMPEG_EXE


def split_caption(text):
    """Keep sentence punctuation, join wrapped continuations and bound long cues."""
    lines = []
    for line in (text or "").strip().splitlines():
        line = line.strip()
        if not line:
            continue
        if lines and (lines[-1].endswith(("就", "把", "被", "正要"))
                      or (lines[-1].endswith("了") and line.startswith(("声", "个", "句", "下", "一")))
                      or line.startswith(("着他的", "的眼", "的手"))):
            lines[-1] += line
        else:
            lines.append(line)
    result = []
    for line in lines:
        for part in re.findall(r'.+?(?:[。！？!?；;…]+[”’」』]*|(?<!\d)\.(?=\s|$)|$)', line):
            part = part.strip()
            limit = 42 if part.isascii() else 22
            while len(part) > limit:
                prefix = part[:limit]
                cuts = [m.end() for m in re.finditer(r'[，、,：:\s]', prefix) if m.end() >= limit // 3]
                if not cuts:
                    cuts = [m.start() for m in re.finditer(r'可是|但是|却|突然|然后|因为|于是|而且|只好|竟然', prefix)
                            if m.start() >= limit // 3]
                cut = cuts[-1] if cuts else limit
                result.append(part[:cut].strip())
                part = part[cut:].strip()
            if part:
                result.append(part)
    return result


def _spoken(text):
    return "".join(c.casefold() for c in text if c.isalnum())


def cues_from_words(text, words):
    """Map Edge's 100 ns word offsets to the original text, including punctuation."""
    pieces = split_caption(text)
    tokens = [(word, _spoken(word.get("text", ""))) for word in words]
    tokens = [(word, token) for word, token in tokens if token]
    if not tokens or "".join(token for _, token in tokens) != "".join(map(_spoken, pieces)):
        return []
    starts, ends = [], []
    for word, token in tokens:
        start = word["offset"] / 1e7
        span = word["duration"] / 1e7 / len(token)
        starts.extend(start + i * span for i in range(len(token)))
        ends.extend(start + (i+1) * span for i in range(len(token)))
    cues = []
    pos = 0
    for piece in pieces:
        count = len(_spoken(piece))
        if count == 0:
            return []
        cues.append(dict(text=piece, start=starts[pos], end=ends[pos+count-1]))
        pos += count
    return cues


def _speech_activity(path, offset, length, ffmpeg):
    if not path or not os.path.isfile(path) or not ffmpeg:
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-nostdin", "-ss", str(offset), "-i", str(path),
             "-t", str(length), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
            capture_output=True, timeout=max(10, min(90, length)), check=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        pcm = np.frombuffer(proc.stdout, dtype="<i2")
        blocks = pcm.size // 160
        if blocks < 3:
            return None
        rms = np.sqrt(np.mean(pcm[:blocks*160].astype(float).reshape(-1, 160)**2, axis=1))
        active = rms > max(22, np.percentile(rms, 85) * .065)
        indices = np.flatnonzero(active)
        if not indices.size:
            return None
        first, last = int(indices[0]), int(indices[-1])
        pauses = [((int(a)+1)*.02, int(b)*.02) for a,b in zip(indices, indices[1:]) if b-a >= 5]
        return first*.02, min(length, (last+1)*.02), indices*.02, pauses
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def panel_cues(panel, duration, master_path=None, offset=0., ffmpeg=None):
    text = (panel.get("text") or "").strip()
    pieces = split_caption(text)
    if not pieces or duration <= 0:
        return []
    # Imported cues can contain intentional gaps; keep their display times exactly.
    stored = panel.get("caption_cues") or []
    if stored and panel.get("caption_source_text") == text:
        last = 0.
        checked = []
        for cue in stored:
            try:
                start, end = float(cue["start"]), float(cue["end"])
                if not (math.isfinite(end) and last <= start < end and cue["text"]):
                    break
            except (KeyError, TypeError, ValueError):
                break
            if start < duration:
                checked.append(dict(text=cue["text"], start=start, end=min(duration, end)))
            last = end
        else:
            # A shortened shot must still display its whole script.
            if len(checked) == len(stored):
                return checked
    voice = panel.get("audio_path")
    has_voice = bool(voice and os.path.isfile(voice))
    end = min(duration, float(panel.get("audio_duration") or duration)) if has_voice else duration
    end = end if end > 0 else duration
    activity = _speech_activity(voice if has_voice else master_path, 0 if has_voice else offset,
                                end, ffmpeg or FFMPEG_EXE)
    start, end, active, pauses = activity or (0., end, None, [])
    weights = [max(1, len(_spoken(piece))) for piece in pieces]
    # A long pause must not consume the speaking time allotted to later phrases.
    fractions = np.cumsum(weights[:-1], dtype=float)/sum(weights)
    estimates = [float(active[min(len(active)-1, int(f*len(active)))]) if active is not None and len(active) >= 2*sum(weights)
                 else start+(end-start)*f for f in fractions]
    boundaries = [start, *estimates, end]
    cues = []
    cue_start = start
    for i, expected in enumerate(estimates, 1):
        radius = min(.9, (expected-boundaries[i-1])*.45, (boundaries[i+1]-expected)*.45)
        candidates = [(a,b) for a,b in pauses if a <= expected+radius and b >= expected-radius
                      and a > boundaries[i-1] and b < boundaries[i+1]]
        if candidates:
            a,b = min(candidates, key=lambda pause: abs(sum(pause)/2-expected))
            cue_end, next_start = (a+.08,b-.02) if b-a > .40 else ((a+b)/2,(a+b)/2)
        else:
            cue_end = next_start = expected
        cues.append(dict(text=pieces[i-1], start=cue_start, end=cue_end))
        cue_start = next_start
    cues.append(dict(text=pieces[-1], start=cue_start, end=end))
    return cues
