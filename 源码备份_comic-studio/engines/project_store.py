"""Shared project files used by the lobby and storyboard."""
import json
import math
from pathlib import Path
import tempfile
import time
import uuid

from config import write_json_atomic
from diagnostics import LOGGER
from engines.project_history import HISTORY_KEY, ProjectHistory


def make_blank_panel(text="", duration=3.5):
    return {
        "id": "p_" + uuid.uuid4().hex[:8], "text": text, "duration": duration,
        "image_path": None, "image_rel": None, "backup_rel": None,
        "audio_path": None, "audio_rel": None, "width": 0, "height": 0,
        "keyframe": "default", "effect": "点击选择", "transition": "点击选择",
        "sfx": "点击选择", "ver": time.time_ns() // 1_000_000,
    }


def create_project(root, name, series):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    pid = "proj_" + uuid.uuid4().hex[:8]
    now = int(time.time())
    project = {"id": pid, "name": name, "series": series, "created_at": now, "updated_at": now,
               "panels": [make_blank_panel() for _ in range(3)]}
    with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as temp:
        stage = Path(temp) / pid
        for sub in ("images", "audio", "backups"):
            (stage / sub).mkdir(parents=True)
        write_json_atomic(stage / "project.json", project)
        stage.rename(root / pid)
    return project


def _direct_child(root, name):
    root = Path(root).resolve()
    child = root / name
    if (not name or name in (".", "..") or Path(name).name != name
            or child.resolve() != child or child.parent != root):
        raise ValueError("工程目录无效")
    return child


def _read_project(root, pid):
    directory = _direct_child(root, pid)
    with _direct_child(directory, "project.json").open(encoding="utf-8-sig") as f:
        project = json.load(f)
    if (not isinstance(project, dict) or project.get("id") != pid
            or not isinstance(project.get("name"), str)
            or not isinstance(project.get("panels", []), list)):
        raise ValueError("工程信息无效")
    return project


def project_edit_time(project):
    for key in ("updated_at", "created_at"):
        try:
            stamp = float(project.get(key))
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(stamp) and stamp > 0:
            return stamp
    return 0


def list_projects(root):
    projects = []
    for directory in Path(root).iterdir():
        if directory.name.startswith(".") or not (directory / "project.json").is_file():
            continue
        try:
            project = _read_project(root, directory.name)
        except (ValueError, OSError):
            LOGGER.exception("Could not read project; directory=%s", directory.name)
            continue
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


def rename_episode(root, pid, old_name, new_name):
    original = _read_project(root, pid)
    if original["name"] != old_name:
        raise ValueError("分集名称已更改，请重新打开分集列表")
    updated = _renamed_document(original, original.get("series") or old_name, new_name, "重命名分集")
    write_json_atomic(Path(root) / pid / "project.json", updated)
    return updated


def rename_series(root, ids, old_name, new_name):
    changes = []
    for pid in ids:
        original = _read_project(root, pid)
        if (original.get("series") or original["name"]).strip() != old_name:
            raise ValueError("作品信息已更改，请刷新大厅")
        name = original["name"]
        if (len(ids) == 1 and name == old_name) or name.startswith(old_name + " - "):
            name = new_name + name[len(old_name):]
        updated = _renamed_document(original, new_name, name, "重命名作品")
        changes.append((Path(root) / pid / "project.json", original, updated))
    saved = []
    try:
        for path, original, updated in changes:
            write_json_atomic(path, updated)
            saved.append((path, original))
    except OSError:
        for path, original in reversed(saved):
            write_json_atomic(path, original)
        raise


def _move_projects(source, destination, ids):
    moves = []
    for pid in ids:
        src = _direct_child(source, pid)
        dst = _direct_child(destination, pid)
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


def archive_projects(root, ids):
    trash = _direct_child(Path(root).parent, "deleted_projects")
    batch = trash / f"{time.time_ns()}_{uuid.uuid4().hex}"
    batch.mkdir(parents=True)
    try:
        _move_projects(root, batch, ids)
    finally:
        if not any(batch.iterdir()):
            batch.rmdir()


def restore_latest(root):
    trash = _direct_child(Path(root).parent, "deleted_projects")
    if trash.is_dir():
        for entry in sorted(trash.iterdir(), reverse=True):
            batch = _direct_child(trash, entry.name)
            if not batch.is_dir():
                continue
            ids = [p.name for p in batch.iterdir() if p.is_dir()]
            if ids:
                _move_projects(batch, root, ids)
                batch.rmdir()
                return len(ids)
    return 0
