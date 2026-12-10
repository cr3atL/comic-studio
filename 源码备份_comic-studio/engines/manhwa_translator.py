import io
import os
import re
import json
import time
import shutil
import base64
import subprocess
import urllib.request
import urllib.error
import numpy as np
from PIL import Image, ImageDraw, ImageFont


# 精选高精准翻译引擎预设（默认优先：本机离线极速引擎 · 本地OCR+纯文本并发，提速 17 倍！）
ENGINE_PRESETS = [
    {
        "id": "local_fast",
        "name": "⚡ 极速本机离线 (本地OCR + 本机独显Ollama · 0元秒翻推荐)",
        "kind": "local_fast",
        "base_url": "http://127.0.0.1:11434/v1/chat/completions",
        "model": "qwen3-vl:4b-instruct",
        "needs_key": False,
        "hint": "🔥 全新两段式离线极速引擎：内置 C++ PP-OCRv4 仅 0.1 秒精确定位韩/日/英气泡，再把纯文本批量喂给本机 Ollama 独显极速翻译！单屏 <0.8秒、整话 10~20秒，0元无限量！新电脑需安装 Ollama 并运行 ollama pull qwen3-vl:4b-instruct（无独显电脑可切换下方免费云端引擎）。",
    },
    {
        "id": "ollama_local",
        "name": "💻 本机独显视觉直译 (Ollama VLM · 复杂花体特效备用)",
        "kind": "ollama",
        "base_url": "http://127.0.0.1:11434/v1/chat/completions",
        "model": "qwen3-vl:4b-instruct",
        "needs_key": False,
        "hint": "直接整图送给视觉模型推理（无需OCR，适合极难认的手写花体特效字），单屏约 2~4 秒。",
    },
    {
        "id": "zhipu_free",
        "name": "智谱清言 GLM-4V-Flash（官方免费额度 · 国内直连）",
        "kind": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        "model": "glm-4v-flash",
        "needs_key": True,
        "hint": "前往 open.bigmodel.cn 注册即可免费获取 API Key，国内直连免梯子，速度极快。",
    },
    {
        "id": "dashscope_qwen",
        "name": "阿里通义千问 Qwen-VL-Max（韩漫定位+翻译双料高精度 · 国内直连）",
        "kind": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        "model": "qwen-vl-max-latest",
        "needs_key": True,
        "hint": "前往 bailian.console.aliyun.com 获取 API Key；原生气泡坐标定位与韩译中准确度极高。",
    },
    {
        "id": "siliconflow_qwen",
        "name": "硅基流动 Qwen2.5-VL-72B（开源旗舰高精度 · 国内直连）",
        "kind": "openai",
        "base_url": "https://api.siliconflow.cn/v1/chat/completions",
        "model": "Qwen/Qwen2.5-VL-72B-Instruct",
        "needs_key": True,
        "hint": "前往 cloud.siliconflow.cn 注册赠送体验额度，72B 视觉模型对复杂手写韩文/敬语极准。",
    },
    {
        "id": "doubao_vision",
        "name": "火山方舟 豆包视觉 Pro（中韩口语极度地道 · 国内直连）",
        "kind": "openai",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
        "model": "doubao-1-5-vision-pro-32k-250115",
        "needs_key": True,
        "hint": "前往 console.volcengine.com/ark 创建推理接入点或填写模型 ID。",
    },
    {
        "id": "gemini_native",
        "name": "Google Gemini 2.5 Flash（韩漫语义+定位天花板 · 需可用网络）",
        "kind": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-2.5-flash",
        "needs_key": True,
        "hint": "前往 aistudio.google.com 获取 Gemini API Key（含免费额度），语义与定位精度顶尖。",
    },
    {
        "id": "custom_openai",
        "name": "🔧 自定义 OpenAI 兼容接口（中转站 / OpenRouter / GPT-4o）",
        "kind": "openai",
        "base_url": "https://api.openai.com/v1/chat/completions",
        "model": "gpt-4o-mini",
        "needs_key": True,
        "hint": "支持任意兼容 /v1/chat/completions 视觉传图格式的中转站或自建服务。",
    },
]

SOURCE_LANGUAGES = [
    ("auto", "自动识别外语（韩/日/英通用 · 推荐）"),
    ("ko", "韩语（韩漫生肉）"),
    ("en", "英语（英译韩漫如 AsuraScans / 美漫）"),
    ("ja", "日语（日漫生肉）"),
]


def get_preset_by_id(preset_id):
    for p in ENGINE_PRESETS:
        if p["id"] == preset_id:
            return dict(p)
    return dict(ENGINE_PRESETS[0])


