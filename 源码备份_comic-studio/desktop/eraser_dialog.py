import os
import tempfile
import uuid
from PyQt6.QtCore import QBuffer, QIODevice, Qt, QPoint, QThread, pyqtSignal
from PyQt6.QtGui import QUndoCommand, QUndoStack, QKeySequence, QPixmap, QPainter, QPen, QColor, QImage
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolButton,
    QSlider,
    QMessageBox,
    QScrollArea,
    QWidget,
)
from config import lama_command, load_settings
from desktop.ai_workers import run_inpaint
from desktop.tool_dialog_theme import ToolComboBox, apply_tool_theme, set_state
from diagnostics import LOGGER


class _InpaintThread(QThread):
    done = pyqtSignal(str, str)
    fail = pyqtSignal(str)

    def __init__(self, img_path, mask_png, out_path, engine):
        super().__init__()
        self.img_path = img_path
        self.mask_png = mask_png
        self.out_path = out_path
        self.engine = engine

    def run(self):
        try:
            used = run_inpaint(self.img_path, self.mask_png, self.out_path, self.engine)
            self.done.emit(self.out_path, used)
        except Exception as e:
            LOGGER.exception("Manual image inpainting failed")
            self.fail.emit(str(e))


class _MaskEdit(QUndoCommand):
    def __init__(self, canvas, label, before, after):
        super().__init__(label)
        self.canvas = canvas
        self.before = before
        self.after = after

    def undo(self):
        self.canvas.restore(self.before)

    def redo(self):
        self.canvas.restore(self.after)


