import os
import sys
import json
import tempfile
import zipfile
from pathlib import Path

from diagnostics import LOGGER

IS_FROZEN = getattr(sys, "frozen", False)
BASE_DIR = os.path.dirname(sys.executable) if IS_FROZEN else os.path.dirname(os.path.abspath(__file__))
SOURCE_PARENT = os.path.dirname(BASE_DIR)
if not IS_FROZEN and (
    os.path.isdir(os.path.join(SOURCE_PARENT, "_internal"))
    or os.path.isfile(os.path.join(SOURCE_PARENT, "assets", "jianying_templates.json"))
):
    BASE_DIR = SOURCE_PARENT
ASSETS_DIR = (
    os.path.join(BASE_DIR, "assets")
    if os.path.isdir(os.path.join(BASE_DIR, "assets"))
    else os.path.join(getattr(sys, "_MEIPASS", BASE_DIR), "assets")
)

# 便携版优先查找软件同目录下的 tools/，开发模式自动回退到本机 D:\ManHua
LEGACY_ROOT = r"D:\ManHua"
MANHUA_OFFLINE_DIR = os.path.join(LEGACY_ROOT, "ManHua-Offline")


def _pick_path(portable_rel, legacy_path):
    p = os.path.join(BASE_DIR, portable_rel)
    if os.path.exists(p):
        return p
    return legacy_path


REALESRGAN_EXE = _pick_path(
    os.path.join("tools", "realesrgan", "realesrgan-ncnn-vulkan.exe"),
    os.path.join(LEGACY_ROOT, "realesrgan", "realesrgan-ncnn-vulkan.exe"),
)
REALESRGAN_MODELS = _pick_path(
    os.path.join("tools", "realesrgan", "models"),
    os.path.join(LEGACY_ROOT, "realesrgan", "models"),
)
LAMA_FILES = {
    "lama_model_path": os.path.join("tools", "lama_model", "big-lama.pt"),
    "lama_worker_exe": os.path.join("tools", "lama_worker", "lama_worker.exe"),
}
FONTS_DIR = _pick_path(
    os.path.join("tools", "fonts"),
    os.path.join(LEGACY_ROOT, "JyFont"),
)
FFMPEG_EXE = _pick_path(
    os.path.join("tools", "ffmpeg", "ffmpeg.exe"),
    os.path.join(MANHUA_OFFLINE_DIR, "tools", "ffmpeg.exe"),
)
FFPROBE_EXE = _pick_path(
    os.path.join("tools", "ffmpeg", "ffprobe.exe"),
    os.path.join(MANHUA_OFFLINE_DIR, "tools", "ffprobe.exe"),
)
PIPER_EXE = _pick_path(
    os.path.join("tools", "piper", "piper.exe"),
    os.path.join(MANHUA_OFFLINE_DIR, "tools", "piper", "piper.exe"),
)
PIPER_MODEL = _pick_path(
    os.path.join("tools", "piper", "models", "zh_CN-huayan-medium.onnx"),
    os.path.join(MANHUA_OFFLINE_DIR, "models", "zh_CN-huayan-medium.onnx"),
)


def detect_edge_tts_python():
    candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Python\pythoncore-3.15-64\python.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\WindowsApps\python.exe"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return "py"


EDGE_TTS_PYTHON = detect_edge_tts_python()

# 便携版和完整源码仓库的数据保存在同目录 data/，单独运行源码时沿用旧目录。
DEFAULT_DATA_DIR = (os.path.join(BASE_DIR, "data")
                    if IS_FROZEN or BASE_DIR == SOURCE_PARENT or os.path.isdir(os.path.join(BASE_DIR, "_internal"))
                    else r"D:\ComicStudioData")
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")


