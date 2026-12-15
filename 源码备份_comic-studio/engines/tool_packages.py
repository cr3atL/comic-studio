"""Optional offline components. Only files pinned by this build may be activated."""
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import zipfile

from engines.tool_health import COMPONENTS, TOOL_PATHS, read_tool_manifest
from portable_update import UpdateError, preparation_lock, safe_path


GROUPS = tuple(key for key, (_, paths) in COMPONENTS.items() if paths)
PIPER_DLLS = {
    f"tools/piper/{dll}": f"tools/lama_worker/{dll}"
    for dll in ("msvcp140.dll", "VCRUNTIME140.dll", "vcruntime140_1.dll")
}
FFMPEG_NOTICE = (
    "FFmpeg Windows essentials build: https://www.gyan.dev/ffmpeg/builds/\n"
    "FFmpeg source: https://git.ffmpeg.org/ffmpeg.git\n"
    "Build scripts: https://github.com/GyanD/codexffmpeg\n"
    "License: GNU GPL v3 or later (see licenses/PyQt6/ for GPL v3 text).\n"
).encode("ascii")
MAX_BYTES = 3 * 1024**3


def component_files(group, manifest):
    if group not in GROUPS:
        raise ValueError("不支持此组件。")
    prefix = f"tools/{group}/"
    files = {name: sha for name, sha in manifest.items() if name.startswith(prefix)}
    if not files:
        raise ValueError("本版未登记该组件。")
    if group == "piper":
        for target, source in PIPER_DLLS.items():
            if source not in manifest or target in files:
                raise ValueError("Piper 依赖清单无效。")
            files[target] = manifest[source]
    if group == "ffmpeg":
        files[prefix + "SOURCE.txt"] = hashlib.sha256(FFMPEG_NOTICE).hexdigest()
    return files


def component_digest(files):
    digest = hashlib.sha256()
    for name, sha in sorted(files.items()):
        digest.update(f"{sha}  {name}\n".encode("utf-8"))
    return digest.hexdigest()


def active_directories(base):
    """Only markers matching the embedded inventory can select a directory."""
    try:
        store = safe_path(Path(base) / ".components")
        if not store.is_dir():
            return {}
        manifest = read_tool_manifest()
    except (OSError, UpdateError, ValueError, ImportError):
        return {}
    result = {}
    for group in GROUPS:
        try:
            marker = safe_path(store / group / "active")
            if marker.is_file() and marker.stat().st_size == 64:
                digest = component_digest(component_files(group, manifest))
                if marker.read_bytes() == digest.encode("ascii"):
                    result[group] = safe_path(marker.parent / digest[:20])
        except (OSError, UpdateError, ValueError):
            continue
    return result


def active_tools(base):
    active = active_directories(base)
    paths = {}
    for key, name in TOOL_PATHS.items():
        _, group, *parts = name.split("/", 2)
        if group in active:
            try:
                paths[key] = safe_path(active[group].joinpath(*parts))
            except (OSError, UpdateError):
                continue
    return paths


def copy_checked(source, target, name, expected):
    digest = hashlib.sha256()
    total = 0
    while block := source.read(1024 * 1024):
        total += len(block)
        if total > MAX_BYTES:
            raise ValueError("组件超出大小限制。")
        digest.update(block)
        target.write(block)
    if digest.hexdigest() != expected:
        raise ValueError(f"文件与本版清单不一致：{name}")
    return total


def _extract(package, stage, files, progress):
    package = safe_path(package)
    if not package.is_file() or package.stat().st_size > MAX_BYTES:
        raise ValueError("组件包缺失或超出大小限制。")
    with zipfile.ZipFile(package) as archive:
        items = archive.infolist()
        if (len(items) != len(files) or {i.orig_filename for i in items} != files.keys()
                or sum(i.file_size for i in items) > MAX_BYTES):
            raise ValueError("组件包与本版清单不匹配。")
        for index, info in enumerate(items, 1):
            name = info.filename
            if (info.orig_filename != name or info.flag_bits & 1 or info.is_dir()
                    or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                raise ValueError("组件包包含不支持的文件。")
            dest = stage / name.split("/", 2)[2]
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, dest.open("xb") as output:
                copy_checked(source, output, name, files[name])
                output.flush()
                os.fsync(output.fileno())
            if progress:
                progress(index, len(items))


def _check_installed(folder, files):
    expected = {name.split("/", 2)[2]: sha for name, sha in files.items()}
    stack = [folder]
    while stack:
        for path in stack.pop().iterdir():
            safe_path(path)
            if path.is_dir():
                stack.append(path)
                continue
            sha = expected.pop(path.relative_to(folder).as_posix(), None)
            if not sha or not path.is_file() or path.stat().st_nlink != 1:
                raise ValueError("已有组件目录中存在额外文件或链接，已停止启用。")
            with path.open("rb") as fp:
                if hashlib.file_digest(fp, "sha256").hexdigest() != sha:
                    raise ValueError(f"已有组件文件校验失败：{path.name}")
    if expected:
        raise ValueError("已有组件目录不完整，请先移出损坏目录。")


def _group_dir(base, group):
    if group not in GROUPS:
        raise ValueError("不支持此组件。")
    return safe_path(Path(base) / ".components" / group)


def install(base, group, package, *, progress=None):
    """Stage and verify before switching a small local marker. Keep built-ins intact."""
    parent = _group_dir(base, group)
    files = component_files(group, read_tool_manifest())
    digest = component_digest(files)
    with preparation_lock(Path(base)):
        parent.mkdir(exist_ok=True, parents=True)
        marker = safe_path(parent / "active")
        dest = safe_path(parent / digest[:20])
        with tempfile.TemporaryDirectory(dir=parent, prefix=".tmp-") as tmp:
            stage = Path(tmp) / "files"
            _extract(package, stage, files, progress)
            if dest.exists():
                _check_installed(dest, files)
            else:
                stage.rename(dest)
            pending = Path(tmp) / "marker"
            with pending.open("xb") as fp:
                fp.write(digest.encode("ascii"))
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(pending, marker)
    return dest


def rollback(base, group):
    """Revert to the original selection without removing even the optional binaries."""
    parent = _group_dir(base, group)
    with preparation_lock(Path(base)):
        if group not in active_directories(base):
            raise ValueError("此组件未启用独立包。")
        safe_path(parent / "active").unlink()
