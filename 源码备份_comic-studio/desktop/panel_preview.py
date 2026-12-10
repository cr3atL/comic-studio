"""Full-resolution storyboard preview and original-image comparison."""
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QKeySequence, QPainter, QPixmap, QShortcut, QTransform
from PyQt6.QtWidgets import (
    QDialog, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from desktop.tool_dialog_theme import apply_tool_theme, set_state
from desktop.ui_icons import make_icon


class _ImageView(QGraphicsView):
    zoom_changed = pyqtSignal(float)

    def __init__(self):
        super().__init__()
        self.setObjectName("imageArea")
        self.setScene(QGraphicsScene(self))
        self.image = self.scene().addPixmap(QPixmap())
        self.image.setShapeMode(QGraphicsPixmapItem.ShapeMode.BoundingRectShape)
        self.image.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setBackgroundBrush(QBrush(QColor("#edf1f3")))
        self.setAccessibleName("分镜大图")
        self.setToolTip("滚轮缩放 · 拖动平移 · 双击切换 1:1 与适合窗口")
        self.fit = True
        self.zoom = 1.0

    def _set_zoom(self, zoom, center):
        self.zoom = zoom
        self.setTransform(QTransform.fromScale(zoom, zoom))
        self.centerOn(center)
        self.zoom_changed.emit(zoom)

    def set_image(self, pixmap, *, reset=False):
        before = self.image.boundingRect()
        center = self.mapToScene(self.viewport().rect().center())
        relative = QPointF(.5, .5)
        if not reset and not before.isEmpty():
            relative = QPointF(center.x() / before.width(), center.y() / before.height())
        self.image.setPixmap(pixmap)
        bounds = self.image.boundingRect()
        self.setSceneRect(bounds if not bounds.isEmpty() else QRectF(0, 0, 1, 1))
        if reset or self.fit:
            self.fit_image()
        else:
            self._set_zoom(self.zoom, QPointF(relative.x() * bounds.width(), relative.y() * bounds.height()))

    def fit_image(self):
        self.fit = True
        bounds = self.image.boundingRect()
        if not bounds.isEmpty():
            size = self.maximumViewportSize()
            zoom = min(1.0, max(1, size.width() - 12) / bounds.width(),
                       max(1, size.height() - 12) / bounds.height())
            self._set_zoom(zoom, bounds.center())

    def actual_size(self, anchor=None):
        if not self.image.pixmap().isNull():
            self.fit = False
            point = self.viewport().rect().center() if anchor is None else anchor
            self._set_zoom(1.0, self.mapToScene(point))

    def adjust_zoom(self, factor, anchor=None):
        if self.image.pixmap().isNull():
            return
        center = self.viewport().rect().center()
        anchor = anchor if anchor is not None else center
        zoom = max(.20, min(5.0, self.zoom * factor))
        offset = QPointF(center - anchor) / zoom
        self.fit = False
        self._set_zoom(zoom, self.mapToScene(anchor) + offset)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fit:
            self.fit_image()

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self.adjust_zoom(1.2 ** (max(-480, min(480, delta)) / 120), event.position().toPoint())
            event.accept()
        else:
            super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.fit or self.zoom != 1.0:
                self.actual_size(event.position().toPoint())
            else:
                self.fit_image()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)