def detect_jianying_drafts_dir():
    # 1. 优先读取本机剪映的 root_meta_info.json，自动识别任意新电脑用户自定义的草稿目录
    local_root = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        r"JianyingPro\User Data\Projects\com.lveditor.draft",
    )
    rm = os.path.join(local_root, "root_meta_info.json")
    if os.path.isfile(rm):
        try:
            with open(rm, "r", encoding="utf-8", errors="ignore") as f:
                store = json.load(f).get("all_draft_store") or []
            from collections import Counter
            roots = Counter()
            for d in store[:80]:
                rp = d.get("draft_root_path") or os.path.dirname(d.get("draft_fold_path") or "")
                if rp and os.path.isdir(rp):
                    roots[os.path.normpath(rp)] += 1
            if roots:
                return roots.most_common(1)[0][0]
        except (OSError, ValueError):
            LOGGER.warning("Could not read the Jianying draft index", exc_info=True)

    candidates = [
        local_root,
        r"D:\JianyingPro Drafts",
        r"E:\JianyingPro Drafts",
        r"F:\JianyingPro Drafts",
        r"C:\JianyingPro Drafts",
    ]
    for path in candidates:
        if path and os.path.isdir(path):
            return path
    return os.path.join(DEFAULT_DATA_DIR, "JianyingPro_Drafts")


DEFAULT_SETTINGS = {
    "data_dir": DEFAULT_DATA_DIR,
    "jianying_drafts_dir": detect_jianying_drafts_dir(),
    "realesrgan_exe": REALESRGAN_EXE,
    "realesrgan_models": REALESRGAN_MODELS,
    **{key: os.path.join(BASE_DIR, rel) for key, rel in LAMA_FILES.items()},
    "fonts_dir": FONTS_DIR,
    "ffmpeg_exe": FFMPEG_EXE,
    "ffprobe_exe": FFPROBE_EXE,
    "piper_exe": PIPER_EXE,
    "piper_model": PIPER_MODEL,
    "manhua_offline_dir": MANHUA_OFFLINE_DIR,
    "edge_tts_python": EDGE_TTS_PYTHON,
    "port": 8765,
}


def _resolve_lama_paths(cfg):
    # 快捷方式的工作目录可能与程序目录不同。每次重查，允许移动或补装组件。
    for key, relative in LAMA_FILES.items():
        bundled = os.path.join(BASE_DIR, relative)
        saved = cfg.get(key)
        if isinstance(saved, str) and saved.strip():
            saved = os.path.expanduser(os.path.expandvars(saved.strip().strip('"')))
            saved = os.path.abspath(os.path.join(BASE_DIR, saved))
        else:
            saved = ""
        candidates = [bundled, saved] if IS_FROZEN else [saved, bundled]
        if not IS_FROZEN and key == "lama_model_path":
            candidates.append(os.path.join(LEGACY_ROOT, "lama-cleaner", "model", "torch",
                                           "hub", "checkpoints", "big-lama.pt"))
        cfg[key] = next((p for p in candidates if os.path.isfile(p)), saved or bundled)


def _valid_lama_model(path):
    # TorchScript 是 ZIP 容器。仅读目录，避免启动旧 worker 后因模型未解压完整弹出错误窗口。
    if not path or not os.path.isfile(path):
        return False
    try:
        with zipfile.ZipFile(path) as model:
            names = set(model.namelist())
            return any(name.endswith("/constants.pkl") and
                       name.removesuffix("constants.pkl") + "data.pkl" in names for name in names)
    except (OSError, ValueError, zipfile.BadZipFile):
        return False


def lama_command(cfg):
    """仅在模型和启动程序同时存在时提供命令，便携版不依赖开发机的 Python。"""
    if not _valid_lama_model(cfg.get("lama_model_path")):
        return []
    worker = cfg.get("lama_worker_exe")
    if worker and os.path.isfile(worker):
        if os.name == "nt":
            # 文件为空或下载到的是错误页面时，直接启动会弹出阻塞的系统对话框。
            try:
                with open(worker, "rb") as exe:
                    if exe.read(2) != b"MZ":
                        return []
            except OSError:
                return []
        # 标准组件为目录版，单独拷贝 EXE 无法运行。自定义程序可能采用其他打包方式。
        if Path(worker) == Path(BASE_DIR) / LAMA_FILES["lama_worker_exe"]:
            required = ("base_library.zip", "python38.dll", "cv2/cv2.pyd", "torch/lib/torch_cpu.dll")
            if any(not (Path(worker).parent / file).is_file() for file in required):
                return []
        return [worker]
    if not IS_FROZEN:
        cli = os.path.join(os.path.dirname(os.path.abspath(__file__)), "desktop", "run_lama_cli.py")
        python = os.path.join(LEGACY_ROOT, "python-aiearser", "python.exe")
        if os.path.isfile(cli) and os.path.isfile(python):
            return [python, cli]
    return []


