"""Local library backups. The current library stays open until the next launch."""
from datetime import datetime
from pathlib import Path
from time import monotonic
from zipfile import BadZipFile

from PyQt6.QtCore import QThread, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QVBoxLayout,
)

from engines.workspace_backup import create_backup, restore_backup, verify_backup


class _Cancelled(Exception):
    pass


class _BackupWorker(QThread):
    progress = pyqtSignal(str, int)

    def __init__(self, parent, operation, args):
        super().__init__(parent)
        self.operation, self.args = operation, args
        self.report = None
        self.error = ""
        self._last = ("", 0.0)

    def _progress(self, label, done, total):
        if self.isInterruptionRequested():
            raise _Cancelled()
        # Avoid queuing one Qt event per file or passing multi-GB counts as C ints.
        now = monotonic()
        if label != self._last[0] or now - self._last[1] >= .1:
            self._last = label, now
            self.progress.emit(label, min(1000, done * 1000 // total) if total else -1)

    def run(self):
        try:
            self.report = self.operation(*self.args, progress=self._progress)
        except _Cancelled:
            self.error = "操作已取消"
        except BadZipFile:
            self.error = "无法读取备份，请检查 ZIP 文件是否完整。"
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class BackupDialog(QDialog):
    def __init__(self, data_dir, parent=None):
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self.worker = None
        self.setWindowTitle("备份与恢复")
        self.setMinimumWidth(490)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        layout.addWidget(QLabel("当前作品库"))
        self.source = QLineEdit(str(self.data_dir))
        self.source.setAccessibleName("当前作品库")
        self.source.setReadOnly(True)
        self.source.setMinimumHeight(34)
        layout.addWidget(self.source)
        scope = QLabel("包含作品、历史、回收区及库内音色和剪映草稿。\n"
                       "外部文件、设置和浏览器资料需另存。备份未加密。")
        scope.setObjectName("muted")
        layout.addWidget(scope)

        def button(text, slot, row, primary=False):
            item = QPushButton(text)
            item.setMinimumHeight(36)
            item.setAutoDefault(False)
            if primary:
                item.setProperty("role", "primary")
            item.clicked.connect(slot)
            row.addWidget(item)
            return item

        row = QHBoxLayout()
        self.actions = [
            button("创建备份", self._create, row, True),
            button("校验备份", self._verify, row),
            button("恢复到新目录", self._restore, row),
        ]
        layout.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setStyleSheet("QProgressBar {border: 0; background: #384044;}"
                                    "QProgressBar::chunk {background: #9BD6BF;}")
        self.progress.setFixedHeight(5)
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.details = QPlainTextEdit()
        self.details.setStyleSheet("background: #1B1E21; border: 1px solid #424B50;")
        self.details.setReadOnly(True)
        self.details.setAccessibleName("操作详情")
        self.details.setMaximumHeight(145)
        self.details.hide()
        layout.addWidget(self.details)
        footer = QHBoxLayout()
        footer.addStretch()
        self.use_restored = button("选择恢复的作品库", self._select_restored, footer)
        self.use_restored.hide()
        self.close_button = button("关闭", self._close_or_cancel, footer)
        layout.addLayout(footer)

    @property
    def running(self):
        return self.worker is not None

    def _create(self):
        filename = datetime.now().strftime("漫创工坊备份-%Y%m%d-%H%M%S.zip")
        path, _ = QFileDialog.getSaveFileName(
            self, "另存为新备份", str(self.data_dir.parent / filename), "ZIP 备份 (*.zip)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self._start("备份", create_backup, self.data_dir, Path(path))

    def _pick_archive(self):
        return QFileDialog.getOpenFileName(self, "选择备份", "", "ZIP 备份 (*.zip)")[0]

    def _verify(self):
        path = self._pick_archive()
        if path:
            self._start("校验", verify_backup, Path(path))

    def _restore(self):
        path = self._pick_archive()
        if not path:
            return
        parent = QFileDialog.getExistingDirectory(self, "选择新作品库的存放位置", str(Path(path).parent))
        if not parent:
            return
        destination = Path(parent) / datetime.now().strftime("恢复的作品库-%Y%m%d-%H%M%S")
        try:
            inside = destination.resolve().is_relative_to(self.data_dir.resolve())
        except (OSError, RuntimeError) as exc:
            QMessageBox.warning(self, "无法检查恢复位置", str(exc))
            return
        if inside:
            QMessageBox.warning(self, "请选择其他位置", "请在当前作品库以外选择存放位置。")
            return
        answer = QMessageBox.question(
            self, "恢复到新目录", f"将备份恢复到以下新目录？当前作品库保持不变。\n"
                               f"恢复副本中的库外素材需重新关联。\n\n{destination}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self._start("恢复", restore_backup, Path(path), destination)

    def _start(self, name, operation, *args):
        if self.running:
            return
        self.name = name
        self.result_path = args[-1]
        for item in self.actions:
            item.setEnabled(False)
        self.use_restored.hide()
        self.details.hide()
        self.close_button.setText("取消")
        self._show_progress(f"正在{name}", -1)
        self.progress.show()
        self.worker = _BackupWorker(self, operation, args)
        self.worker.progress.connect(self._show_progress)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def _show_progress(self, label, value):
        if not self.close_button.isEnabled():
            return
        self.progress.setRange(0, 1000 if value >= 0 else 0)
        self.progress.setValue(max(value, 0))
        self.status.setText(f"{label}  {value // 10}%" if value >= 0 else label)

    def _finished(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.progress.hide()
        self.close_button.setEnabled(True)
        self.close_button.setText("关闭")
        for item in self.actions:
            item.setEnabled(True)
        report = worker.report
        if report is None:
            self.status.setText(worker.error)
            return
        details = [str(self.result_path)]
        summary = f"{self.name}完成 · {report.projects} 个工程 · {report.file_count} 个文件"
        for label, entries in (("缺失", report.missing), ("库外引用", report.external)):
            if entries:
                summary += f" · {label} {len(entries)} 项"
                details.extend([f"\n{label}", *entries])
        self.status.setText(summary)
        self.details.setPlainText("\n".join(details))
        self.details.show()
        self.use_restored.setVisible(worker.operation is restore_backup)

    def _select_restored(self):
        from desktop.data_location import choose_data_location
        if choose_data_location(self, str(self.data_dir), initial=str(self.result_path)):
            self.accept()

    def _close_or_cancel(self):
        if self.running:
            self.worker.requestInterruption()
            self.close_button.setEnabled(False)
            self.status.setText("正在取消")
        else:
            self.reject()

    def reject(self):
        if not self.running:
            super().reject()