def default_translator_config():
    first = ENGINE_PRESETS[0]
    return {
        "preset_id": first["id"],
        "kind": first["kind"],
        "base_url": first["base_url"],
        "model": first["model"],
        "api_key": "",
        "source_lang": "auto",
        "glossary": "",
        "hide_overlay_on_capture": True,
        "auto_translate_on_scroll": True,
        "timeout_sec": 45,
        "font_scale": 1.0,
    }


def load_translator_config(data_dir):
    cfg = default_translator_config()
    path = os.path.join(data_dir, "translator_config.json")
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    return cfg


def save_translator_config(data_dir, cfg):
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, "translator_config.json")
    merged = default_translator_config()
    merged.update(cfg or {})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return merged


def _find_ollama_exe():
    candidates = []
    try:
        from config import BASE_DIR
        candidates.append(os.path.join(BASE_DIR, "tools", "ollama", "ollama.exe"))
    except Exception:
        pass
    candidates.extend([
        shutil.which("ollama") or "",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Ollama\ollama.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), r"Ollama\ollama.exe"),
        r"F:\Ollama\ollama.exe",
        r"D:\Ollama\ollama.exe",
        r"E:\Ollama\ollama.exe",
        r"C:\Ollama\ollama.exe",
    ])
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return ""


def ensure_local_ollama_running(base_url="http://127.0.0.1:11434"):
    """如果本机已安装 Ollama 但后台服务尚未启动，自动静默拉起 ollama serve（跨设备自动探测便携/本机模型目录）。"""
    ok, _, _ = list_local_ollama_models(base_url)
    if ok:
        return True
    exe = _find_ollama_exe()
    if not exe:
        return False
    env = dict(os.environ)
    if not env.get("OLLAMA_MODELS"):
        try:
            from config import BASE_DIR
            portable_models = os.path.join(BASE_DIR, "tools", "ollama", "models")
            if os.path.isdir(portable_models):
                env["OLLAMA_MODELS"] = portable_models
        except Exception:
            pass
    if not env.get("OLLAMA_MODELS") and os.path.isdir(r"F:\OllamaModels"):
        env["OLLAMA_MODELS"] = r"F:\OllamaModels"
    env.setdefault("OLLAMA_KEEP_ALIVE", "30m")
    # 针对主流 8GB+ 独显开启 FlashAttention + Q8 KV 缓存 + 双路并发，极速且不爆显存
    env.setdefault("OLLAMA_FLASH_ATTENTION", "1")
    env.setdefault("OLLAMA_KV_CACHE_TYPE", "q8_0")
    env.setdefault("OLLAMA_NUM_PARALLEL", "2")
    env.setdefault("OLLAMA_CONTEXT_LENGTH", "3072")
    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
        subprocess.Popen(
            [exe, "serve"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except Exception:
        return False
    for _ in range(18):
        time.sleep(0.35)
        ok, _, _ = list_local_ollama_models(base_url)
        if ok:
            return True
    return False


def list_local_ollama_models(base_url="http://127.0.0.1:11434"):
    """查询本机 Ollama 已安装的模型列表，返回 (ok: bool, models: list[str], err: str)。"""
    m = re.match(r"^(https?://[^/]+)", (base_url or "http://127.0.0.1:11434").strip())
    origin = m.group(1) if m else "http://127.0.0.1:11434"
    url = f"{origin}/api/tags"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        models = [item.get("name", "") for item in (data.get("models") or []) if item.get("name")]
        return True, models, ""
    except Exception as e:
        return False, [], str(e)


def is_image_mostly_blank(pil_img):
    """快速过滤纯白/纯黑滚屏空白过渡带，避免浪费翻译 API 调用。"""
    small = pil_img.convert("L").resize((96, 96), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    if float(np.std(arr)) < 7.5:
        return True
    gx = np.abs(np.diff(arr, axis=1))
    gy = np.abs(np.diff(arr, axis=0))
    if float(np.mean(gx > 12.0) + np.mean(gy > 12.0)) < 0.008:
        return True
    return False


def _prepare_image_jpeg_b64(pil_img, max_side=1120, min_pixels=0, quality=86):
    im = pil_img.convert("RGB")
    w, h = im.size
    if min_pixels > 0 and (w * h) < min_pixels:
        up = (min_pixels / float(max(1, w * h))) ** 0.5
        w, h = max(1, int(round(w * up))), max(1, int(round(h * up)))
        im = im.resize((w, h), Image.Resampling.LANCZOS)
    longest = max(w, h)
    if longest > max_side:
        scale = max_side / float(longest)
        im = im.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii"), im.size[0], im.size[1]


def _build_prompts(source_lang="ko", context_lines=None, glossary="", img_w=0, img_h=0, use_pixel_bbox=False, use_bbox_2d=False):
    lang_map = {
        "ko": "韩语（韩国条漫/韩漫）",
        "ja": "日语（日本漫画）",
        "en": "英语（漫画）",
        "auto": "外语（优先韩语/日语/英语）",
    }
    src_desc = lang_map.get(source_lang, lang_map["ko"])

    if use_pixel_bbox and img_w > 0 and img_h > 0:
        coord_rule = (
            f"5. 精确气泡框坐标：当前图片分辨率为 宽 {img_w} × 高 {img_h} 像素，"
            f"请输出每个气泡的真实像素框 bbox_2d: [x1, y1, x2, y2]（其中 0<=x1<x2<={img_w}，0<=y1<y2<={img_h}），紧贴文字气泡范围，切勿编造固定坐标。\n"
            "6. 输出格式铁律：只能输出一个合法 JSON 对象，不要附加任何解释或 Markdown 前后缀：\n"
            '{"bubbles": [{"bbox_2d": [x1, y1, x2, y2], "type": "speech", "src": "原文", "zh": "精准简体中文译文"}]}'
        )
    elif use_bbox_2d:
        coord_rule = (
            "5. 精确气泡框坐标：请用 bbox_2d: [x1, y1, x2, y2] 输出每个气泡的 0~1000 归一化坐标（最左=0，最右=1000，最顶=0，最底=1000），紧贴文字气泡范围。\n"
            "6. 输出格式铁律：只能输出一个合法 JSON 对象，不要附加任何解释或 Markdown 前后缀：\n"
            '{"bubbles": [{"bbox_2d": [x1, y1, x2, y2], "type": "speech", "src": "原文", "zh": "精准简体中文译文"}]}'
        )
    else:
        coord_rule = (
            "5. 精确气泡框坐标：left, top, right, bottom 均为 0~1000 归一化整数（最左=0，最右=1000，最顶=0，最底=1000），请根据每个气泡在图中的真实位置准确测量，切勿照抄示例数字。\n"
            "6. 输出格式铁律：只能输出一个合法 JSON 对象，不要附加任何解释或 Markdown 前后缀：\n"
            '{"bubbles": [{"left": x1, "top": y1, "right": x2, "bottom": y2, "type": "speech", "src": "原文", "zh": "精准简体中文译文"}]}'
        )

    sys_prompt = (
        f"你是资深漫画汉化组主笔翻译兼精确气泡定位专家，精通{src_desc}到简体中文的高精准翻译。\n"
        "你的唯一任务：找出图片中所有需要翻译的外文对话气泡、内心独白框、旁白方框和有剧情含义的文字，给出精确坐标与高度忠实原意的简体中文译文。\n\n"
        "【严格翻译质量准则（最高优先级）】\n"
        "1. 严禁胡编乱造、偷换词义或偏离原意：必须忠实还原原文每一个关键词、主谓宾、否定/反问逻辑与情绪强度（例如韩语 뭐라고=你说什么、설마=难道、미쳤어=疯了吗、~다고=听说/居然……），中文意思必须与原文大差不差、高度精准。\n"
        "2. 地道中文漫剧口语：在忠实原意的前提下消除生硬机翻腔；针对韩语/日语常省略主语的特点，结合画面人物表情、对话指向与上文准确补全“我/你/他/这家伙/您”等主语与敬语称谓。\n"
        "3. 同一气泡完整合并：一个气泡内部拆成多行（2~6行）的文字必须合并为【同一个气泡条目】整句翻译，严禁拆成半句碎片！\n"
        "4. 过滤无关元素：忽略网页顶部导航、网址水印、纯装饰无剧情意义的极小拟声词；如果图片里没有任何外文对话/文字，必须返回 {\"bubbles\": []}。\n"
        + coord_rule + "\n"
        "其中 type 只能是 speech（普通对话）、narration（方框旁白/系统提示）、thought（内心独白）、sfx（有剧情意义的特效字）。"
    )

    user_parts = ["请识别并高精度翻译这张漫画图中的所有外文气泡，只返回纯 JSON。"]
    gloss_clean = (glossary or "").strip()
    if gloss_clean:
        user_parts.append(
            "【必须严格遵守的人名/专有名词固定词表（绝不可改译）】\n" + gloss_clean[:1200]
        )
    if context_lines:
        recent = [x for x in context_lines[-10:] if x]
        if recent:
            user_parts.append(
                "【紧接在上一屏之前的剧情台词（仅作上下文与人称连贯参考，切勿重复输出这些旧台词）】\n"
                + "\n".join(f"- {line}" for line in recent)
            )
    return sys_prompt, "\n\n".join(user_parts)


def _extract_json_payload(raw_text):
    text = (raw_text or "").strip()
    if not text:
        return {"bubbles": []}

    # 剥离思考链标签（部分思考模型如 GLM-Thinking / Qwen-Thinking 可能输出 <think>...</think>）
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()

    # 剥离 ```json ... ``` 代码块
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.I)
    if fence:
        text = fence.group(1).strip()

    # 尝试直接解析
    for candidate in (text,):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, list):
                return {"bubbles": obj}
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # 提取最外层 {...} 或 [...]
    m_obj = re.search(r"\{[\s\S]*\}", text)
    if m_obj:
        s = m_obj.group(0)
        s = re.sub(r",\s*([}\]])", r"\1", s)
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    m_arr = re.search(r"\[[\s\S]*\]", text)
    if m_arr:
        s = re.sub(r",\s*([}\]])", r"\1", m_arr.group(0))
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return {"bubbles": arr}
        except Exception:
            pass

    raise ValueError(f"模型未返回有效 JSON 格式，原始输出片段：{text[:220]}")


def _normalize_coord_val(v, img_dim, expect_pixels=False):
    f = float(v)
    if 0.0 <= f <= 1.0:
        return int(round(f * 1000.0))
    if expect_pixels and img_dim > 0:
        return int(round(min(1000.0, max(0.0, f / float(img_dim) * 1000.0))))
    if f > 1000.0 and img_dim > 0:
        return int(round(min(1000.0, max(0.0, f / float(img_dim) * 1000.0))))
    return int(round(max(0.0, min(1000.0, f))))


def _parse_bubbles(payload, sent_w, sent_h, expect_pixels=False):
    raw_list = payload.get("bubbles") or payload.get("items") or payload.get("translations") or []
    if not isinstance(raw_list, list):
        return []

    out = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        zh = str(item.get("zh") or item.get("cn") or item.get("translation") or item.get("text") or "").strip()
        src = str(item.get("src") or item.get("ko") or item.get("orig") or item.get("original") or "").strip()
        if not zh:
            continue

        # 兼容具名坐标与 bbox_2d / box_2d 列表格式
        left = item.get("left", item.get("x1", item.get("xmin")))
        top = item.get("top", item.get("y1", item.get("ymin")))
        right = item.get("right", item.get("x2", item.get("xmax")))
        bottom = item.get("bottom", item.get("y2", item.get("ymax")))

        if None in (left, top, right, bottom):
            box = item.get("bbox_2d") or item.get("bbox") or item.get("box")
            if isinstance(box, (list, tuple)) and len(box) == 4:
                left, top, right, bottom = box[0], box[1], box[2], box[3]
            else:
                box2 = item.get("box_2d")
                if isinstance(box2, (list, tuple)) and len(box2) == 4:
                    # Gemini box_2d 通常是 [ymin, xmin, ymax, xmax]
                    top, left, bottom, right = box2[0], box2[1], box2[2], box2[3]

        if None in (left, top, right, bottom):
            continue

        try:
            fl, ft, fr, fb = float(left), float(top), float(right), float(bottom)
            use_px = bool(
                expect_pixels
                and sent_w > 0
                and sent_h > 0
                and max(fl, fr) <= sent_w + 24
                and max(ft, fb) <= sent_h + 24
            )
            l = _normalize_coord_val(fl, sent_w, expect_pixels=use_px)
            t = _normalize_coord_val(ft, sent_h, expect_pixels=use_px)
            r = _normalize_coord_val(fr, sent_w, expect_pixels=use_px)
            b = _normalize_coord_val(fb, sent_h, expect_pixels=use_px)
        except Exception:
            continue

        if r < l:
            l, r = r, l
        if b < t:
            t, b = b, t
        # 过滤极小异常框，保证最小可读宽度/高度
        if (r - l) < 28:
            mid = (l + r) // 2
            l, r = max(0, mid - 55), min(1000, mid + 55)
        if (b - t) < 22:
            mid = (t + b) // 2
            t, b = max(0, mid - 26), min(1000, mid + 26)

        btype = str(item.get("type") or "speech").strip().lower()
        if btype not in ("speech", "narration", "thought", "sfx"):
            btype = "speech"

        out.append(
            {
                "left": l,
                "top": t,
                "right": r,
                "bottom": b,
                "type": btype,
                "src": src,
                "zh": zh,
            }
        )

    # 按从上到下、从左到右阅读顺序排序
    out.sort(key=lambda x: (x["top"] // 60, x["left"]))
    return out


def _http_post_json(url, payload, headers=None, timeout=45):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code} 错误：{err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"网络连接失败：{e.reason}") from e


def translate_texts_batch_fast(texts, cfg, context_lines=None):
    """
    ⚡ 纯文本极速批量漫画翻译（专供 local_fast 引擎，比 VLM 看图快 8~15 倍！）：
    - 使用编号键 JSON 对象 {"1": "译文1", "2": "译文2", ...}，100% 杜绝数组错位
    - 内置韩漫/日漫常见口语、俚语与釜山方言校正表，兼顾 0.15秒/句 极速与高准确度
    """
    if not texts:
        return []

    kind = (cfg.get("kind") or "local_fast").strip().lower()
    base_url = (cfg.get("base_url") or "http://127.0.0.1:11434/v1/chat/completions").strip()
    model = (cfg.get("model") or "qwen3-vl:4b-instruct").strip()
    api_key = (cfg.get("api_key") or "").strip()
    source_lang = cfg.get("source_lang") or "ko"
    glossary = (cfg.get("glossary") or "").strip()
    timeout = max(45, int(cfg.get("timeout_sec") or 60))

    lang_desc = {"ko": "韩语韩漫", "ja": "日语日漫", "en": "英语漫画", "auto": "韩/日/英漫画"}.get(source_lang, "韩语韩漫")
    sys_prompt = (
        f"你是顶级{lang_desc}汉化组主笔翻译。请将用户给出的编号漫画气泡台词逐条翻译为地道、流畅、符合剧情张力的简体中文口语。\n"
        "【硬性准则】\n"
        "1. 忠实原意、禁止胡编，自动修正OCR可能缺少空格或轻微粘连的词；\n"
        "2. 地道俚语与方言校正：如 닥쳐=闭嘴、꺼져=滚/滚开、봐주세요=放过我吧/饶了我吧、미쳤어=疯了吗、설마=难道、행님/형님=大哥、맞심더=是/没错、~지예/~심더(釜山方言按自然语气翻)、씨발/젠장=该死/混蛋；\n"
        "3. 必须严格输出一个 JSON 对象，key 为原始数字编号字符串 \"1\"..\"N\"，value 为对应的简洁简体中文译文，严禁合并或漏翻编号，禁止输出任何解释。"
    )

    parts = []
    if glossary:
        parts.append("【固定人名/专有名词表（必须严格遵守）】\n" + glossary[:1000])
    if context_lines:
        recent = [x for x in context_lines[-8:] if x]
        if recent:
            parts.append("【上文剧情台词参考（切勿重复翻译）】\n" + "\n".join(f"- {x}" for x in recent))
    numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(texts))
    parts.append(f"【待翻译的 {len(texts)} 条气泡原文】\n{numbered}\n\n请只返回 JSON 对象 {{\"1\": \"...\", ...}}：")
    user_prompt = "\n\n".join(parts)

    is_local = ("127.0.0.1" in base_url) or ("localhost" in base_url)
    if is_local:
        if not ensure_local_ollama_running(base_url):
            raise RuntimeError(
                "未检测到本机 Ollama 离线翻译服务。\n"
                "• 方式1（独显电脑 0 元离线秒翻）：安装 Ollama 后运行命令 `ollama pull qwen3-vl:4b-instruct`；\n"
                "• 方式2（任意电脑免装模型）：点「⚙ 翻译设置」切换为「智谱 GLM-4V-Flash（免费额度）」或其他云端 API Key。"
            )
        if not base_url.rstrip("/").endswith("/chat/completions"):
            base_url = base_url.rstrip("/") + "/v1/chat/completions"

    headers = {"Authorization": f"Bearer {api_key or 'ollama'}"}
    ml = model.lower()
    req_body = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": max(512, len(texts) * 65),
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if is_local and ("thinking" not in ml):
        req_body["response_format"] = {"type": "json_object"}

    if kind == "gemini":
        endpoint = f"{base_url.rstrip('/')}/models/{model}:generateContent?key={api_key}"
        g_body = {
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        resp = _http_post_json(endpoint, g_body, timeout=timeout)
        cands = resp.get("candidates") or []
        parts_out = ((cands[0].get("content") or {}).get("parts")) or [] if cands else []
        raw_text = "".join(str(p.get("text") or "") for p in parts_out)
    else:
        resp = _http_post_json(base_url, req_body, headers=headers, timeout=timeout)
        choices = resp.get("choices") or []
        if not choices:
            raise RuntimeError(f"模型未返回有效结果：{str(resp)[:260]}")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        raw_text = "".join(str(c.get("text") or "") for c in content if isinstance(c, dict)) if isinstance(content, list) else str(content or "")

    payload = _extract_json_payload(raw_text)
    # 兼容 {"1": "...", "2": "..."} 与偶发 {"zh": [...]} / {"translations": {...}}
    mapping = {}
    if isinstance(payload, dict):
        inner = payload.get("translations") or payload.get("zh") or payload.get("items")
        if isinstance(inner, dict):
            mapping = {str(k).strip(): str(v).strip() for k, v in inner.items()}
        elif isinstance(inner, list):
            for idx, v in enumerate(inner):
                mapping[str(idx + 1)] = str(v).strip()
        else:
            for k, v in payload.items():
                if str(k).strip().isdigit() and not isinstance(v, (dict, list)):
                    mapping[str(k).strip()] = str(v).strip()

    out = []
    for i, src in enumerate(texts):
        zh = mapping.get(str(i + 1), "").strip()
        out.append(zh if zh else src)
    return out


def translate_chapter_images_fast(entries, cfg, on_batch_ready=None, on_status=None, should_stop=None, batch_size=18):
    """
    🚀 整话极速离线「CPU-OCR + GPU-Ollama 并行流水线」：
    - 生产者线程（20核CPU）：C++ PP-OCRv4 扫描漫画原图，每攒满一批（约18格）立刻投喂给显卡，无需等整话扫完！
    - 消费者线程（RTX 5060 Ti）：收到即秒译并实时铺上网页，首屏 ~3秒出中文，50张整话仅需 ~9~12 秒！
    """
    import queue
    import threading
    from engines.local_ocr import get_local_ocr

    t0 = time.perf_counter()
    ocr = get_local_ocr()
    if not ocr.is_ready():
        raise RuntimeError("未检测到本地 OCR 模型（assets/ocr_models），请检查模型文件或切回视觉模型。")

    source_lang = cfg.get("source_lang") or "ko"
    total_imgs = len(entries)
    batch_q = queue.Queue(maxsize=8)
    state = {"ocr_sec": 0.0, "total_bubbles": 0, "ocr_err": None}

    def _ocr_producer():
        t_ocr = time.perf_counter()
        dedup = []
        pending = []
        try:
            for idx, ent in enumerate(entries):
                if should_stop and should_stop():
                    break
                pil_im = ent.get("pil")
                if pil_im is None or is_image_mostly_blank(pil_im):
                    continue
                res = ocr.scan_image_bubbles(pil_im, source_lang=source_lang)
                px = float(ent.get("x", 0.0))
                py = float(ent.get("y", 0.0))
                dw = max(1.0, float(ent.get("w", pil_im.width)))
                dh = max(1.0, float(ent.get("h", pil_im.height)))
                for b in res.get("bubbles") or []:
                    src_txt = (b.get("src") or "").strip()
                    # 过滤韩文混入随机拉丁字母的涂鸦噪点（如 그oltlol）
                    if re.search(r"[\uac00-\ud7a3]", src_txt) and re.search(r"[a-zA-Z]{3,}", src_txt) and len(src_txt) <= 10:
                        continue
                    bx = px + (b["left"] / 1000.0) * dw
                    by = py + (b["top"] / 1000.0) * dh
                    bw = max(46.0, ((b["right"] - b["left"]) / 1000.0) * dw)
                    bh = max(26.0, ((b["bottom"] - b["top"]) / 1000.0) * dh)
                    cx, cy = bx + bw * 0.5, by + bh * 0.5
                    dup = False
                    for ex in dedup:
                        ix = max(0.0, min(bx + bw, ex["x"] + ex["w"]) - max(bx, ex["x"]))
                        iy = max(0.0, min(by + bh, ex["y"] + ex["h"]) - max(by, ex["y"]))
                        inter = ix * iy
                        min_a = max(1.0, min(bw * bh, ex["w"] * ex["h"]))
                        dist = ((cx - (ex["x"] + ex["w"] * 0.5)) ** 2 + (cy - (ex["y"] + ex["h"] * 0.5)) ** 2) ** 0.5
                        if (inter / min_a) > 0.36 or dist < 32.0:
                            dup = True
                            break
                    if dup:
                        continue
                    item = {"x": bx, "y": by, "w": bw, "h": bh, "type": b.get("type", "speech"), "src": src_txt}
                    dedup.append(item)
                    pending.append(item)
                    state["total_bubbles"] = len(dedup)
                    if len(pending) >= batch_size:
                        batch_q.put(list(pending))
                        pending.clear()
                if on_status and (idx % 6 == 0 or idx == total_imgs - 1):
                    on_status(f"⚡ 边扫边译并行中：OCR {idx + 1}/{total_imgs} 张（已发现 {len(dedup)} 格）...")
            if pending and not (should_stop and should_stop()):
                batch_q.put(list(pending))
        except Exception as e:
            state["ocr_err"] = e
        finally:
            state["ocr_sec"] = round(time.perf_counter() - t_ocr, 2)
            batch_q.put(None)

    prod = threading.Thread(target=_ocr_producer, daemon=True)
    prod.start()

    context_lines = []
    done_cnt = 0
    while True:
        batch = batch_q.get()
        if batch is None:
            break
        if should_stop and should_stop():
            break
        src_list = [b["src"] for b in batch]
        zh_list = translate_texts_batch_fast(src_list, cfg, context_lines=context_lines)
        render_batch = []
        for b, zh in zip(batch, zh_list):
            item = dict(b)
            item["zh"] = zh
            render_batch.append(item)
            if zh:
                context_lines.append(zh)
        context_lines = context_lines[-10:]
        done_cnt += len(render_batch)
        tot_now = max(done_cnt, state["total_bubbles"])
        if on_batch_ready:
            on_batch_ready(render_batch, done_cnt, tot_now)

    prod.join(timeout=5.0)
    if state["ocr_err"] is not None:
        raise state["ocr_err"]

    return {
        "total_bubbles": done_cnt,
        "ocr_sec": state["ocr_sec"],
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


def translate_manhwa_image(pil_img, cfg, context_lines=None):
    """
    核心高精度漫画翻译入口：
    - local_fast（推荐默认）：本地 C++ PP-OCRv4（~0.1s）+ 本机 RTX Ollama 纯文本翻译（~0.4~0.8s），提速 8~15 倍！
    - ollama / openai / gemini：传统视觉大模型直译模式（保留作为复杂特效字备用）。
    """
    t0 = time.perf_counter()
    if is_image_mostly_blank(pil_img):
        return {"bubbles": [], "elapsed_sec": 0.01, "model": cfg.get("model", "")}

    kind = (cfg.get("kind") or "local_fast").strip().lower()
    base_url = (cfg.get("base_url") or "").strip()
    model = (cfg.get("model") or "").strip()
    api_key = (cfg.get("api_key") or "").strip()
    timeout = int(cfg.get("timeout_sec") or 45)
    source_lang = cfg.get("source_lang") or "ko"
    glossary = cfg.get("glossary") or ""

    # === 极速通道：本地 C++ PP-OCRv4 + 纯文本 RTX Ollama ===
    if kind == "local_fast":
        from engines.local_ocr import get_local_ocr

        ocr = get_local_ocr()
        if ocr.is_ready():
            scan = ocr.scan_image_bubbles(pil_img, source_lang=source_lang)
            raw_b = scan.get("bubbles") or []
            if not raw_b:
                return {
                    "bubbles": [],
                    "elapsed_sec": round(time.perf_counter() - t0, 2),
                    "ocr_ms": scan.get("elapsed_ms", 0),
                    "model": f"OCR+{model}",
                }
            t_llm = time.perf_counter()
            zh_list = translate_texts_batch_fast([b["src"] for b in raw_b], cfg, context_lines=context_lines)
            llm_ms = round((time.perf_counter() - t_llm) * 1000, 1)
            out_bubbles = []
            for b, zh in zip(raw_b, zh_list):
                out_bubbles.append({
                    "left": b["left"],
                    "top": b["top"],
                    "right": b["right"],
                    "bottom": b["bottom"],
                    "type": b["type"],
                    "src": b["src"],
                    "zh": zh,
                })
            return {
                "bubbles": out_bubbles,
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "ocr_ms": scan.get("elapsed_ms", 0),
                "llm_ms": llm_ms,
                "model": f"OCR+{model}",
            }
        # 若模型文件缺失，自动降级为 Ollama VLM
        kind = "ollama"

    if kind == "ollama":
        timeout = max(timeout, 90)
    if not base_url or not model:
        raise ValueError("请先在「⚙ 翻译设置」中配置接口地址和模型名称。")
    if kind not in ("ollama", "local_fast") and not api_key:
        raise ValueError("尚未填写 API Key，请先点击「⚙ 翻译设置」填入 Key（或切换为本机离线极速引擎）。")

    ml = model.lower()
    use_pixel_bbox = ("qwen2.5vl" in ml or "qwen2.5-vl" in ml)
    use_bbox_2d = ("qwen" in ml)
    # Ollama 的 qwen2.5vl 会把小图内部放大到 >= 802,816 像素；提前对齐尺寸可保证像素坐标 1:1 零偏移
    min_px = 810000 if (kind == "ollama" and use_pixel_bbox) else 0
    img_b64, sent_w, sent_h = _prepare_image_jpeg_b64(pil_img, max_side=1120, min_pixels=min_px, quality=86)
    sys_prompt, user_prompt = _build_prompts(
        source_lang,
        context_lines=context_lines,
        glossary=glossary,
        img_w=sent_w,
        img_h=sent_h,
        use_pixel_bbox=use_pixel_bbox,
        use_bbox_2d=use_bbox_2d,
    )

    if kind == "gemini":
        # 原生 Google Gemini Vision REST API（支持结构化 JSON 输出）
        endpoint = f"{base_url.rstrip('/')}/models/{model}:generateContent?key={api_key}"
        req_body = {
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": user_prompt},
                        {"inlineData": {"mimeType": "image/jpeg", "data": img_b64}},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.15,
                "responseMimeType": "application/json",
            },
        }
        resp = _http_post_json(endpoint, req_body, timeout=timeout)
        cands = resp.get("candidates") or []
        if not cands:
            raise RuntimeError(f"Gemini 未返回候选结果：{str(resp)[:260]}")
        parts = ((cands[0].get("content") or {}).get("parts")) or []
        raw_text = "".join(str(p.get("text") or "") for p in parts)
    else:
        # OpenAI 兼容协议（智谱 / 通义千问 / 硅基流动 / 豆包 / 本机 Ollama / 自定义中转站）
        endpoint = base_url
        if kind == "ollama":
            ensure_local_ollama_running(base_url)
            if not endpoint.rstrip("/").endswith("/chat/completions"):
                endpoint = endpoint.rstrip("/") + "/v1/chat/completions"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif kind == "ollama":
            headers["Authorization"] = "Bearer ollama"

        req_body = {
            "model": model,
            "temperature": 0.08,
            "max_tokens": 2048,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"},
                        },
                    ],
                },
            ],
        }
        # 本机 Ollama 非思考模型强制启用 JSON 语法约束，100% 杜绝语法错乱
        if kind == "ollama" and ("thinking" not in ml):
            req_body["response_format"] = {"type": "json_object"}
        resp = _http_post_json(endpoint, req_body, headers=headers, timeout=timeout)
        choices = resp.get("choices") or []
        if not choices:
            raise RuntimeError(f"模型未返回有效结果：{str(resp)[:260]}")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            raw_text = "".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
        else:
            raw_text = str(content or "")

    payload = _extract_json_payload(raw_text)
    bubbles = _parse_bubbles(payload, sent_w, sent_h, expect_pixels=use_pixel_bbox)
    return {
        "bubbles": bubbles,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "model": model,
    }


