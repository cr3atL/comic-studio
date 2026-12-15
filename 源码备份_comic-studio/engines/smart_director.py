import os
import json
import math
import numpy as np
from PIL import Image

from config import ASSETS_DIR

# 从用户 15 部 20分钟+ 4:3 漫剧成片（6467 个真实分镜）验证出的 V1 黄金匀速基准（丝滑不晕屏）
GOLDEN_VEL_Y = 0.085      # 竖图上下匀速 (剪映归一化坐标/秒)
GOLDEN_VEL_X = 0.065      # 横图左右匀速
GOLDEN_VEL_SCALE = 0.055  # 方图推拉匀速


ASPECT_MAP = {
    "4:3": (1440, 1080),
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "3:4": (1080, 1440),
    "1:1": (1080, 1080),
}

_TEMPLATES_CACHE = None


def load_jianying_templates():
    global _TEMPLATES_CACHE
    if _TEMPLATES_CACHE is not None:
        return _TEMPLATES_CACHE
    def read_catalog(filename):
        try:
            with open(os.path.join(ASSETS_DIR, filename), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    templates = read_catalog("jianying_templates.json")
    for group in ("video_effects", "transitions"):
        for preset in (templates.get(group) or {}).values():
            path = preset.get("path")
            if isinstance(path, str) and path.startswith("$LOCALAPPDATA/"):
                preset["path"] = os.path.expandvars(path)
    local = read_catalog("commercial_assets.json")
    templates.setdefault("sfx_catalog", {}).update(local.get("sfx_catalog", {}))
    templates["local_visuals"] = local.get("local_visuals", {})
    templates["local_director_rules"] = local.get("director_rules", [])
    _TEMPLATES_CACHE = templates
    return _TEMPLATES_CACHE


_VISUAL_DIRECTORIES = {"effect": "effects", "transition": "transitions"}


def get_local_visual(kind, label):
    catalog = load_jianying_templates()["local_visuals"].get(kind, {})
    item = catalog.get(label)
    if item:
        filename = item["filename"]
        path = os.path.join(ASSETS_DIR, _VISUAL_DIRECTORIES[kind], filename)
        if os.path.isfile(path):
            return {**item, "path": path, "label": label}
    return None


def transition_sides(asset, before, after, units_per_second):
    """Bound each side so neighboring transitions can share a short shot."""
    # Derive the second half from the same integer length to avoid overruns by one tick.
    length = round(asset["duration"] * units_per_second)
    half = round(length / 2)
    return min(before // 2, half), min(after // 2, length - half), half


def get_sfx_file_path(sfx_key):
    tpl = load_jianying_templates()
    cat = tpl.get("sfx_catalog") or {}
    item = cat.get(sfx_key)
    if not item:
        # 兼容按展示标签查找
        for k, v in cat.items():
            if v.get("label") == sfx_key or v.get("orig_name") == sfx_key:
                item = v
                break
    if not item:
        return None, None
    fp = os.path.join(ASSETS_DIR, "sfx", item["filename"])
    if os.path.isfile(fp):
        return fp, item
    return None, None


def _mean_patch(array, radius):
    padded = np.pad(array, radius, mode="edge")
    integral = np.pad(padded, ((1, 0), (1, 0))).cumsum(0, dtype=float).cumsum(1)
    n = 2 * radius + 1
    return (integral[n:, n:] - integral[:-n, n:] - integral[n:, :-n] + integral[:-n, :-n]) / n**2


def detect_subject_focus(image_path, aspect="4:3", text=""):
    """Rank actual canvas-sized windows; give directional strokes less weight than local detail."""
    with Image.open(image_path) as im:
        iw, ih = im.size
        ratio = min(192 / min(iw, ih), 640 / max(iw, ih), 1.)
        size = (max(4, round(iw*ratio)), max(4, round(ih*ratio)))
        rgb = np.asarray(im.convert("RGB").resize(size, Image.Resampling.BILINEAR), dtype=float)/255
    w, h = size
    r, g, b = rgb.transpose(2, 0, 1)
    gray = .299*r + .587*g + .114*b
    gy, gx = np.gradient(gray)
    xx, yy, xy = (_mean_patch(v, 4) for v in (gx*gx, gy*gy, gx*gy))
    minor = np.maximum(0., (xx+yy-np.sqrt((xx-yy)**2 + 4*xy**2))*.5)
    corners = np.minimum(1., np.sqrt(minor)*14)
    chroma = rgb.max(axis=2) - rgb.min(axis=2)
    # Colored outlines near neutral paper or lettering should not win merely by contrast.
    paper = _mean_patch(((gray > .9) & (chroma < .12)).astype(float), 6)
    skin = ((r > .47) & (r-g > .045) & (g-b > -.025) & (r-b < .53))
    face_line = any(key in text for key in ("眼神", "瞳孔", "眼睛", "脸色", "表情", "冷汗"))
    color_detail = np.sqrt(sum((_mean_patch(c*c, 4)-_mean_patch(c, 4)**2).clip(0) for c in (r-g,g-b)))
    score = ((corners*(.32+np.minimum(1.,chroma*3)) + np.minimum(.7,color_detail*3)
              + skin*(1.8 if face_line else .95) + .09*np.minimum(chroma*3, 1.)) * (1-.86*paper))
    # Parallel speed lines have one dominant gradient orientation. Faces, hands and
    # intersecting silhouettes usually have detail in both directions.
    isotropy = minor / (xx + yy + .00002)
    score *= .28 + 3.4*isotropy
    if face_line:
        warm_accent = (r-g > .04) & (g-b > .16) & (r > .50)
        score += 2.5*warm_accent
    cw, ch = ASPECT_MAP.get(aspect, (1440,1080))
    cover = max(cw/iw, ch/ih)*1.03
    vw = max(2,min(w,round(cw/cover/iw*w)))
    vh = max(2,min(h,round(ch/cover/ih*h)))
    # All legal windows are compared via summed areas, including either edge of a long strip.
    integral = np.pad(score, ((1,0),(1,0))).cumsum(0).cumsum(1)
    def window_mean(dx,dy):
        a,b = vw-2*dx,vh-2*dy
        vals = (integral[b:,a:]-integral[:-b,a:]-integral[b:,:-a]+integral[:-b,:-a])/(a*b)
        return vals[dy:dy+h-vh+1, dx:dx+w-vw+1]
    windows = .42*window_mean(0,0) + .58*window_mean(vw//5,vh//5)
    ys,xs = np.ogrid[:h-vh+1,:w-vw+1]
    windows *= 1-.12*(((xs+vw/2)/w-.5)**2 + ((ys+vh/2)/h-.45)**2)
    y,x = np.unravel_index(windows.argmax(), windows.shape)
    fx, fy = (x + vw/2) / w, (y + vh/2) / h
    if face_line and .0005 < warm_accent.mean() < .035:
        # A compact iris highlight surrounded by ink gives a more precise anchor
        # than hair texture across the entire candidate window.
        ink = _mean_patch((gray < .36).astype(float), 5)
        accent = warm_accent * np.minimum(1., ink*7) * np.minimum(1., corners*3)
        rows, cols = np.indices(accent.shape)
        near = (np.abs(rows/h-fy) < vh/h*.70) & (np.abs(cols/w-fx) < vw/w*.57)
        accent *= near
        mass = accent.sum()
        if mass > 4:
            ax, ay = (accent*cols).sum()/mass/w, (accent*rows).sum()/mass/h
            spread = (accent*((rows/h-ay)**2+(cols/w-ax)**2)).sum()/mass
            if spread < .012:
                fx += float(np.clip(ax-fx, -vw/w*.24, vw/w*.24))
                fy += float(np.clip(ay-fy, -vh/h*.25, vh/h*.25))
    strength = float(windows[y,x])
    directional = float(np.sum(minor)/max(1e-8,np.sum(xx+yy)))
    review = ""
    if (strength < .13 or (directional < .078 and np.mean(skin) < .008 and paper.mean() > .12)
            or (face_line and chroma.mean() < .06 and paper.mean() > .25 and isotropy.mean() < .085)):
        review = "纹理或留白占比高，请核对画面能否交代这句旁白"
    return dict(width=iw,height=ih,aspect=iw/ih,fx=round(float(fx), 5),
                fy=round(float(fy), 5), review=review)


def compute_panel_keyframes(iw, ih, duration, mode, aspect="4:3", fx=.5, fy=.45, speed_scale=1.):
    """Start on the subject and limit its displacement in units of the visible canvas."""
    cw,ch = ASPECT_MAP.get(aspect,(1440,1080))
    fit = min(cw/iw,ch/ih)
    cover = max(cw/iw,ch/ih)/fit
    dur = max(.000001, float(duration))
    scale = cover * (1.015 if mode=="none" else 1.035)
    def pose(t, sc, dx=0., dy=0.):
        rw,rh = iw*fit*sc/cw, ih*fit*sc/ch
        def clamp(value, ratio):
            limit=max(0.,ratio-1.)
            return max(-limit,min(limit,value))
        return t,sc,clamp((1-2*fx)*rw+dx,rw),clamp((2*fy-1)*rh+dy,rh)
    travel = min(.26, dur*max(0.,speed_scale)*GOLDEN_VEL_Y)
    poses = [pose(0.,scale)]
    if mode in ("up","down","alternate_y","left","right"):
        dx = {"left":-travel, "right":travel}.get(mode,0.)
        dy = {"up":travel, "down":-travel, "alternate_y":travel}.get(mode,0.)
        poses.append(pose(dur,scale,dx,dy))
    elif mode in ("zoom_in","zoom_out","fast_slam_zoom"):
        hi = scale*(1+min(.13,.034*dur*speed_scale))
        if mode=="fast_slam_zoom":
            poses = [pose(0.,hi*1.04),pose(min(.18,dur*.25),scale*1.025),pose(dur,scale)]
        elif mode=="zoom_out":
            poses = [pose(0.,hi),pose(dur,scale)]
        else:
            poses.append(pose(dur,hi))
    elif mode in ("fast_drop_y","fast_whip_x"):
        dx,dy = (.20,0.) if mode=="fast_whip_x" else (0.,.20)
        poses = [pose(0.,scale,-dx,-dy),pose(min(.18,dur*.25),scale),pose(dur,scale,dx*.35,dy*.35)]
    first = poses[0]
    tracks = [{"property_type": name,"points":[[p[0],p[idx]] for p in poses]}
              for name,idx in (("KFTypePositionX",2),("KFTypePositionY",3),("KFTypeScaleX",1),("KFTypeScaleY",1))
              if len(poses)>1]
    return dict(scale=first[1],tx=first[2],ty=first[3],keyframes=tracks)


def _panel_focus(panel, aspect):
    override = panel.get("subject_override")
    if override and len(override)==2:
        return float(override[0]), float(override[1]), ""
    if ("subject_fx" in panel and "subject_fy" in panel and "track_subject" not in panel
            and not panel.get("motion_plan") and not panel.get("jianying_motion")):
        return float(panel["subject_fx"]), float(panel["subject_fy"]), ""
    if panel.get("track_subject") is False:
        return .5,.5,""
    info = detect_subject_focus(panel["image_path"],aspect,panel.get("text") or "")
    return info["fx"],info["fy"],info["review"]


def _pan_mode(iw,ih,aspect,fx,fy,index):
    cw,ch=ASPECT_MAP.get(aspect,(1440,1080))
    ratio=iw/ih/(cw/ch)
    if ratio < .88:
        return "down" if fy > .55 else "up" if fy < .45 or index%2==0 else "down"
    if ratio > 1.14:
        return "right" if fx > .55 else "left" if fx < .45 or index%2==0 else "right"
    return "zoom_in" if index%2==0 else "zoom_out"


def panel_motion(panel, iw, ih, duration, aspect, default_mode="auto_smart", speed=1., index=0):
    native = panel.get("jianying_motion") or {}
    clip = native.get("clip") or {}
    if clip and native.get("aspect") in (None, "", aspect):
        # Normalize independently keyed properties onto one time grid for the local preview.
        # The Jianying exporter separately retains the original native tracks and easing.
        defaults = {
            "KFTypeScaleX": (clip.get("scale") or {}).get("x", 1.),
            "KFTypeScaleY": (clip.get("scale") or {}).get("y", 1.),
            "KFTypePositionX": (clip.get("transform") or {}).get("x", 0.),
            "KFTypePositionY": (clip.get("transform") or {}).get("y", 0.),
        }
        source_length = native.get("duration_us") or duration*1e6
        props = {}
        for track in native.get("keyframes") or []:
            name = track.get("property_type")
            if name in defaults:
                pts = sorted((max(0.,min(duration,k.get("time_offset",0)*duration/source_length)),
                              float(k["values"][0])) for k in track.get("keyframe_list") or [] if k.get("values"))
                if pts:
                    props[name] = pts
        times = sorted({0.,duration,*(t for pts in props.values() for t,_ in pts)})
        tracks = []
        for name, value in defaults.items():
            pts = props.get(name, [(0.,value)])
            ts, vs = zip(*pts)
            vals = np.interp(times, ts, vs)
            defaults[name] = float(vals[0])
            tracks.append(dict(property_type=name, points=list(zip(times,vals.tolist()))))
        return panel.get("keyframe") or "default", dict(scale=defaults["KFTypeScaleX"],
                    tx=defaults["KFTypePositionX"],ty=defaults["KFTypePositionY"],keyframes=tracks)
    from engines.direction_plan import motion_segments
    saved = motion_segments(panel, iw, ih, duration, aspect)
    if saved:
        return saved[0]["mode"], saved[0]["motion"]
    fx,fy,_ = _panel_focus(panel,aspect)
    mode=panel.get("keyframe") or "default"
    if mode=="default":
        mode = _pan_mode(iw,ih,aspect,fx,fy,index) if default_mode=="auto_smart" else default_mode
    if mode=="alternate_y":
        mode="up" if index%2==0 else "down"
    return mode,compute_panel_keyframes(iw,ih,duration,mode,aspect,fx,fy,speed)


# 零 Token 纯本地中文漫剧文案情绪与音效/特效规则表
# 严格基于用户 20 部 20分钟+ 真实工程（3229 次真实音效落点）提炼：
# - want_fast/want_fx/want_tr 精确控制绑定关系（例如：系统弹窗和翻篇绝不乱加震动和快速帧！）
_EMOTION_RULES = [
    {
        "name": "explosion",
        "keywords": ("爆炸", "炸开", "炸裂", "轰轰作响", "一声巨响", "轰的一声", "巨响", "崩塌", "猛烈撞击", "砸碎", "陨石", "雷击"),
        "effect": "震动屏闪",
        "transition": "放射",
        "sfx": "爆炸_撞击",
        "fast_pref": "fast_slam_zoom",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 10,
    },
    {
        "name": "gun",
        "keywords": ("开枪", "子弹", "扣动扳机", "枪声", "射击", "狙击"),
        "effect": "震动屏闪",
        "transition": "震动 II",
        "sfx": "枪声_射击",
        "fast_pref": "fast_slam_zoom",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 10,
    },
    {
        "name": "blade",
        "keywords": ("抓过宝剑", "拿起剑", "拔剑", "拔刀", "挥刀", "朝我劈来", "劈来", "斩出", "一刀", "一剑", "刀架在", "剑气", "利刃", "瞬杀", "出鞘", "劈砍"),
        "effect": "震动+幻影 II",
        "transition": "震动 II",
        "sfx": "挥刀_出招",
        "fast_pref": "fast_whip_x",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 9,
    },
    {
        "name": "melee",
        "keywords": ("一巴掌", "巴掌", "打脸", "扇飞", "踹飞", "扫堂腿", "一脚", "一拳", "重重劈", "拍在", "抽飞", "躲过", "扑倒", "反手一", "踢飞"),
        "effect": "震动+幻影 II",
        "transition": "震动 II",
        "sfx": "拍打_打脸",
        "fast_pref": "fast_slam_zoom",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 9,
    },
    {
        "name": "rage",
        "keywords": ("雷霆大怒", "青筋暴起", "怒吼", "暴怒", "杀气", "爆发", "撕心裂肺", "威压", "黑化", "觉醒", "猛攻", "咬牙切齿", "气不过"),
        "effect": "震动+幻影 II",
        "transition": "放射",
        "sfx": "冲击转场",
        "fast_pref": "fast_drop_y",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 8,
    },
    {
        "name": "system",
        "keywords": ("系统面板", "系统弹窗", "系统提示", "系统指示", "属性面板", "系统传来", "弹出系统", "提示音", "解锁了", "任务完成"),
        "effect": "无",
        "transition": "无",
        "sfx": "系统_科技提示",
        "fast_pref": None,
        "want_fast": False, "want_fx": False, "want_tr": False,
        "priority": 8,
    },
    {
        "name": "shock",
        "keywords": ("瞬间大惊", "一脸吃惊", "不由一愣", "猛地惊醒", "差点吓尿", "瞬间炸了", "脸色大变", "瞳孔", "傻眼", "不敢相信", "怎么可能", "没想到", "话音刚落", "下一秒", "就在这时", "然而就在", "却突然", "突然", "竟然", "居然"),
        "effect": "幻影 II",
        "transition": "推近",
        "sfx": "咚_重音震惊",
        "fast_pref": "fast_drop_y",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 7,
    },
    {
        "name": "scene_shift",
        "keywords": ("视角一转", "另外一边", "另一边", "与此同时", "画面一转", "而在另一", "转眼在另一"),
        "effect": "无",
        "transition": "竖向模糊",
        "sfx": "呼_甩镜",
        "fast_pref": None,
        "want_fast": False, "want_fx": False, "want_tr": True,
        "priority": 6,
    },
    {
        "name": "time_skip",
        "keywords": ("转眼间", "片刻之后", "几天后", "不久后", "小时过后", "再次睁开眼", "第二天", "次日", "很多年前", "想当年", "多年后", "一段时间后", "唰的一下"),
        "effect": "无",
        "transition": "叠化",
        "sfx": "唰_闪切",
        "fast_pref": None,
        "want_fast": False, "want_fx": False, "want_tr": True,
        "priority": 6,
    },
    {
        "name": "suspense",
        "keywords": ("诡异", "毛骨悚然", "发抖", "颤抖", "冷汗", "死寂", "阴森", "刺骨", "恐怖", "陷入了昏迷", "倒头昏死"),
        "effect": "灵魂出窍",
        "transition": "叠化",
        "sfx": "水滴_冷场惊悚",
        "fast_pref": None,
        "want_fast": False, "want_fx": True, "want_tr": False,
        "priority": 6,
    },
    {
        "name": "dash",
        "keywords": ("瞬身", "闪到", "飞速", "纵身一跃", "冲了上去", "逃跑", "狂奔", "冲向"),
        "effect": "冲刺 III",
        "transition": "竖向模糊",
        "sfx": "预设_轻甩入",
        "fast_pref": "fast_whip_x",
        "want_fast": True, "want_fx": True, "want_tr": True,
        "priority": 7,
    },
]


def _analyze_script_mood(text, duration):
    # A warning, a comparison or a hypothetical action is not an impact.
    import re
    clauses = re.split(r"[。！？；，,\n]", (text or "").strip())
    t = " ".join(c for c in clauses if not re.search(
        r"别想|别再|没有|并未|并没|并不|不曾|没能|不许|不要|差点|险些|仿佛|犹如|好像|假如|如果|要是|想象", c))
    best = None
    best_score = 0
    local_rules = load_jianying_templates()["local_director_rules"]
    for rule in (*_EMOTION_RULES, *local_rules):
        hits = sum(1 for kw in rule["keywords"] if kw in t)
        if hits > 0:
            sc = rule["priority"] + hits
            if sc > best_score:
                if rule.get("name") == "local" and (
                    (rule.get("want_fx") and not get_local_visual("effect", rule["effect"]))
                    or (rule.get("want_tr") and not get_local_visual("transition", rule["transition"]))
                    or not get_sfx_file_path(rule["sfx"])[0]
                ):
                    continue
                best_score = sc
                best = rule
    return best, best_score


def auto_direct_panels(
    panels,
    aspect="4:3",
    speed_scale=1.0,
    enable_subject=True,
    fast_frame_density=0.10,
    enable_fx=True,
    enable_transitions=True,
    enable_sfx=True,
    progress_cb=None,
    selected_ids=None,
    preserve_manual=True,
):
    """
    一键智能编排整部漫剧的所有分镜（0 Token 纯本地运行）：
    按目标画幅、主体窗口和文案选择运镜。在情绪节点安排配效，标记需要核对的画面。
    """
    tpl = load_jianying_templates()
    sfx_cat = tpl.get("sfx_catalog") or {}

    last_fast_idx = last_fx_idx = last_tr_idx = last_sfx_idx = -10000
    min_fast_gap = max(2, round(.6 / fast_frame_density)) if fast_frame_density > 0 else 0
    stats = {
        "total": 0,
        "review": [],
        "up_down": 0,
        "left_right": 0,
        "zoom": 0,
        "fast_frames": 0,
        "effects": 0,
        "transitions": 0,
        "sfx": 0,
    }

    for i, p in enumerate(panels):
        ip = p.get("image_path")
        if not ip or not os.path.isfile(ip):
            continue
        if selected_ids is not None and p["id"] not in selected_ids:
            continue
        if not preserve_manual:
            for key in ("direction_locks", "jianying_motion", "subject_override"):
                p.pop(key, None)
        if p.get("jianying_motion") and preserve_manual:
            stats["total"] += 1
            if progress_cb:
                progress_cb(stats["total"])
            continue
        p.pop("direction_plan", None)

        stats["total"] += 1
        dur = float(p.get("duration") or 3.5)
        p["track_subject"] = enable_subject
        with Image.open(ip) as im:
            iw,ih = im.size
        fx,fy,review = _panel_focus(p,aspect)
        p.update(width=iw,height=ih,subject_fx=fx,subject_fy=fy,framing_review=review)
        if review:
            stats["review"].append(i+1)
        rule,_ = _analyze_script_mood(p.get("text") or "",dur)
        mode = _pan_mode(iw,ih,aspect,fx,fy,i)
        use_fast = bool(min_fast_gap and rule and rule.get("want_fast") and not review
                        and dur >= .8 and i-last_fast_idx >= min_fast_gap)
        locks = p.get("direction_locks") or []
        if "keyframe" in locks:
            mode = p.get("keyframe") or mode
            if mode.startswith("fast_"):
                last_fast_idx = i
                stats["fast_frames"] += 1
        elif review:
            mode = "none"
        elif use_fast:
            mode = rule.get("fast_pref") or "fast_slam_zoom"
            last_fast_idx = i
            stats["fast_frames"] += 1
        elif mode in ("up","down"):
            stats["up_down"] += 1
        elif mode in ("left","right"):
            stats["left_right"] += 1
        else:
            stats["zoom"] += 1
        p["keyframe"] = mode
        p["motion_plan"] = compute_panel_keyframes(
            iw=iw,
            ih=ih,
            duration=dur,
            mode=mode,
            aspect=aspect,
            fx=fx,
            fy=fy,
            speed_scale=speed_scale,
        )

        from engines.direction_plan import install_plan
        install_plan(p, aspect, [dict(start=0., end=dur, mode=mode, motion=p["motion_plan"])])

        if enable_fx and "effect" not in locks:
            p["effect"] = "无"
            if rule and rule.get("want_fx") and not review and i-last_fx_idx >= 3:
                p["effect"] = rule["effect"]
                last_fx_idx = i
                stats["effects"] += 1
        if enable_transitions and "transition" not in locks:
            p["transition"] = "无"
            if i and rule and rule.get("want_tr") and not review and i-last_tr_idx >= 3:
                p["transition"] = rule["transition"]
                last_tr_idx = i
                stats["transitions"] += 1
        if enable_sfx and "sfx" not in locks:
            p.update(sfx="无",sfx_key="")
            key = rule.get("sfx") if rule else None
            if key in sfx_cat and i-last_sfx_idx >= 2:
                p.update(sfx=sfx_cat[key]["label"],sfx_key=key)
                last_sfx_idx = i
                stats["sfx"] += 1

        if progress_cb:
            progress_cb(stats["total"])

    return stats
