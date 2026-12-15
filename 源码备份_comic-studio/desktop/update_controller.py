"""Create once in the main window after creating its lobby and workspace hooks.

    self.updater = UpdateController(self, self.lobby_pane, self.update_busy,
        self.save_for_update, self.quit_for_update, self.update_browser_pids,
        handoff_failed=self.resume_after_update_error)

update_busy() also covers an in-progress workspace switch. save_for_update(done)
finishes the active workspace asynchronously and calls done("") on success or
done(message) on failure. Keep the saved workspace usable if handoff fails.
quit_for_update() closes owned browser instances and quits the application.
update_browser_pids() returns only live browser processes owned by this instance.
The controller schedules startup after the first event loop turn.
"""

import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import shutil
import subprocess
import sys
import tempfile
import threading

from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSlot
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QProgressBar, QTextEdit, QVBoxLayout
from comicstudio_version import APP_VERSION
from config import BASE_DIR, write_json_atomic
from portable_update import (APP, LAUNCHER, NO_WINDOW, REPO, STATE, GithubReleaseSource, SourceUnavailable, UpdateError,
                             digest, external_launcher, preparation_lock, prepare, safe_path)


class UpdateController(QObject):
    def __init__(self, window, lobby, busy, save_workspace, quit_app, browser_pids=lambda: (),
                 *, handoff_failed=None, root=None, source=None):
        super().__init__(window)
        self.window, self.lobby = window, lobby
        self.busy, self.save_workspace, self.quit_app, self.browser_pids = busy, save_workspace, quit_app, browser_pids
        self.handoff_failed = handoff_failed
        self.root = Path(root or BASE_DIR).absolute()
        self.source = source or GithubReleaseSource(self.root / STATE / "release-cache.json")
        self.installable = (root is not None or (getattr(sys, "frozen", False) and
                            Path(sys.executable).name.lower() == APP.lower())) and (self.root / LAUNCHER).is_file()
        self.phase = "idle"
        self.release = self.receipt = self.stage = self.lock = self.worker = None
        self.progress_box = self.notes_box = None
        self.last_result = ""
        self._events = SimpleQueue()
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self._deliver)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._dispatch)
        lobby.check_update_requested.connect(self.check)
        lobby.install_update_requested.connect(self.install)
        lobby.show_release_notes_requested.connect(self.notes)
        self._defer(0, self._startup)

    def _defer(self, delay, callback):
        self._next = callback
        self._timer.start(delay)

    @pyqtSlot()
    def _dispatch(self):
        callback, self._next = self._next, None
        callback()

    def _path(self, name):
        return safe_path(self.root / STATE / name)

    def _state(self):
        path = self._path("state.json")
        return json.loads(path.read_bytes()) if path.is_file() else {}

    def _status(self, text):
        self.lobby.set_update_status(text, can_install=bool(self.release and self.installable and self.phase == "idle"),
                                     has_notes=bool(self.release or self.receipt))

    def _startup(self):
        if not self.window.isVisible():
            self._defer(100, self._startup)
            return
        try:
            trial = os.environ.pop("COMICSTUDIO_UPDATE_TRIAL", "")
            if trial:
                state = self._state()
                if not re.fullmatch("[a-f0-9]{32}", trial) or state.get("pending") != trial:
                    raise UpdateError("首次启动的事务记录不符。")
                stage = self._path(trial)
                manifest = json.loads((stage / "manifest.json").read_bytes())
                if (manifest["version"] != APP_VERSION or QApplication.applicationVersion() != APP_VERSION
                        or not self.lobby.isVisible()):
                    raise UpdateError("启动版本或创作大厅自检失败。")
                data = Path(self.lobby.cfg["data_dir"])
                if data.resolve() != Path(state["dataDir"]).resolve():
                    raise UpdateError("新版打开的数据目录与更新前不一致。")
                projects = Path(self.lobby.projects_root)
                if not projects.is_dir():
                    raise UpdateError("原项目目录不存在，无法确认更新。")
                with os.scandir(projects) as rows:
                    next(rows, None)
                with tempfile.TemporaryFile(dir=data):
                    pass
                # A partial token must never acknowledge a transaction.
                tmp = safe_path(stage / "confirmed.tmp")
                with tmp.open("x", encoding="ascii") as fp:
                    fp.write(APP_VERSION)
                    fp.flush()
                    os.fsync(fp.fileno())
                tmp.replace(safe_path(stage / "confirmed"))
                self.phase = "confirming"
                self.window.setEnabled(False)
                self._await_commit(trial, 0)
                return
            self._load_receipt()
        except Exception as exc:
            self._status(str(exc))
            return
        self.check(auto=True)

    def _await_commit(self, trial, polls):
        try:
            if (self._state().get("installed") or {}).get("id") == trial:
                self.phase = "idle"
                self.window.setEnabled(True)
                self._load_receipt()
                self.check(auto=True)
                return
        except (OSError, ValueError):
            pass
        if polls < 400:
            self._defer(250, lambda: self._await_commit(trial, polls + 1))
        else:
            self.phase = "recovery"
            self.window.setEnabled(True)
            self._status("更新事务尚未确认，请关闭后从原入口启动以恢复。")

    def _load_receipt(self):
        state = self._state()
        installed = state.get("installed")
        if ((installed or {}).get("version") != APP_VERSION and self.installable
                and not state.get("failed") and not state.get("pending")):
            path = safe_path(self.root / "ComicStudio-first-run.json")
            if path.is_file():
                checked = subprocess.run([self.root / LAUNCHER, "--verify", path, safe_path(path.with_suffix(".json.sig"))],
                                         creationflags=NO_WINDOW, timeout=10)
                if checked.returncode == 0:
                    migration = json.loads(path.read_bytes())
                    if (migration["repo"] == REPO and migration["version"] == APP_VERSION and
                            digest(safe_path(self.root / APP)) == migration["app_sha256"] and
                            self.lobby.isVisible() and Path(self.lobby.cfg["data_dir"]).is_dir()):
                        installed = {"id": migration["app_sha256"], "version": APP_VERSION, "notes": migration["notes"]}
                        self._path("state.json").parent.mkdir(exist_ok=True)
                        write_json_atomic(self._path("state.json"), {**state, "installed": installed})
        if installed and installed.get("version") == APP_VERSION:
            self.receipt = installed
        if state.get("failed"):
            self.last_result = "更新失败：" + state["failed"]["reason"] + " 点击重试"
            self._status(self.last_result)
        elif self.receipt:
            shown = self._path("shown.json")
            previous = json.loads(shown.read_bytes()) if shown.is_file() else {}
            if previous.get("id") != self.receipt["id"]:
                self.last_result = "已更新到 " + APP_VERSION
                self._status(self.last_result)
                self.notes(installed=True)
                write_json_atomic(shown, {"id": self.receipt["id"]})

    def _run(self, job, function):
        self.phase = job
        events = self._events
        self._poll.start()
        def work():
            try:
                payload = function()
            except SourceUnavailable as exc:
                events.put(("unavailable", str(exc)))
            except Exception as exc:
                # Transport exceptions sometimes contain a signed redirect URL.
                payload = str(exc) if isinstance(exc, UpdateError) else "更新失败，请检查网络、目录权限或发布附件后重试。"
                events.put(("error", payload))
            else:
                events.put((job, payload))
        threading.Thread(target=work, name="ComicStudio-update-" + job, daemon=True).start()

    @pyqtSlot()
    def _deliver(self):
        # All QObject access stays on the GUI thread. The window owns both
        # timers, so closing it also stops delivery from a slow network request.
        while True:
            try:
                job, payload = self._events.get_nowait()
            except Empty:
                return
            if job == "progress":
                self._progress(*payload)
            else:
                self._poll.stop()
                self._result(job, payload)
                return

    def check(self, auto=False):
        if self.phase != "idle":
            return
        self.auto = auto
        self.release = None
        if not auto or not self.last_result:
            self._status("正在检查更新")
        source = self.source
        options = {"auto": auto} if isinstance(source, GithubReleaseSource) else {}
        self._run("check", lambda: source.check(APP_VERSION, **options))

    def _result(self, job, data):
        self.phase = "idle"
        if job == "unavailable":
            reason = (self.last_result + "\n" if self.auto and self.last_result.startswith("更新失败") else "") + data
            self._fail(reason)
            getattr(self.lobby, "show_release_download", lambda: None)()
        elif job == "error":
            self._fail(self.last_result if self.auto and self.last_result else data)
        elif job == "check":
            self.release, status = data
            if self.release and not self.installable:
                status = "请先安装带更新器的迁移包"
            if self.auto and self.last_result and (not self.release or "失败" in self.last_result):
                status = self.last_result
            self._status(status)
        elif job == "prepare":
            self.stage = data
            self.phase = "waiting"
            self._wait_for_tasks()

    def notes(self, installed=False):
        current = self.receipt if installed or self.release is None else None
        if not current and not self.release:
            return
        if self.notes_box:
            self.notes_box.close()
        version = current["version"] if current else self.release.version
        title = f"已更新到 {version}" if current else f"{APP_VERSION} → {version}"
        box, layout = self._dialog("版本更新", "notes_box")
        heading = QLabel(title)
        heading.setStyleSheet("font-size:22px;font-weight:600;color:#edf1ef")
        layout.addWidget(heading)
        body = QTextEdit()
        body.setReadOnly(True)
        body.setAccessibleName("更新说明")
        body.setTabChangesFocus(True)
        body.setPlainText((current["notes"] if current else self.release.notes) or "本次发布未填写更新说明。")
        layout.addWidget(body)
        buttons = QDialogButtonBox()
        if self.receipt and not current:
            review = buttons.addButton("查看当前版本说明", QDialogButtonBox.ButtonRole.ActionRole)
            review.clicked.connect(lambda: self.notes(installed=True))
        dismiss = buttons.addButton("关闭" if current else "稍后", QDialogButtonBox.ButtonRole.RejectRole)
        dismiss.clicked.connect(box.close)
        if not current and self.phase == "idle" and self.installable:
            start = buttons.addButton("立即更新", QDialogButtonBox.ButtonRole.AcceptRole)
            start.setStyleSheet("background:#9bd6bf;color:#16261f;font-weight:bold")
            start.clicked.connect(box.close)
            start.clicked.connect(self.install)
        layout.addWidget(buttons)
        box.show()

    def _dialog(self, title, attribute):
        box = QDialog(self.window)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setWindowTitle(title)
        box.resize(550, 310 if attribute == "notes_box" else 195)
        box.setStyleSheet("QDialog,QTextEdit {background:#212528;color:#edf1ef} QTextEdit {border:0;font-size:15px}"
                          "QLabel {color:#edf1ef;font-size:14px}"
                          "QLabel#downloadPercentage {font-weight:bold;background:#212528}"
                          "QProgressBar {background:#394145;border:0;border-radius:4px}"
                          "QProgressBar::chunk {background:#9bd6bf;border-radius:4px}"
                          "QMenu {background:#262b2f;color:#edf1ef;border:1px solid #626e72;padding:4px}"
                          "QMenu::item {padding:6px 14px;border-left:2px solid transparent}"
                          "QMenu::item:selected {background:#395b50;color:#f1faf5;border-left-color:#9bd6bf}"
                          "QMenu::item:disabled {background:#262b2f;color:#aeb8b8;border-left-color:transparent}"
                          "QMenu::separator {height:1px;background:#626e72;margin:4px 8px}"
                          "QPushButton {background:#30383a;color:#edf1ef;border:1px solid #52605d;"
                          "border-radius:4px;min-height:24px;padding:4px 14px}"
                          "QPushButton:focus,QTextEdit:focus {border:2px solid #9bd6bf}")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(20, 18, 20, 16)
        setattr(self, attribute, box)
        box.finished.connect(self._dialog_finished)
        return box, layout

    @pyqtSlot(int)
    def _dialog_finished(self, _result):
        box = self.sender()
        if box is self.notes_box:
            self.notes_box = None
        elif box is self.progress_box:
            self.progress_box = None

    def install(self):
        if self.phase != "idle" or not self.release or not self.installable:
            return
        self.auto = False
        self.last_result = ""
        context = preparation_lock(self.root)
        try:
            context.__enter__()
        except Exception as exc:
            self._status(str(exc))
            return
        self.lock = context
        self._progress("正在下载更新包", 0, 0)
        data_dir = self.lobby.cfg["data_dir"]
        root, release, source, events = self.root, self.release, self.source, self._events
        self._run("prepare", lambda: prepare(root, release, source, data_dir,
                                             lambda *args: events.put(("progress", args))))

    def _progress(self, label, n, total):
        if not self.progress_box:
            box, layout = self._dialog("正在更新", "progress_box")
            self.step, self.bar, self.percent, self.amount = QLabel(), QProgressBar(), QLabel(), QLabel()
            self.bar.setTextVisible(False)
            self.bar.setFixedHeight(8)
            self.bar.setAccessibleName("更新进度")
            self.percent.setObjectName("downloadPercentage")
            self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row = QHBoxLayout()
            row.setSpacing(12)
            row.addWidget(self.bar, 1, Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(self.percent)
            layout.addWidget(self.step)
            layout.addLayout(row)
            layout.addWidget(self.amount)
            layout.addWidget(QLabel("下载完成后会自动保存并重新启动。"))
            self.percent.ensurePolished()
            self.percent.setMinimumWidth(self.percent.fontMetrics().horizontalAdvance("100%"))
            box.show()
        self.step.setText(label)
        percent = round(n * 100 / total) if total else 0
        self.bar.setRange(0, 100 if total else 0)
        self.bar.setValue(percent)
        self.percent.setText(f"{percent}%" if total else "")
        self.percent.setVisible(bool(total))
        self.amount.setText(f"{n/1048576:.1f} MB / {total/1048576:.1f} MB" if total else "")
        self.lobby.set_update_status(label, can_install=False, has_notes=bool(self.release or self.receipt))

    def _wait_for_tasks(self):
        if self.busy():
            self._progress("等待当前任务完成", 0, 0)
            self._defer(400, self._wait_for_tasks)
            return
        self.phase = "saving"
        self._progress("正在保存工作区", 0, 0)
        try:
            self.pids = tuple(self.browser_pids())
            self.save_workspace(self._saved)
        except Exception as exc:
            self._fail(str(exc))

    def _saved(self, error=""):
        if sip.isdeleted(self) or self.phase != "saving":
            return
        if error:
            self._fail("保存失败：" + str(error))
            return
        try:
            helper = external_launcher(self.root)
            self.worker = subprocess.Popen([helper, "--install", self.root, self.stage.name, self.release.version,
                                            self.lobby.cfg["data_dir"], str(os.getpid()), *map(str, self.pids)],
                                           cwd=helper.parent, creationflags=NO_WINDOW)
            self.phase = "handoff"
            self._handoff()
        except Exception as exc:
            self._fail(str(exc))

    def _handoff(self):
        if self.worker.poll() is not None:
            err = self.stage / "error"
            reason = err.read_text(encoding="utf-8") if err.is_file() else (self._state().get("failed") or {}).get("reason")
            self._fail(reason or "更新器未能启动，请重试。")
        elif (self.stage / "ready").is_file():
            self._progress("正在安装", 0, 0)
            self.quit_app()
        else:
            self._defer(100, self._handoff)

    def _fail(self, reason):
        resume = self.phase in ("saving", "handoff")
        if self.stage is not None:
            # A failed rollback can leave the only copy of an original file here.
            if not (self.stage / "backup").exists():
                shutil.rmtree(self.stage, ignore_errors=True)
            self.stage = None
        if self.lock:
            self.lock.__exit__(None, None, None)
            self.lock = None
        self.phase = "idle"
        if resume and self.handoff_failed:
            self.handoff_failed()
        if self.progress_box:
            self.progress_box.close()
        self.lobby.set_update_status(reason, can_install=False, has_notes=bool(self.release or self.receipt))

    @property
    def must_finish_before_exit(self):
        """Main closeEvent may ignore a manual exit once final saving has begun."""
        return self.phase in ("waiting", "saving", "handoff", "confirming")
