"""
整话漫画极速导出引擎（方案 A：有序原图文件夹 + 自动拼好 AI 高清读图页）

支持网页原图、滚屏截帧和带定位信息的整话译文。
"""

import os
import re
import json
import math
import time
import shutil
import tempfile
from itertools import count
from pathlib import Path, PureWindowsPath
from collections import defaultdict
from urllib.parse import unquote
from PIL import Image, ImageDraw, ImageFont
from diagnostics import LOGGER
from engines.slicer import iter_scroll_strips


def _detect_default_export_dir() -> str:
    try:
        from config import IS_FROZEN, BASE_DIR, DEFAULT_DATA_DIR
        if IS_FROZEN:
            return os.path.join(BASE_DIR, "漫画图片")
        if os.path.isdir("F:\\"):
            return r"F:\漫画图片"
        return os.path.join(DEFAULT_DATA_DIR, "漫画图片")
    except Exception:
        return r"F:\漫画图片" if os.path.isdir("F:\\") else os.path.join(os.path.expanduser("~"), "ComicStudio_Chapters")


DEFAULT_EXPORT_DIR = _detect_default_export_dir()


def sanitize_chapter_title(title: str, source_url: str = "") -> str:
    """将网页标题清洗为干净、可读的 Windows 文件夹名。"""
    raw = (title or "").strip()
    # 去掉常见漫画站尾部冗余词
    noise_patterns = [
        r"[｜|]\s*官方在线漫画全集.*$",
        r"[-_—]\s*(快看漫画|腾讯动漫|哔哩哔哩漫画|B站漫画|漫蛙|拷贝漫画|包子漫画).*$",
        r"[｜|]\s*(快看漫画|腾讯动漫|哔哩哔哩漫画).*$",
    ]
    for pat in noise_patterns:
        raw = re.sub(pat, "", raw, flags=re.IGNORECASE).strip()

    # 替换非法文件名字符
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f｜]+', "_", raw)
    raw = re.sub(r"[！!？?：:；;，,。、\s]+", "_", raw)
    raw = re.sub(r"_+", "_", raw).strip("_. ")

    if len(raw) > 56:
        raw = raw[:56].rstrip("_. ")

    if not raw:
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", (source_url or "").split("?")[0][-28:]).strip("_")
        ts = time.strftime("%Y%m%d_%H%M%S")
        raw = f"漫画整话_{slug}_{ts}" if slug else f"漫画整话_{ts}"
    if PureWindowsPath(raw).is_reserved():
        raw = f"漫画_{raw}"
    return raw


def _natural_sort_key(path: str):
    name = os.path.basename(path)
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def _filter_comic_images_by_dominant_width(candidates):
    """
    candidates: list[(path, w, h, file_size)]
    自动识别漫画主栏宽度（按张数与总像素面积加权），过滤网页图标、广告横幅与推荐小图。
    """
    valid = [c for c in candidates if c[1] >= 380 and c[2] >= 60]
    if len(valid) <= 2:
        return [c[0] for c in valid]

    # 按 60px 宽度分桶统计总像素高度，找出真正的漫画正文栏宽
    buckets = defaultdict(list)
    for item in valid:
        b = int(round(item[1] / 60.0)) * 60
        buckets[b].append(item)

    best_bucket = max(
        buckets.items(),
        key=lambda kv: (len(kv[1]) * 1000 + sum(x[2] for x in kv[1])),
    )[1]
    dom_w = sum(x[1] for x in best_bucket) / max(1, len(best_bucket))

    filtered = []
    for path, w, h, sz in valid:
        ratio = w / max(1.0, dom_w)
        if 0.72 <= ratio <= 1.32:
            # 过滤纯极小占位像素（< 3KB 且很扁）
            if sz < 3000 and h < 120:
                continue
            filtered.append(path)

    return filtered if filtered else [c[0] for c in valid]