def load_settings():
    cfg = dict(DEFAULT_SETTINGS)
    if os.path.isfile(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except (OSError, ValueError):
            LOGGER.warning("Could not read settings; using defaults", exc_info=True)

    _resolve_lama_paths(cfg)
    # 便携版跨设备/换盘符自动自愈：即使连同 settings.json 一起拷贝到另一台电脑，也能自动重新绑定同目录 tools/、data/ 与新电脑剪映目录
    if IS_FROZEN:
        for tool_key in (
            "realesrgan_exe",
            "realesrgan_models",
            "fonts_dir",
            "ffmpeg_exe",
            "ffprobe_exe",
            "piper_exe",
            "piper_model",
        ):
            default_val = DEFAULT_SETTINGS.get(tool_key, "")
            saved_val = cfg.get(tool_key, "")
            if default_val and os.path.exists(default_val):
                cfg[tool_key] = default_val
            elif saved_val and not os.path.exists(saved_val):
                cfg[tool_key] = default_val

        saved_data = (cfg.get("data_dir") or "").strip()
        if (
            not saved_data
            or not os.path.isdir(saved_data)
            or (
                os.path.basename(os.path.normpath(saved_data)).lower() == "data"
                and os.path.normcase(os.path.normpath(saved_data)) != os.path.normcase(os.path.normpath(DEFAULT_DATA_DIR))
            )
        ):
            cfg["data_dir"] = DEFAULT_DATA_DIR

        saved_jy = (cfg.get("jianying_drafts_dir") or "").strip()
        if not saved_jy or not os.path.isdir(saved_jy):
            cfg["jianying_drafts_dir"] = detect_jianying_drafts_dir()

    os.makedirs(cfg["data_dir"], exist_ok=True)
    return cfg


def save_settings(new_cfg):
    cfg = load_settings()
    for k in DEFAULT_SETTINGS:
        if k in new_cfg and new_cfg[k] is not None:
            cfg[k] = new_cfg[k]
    os.makedirs(cfg["data_dir"], exist_ok=True)
    write_json_atomic(SETTINGS_FILE, cfg)
    return cfg


def write_json_atomic(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
        suffix=".tmp", delete=False,
    ) as temp:
        temp_path = Path(temp.name)
        try:
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            temp_path.replace(path)
        finally:
            temp.close()
            temp_path.unlink(missing_ok=True)


def get_tool_status():
    cfg = load_settings()
    fonts = []
    if os.path.isdir(cfg["fonts_dir"]):
        for name in sorted(os.listdir(cfg["fonts_dir"])):
            if name.lower().endswith((".ttf", ".otf")):
                fonts.append(name)
    ocr_det = os.path.join(ASSETS_DIR, "ocr_models", "ch_PP-OCRv4_det_mobile.onnx")
    return {
        "realesrgan_ready": os.path.isfile(cfg["realesrgan_exe"]),
        "lama_ready": bool(lama_command(cfg)),
        "ocr_ready": os.path.isfile(ocr_det),
        "ffmpeg_ready": os.path.isfile(cfg.get("ffmpeg_exe", "")),
        "piper_ready": os.path.isfile(cfg.get("piper_exe", "")) and os.path.isfile(cfg.get("piper_model", "")),
        "fonts_ready": len(fonts) > 0,
        "fonts": fonts,
        "jianying_dir_exists": os.path.isdir(cfg["jianying_drafts_dir"]),
        "settings": cfg,
    }
