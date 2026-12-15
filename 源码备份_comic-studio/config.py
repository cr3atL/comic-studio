import os
import sys
import json
import tempfile
import zipfile
from pathlib import Path

from diagnostics import LOGGER
from engines.tool_health import DIRECTORIES, TOOL_PATHS, component_states, executable, font_names, managed_path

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
    p = os.path.normpath(os.path.join(BASE_DIR, portable_rel))
    if IS_FROZEN or os.path.exists(p):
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


def _resolve_tool_paths(cfg, saved):
    """Resolve paths on each read, without rewriting a detached custom location."""
    active = {}
    if (Path(BASE_DIR) / ".components").is_dir():
        from engines.tool_packages import active_tools
        active = active_tools(BASE_DIR)
    for key, relative in TOOL_PATHS.items():
        bundled = os.path.normpath(os.path.join(BASE_DIR, relative))
        value = saved.get(key)
        selected = ""
        if isinstance(value, str) and "\x00" not in value:
            value = os.path.expanduser(os.path.expandvars(value.strip().strip('"')))
            if value:
                selected = os.path.abspath(os.path.join(BASE_DIR, value))
        # Older portable copies saved relative LaMa hints automatically. Retain
        # their relocation behaviour. The path picker saves absolute selections.
        if selected and managed_path(selected, BASE_DIR, key):
            # Persisted bundled paths must not shadow a new activation. A path
            # into an unselected component must not reactivate it after rollback.
            selected = ""
        automatic = IS_FROZEN and key in LAMA_FILES and selected and not os.path.isabs(value)
        candidates = [active.get(key), bundled]
        if selected:
            candidates.insert(len(candidates) if automatic else 0, selected)
        if not IS_FROZEN and key not in LAMA_FILES:
            candidates.append(DEFAULT_SETTINGS[key])
        elif not IS_FROZEN and key == "lama_model_path":
            candidates.append(os.path.join(LEGACY_ROOT, "lama-cleaner", "model", "torch",
                                           "hub", "checkpoints", "big-lama.pt"))
        exists = os.path.isdir if key in DIRECTORIES else os.path.isfile
        cfg[key] = str(next((path for path in candidates if path and exists(path)),
                            selected or active.get(key) or bundled))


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
    return _lama_worker_command(cfg)


def _lama_worker_command(cfg):
    worker = cfg.get("lama_worker_exe")
    if worker and os.path.isfile(worker):
        if not executable(Path(worker)):
            return []
        # 标准组件为目录版，单独拷贝 EXE 无法运行。自定义程序可能采用其他打包方式。
        if managed_path(worker, BASE_DIR, "lama_worker_exe"):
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


_session_data_dir = None


def read_user_settings():
    """只读原始配置。不能把读取失败当成首次安装。"""
    try:
        with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
            saved = json.load(f)
    except FileNotFoundError:
        if os.path.lexists(SETTINGS_FILE):
            raise
        return {}
    except ValueError as exc:
        raise ValueError(f"配置文件损坏，请先修复或还原：{SETTINGS_FILE}") from exc
    if not isinstance(saved, dict):
        raise ValueError(f"配置文件格式错误：{SETTINGS_FILE}")
    return saved


def resolve_data_dir(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("设置中的作品库路径无效。")
    path = os.path.expanduser(os.path.expandvars(value.strip()))
    drive, tail = os.path.splitdrive(path)
    share_root = drive.startswith(("//", "\\\\")) and not tail
    if os.name == "nt" and not share_root and bool(drive) != tail.startswith(("/", "\\")):
        raise ValueError("作品库路径缺少盘符或根目录。")
    return os.path.abspath(os.path.join(BASE_DIR, path))


def pin_data_dir(path):
    """大厅、工作区和后台任务共用启动时确认的目录，切换在下次启动生效。"""
    global _session_data_dir
    if not (Path(path) / "projects").is_dir():
        raise FileNotFoundError(f"作品库已断开或缺少 projects 目录：{path}")
    _session_data_dir = str(path)


def ensure_projects_root(data_dir):
    projects = Path(data_dir) / "projects"
    if _session_data_dir is None:
        # 允许独立创建大厅的工具初始化子目录，不能连同失联的父目录一起创建。
        projects.mkdir(exist_ok=True)
    elif Path(data_dir) != Path(_session_data_dir) or not projects.is_dir():
        raise FileNotFoundError(f"当前作品库不可用：{data_dir}")
    return str(projects)


def load_settings():
    saved = read_user_settings()
    cfg = {**DEFAULT_SETTINGS, **saved}
    cfg["data_dir"] = _session_data_dir or resolve_data_dir(cfg["data_dir"])
    if _session_data_dir is not None:
        ensure_projects_root(cfg["data_dir"])

    for key, default in DEFAULT_SETTINGS.items():
        if key != "data_dir" and isinstance(default, str) and not isinstance(cfg[key], str):
            cfg[key] = default
    _resolve_tool_paths(cfg, saved)
    if IS_FROZEN:
        saved_jy = (cfg.get("jianying_drafts_dir") or "").strip()
        if not saved_jy or not os.path.isdir(saved_jy):
            cfg["jianying_drafts_dir"] = detect_jianying_drafts_dir()

    return cfg


def save_settings(new_cfg):
    # 仅合并显式变更，尤其不能用试启动的临时路径覆盖原配置。
    if _session_data_dir is not None:
        ensure_projects_root(_session_data_dir)
    cfg = read_user_settings()
    for k in DEFAULT_SETTINGS:
        if k in new_cfg and new_cfg[k] is not None:
            if k == "data_dir":
                requested = Path(resolve_data_dir(new_cfg[k]))
                if _session_data_dir is not None:
                    if requested == Path(_session_data_dir):
                        continue
                    raise ValueError("请在大厅中选择下次启动的作品库。")
                if not requested.is_dir():
                    raise FileNotFoundError("指定的作品库不可用。")
                cfg.pop("data_dir_choice", None)
            cfg[k] = new_cfg[k]
    write_json_atomic(SETTINGS_FILE, cfg)
    return load_settings()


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
    fonts = font_names(cfg["fonts_dir"])
    ocr_dir = Path(ASSETS_DIR) / "ocr_models"
    if not ocr_dir.is_dir():
        ocr_dir = Path(BASE_DIR) / "assets" / "ocr_models"
    states = component_states(cfg, BASE_DIR, ocr_dir, fonts,
                              worker_ready=bool(_lama_worker_command(cfg)),
                              model_ready=_valid_lama_model(cfg["lama_model_path"]))
    return {
        **{name + "_ready": state.ready for name, state in states.items()},
        "lama_ready": states["lama_model"].ready and states["lama_worker"].ready,
        "components": states,
        "ocr_dir": str(ocr_dir),
        "fonts": fonts,
        "jianying_dir_exists": os.path.isdir(cfg["jianying_drafts_dir"]),
        "settings": cfg,
    }
