"""Full-resolution storyboard preview and original-image comparison."""
from pathlib import Path

from PyQt6.QtCore import QEvent, QPointF, QRect, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QKeySequence, QPainter, QPainterPath, QPen, QPixmap,
                         QShortcut, QTransform)
from PyQt6.QtWidgets import (
    QApplication, QDialog, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout,
)

from desktop.tool_dialog_theme import apply_tool_theme, set_state
from desktop.ui_icons import make_icon


class _ImageView(QGraphicsView):
    zoom_changed = pyqtSignal(float)
    selection_changed = pyqtSignal(QRect)
    cancel_snip = pyqtSignal()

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
        self.setBackgroundBrush(QBrush(QColor("#edf1f3")))
        self.setAccessibleName("分镜大图")
        self.set_snipping(False)
        self.fit = True
        self.zoom = 1.0

    def set_snipping(self, enabled):
        self.snipping = enabled
        self._origin = None
        self.selection = QRect()
        self.setDragMode(QGraphicsView.DragMode.NoDrag if enabled else QGraphicsView.DragMode.ScrollHandDrag)
        if enabled:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("" if enabled else "滚轮缩放 · 拖动平移 · 双击切换 1:1 与适合窗口")
        self.viewport().update()

    def _select_to(self, point):
        # Scene coordinates are original image pixels, even at fractional display scaling.
        bounds = self.image.boundingRect()
        box = QRectF(self._origin, self.mapToScene(point)).normalized().intersected(bounds).toRect()
        self.selection = box if min(box.width(), box.height()) >= 2 else QRect()
        self.selection_changed.emit(self.selection)
        self.viewport().update()

    def drawForeground(self, painter, rect):
        if not self.snipping or self.selection.isEmpty():
            return
        box = QRectF(self.selection)
        mask = QPainterPath()
        mask.addRect(self.image.boundingRect())
        mask.addRect(box)
        painter.fillPath(mask, QColor(15, 23, 42, 130))
        pen = QPen(QColor("#10b981"), 2)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawRect(box)

    def mousePressEvent(self, event):
        if not self.snipping:
            return super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.RightButton:
            self.cancel_snip.emit()
        elif event.button() == Qt.MouseButton.LeftButton:
            self._origin = self.mapToScene(event.pos())
            self._select_to(event.pos())
        event.accept()

    def mouseMoveEvent(self, event):
        if self._origin is None:
            return super().mouseMoveEvent(event)
        self._select_to(event.pos())
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._origin is None or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        self._select_to(event.pos())
        self._origin = None
        event.accept()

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
        if self.snipping:
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if self.fit or self.zoom != 1.0:
                self.actual_size(event.position().toPoint())
            else:
                self.fit_image()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)


class PanelPreviewDialog(QDialog):
    def __init__(self, panel_ids, panel_id, read_panel, project_dir, erase, parent, *, save_snip=None):
        super().__init__(parent)
        self._ids = list(panel_ids)
        self._index = panel_ids.index(panel_id)
        self._read_panel = read_panel
        self._project_dir = Path(project_dir)
        self._erase = erase
        self._save_snip = save_snip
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
        self.snip = self._button(bar, "框选截图", self._start_snip, tip="F2")
        self.snip.setIcon(make_icon("scissors", self.palette().buttonText().color().name()))
        self.erase = self._button(bar, "局部擦字", self._erase_current)
        self.erase.setObjectName("primary")
        self.cancel = self._button(bar, "取消", self._cancel_snip, tip="Esc")
        self.copy = self._button(bar, "复制", self._copy_snip, tip="Ctrl+C")
        self.insert = self._button(bar, "插入下一镜", lambda: self._commit_snip(True))
        self.replace = self._button(bar, "替换当前镜", lambda: self._commit_snip(False))
        self.replace.setObjectName("primary")
        self.view.selection_changed.connect(self._selection_changed)
        self.view.cancel_snip.connect(self._cancel_snip)
        layout.addWidget(self.view, 1)
        self.status = QLabel()
        self.status.setObjectName("muted")
        layout.addWidget(self.status)
        for key, slot in (("Left", lambda: self._step(-1)), ("Right", lambda: self._step(1)),
                          ("Space", self.compare.click),
                          ("Ctrl+C", self._copy_snip)):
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
        self.previous.setEnabled(self._index > 0)
        self.next.setEnabled(self._index + 1 < len(self._ids))
        self.erase.setEnabled(not self._current.isNull())
        self._display(self._current, reset=reset)

    def _display(self, pixmap, *, reset=False):
        self._snip_mode(False)
        self.view.set_image(pixmap, reset=reset)
        for button in (self.zoom_out, self.zoom_in, self.size, self.fit, self.snip):
            button.setEnabled(not pixmap.isNull())
        self.zoom_label.setVisible(not pixmap.isNull())
        self._describe_image(pixmap)

    def _describe_image(self, pixmap):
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
        if self.view.snipping or not self.compare.isEnabled():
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
            self._original_path = None
            self._describe("原图无法读取", error=True)
        else:
            self._display(self._original)

    def _step(self, delta):
        if self.view.snipping:
            return
        target = self._index + delta
        if 0 <= target < len(self._ids):
            self._index = target
            self._load(reset=True)

    def _erase_current(self):
        if self._erase(self._ids[self._index], parent=self):
            self._load(reset=False)

    def _snip_mode(self, active):
        self.view.set_snipping(active)
        self.compare.setEnabled(not active and self._original_path is not None)
        for button in (self.previous, self.next, self.compare, self.snip, self.erase):
            button.setVisible(not active)
        for button in (self.cancel, self.copy, self.insert, self.replace):
            button.setVisible(active)

    def _start_snip(self):
        if self.view.image.pixmap().isNull() or self.view.snipping:
            return
        self._snip_mode(True)
        self._selection_changed(QRect())
        self.view.setFocus()

    def _selection_changed(self, rect):
        ready = not rect.isEmpty()
        self.copy.setEnabled(ready)
        self.insert.setEnabled(ready and self._save_snip is not None)
        self.replace.setEnabled(ready and self._save_snip is not None)
        self._describe(f"选区 {rect.width()} × {rect.height()} 像素" if ready else "拖动框选 · 右键或 Esc 取消")

    def _cancel_snip(self):
        self._snip_mode(False)
        self._describe_image(self.view.image.pixmap())
        self.view.setFocus()

    def _copy_snip(self):
        if self.view.snipping and not self.view.selection.isEmpty():
            QApplication.clipboard().setPixmap(self.view.image.pixmap().copy(self.view.selection))
            self._cancel_snip()
            self._describe("截图已复制")

    def _commit_snip(self, insert):
        if not self.view.snipping or self.view.selection.isEmpty() or self._save_snip is None:
            return
        pix = self.view.image.pixmap().copy(self.view.selection)
        saved = self._save_snip(self._ids[self._index], pix, insert=insert, parent=self)
        if saved:
            if insert:
                self._index += 1
                self._ids.insert(self._index, saved)
            self._load(reset=True)
            self.view.setFocus()

    def event(self, event):
        # Keep the application's F2 shortcut from starting a browser capture behind the dialog.
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_F2:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F2:
            self._start_snip()
        elif event.key() == Qt.Key.Key_Escape and self.view.snipping:
            self._cancel_snip()
        else:
            super().keyPressEvent(event)
