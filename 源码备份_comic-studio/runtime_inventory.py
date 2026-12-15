"""Reviewed Windows runtime and generated license inputs shared by both release modes."""
from contextlib import nullcontext
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import stat

from portable_update import UpdateError, safe_path


RUNTIME_MANIFEST = Path(__file__).with_name("portable_runtime.sha256")
GUIDES = {f"_internal/writing/{n}" for n in ("index.html", "script-sop.md", "editing-handbook.md")}
REQUIRED_RUNTIME = {
    "_internal/python312.dll", "_internal/base_library.zip",
    "_internal/PyQt6/Qt6/bin/QtWebEngineProcess.exe", "_internal/licenses/JY-Draft-Decrypt.txt",
}


def valid_member(name):
    return (all(part and part not in (".", "..") and not part.endswith((" ", "."))
                and not PureWindowsPath(part).is_reserved() for part in name.split("/"))
            and not re.search(r'[\x00-\x1f\\:<>"|?*]', name))


def runtime_files(manifest=None):
    files = {}
    seen = set()
    for line in safe_path(manifest or RUNTIME_MANIFEST).read_text(encoding="utf-8").splitlines():
        sha, _, name = line.partition("  ")
        if (not re.fullmatch("[0-9a-f]{64}", sha) or name.casefold() in seen
                or not name.startswith(("_internal/", "licenses/")) or not valid_member(name)
                or name.casefold().startswith("_internal/writing/")):
            raise ValueError(f"无效或重复的运行库清单项：{name}")
        seen.add(name.casefold())
        files[name] = sha
    missing = REQUIRED_RUNTIME - files.keys()
    if missing:
        raise ValueError("运行库清单缺少必备文件：" + "、".join(sorted(missing)))
    if not any(name.startswith("licenses/") for name in files):
        raise ValueError("运行库清单缺少依赖许可证。")
    return files


def _scan_runtime(root, expected):
    # Do not use a recursive glob. Inspect every entry before descending, including
    # hidden files, inaccessible directories, and reparse points on Windows.
    folders = {prefix.as_posix() for name in expected | GUIDES for prefix in Path(name).parents}
    found = set()

    def visit(directory):
        with os.scandir(directory) as entries:
            for item in entries:
                path = Path(item.path)
                name = path.relative_to(root).as_posix()
                info = item.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError(f"运行库包含链接或目录联接：{name}")
                if stat.S_ISDIR(info.st_mode) and name in folders:
                    visit(path)
                elif stat.S_ISREG(info.st_mode) and name in expected:
                    found.add(name)
                elif stat.S_ISREG(info.st_mode) and name in GUIDES:
                    # A V10 runtime may contain stale copies. Only the signed docs ship.
                    continue
                else:
                    raise ValueError(f"运行库包含未审核的文件或目录：{name}")

    visit(safe_path(root / "_internal"))
    missing = expected - found
    if missing:
        raise ValueError(f"运行库缺少 {len(missing)} 个文件，例如 {min(missing)}")


def copy_reviewed(archive, path, member, expected):
    """Hash the actual bytes being written. None verifies a signed overlay's input only."""
    path = safe_path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"构建输入不是普通文件：{member}")
    sha = hashlib.sha256()
    with path.open("rb") as source, (archive.open(member, "w") if archive is not None else nullcontext()) as dest:
        while chunk := source.read(1024 * 1024):
            sha.update(chunk)
            if dest is not None:
                dest.write(chunk)
    if sha.hexdigest() != expected:
        raise ValueError(f"构建输入 SHA-256 不匹配：{member}")


def add_runtime(archive, root, components, files):
    if not GUIDES <= components:
        raise ValueError("签名包缺少写作指南。")
    expected = {name for name in files if name.startswith("_internal/")}
    unknown = {name for name in components if name.startswith("_internal/")} - expected - GUIDES
    if unknown:
        raise ValueError(f"签名包包含未审核的运行库文件：{min(unknown)}")
    root = Path(root).absolute()
    try:
        _scan_runtime(root, expected)
        for member in sorted(expected):
            copy_reviewed(None if member in components else archive, root / member, member, files[member])
    except UpdateError as exc:
        raise ValueError(f"运行库路径检查失败：{exc}") from exc
