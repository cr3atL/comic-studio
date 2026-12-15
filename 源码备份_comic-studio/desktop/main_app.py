import os
import sys
import logging
import hashlib
from pathlib import Path

# 必须在导入 PyQt6.QtWebEngineWidgets 之前设置！
# 修复 Chromium 140 / QtWebEngine 在 Windows 下渲染 900x16000 超高条漫长图时
# 触发 D3D11 GPU 光栅化纹理上限导致黑屏与显存飙升卡顿的 Bug，同时释放显存给本地 Ollama 翻译模型。
_cur_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
for _flag in ("--disable-gpu-rasterization", "--disable-accelerated-2d-canvas"):
    if _flag not in _cur_flags:
        _cur_flags = (_cur_flags + " " + _flag).strip()
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = _cur_flags

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from diagnostics import LOGGER, initialize, open_log_folder, qt_message
from config import BASE_DIR, get_tool_status
from comicstudio_version import APP_VERSION

if __name__ == "__main__":
    if "--version" in sys.argv:
        print(APP_VERSION)
        sys.exit(0)

from PyQt6.QtCore import Qt, QEvent, QTimer, pyqtSignal, qInstallMessageHandler
from PyQt6.QtGui import QShortcut, QKeySequence, QFont
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QMainWindow,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QSizePolicy,
    QLabel,
    QMessageBox,
    QPushButton,
    QMenu,
)

from desktop.data_location import TRIAL_ENV, prepare_startup_location
from desktop.lobby_pane import LobbyPane
from desktop.browser_pane import BrowserPane
from desktop.storyboard_pane import StoryboardPane
from desktop.workspace_session import WorkspaceSession
from desktop.update_controller import UpdateController