def extract_ordered_images_from_complete_html(html_path: str) -> list[str]:
    """
    解析 Chromium CompleteHtmlSaveFormat 保存出来的 .html 及同级 *_files 目录，
    严格按网页阅读顺序返回高清漫画原图路径列表。
    """
    if not html_path or not os.path.isfile(html_path):
        return []

    base_dir = os.path.dirname(os.path.abspath(html_path))
    with open(html_path, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()

    # 提取指向 *_files/ 的所有图片引用（严格保持 HTML 中出现的先后顺序）
    raw_refs = re.findall(
        r'(?:src|data-src|data-original|data-lazy-src)\s*=\s*["\']([^"\']*?_files/[^"\']+)["\']',
        text,
        flags=re.IGNORECASE,
    )

    candidates = []
    seen = set()
    for ref in raw_refs:
        rel = unquote(ref.split("?")[0].split("#")[0]).replace("\\", "/").lstrip("./")
        full = os.path.normpath(os.path.join(base_dir, rel))
        if full in seen or not os.path.isfile(full):
            continue
        low = os.path.basename(full).lower()
        if low.endswith((".js", ".css", ".下载", ".woff", ".woff2", ".ttf", ".svg", ".ico")):
            continue
        try:
            sz = os.path.getsize(full)
            if sz < 2048:
                continue
            with Image.open(full) as im:
                w, h = im.size
            seen.add(full)
            candidates.append((full, w, h, sz))
        except Exception:
            continue

    ordered = _filter_comic_images_by_dominant_width(candidates)
    if len(ordered) >= 3:
        return ordered

    # 兜底：若 HTML 引用路径格式特殊，直接扫描同级 *_files 目录中的大图
    stem = os.path.splitext(os.path.basename(html_path))[0]
    files_dir = os.path.join(base_dir, f"{stem}_files")
    if os.path.isdir(files_dir):
        fb = []
        for fn in sorted(os.listdir(files_dir), key=_natural_sort_key):
            full = os.path.join(files_dir, fn)
            if not os.path.isfile(full):
                continue
            low = fn.lower()
            if low.endswith((".js", ".css", ".下载", ".woff", ".woff2", ".ttf", ".svg", ".ico")):
                continue
            try:
                sz = os.path.getsize(full)
                if sz < 8192:
                    continue
                with Image.open(full) as im:
                    w, h = im.size
                fb.append((full, w, h, sz))
            except Exception:
                continue
        fb_ordered = _filter_comic_images_by_dominant_width(fb)
        if len(fb_ordered) > len(ordered):
            return fb_ordered

    return ordered


def _build_ai_reading_sheets(raw_image_paths: list[str], sheets_dir: str, label_prefix: str = "COL") -> list[str]:
    """
    将有序原图自动拼装为清晰 3 栏 AI 读图页（每栏 680px 宽 × ~2600px 高，带红色栏号顶栏），
    保证 AI 读图不漏一格、文字气泡 100% 清晰锐利。
    """
    os.makedirs(sheets_dir, exist_ok=True)
    col_w = 680
    max_col_h = 2600
    columns = []
    cur_imgs = []
    cur_h = 0

    for p in raw_image_paths:
        with Image.open(p) as im:
            w, h = im.size
        nh = max(1, int(round(h * col_w / float(w))))

        # 单张超高图（> 2600px 缩放后）先单独按 2400px 切段放入列
        if nh > max_col_h:
            if cur_imgs:
                columns.append((cur_imgs, cur_h))
                cur_imgs = []
                cur_h = 0
            for y0 in range(0, nh, 2400):
                y1 = min(nh, y0 + 2400)
                columns.append(([(p, y1 - y0, (0, y0 * h / nh, w, y1 * h / nh))], y1 - y0))
            continue

        if cur_imgs and cur_h + nh > max_col_h:
            columns.append((cur_imgs, cur_h))
            cur_imgs = []
            cur_h = 0
        cur_imgs.append((p, nh, None))
        cur_h += nh

    if cur_imgs:
        columns.append((cur_imgs, cur_h))

    cols_per_sheet = 3
    gap = 12
    header_h = 34
    saved_sheets = []
    sheet_idx = 1

    for i in range(0, len(columns), cols_per_sheet):
        group = columns[i : i + cols_per_sheet]
        sheet_w = len(group) * col_w + (len(group) + 1) * gap
        sheet_h = max(c[1] for c in group) + header_h + gap * 2
        canvas = Image.new("RGB", (sheet_w, sheet_h), (38, 38, 42))
        draw = ImageDraw.Draw(canvas)

        for c_i, (items, _ch) in enumerate(group):
            x = gap + c_i * (col_w + gap)
            col_num = i + c_i + 1
            draw.rectangle([x, gap, x + col_w, gap + header_h - 4], fill=(215, 45, 45))
            draw.text((x + 12, gap + 8), f"{label_prefix} {col_num} (Read Top -> Bottom)", fill=(255, 255, 255))
            y = gap + header_h
            for path, nh, box in items:
                with Image.open(path) as source, source.convert("RGB") as rgb:
                    with rgb.resize((col_w, nh), Image.Resampling.LANCZOS, box=box) as piece:
                        canvas.paste(piece, (x, y))
                y += nh

        out_p = os.path.join(sheets_dir, f"sheet_{sheet_idx:02d}.jpg")
        canvas.save(out_p, quality=88, optimize=True)
        canvas.close()
        saved_sheets.append(out_p)
        sheet_idx += 1

    return saved_sheets


def _publish_chapter(stage, out_root, base_name, metadata):
    for version in count(1):
        name = base_name if version == 1 else f"{base_name} ({version})"
        destination = Path(out_root) / name
        if os.path.lexists(destination):
            continue
        metadata["folder_name"] = name
        (stage / "info.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            stage.rename(destination)
            return destination
        except OSError:
            if not os.path.lexists(destination):
                raise


def export_chapter_package_from_images(
    image_sources: list,
    output_root: str,
    chapter_title: str,
    source_url: str = "",
    mode: str = "complete_html",
    stitched_image=None,
    capture_metadata=None,
) -> dict:
    """
    方案 A 标准整话导出：
    <output_root>/<章节名>/
      ├── 01_原图/        (001.jpg, 002.jpg ... 100% 原始高清分辨率，按顺序编号)
      ├── 02_AI读图页/    (sheet_01.jpg, sheet_02.jpg ... 3 栏高清拼接，直接喂给 AI 写文案)
      └── info.json       (章节元信息)
    """
    if not image_sources:
        raise ValueError("未提取到可保存的漫画图片")

    out_root = os.fspath(output_root or DEFAULT_EXPORT_DIR).strip() or DEFAULT_EXPORT_DIR
    os.makedirs(out_root, exist_ok=True)

    base_name = sanitize_chapter_title(chapter_title, source_url)
    with tempfile.TemporaryDirectory(prefix=".chapter-", dir=out_root) as temp_dir:
        stage = Path(temp_dir) / "chapter"
        raw_dir = stage / "01_原图"
        sheets_dir = stage / "02_AI读图页"
        raw_dir.mkdir(parents=True)
        saved_raw = []
        for idx, src in enumerate(image_sources, 1):
            if isinstance(src, Image.Image):
                out_path = raw_dir / f"{idx:03d}.png"
                src.save(out_path, "PNG")
            else:
                with Image.open(src) as image:
                    fmt = image.format
                    image.verify()
                suffix = Path(src).suffix.lower()
                if Image.registered_extensions().get(suffix) != fmt:
                    suffix = next(ext for ext, key in Image.registered_extensions().items() if key == fmt)
                out_path = raw_dir / f"{idx:03d}{suffix}"
                shutil.copyfile(src, out_path)
            saved_raw.append(out_path)
        saved_sheets = _build_ai_reading_sheets(saved_raw, sheets_dir)
        if not saved_sheets:
            raise ValueError("未能生成 AI 读图页")
        if stitched_image is not None:
            _save_long_preview(stitched_image, stage)
        elif capture_metadata is not None:
            _save_rolling_previews(saved_raw, stage)

        meta = {
            "chapter_title": chapter_title, "source_url": source_url, "mode": mode,
            "raw_count": len(saved_raw), "sheet_count": len(saved_sheets), "raw_dir": raw_dir.name,
            "sheets_dir": sheets_dir.name, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if capture_metadata is not None:
            meta["scroll_capture"] = capture_metadata
        chapter_dir = _publish_chapter(stage, out_root, base_name, meta)
    return {
        "chapter_dir": str(chapter_dir),
        "raw_dir": str(chapter_dir / raw_dir.name),
        "sheets_dir": str(chapter_dir / sheets_dir.name),
        "raw_count": len(saved_raw),
        "sheet_count": len(saved_sheets),
        "mode": mode,
        "scroll_capture": capture_metadata,
    }


def export_chapter_package_from_stitched(
    stitched_pil: Image.Image,
    output_root: str,
    chapter_title: str,
    source_url: str = "",
    mode: str = "scroll_capture",
    strip_height: int = 1600,
) -> dict:
    """
    兜底/带译文版整话导出：
    将无缝拼接的整话长图按清晰高度切段存入 01_原图，并自动生成 02_AI读图页，
    同时保留整话高清长图（超过 24000px 自动分段防软件打不开）。
    """
    if stitched_pil is None or stitched_pil.width <= 0 or stitched_pil.height <= 0:
        raise ValueError("拼接长图为空")

    rgb = stitched_pil.convert("RGB")
    w, h = rgb.size
    strips = []
    y = 0
    while y < h:
        y2 = min(h, y + strip_height)
        # 避免最后留一条极窄碎条
        if h - y2 < 240 and y2 < h:
            y2 = h
        strips.append(rgb.crop((0, y, w, y2)))
        y = y2

    try:
        return export_chapter_package_from_images(
            strips, output_root=output_root, chapter_title=chapter_title,
            source_url=source_url, mode=mode, stitched_image=rgb,
        )
    finally:
        for strip in strips:
            strip.close()
        rgb.close()


def _save_long_preview(rgb, chapter_dir):
    max_long_h = 24000
    w, h = rgb.size
    if h <= max_long_h:
        long_path = os.path.join(chapter_dir, "整话长图.jpg")
        rgb.save(long_path, quality=92)
    else:
        part = 1
        yy = 0
        while yy < h:
            yy2 = min(h, yy + max_long_h)
            seg = rgb.crop((0, yy, w, yy2))
            seg.save(os.path.join(chapter_dir, f"整话长图_{part:02d}.jpg"), quality=92)
            seg.close()
            yy = yy2
            part += 1


def export_chapter_package_from_scroll_frames(frame_paths, deltas, dpr, output_root,
                                              chapter_title, source_url, mode, capture_metadata):
    """Read the screenshot cache and export the chapter without holding a full-height image."""
    def frames():
        for path in frame_paths:
            with Image.open(path) as image:
                yield image.convert("RGB")

    def panels():
        canvas = None
        filled = 0
        height = 1600
        for strip in iter_scroll_strips(frames(), scroll_deltas_px=deltas, dpr=dpr):
            with Image.fromarray(strip) as image:
                y = 0
                while y < image.height:
                    if canvas is None:
                        canvas = Image.new("RGB", (image.width, height))
                    count = min(height - filled, image.height - y)
                    with image.crop((0, y, image.width, y + count)) as piece:
                        canvas.paste(piece, (0, filled))
                    y += count
                    filled += count
                    if filled == height:
                        with canvas:
                            yield canvas
                        canvas = None
                        filled = 0
        if canvas is not None:
            with canvas, canvas.crop((0, 0, canvas.width, filled)) as tail:
                yield tail

    result = export_chapter_package_from_images(
        panels(), output_root, chapter_title, source_url, mode,
        capture_metadata=capture_metadata,
    )
    LOGGER.info("Scroll capture published; details=%s output=%s", capture_metadata, result["chapter_dir"])
    return result


def _save_rolling_previews(raw_paths, stage):
    items = []
    height = 0
    groups = []
    for path in raw_paths:
        with Image.open(path) as image:
            width, rows = image.size
        if items and height + rows > 24000:
            groups.append((items, height))
            items, height = [], 0
        items.append(path)
        height += rows
    if items:
        groups.append((items, height))

    for number, (group, rows) in enumerate(groups, 1):
        with Image.new("RGB", (width, rows)) as page:
            y = 0
            for path in group:
                with Image.open(path) as piece:
                    page.paste(piece, (0, y))
                    y += piece.height
            name = "整话长图.jpg" if len(groups) == 1 else f"整话长图_{number:02d}.jpg"
            page.save(stage / name, "JPEG", quality=92)


def _pick_chinese_font_path():
    from config import FONTS_DIR

    bundled = [Path(FONTS_DIR) / name for name in ("zh-hans.ttf", "SourceHanSansCN-Bold.otf", "NotoSansSC-Bold.ttf")]
    windows_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    system = [windows_dir / name for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc")]
    for path in bundled + system:
        if path.is_file():
            return str(path)
    raise OSError("找不到可用的中文字体，请检查 tools/fonts/zh-hans.ttf。")


def _bubble_rectangle(mapping, keys, defaults):
    try:
        x, y, width, height = (float(mapping.get(key, default)) for key, default in zip(keys, defaults))
    except (ValueError, TypeError, OverflowError):
        return None
    right, bottom = x + width, y + height
    if width <= 0 or height <= 0 or not all(map(math.isfinite, (x, y, right, bottom))):
        return None
    return x, y, right, bottom


def _image_placements(image, bubbles):
    placements = []
    for bubble in bubbles:
        text = bubble.get("zh")
        if not isinstance(text, str) or not text.strip():
            continue
        local = {key: bubble.get("l" + key, bubble.get(key)) for key in ("x", "y", "w", "h")}
        rectangle = _bubble_rectangle(local, ("x", "y", "w", "h"), (None, None, None, None))
        if rectangle is None:
            continue
        x0, y0, x1, y1 = rectangle
        visible = (max(0, x0), max(0, y0), min(image.width, x1), min(image.height, y1))
        if visible[0] < visible[2] and visible[1] < visible[3]:
            placements.append((visible, bubble, text.strip()))
    return sorted(placements, key=lambda item: (item[0][1], item[0][0]))


def _wrap_bubble_text(draw, text, font, width):
    lines = []
    for paragraph in text.splitlines():
        if not paragraph.strip():
            continue
        line = ""
        for char in paragraph.strip():
            candidate = line + char
            left, _, right, _ = draw.textbbox((0, 0), candidate, font=font)
            if line and right - left > width:
                lines.append(line)
                line = char
            else:
                line = candidate
        lines.append(line)
    return lines


def _draw_bubbles(image, placements, font_path, fonts):
    rendered = image.convert("RGB")
    if not placements:
        return rendered

    draw = ImageDraw.Draw(rendered)
    preferred_size = max(18, min(42, round(image.width * .036)))
    for (left, top, right, bottom), bubble, text in placements:
        x0, y0 = max(0, math.floor(left) - 6), max(0, math.floor(top) - 6)
        x1, y1 = min(image.width, math.ceil(right) + 6), min(image.height, math.ceil(bottom) + 6)
        width, height = x1 - x0, y1 - y0
        for size in range(preferred_size, 7, -2):
            if size not in fonts:
                fonts[size] = ImageFont.truetype(font_path, size)
            font = fonts[size]
            lines = _wrap_bubble_text(draw, text, font, max(1, width - 12))
            bounds = [draw.textbbox((0, 0), line, font=font) for line in lines]
            gap = max(2, size // 5)
            text_height = sum(box[3] - box[1] for box in bounds) + gap * (len(lines) - 1)
            if text_height + 8 <= height:
                break
        if text_height + 8 > height:
            new_height = min(image.height, text_height + 8)
            y0 = max(0, min(image.height - new_height, (y0 + y1 - new_height) // 2))
            y1 = y0 + new_height
            height = new_height

        effect = bubble.get("type") == "sfx"
        fill = (255, 251, 235) if effect else (255, 255, 255)
        border = (217, 119, 6) if effect else (148, 163, 184)
        with Image.new("RGBA", (width, height)) as patch:
            panel = ImageDraw.Draw(patch)
            # A clipped bubble still covers the lettering immediately against the image edge.
            touches_edge = x0 == 0 or y0 == 0 or x1 == image.width or y1 == image.height
            radius = 0 if touches_edge else min(8, width // 4, height // 4)
            panel.rounded_rectangle((0, 0, width - 1, height - 1), radius, fill, border)
            y = max(0, (height - text_height) // 2)
            for line, (bx0, by0, bx1, by1) in zip(lines, bounds):
                x = (width - (bx1 - bx0)) // 2
                panel.text((x - bx0, y - by0), line, font=font, fill=(15, 23, 42))
                y += by1 - by0 + gap
            rendered.paste(patch, (x0, y0), patch)
    return rendered


def render_translated_bubbles_on_image(pil_img: Image.Image, bubbles: list[dict], font_path: str = "") -> Image.Image:
    """Burn image-local pixel placements into a fresh RGB image."""
    placements = _image_placements(pil_img, bubbles or ())
    if placements and not font_path:
        font_path = _pick_chinese_font_path()
    return _draw_bubbles(pil_img, placements, font_path, {})


def _document_rectangle(image, capture, rectangle):
    if capture is None:
        return None
    left, top, right, bottom = capture
    sx, sy = (right - left) / image.width, (bottom - top) / image.height
    x0, y0, x1, y1 = rectangle
    return left + x0 * sx, top + y0 * sy, left + x1 * sx, top + y1 * sy


def _same_placement(first, second):
    x0, y0, x1, y1 = first
    a0, b0, a1, b1 = second
    width = min(x1, a1) - max(x0, a0)
    height = min(y1, b1) - max(y0, b0)
    area = min((x1 - x0) * (y1 - y0), (a1 - a0) * (b1 - b0))
    return width > 0 and height > 0 and width * height >= .5 * area


def export_translated_chapter_for_ai(
    entries_with_bubbles: list[dict],
    output_root: str,
    chapter_title: str,
    source_url: str = "",
    mode: str = "translated_ai",
) -> dict:
    """Publish ordered originals, burned-in pages, AI sheets and a UTF-8 transcript.

    Each entry has a PIL image in pil and zero or more bubbles with zh and
    image-local lx/ly/lw/lh (plain x/y/w/h is the legacy spelling).
    Optional bubble_id identifies a shared bubble across images. Older entries
    may supply document geometry in the entry's x/y/w/h to match overlaps.
    The caller retains the source images.
    """
    if not entries_with_bubbles:
        raise ValueError("未收到可导出的已翻译整话图片")

    out_root = os.fspath(output_root or DEFAULT_EXPORT_DIR).strip() or DEFAULT_EXPORT_DIR
    os.makedirs(out_root, exist_ok=True)
    base_name = sanitize_chapter_title(chapter_title, source_url) + "_已译给AI"
    with tempfile.TemporaryDirectory(prefix=".chapter-", dir=out_root) as temp_dir:
        stage = Path(temp_dir) / "chapter"
        raw_dir = stage / "01_原图"
        trans_dir = stage / "02_译文版图"
        sheets_dir = stage / "03_AI读图页"
        transcript = stage / "04_整话台词译文.txt"
        raw_dir.mkdir(parents=True)
        trans_dir.mkdir()
        translated = []
        transcript_lines = [f"# {chapter_title or base_name} — 整话中文台词译文（按画面顺序）", ""]
        font_path, fonts = "", {}
        seen_ids = set()
        last_positions = defaultdict(list)
        bubble_count = 0
        for entry in entries_with_bubbles:
            image = entry.get("pil")
            if image is None:
                continue
            number = len(translated) + 1
            placements = _image_placements(image, entry.get("bubbles") or ())
            if placements and not font_path:
                font_path = _pick_chinese_font_path()
            raw_path = raw_dir / f"{number:03d}.png"
            # Keep decoded source pixels and dimensions, including alpha, for editing.
            if image.mode in ("CMYK", "YCbCr", "HSV", "LAB", "F"):
                with image.convert("RGB") as original:
                    original.save(raw_path, "PNG")
            else:
                image.save(raw_path, "PNG")
            trans_path = trans_dir / raw_path.name
            with _draw_bubbles(image, placements, font_path, fonts) as rendered:
                rendered.save(trans_path, "PNG")
            translated.append(trans_path)

            capture = _bubble_rectangle(entry, ("x", "y", "w", "h"), (None, None, None, None))
            local_lines = []
            positions = defaultdict(list)
            for rect, bubble, text in placements:
                bubble_id = bubble.get("bubble_id")
                if isinstance(bubble_id, (int, str)) and bubble_id != "":
                    if bubble_id in seen_ids:
                        continue
                    seen_ids.add(bubble_id)
                else:
                    position = _document_rectangle(image, capture, rect)
                    if position is not None:
                        key = (text, bubble.get("src", ""))
                        positions[key].append(position)
                        if any(_same_placement(older, position) for older in last_positions[key]):
                            continue
                local_lines.append(text)
            last_positions = positions
            if local_lines:
                transcript_lines.extend([f"[图{number:03d}]", *(f"  - {text}" for text in local_lines), ""])
                bubble_count += len(local_lines)

        if not translated:
            raise ValueError("未能成功保存已翻译的漫画图片")
        sheets = _build_ai_reading_sheets(translated, sheets_dir, label_prefix="TR")
        if not sheets:
            raise ValueError("未能生成 AI 读图页")
        transcript.write_text("\n".join(transcript_lines).rstrip() + "\n", encoding="utf-8")
        files = {
            "raw_dir": raw_dir.name, "translated_dir": trans_dir.name,
            "sheets_dir": sheets_dir.name, "transcript_txt": transcript.name,
        }
        summary = {
            "raw_count": len(translated), "sheet_count": len(sheets),
            "bubble_count": bubble_count, "mode": mode,
        }
        chapter_dir = _publish_chapter(stage, out_root, base_name, {
            **summary, **files, "translated_count": len(translated), "chapter_title": chapter_title,
            "source_url": source_url, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
    return {"chapter_dir": str(chapter_dir), **{key: str(chapter_dir / name) for key, name in files.items()}, **summary}
