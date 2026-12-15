"""Per-episode positions, independent of the project undo history.

BrowserPane supplies snapshot_workspace(callback), restore_workspace(state), and
close_workspace(). Each instance belongs to one open project. Snapshot callbacks
run on the GUI thread and return plain JSON data, including any pending anchors.
"""
import json
from copy import deepcopy
from pathlib import Path

from PyQt6.QtCore import QObject, QThread, QTimer

from config import write_json_atomic
from diagnostics import LOGGER
from engines.project_store import save_project, workspace_position_path


class _WorkspaceWriter(QThread):
    def __init__(self, directory, document, position, parent, revision=None):
        super().__init__(parent)
        self.directory = directory
        self.document = document
        self.revision = revision
        self.saved_revision = None
        self.position = position
        self.error = ""

    def run(self):
        try:
            if self.document is not None:
                self.saved_revision = save_project(self.directory.parent, self.document, self.revision)
            with workspace_position_path(self.directory.parent, self.directory.name) as position:
                if position is not None:
                    write_json_atomic(position, self.position)
        except Exception as exc:
            LOGGER.exception("Workspace save failed; project=%s", self.directory.name)
            self.error = str(exc) or type(exc).__name__


class WorkspaceSession(QObject):
    def __init__(self, storyboard, browser, splitter, report):
        super().__init__(splitter)
        self.storyboard = storyboard
        self.browser = browser
        self.splitter = splitter
        self.report = report
        self.pid = storyboard.project["id"]
        self.directory = Path(storyboard.projects_root) / self.pid
        self._last = self._read_position()
        self._leave = None
        self._request = None
        self._writer = None
        self._closed = False
        self._poll = QTimer(self)
        self._poll.setInterval(3500)
        self._poll.timeout.connect(self._checkpoint)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.setInterval(8000)
        self._deadline.timeout.connect(self._timed_out)

    def _read_position(self):
        try:
            with (self.directory / "workspace.json").open(encoding="utf-8") as source:
                state = json.load(source)
            if isinstance(state, dict) and state.get("version") == 1 and state.get("project_id") == self.pid:
                return state
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            LOGGER.warning("Could not read workspace position; project=%s", self.pid, exc_info=True)
        return {}

    def restore_tabs(self):
        # Populate tabs before displaying the splitter. Local comic widgets can
        # then position themselves once, after Qt lays out their zoomed images.
        browser = self._last.get("browser")
        try:
            self.browser.restore_workspace(browser if isinstance(browser, dict) else {})
        except (TypeError, ValueError, OverflowError, KeyError):
            LOGGER.warning("Invalid browser position; project=%s", self.pid, exc_info=True)
            self.browser.restore_workspace({})
            self.report("浏览位置记录无效，已打开默认页")

    def start(self):
        if self._last.get("storyboard"):
            self.storyboard.restore_workspace_position(self._last["storyboard"])
        self._poll.start()

    @property
    def leaving(self):
        return self._leave is not None

    def finish(self, callback):
        """Capture final positions and edits, then call callback(error_message)."""
        if self._closed or self.leaving:
            return
        self._poll.stop()
        self._leave = callback
        try:
            self._final_storyboard = self.storyboard.workspace_position()
            self.splitter.setEnabled(False)
            self._document = deepcopy(self.storyboard.pending_exit_document())
            self._revision = self.storyboard._project_revision
        except Exception as exc:
            self._complete(str(exc), final=True)
            return
        # Drop an outstanding periodic browser callback. A write already on disk
        # runs to completion before the final capture begins.
        self._request = None
        self._deadline.stop()
        if self._writer is None:
            self._capture(final=True)

    def resume(self):
        self._leave = None
        self.splitter.setEnabled(True)
        self.storyboard.resume_editing()
        self._poll.start()

    def close(self):
        self._closed = True
        self._leave = None
        self._request = None
        self._poll.stop()
        self._deadline.stop()
        self.browser.close_workspace()

    def _checkpoint(self):
        if self._request is not None or self._writer is not None:
            return
        if not (self.browser.has_running_task() or self.storyboard.has_running_task()):
            self._capture(final=False)

    def _timed_out(self):
        self._request = None
        self._complete("浏览器读取位置超时，请重试", self.leaving)

    def _capture(self, final):
        token = self._request = object()
        self._deadline.start()

        def captured(browser):
            if self._closed or token is not self._request:
                return
            self._request = None
            self._deadline.stop()
            try:
                if not isinstance(browser, dict):
                    raise ValueError("无法读取浏览位置")
                position = {"version": 1, "project_id": self.pid, "browser": deepcopy(browser),
                            "storyboard": self._final_storyboard if final else self.storyboard.workspace_position()}
                if not final and position == self._last:
                    return
                writer = self._writer = _WorkspaceWriter(
                    self.directory, self._document if final else None, position, self,
                    revision=self._revision if final else None)

                def written():
                    self._writer = None
                    # A failed position save must not make a retry conflict with our own project write.
                    if writer.saved_revision:
                        self.storyboard._project_revision = writer.saved_revision
                    writer.deleteLater()
                    if not writer.error:
                        self._last = position
                    if not final and self.leaving:
                        self._capture(final=True)
                    else:
                        self._complete(writer.error, final)

                writer.finished.connect(written)
                writer.start()
            except Exception as exc:
                LOGGER.exception("Workspace position capture failed; project=%s", self.pid)
                self._complete(str(exc), final)

        try:
            self.browser.snapshot_workspace(captured)
        except Exception as exc:
            if self._request is token:
                self._request = None
                self._deadline.stop()
                self._complete(str(exc), final)

    def _complete(self, error, final):
        if final:
            callback = self._leave
            if error:
                self.resume()
            callback(error)
        elif error:
            self.report(f"工作位置保存失败：{error}")
