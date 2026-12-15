"""Offline, self-verifying creative workspace backups. No settings or browser state."""
import base64
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import tempfile
import zipfile
import zlib


_ROOTS = ("projects", "deleted_projects", "voices", "剪映草稿", "JianyingPro_Drafts")
_SKIP = {
    "workspace.json", "settings.json", "translator_config.json", "browser_profile",
    "browser_profiles", "cookies", "cache", "logs", "__pycache__", "thumbs.db",
    "credentials", "secrets", "api_keys", "keys", "tokens", "session",
}
_DRAFT_JSON = {"draft_content.json", "draft_meta_info.json", "draft_info.json", "root_meta_info.json"}
_FORMAT = "comicstudio-workspace-v1"
_CHUNK = 1024 * 1024
_MAX_JSON = 64 * _CHUNK


class BackupError(ValueError):
    """A source or archive cannot safely be used."""


@dataclass(frozen=True)
class BackupReport:
    file_count: int
    total_bytes: int
    projects: int
    missing: tuple[str, ...]
    external: tuple[str, ...]


def _skip(name):
    name = name.casefold()
    return (name in _SKIP or name.startswith((".", "workspace.json.", "settings.json.",
                                              "translator_config.json.", "api_key.", "api_keys.",
                                              "secret.", "secrets.", "token.", "tokens.",
                                              "credentials.", "cookies.", "session."))
            or name.endswith((".log", ".tmp", ".key", ".pem", ".pfx", ".p12")))


def _safe_part(name):
    # The archive is portable to Windows even when verified on a different OS.
    return (name and not name.endswith((" ", ".")) and not PureWindowsPath(name).is_reserved()
            and not any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name))


