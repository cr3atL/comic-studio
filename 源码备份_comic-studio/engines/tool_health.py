"""Offline status checks. Never execute a selected program or load a model."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import sys

from portable_update import UpdateError, safe_path


TOOL_PATHS = {
    "ffmpeg_exe": "tools/ffmpeg/ffmpeg.exe",
    "ffprobe_exe": "tools/ffmpeg/ffprobe.exe",
    "realesrgan_exe": "tools/realesrgan/realesrgan-ncnn-vulkan.exe",
    "realesrgan_models": "tools/realesrgan/models",
    "lama_worker_exe": "tools/lama_worker/lama_worker.exe",
    "lama_model_path": "tools/lama_model/big-lama.pt",
    "piper_exe": "tools/piper/piper.exe",
    "piper_model": "tools/piper/models/zh_CN-huayan-medium.onnx",
    "fonts_dir": "tools/fonts",
}
DIRECTORIES = {"realesrgan_models", "fonts_dir"}
COMPONENTS = {
    "ocr": ("OCR 文字识别", ()),
    "ffmpeg": ("FFmpeg 音视频", ("ffmpeg_exe", "ffprobe_exe")),
    "realesrgan": ("Real-ESRGAN 超分", ("realesrgan_exe", "realesrgan_models")),
    "lama_worker": ("LaMa 擦字程序", ("lama_worker_exe",)),
    "lama_model": ("LaMa 擦字模型", ("lama_model_path",)),
    "piper": ("Piper 离线配音", ("piper_exe", "piper_model")),
    "fonts": ("排版字体", ("fonts_dir",)),
}


def _valid_path(name):
    return (isinstance(name, str) and name.startswith("tools/") and len(name.split("/")) >= 3
            and not re.search(r'[\x00-\x1f\\:<>"|?*]', name)
            and all(p and p not in (".", "..") and not p.endswith((" ", "."))
                    and not PureWindowsPath(p).is_reserved() for p in name.split("/")))


def read_tool_manifest(path=None):
    """Read the reviewed list, embedded in the signed program in portable mode."""
    if path is None and getattr(sys, "frozen", False):
        from engines._bundled_tools import MANIFEST_TEXT
        text = MANIFEST_TEXT
    else:
        path = path or Path(__file__).resolve().parents[1] / "portable_tools.sha256"
        text = safe_path(path).read_text(encoding="utf-8-sig")
    return dict(_manifest_entries(text))


@lru_cache(maxsize=1)
def _manifest_entries(text):
    # Resolving an active tool is common in frame-by-frame workflows. Cache
    # parsing by content, while callers receive independent dictionaries.
    files, seen = {}, set()
    for line in text.splitlines():
        sha, _, name = line.partition("  ")
        if not _valid_path(name) or name.casefold() in seen or not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError("工具清单包含无效或重复条目。")
        files[name] = sha
        seen.add(name.casefold())
    if not files:
        raise ValueError("工具清单为空。")
    return tuple(files.items())


def read_ocr_manifest():
    """The OCR pack is separate from tools. Only check its models and dictionaries."""
    if getattr(sys, "frozen", False):
        from engines._bundled_tools import OCR_FILES
        return dict(OCR_FILES)
    from official_assets import MANIFEST, read_manifest
    return {entry["path"]: entry["sha256"] for entry in read_manifest(MANIFEST)["packs"]["ocr"]
            if entry["path"].startswith("assets/ocr_models/") and entry["path"].endswith((".onnx", ".txt"))}


def check_tool_files(root, manifest, *, deep=False, progress=None, cancelled=None, active=None):
    """Check only listed portable files. Custom settings never change the trust root."""
    root = Path(root).absolute()
    result = {}
    for name, expected in manifest.items():
        ocr_member = isinstance(name, str) and re.fullmatch(r"assets/ocr_models/[A-Za-z0-9_-]+\.(onnx|txt)", name)
        if not (ocr_member or _valid_path(name)) or not re.fullmatch("[0-9a-f]{64}", expected):
            raise ValueError("无效的工具清单条目。")
        if cancelled and cancelled():
            raise InterruptedError("已取消校验。")
        _, group, tail = name.split("/", 2)
        path = root / name
        if active and group in active:
            directory = Path(active[group]).absolute()
            if (directory.parent != root / ".components" / group
                    or not re.fullmatch("[0-9a-f]{20}", directory.name)):
                raise ValueError("独立组件目录无效。")
            path = directory / tail
        try:
            path = safe_path(path)
            if not path.is_file():
                status = "missing"
            elif not deep:
                status = "present"
            else:
                with path.open("rb") as fp:
                    actual = hashlib.file_digest(fp, "sha256").hexdigest()
                status = "verified" if actual == expected else "modified"
        except (OSError, UpdateError):
            status = "unreadable"
        result[name] = status
        if progress:
            progress(len(result), len(manifest))
    return result


def _file(path):
    try:
        return path.is_file() and path.stat().st_size > 0
    except (OSError, ValueError):
        return False


def executable(path):
    if not _file(path):
        return False
    if os.name != "nt":
        return True
    try:
        with path.open("rb") as fp:
            return fp.read(2) == b"MZ"
    except OSError:
        return False


def font_names(directory):
    try:
        return sorted(p.name for p in Path(directory).iterdir()
                      if p.suffix.lower() in (".ttf", ".otf") and _file(p))
    except (OSError, ValueError):
        return []


@dataclass(frozen=True)
class ToolState:
    custom: bool
    issues: tuple
    active: bool = False

    @property
    def ready(self):
        return not self.issues


def managed_path(path, base, key):
    path, base = Path(path), Path(base)
    return path == base / TOOL_PATHS[key] or path.is_relative_to(base / ".components")


def component_states(cfg, base, ocr_dir, fonts, *, worker_ready, model_ready):
    """Cheap probes for the actual selected tools, independent of the full manifest."""
    root = Path(base)
    paths = {key: Path(cfg[key]) for key in TOOL_PATHS}
    states = {}
    for group, (_, keys) in COMPONENTS.items():
        issues = []
        custom = any(not managed_path(paths[k], root, k) for k in keys)
        active = any(paths[k].is_relative_to(root / ".components") for k in keys)
        for k in keys:
            if k.endswith("_exe") and k != "lama_worker_exe" and not executable(paths[k]):
                issues.append(f"请检查 {paths[k].name or k} 程序文件")
        if group == "ocr":
            for name in ("ch_PP-OCRv4_det_mobile.onnx", "korean_PP-OCRv4_rec_mobile.onnx"):
                if not _file(Path(ocr_dir) / name):
                    issues.append("缺少 " + name)
        elif group == "fonts" and not fonts:
            issues.append("请选择含 TTF 或 OTF 字体的目录")
        elif group == "lama_worker" and not worker_ready:
            issues.append("请检查擦字程序和配套运行库")
        elif group == "lama_model" and not model_ready:
            issues.append("请选择完整的 big-lama.pt 模型")
        elif group == "realesrgan":
            model = paths["realesrgan_models"] / "realesrgan-x4plus-anime"
            for ext in (".param", ".bin"):
                if not _file(model.with_suffix(ext)):
                    issues.append("缺少 " + model.name + ext)
            exe = paths["realesrgan_exe"]
            if managed_path(exe, root, "realesrgan_exe") and not _file(exe.with_name("vcomp140.dll")):
                issues.append("缺少 vcomp140.dll")
        elif group == "piper":
            model = paths["piper_model"]
            if not _file(model) or not _file(Path(str(model) + ".json")):
                issues.append("请选择配有 .onnx.json 的 ONNX 语音模型")
            exe = paths["piper_exe"]
            if managed_path(exe, root, "piper_exe"):
                for name in ("onnxruntime.dll", "piper_phonemize.dll", "espeak-ng.dll", "espeak-ng-data/phontab"):
                    if not _file(exe.parent / name):
                        issues.append("缺少 " + name)
        states[group] = ToolState(custom, tuple(issues), active)
    return states