class PanelPreviewDialog(QDialog):
    def __init__(self, panel_ids, panel_id, read_panel, project_dir, erase, parent):
        super().__init__(parent)
        self._ids = panel_ids
        self._index = panel_ids.index(panel_id)
        self._read_panel = read_panel
        self._project_dir = Path(project_dir)
        self._erase = erase
        self._current = QPixmap()
        self._original_path = None
        self._original = None
        self.setWindowTitle("分镜预览")
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        apply_tool_theme(self, 960, 740)

        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.previous = self._button(bar, "上一张", lambda: self._step(-1), "arrow_left", "←")
        self.next = self._button(bar, "下一张", lambda: self._step(1), "arrow_right", "→")
        bar.addStretch()
        self.view = _ImageView()
        self.zoom_out = self._button(bar, "缩小", lambda: self.view.adjust_zoom(1 / 1.2), "minus")
        self.zoom_in = self._button(bar, "放大", lambda: self.view.adjust_zoom(1.2), "plus")
        self.zoom_label = QLabel()
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom_label.setMinimumWidth(self.zoom_label.fontMetrics().horizontalAdvance("500%") + 8)
        bar.addWidget(self.zoom_label)
        self.view.zoom_changed.connect(lambda zoom: self.zoom_label.setText(f"{zoom:.0%}"))
        self.size = self._button(bar, "1:1", lambda: self.view.actual_size())
        self.fit = self._button(bar, "适合窗口", self.view.fit_image)
        self.compare = self._button(bar, "对比原图", self._toggle_compare, tip="空格")
        self.compare.setCheckable(True)
        self.erase = self._button(bar, "局部擦字", self._erase_current)
        self.erase.setObjectName("primary")
        layout.addWidget(self.view, 1)
        self.status = QLabel()
        self.status.setObjectName("muted")
        layout.addWidget(self.status)
        for key, slot in (("Left", lambda: self._step(-1)), ("Right", lambda: self._step(1)),
                          ("Space", self.compare.click)):
            QShortcut(QKeySequence(key), self, activated=slot)
        self._load(reset=True)

    def _button(self, bar, title, slot, icon=None, tip=None):
        button = QPushButton(title if icon is None else "")
        button.setAutoDefault(False)
        button.setAccessibleName(title)
        if icon:
            button.setIcon(make_icon(icon, "#475569"))
        button.setToolTip(f"{title}（{tip}）" if tip else title)
        button.clicked.connect(slot)
        bar.addWidget(button)
        return button

    def _load(self, *, reset):
        self._number, panel = self._read_panel(self._ids[self._index])
        panel = panel or {}
        self._current = QPixmap(panel.get("image_path") or "")
        self._current.setDevicePixelRatio(1.0)
        relative = panel.get("backup_rel")
        backup = self._project_dir / relative if relative else None
        self._original_path = backup if backup and backup.is_file() else None
        self._original = None
        self.compare.setChecked(False)
        self.compare.setEnabled(self._original_path is not None)
        self.previous.setEnabled(self._index > 0)
        self.next.setEnabled(self._index + 1 < len(self._ids))
        self.erase.setEnabled(not self._current.isNull())
        self._display(self._current, reset=reset)

    def _display(self, pixmap, *, reset=False):
        self.view.set_image(pixmap, reset=reset)
        for button in (self.zoom_out, self.zoom_in, self.size, self.fit):
            button.setEnabled(not pixmap.isNull())
        self.zoom_label.setVisible(not pixmap.isNull())
        if pixmap.isNull():
            self._describe("图片无法读取", error=True)
        else:
            version = "原图" if self.compare.isChecked() else "当前图"
            self._describe(f"{version} · {pixmap.width()} × {pixmap.height()} 像素")

    def _describe(self, message, *, error=False):
        number = f"分镜 {self._number + 1}" if self._number >= 0 else "分镜"
        self.status.setText(f"{number} · {message}")
        self.status.setObjectName("" if error else "muted")
        set_state(self.status, "state", "error" if error else "")

    def _toggle_compare(self):
        if not self.compare.isEnabled():
            return
        if not self.compare.isChecked():
            self._display(self._current)
            return
        if self._original is None:
            self._original = QPixmap(str(self._original_path))
            self._original.setDevicePixelRatio(1.0)
        if self._original.isNull():
            self.compare.setChecked(False)
            self.compare.setEnabled(False)
            self._describe("原图无法读取", error=True)
        else:
            self._display(self._original)

    def _step(self, delta):
        target = self._index + delta
        if 0 <= target < len(self._ids):
            self._index = target
            self._load(reset=True)

    def _erase_current(self):
        if self._erase(self._ids[self._index], parent=self):
            self._load(reset=False)