def _check_link(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
        raise BackupError(f"不支持链接或重解析点：{path.name}")
    return info


def _location(value, *, new=False):
    path = Path(value)
    if not os.fspath(value) or not all(_safe_part(p) for p in path.parts if p != path.anchor):
        raise BackupError("请选择有效的文件或目录")
    path = path.absolute()
    for parent in reversed(path.parents):
        _check_link(parent)
    if new:
        if not path.parent.is_dir() or os.path.lexists(path):
            raise BackupError("请选择已有目录下的新名称，不能覆盖已有文件或目录")
    else:
        _check_link(path)
    # Normalize Windows short (8.3) directory aliases before checking overlap.
    return path.parent.resolve(strict=True) / path.name if new else path.resolve(strict=True)


def _snapshot(root, progress):
    """Collect files and empty directories. Fail on incomplete reads or links."""
    files, folders = {}, []

    def visit(entry):
        if progress and (len(files) + len(folders)) % 128 == 0:
            progress("扫描工作区", 0, 0)
        info = _check_link(entry)
        name = entry.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            folders.append(name)
            for child in sorted(entry.iterdir()):
                if not _skip(child.name):
                    visit(child)
        elif stat.S_ISREG(info.st_mode) and entry.parent != root:
            files[name] = (info.st_size, info.st_mtime_ns, info.st_ino)
        else:
            raise BackupError(f"工作区文件类型异常：{name}")

    for folder in _ROOTS:
        try:
            (root / folder).lstat()
        except FileNotFoundError:
            if folder == "projects":
                raise BackupError("作品库已断开或缺少 projects 目录") from None
            continue
        visit(root / folder)
    if not files:
        raise BackupError("此工作区没有可备份的创作文件")
    return files, folders


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise BackupError("备份中的 JSON 字段重名")
    return result


def _load_manifest(archive):
    entries = archive.infolist()
    for item in entries:
        kind = stat.S_IFMT(item.external_attr >> 16)
        if (item.filename != item.orig_filename or kind not in (0, stat.S_IFREG)
                or item.flag_bits & 1 or item.compress_type != zipfile.ZIP_STORED
                or item.compress_size != item.file_size):
            raise BackupError("备份中包含不支持的文件类型")
    index = {entry.filename: entry for entry in entries}
    meta = index.get("manifest.json")
    if not meta or len(entries) != len(index) or meta.file_size > _MAX_JSON:
        raise BackupError("无效或重名的备份清单")
    doc = json.loads(archive.read(meta), object_pairs_hook=_object)
    if not isinstance(doc, dict) or doc.get("format") != _FORMAT:
        raise BackupError("无法识别此备份格式")
    source, files, folders = doc.get("source"), doc.get("files"), doc.get("folders")
    if (not isinstance(source, str) or not PureWindowsPath(source).root
            or not isinstance(files, dict) or not files or len(index) != len(files) + 1
            or not isinstance(folders, list)):
        raise BackupError("备份清单不完整")
    seen, directories = set(), set()
    for name in [*folders, *files]:
        if not isinstance(name, str) or name.casefold() in seen:
            raise BackupError("备份文件或目录重名")
        seen.add(name.casefold())
        parts = name.split("/")
        if (parts[0] not in _ROOTS or any(not _safe_part(p) or _skip(p) for p in parts)
                or (len(parts) > 1 and name.rpartition("/")[0] not in directories)):
            raise BackupError(f"不允许的备份路径：{name}")
        if name not in files:
            directories.add(name)
            continue
        item, record = index.get("data/" + name), files[name]
        if (not item or len(parts) < 2 or not isinstance(record, list) or len(record) != 3
                or type(record[0]) is not int or record[0] != item.file_size
                or not isinstance(record[1], str) or len(record[1]) != 64
                or type(record[2]) is not int):
            raise BackupError(f"文件与备份清单不一致：{name}")
    if "projects" not in directories:
        raise BackupError("备份缺少 projects 目录")
    return source, files, folders


def _transfer(src, dst, done, total, label, progress):
    digest = hashlib.sha256()
    while chunk := src.read(_CHUNK):
        digest.update(chunk)
        if dst is not None:
            dst.write(chunk)
        done += len(chunk)
        if progress:
            progress(label, done, total)
    return done, digest.hexdigest()


class _References:
    """Resolve references against the inventory only. Never open paths in a document."""

    def __init__(self, source, destination, files, folders):
        self.source = PureWindowsPath(source)
        self.destination = destination
        self.files = {key.casefold(): key for key in files}
        self.folders = {key.casefold(): key for key in folders}
        self.missing = set()
        self.external = set()
        self.projects = 0
        for folder in folders:
            if ((folder.startswith("projects/") and folder.count("/") == 1)
                    or (folder.startswith("deleted_projects/") and folder.count("/") == 2)):
                document = folder + "/project.json"
                if document.casefold() not in self.files:
                    self.missing.add(document)

    def _lookup(self, raw, base, *, draft=False):
        if not isinstance(raw, str):
            raise BackupError(f"素材路径格式错误：{base}")
        path = PureWindowsPath(raw)
        if path.root or path.drive:
            bases = [self.source / base]
            if base.startswith("deleted_projects/"):
                # Moving to the recycle bin does not rewrite project documents.
                bases.append(self.source / "projects" / base.split("/")[-1])
            for prefix in bases:
                if path.is_relative_to(prefix):
                    path = path.relative_to(prefix)
                    break
            else:
                # Legacy absolute-only records can predate an earlier drive move.
                # Require the same project ID and a full match in the inventory.
                if base and not draft:
                    parts = path.as_posix().split("/")
                    for i in range(1, len(parts) - 1):
                        if parts[i - 1:i + 1] == ["projects", base.split("/")[-1]]:
                            candidate = base + "/" + "/".join(parts[i + 1:])
                            if candidate.casefold() in self.files:
                                return self.files[candidate.casefold()][len(base) + 1:]
        if path.drive or path.root or not path.parts or not all(_safe_part(p) for p in path.parts):
            self.external.add(f"{base} · {raw}" if base else raw)
            return None
        key = f"{base}/{path.as_posix()}" if base else path.as_posix()
        actual = self.files.get(key.casefold())
        if draft and not actual:
            actual = self.folders.get(key.casefold())
        if not actual:
            self.missing.add(key)
            actual = key
        return actual[len(base) + 1:] if base else actual

    def _media(self, obj, base):
        if not isinstance(obj, dict):
            raise BackupError(f"工程记录格式错误：{base}")
        for media in ("image", "audio", "orig_image", "master_audio", "backup", "jianying_recovered_pack"):
            rel, absolute = media + "_rel", media + "_path"
            raw = obj.get(rel) or obj.get(absolute)
            if not raw:
                continue
            local = self._lookup(raw, base)
            if rel in obj or media in ("image", "audio"):
                obj[rel] = local
            if absolute in obj or media in ("image", "audio"):
                obj[absolute] = str(self.destination / base / local) if local else None
        revision = obj.get("cleanup_revision")
        if isinstance(revision, list) and revision and isinstance(revision[0], str):
            revision[0] = self._lookup(revision[0], base)

    def project(self, data, base, primary):
        doc = json.loads(data, object_pairs_hook=_object)
        if (not isinstance(doc, dict) or doc.get("id") != base.split("/")[-1]
                or not isinstance(doc.get("name"), str) or not isinstance(doc.get("panels", []), list)):
            raise BackupError(f"工程信息无效：{base}")
        if primary and base.startswith("projects/"):
            self.projects += 1
        self._media(doc, base)
        for row in doc.get("panels", []):
            self._media(row, base)
        # ProjectHistory stores before/after rows and header fields in compressed deltas.
        for step in doc.get("_edit_history", {}).get("steps", []):
            if "delta" not in step:
                continue
            stream = zlib.decompressobj()
            raw = stream.decompress(base64.b64decode(step["delta"], validate=True), _MAX_JSON + 1)
            if len(raw) > _MAX_JSON or not stream.eof or stream.unused_data:
                raise BackupError(f"工程历史异常或过大：{base}")
            delta = json.loads(raw, object_pairs_hook=_object)
            for pair in delta.get("rows", {}).values():
                for row in pair:
                    if row is not None:
                        self._media(row, base)
            for fields in delta.get("fields", []):
                self._media(fields, base)
            step["delta"] = base64.b64encode(zlib.compress(_encode(delta), 1)).decode("ascii")
        return _encode(doc)

    def draft(self, data, folder):
        # Encrypted Jianying documents and .jypack containers must remain byte-identical.
        if not data.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"{"):
            return data
        doc = json.loads(data, object_pairs_hook=_object)

        def rebase(node):
            if isinstance(node, list):
                for value in node:
                    rebase(value)
            elif isinstance(node, dict):
                for key, value in node.items():
                    if (key == "path" or key.endswith("_path")) and isinstance(value, str) and value:
                        if PureWindowsPath(value).root:
                            local = self._lookup(value, "", draft=True)
                            node[key] = (self.destination / local).as_posix() if local else ""
                        elif not value.startswith("##_draftpath_placeholder_"):
                            node[key] = self._lookup(value, folder, draft=True) or ""
                    else:
                        rebase(value)

        rebase(doc)
        return _encode(doc)

    def transform(self, name):
        parts = name.split("/")
        parts[-1] = parts[-1].casefold()
        if parts[0] in ("projects", "deleted_projects"):
            depth = 2 if parts[0] == "projects" else 3
            primary = parts[depth:] == ["project.json"]
            snapshot = (len(parts) == depth + 2 and parts[-2].casefold() == "backups"
                        and parts[-1].startswith("project_before_import_") and parts[-1].endswith(".json"))
            if primary or snapshot:
                base = "/".join(parts[:depth])
                return lambda data: self.project(data, base, primary)
        elif parts[0] in ("剪映草稿", "JianyingPro_Drafts") and parts[-1] in _DRAFT_JSON:
            return lambda data: self.draft(data, name.rpartition("/")[0])
        return None


