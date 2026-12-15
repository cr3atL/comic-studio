"""V2 baseline from the supplied master_edit_kit.py, limited to motion and cues.

Use the host's media catalog and canvas sizes. No installer, draft rewriting,
audio trimming, file management or external CLI from the supplied package.
"""
import os

import numpy as np
from PIL import Image

from engines.smart_director import ASPECT_MAP, load_jianying_templates

GOLDEN_VEL_Y = 0.085

GOLDEN_VEL_X = 0.065

GOLDEN_VEL_SCALE = 0.055

DEFAULT_COVER_MARGIN = 1.12

CLEAN_AUTO_SFX_WHITELIST = {
    "咚_重音震惊",
    "呼_甩镜",
    "预设_轻甩入",
    "预设_轻转折",
    "冲击转场",
    "唰_闪切",
    "拍打_打脸",
}

def detect_subject_focus(image_path):
    with Image.open(image_path) as im:
        iw, ih = im.size
        small = im.convert("RGB").resize((128, 128), Image.Resampling.BILINEAR)
    ar = iw / max(1.0, float(ih))
    arr = np.asarray(small, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    gray = 0.299 * r + 0.587 * g + 0.114 * b

    gx = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    gy = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    edge = np.clip((gx + gy) / 75.0, 0.0, 1.6)
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    sat = (cmax - cmin) / (cmax + 1e-5)
    not_blank = ((gray > 16) & (gray < 245)).astype(np.float32)

    warm_skin = (r > 130) & (g > 90) & (b > 70) & (r > g + 6) & (g > b - 6) & ((r - b) < 125)
    cool_skin = (gray > 115) & (gray < 236) & (sat < 0.32) & (r >= g - 10) & (np.abs(r - b) < 42)
    skin = warm_skin.astype(np.float32) * 1.15 + cool_skin.astype(np.float32) * 0.45

    yy, xx = np.mgrid[0:128, 0:128].astype(np.float32) / 127.0
    prior = np.exp(-(((xx - 0.50) / 0.46) ** 2 + ((yy - 0.34) / 0.42) ** 2))
    upper_face_w = (skin * 0.85 + edge * 0.55) * not_blank * np.exp(-(((yy - 0.32) / 0.30) ** 2))
    upper_face_w[:5, :] = 0; upper_face_w[-24:, :] = 0; upper_face_w[:, :5] = 0; upper_face_w[:, -5:] = 0

    weight = (edge * 0.55 + sat * 0.22 + skin * 0.78) * not_blank * (0.40 + 0.60 * prior)
    weight[:5, :] = 0; weight[-5:, :] = 0; weight[:, :5] = 0; weight[:, -5:] = 0

    total = float(weight.sum())
    if total < 1e-3:
        fx, fy = 0.50, 0.36
    else:
        fx = float((weight * xx).sum() / total)
        row_energy = weight.sum(axis=1)
        if float(upper_face_w.sum()) > total * 0.25:
            row_energy = 0.55 * row_energy + 0.45 * upper_face_w.sum(axis=1)
        cdf = np.cumsum(row_energy)
        fy = (int(np.searchsorted(cdf, float(cdf[-1]) * 0.36)) / 127.0) if float(cdf[-1]) > 1e-5 else 0.36
        fx = max(0.20, min(0.80, fx))
        fy = max(0.16, min(0.76, fy))
    if ar <= 1.38:
        fy = min(fy, 0.40)
    return {"width": iw, "height": ih, "aspect": ar, "fx": round(fx, 3), "fy": round(fy, 3)}

def compute_panel_keyframes(iw, ih, duration, mode, aspect="4:3", fx=0.5, fy=0.38, speed_scale=1.0):
    cw, ch = ASPECT_MAP.get(aspect, (1440, 1080))
    iw, ih, dur = max(1, int(iw)), max(1, int(ih)), max(0.6, float(duration))
    fit = min(cw / iw, ch / ih)
    s_cover = max(cw / (iw * fit), ch / (ih * fit))

    if mode in ("up", "down", "left", "right", "alternate_y"):
        req_travel = (GOLDEN_VEL_Y if mode in ("up", "down", "alternate_y") else GOLDEN_VEL_X) * speed_scale * dur
        base_scale = s_cover * max(DEFAULT_COVER_MARGIN, 1.08)
        rw, rh = iw * fit * base_scale, ih * fit * base_scale
        if mode in ("up", "down", "alternate_y"):
            target_span = min(req_travel, 1.05)
            if max(0.0, rh / ch - 1.0) * 1.85 < target_span:
                base_scale = max(base_scale, ch * (1.0 + target_span / 1.80) / (ih * fit))
        elif mode in ("left", "right"):
            target_span = min(req_travel, 0.90)
            if max(0.0, rw / cw - 1.0) * 1.85 < target_span:
                base_scale = max(base_scale, cw * (1.0 + target_span / 1.80) / (iw * fit))
    elif mode in ("fast_drop_y", "fast_whip_x"):
        base_scale = s_cover * 1.24
    elif mode == "fast_slam_zoom":
        base_scale = s_cover * 1.12
    elif mode in ("zoom_in", "zoom_out"):
        base_scale = s_cover * 1.06
    else:
        base_scale = s_cover * 1.02
    base_scale = min(base_scale, s_cover * 2.2)

    def _limits(sc):
        rw_, rh_ = iw * fit * sc, ih * fit * sc
        return max(0.0, rw_ / cw - 1.0), max(0.0, rh_ / ch - 1.0), rw_, rh_

    def _clamp(v, lim):
        lim = max(0.0, lim - 0.004)
        return max(-lim, min(lim, v))

    max_x, max_y, rw, rh = _limits(base_scale)
    focus_x = _clamp(-(fx - 0.5) * (2.0 * rw / cw), max_x)
    focus_y = _clamp((fy - 0.5) * (2.0 * rh / ch), max_y)
    kfs = []

    if mode == "none":
        return {"scale": round(base_scale, 4), "tx": round(focus_x, 4), "ty": round(focus_y, 4), "keyframes": []}

    if mode in ("up", "down", "alternate_y"):
        travel = min(max_y * 1.85, GOLDEN_VEL_Y * speed_scale * dur)
        if mode == "up":
            max_end = focus_y + (min(0.42, travel * 0.50) if fy <= 0.45 else travel * 0.65)
            end_y = _clamp(max_end, max_y)
            start_y = _clamp(end_y - travel, max_y)
            if (end_y - start_y) < travel - 1e-3:
                end_y = _clamp(start_y + travel, max_y)
        else:
            end_y = _clamp(focus_y - travel * 0.35, max_y)
            start_y = _clamp(end_y + travel, max_y)
            if (start_y - end_y) < travel - 1e-3:
                end_y = _clamp(start_y - travel, max_y)
        kfs = [
            {"property_type": "KFTypePositionX", "points": [(0.0, focus_x), (dur, focus_x)]},
            {"property_type": "KFTypePositionY", "points": [(0.0, start_y), (dur, end_y)]},
            {"property_type": "KFTypeScaleX", "points": [(0.0, base_scale), (dur, base_scale)]},
            {"property_type": "KFTypeScaleY", "points": [(0.0, base_scale), (dur, base_scale)]},
        ]
    elif mode in ("left", "right"):
        travel = min(max_x * 1.85, GOLDEN_VEL_X * speed_scale * dur)
        if mode == "right":
            end_x = _clamp(focus_x + travel * 0.50, max_x)
            start_x = _clamp(end_x - travel, max_x)
            if (end_x - start_x) < travel - 1e-3:
                end_x = _clamp(start_x + travel, max_x)
        else:
            end_x = _clamp(focus_x - travel * 0.50, max_x)
            start_x = _clamp(end_x + travel, max_x)
            if (start_x - end_x) < travel - 1e-3:
                end_x = _clamp(start_x - travel, max_x)
        kfs = [
            {"property_type": "KFTypePositionX", "points": [(0.0, start_x), (dur, end_x)]},
            {"property_type": "KFTypePositionY", "points": [(0.0, focus_y), (dur, focus_y)]},
            {"property_type": "KFTypeScaleX", "points": [(0.0, base_scale), (dur, base_scale)]},
            {"property_type": "KFTypeScaleY", "points": [(0.0, base_scale), (dur, base_scale)]},
        ]
    elif mode in ("zoom_in", "zoom_out"):
        delta_s = min(0.38 * s_cover, GOLDEN_VEL_SCALE * speed_scale * dur)
        s0, s1 = (base_scale, base_scale + max(0.11 * s_cover, delta_s)) if mode == "zoom_in" else (base_scale + max(0.11 * s_cover, delta_s), base_scale)
        mx0, my0, rw0, rh0 = _limits(s0)
        mx1, my1, rw1, rh1 = _limits(s1)
        kfs = [
            {"property_type": "KFTypeScaleX", "points": [(0.0, s0), (dur, s1)]},
            {"property_type": "KFTypeScaleY", "points": [(0.0, s0), (dur, s1)]},
            {"property_type": "KFTypePositionX", "points": [(0.0, _clamp(-(fx - 0.5) * (2.0 * rw0 / cw), mx0)), (dur, _clamp(-(fx - 0.5) * (2.0 * rw1 / cw), mx1))]},
            {"property_type": "KFTypePositionY", "points": [(0.0, _clamp((fy - 0.5) * (2.0 * rh0 / ch), my0)), (dur, _clamp((fy - 0.5) * (2.0 * rh1 / ch), my1))]},
        ]
    elif mode == "fast_drop_y":
        t_snap = min(0.13, dur * 0.22)
        base_scale = max(base_scale, s_cover * 1.38)
        max_x, max_y, rw, rh = _limits(base_scale)
        focus_x = _clamp(-(fx - 0.5) * (2.0 * rw / cw), max_x)
        focus_y = _clamp((fy - 0.5) * (2.0 * rh / ch), max_y)
        drift = min(max_y * 0.45, GOLDEN_VEL_Y * 0.95 * speed_scale * max(0.2, dur - t_snap))
        whip_jump = min(2.2, max(0.75, max_y * 0.88))
        if focus_y <= 0:
            mid_y = _clamp(max(-max_y * 0.55, focus_y + 0.12), max_y)
            start_y = _clamp(min(max_y * 0.92, mid_y + whip_jump), max_y)
            end_y = _clamp(mid_y - drift, max_y)
        else:
            mid_y = _clamp(min(max_y * 0.55, focus_y - 0.12), max_y)
            start_y = _clamp(max(-max_y * 0.92, mid_y - whip_jump), max_y)
            end_y = _clamp(mid_y + drift, max_y)
        kfs = [
            {"property_type": "KFTypePositionX", "points": [(0.0, focus_x), (t_snap, focus_x), (dur, focus_x)]},
            {"property_type": "KFTypePositionY", "points": [(0.0, start_y), (t_snap, mid_y), (dur, end_y)]},
            {"property_type": "KFTypeScaleX", "points": [(0.0, base_scale), (dur, base_scale)]},
            {"property_type": "KFTypeScaleY", "points": [(0.0, base_scale), (dur, base_scale)]},
        ]
    elif mode == "fast_whip_x":
        t_snap = min(0.13, dur * 0.22)
        base_scale = max(base_scale, s_cover * 1.38)
        max_x, max_y, rw, rh = _limits(base_scale)
        focus_x = _clamp(-(fx - 0.5) * (2.0 * rw / cw), max_x)
        focus_y = _clamp((fy - 0.5) * (2.0 * rh / ch), max_y)
        drift = min(max_x * 0.45, GOLDEN_VEL_X * 1.15 * speed_scale * max(0.2, dur - t_snap))
        if focus_x <= 0:
            start_x, mid_x = _clamp(max_x * 0.92, max_x), _clamp(max(-max_x * 0.55, focus_x + 0.10), max_x)
            end_x = _clamp(mid_x - drift, max_x)
        else:
            start_x, mid_x = _clamp(-max_x * 0.92, max_x), _clamp(min(max_x * 0.55, focus_x - 0.10), max_x)
            end_x = _clamp(mid_x + drift, max_x)
        kfs = [
            {"property_type": "KFTypePositionX", "points": [(0.0, start_x), (t_snap, mid_x), (dur, end_x)]},
            {"property_type": "KFTypePositionY", "points": [(0.0, focus_y), (t_snap, focus_y), (dur, focus_y)]},
            {"property_type": "KFTypeScaleX", "points": [(0.0, base_scale), (dur, base_scale)]},
            {"property_type": "KFTypeScaleY", "points": [(0.0, base_scale), (dur, base_scale)]},
        ]
    elif mode == "fast_slam_zoom":
        t_snap = min(0.13, dur * 0.22)
        s_mid = s_cover * 1.24
        s_end = max(s_cover * 1.06, s_mid - min(0.22 * max(1.0, s_cover * 0.5), GOLDEN_VEL_SCALE * speed_scale * max(0.2, dur - t_snap)))
        s_start = min(16.0, max(5.0, s_mid * 2.35))
        mx0, my0, rw0, rh0 = _limits(s_start)
        mx1, my1, rw1, rh1 = _limits(s_mid)
        mx2, my2, rw2, rh2 = _limits(s_end)
        kfs = [
            {"property_type": "KFTypeScaleX", "points": [(0.0, s_start), (t_snap, s_mid), (dur, s_end)]},
            {"property_type": "KFTypeScaleY", "points": [(0.0, s_start), (t_snap, s_mid), (dur, s_end)]},
            {"property_type": "KFTypePositionX", "points": [
                (0.0, _clamp(-(fx - 0.5) * (2.0 * rw0 / cw), mx0)),
                (t_snap, _clamp(-(fx - 0.5) * (2.0 * rw1 / cw), mx1)),
                (dur, _clamp(-(fx - 0.5) * (2.0 * rw2 / cw), mx2)),
            ]},
            {"property_type": "KFTypePositionY", "points": [
                (0.0, _clamp((fy - 0.5) * (2.0 * rh0 / ch), my0)),
                (t_snap, _clamp((fy - 0.5) * (2.0 * rh1 / ch), my1)),
                (dur, _clamp((fy - 0.5) * (2.0 * rh2 / ch), my2)),
            ]},
        ]
        base_scale = s_mid

    return {"scale": round(base_scale, 4), "tx": round(focus_x, 4), "ty": round(focus_y, 4), "keyframes": kfs}

_EMOTION_RULES = [
    {"name": "explosion", "keywords": ("爆炸", "炸开", "炸裂", "轰的一声", "巨响", "崩塌", "砸碎"), "effect": "震动屏闪", "transition": "放射", "sfx": "冲击转场", "fast_pref": "fast_slam_zoom", "want_fast": True, "want_fx": True, "want_tr": True, "priority": 10},
    {"name": "blade", "keywords": ("拔剑", "拔刀", "挥刀", "劈来", "斩出", "一刀", "一剑", "利刃", "瞬杀"), "effect": "震动+幻影 II", "transition": "震动 II", "sfx": "唰_闪切", "fast_pref": "fast_whip_x", "want_fast": True, "want_fx": True, "want_tr": True, "priority": 9},
    {"name": "melee", "keywords": ("一巴掌", "巴掌", "打脸", "扇飞", "踹飞", "一脚", "一拳", "拍在", "抽飞", "踢飞"), "effect": "震动+幻影 II", "transition": "震动 II", "sfx": "拍打_打脸", "fast_pref": "fast_slam_zoom", "want_fast": True, "want_fx": True, "want_tr": True, "priority": 9},
    {"name": "rage", "keywords": ("怒吼", "暴怒", "杀气", "爆发", "黑化", "觉醒", "猛攻", "威压"), "effect": "震动+幻影 II", "transition": "放射", "sfx": "冲击转场", "fast_pref": "fast_drop_y", "want_fast": True, "want_fx": True, "want_tr": True, "priority": 8},
    {"name": "shock", "keywords": ("大惊", "吃惊", "一愣", "惊醒", "脸色大变", "瞳孔", "傻眼", "不敢相信", "怎么可能", "没想到", "下一秒", "就在这时", "突然", "竟然", "居然"), "effect": "幻影 II", "transition": "推近", "sfx": "咚_重音震惊", "fast_pref": "fast_drop_y", "want_fast": True, "want_fx": True, "want_tr": True, "priority": 7},
    {"name": "scene_shift", "keywords": ("视角一转", "另一边", "与此同时", "画面一转"), "effect": "无", "transition": "竖向模糊", "sfx": "呼_甩镜", "fast_pref": None, "want_fast": False, "want_fx": False, "want_tr": True, "priority": 6},
    {"name": "time_skip", "keywords": ("转眼间", "几天后", "不久后", "第二天", "次日", "多年后"), "effect": "无", "transition": "叠化", "sfx": "唰_闪切", "fast_pref": None, "want_fast": False, "want_fx": False, "want_tr": True, "priority": 6},
    {"name": "dash", "keywords": ("瞬身", "闪到", "飞速", "纵身一跃", "冲向", "狂奔"), "effect": "冲刺 III", "transition": "竖向模糊", "sfx": "预设_轻甩入", "fast_pref": "fast_whip_x", "want_fast": True, "want_fx": True, "want_tr": True, "priority": 7},
]

def _analyze_mood(text):
    t = (text or "").strip()
    best, best_sc = None, 0
    for r in _EMOTION_RULES:
        hits = sum(1 for kw in r["keywords"] if kw in t)
        if hits > 0 and (r["priority"] + hits) > best_sc:
            best, best_sc = r, r["priority"] + hits
    return best

def auto_direct_panels(panels, aspect="4:3", speed_scale=1.0, fast_frame_density=0.05):
    tpl = load_jianying_templates()
    sfx_cat = tpl.get("sfx_catalog") or {}
    last_y, last_x, last_z = "down", "right", "zoom_in"
    last_fast = last_fx = last_tr = last_sfx = -10
    min_fast_gap = max(5, int(round(1.0 / max(0.02, float(fast_frame_density))))) if fast_frame_density > 0 else 9999
    tr_cycle = ["放射", "叠化", "竖向模糊", "推近", "泛光", "震动 II"]
    tr_rot = sfx_rot = 0
    stats = {"total": 0, "up_down": 0, "left_right": 0, "zoom": 0, "fast_frames": 0, "effects": 0, "transitions": 0, "sfx": 0}

    for i, p in enumerate(panels):
        ip = p.get("image_path")
        if not ip or not os.path.isfile(ip):
            continue
        stats["total"] += 1
        dur = float(p.get("duration") or 3.5)
        info = detect_subject_focus(ip)
        iw, ih, ar, fx, fy = info["width"], info["height"], info["aspect"], info["fx"], info["fy"]
        p["width"], p["height"], p["subject_fx"], p["subject_fy"] = iw, ih, fx, fy
        rule = _analyze_mood(p.get("text") or "")

        # 1. 按图片长宽比决定运动轴向，严格「一上一下 / 一左一右 / 一推一拉」反向交替（收窄缩放区，杜绝偏方漫剧全是缩放！）
        if ar < 1.18:
            mode = "down" if last_y == "up" else "up"
        elif ar > 1.28:
            mode = "left" if last_x == "right" else "right"
        else:
            mode = "zoom_out" if last_z == "zoom_in" else "zoom_in"

        use_fast, forced = False, None
        if fast_frame_density > 0:
            if i == 0:
                use_fast, forced = True, "fast_slam_zoom"
            elif i == 1:
                use_fast, forced = True, ("fast_drop_y" if ar <= 1.18 else "fast_whip_x")
            elif i < 15:
                if (rule and rule.get("want_fast") and (i - last_fast) >= 4) or ((i - last_fast) >= 6 and (not rule or rule.get("want_fast", True))):
                    use_fast = True
            else:
                if (rule and rule.get("want_fast") and (i - last_fast) >= max(6, min_fast_gap - 6)) or ((i - last_fast) >= min_fast_gap and (not rule or rule.get("want_fast", True))):
                    use_fast = True

        if use_fast:
            if forced:
                fmode = forced
            elif rule and rule.get("fast_pref"):
                fmode = rule["fast_pref"]
                if fmode == "fast_whip_x" and ar < 1.18:
                    fmode = "fast_drop_y"
                elif fmode == "fast_drop_y" and ar > 1.28:
                    fmode = "fast_whip_x"
            else:
                fmode = "fast_drop_y" if ar < 1.18 else ("fast_whip_x" if ar > 1.28 else "fast_slam_zoom")
            mode = fmode
            last_fast = i
            stats["fast_frames"] += 1

        p["keyframe"] = mode
        motion_plan = compute_panel_keyframes(iw, ih, dur, mode, aspect=aspect, fx=fx, fy=fy, speed_scale=speed_scale)
        p["motion_plan"] = motion_plan

        if mode in ("up", "down"):
            last_y = mode
            stats["up_down"] += 1
        elif mode in ("left", "right"):
            last_x = mode
            stats["left_right"] += 1
        elif mode in ("zoom_in", "zoom_out"):
            last_z = mode
            stats["zoom"] += 1
        elif mode == "fast_drop_y":
            for kf in motion_plan.get("keyframes") or []:
                if kf.get("property_type") == "KFTypePositionY" and len(kf.get("points") or []) >= 2:
                    last_y = "up" if kf["points"][-1][1] > kf["points"][0][1] else "down"
                    break
        elif mode == "fast_whip_x":
            for kf in motion_plan.get("keyframes") or []:
                if kf.get("property_type") == "KFTypePositionX" and len(kf.get("points") or []) >= 2:
                    last_x = "right" if kf["points"][-1][1] > kf["points"][0][1] else "left"
                    break

        if i == 1:
            p["effect"] = "震动+幻影 II"; last_fx = i; stats["effects"] += 1
        elif rule and rule.get("want_fx") and (i - last_fx) >= 4:
            p["effect"] = rule["effect"]; last_fx = i; stats["effects"] += 1
        elif use_fast and i > 1 and (i - last_fx) >= 5:
            # 纯节奏快帧用顺滑的「幻影 II」，避免普通文戏高频「震动」引发震颤观感
            p["effect"] = "幻影 II"; last_fx = i; stats["effects"] += 1
        else:
            p["effect"] = "无"

        if i == 1:
            p["transition"] = "放射"; last_tr = i; stats["transitions"] += 1
        elif i > 1 and rule and rule.get("want_tr") and (i - last_tr) >= 4:
            p["transition"] = rule["transition"]; last_tr = i; stats["transitions"] += 1
        elif i > 1 and use_fast and (i - last_tr) >= 5:
            p["transition"] = tr_cycle[tr_rot % len(tr_cycle)]; tr_rot += 1; last_tr = i; stats["transitions"] += 1
        else:
            p["transition"] = "无"

        chosen = ""
        if i == 0 and "咚_重音震惊" in sfx_cat:
            chosen = "咚_重音震惊"
        elif i == 1 and "预设_轻甩入" in sfx_cat:
            chosen = "预设_轻甩入"
        elif rule and rule["sfx"] in sfx_cat and rule["sfx"] in CLEAN_AUTO_SFX_WHITELIST and (i - last_sfx) >= 3:
            chosen = rule["sfx"]
        elif use_fast and (i - last_sfx) >= 4:
            cand = "预设_轻甩入" if (sfx_rot % 2 == 0) else "预设_轻转折"
            sfx_rot += 1
            if cand in sfx_cat:
                chosen = cand

        if chosen:
            p["sfx"] = sfx_cat[chosen]["label"]
            p["sfx_key"] = chosen
            last_sfx = i
            stats["sfx"] += 1
        else:
            p["sfx"] = "无"
            p["sfx_key"] = ""
    return stats