class ComicStudioMainWindow(QMainWindow):
    startup_ready = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"漫创工坊 ComicStudio {APP_VERSION} — 漫画创作工具")
        self.resize(1520, 900)

        self.stack = QStackedWidget(self)
        self.lobby_pane = LobbyPane(self)
        self.stack.addWidget(self.lobby_pane)
        self.setCentralWidget(self.stack)
        self.storyboard_pane = None
        self.browser_pane = None
        self.workspace = None
        self._update_request = None
        self.updater = None
        self._exiting = False
        self._startup_checked = False
        self._split_sizes = [720, 800]
        self.lobby_pane.open_project_requested.connect(self._enter_project)
        self.lobby_pane.status_message.connect(self._show_status)

        # 全局快捷键：F1 / F2 / Alt+S 自由框选，F3 智能吸格点截（使用 ApplicationShortcut + 全局事件过滤，防止被内置浏览器吞键）
        for seq in ("F1", "F2", "Alt+S"):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            sc.activated.connect(self._trigger_snip)
        sc_snap = QShortcut(QKeySequence("F3"), self)
        sc_snap.setContext(Qt.ShortcutContext.ApplicationShortcut)
        sc_snap.activated.connect(self._trigger_smart_snap)
        sc_trans = QShortcut(QKeySequence("F4"), self)
        sc_trans.setContext(Qt.ShortcutContext.ApplicationShortcut)
        sc_trans.activated.connect(self._trigger_kanfan_once)
        for seq in ("F6", "Ctrl+Shift+S"):
            sc_save = QShortcut(QKeySequence(seq), self)
            sc_save.setContext(Qt.ShortcutContext.ApplicationShortcut)
            sc_save.activated.connect(self._trigger_save_chapter)
        QApplication.instance().installEventFilter(self)

        # 工作台状态栏
        st = get_tool_status()
        sb = QStatusBar(self)
        sb.setFixedHeight(26)
        self.setStatusBar(sb)
        self.lbl_msg = QLabel("就绪")
        self.lbl_msg.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_msg.setStyleSheet("padding-left:6px;font-size:12px;")
        sb.addWidget(self.lbl_msg, 1)

        def _dot(ok):
            return f'<span style="color:{"#047857" if ok else "#b45309"};">●</span>'

        engine_txt = (
            f"{_dot(st.get('ocr_ready'))} OCR秒翻   "
            f"{_dot(st['lama_ready'])} LaMa擦字   "
            f"{_dot(st['realesrgan_ready'])} 4x超分   "
            f"{_dot(st.get('ffmpeg_ready'))} FFmpeg   "
            f"{_dot(st.get('piper_ready'))} 离线配音   "
            f"{_dot(st['jianying_dir_exists'])} 剪映草稿"
        )
        lbl_eng = QLabel(engine_txt)
        lbl_eng.setStyleSheet("color:#475569;font-size:12px;padding-right:10px;")
        sb.addPermanentWidget(lbl_eng)
        log_button = QPushButton("日志")
        log_button.setToolTip("打开本机诊断日志目录")
        log_menu = QMenu(log_button)
        log_menu.addAction("打开日志目录", open_log_folder)
        debug_action = log_menu.addAction("详细日志")
        debug_action.setCheckable(True)
        log_menu.aboutToShow.connect(lambda: debug_action.setChecked(LOGGER.isEnabledFor(logging.DEBUG)))
        debug_action.triggered.connect(self._toggle_debug_logging)
        log_button.setMenu(log_menu)
        sb.addPermanentWidget(log_button)
        self._workspace_status_tools = (lbl_eng, log_button)
        self._style_status_bar(workspace=False)

        self._left_hidden = False
        sb.hide()
        self._lobby_status_timer = QTimer(self)
        self._lobby_status_timer.setSingleShot(True)
        self._lobby_status_timer.timeout.connect(lambda: sb.setVisible(self.workspace is not None))

    def _style_status_bar(self, *, workspace):
        background, border, text = (("#f8fafc", "#cbd5e1", "#334155") if workspace
                                    else ("#212528", "#394245", "#e8ecea"))
        self.statusBar().setStyleSheet(
            f"QStatusBar{{background:{background};border-top:1px solid {border};}}"
            f"QStatusBar QLabel{{color:{text};background:transparent;}}"
            "QStatusBar::item{border:none;}")
        for widget in self._workspace_status_tools:
            widget.setVisible(workspace)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._startup_checked:
            self._startup_checked = True
            QTimer.singleShot(0, self._confirm_startup)

    def _confirm_startup(self):
        try:
            if QApplication.applicationVersion() != APP_VERSION:
                raise ValueError("应用版本不一致")
            with os.scandir(self.lobby_pane.projects_root) as entries:
                next(entries, None)
        except (OSError, ValueError) as exc:
            LOGGER.error("Startup check failed: %s", exc)
            self._show_status(f"启动检查失败：{exc}")
            return
        self.startup_ready.emit()

    def _open_workspace(self, pid):
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setHandleWidth(4)
        splitter.setStyleSheet(
            "QSplitter::handle{background:#cbd5e1;}"
            "QComboBox::drop-down{subcontrol-origin:padding;subcontrol-position:top right;width:22px;border:none;}"
            "QComboBox::down-arrow{image:url(:/qt-project.org/styles/commonstyle/images/arrow-down-16.png);"
            "width:10px;height:10px;}"
        )
        browser = None
        try:
            board = StoryboardPane(splitter, autoload=False)
            board.status_message.connect(self._show_status)
            if not board.open_project_by_id(pid):
                splitter.deleteLater()
                self.lobby_pane.refresh_projects()
                return False
            data_dir = board.cfg["data_dir"]
            profile_dir = str(Path(data_dir) / "browser_profiles" / pid)
            browser = BrowserPane(profile_dir, splitter, import_batch=board.receive_batch_images,
                                  data_dir=data_dir, project_id=pid)
            splitter.insertWidget(0, browser)
            splitter.addWidget(board)
            session = WorkspaceSession(board, browser, splitter, self._show_status)
            session.restore_tabs()
        except Exception as exc:
            LOGGER.exception("Could not open workspace; project=%s", pid)
            if browser:
                browser.close_workspace()
            splitter.deleteLater()
            self._show_status(f"打开工作区失败：{exc}")
            return False

        self._dispose_workspace()
        self.workspace = session
        self.splitter, self.storyboard_pane, self.browser_pane = splitter, board, browser
        board.return_to_lobby.connect(self._return_to_lobby)
        board.project_switch_requested.connect(self._enter_project)
        board.request_snip_on_left.connect(self._trigger_snip)
        board.toggle_left_pane.connect(self._toggle_left_pane)
        self.lobby_pane.translator_settings_changed.connect(browser.reload_translator_settings)
        browser.screenshot_captured.connect(board.receive_screenshot)
        browser.status_message.connect(self._show_status)
        self._lobby_status_timer.stop()
        self._style_status_bar(workspace=True)
        self.statusBar().show()
        self.stack.addWidget(splitter)
        self.stack.setCurrentWidget(splitter)
        splitter.setSizes(self._split_sizes)
        browser.setVisible(not self._left_hidden)
        self._show_status("就绪")
        session.start()
        return True

    def _dispose_workspace(self):
        if self.workspace is None:
            return
        if not self._left_hidden and all(self.splitter.sizes()):
            self._split_sizes = self.splitter.sizes()
        self.workspace.close()
        self.stack.removeWidget(self.splitter)
        self.splitter.deleteLater()
        self.workspace = self.storyboard_pane = self.browser_pane = self.splitter = None

    def _enter_project(self, pid):
        if self._update_request is not None:
            return
        if self.workspace is None:
            self._open_workspace(pid)
            return
        if self.workspace.pid != pid:
            def switch():
                if not self._open_workspace(pid):
                    self.workspace.resume()
            self._save_then(switch)

    def has_running_task(self):
        if getattr(self.lobby_pane, "backup_running", False):
            return True
        modal = QApplication.activeModalWidget()
        while modal:
            if modal is self.stack:
                return True
            modal = modal.parentWidget()
        return bool(self.workspace and (self.workspace.leaving or self.storyboard_pane.has_running_task()
                                        or self.browser_pane.has_running_task()))

    def _save_then(self, action, on_error=None):
        if self.has_running_task():
            self._show_status("请等待当前任务完成")
            return
        if self.workspace is None:
            action()
            return

        def saved(error):
            if not error and (self.browser_pane.has_running_task() or self.storyboard_pane.has_running_task()):
                self.workspace.resume()
                error = "请等待当前任务完成"
            if error:
                self._show_status(f"工作区未关闭：{error}")
                if on_error:
                    on_error(error)
            else:
                action()

        self.workspace.finish(saved)

    def _return_to_lobby(self):
        if self._update_request is not None:
            return
        def show_lobby():
            self._dispose_workspace()
            self.stack.setCurrentWidget(self.lobby_pane)
            self.lobby_pane.refresh_projects()
            self._style_status_bar(workspace=False)
            self.statusBar().hide()
        self._save_then(show_lobby)

    def connect_updates(self):
        self.updater = UpdateController(
            self, self.lobby_pane, self.has_running_task, self._save_for_install,
            self._quit_for_install,
            lambda: self.browser_pane.owned_process_ids() if self.browser_pane else (),
            handoff_failed=self._resume_after_install_error,
        )

    def _save_for_install(self, done):
        if self.has_running_task():
            done("请等待当前任务完成")
            return
        self._update_request = done
        self.stack.setEnabled(False)
        self._save_then(lambda: done(""), done)

    def _resume_after_install_error(self):
        self._update_request = None
        self.stack.setEnabled(True)
        if self.workspace:
            self.workspace.resume()

    def _quit_for_install(self):
        self._dispose_workspace()
        self._exiting = True
        self.close()

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Type.KeyPress and self.isActiveWindow()
                and self.workspace and not self.workspace.leaving and self.stack.isEnabled()):
            if event.key() in (Qt.Key.Key_F1, Qt.Key.Key_F2):
                self._trigger_snip()
                return True
            if event.key() == Qt.Key.Key_F3:
                self._trigger_smart_snap()
                return True
            if event.key() == Qt.Key.Key_F4:
                self._trigger_kanfan_once()
                return True
            if event.key() == Qt.Key.Key_F6:
                self._trigger_save_chapter()
                return True
            if event.key() == Qt.Key.Key_Escape:
                if self.browser_pane.cancel_active_capture_if_any():
                    return True
        return super().eventFilter(obj, event)

    def _trigger_snip(self):
        if not self.workspace or self.workspace.leaving or not self.stack.isEnabled():
            return
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.start_snip()
        self._show_status("✂ 框选截图模式已开启：按住左键在左侧漫画上拖框，松手即存入右侧当前行（ESC / 右键取消）")

    def _trigger_smart_snap(self):
        if not self.workspace or self.workspace.leaving or not self.stack.isEnabled():
            return
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.start_smart_snap()

    def _trigger_kanfan_once(self):
        if not self.workspace or self.workspace.leaving or not self.stack.isEnabled():
            return
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.translate_current_screen(force=True)

    def _trigger_save_chapter(self):
        if not self.workspace or self.workspace.leaving or not self.stack.isEnabled():
            return
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.start_save_chapter()

    def _toggle_left_pane(self):
        self._left_hidden = not self._left_hidden
        self.browser_pane.setVisible(not self._left_hidden)

    def _show_status(self, msg):
        self.lbl_msg.setText(msg)
        if self.workspace is None:
            self.statusBar().show()
            self._lobby_status_timer.start(5000)

    def _toggle_debug_logging(self, enabled):
        LOGGER.setLevel(logging.DEBUG if enabled else logging.INFO)
        LOGGER.info("Debug logging changed from the desktop; enabled=%s", enabled)
        self._show_status("已开启详细日志" if enabled else "已恢复普通日志")

    def closeEvent(self, event):
        if getattr(self.lobby_pane, "backup_running", False):
            self._show_status("请等待备份完成或取消备份后再退出")
            event.ignore()
            return
        if (not self._exiting and self.workspace is None and self.updater
                and (self.updater.must_finish_before_exit or self.updater.phase == "prepare")):
            self._show_status("正在更新，请等待更新完成")
            event.ignore()
            return
        if self._exiting or (self.workspace is None and self._update_request is None):
            super().closeEvent(event)
            return
        event.ignore()
        if self.workspace and self._update_request is None:
            self._return_to_lobby()


