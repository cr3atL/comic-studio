"""Shared, optimistic project persistence for the desktop and legacy web editor."""
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import tempfile
import time
import uuid

from config import write_json_atomic
from diagnostics import LOGGER
from engines.project_history import HISTORY_KEY, ProjectHistory


class ProjectConflict(ValueError):
    """The version on disk no longer matches the editor's original document."""


def _direct_child(root, name):
    if (not isinstance(name, str) or not name or name.endswith((".", " "))
            or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
            or PureWindowsPath(name).is_reserved()):
        raise ValueError("工程文件路径无效")
    child = Path(root) / name
    try:
        info = child.lstat()
    except FileNotFoundError:
        return child
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
        raise ValueError(f"工程路径包含链接或目录联接：{name}")
    return child


def project_directory(root, pid):
    if not isinstance(pid, str) or pid.startswith("."):
        raise ValueError("工程目录无效")
    return _direct_child(root, pid)


@contextmanager
def _write_lock(root):
    """A stable byte lock survives project renames and is released on process exit."""
    root = Path(root)
    if os.name == "nt":
        import msvcrt

        def acquire(fd):
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        def acquire(fd):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    # Never create a disconnected library. The hidden lock file is not project data.
    with _direct_child(root, ".project-store.lock").open("a+b") as handle:
        handle.seek(0)
        deadline = time.monotonic() + 5
        while True:
            try:
                acquire(handle.fileno())
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise OSError("其他窗口正在保存工程，请稍后重试。") from exc
                time.sleep(0.025)
        yield


def make_blank_panel(text="", duration=3.5):
    return {
        "id": "p_" + uuid.uuid4().hex[:8], "text": text, "duration": duration,
        "image_path": None, "image_rel": None, "backup_rel": None,
        "audio_path": None, "audio_rel": None, "width": 0, "height": 0,
        "keyframe": "default", "effect": "点击选择", "transition": "点击选择",
        "sfx": "点击选择", "ver": time.time_ns() // 1_000_000,
    }


def _new_project(root, name, series, empty):
    pid = "proj_" + uuid.uuid4().hex[:8]
    now = int(time.time())
    project = {"id": pid, "name": name, "created_at": now, "updated_at": now,
               "panels": [] if empty else [make_blank_panel() for _ in range(3)]}
    if series is not None:
        project["series"] = series
    with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as temp:
        stage = Path(temp) / pid
        for sub in ("images", "audio", "backups"):
            (stage / sub).mkdir(parents=True)
        write_json_atomic(stage / "project.json", project)
        stage.rename(project_directory(root, pid))
    return project


def create_project(root, name, series=None, *, require_existing=False, empty=False):
    root = Path(root)
    if not require_existing:
        # Explicit provisioning used by importers and test fixtures.
        root.mkdir(parents=True, exist_ok=True)
    with _write_lock(root):
        return _new_project(root, name, series, empty)


def ensure_first_project(root, name):
    """Only seed a genuinely empty library, never a corrupt or archived one."""
    root = Path(root)
    with _write_lock(root):
        if any(not p.name.startswith(".") and p.is_dir() for p in root.iterdir()):
            return
        if _direct_child(root.parent, "deleted_projects").exists():
            return
        _new_project(root, name, None, True)


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("工程 JSON 中存在重复字段")
    return value


def _number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("工程包含无效数字")
    return value


def _validate(project, pid):
    if (not isinstance(project, dict) or project.get("id") != pid
            or not isinstance(project.get("name"), str)
            or not isinstance(project.get("panels", []), list)
            or not isinstance(project.get("series") or "", str)):
        raise ValueError("工程信息无效")
    seen = set()
    for panel in project.get("panels", []):
        key = panel.get("id") if isinstance(panel, dict) else None
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError("分镜编号缺失或重复")
        seen.add(key)
    if HISTORY_KEY in project and not ProjectHistory.valid_payload(project[HISTORY_KEY]):
        raise ValueError("工程编辑历史损坏或版本不受支持")


def _path(root, pid):
    return _direct_child(project_directory(root, pid), "project.json")


def _decode(raw, pid):
    try:
        document = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object,
                              parse_constant=_number, parse_float=_number)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("工程 JSON 损坏或编码无效") from exc
    _validate(document, pid)
    document.setdefault("panels", [])
    return document


def load_project(root, pid):
    """Return a complete document and its opaque revision, never persisted in the JSON."""
    raw = _path(root, pid).read_bytes()
    return _decode(raw, pid), hashlib.sha256(raw).hexdigest()


@contextmanager
def workspace_position_path(root, pid):
    """Keep the project in place through the workspace.json replacement."""
    with _write_lock(root):
        directory = project_directory(root, pid)
        if not directory.exists():
            yield None
            return
        try:
            load_project(root, pid)
        except (FileNotFoundError, ValueError):
            # An invalid external replacement cannot safely receive a position.
            # Do not trap users who already saved or explicitly discarded edits.
            yield None
            return
        yield _direct_child(directory, "workspace.json")


def _expect(root, pid, expected):
    path = _path(root, pid)
    try:
        current = path.read_bytes()
    except FileNotFoundError as exc:
        raise ProjectConflict("工程已移走或删除，请刷新作品库。") from exc
    if hashlib.sha256(current).hexdigest() != expected:
        raise ProjectConflict("工程已被其他窗口修改，未覆盖磁盘文件。请保留本次修改后重新打开工程。")
    return path


def project_media_dir(root, pid, folder):
    """Never provision a missing project when a desktop editor still has it open."""
    if folder not in {"images", "audio", "backups"}:
        raise ValueError("媒体目录无效")
    path = _path(root, pid)
    if not path.is_file():
        raise ProjectConflict("工程已移走或删除，请刷新作品库。")
    target = _direct_child(path.parent, folder)
    target.mkdir(exist_ok=True)
    return target


