"""Explicit, local-only component activation from the diagnostics window."""
from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import QDialog, QFileDialog, QLabel, QMessageBox, QProgressBar, QVBoxLayout

from config import BASE_DIR
from engines.tool_health import COMPONENTS
from engines.tool_packages import install, rollback


class _Installer(QThread):
    progress = pyqtSignal(int, int)

    def __init__(self, group, package, parent):
        super().__init__(parent)
        self.group = group
        self.package = package
        self.error = ""

    def run(self):
        try:
            install(BASE_DIR, self.group, self.package, progress=self.progress.emit)
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class _Progress(QDialog):
    def reject(self):
        if not self.worker.isRunning():
            super().reject()

    def update_progress(self, current, total):
        self.bar.setMaximum(total)
        self.bar.setValue(current)

    def __init__(self, parent, group, package):
        super().__init__(parent)
        self.setWindowTitle(COMPONENTS[group][0])
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("正在校验并安装组件…"))
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        layout.addWidget(self.bar)
        self.setMinimumWidth(340)
        self.worker = _Installer(group, package, self)
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.accept)


def install_component(dialog, group):
    package, _ = QFileDialog.getOpenFileName(dialog, "安装 " + COMPONENTS[group][0], "", "组件包 (*.zip)")
    if not package:
        return
    window = _Progress(dialog, group, package)
    window.worker.start()
    window.exec()
    window.worker.wait()
    if window.worker.error:
        QMessageBox.warning(dialog, "安装失败", window.worker.error)
    else:
        QMessageBox.information(dialog, "安装完成", "组件已启用。自定义路径仍优先。")
    window.deleteLater()


def rollback_component(dialog, group):
    if QMessageBox.question(dialog, "回退组件", f"停用 {COMPONENTS[group][0]} 独立包并恢复原路径？",
                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                            QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
        return
    try:
        rollback(BASE_DIR, group)
    except Exception as exc:
        QMessageBox.warning(dialog, "无法回退", str(exc))
