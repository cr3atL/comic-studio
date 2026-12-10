# -*- coding: utf-8 -*-
"""
🛡 抖音漫剧防违规「去血腥 / 去创伤 / 抹除敏感符号」过审处理引擎（纯本地 OpenCV，0 Token）

基于实际抖音审核实战验证的四套无痕处理模式：
1. blood_to_gold（圣光/暗金转化）：把高饱和鲜红血迹平滑转为暗金色/圣光质感，同时 100% 保护人物肤色、衣物与锐利白字黑边字幕；
2. noir_gore（电影黑白暗化）：针对高面积重度血腥/脏器/尸体画面，局部压低血色饱和度并转冷灰电影质感，彻底消除视觉冲击；
3. soft_trauma（创伤/瘀青柔化）：柔化紫黑淤青、暗红血斑与渗血伤痕（保留五官轮廓不糊脸）；
4. auto（智能分级）：按全图血色占比自动分级处理，安全图自动跳过零改动。
"""

import os
import cv2
import numpy as np


def _imread_unicode(path: str):
    buf = np.fromfile(path, dtype=np.uint8)
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def _imwrite_unicode(path: str, bgr: np.ndarray, quality: int = 95):
    ext = os.path.splitext(path)[1].lower() or ".jpg"
    params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)] if ext in (".jpg", ".jpeg") else []
    ok, buf = cv2.imencode(ext, bgr, params)
    if not ok:
        raise RuntimeError(f"无法编码输出图片：{path}")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    buf.tofile(path)


def restore_crisp_overlay_text(orig_bgr: np.ndarray, proc_bgr: np.ndarray) -> np.ndarray:
    """
    保护画面底部/顶部白字黑边字幕与纯白气泡文字不被柔化或偏色（100% 保持原像素锐度）。
    """
    h, w = orig_bgr.shape[:2]
    b, g, r = cv2.split(orig_bgr)
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    sat = max_c.astype(np.int16) - min_c.astype(np.int16)
    white_core = ((min_c >= 225) & (sat <= 24)).astype(np.uint8)
    dark_core = (max_c <= 42).astype(np.uint8)
    # 白字紧挨黑描边区域即判定为高对比度叠加文字
    near_dark = cv2.dilate(dark_core, np.ones((7, 7), np.uint8), iterations=1)
    near_white = cv2.dilate(white_core, np.ones((7, 7), np.uint8), iterations=1)
    text_mask = ((white_core > 0) & (near_dark > 0)) | ((dark_core > 0) & (near_white > 0))
    # 仅在常见字幕带（下 24% 或 上 15%）做强锐利保护，避免误还原画面中部血滴高光
    band = np.zeros((h, w), dtype=bool)
    band[int(h * 0.74) :, :] = True
    band[: int(h * 0.14), :] = True
    protect = (text_mask & band).astype(np.uint8)
    if not protect.any():
        return proc_bgr
    protect = cv2.dilate(protect, np.ones((3, 3), np.uint8), iterations=1)
    out = proc_bgr.copy()
    out[protect > 0] = orig_bgr[protect > 0]
    return out


def _blood_red_mask(bgr: np.ndarray) -> np.ndarray:
    """精准提取鲜红/暗红血迹掩码（排除正常暖肤色与纯粉红腮红）。"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    b, g, r = bgr[:, :, 0].astype(np.int16), bgr[:, :, 1].astype(np.int16), bgr[:, :, 2].astype(np.int16)

    is_red_hue = (h_ch <= 10) | (h_ch >= 168)
    # 鲜血（高饱和亮红）+ 凝固暗血（中低亮暗红，显著 R >> G, B）
    bright_blood = is_red_hue & (s_ch >= 95) & (v_ch >= 45) & ((r - g) >= 42) & ((r - b) >= 40)
    dark_blood = is_red_hue & (s_ch >= 68) & (v_ch >= 20) & (v_ch <= 155) & ((r - g) >= 26) & ((r - b) >= 24)
    # 排除正常偏黄暖肤色（肤色 G 明显高于 B 且 R-G 偏小）
    skin_guard = (h_ch >= 7) & (h_ch <= 22) & (s_ch < 115) & (v_ch > 140) & ((r - g) < 55)
    mask = (bright_blood | dark_blood) & (~skin_guard)
    m_u8 = (mask.astype(np.uint8)) * 255
    m_u8 = cv2.morphologyEx(m_u8, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    return m_u8


def estimate_blood_ratio(bgr: np.ndarray) -> float:
    """估算画面血迹红斑面积占比（0.0 ~ 1.0）。"""
    if bgr is None or bgr.size == 0:
        return 0.0
    m = _blood_red_mask(bgr)
    return float(np.count_nonzero(m)) / float(m.size)


def apply_blood_to_gold(bgr: np.ndarray, strength: float = 0.92) -> np.ndarray:
    """
    模式 1：血迹转圣光暗金（动漫过审最美观，零色块接缝）。
    通过羽化 Alpha 混合把鲜红/暗红血迹平顺映射到琥珀暗金色，保护肤色与字幕。
    """
    raw_mask = _blood_red_mask(bgr)
    if np.count_nonzero(raw_mask) < 25:
        return bgr.copy()

    alpha = cv2.GaussianBlur(raw_mask.astype(np.float32) / 255.0, (11, 11), 0)
    alpha = np.clip(alpha * float(strength), 0.0, 1.0)[:, :, None]

    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    # 将红色色相平滑拉到琥珀金 (H≈22)，适度收敛过刺眼的饱和度，保留光影明暗层次
    hsv[:, :, 0] = 22.0
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * 0.72, 25.0, 165.0)
    hsv[:, :, 2] = np.clip(hsv[:, :, 2] * 1.06 + 8.0, 0.0, 255.0)
    gold_bgr = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

    blended = (bgr.astype(np.float32) * (1.0 - alpha) + gold_bgr.astype(np.float32) * alpha)
    out = np.clip(blended, 0, 255).astype(np.uint8)
    return restore_crisp_overlay_text(bgr, out)


def apply_noir_gore(bgr: np.ndarray, desat: float = 0.88) -> np.ndarray:
    """
    模式 2：重度血腥电影冷灰暗化（用于大面积血泊、断肢、脏器等高危镜头，大幅降低抖音审核视觉冲击分）。
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    h_ch = hsv[:, :, 0]
    is_red = ((h_ch <= 16) | (h_ch >= 162)).astype(np.float32)
    red_soft = cv2.GaussianBlur(is_red, (15, 15), 0)

    # 全图转冷峻低饱和电影感 + 红血区几乎完全去色压暗
    sat_scale = (1.0 - float(desat) * 0.78) * (1.0 - 0.85 * red_soft)
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * sat_scale, 0.0, 255.0)
    hsv[:, :, 2] = np.clip(hsv[:, :, 2] * (0.94 - 0.14 * red_soft), 0.0, 255.0)
    out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

    # 对重血区叠加轻微柔焦，消除尖锐伤口纹理
    raw_mask = _blood_red_mask(bgr)
    if np.count_nonzero(raw_mask) > 50:
        blur_img = cv2.GaussianBlur(out, (15, 15), 0)
        a = cv2.GaussianBlur(raw_mask.astype(np.float32) / 255.0, (19, 19), 0)[:, :, None] * 0.65
        out = np.clip(out.astype(np.float32) * (1.0 - a) + blur_img.astype(np.float32) * a, 0, 255).astype(np.uint8)
    return restore_crisp_overlay_text(bgr, out)


