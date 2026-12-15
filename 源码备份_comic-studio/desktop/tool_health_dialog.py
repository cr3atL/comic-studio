"""Local component diagnostics. Only explicit file checks compute SHA-256."""
from pathlib import Path

from PyQt6.QtCore import QThread, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout,
)

import config
from engines.tool_health import (
    COMPONENTS, DIRECTORIES, check_tool_files, executable, read_ocr_manifest, read_tool_manifest,
)
from portable_update import UpdateError


_LABELS = {"ffmpeg_exe": "FFmpeg", "ffprobe_exe": "FFprobe", "realesrgan_exe": "超分程序",
           "realesrgan_models": "模型目录", "lama_worker_exe": "擦字程序", "lama_model_path": "擦字模型",
           "piper_exe": "配音程序", "piper_model": "语音模型", "fonts_dir": "字体目录", "ocr_dir": "OCR 模型"}


class _FileCheck(QThread):
    percent = pyqtSignal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self.result = None
        self.active = {}
        self.error = ""
        self.last = -1

    def _progress(self, done, total):
        value = done * 100 // total
        if value != self.last:
            self.last = value
            self.percent.emit(value)

    def run(self):
        try:
            from engines.tool_packages import GROUPS, active_directories, component_files
            manifest = read_tool_manifest()
            self.active = active_directories(config.BASE_DIR)
            files = read_ocr_manifest()
            for group in GROUPS:
                files.update(component_files(group, manifest))
            self.result = check_tool_files(config.BASE_DIR, files, deep=True,
                                           active=self.active,
                                           progress=self._progress, cancelled=self.isInterruptionRequested)
        except InterruptedError:
            pass
        except (ImportError, OSError, ValueError, UpdateError):
            self.error = "无法读取随包工具清单，请检查程序文件。"