def _copy_media(directory, items, created):
    for relative, source in items.items():
        folder, _, filename = relative.partition("/")
        if folder not in {"images", "audio", "backups"}:
            raise ValueError("媒体目录无效")
        target = _direct_child(directory, folder)
        target.mkdir(exist_ok=True)
        destination = _direct_child(target, filename)
        with Path(source).open("rb") as src, destination.open("xb") as dst:
            created.append(destination)
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())


def save_project(root, document, expected_revision, *, media=None):
    """Compare and atomically replace under one interprocess lock. Media is append-only."""
    pid = document["id"]
    _validate(document, pid)
    json.dumps(document, allow_nan=False)
    with _write_lock(root):
        path = _expect(root, pid, expected_revision)
        created = []
        try:
            if media:
                _copy_media(path.parent, media, created)
                _expect(root, pid, expected_revision)
            write_json_atomic(path, document)
        except BaseException:
            for fresh in created:
                try:
                    fresh.unlink(missing_ok=True)
                except OSError:
                    LOGGER.warning("Could not roll back staged project media", exc_info=True)
            raise
        return hashlib.sha256(path.read_bytes()).hexdigest()


def project_edit_time(project):
    for key in ("updated_at", "created_at"):
        try:
            stamp = float(project.get(key))
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(stamp) and stamp > 0:
            return stamp
    return 0


def list_projects(root, *, failures=None, revisions=None):
    projects = []
    for directory in Path(root).iterdir():
        if directory.name.startswith(".") or not directory.is_dir():
            continue
        try:
            project, version = load_project(root, directory.name)
        except (ValueError, OSError) as exc:
            if failures is not None:
                failures[directory.name] = "缺少 project.json" if isinstance(exc, FileNotFoundError) else str(exc)
            LOGGER.error("Could not read project; directory=%s: %s", directory.name, exc)
            continue
        if revisions is not None:
            revisions[directory.name] = version
        project.pop(HISTORY_KEY, None)
        projects.append(project)
    return sorted(projects, key=project_edit_time, reverse=True)


def _renamed_document(original, series, name, label):
    project = dict(original)
    panels = project.get("panels") or []
    selected = panels[0]["id"] if panels else None
    saved_history = project.pop(HISTORY_KEY, None)
    history = ProjectHistory(project, saved_history, selected)
    project["series"], project["name"] = series, name
    steps, cursor = history.appended(history.change(project, selected, label))
    project[HISTORY_KEY] = ProjectHistory.payload(steps, cursor)
    project["updated_at"] = int(time.time())
    return project


def rename_episode(root, pid, old_name, new_name, *, revisions=None):
    with _write_lock(root):
        original, revision = load_project(root, pid)
        if revisions is not None and pid in revisions and revisions[pid] != revision:
            raise ProjectConflict("分集已被其他窗口修改，请刷新大厅")
        if original["name"] != old_name:
            raise ProjectConflict("分集名称已更改，请重新打开分集列表")
        updated = _renamed_document(original, original.get("series") or old_name, new_name, "重命名分集")
        write_json_atomic(_path(root, pid), updated)
        if revisions is not None:
            revisions[pid] = hashlib.sha256(_path(root, pid).read_bytes()).hexdigest()
        return updated


def rename_series(root, ids, old_name, new_name):
    with _write_lock(root):
        changes = []
        for pid in ids:
            original, _ = load_project(root, pid)
            if (original.get("series") or original["name"]).strip() != old_name:
                raise ProjectConflict("作品信息已更改，请刷新大厅")
            name = original["name"]
            if (len(ids) == 1 and name == old_name) or name.startswith(old_name + " - "):
                name = new_name + name[len(old_name):]
            updated = _renamed_document(original, new_name, name, "重命名作品")
            changes.append((_path(root, pid), original, updated))
        saved = []
        try:
            for path, original, updated in changes:
                write_json_atomic(path, updated)
                saved.append((path, original))
        except (ValueError, OSError):
            for path, original in reversed(saved):
                write_json_atomic(path, original)
            raise


def _move_projects(source, destination, ids):
    moves = []
    for pid in ids:
        src = project_directory(source, pid)
        dst = project_directory(destination, pid)
        if not src.is_dir() or dst.exists():
            raise OSError(f"工程目录不存在或目标位置已被占用：{pid}")
        moves.append((src, dst))
    completed = []
    try:
        for src, dst in moves:
            src.rename(dst)
            completed.append((src, dst))
    except OSError:
        for src, dst in reversed(completed):
            dst.rename(src)
        raise


def archive_projects(root, ids, *, expected_revisions=None):
    with _write_lock(root):
        if expected_revisions is not None:
            for pid in ids:
                _expect(root, pid, expected_revisions.get(pid))
        trash = _direct_child(Path(root).parent, "deleted_projects")
        trash.mkdir(exist_ok=True)
        batch = trash / f"{time.time_ns()}_{uuid.uuid4().hex}"
        batch.mkdir()
        try:
            _move_projects(root, batch, ids)
        finally:
            if not any(batch.iterdir()):
                batch.rmdir()


def restore_latest(root):
    with _write_lock(root):
        trash = _direct_child(Path(root).parent, "deleted_projects")
        if trash.is_dir():
            for entry in sorted(trash.iterdir(), reverse=True):
                batch = _direct_child(trash, entry.name)
                if not batch.is_dir():
                    continue
                ids = [p.name for p in batch.iterdir() if p.is_dir()]
                if ids:
                    _move_projects(batch, root, ids)
                    if not any(batch.iterdir()):
                        batch.rmdir()
                    return len(ids)
        return 0