def _startup_error(exc):
    LOGGER.error("Startup directory check failed: %s", exc)
    if TRIAL_ENV not in os.environ:
        QMessageBox.critical(None, "无法启动漫创工坊", str(exc))
    return 1


def main():
    if "--diagnostics-check" in sys.argv and TRIAL_ENV not in os.environ:
        import numpy as np

        initialize(BASE_DIR, debug="--debug" in sys.argv)
        median = np.median(np.array([3, 1, 2], dtype=np.float32))
        LOGGER.info("Scroll slicer runtime check; numpy_median=%.1f", median)
        status = get_tool_status()
        LOGGER.info("Diagnostics check completed; version=%s readiness=%s", APP_VERSION, {
            key: value for key, value in status.items() if isinstance(value, bool)
        })
        return 0

    qInstallMessageHandler(qt_message)
    app = QApplication([arg for arg in sys.argv if arg != "--debug"])
    app.setApplicationVersion(APP_VERSION)

    try:
        selected = prepare_startup_location()
        if selected is None:
            return 0
        if __name__ == "__main__":
            # 诊断日志也会创建 data 目录，须在目录检查后再初始化。
            initialize(BASE_DIR, debug="--debug" in sys.argv)
    except (OSError, ValueError) as exc:
        return _startup_error(exc)
    data_dir = os.path.normcase(os.path.realpath(selected))
    location = hashlib.sha256(os.fsencode(data_dir)).hexdigest()[:16]
    instance_key = f"ComicStudio_SingleInstance_{location}"
    probe = QLocalSocket()
    probe.connectToServer(instance_key)
    if probe.waitForConnected(250):
        if TRIAL_ENV in os.environ:
            probe.disconnectFromServer()
            return 1
        try:
            probe.write(b"DEBUG" if "--debug" in sys.argv else b"ACTIVATE")
            probe.flush()
            probe.waitForBytesWritten(250)
        except Exception:
            LOGGER.exception("Could not notify the running window")
        probe.disconnectFromServer()
        return 0

    QLocalServer.removeServer(instance_key)
    ipc_server = QLocalServer(app)
    if not ipc_server.listen(instance_key):
        LOGGER.warning("Single-instance listener failed: %s", ipc_server.errorString())
        return 1

    app.setFont(QFont("Microsoft YaHei", 9))
    app.setStyleSheet(
        """
        QMainWindow { background: #ffffff; }
        QWidget { color: #1e293b; font-family: "Microsoft YaHei", "Segoe UI Emoji", "Segoe UI Symbol", "Segoe UI", sans-serif; }
        QPushButton {
            background: #f8fafc;
            border: 1px solid #d1d5db;
            border-radius: 5px;
            padding: 3px 8px;
            color: #334155;
        }
        QPushButton:hover { background: #f1f5f9; border-color: #94a3b8; }
        QPushButton:pressed { background: #e2e8f0; }
        QLineEdit, QComboBox {
            background: #ffffff;
            border: 1px solid #d1d5db;
            border-radius: 5px;
            padding: 4px 8px;
            selection-background-color: #0ea5e9;
        }
        QLineEdit:focus, QComboBox:focus { border-color: #0ea5e9; }
        QComboBox::drop-down { border: none; width: 18px; }
        QMenu {
            background: #ffffff;
            border: 1px solid #cbd5e1;
            border-radius: 6px;
            padding: 4px;
        }
        QMenu::item { padding: 6px 18px; border-radius: 4px; }
        QMenu::item:selected { background: #e0f2fe; color: #0369a1; }
        QTabWidget::pane { border: 1px solid #e2e8f0; background: #ffffff; border-radius: 4px; }
        QTabBar::tab {
            background: #f1f5f9;
            color: #475569;
            padding: 5px 12px;
            border: 1px solid #e2e8f0;
            border-bottom: none;
            border-top-left-radius: 5px;
            border-top-right-radius: 5px;
            margin-right: 2px;
            font-size: 11.5px;
        }
        QTabBar::tab:selected {
            background: #ffffff;
            color: #0f172a;
            font-weight: bold;
        }
        QScrollBar:vertical {
            background: transparent;
            width: 8px;
            margin: 2px;
        }
        QScrollBar::handle:vertical {
            background: #cbd5e1;
            border-radius: 4px;
            min-height: 30px;
        }
        QScrollBar::handle:vertical:hover { background: #94a3b8; }
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        QScrollBar:horizontal {
            background: transparent;
            height: 8px;
            margin: 2px;
        }
        QScrollBar::handle:horizontal {
            background: #cbd5e1;
            border-radius: 4px;
            min-width: 30px;
        }
        QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }
        """
    )
    try:
        win = ComicStudioMainWindow()
        win.connect_updates()
    except (OSError, ValueError) as exc:
        ipc_server.close()
        return _startup_error(exc)

    def _on_second_instance():
        sock = ipc_server.nextPendingConnection()
        if sock:
            if sock.bytesAvailable() or sock.waitForReadyRead(250):
                if bytes(sock.readAll()) == b"DEBUG":
                    LOGGER.setLevel(logging.DEBUG)
                    LOGGER.info("Debug logging enabled by the diagnostic launcher")
            sock.close()
        win.setWindowState((win.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowMaximized)
        win.show()
        win.raise_()
        win.activateWindow()

    ipc_server.newConnection.connect(_on_second_instance)
    win.showMaximized()
    LOGGER.info("Desktop window ready")
    code = app.exec()
    LOGGER.info("Desktop closed; exit_code=%d", code)
    return code

if __name__ == "__main__":
    sys.exit(main())