class ToolHealthDialog(QDialog):
    settings_changed = pyqtSignal()

    def __init__(self, parent=None, *, install=None, rollback=None):
        super().__init__(parent)
        self.setWindowTitle("组件检查")
        self.resize(740, 565)
        self.worker = None
        self._closing = False
        self.groups = tuple(COMPONENTS)
        self.report = None
        self.active = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        def button(text, slot):
            item = QPushButton(text)
            item.setAutoDefault(False)
            item.setMinimumHeight(32)
            item.clicked.connect(slot)
            return item

        self.table = QTableWidget(len(self.groups), 4)
        self.table.setAccessibleName("工具状态")
        self.table.setAlternatingRowColors(True)
        self.table.setStyleSheet("""
            QTableWidget {
                background: #1B1E21; alternate-background-color: #22272A; color: #F1F5F2;
                border: 1px solid #424B50; selection-background-color: #365B51;
                selection-color: #FFFFFF; outline: none;
            }
            QHeaderView::section {
                background: #2E3539; color: #DCE7E4; border: 0;
                border-bottom: 1px solid #424B50; padding: 7px 8px;
            }
            QTableWidget::item {padding: 0 9px;}
        """)
        self.table.setHorizontalHeaderLabels(("组件", "当前来源", "运行文件", "官方文件校验"))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setMinimumSectionSize(31)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.currentCellChanged.connect(self._show_paths)
        layout.addWidget(self.table, 1)

        self.details = QLabel()
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details.setWordWrap(True)
        layout.addWidget(self.details)
        form = QGridLayout()
        self.rows = []
        for i in range(2):
            label, path = QLabel(), QLineEdit()
            path.setReadOnly(True)
            path.setMinimumHeight(32)
            browse = button("选择…", lambda _, index=i: self._choose(index))
            for column, widget in enumerate((label, path, browse)):
                form.addWidget(widget, i, column)
            self.rows.append((label, path, browse))
        form.setColumnStretch(1, 1)
        layout.addLayout(form)
        options = QHBoxLayout()
        self.reset = button("恢复自动检测", self._reset)
        options.addWidget(self.reset)
        options.addStretch()
        self.actions = []
        for text, action in (("安装组件包…", install), ("回退组件…", rollback)):
            if action is not None:
                item = button(text, lambda _, callback=action: self._component_action(callback))
                options.addWidget(item)
                self.actions.append(item)
        layout.addLayout(options)
        footer = QHBoxLayout()
        self.refresh_button = button("重新检查", self.refresh)
        self.verify = button("校验官方文件", self._verify)
        self.progress = QProgressBar()
        self.progress.setStyleSheet("QProgressBar {background: #1B1E21; border: 1px solid #424B50; "
                                    "text-align: center; color: white;} QProgressBar::chunk {background: #377962;}")
        self.progress.hide()
        footer.addWidget(self.refresh_button)
        footer.addWidget(self.verify)
        footer.addWidget(self.progress, 1)
        footer.addStretch()
        footer.addWidget(button("关闭", self.reject))
        layout.addLayout(footer)
        self.refresh()
        self.table.setCurrentCell(0, 0)

    @property
    def group(self):
        return self.groups[max(0, self.table.currentRow())]

    def refresh(self):
        self.report = None
        self._render()

    @staticmethod
    def _prefix(group):
        return "assets/ocr_models/" if group == "ocr" else f"tools/{group}/"

    def _issues(self, group):
        return [name for name, status in (self.report or {}).items()
                if name.startswith(self._prefix(group)) and status != "verified"]

    def _render(self):
        self.status = config.get_tool_status()
        for row, group in enumerate(self.groups):
            state = self.status["components"][group]
            count = len(self._issues(group))
            verified = "未校验"
            if self.report and any(name.startswith(self._prefix(group)) for name in self.report):
                verified = f"{count} 项异常" if count else "通过"
            origin = "自定义" if state.custom else ("独立包" if state.active else "随包")
            if group == "ocr":
                origin = "OCR 素材包"
            values = (COMPONENTS[group][0], origin,
                      "齐全" if state.ready else "需检查", verified)
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                if col:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, col, item)
        self._show_paths()

    def _show_paths(self):
        group = self.group
        keys = COMPONENTS[group][1]
        self.keys = keys or ("ocr_dir",)
        for i, (label, field, browse) in enumerate(self.rows):
            visible = i < len(self.keys)
            label.setVisible(visible)
            field.setVisible(visible)
            browse.setVisible(visible and bool(keys))
            browse.setEnabled(self.worker is None)
            if visible:
                key = self.keys[i]
                label.setText(_LABELS[key])
                field.setAccessibleName(label.text())
                browse.setAccessibleName("选择" + label.text())
                field.setText(self.status["settings"][key] if keys else self.status["ocr_dir"])
                field.setToolTip(field.text())
                field.setCursorPosition(0)
        self.reset.setEnabled(bool(keys) and self.worker is None)
        for item in self.actions:
            item.setEnabled(bool(keys) and self.worker is None)
        details = list(self.status["components"][group].issues)
        if group == "ocr" and details:
            details.insert(0, "请补装 OCR 素材包")
        problems = self._issues(group)
        if problems:
            reason = {"missing": "缺少", "modified": "内容变化", "unreadable": "无法读取"}
            source = "独立包" if group in self.active else "随包文件"
            details.append(source + reason[self.report[problems[0]]] + "  " + problems[0])
        self.details.setText("  ·  ".join(details))
        self.details.setVisible(bool(details))

    def _save(self, changes):
        try:
            config.save_settings(changes)
        except (OSError, ValueError):
            QMessageBox.warning(self, "未保存路径", "请检查设置文件权限和作品库连接。")
            return
        self.settings_changed.emit()
        self._render()

    def _choose(self, index):
        key = self.keys[index]
        current = Path(self.status["settings"][key])
        title = "选择" + _LABELS[key]
        if key in DIRECTORIES:
            chosen = QFileDialog.getExistingDirectory(self, title, str(current))
        else:
            pattern = {"piper_model": "*.onnx", "lama_model_path": "*.pt"}.get(key, "*.exe")
            chosen, _ = QFileDialog.getOpenFileName(self, title, str(current.parent), pattern)
        if not chosen:
            return
        if key.endswith("_exe") and not executable(Path(chosen)):
            QMessageBox.warning(self, title, "请选择有效的 Windows 程序。")
            return
        self._save({key: str(Path(chosen).absolute())})

    def _reset(self):
        self._save({key: "" for key in COMPONENTS[self.group][1]})

    def _component_action(self, callback):
        callback(self, self.group)
        self.refresh()
        self.settings_changed.emit()

    def _verify(self):
        if self.worker:
            self.worker.requestInterruption()
            return
        self.worker = _FileCheck(self)
        self.worker.percent.connect(self.progress.setValue)
        self.worker.finished.connect(self._finished)
        self.verify.setText("取消校验")
        self.refresh_button.setEnabled(False)
        self.progress.setValue(0)
        self.progress.show()
        self.refresh()
        self.worker.start()

    def _finished(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        if self._closing:
            super().reject()
            return
        self.verify.setText("校验官方文件")
        self.progress.hide()
        self.refresh_button.setEnabled(True)
        self.report = worker.result
        self.active = worker.active
        self._render()
        if worker.error:
            QMessageBox.warning(self, "校验未完成", worker.error)

    def reject(self):
        if self.worker:
            self._closing = True
            self.worker.requestInterruption()
            return
        super().reject()
