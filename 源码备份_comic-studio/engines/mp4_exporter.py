import os
import math
import subprocess
import tempfile
from PIL import Image, ImageDraw, ImageFont, ImageOps

from engines.captions import panel_cues
from engines.smart_director import ASPECT_MAP, panel_motion, get_local_visual, get_sfx_file_path, transition_sides

FPS = 24

MP4_ASPECT_MAP = {
    "4:3": (1440, 1080),
    "9:16": (720, 1280),
    "16:9": (1280, 720),
    "3:4": (1080, 1440),
    "1:1": (720, 720),
}


def _find_font(fonts_dir, size):
    candidates = []
    if fonts_dir and os.path.isdir(fonts_dir):
        candidates.append(os.path.join(fonts_dir, "zh-hans.ttf"))
        for name in sorted(os.listdir(fonts_dir)):
            if name.lower().endswith((".ttf", ".otf")):
                candidates.append(os.path.join(fonts_dir, name))
    candidates.extend([
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ])
    for p in candidates:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, int(size))
            except Exception:
                continue
    return ImageFont.load_default()


def _split_lines(text, font, max_pixels):
    lines = []
    for para in (text or "").replace("\r\n", "\n").splitlines():
        cur = ""
        for ch in para:
            if cur and font.getlength(cur + ch) > max_pixels:
                lines.append(cur)
                cur = ""
            cur += ch
        if cur:
            lines.append(cur)
    return lines


