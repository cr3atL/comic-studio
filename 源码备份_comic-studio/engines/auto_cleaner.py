# -*- coding: utf-8 -*-
"""
V2 零误伤去纯白边 + 整颗白底气泡清空引擎（纯本地 OpenCV + PP-OCRv4，无需 LaMa / 0 Token）

核心原则：
1. 先在完整原图上清空整颗白底对话框（防止顶部探出的气泡被先裁一半导致文字漏检）；
   - 仅处理白底气泡内文字，坚决不碰彩色画面、牌匾（「歸德府」）、手机 UI、相机镜头等；
   - 对封闭白底气泡采用连通域外轮廓拓扑填洞 + 2px 内缩保护黑框边，一次性清除汉字及 …… / —— / ?! 等标点。
2. 再安全裁掉画框外纯白纸边及漂浮纯白气泡带：
   - 只把真正纯白纸底（RGB 全部 >= 248 且低饱和）视为白边，绝不误伤浅蓝天空、红白发光特效或人物头部。
"""

import os
import tempfile
import cv2
import numpy as np

from engines.local_ocr import LocalComicOCR


def clear_white_speech_bubbles_only(bgr: np.ndarray, ocr: LocalComicOCR) -> tuple[np.ndarray, int]:
    """零误伤整颗白底气泡清空（不碰彩色背景、牌匾、UI）。"""
    h, w = bgr.shape[:2]
    raw_boxes = list(ocr._detect_window(bgr, thresh=0.24, box_thresh=0.34, unclip=1.70))
    if h > int(w * 1.35):
        win_h = max(int(w * 1.15), 760)
        step = max(int(win_h * 0.72), 400)
        ys = list(range(0, max(1, h - win_h + 1), step))
        if not ys or ys[-1] + win_h < h:
            ys.append(max(0, h - win_h))
        for y0 in ys:
            sub_img = bgr[y0 : min(h, y0 + win_h), :]
            for q, sc in ocr._detect_window(sub_img, thresh=0.24, box_thresh=0.34, unclip=1.70):
                q2 = q.copy()
                q2[:, 1] += y0
                raw_boxes.append((q2, sc))

    if not raw_boxes:
        return bgr.copy(), 0

    cleaned = bgr.copy()
    min_c = bgr.min(axis=2)
    max_c = bgr.max(axis=2)
    sat = max_c.astype(np.int16) - min_c.astype(np.int16)
    bright_mask = ((min_c >= 224) & (sat <= 20)).astype(np.uint8)

    _, labels, stats, _ = cv2.connectedComponentsWithStats(bright_mask, connectivity=8)
    img_area = float(h * w)
    cleared_bubbles = set()
    fallback_fills = 0

    for quad, _score in raw_boxes:
        pts = np.round(quad).astype(np.int32)
        x1 = max(0, int(pts[:, 0].min()))
        y1 = max(0, int(pts[:, 1].min()))
        x2 = min(w, int(pts[:, 0].max()) + 1)
        y2 = min(h, int(pts[:, 1].max()) + 1)
        bw, bh = x2 - x1, y2 - y1
        if bw < 8 or bh < 8 or (bw * bh) > img_area * 0.30:
            continue

        pad = 14
        rx1, ry1 = max(0, x1 - pad), max(0, y1 - pad)
        rx2, ry2 = min(w, x2 + pad), min(h, y2 + pad)
        local_pts = pts - np.array([[rx1, ry1]], dtype=np.int32)
        m_in = np.zeros((ry2 - ry1, rx2 - rx1), dtype=np.uint8)
        cv2.fillPoly(m_in, [local_pts], 255)
        m_out = cv2.dilate(m_in, np.ones((11, 11), np.uint8), iterations=1)
        m_ring = cv2.subtract(m_out, m_in)

        ring_bright = bright_mask[ry1:ry2, rx1:rx2][m_ring > 0]
        if len(ring_bright) < 12 or float(ring_bright.mean()) < 0.65:
            continue

        roi_labels = labels[ry1:ry2, rx1:rx2]
        seed_vals = roi_labels[(m_out > 0) & (roi_labels > 0)]
        if len(seed_vals) == 0:
            continue
        uniq, cnts = np.unique(seed_vals, return_counts=True)
        dom_lbl = int(uniq[np.argmax(cnts)])

        comp_area = int(stats[dom_lbl, cv2.CC_STAT_AREA])
        comp_w = int(stats[dom_lbl, cv2.CC_STAT_WIDTH])
        comp_h = int(stats[dom_lbl, cv2.CC_STAT_HEIGHT])

        is_bounded_bubble = (comp_area < img_area * 0.28) and not (comp_w > w * 0.92 and comp_h > h * 0.70)

        if is_bounded_bubble:
            if dom_lbl in cleared_bubbles:
                continue
            cleared_bubbles.add(dom_lbl)

            comp_mask = (labels == dom_lbl).astype(np.uint8) * 255
            contours, _ = cv2.findContours(comp_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            filled = np.zeros((h, w), dtype=np.uint8)
            cv2.drawContours(filled, contours, -1, 255, thickness=cv2.FILLED)

            safe_interior = cv2.erode(filled, np.ones((5, 5), np.uint8), iterations=1)
            border_keep = np.zeros_like(filled)
            border_keep[:4, :] = filled[:4, :]
            border_keep[-4:, :] = filled[-4:, :]
            border_keep[:, :4] = filled[:, :4]
            border_keep[:, -4:] = filled[:, -4:]
            final_fill = cv2.bitwise_or(safe_interior, border_keep)

            cleaned[final_fill > 0] = (255, 255, 255)
        else:
            m_fill = cv2.dilate(m_in, np.ones((11, 11), np.uint8), iterations=1)
            roi_sat = sat[ry1:ry2, rx1:rx2]
            safe_fill = (m_in > 0) | ((m_fill > 0) & (roi_sat <= 35))
            roi_c = cleaned[ry1:ry2, rx1:rx2]
            roi_c[safe_fill] = (255, 255, 255)
            cleaned[ry1:ry2, rx1:rx2] = roi_c
            fallback_fills += 1

    return cleaned, len(cleared_bubbles) + fallback_fills


def _floating_footer_cut(bgr, paper, top, bottom):
    """Find a short grayscale text strip isolated below the body by white rows."""
    height, width = paper.shape
    if bottom > height - 4:
        return bottom
    lower_band = max(top + 80, bottom - int(height * .22), height - int(height * .30))
    ink_rows = np.flatnonzero(~paper[lower_band:bottom].all(axis=1)) + lower_band
    min_gap = max(8, round(width * .01))
    gaps = np.flatnonzero(np.diff(ink_rows) > min_gap)
    if not gaps.size:
        return bottom

    # Keep the entire last artwork row at the upper edge of the separator.
    cut = int(ink_rows[gaps[-1]]) + 1
    start = int(ink_rows[gaps[-1] + 1])
    text_height = bottom - start
    if not 6 <= text_height <= min(height * .09, width * .14):
        return bottom
    if (~paper[cut - 3:cut]).mean(axis=1).min() < .45:
        return bottom

    glyphs = bgr[start:bottom]
    if np.any(glyphs.max(axis=2) - glyphs.min(axis=2) > 8):
        return bottom
    ink = ~paper[start:bottom]
    if ink.mean() > .16:
        return bottom
    columns = np.flatnonzero(ink.any(axis=0))
    left, right = columns[0], columns[-1] + 1
    if left < width * .10 or right > width * .90:
        return bottom
    if not max(text_height * 1.8, width * .07) <= right - left <= width * .60:
        return bottom

    # Separated glyphs with dark cores are distinguishable from solid labels,
    # thin rules, and framed inset artwork. Preserve ambiguous content.
    dark = glyphs.max(axis=2) <= 180
    edges = np.flatnonzero(np.diff(np.r_[False, dark.any(axis=0), False]))
    letter_count = 0
    for begin, end in zip(edges[::2], edges[1::2]):
        if end - begin > 1.7 * text_height:
            return bottom
        if dark[:, begin:end].any(axis=1).sum() >= text_height * .55:
            letter_count += 1
    return cut if 3 <= letter_count <= 24 else bottom


def safe_white_margin_crop(bgr: np.ndarray) -> tuple[np.ndarray, dict]:
    """Crop pure exterior paper and isolated grayscale lettering below the frame."""
    h, w = bgr.shape[:2]
    info = {"orig": (w, h), "cropped": (w, h)}

    b, g, r = bgr[:, :, 0], bgr[:, :, 1], bgr[:, :, 2]
    min_c = np.minimum(np.minimum(b, g), r)
    max_c = np.maximum(np.maximum(b, g), r)
    sat = max_c.astype(np.int16) - min_c.astype(np.int16)

    pure_white = (min_c >= 248) & (sat <= 8)
    if pure_white.all():
        return bgr.copy(), info

    col_pw = pure_white.mean(axis=0)
    x1, x2 = 0, w
    while x1 < int(w * 0.15) and col_pw[x1] == 1.0:
        x1 += 1
    while x2 > int(w * 0.85) and col_pw[x2 - 1] == 1.0:
        x2 -= 1

    sub = bgr[:, x1:x2]
    sh, sw = sub.shape[:2]
    s_pw = pure_white[:, x1:x2]
    is_gutter_row = s_pw.all(axis=1)

    y1, y2 = 0, sh
    max_top_cut = int(sh * 0.36)
    max_bot_cut = int(sh * 0.30)

    top_run = 0
    while top_run < max_top_cut and is_gutter_row[top_run]:
        top_run += 1
    if top_run >= 4:
        y1 = min(max(0, sh - 40), top_run)

    bot_run = 0
    while bot_run < max_bot_cut and is_gutter_row[sh - 1 - bot_run]:
        bot_run += 1
    if bot_run >= 4:
        y2 = max(y1 + min(40, sh), sh - bot_run)

    y2 = _floating_footer_cut(sub, s_pw, y1, y2)
    final = sub[y1:y2, :]
    fw = final.shape[1]
    f_pw = s_pw[y1:y2].all(axis=0)
    fx1, fx2 = 0, fw
    while fx1 < int(fw * 0.08) and f_pw[fx1]:
        fx1 += 1
    while fx2 > int(fw * 0.92) and f_pw[fx2 - 1]:
        fx2 -= 1

    out = final[:, fx1:fx2].copy()
    info["cropped"] = (out.shape[1], out.shape[0])
    return out, info


def clean_comic_panel_file(image_path: str, output_path: str = None, ocr: LocalComicOCR = None,
                          *, write_unchanged: bool = True) -> dict:
    """对单张分镜图片执行 V2 零误伤清气泡 + 去纯白边，返回尺寸与气泡清理统计。"""
    if not image_path or not os.path.isfile(image_path):
        raise FileNotFoundError(f"图片不存在: {image_path}")
    data = np.fromfile(image_path, dtype=np.uint8)
    bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"无法解码图片: {image_path}")

    if ocr is None:
        ocr = LocalComicOCR()

    cleaned_full, bubble_cnt = clear_white_speech_bubbles_only(bgr, ocr)
    final_img, cinfo = safe_white_margin_crop(cleaned_full)

    dst = output_path or image_path
    changed = not np.array_equal(bgr, final_img)
    if changed or (output_path is not None and write_unchanged):
        ext = os.path.splitext(dst)[1].lower() or ".png"
        ok, buf = cv2.imencode(ext if ext in (".png", ".jpg", ".jpeg", ".webp") else ".png", final_img)
        if not ok:
            raise RuntimeError(f"图片编码保存失败: {dst}")
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(dst)), delete=False) as temp:
            stage = temp.name
            try:
                temp.write(buf.tobytes())
                temp.close()
                os.replace(stage, dst)
            finally:
                temp.close()
                if os.path.isfile(stage):
                    os.unlink(stage)

    return {
        "output_path": dst,
        "changed": changed,
        "width": int(final_img.shape[1]),
        "height": int(final_img.shape[0]),
        "orig_size": cinfo["orig"],
        "bubbles_cleared": int(bubble_cnt),
        "trimmed": cinfo["orig"] != cinfo["cropped"],
    }
