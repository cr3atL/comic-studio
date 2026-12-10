import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

from diagnostics import LOGGER
from engines.captions import cues_from_words, split_caption

VOICE_PRESETS = [
    {"id": "zh-CN-YunxiNeural", "label": "云希 (男声·年轻自然·推荐漫剧)"},
    {"id": "zh-CN-YunjianNeural", "label": "云健 (男声·沉稳悬疑/解说)"},
    {"id": "zh-CN-XiaoxiaoNeural", "label": "晓晓 (女声·温暖清晰)"},
    {"id": "zh-CN-XiaoyiNeural", "label": "晓伊 (女声·活泼动漫感)"},
    {"id": "zh-CN-YunyangNeural", "label": "云扬 (男声·新闻播报)"},
    {"id": "zh-TW-HsiaoChenNeural", "label": "晓臻 (台湾女声)"},
    {"id": "ja-JP-NanamiNeural", "label": "Nanami (日语女声)"},
    {"id": "en-US-AriaNeural", "label": "Aria (英语女声)"},
    {"id": "piper:zh_CN-huayan-medium", "label": "华严 (女声·本地高速 Piper · 断网可用)"},
]


def _wrap_text(text, font, max_width, draw):
    lines = []
    for para in text.replace("\r\n", "\n").split("\n"):
        if not para:
            lines.append("")
            continue
        cur = ""
        for ch in para:
            test = cur + ch
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] - bbox[0] <= max_width or not cur:
                cur = test
            else:
                lines.append(cur)
                cur = ch
        if cur:
            lines.append(cur)
    return lines