def draw_caption_overlay(canvas, text, fonts_dir=None, position="bottom", size=44, color="#FFFFFF"):
    font = _find_font(fonts_dir, size)
    lines = _split_lines(text, font, int(canvas.width * 0.88))
    if not lines:
        return
    draw = ImageDraw.Draw(canvas)
    step = int(size * 1.35)
    pos_map = {
        "top": int(canvas.height * 0.08),
        "middle": (canvas.height - step * len(lines)) // 2,
        "bottom": int(canvas.height * 0.91) - step * len(lines),
    }
    top = pos_map.get(position, pos_map["bottom"])
    stroke_w = max(2, int(size // 14))
    for i, line in enumerate(lines):
        draw.text(
            (canvas.width // 2, top + i * step),
            line,
            font=font,
            anchor="mt",
            fill=color,
            stroke_width=stroke_w,
            stroke_fill="#000000",
        )


def _format_srt_clock(seconds):
    ms = int(round(max(0.0, float(seconds)) * 1000))
    return "%02d:%02d:%02d,%03d" % (
        ms // 3600000,
        (ms // 60000) % 60,
        (ms // 1000) % 60,
        ms % 1000,
    )


def panel_duration(panel, default_duration):
    duration = float(panel.get("duration") or default_duration)
    if (not math.isfinite(duration) or duration <= 0 or
            (duration == 3.5 and not panel.get("duration_source") and not panel.get("audio_path"))):
        return float(default_duration)
    return duration


def _render_timeline(panels, default_duration):
    cursor = 0.0
    end_frame = 0
    for panel in panels:
        has_media = any(os.path.isfile(panel.get(key) or "") for key in ("image_path", "audio_path"))
        if not has_media and not (panel.get("text") or "").strip():
            continue
        gap = float(panel.get("gap_before") or 0)
        if math.isfinite(gap) and gap > 0:
            cursor += gap
            start = max(end_frame, round(cursor * FPS))
            if start > end_frame:
                yield None, end_frame, start
                end_frame = start
        cursor += panel_duration(panel, default_duration)
        stop = max(end_frame + 1, round(cursor * FPS))
        yield panel, end_frame, stop
        end_frame = stop


def export_srt_file(panels, output_srt, default_duration=3.5, master_voice_path=None):
    """将当前分镜表导出为标准 SRT 字幕文件"""
    if not panels:
        raise ValueError("当前项目没有可导出的分镜")
    blocks = []
    cursor = 0.
    for panel in panels:
        if not any(panel.get(k) for k in ("image_path","audio_path","text")):
            continue
        cursor += max(0.,float(panel.get("gap_before") or 0))
        duration = panel_duration(panel, default_duration)
        for cue in panel_cues(panel, duration, master_voice_path, cursor):
            start, stop = (_format_srt_clock(cursor+cue[key]) for key in ("start","end"))
            blocks.append(f"{len(blocks)+1}\n{start} --> {stop}\n{cue['text']}\n")
        cursor += duration
    if not blocks:
        raise ValueError("当前分镜表没有可导出的字幕文案")
    os.makedirs(os.path.dirname(os.path.abspath(output_srt)), exist_ok=True)
    with open(output_srt, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(blocks))
    return {"srt_path": output_srt, "count": len(blocks), "total_duration": round(cursor, 2)}


def generate_cover_image(
    output_path,
    text,
    bg_image_path=None,
    aspect="4:3",
    position="middle",
    font_size=72,
    color="#FFFFFF",
    bg_color="#172337",
    fonts_dir=None,
):
    """一键生成带描边大字标题的漫画解说封面图"""
    size = MP4_ASPECT_MAP.get(aspect, ASPECT_MAP.get(aspect, (1440, 1080)))
    if bg_image_path and os.path.isfile(bg_image_path):
        with Image.open(bg_image_path) as im:
            canvas = ImageOps.fit(ImageOps.exif_transpose(im).convert("RGB"), size)
    else:
        canvas = Image.new("RGB", size, bg_color)
    draw_caption_overlay(
        canvas,
        text=text,
        fonts_dir=fonts_dir,
        position=position,
        size=int(font_size),
        color=color,
    )
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    canvas.save(output_path, "PNG")
    return output_path


def _run_ffmpeg(cmd, timeout=600):
    proc = subprocess.run(
        [str(x) for x in cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="ignore")
        raise RuntimeError(f"FFmpeg 渲染失败：{err[-600:]}")


def _caption_sequence(cues, size, directory, fonts_dir):
    blank = Image.new("RGBA", size)
    blank.save(os.path.join(directory, "cap_blank.png"))
    lines = ["ffconcat version 1.0"]
    def item(name, duration):
        lines.extend([f"file '{name}'", "option framerate 1000", f"duration {duration:.6f}"])
    previous = 0.
    for i,cue in enumerate(cues):
        if cue["start"] > previous:
            item("cap_blank.png", cue["start"]-previous)
        overlay = blank.copy()
        draw_caption_overlay(overlay, cue["text"], fonts_dir, size=max(26,round(min(size)*.048)))
        name = f"cap_{i}.png"
        overlay.save(os.path.join(directory,name))
        item(name,cue["end"]-cue["start"])
        previous = cue["end"]
    lines.extend(["file 'cap_blank.png'", "option framerate 1000"])
    path = os.path.join(directory,"captions.ffconcat")
    with open(path,"w",encoding="ascii") as f:
        f.write("\n".join(lines)+"\n")
    return path


def _motion_filter(image_path, panel, size, duration, frames, aspect, speed, index, directory):
    # A bounded source plate avoids zoompan's 10x zoom ceiling on very long strips.
    w,h = size
    with Image.open(image_path) as im:
        iw,ih = im.size
        _,plan = panel_motion(panel,iw,ih,duration,aspect,speed=speed,index=index)
        props = {t["property_type"]:t["points"] for t in plan["keyframes"]}
        scale = props.get("KFTypeScaleX",[(0.,plan["scale"])])
        tx = props.get("KFTypePositionX",[(0.,plan["tx"])])
        ty = props.get("KFTypePositionY",[(0.,plan["ty"])])
        cover_fit = min(w/iw,h/ih)
        boxes = []
        for (_,sc),(_,x),(_,y) in zip(scale,tx,ty):
            vw,vh=w/(cover_fit*sc),h/(cover_fit*sc)
            left,top=(iw-vw*(1+x))/2,(ih-vh*(1-y))/2
            boxes.append((left,top,left+vw,top+vh))
        x0,y0=math.floor(min(b[0] for b in boxes)),math.floor(min(b[1] for b in boxes))
        x1,y1=math.ceil(max(b[2] for b in boxes)),math.ceil(max(b[3] for b in boxes))
        # Keep pixel aspect exactly 1 by padding in integral units of the canvas ratio.
        common=math.gcd(w,h)
        aw,ah=w//common,h//common
        units=math.ceil(max((x1-x0)/aw,(y1-y0)/ah))
        pw,ph=units*aw,units*ah
        plate=im.crop((x0,y0,x0+pw,y0+ph)).convert("RGB")
        plate_path=os.path.join(directory,"camera.png")
        plate.save(plate_path,compress_level=1)
    def expression(points):
        value=f"{points[-1][1]:.9f}"
        for (a,va),(b,vb) in reversed(list(zip(points,points[1:]))):
            if va==vb and value==f"{va:.9f}":
                continue
            slope=(vb-va)/max(1e-9,b-a)
            value=f"if(lt(on/{FPS},{b:.9f}),{va:.9f}+({slope:.9f})*(on/{FPS}-{a:.9f}),{value})"
        return value
    z=f"({pw*cover_fit/w:.10f})*({expression(scale)})"
    x=f"{iw/2-x0:.6f}-(1+({expression(tx)}))*iw/zoom/2"
    y=f"{ih/2-y0:.6f}-(1-({expression(ty)}))*ih/zoom/2"
    return plate_path,f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s={w}x{h}:fps={FPS},setsar=1"


def _render_panel_segment(
    panel,
    frames,
    size,
    tmp_dir,
    seg_out,
    ffmpeg_exe,
    include_subtitles=True,
    fonts_dir=None,
    overlays=(),
    aspect="4:3", speed=1., index=0, master_path=None, timeline_offset=0.,
):
    w, h = size
    dur = frames / float(FPS)
    cmd = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y", "-filter_complex_threads", "2"]

    img_path = panel.get("image_path") or ""
    if img_path and os.path.isfile(img_path):
        plate, chain = _motion_filter(img_path,panel,size,dur,frames,aspect,speed,index,tmp_dir)
        cmd += ["-loop", "1", "-framerate", str(FPS), "-i", plate]
    else:
        chain = "setsar=1"
        cmd += ["-f", "lavfi", "-i", f"color=c=0x1e293b:s={w}x{h}:r={FPS}"]

    audio_path = panel.get("audio_path") or ""
    if audio_path and os.path.isfile(audio_path):
        cmd += ["-i", audio_path]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

    sfx_path = None
    sfx_key = panel.get("sfx_key") or ""
    if sfx_key:
        sfx_path, _ = get_sfx_file_path(sfx_key)
    if not sfx_path:
        sfx_label = (panel.get("sfx") or "").strip()
        if sfx_label and sfx_label not in ("点击选择", "无"):
            sfx_path, _ = get_sfx_file_path(sfx_label)
    if sfx_path and os.path.isfile(sfx_path):
        cmd += ["-i", sfx_path]
    else:
        sfx_path = None

    filt = "[0:v]" + chain
    input_idx = 3 if sfx_path else 2
    for asset, source_start, start, length, cover in overlays:
        cmd += ["-i", asset["path"]]
        scaling = f"scale={w}:{h}:force_original_aspect_ratio={'increase' if cover else 'decrease'}"
        filt += (
            f"[base{input_idx}];[{input_idx}:v]fps={FPS},"
            f"trim=start_frame={source_start}:end_frame={source_start + length},"
            f"setpts=PTS-STARTPTS+{start}/{FPS}/TB,{scaling},setsar=1[overlay{input_idx}];"
            f"[base{input_idx}][overlay{input_idx}]overlay=(W-w)/2:(H-h)/2:"
            f"eof_action=pass:repeatlast=0:enable='gte(t,{start}/{FPS})'"
        )
        input_idx += 1

    cues = panel_cues(panel,dur,master_path,timeline_offset,ffmpeg_exe) if include_subtitles else []
    if cues:
        sequence = _caption_sequence(cues,size,tmp_dir,fonts_dir)
        cmd += ["-f","concat","-safe","0","-i",sequence]
        filt += f"[base];[base][{input_idx}:v]overlay=0:0"

    filt += "[v];[1:a]aresample=48000,aformat=channel_layouts=stereo,apad"
    if sfx_path:
        filt += "[voice];[2:a]volume=0.55[fx];[voice][fx]amix=inputs=2:duration=first:normalize=0"
    filt += "[a]"

    cmd += [
        "-filter_complex",
        filt,
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-t",
        f"{dur:.6f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        seg_out,
    ]
    _run_ffmpeg(cmd, timeout=max(300, int(dur) * 8))


def _plan_local_overlays(timeline):
    overlays = [[] for _ in timeline]
    for idx, (panel, start, stop) in enumerate(timeline):
        if panel is None:
            continue
        frames = stop - start
        effect = get_local_visual("effect", (panel.get("effect") or "").strip())
        if effect:
            overlays[idx].insert(0, (effect, 0, 0, min(frames, round(effect["duration"] * FPS)), False))
        transition = get_local_visual("transition", (panel.get("transition") or "").strip())
        if idx == 0 or not transition or timeline[idx - 1][0] is None:
            continue
        previous_frames = start - timeline[idx - 1][1]
        before, after, half = transition_sides(transition, previous_frames, frames, FPS)
        if before and after:
            overlays[idx - 1].append((transition, half - before, previous_frames - before, before, True))
            overlays[idx].append((transition, half, 0, after, True))
    return overlays


def export_mp4_video(
    panels,
    output_mp4,
    aspect="4:3",
    default_duration=3.5,
    include_subtitles=True,
    bgm_path=None,
    bgm_volume=0.10,
    master_voice_path=None,
    ffmpeg_exe=None,
    fonts_dir=None,
    progress_cb=None,
    speed_scale=1.,
):
    """纯本地离线渲染 MP4 成片（支持运镜、硬字幕、配音、音效与 BGM 混音）"""
    if not ffmpeg_exe or not os.path.isfile(ffmpeg_exe):
        raise RuntimeError("未找到本地 FFmpeg 渲染引擎 (tools/ffmpeg/ffmpeg.exe)")

    timeline = list(_render_timeline(panels, default_duration))
    if not timeline:
        raise ValueError("当前项目没有可渲染的分镜内容")

    size = MP4_ASPECT_MAP.get(aspect, ASPECT_MAP.get(aspect, (1440, 1080)))
    output_dir = os.path.dirname(os.path.abspath(output_mp4))
    os.makedirs(output_dir, exist_ok=True)

    total_frames = timeline[-1][2]
    panel_count = sum(panel is not None for panel, _, _ in timeline)
    overlays = _plan_local_overlays(timeline)
    with tempfile.TemporaryDirectory(prefix="cs_mp4_", dir=output_dir) as tmp_dir:
        concat_lines = []
        for idx, (panel, start, stop) in enumerate(timeline):
            if progress_cb:
                progress_cb(idx + 1, len(timeline), f"🎬 正在渲染第 {idx + 1} / {len(timeline)} 段...")
            seg_name = f"seg_{idx:05d}.mp4"
            seg_path = os.path.join(tmp_dir, seg_name)
            _render_panel_segment(
                panel=panel or {"keyframe": "none"},
                frames=stop - start,
                size=size,
                tmp_dir=tmp_dir,
                seg_out=seg_path,
                ffmpeg_exe=ffmpeg_exe,
                include_subtitles=include_subtitles,
                fonts_dir=fonts_dir,
                overlays=overlays[idx], aspect=aspect, speed=speed_scale, index=idx,
                master_path=master_voice_path, timeline_offset=start/FPS,
            )
            concat_lines.append(f"file '{seg_name}'")

        list_txt = os.path.join(tmp_dir, "concat.txt")
        with open(list_txt, "w", encoding="ascii") as f:
            f.write("\n".join(concat_lines))

        if progress_cb:
            progress_cb(len(timeline), len(timeline), "🎬 正在合并音视频轨并封装 MP4...")

        cmd = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "1", "-i", list_txt]
        has_master = bool(master_voice_path and os.path.isfile(master_voice_path))
        has_bgm = bool(bgm_path and os.path.isfile(bgm_path))

        if has_master and has_bgm:
            cmd += [
                "-i", master_voice_path,
                "-stream_loop", "-1", "-i", bgm_path,
                "-filter_complex",
                f"[0:a][1:a]amix=inputs=2:duration=first:normalize=0[v_a];"
                f"[2:a]volume={float(bgm_volume)}[m];"
                f"[v_a][m]amix=inputs=2:duration=first:normalize=0[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            ]
        elif has_master:
            cmd += [
                "-i", master_voice_path,
                "-filter_complex",
                "[0:a][1:a]amix=inputs=2:duration=first:normalize=0[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            ]
        elif has_bgm:
            cmd += [
                "-stream_loop", "-1", "-i", bgm_path,
                "-filter_complex",
                f"[1:a]volume={float(bgm_volume)}[m];"
                f"[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            ]
        else:
            cmd += ["-c", "copy"]

        staged_mp4 = os.path.join(tmp_dir, "output.mp4")
        cmd += ["-movflags", "+faststart", staged_mp4]
        _run_ffmpeg(cmd, timeout=1800)
        os.replace(staged_mp4, output_mp4)

    return {
        "mp4_path": output_mp4,
        "panel_count": panel_count,
        "total_duration": round(total_frames / float(FPS), 2),
        "resolution": f"{size[0]}x{size[1]}",
    }
