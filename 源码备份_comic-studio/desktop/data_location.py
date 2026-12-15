"""Choose the desktop project library once, before any per-library services start."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QFileDialog, QMessageBox

import config
from portable_update import STATE, UpdateError, safe_path


TRIAL_ENV = "COMICSTUDIO_UPDATE_TRIAL"


def _state_file(name):
    try:
        return safe_path(Path(config.BASE_DIR) / STATE / name)
    except UpdateError as exc:
        raise ValueError(str(exc)) from exc


def _read_record(name):
    try:
        data = _state_file(name).read_bytes()
    except FileNotFoundError:
        return {}
    try:
        record = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"更新记录损坏：{name}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"更新记录格式错误：{name}")
    return record


def _installed_id(state):
    installed = state.get("installed") or {}
    if not isinstance(installed, dict) or not isinstance(installed.get("id", ""), str):
        raise ValueError("更新记录中的安装信息无效。")
    return installed.get("id") or ""


def _check_library(path):
    """Never create a missing library. Verify access with disposable, exclusive files."""
    projects = path / "projects"
    with os.scandir(projects) as rows:
        next(rows, None)
    for parent in (path, projects):
        with tempfile.TemporaryFile(dir=parent):
            pass


def _trial_location(state, trial):
    if not re.fullmatch("[a-f0-9]{32}", trial) or state.get("pending") != trial:
        raise ValueError("试启动事务与更新记录不符。")
    value = state.get("dataDir")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("缺少更新前的作品库绝对路径。")
    actual = Path(value)
    _check_library(actual)
    config.read_user_settings()  # 损坏的配置不能在无人值守的试启动中被覆盖。

    # 启动器在提交后只保留 installed.id。保留前次成功的记录，以便这次回滚。
    previous = _installed_id(state)
    records = _read_record("data-location.json")
    keep = {previous: records[previous]} if previous and previous in records else {}
    keep[trial] = {"dataDir": str(actual), "appDir": str(config.BASE_DIR)}
    config.write_json_atomic(_state_file("data-location.json"), keep)
    return actual


def _previous_location(installed, target):
    record = _read_record("data-location.json").get(installed) if installed else None
    if record is None:
        return None
    if not isinstance(record, dict) or not all(
        isinstance(record.get(key), str) and Path(record[key]).is_absolute() for key in ("dataDir", "appDir")
    ):
        raise ValueError("更新前的作品库记录无效。")
    previous = Path(record["dataDir"])
    old_base = Path(record["appDir"])
    # 整包移动后，设置与原库相对位置一致才沿用新位置。保留原绝对路径供断盘时辨认。
    if target and previous.is_relative_to(old_base):
        relocated = Path(config.BASE_DIR) / previous.relative_to(old_base)
        if relocated == target and (target / "projects").is_dir():
            return target
    return previous


def _portable_path(path):
    base = Path(config.BASE_DIR)
    if path.is_relative_to(base):
        return str(path.relative_to(base))
    return str(path)


def _remember(path, state):
    _check_library(path)
    saved = config.read_user_settings()
    value = _portable_path(path)
    saved["data_dir"] = value
    saved["data_dir_choice"] = {"path": value, "installed": _installed_id(state)}
    config.write_json_atomic(config.SETTINGS_FILE, saved)


def _summary(path):
    count = 0
    latest = 0
    for directory in (path / "projects").iterdir():
        if directory.name.startswith(".") or not directory.is_dir():
            continue
        try:
            modified = (directory / "project.json").stat().st_mtime
        except FileNotFoundError:
            continue
        count += 1
        latest = max(latest, modified)
    if not count:
        return "暂无工程"
    return f"{count} 个工程 · 最近修改 {datetime.fromtimestamp(latest):%Y-%m-%d %H:%M}"


def _pick_folder(parent, initial, *, restart):
    folder = QFileDialog.getExistingDirectory(parent, "选择作品库或空文件夹", str(initial))
    if not folder:
        return None
    path = Path(folder)
    projects = path / "projects"
    create = not projects.is_dir()
    if create and (path.name.lower() == "projects" or next(path.iterdir(), None) is not None):
        raise ValueError("请选择包含 projects 子目录的作品库，或一个空文件夹。")
    action = "下次启动使用此作品库？" if restart else "使用此作品库？"
    detail = "将创建空作品库" if create else _summary(path)
    answer = QMessageBox.question(
        parent, "选择作品库", f"{action}\n{path}\n{detail}",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
        return None
    if create:
        projects.mkdir()
    return path


def choose_data_location(parent, current, initial=None):
    """大厅入口。只记住已确认的目录，本进程继续使用原库。"""
    try:
        state = _read_record("state.json")
        if state.get("pending") is not None:
            raise ValueError("请等待更新完成后再选择作品库。")
        path = _pick_folder(parent, initial or current, restart=True)
        if path is not None:
            _remember(path, state)
            return str(path)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(parent, "无法切换作品库", str(exc))
    return None


def _ask_startup(reason, candidates):
    box = QMessageBox()
    box.setWindowTitle("选择作品库")
    box.setTextFormat(Qt.TextFormat.PlainText)
    lines = [reason]
    buttons = {}
    for title, path in candidates.items():
        try:
            summary = _summary(path)
        except OSError:
            summary = "暂不可用"
        else:
            buttons[box.addButton(f"使用{title}", QMessageBox.ButtonRole.AcceptRole)] = path
        lines.append(f"{title} · {summary}\n{path}")
    box.setText("\n\n".join(lines))
    other = box.addButton("选择其他目录…", QMessageBox.ButtonRole.ActionRole)
    retry = box.addButton("重新检测", QMessageBox.ButtonRole.ActionRole)
    cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    box.setEscapeButton(cancel)
    box.setDefaultButton(cancel)
    box.exec()
    clicked = box.clickedButton()
    if clicked == retry:
        return "retry"
    if clicked == other:
        return _pick_folder(None, config.BASE_DIR, restart=False)
    return buttons.get(clicked)


def _startup_candidates(state):
    saved = config.read_user_settings()
    default = Path(config.DEFAULT_DATA_DIR if config.IS_FROZEN else config.DEFAULT_SETTINGS["data_dir"])
    installed = _installed_id(state)
    raw = saved.get("data_dir", str(default))
    choice = saved.get("data_dir_choice")
    confirmed = isinstance(choice, dict) and choice.get("path") == raw
    reason = ""
    try:
        target = Path(config.resolve_data_dir(raw))
    except (OSError, ValueError) as exc:
        target = None
        reason = str(exc)
    previous = _previous_location(installed, target)
    if target is not None:
        if previous and previous != target and not (confirmed and choice.get("installed") == installed):
            reason = "升级前使用的作品库与设置不一致。请选择要继续使用的目录。"
        elif not confirmed and target != default and (default / "projects").is_dir() and any(
            (default / "projects").glob("*/project.json")
        ):
            reason = "便携目录中也有工程。请选择要继续使用的作品库。"
        else:
            try:
                # 已保存的根目录仍存在也可能是盘符被复用，不能据此重建 projects。
                if not previous and "data_dir" not in saved:
                    target.mkdir(exist_ok=True)
                    (target / "projects").mkdir(exist_ok=True)
                _check_library(target)
            except OSError:
                reason = "作品库不可用，请重新连接磁盘或检查读写权限。"
            else:
                return target, "", {}
    candidates = {}
    for title, path in (("升级前目录", previous), ("设置目录", target), ("默认目录", default)):
        if path is not None and path not in candidates.values():
            candidates[title] = path
    return None, reason, candidates


def prepare_startup_location():
    """进入单实例检查前调用。取消返回 None，试启动失败直接交由启动器回滚。"""
    state = _read_record("state.json")
    trial = os.environ.get(TRIAL_ENV)
    if trial is not None:
        path = _trial_location(state, trial)
    elif state.get("pending") is not None:
        raise ValueError("更新尚未完成，请从漫创工坊原入口启动以恢复。")
    else:
        while True:
            path, reason, candidates = _startup_candidates(state)
            if path is not None:
                break
            try:
                path = _ask_startup(reason, candidates)
                if path is None:
                    return None
                if path == "retry":
                    continue
                _remember(path, state)
                break
            except (OSError, ValueError) as exc:
                QMessageBox.warning(None, "无法使用作品库", str(exc))
    config.pin_data_dir(path)
    return str(path)
