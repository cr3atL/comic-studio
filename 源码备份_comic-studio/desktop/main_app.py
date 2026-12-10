import os
import sys
import logging
import hashlib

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
from config import BASE_DIR, load_settings, get_tool_status
from comicstudio_version import APP_VERSION

if __name__ == "__main__":
    if "--version" in sys.argv:
        print(APP_VERSION)
        sys.exit(0)
    initialize(BASE_DIR, debug="--debug" in sys.argv)

from PyQt6.QtCore import Qt, QEvent, qInstallMessageHandler
from PyQt6.QtGui import QShortcut, QKeySequence, QFont
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QMainWindow,
    QSplitter,
    QStatusBar,
    QLabel,
    QPushButton,
    QMenu,
)

from desktop.browser_pane import BrowserPane
from desktop.storyboard_pane import StoryboardPane


class ComicStudioMainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"漫创工坊 ComicStudio {APP_VERSION} — 漫画创作工具")
        self.resize(1520, 900)

        cfg = load_settings()
        profile_dir = os.path.join(cfg["data_dir"], "browser_profile")

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setHandleWidth(4)
        self.splitter.setStyleSheet("QSplitter::handle{background:#cbd5e1;}")

        self.storyboard_pane = StoryboardPane(self)
        self.browser_pane = BrowserPane(profile_dir, self, import_batch=self.storyboard_pane.receive_batch_images)

        self.splitter.addWidget(self.browser_pane)
        self.splitter.addWidget(self.storyboard_pane)
        self.splitter.setSizes([760, 760])
        self.setCentralWidget(self.splitter)

        # 联动信号：左侧截图/自动滚屏批量切格 -> 直接落入右侧分镜表
        self.browser_pane.screenshot_captured.connect(self.storyboard_pane.receive_screenshot)
        self.browser_pane.status_message.connect(self._show_status)
        self.storyboard_pane.request_snip_on_left.connect(self._trigger_snip)
        self.storyboard_pane.toggle_left_pane.connect(self._toggle_left_pane)
        self.storyboard_pane.status_message.connect(self._show_status)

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

        # 底部状态栏（显示本地 AI 引擎就绪状态）
        st = get_tool_status()
        sb = QStatusBar(self)
        self.setStatusBar(sb)
        self.lbl_msg = QLabel("就绪 · F3 智能吸格 ｜ F2 自由框选 ｜ F4 译当前屏 ｜ F6 一键存整话(喂AI)")
        self.lbl_msg.setStyleSheet("color:#0f172a;")
        sb.addWidget(self.lbl_msg, 1)

        engine_txt = (
            f"LaMa擦字:{'✅' if st['lama_ready'] else '❌'}  "
            f"Real-ESRGAN超分:{'✅' if st['realesrgan_ready'] else '❌'}  "
            f"FFmpeg:{'✅' if st.get('ffmpeg_ready') else '❌'}  "
            f"离线配音:{'✅' if st.get('piper_ready') else '❌'}  "
            f"剪映草稿:{'✅' if st['jianying_dir_exists'] else '⚠️'}"
        )
        lbl_eng = QLabel(engine_txt)
        lbl_eng.setStyleSheet("color:#0d9488;font-weight:bold;padding-right:8px;")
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

        self._left_hidden = False

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.KeyPress and self.isActiveWindow():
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
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.start_snip()
        self._show_status("✂ 框选截图模式已开启：按住左键在左侧漫画上拖框，松手即存入右侧当前行（ESC / 右键取消）")

    def _trigger_smart_snap(self):
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.start_smart_snap()

    def _trigger_kanfan_once(self):
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.translate_current_screen(force=True)

    def _trigger_save_chapter(self):
        if self._left_hidden:
            self._toggle_left_pane()
        self.browser_pane.start_save_chapter()

    def _toggle_left_pane(self):
        self._left_hidden = not self._left_hidden
        self.browser_pane.setVisible(not self._left_hidden)

    def _show_status(self, msg):
        self.lbl_msg.setText(msg)

    def _toggle_debug_logging(self, enabled):
        LOGGER.setLevel(logging.DEBUG if enabled else logging.INFO)
        LOGGER.info("Debug logging changed from the desktop; enabled=%s", enabled)
        self._show_status("已开启详细日志" if enabled else "已恢复普通日志")

    def closeEvent(self, event):
        if self.storyboard_pane.has_running_task() or self.browser_pane.has_running_task():
            self._show_status("请等待当前后台任务结束后关闭")
            event.ignore()
            return
        if not self.storyboard_pane.flush_pending_save():
            event.ignore()
            return
        self.browser_pane.cancel_active_capture_if_any()
        super().closeEvent(event)


def main():
    if "--diagnostics-check" in sys.argv:
        import numpy as np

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

    data_dir = os.path.normcase(os.path.realpath(load_settings()["data_dir"]))
    location = hashlib.sha256(os.fsencode(data_dir)).hexdigest()[:16]
    instance_key = f"ComicStudio_SingleInstance_{location}"
    probe = QLocalSocket()
    probe.connectToServer(instance_key)
    if probe.waitForConnected(250):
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
        QWidget { color: #1e293b; font-family: "Microsoft YaHei", "Segoe UI", sans-serif; }
        QPushButton {
            background: #f8fafc;
            border: 1px solid #d1d5db;
            border-radius: 5px;
            padding: 4px 10px;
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
        QStatusBar {
            background: #f8fafc;
            border-top: 1px solid #e2e8f0;
            font-size: 11.5px;
        }
        """
    )
    win = ComicStudioMainWindow()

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