def typeset_comic_text(
    image_path,
    output_path,
    text,
    fonts_dir,
    font_name="zh-hans.ttf",
    font_size=36,
    x_ratio=0.5,
    y_ratio=0.85,
    max_width_ratio=0.8,
    text_color="#111111",
    stroke_color="#FFFFFF",
    stroke_width=3,
    bg_enabled=True,
    bg_color="#FFFFFF",
    bg_opacity=235,
    align="center",
):
    """在漫画图片指定位置绘制多语言嵌字/对话框文字"""
    img = Image.open(image_path).convert("RGBA")
    w, h = img.size

    font_path = os.path.join(fonts_dir, font_name)
    if not os.path.isfile(font_path):
        # 回退到目录中任意字体或系统默认字体
        font_obj = ImageFont.load_default()
        if os.path.isdir(fonts_dir):
            for f in os.listdir(fonts_dir):
                if f.lower().endswith((".ttf", ".otf")):
                    font_obj = ImageFont.truetype(os.path.join(fonts_dir, f), int(font_size))
                    break
    else:
        font_obj = ImageFont.truetype(font_path, int(font_size))

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    max_w = max(80, int(w * float(max_width_ratio)))
    lines = _wrap_text(text, font_obj, max_w, draw)
    line_heights = []
    line_widths = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line or "测", font=font_obj)
        line_widths.append(bbox[2] - bbox[0])
        line_heights.append(bbox[3] - bbox[1])

    line_gap = max(6, int(font_size * 0.25))
    total_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)
    box_w = max(line_widths) if line_widths else 100

    cx = int(w * float(x_ratio))
    cy = int(h * float(y_ratio))
    pad_x = max(14, int(font_size * 0.45))
    pad_y = max(10, int(font_size * 0.35))

    x0 = max(4, min(w - box_w - pad_x * 2 - 4, cx - box_w // 2 - pad_x))
    y0 = max(4, min(h - total_h - pad_y * 2 - 4, cy - total_h // 2 - pad_y))
    x1 = min(w - 4, x0 + box_w + pad_x * 2)
    y1 = min(h - 4, y0 + total_h + pad_y * 2)

    if bg_enabled:
        hex_c = bg_color.lstrip("#")
        r = int(hex_c[0:2], 16)
        g = int(hex_c[2:4], 16)
        b = int(hex_c[4:6], 16)
        a = max(0, min(255, int(bg_opacity)))
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=max(10, int(font_size * 0.35)),
            fill=(r, g, b, a),
            outline=(30, 30, 30, min(255, a)),
            width=2,
        )

    cur_y = y0 + pad_y
    for i, line in enumerate(lines):
        lw = line_widths[i]
        if align == "left":
            tx = x0 + pad_x
        elif align == "right":
            tx = x1 - pad_x - lw
        else:
            tx = x0 + pad_x + (box_w - lw) // 2
        draw.text(
            (tx, cur_y),
            line,
            font=font_obj,
            fill=text_color,
            stroke_width=int(stroke_width),
            stroke_fill=stroke_color,
        )
        cur_y += line_heights[i] + line_gap

    out = Image.alpha_composite(img, overlay).convert("RGB")
    out.save(output_path, "PNG")
    return output_path


def _parse_srt_duration_seconds(srt_path):
    """从 edge-tts 生成的 SRT/VTT 字幕中精确解析音频总时长（秒）"""
    if not os.path.isfile(srt_path):
        return 0.0
    try:
        with open(srt_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        matches = re.findall(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})", content)
        if not matches:
            return 0.0
        h, m, s, ms = matches[-1]
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0
    except Exception:
        return 0.0


def _win_short_path(path):
    """Windows 下获取 8.3 短路径，避免 C/C++ 工具（如 espeak-ng）遇到中文路径报错"""
    if os.name != "nt" or not path:
        return path
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(512)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 512)
        if n > 0:
            return buf.value
    except Exception:
        pass
    return path


def _piper_command(piper_exe, piper_model, rate):
    if not piper_exe or not os.path.isfile(piper_exe):
        raise RuntimeError("未找到本地 Piper 配音引擎 (tools/piper/piper.exe)")
    if not piper_model or not os.path.isfile(piper_model):
        raise RuntimeError("未找到本地 Piper 语音模型 (zh_CN-huayan-medium.onnx)")

    # 将 "+10%" / "-15%" 转换为 Piper 的 length_scale（越小语速越快）
    m = re.match(r"([+-]?\d+)", str(rate or "0").strip())
    pct = int(m.group(1)) if m else 0
    pct = max(-50, min(100, pct))
    length_scale = round(1.0 / max(0.5, 1.0 + pct / 100.0), 3)

    piper_dir = os.path.dirname(os.path.abspath(piper_exe))
    try:
        model_arg = os.path.relpath(os.path.abspath(piper_model), piper_dir)
        if model_arg.startswith(".."):
            model_arg = _win_short_path(piper_model)
    except ValueError:
        model_arg = _win_short_path(piper_model)

    cmd = [piper_exe, "--model", model_arg, "--length_scale", str(length_scale)]
    if os.path.isdir(os.path.join(piper_dir, "espeak-ng-data")):
        cmd += ["--espeak_data", "espeak-ng-data"]
    return cmd, piper_dir


def _generate_piper_tts(
    clean_text,
    output_mp3,
    piper_exe,
    piper_model,
    rate="+0%",
    ffmpeg_exe=None,
):
    """使用本地 Piper ONNX 模型纯离线合成中文语音（兼容任意中文目录路径）"""
    cmd, piper_dir = _piper_command(piper_exe, piper_model, rate)
    want_mp3 = output_mp3.lower().endswith(".mp3")
    os.makedirs(os.path.dirname(os.path.abspath(output_mp3)), exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="piper_") as td:
        tmp_wav = os.path.join(_win_short_path(td), "out.wav")
        proc = subprocess.run(
            [*cmd, "--output_file", tmp_wav],
            input=clean_text.encode("utf-8"),
            cwd=piper_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=300,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        if proc.returncode != 0 or not os.path.isfile(tmp_wav) or os.path.getsize(tmp_wav) == 0:
            err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"本地离线 Piper 配音失败：{err[-300:]}")

        dur = 0.0
        try:
            with wave.open(tmp_wav, "rb") as wf:
                frames = wf.getnframes()
                fr = wf.getframerate()
                if fr > 0:
                    dur = frames / float(fr)
        except Exception:
            dur = max(1.5, os.path.getsize(tmp_wav) / 44100.0)

        final_path = output_mp3
        if want_mp3 and ffmpeg_exe and os.path.isfile(ffmpeg_exe):
            conv = subprocess.run(
                [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    tmp_wav,
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "160k",
                    output_mp3,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            if conv.returncode != 0 or not os.path.isfile(output_mp3) or os.path.getsize(output_mp3) == 0:
                fallback_wav = os.path.splitext(output_mp3)[0] + ".wav"
                shutil.copy2(tmp_wav, fallback_wav)
                final_path = fallback_wav
        else:
            if want_mp3:
                final_path = os.path.splitext(output_mp3)[0] + ".wav"
            shutil.copy2(tmp_wav, final_path)

    return {
        "audio_path": final_path,
        "srt_path": "",
        "audio_duration": dur,
        "duration": round(dur + 0.25, 2),
    }


def audio_duration_seconds(path, ffprobe_exe=None):
    """读取素材的实际长度，区别于分镜预留的停顿。"""
    with open(path, "rb") as stream:
        signature = stream.read(12)
    if signature.startswith(b"RIFF") and signature[8:] == b"WAVE":
        try:
            with wave.open(str(path), "rb") as wav:
                return wav.getnframes() / wav.getframerate()
        except (wave.Error, EOFError):
            pass
    if ffprobe_exe and os.path.isfile(ffprobe_exe):
        try:
            result = subprocess.run(
                [ffprobe_exe, "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=duration:format=duration", "-of", "json", str(path)],
                capture_output=True, timeout=10, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            info = json.loads(result.stdout)
            streams = info.get("streams") or []
            if streams:
                for value in (streams[0].get("duration"), info.get("format", {}).get("duration")):
                    if value not in (None, "N/A"):
                        seconds = float(value)
                        if math.isfinite(seconds) and seconds > 0:
                            return seconds
        except (OSError, ValueError, subprocess.SubprocessError):
            LOGGER.warning("Could not probe voice material; file=%s", Path(path).name, exc_info=True)
    return 0.0


def _voice_result(path, seconds):
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("生成的音频没有有效时长")
    return {
        "audio_path": str(path),
        "srt_path": "",
        "audio_duration": seconds,
        "duration": round(seconds + 0.25, 3),
    }


async def _synthesize_edge(text, destination, voice, rate, pitch, connector=None):
    import edge_tts
    from edge_tts.constants import MP3_BITRATE_BPS

    destination = Path(destination)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".part", delete=False) as output:
            temporary = Path(output.name)
            words = []
            comm = edge_tts.Communicate(text.strip(), voice=voice, rate=rate, pitch=pitch, boundary="WordBoundary",
                                        connector=connector, connect_timeout=12, receive_timeout=25)
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    output.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    words.append(chunk)
            seconds = output.tell() * 8 / MP3_BITRATE_BPS
        result = _voice_result(destination, seconds)
        result["caption_cues"] = cues_from_words(text, words)
        temporary.replace(destination)
        return result
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def generate_tts_batch(jobs, voice, rate, *, piper_exe=None, piper_model=None, on_result=None):
    """Generate matching clips in input order. A failed clip leaves a None entry."""
    results = [None] * len(jobs)
    if not jobs:
        return results

    def report(index, result=None):
        results[index] = result
        if on_result:
            on_result(index, result)

    if voice.startswith("piper:"):
        cmd, cwd = _piper_command(piper_exe, piper_model, rate)
        with tempfile.TemporaryDirectory(prefix="piper-batch-") as directory:
            cache = Path(_win_short_path(directory))
            pieces = [split_caption(text) for text, _ in jobs]
            inputs = [{"text": phrase, "output_file": str(cache / f"{index}-{part}.wav")}
                      for index, phrases in enumerate(pieces) for part, phrase in enumerate(phrases)]
            payload = "".join(json.dumps(job, ensure_ascii=False) + "\n" for job in inputs).encode("utf-8")
            try:
                process = subprocess.run([*cmd, "--json-input"], cwd=cwd, input=payload, capture_output=True,
                                         timeout=max(90, min(3600, 12 * len(inputs))),
                                         creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                if process.returncode:
                    LOGGER.warning("Piper batch exited with errors; code=%d", process.returncode)
            except subprocess.TimeoutExpired:
                LOGGER.warning("Piper batch timed out; jobs=%d", len(jobs))
            for index, (_, destination) in enumerate(jobs):
                combined = cache / f"row-{index}.wav"
                try:
                    cues = []
                    samples = 0
                    with wave.open(str(combined), "wb") as output:
                        for part, phrase in enumerate(pieces[index]):
                            with wave.open(str(cache / f"{index}-{part}.wav"), "rb") as clip:
                                if part == 0:
                                    output.setparams(clip.getparams())
                                fmt = (clip.getnchannels(), clip.getsampwidth(), clip.getframerate())
                                if fmt != (output.getnchannels(), output.getsampwidth(), output.getframerate()):
                                    raise ValueError("分句音频格式不一致")
                                data = clip.readframes(clip.getnframes())
                                frames = len(data) // (fmt[0] * fmt[1])
                                if not frames:
                                    raise ValueError("分句音频为空")
                                cues.append(dict(text=phrase,start=samples/fmt[2],end=(samples+frames)/fmt[2]))
                                output.writeframesraw(data)
                                samples += frames
                    result = _voice_result(destination, cues[-1]["end"])
                    result["caption_cues"] = cues
                    shutil.copyfile(combined, destination)
                except (OSError, ValueError, wave.Error, EOFError, IndexError):
                    LOGGER.warning("Piper voice unavailable; row=%d", index + 1)
                    result = None
                report(index, result)
        return results

    async def synthesize():
        from aiohttp import TCPConnector

        gate = asyncio.Semaphore(4)
        async with TCPConnector(limit=4) as connector:
            async def run_one(index, text, path):
                async with gate:
                    try:
                        result = await asyncio.wait_for(
                            _synthesize_edge(text, path, voice, rate, "+0Hz", connector), 120)
                    except Exception as exc:
                        LOGGER.warning("Edge voice failed; row=%d error=%s status=%s",
                                       index + 1, type(exc).__name__, getattr(exc, "status", None))
                        result = None
                report(index, result)

            await asyncio.gather(*(run_one(index, text, path) for index, (text, path) in enumerate(jobs)))

    asyncio.run(synthesize())
    return results


def generate_tts_audio(
    text,
    output_mp3,
    python_exe="python",
    voice="zh-CN-YunxiNeural",
    rate="+0%",
    pitch="+0Hz",
    piper_exe=None,
    piper_model=None,
    ffmpeg_exe=None,
):
    """生成 MP3/WAV 配音及准确时长（支持 Edge-TTS 在线配音与 Piper 本地纯离线配音）"""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("配音文案不能为空")

    os.makedirs(os.path.dirname(output_mp3), exist_ok=True)
    if str(voice or "").startswith("piper:"):
        return _generate_piper_tts(
            clean_text=clean_text,
            output_mp3=output_mp3,
            piper_exe=piper_exe,
            piper_model=piper_model,
            rate=rate,
            ffmpeg_exe=ffmpeg_exe,
        )

    srt_path = os.path.splitext(output_mp3)[0] + ".srt"

    # 1. 优先直接调用当前进程内置的 edge_tts（绿色打包版无需外部 python.exe）
    try:
        import edge_tts
    except ImportError:
        pass
    else:
        return asyncio.run(_synthesize_edge(clean_text, output_mp3, voice, rate, pitch))

    # 2. 回退：外部 python -m edge_tts（供 Python 3.8 Flask 后端使用）
    cmd = [
        python_exe,
        "-m",
        "edge_tts",
        "--voice",
        voice,
        f"--rate={rate}",
        f"--pitch={pitch}",
        "--text",
        clean_text,
        "--write-media",
        output_mp3,
        "--write-subtitles",
        srt_path,
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    if proc.returncode != 0 or not os.path.isfile(output_mp3):
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Edge-TTS 配音失败：{err[:300]}")

    dur = _parse_srt_duration_seconds(srt_path)
    if dur <= 0.1:
        dur = max(1.5, os.path.getsize(output_mp3) / 6000.0)
    return {
        "audio_path": output_mp3,
        "srt_path": srt_path if os.path.isfile(srt_path) else "",
        "duration": round(dur + 0.25, 2),
    }