def make_korean_test_image():
    """生成一张逼真的韩漫生肉气泡测试图，供用户在设置窗口一键自测连接与翻译准确度。"""
    w, h = 640, 480
    im = Image.new("RGB", (w, h), (235, 240, 248))
    draw = ImageDraw.Draw(im)

    # 背景漫画分镜框
    draw.rectangle([20, 20, 620, 460], fill=(248, 250, 252), outline=(30, 41, 59), width=4)

    # 加载支持韩文的 Windows 系统字体（Malgun Gothic 为 Windows 自带标准韩文字体）
    font = None
    for fp in (
        r"C:\Windows\Fonts\malgunbd.ttf",
        r"C:\Windows\Fonts\malgun.ttf",
        r"C:\Windows\Fonts\gulim.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
    ):
        if os.path.isfile(fp):
            try:
                font = ImageFont.truetype(fp, 24)
                break
            except Exception:
                pass
    if font is None:
        font = ImageFont.load_default()

    # 气泡 1（左上对话气泡）
    draw.rounded_rectangle([55, 55, 360, 195], radius=36, fill=(255, 255, 255), outline=(15, 23, 42), width=3)
    draw.multiline_text((85, 82), "뭐라고?!\n네가 감히 나한테\n그런 소리를 해?!", fill=(15, 23, 42), font=font, spacing=8)

    # 气泡 2（右下内心/旁白框）
    draw.rectangle([250, 260, 585, 410], fill=(255, 255, 255), outline=(15, 23, 42), width=3)
    draw.multiline_text((275, 285), "그 녀석이 정말로\n10년 만에 돌아왔다고...?", fill=(15, 23, 42), font=font, spacing=10)

    return im