def _read(archive_path, progress, stage=None, destination=None):
    label = "恢复工作区" if destination else "校验备份"
    with zipfile.ZipFile(archive_path) as archive:
        source, files, folders = _load_manifest(archive)
        total = sum(record[0] for record in files.values())
        if progress:
            progress(label, 0, total)
        if stage:
            if PureWindowsPath(destination).is_relative_to(PureWindowsPath(source)):
                raise BackupError("请在原工作区之外恢复备份")
            if shutil.disk_usage(stage).free < total:
                raise BackupError("恢复位置的可用空间不足")
            for folder in folders:
                (stage / folder).mkdir()
        refs = _References(source, destination or Path(source), files, folders)
        done = 0
        for name, (size, digest, modified) in files.items():
            transform = refs.transform(name)
            if transform and size > _MAX_JSON:
                raise BackupError(f"工程或草稿索引过大：{name}")
            target = stage / name if stage else None
            with archive.open("data/" + name) as src:
                if transform:
                    buffer = io.BytesIO()
                    done, actual = _transfer(src, buffer, done, total, label, progress)
                elif target:
                    with target.open("xb") as out:
                        done, actual = _transfer(src, out, done, total, label, progress)
                else:
                    done, actual = _transfer(src, None, done, total, label, progress)
            if actual != digest:
                raise BackupError(f"文件 SHA-256 校验失败：{name}")
            if transform:
                try:
                    processed = transform(buffer.getvalue())
                except BackupError:
                    raise
                except (ValueError, TypeError, AttributeError, zlib.error) as exc:
                    raise BackupError(f"无法解析工程记录或草稿：{name}") from exc
                if target:
                    with target.open("xb") as out:
                        out.write(processed)
            if target:
                os.utime(target, ns=(modified, modified))
        if done != total:
            raise BackupError("备份字节数不符")
        return BackupReport(len(files), total, refs.projects,
                            tuple(sorted(refs.missing)), tuple(sorted(refs.external)))