class _MaskCanvas(QWidget):
    def __init__(self, image_path):
        super().__init__()
        self.image_path = image_path
        self.history = QUndoStack(self)
        self.history.setUndoLimit(50)
        self.base_pixmap = QPixmap(image_path)
        if self.base_pixmap.isNull():
            raise OSError(f"无法打开待擦除的图片，请检查文件是否完整：{image_path}")
        self.img_w = self.base_pixmap.width()
        self.img_h = self.base_pixmap.height()
        # 限制弹窗显示最大宽度为 780px，保持等比缩放
        self.scale = min(1.0, 780.0 / max(1, self.img_w), 580.0 / max(1, self.img_h))
        self.disp_w = max(100, int(self.img_w * self.scale))
        self.disp_h = max(100, int(self.img_h * self.scale))
        self.setFixedSize(self.disp_w, self.disp_h)
        self.setCursor(Qt.CursorShape.CrossCursor)

        self.brush_size = 28
        self.strokes = []
        self.drawing = False

    def paintEvent(self, event):
        p = QPainter(self)
        p.drawPixmap(0, 0, self.disp_w, self.disp_h, self.base_pixmap)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for size, pts in self.strokes:
            if not pts:
                continue
            pen = QPen(QColor(239, 68, 68, 160), size * self.scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            if len(pts) == 1:
                p.drawPoint(int(pts[0].x() * self.scale), int(pts[0].y() * self.scale))
            else:
                for i in range(len(pts) - 1):
                    p.drawLine(
                        int(pts[i].x() * self.scale),
                        int(pts[i].y() * self.scale),
                        int(pts[i + 1].x() * self.scale),
                        int(pts[i + 1].y() * self.scale),
                    )

    def _to_img_pt(self, pos):
        return QPoint(int(pos.x() / self.scale), int(pos.y() / self.scale))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drawing = True
            self.strokes.append((self.brush_size, [self._to_img_pt(event.position())]))
            self.update()

    def mouseMoveEvent(self, event):
        if self.drawing and self.strokes:
            self.strokes[-1][1].append(self._to_img_pt(event.position()))
            self.update()

    def mouseReleaseEvent(self, event):
        if self.drawing:
            self.drawing = False
            after = (self.image_path, self.strokes.copy())
            before = (self.image_path, self.strokes[:-1])
            self.history.push(_MaskEdit(self, "涂抹", before, after))

    def restore(self, state):
        path, strokes = state
        if path != self.image_path:
            self.image_path = path
            self.base_pixmap = QPixmap(path)
        self.strokes = list(strokes)
        self.update()

    def clear(self):
        if self.strokes:
            self.change_image(self.image_path, "清空蒙版")

    def change_image(self, path, label):
        self.history.push(_MaskEdit(self, label, (self.image_path, self.strokes.copy()), (path, [])))

    def mask_png(self):
        mask = QImage(self.img_w, self.img_h, QImage.Format.Format_Grayscale8)
        mask.fill(0)
        p = QPainter(mask)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for size, pts in self.strokes:
            if not pts:
                continue
            pen = QPen(QColor(255, 255, 255), size, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            if len(pts) == 1:
                p.drawPoint(pts[0])
            else:
                for i in range(len(pts) - 1):
                    p.drawLine(pts[i], pts[i + 1])
        p.end()
        buffer = QBuffer()
        if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not mask.save(buffer, "PNG"):
            raise OSError("无法生成擦除蒙版，请检查图片尺寸和可用内存。")
        return bytes(buffer.data())


class EraserDialog(QDialog):
    def __init__(self, image_path, parent=None):
        super().__init__(parent)
        self.image_path = image_path
        self.applied = False
        self.setWindowTitle("擦除文字与水印")
        apply_tool_theme(self, 860, 700)
        self._busy = False
        self._thread = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        self.toolbar = QWidget()
        bar = QHBoxLayout(self.toolbar)
        bar.setContentsMargins(0, 0, 0, 0)

        bar.addWidget(QLabel("引擎"))
        self.cmb_engine = ToolComboBox()
        self.cmb_engine.setAccessibleName("擦除引擎")
        self.cmb_engine.addItem("LaMa 修复", "lama")
        self.cmb_engine.addItem("OpenCV 快速修补", "fast")
        if not lama_command(load_settings()):
            self.cmb_engine.setCurrentIndex(self.cmb_engine.findData("fast"))
            self.cmb_engine.model().item(0).setEnabled(False)
            self.cmb_engine.setToolTip("LaMa 组件缺失或损坏。请补齐 tools/lama_worker 和 tools/lama_model 后重新打开擦除窗口。")
        bar.addWidget(self.cmb_engine)

        bar.addSpacing(10)
        bar.addWidget(QLabel("画笔"))
        self.sld_brush = QSlider(Qt.Orientation.Horizontal)
        self.sld_brush.setAccessibleName("画笔大小")
        self.sld_brush.setRange(8, 120)
        self.sld_brush.setValue(28)
        self.sld_brush.setMaximumWidth(160)
        self.lbl_brush = QLabel("28px")
        self.sld_brush.valueChanged.connect(self._on_brush)
        bar.addWidget(self.sld_brush)
        bar.addWidget(self.lbl_brush)
        bar.addStretch()
        lay.addWidget(self.toolbar)

        self.canvas = _MaskCanvas(image_path)
        self._versions = tempfile.TemporaryDirectory(prefix=".erase-", dir=os.path.dirname(image_path))
        scroll = QScrollArea()
        scroll.setObjectName("imageArea")
        scroll.viewport().setObjectName("imageViewport")
        scroll.setWidget(self.canvas)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(scroll, 1)

        self.lbl_status = QLabel("按住鼠标左键涂抹需要擦除的区域。")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)

        self.edit_tools = QWidget()
        edit_layout = QHBoxLayout(self.edit_tools)
        edit_layout.setContentsMargins(0, 0, 0, 0)
        self.history_actions = []
        for action, shortcuts in (
            (self.canvas.history.createUndoAction(self, "撤销"), ["Ctrl+Z"]),
            (self.canvas.history.createRedoAction(self, "重做"), ["Ctrl+Y", "Ctrl+Shift+Z"]),
        ):
            action.setShortcuts([QKeySequence(s) for s in shortcuts])
            self.history_actions.append(action)
            action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            self.addAction(action)
            button = QToolButton(self.edit_tools)
            button.setDefaultAction(action)
            edit_layout.addWidget(button)
        btn_clear = QPushButton("清空")
        self.btn_run = QPushButton("执行擦除")
        self.btn_run.setObjectName("primary")
        btn_close = QPushButton("完成")
        edit_layout.addWidget(btn_clear)
        edit_layout.addStretch()
        edit_layout.addWidget(self.btn_run)
        edit_layout.addWidget(btn_close)
        lay.addWidget(self.edit_tools)

        btn_clear.clicked.connect(self.canvas.clear)
        self.btn_run.clicked.connect(self._run_inpaint)
        btn_close.clicked.connect(self.accept)

    def _set_busy(self, busy):
        self._busy = busy
        self.toolbar.setEnabled(not busy)
        self.edit_tools.setEnabled(not busy)
        self.canvas.setEnabled(not busy)
        self.history_actions[0].setEnabled(not busy and self.canvas.history.canUndo())
        self.history_actions[1].setEnabled(not busy and self.canvas.history.canRedo())

    def _on_brush(self, v):
        self.canvas.brush_size = v
        self.lbl_brush.setText(f"{v}px")

    def _run_inpaint(self):
        if getattr(self, "_thread", None) is not None and self._thread.isRunning():
            return
        if not self.canvas.strokes:
            QMessageBox.information(self, "提示", "请先涂抹需要擦除的区域")
            return
        try:
            mask_png = self.canvas.mask_png()
        except OSError as exc:
            self._on_fail(str(exc))
            return

        engine = self.cmb_engine.currentData()
        self.btn_run.setEnabled(False)
        set_state(self.lbl_status, "state", "")
        self.lbl_status.setText("正在擦除…")

        output = os.path.join(self._versions.name, uuid.uuid4().hex + ".png")
        self._set_busy(True)
        self._thread = _InpaintThread(self.canvas.image_path, mask_png, output, engine)
        self._thread.done.connect(self._on_done)
        self._thread.fail.connect(self._on_fail)
        self._thread.start()

    def _on_done(self, out_path, used):
        self.canvas.change_image(out_path, "擦除图片")
        self._set_busy(False)
        self.btn_run.setEnabled(True)
        set_state(self.lbl_status, "state", "success")
        if used != self.cmb_engine.currentData():
            self.cmb_engine.setCurrentIndex(self.cmb_engine.findData(used))
            self.lbl_status.setText("LaMa 不可用，已用 OpenCV 快速修补。可撤销或点「完成」保存。")
        else:
            self.lbl_status.setText("擦除完成。可继续涂抹，或点「完成」保存。")

    def _on_fail(self, err):
        self._set_busy(False)
        self.btn_run.setEnabled(True)
        set_state(self.lbl_status, "state", "error")
        self.lbl_status.setText("擦除失败")
        QMessageBox.critical(self, "擦除失败", err)

    def done(self, result):
        if self._busy or (self._thread is not None and self._thread.isRunning()):
            return
        if self.canvas.image_path != self.image_path:
            try:
                os.replace(self.canvas.image_path, self.image_path)
            except OSError as exc:
                QMessageBox.critical(self, "保存擦除结果失败", str(exc))
                return
            self.applied = True
        self._versions.cleanup()
        super().done(result)