def apply_soft_trauma(bgr: np.ndarray) -> np.ndarray:
    """
    模式 3：面部淤青/暗紫肿伤柔化（适用于家暴/病床/重伤特写，减轻紫黑瘀斑恐怖感且不糊掉线条）。
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    # 捕获暗红/紫黑瘀斑
    bruise = (
        (((h_ch <= 14) | (h_ch >= 128)) & (s_ch >= 45) & (v_ch >= 18) & (v_ch <= 175))
    ).astype(np.uint8) * 255
    bruise = cv2.morphologyEx(bruise, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    if np.count_nonzero(bruise) < 40:
        return apply_blood_to_gold(bgr, strength=0.75)

    alpha = cv2.GaussianBlur(bruise.astype(np.float32) / 255.0, (17, 17), 0)[:, :, None] * 0.80
    soft_hsv = hsv.copy()
    soft_hsv[:, :, 1] = np.clip(soft_hsv[:, :, 1] * 0.35, 0.0, 255.0)
    soft_hsv[:, :, 2] = np.clip(soft_hsv[:, :, 2] * 1.15 + 14.0, 0.0, 255.0)
    soft_bgr = cv2.cvtColor(soft_hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    soft_bgr = cv2.bilateralFilter(soft_bgr, 9, 45, 45)
    out = np.clip(bgr.astype(np.float32) * (1.0 - alpha) + soft_bgr.astype(np.float32) * alpha, 0, 255).astype(np.uint8)
    return restore_crisp_overlay_text(bgr, out)


def apply_swastika_erase(bgr: np.ndarray, roi_box=None) -> np.ndarray:
    """
    模式 4：定向无痕擦除敏感徽章/符号区域（Telea 修复 + 周边肌理融合）。
    roi_box=(x1, y1, x2, y2) 为像素坐标或 0~1 归一化坐标。
    """
    if roi_box is None:
        return bgr.copy()
    h, w = bgr.shape[:2]
    x1, y1, x2, y2 = roi_box
    if max(x1, y1, x2, y2) <= 1.0:
        x1, y1, x2, y2 = int(x1 * w), int(y1 * h), int(x2 * w), int(y2 * h)
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(w, int(x2)), min(h, int(y2))
    if x2 <= x1 or y2 <= y1:
        return bgr.copy()
    mask = np.zeros((h, w), dtype=np.uint8)
    mask[y1:y2, x1:x2] = 255
    return cv2.inpaint(bgr, mask, 7, cv2.INPAINT_TELEA)


def desensitize_image_file(
    input_path: str,
    output_path: str = None,
    mode: str = "auto",
    blood_threshold: float = 0.008,
) -> dict:
    """
    单张分镜图一键去血腥过审处理：
    - mode: "auto"（自动按血量分级）/ "blood_to_gold" / "noir_gore" / "soft_trauma"
    - 返回 {"modified": bool, "blood_ratio": float, "applied_mode": str, "output_path": str}
    """
    bgr = _imread_unicode(input_path)
    if bgr is None:
        raise ValueError(f"无法读取图片：{input_path}")

    out_path = output_path or input_path
    ratio = estimate_blood_ratio(bgr)
    chosen = (mode or "auto").strip().lower()

    if chosen == "auto":
        if ratio < float(blood_threshold):
            if out_path != input_path:
                _imwrite_unicode(out_path, bgr)
            return {
                "modified": False,
                "blood_ratio": round(ratio, 4),
                "applied_mode": "skip",
                "output_path": out_path,
            }
        chosen = "noir_gore" if ratio >= 0.055 else "blood_to_gold"

    if chosen == "noir_gore":
        proc = apply_noir_gore(bgr)
    elif chosen == "soft_trauma":
        proc = apply_soft_trauma(bgr)
    else:
        proc = apply_blood_to_gold(bgr)

    _imwrite_unicode(out_path, proc)
    return {
        "modified": True,
        "blood_ratio": round(ratio, 4),
        "applied_mode": chosen,
        "output_path": out_path,
    }