def create_backup(data_dir, archive_path, progress=None):
    """Stream a ZIP64 archive, read it back, then publish without replacing a file."""
    root, output = _location(data_dir), _location(archive_path, new=True)
    if not root.is_dir() or output.is_relative_to(root):
        raise BackupError("请将备份保存到工作区之外")
    files, folders = _snapshot(root, progress)
    total = sum(record[0] for record in files.values())
    if shutil.disk_usage(output.parent).free < total:
        raise BackupError("备份位置的可用空间不足")
    if progress:
        progress("写入备份", 0, total)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".comic-backup-") as temp:
        staged = Path(temp) / "backup.zip"
        records = {}
        done = 0
        with zipfile.ZipFile(staged, "x", allowZip64=True) as archive:
            for name, (size, modified, inode) in files.items():
                _check_link(root / name)
                with (root / name).open("rb") as src:
                    info = os.fstat(src.fileno())
                    if (info.st_size, info.st_mtime_ns, info.st_ino) != (size, modified, inode):
                        raise BackupError(f"备份时文件发生改变：{name}")
                    with archive.open("data/" + name, "w", force_zip64=True) as out:
                        done, digest = _transfer(src, out, done, total, "写入备份", progress)
                    records[name] = [size, digest, modified]
            archive.writestr("manifest.json", _encode({
                "format": _FORMAT, "source": str(root), "folders": folders, "files": records,
            }))
        report = verify_backup(staged, progress)
        if _snapshot(root, progress) != (files, folders):
            raise BackupError("工作区在备份时发生变动，请停止编辑后重试")
        _location(output, new=True)
        if os.name == "nt":
            staged.rename(output)  # Windows refuses to replace any existing destination.
        else:
            os.link(staged, output)
        return report


def verify_backup(archive_path, progress=None):
    """Verify the entire inventory, SHA-256 digests and project references offline."""
    return _read(_location(archive_path), progress)


def restore_backup(archive_path, destination, progress=None):
    """Verify while staging. Publish a new workspace only when every entry succeeded."""
    archive_path, destination = _location(archive_path), _location(destination, new=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".comic-restore-") as temp:
        stage = Path(temp) / "workspace"
        stage.mkdir()
        report = _read(archive_path, progress, stage, destination)
        _location(destination, new=True)
        stage.rename(destination)
        return report
