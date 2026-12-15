"""Validate declared handoff references without following arbitrary project or ZIP paths."""
from pathlib import Path, PureWindowsPath
import stat
import zipfile

from PIL import Image

from engines.handoff_fields import HandoffError, public_panel, public_project


IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif"}
AUDIO_TYPES = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".opus", ".wma", ".mp4", ".aif", ".aiff"}
_CATEGORIES = {"images": IMAGE_TYPES, "audio": AUDIO_TYPES, "backups": IMAGE_TYPES}
_DOCUMENTS = {"project.json", "分镜图文对照表.html", "完整文案.txt"}
MAX_MANIFEST = 32 * 1024 * 1024


def _relative(raw, category):
    if not isinstance(raw, str):
        raise ValueError("引用不是文件名")
    parts = raw.split("/")
    if (len(parts) != 2 or parts[0] != category or not parts[1] or parts[1].endswith((" ", "."))
            or any(ch in '<>:"\\|?*' or ord(ch) < 32 for ch in raw)
            or PureWindowsPath(parts[1]).is_reserved()
            or PureWindowsPath(parts[1]).suffix.lower() not in _CATEGORIES[category]):
        raise ValueError("媒体路径或格式无效")
    return raw


def archive_members(archive):
    members = set()
    folded = set()
    total = 0
    for item in archive.infolist():
        name = item.filename
        if (item.orig_filename != name or name.casefold() in folded or item.flag_bits & 1
                or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise HandoffError(f"交接包中有重名、加密或不安全的条目 · {name}")
        folded.add(name.casefold())
        kind = stat.S_IFMT(item.external_attr >> 16)
        if item.is_dir() and name[:-1] in _CATEGORIES and kind in (0, stat.S_IFDIR) and not item.file_size:
            continue
        total += item.file_size
        if (kind not in (0, stat.S_IFREG) or item.external_attr & stat.FILE_ATTRIBUTE_DIRECTORY
                or total > 16 * 1024**3 or item.file_size > 4 * 1024**3):
            raise HandoffError(f"交接包文件属性或大小异常 · {name}")
        if name not in _DOCUMENTS:
            category = name.partition("/")[0]
            if category not in _CATEGORIES:
                raise HandoffError(f"交接包包含未允许的文件 · {name}")
            try:
                _relative(name, category)
            except ValueError as exc:
                raise HandoffError(f"交接包媒体路径无效 · {name}") from exc
        members.add(name)
    if "project.json" not in members or not 0 < archive.getinfo("project.json").file_size <= MAX_MANIFEST:
        raise HandoffError("交接包缺少 project.json 或工程清单大小异常。")
    return members


def _source(root, category, relative, absolute):
    if relative not in (None, ""):
        relative = _relative(relative, category)
        if root is not None:
            # A stale absolute path may still point to a different copy after a move.
            path = root / relative
        elif isinstance(absolute, (str, Path)) and Path(absolute).as_posix().endswith("/" + relative):
            path = Path(absolute)
        else:
            raise ValueError(f"无法定位 {relative}，请指定工程目录")
    elif isinstance(absolute, (str, Path)) and Path(absolute).is_absolute():
        path = Path(absolute)
    else:
        raise ValueError("文件引用无效")
    if root is not None:
        if path.parent != root / category:
            raise ValueError("引用超出工程素材目录")
    elif not path.is_absolute() or {"browser_profile", "browser_profiles"} & {p.casefold() for p in path.parts}:
        raise ValueError("素材来源无效")
    _relative(category + "/" + path.name, category)
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("素材引用包含链接")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or not info.st_size:
        raise ValueError("素材为空、存在链接或不是文件")
    return path


def prepare(project, *, project_dir=None, master_audio_path=None, members=None):
    """Return a public document and explicitly referenced media. Collect every broken reference."""
    importing = members is not None
    document = public_project(project, importing)
    root = Path(project_dir).absolute() if project_dir is not None else None
    issues, rows, media = [], [], {}

    def resolve(relative, absolute, category, filename, label, *, required=False):
        if relative in (None, "") and absolute in (None, ""):
            if required:
                issues.append(f"{label} · 缺少文件引用")
            return None
        try:
            if importing:
                target = _relative(relative, category)
                if target not in members:
                    raise FileNotFoundError
                source = target
            else:
                source = _source(root, category, relative, absolute)
                target = f"{category}/{filename}{source.suffix.lower()}"
            media.setdefault(target, (source, label))
            return target
        except (ValueError, OSError) as exc:
            raw = relative or absolute
            name = PureWindowsPath(raw).name if isinstance(raw, (str, Path)) else ""
            reason = "文件缺失" if isinstance(exc, FileNotFoundError) else str(exc)
            issues.append(f"{label} · {reason}" + (f" · {name}" if name else ""))
            return None

    for i, row in enumerate(project["panels"]):
        label = f"分镜 {i + 1}"
        if not isinstance(row, dict):
            issues.append(f"{label} · 分镜记录无效")
            continue
        try:
            panel = public_panel(row)
        except (ValueError, OverflowError) as exc:
            issues.append(f"{label} · 分镜属性无效 · {exc}")
            panel = {}
        for key, category, kind in (("image", "images", "图片"), ("audio", "audio", "配音"),
                                    ("backup", "backups", "原图备份")):
            # Older writers silently nulled broken references while retaining dimensions
            # or voice timing. Intentionally cleared panels reset both dimensions to zero.
            required = ((key == "image" and (panel.get("width") or panel.get("height")))
                        or (key == "audio" and (panel.get("audio_duration", 0) > 0
                                                or panel.get("duration_source") == "voice")))
            panel[key + "_rel"] = resolve(row.get(key + "_rel"), row.get(key + "_path"), category,
                                           f"{i:03d}", f"{label} · {kind}", required=required)
        rows.append(panel)

    master = project.get("master_audio_rel")
    if importing and master in (None, ""):
        # Legacy manifests did not always record the conventional master track.
        legacy = [n for n in members if n.startswith("audio/master_audio.")]
        if len(legacy) > 1:
            issues.append("主音轨 · 存在多个候选文件")
        elif legacy:
            master = legacy[0]
    document["master_audio_rel"] = resolve(master, master_audio_path or project.get("master_audio_path"),
                                            "audio", "master_audio", "主音轨",
                                            required=bool(document["master_audio_name"]))
    if issues:
        raise HandoffError(issues)
    document["panels"] = rows
    return document, media


def validate_media(path, *, preview=False):
    """Check actual image pixels and common audio container headers before accepting a file."""
    if path.suffix.lower() in IMAGE_TYPES:
        if preview:
            from engines.handoff_html import _make_embedded_data_uri
            return _make_embedded_data_uri(path)
        with Image.open(path) as image:
            image.load()
        return ""
    with path.open("rb") as stream:
        data = stream.read(16)
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        declared = int.from_bytes(data[4:8], "little")
        if (declared != 0xffffffff and declared + 8 > path.stat().st_size) or path.stat().st_size <= 44:
            raise ValueError("WAV 音频为空或已截断")
    if len(data) < 12 or not (
            (data[:4] in (b"RIFF", b"RF64", b"RIFX") and data[8:12] == b"WAVE")
            or data.startswith((b"ID3", b"fLaC", b"OggS", b"FORM", b"\x30\x26\xb2\x75"))
            or data[4:8] == b"ftyp" or (data[0] == 255 and data[1] & 0xe0 == 0xe0)):
        raise ValueError("无法识别音频文件")
    return ""
