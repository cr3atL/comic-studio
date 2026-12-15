"""Non-destructive framing of one original panel, with optional additional shots."""
from PyQt6.QtCore import QEvent, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget
from PIL import Image

from desktop.tool_dialog_theme import ToolCheckBox, ToolComboBox, apply_tool_theme
from engines.shot_candidates import FULL, cuts_region, normalized, pixel_box, ratio


def thumbnail(image, max_w, max_h, crop=FULL):
    """Resize before creating Qt buffers. This also bounds memory on very tall strips."""
    box = pixel_box(crop, image.size)
    w, h = box[2] - box[0], box[3] - box[1]
    scale = min(max_w / w, max_h / h)
    tw, th = max(1, round(w*scale)), max(1, round(h*scale))
    sample = image.resize((tw, th), Image.Resampling.LANCZOS, box=box, reducing_gap=2.).convert("RGB")
    data = sample.tobytes()
    return QPixmap.fromImage(QImage(data, tw, th, tw * 3, QImage.Format.Format_RGB888).copy())


class CropCanvas(QWidget):
    changed = pyqtSignal(object)

    def __init__(self, image, regions, aspect):
        super().__init__()
        self.original = image
        self.regions = regions
        self.box = FULL
        self.aspect = ratio(aspect)
        self.locked = True
        self.drag = None
        self.preview = QPixmap()
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setAccessibleName("在原格上拖动取景框")
        self.setToolTip("拖动框选，拖边角缩放，框内拖动平移。按住 Shift 可重新框选。")

    def render_size(self, width, height):
        self.preview = thumbnail(self.original, max(1, width), max(1, height))
        self.setFixedSize(self.preview.size())
        self.update()

    def _rect(self, box):
        l, t, r, b = box
        return QRectF(l*self.width(), t*self.height(), (r-l)*self.width(), (b-t)*self.height())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self.preview)
        outer = QRectF(self.rect())
        rect = self._rect(self.box)
        overlay = QColor(9, 19, 27, 145)
        for part in (QRectF(0, 0, outer.width(), rect.top()),
                     QRectF(0, rect.bottom(), outer.width(), outer.height()-rect.bottom()),
                     QRectF(0, rect.top(), rect.left(), rect.height()),
                     QRectF(rect.right(), rect.top(), outer.width()-rect.right(), rect.height())):
            painter.fillRect(part, overlay)
        for region in self.regions:
            region_rect = self._rect(region["box"])
            color = QColor("#ffc656" if region["kind"] == "dialogue" else "#61e2c3")
            painter.setPen(QPen(color, 1.5, Qt.PenStyle.DashLine))
            painter.drawRect(region_rect)
            label = region["label"]
            width = painter.fontMetrics().horizontalAdvance(label) + 10
            if region_rect.width() >= width and region_rect.height() >= 30:
                tag = QRectF(region_rect.left(), region_rect.top(), width, 22)
                painter.fillRect(tag, QColor(10, 27, 37, 220))
                painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, label)
        painter.setPen(QPen(QColor("#142b32"), 4))
        painter.drawRect(rect)
        painter.setPen(QPen(QColor("#70ffd5"), 2))
        painter.drawRect(rect)
        for corner in (rect.topLeft(), rect.topRight(), rect.bottomRight(), rect.bottomLeft()):
            painter.fillRect(QRectF(corner.x()-5, corner.y()-5, 10, 10), QColor("#ffffff"))

    def _relative(self, pt):
        return max(0., min(1., pt.x()/self.width())), max(0., min(1., pt.y()/self.height()))

    def _hit(self, pos):
        rect = self._rect(self.box)
        for corner, opposite, cursor in (
                (rect.topLeft(), rect.bottomRight(), Qt.CursorShape.SizeFDiagCursor),
                (rect.topRight(), rect.bottomLeft(), Qt.CursorShape.SizeBDiagCursor),
                (rect.bottomLeft(), rect.topRight(), Qt.CursorShape.SizeBDiagCursor),
                (rect.bottomRight(), rect.topLeft(), Qt.CursorShape.SizeFDiagCursor)):
            if (pos - corner).manhattanLength() < 15:
                return self._relative(opposite), cursor
        if self.box != FULL and rect.contains(pos):
            return None, Qt.CursorShape.SizeAllCursor
        return self._relative(pos), Qt.CursorShape.CrossCursor

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            start = self._relative(event.position())
            anchor = start if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else self._hit(event.position())[0]
            self.drag = start, anchor, self.box

    def mouseReleaseEvent(self, event):
        if self.drag and event.button() == Qt.MouseButton.LeftButton:
            self.mouseMoveEvent(event)
            self.drag = None

    def mouseMoveEvent(self, event):
        if self.drag is None:
            self.setCursor(self._hit(event.position())[1])
            return
        start, anchor, previous = self.drag
        x, y = self._relative(event.position())
        if anchor is None:
            left, top, right, bottom = previous
            dx = max(-left, min(1.-right, x-start[0]))
            dy = max(-top, min(1.-bottom, y-start[1]))
            self._select((left+dx, top+dy, right+dx, bottom+dy))
            return
        ax, ay = anchor
        if self.locked:
            factor = self.aspect * self.original.height / self.original.width
            height = min(max(abs(x-ax)/factor, abs(y-ay)),
                         (1.-ax if x >= ax else ax)/factor, 1.-ay if y >= ay else ay)
            x = ax + (height*factor if x >= ax else -height*factor)
            y = ay + (height if y >= ay else -height)
        if abs(x-ax)*self.width() >= 6 and abs(y-ay)*self.height() >= 6:
            self._select((min(ax,x), min(ay,y), max(ax,x), max(ay,y)))

    def _select(self, box):
        box = tuple(max(0., min(1., n)) for n in box)
        try:
            actual = tuple(normalized(pixel_box(box, self.original.size), self.original.size))
        except ValueError:
            return
        if actual != self.box:
            self.box = actual
            self.changed.emit(actual)
            self.update()


class ShotEditorDialog(QDialog):
    def __init__(self, item, aspect, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"原格 #{item['number']:02d} · 取景与拆镜")
        apply_tool_theme(self, 880, 760)
        self.crops = [tuple(item["crop"])]
        analysis = item["analysis"]
        self.canvas = CropCanvas(item["image"], analysis["regions"], aspect)
        self.canvas.changed.connect(self._update)
        layout = QVBoxLayout(self)
        tools = QHBoxLayout()
        self.options = ToolComboBox()
        self.options.setAccessibleName("候选取景")
        for candidate in analysis["candidates"]:
            self.options.addItem(candidate["label"], tuple(candidate["box"]))
        self.options.setPlaceholderText("手动取景")
        self.options.activated.connect(lambda i: self._update(self.options.itemData(i)))
        tools.addWidget(self.options)
        self.lock = ToolCheckBox(f"锁定 {aspect}")
        self.lock.setChecked(True)
        self.lock.toggled.connect(lambda on: setattr(self.canvas, "locked", on))
        tools.addWidget(self.lock)
        self.dim = QLabel()
        self.dim.setObjectName("muted")
        tools.addWidget(self.dim, 1)
        self.fit_width = ToolCheckBox("适合宽度")
        self.fit_width.toggled.connect(self._resize_image)
        tools.addWidget(self.fit_width)
        reset = QPushButton("恢复原格")
        reset.clicked.connect(lambda: self._update(FULL))
        tools.addWidget(reset)
        layout.addLayout(tools)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("imageArea")
        self.scroll.viewport().setObjectName("imageViewport")
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.canvas)
        self.scroll.viewport().installEventFilter(self)
        layout.addWidget(self.scroll, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.warnings = " · ".join(analysis["warnings"])
        bottom = QHBoxLayout()
        self.shots = ToolComboBox()
        self.shots.setAccessibleName("当前镜头")
        self.shots.currentIndexChanged.connect(self._switch)
        bottom.addWidget(self.shots)
        add = QPushButton("＋ 拆镜")
        add.setToolTip("保留当前取景，并在同一原格增加一个镜头")
        add.clicked.connect(self._append)
        self.remove = QPushButton("移除本镜")
        self.remove.clicked.connect(self._remove)
        bottom.addWidget(add)
        bottom.addWidget(self.remove)
        bottom.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(cancel)
        self.apply = QPushButton()
        self.apply.setObjectName("primary")
        self.apply.setDefault(True)
        self.apply.clicked.connect(self.accept)
        bottom.addWidget(self.apply)
        layout.addLayout(bottom)
        self._rebuild(0)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize and obj is self.scroll.viewport():
            self._resize_image()
        return super().eventFilter(obj, event)

    def _resize_image(self):
        area = self.scroll.viewport()
        self.canvas.render_size(area.width()-2, 8192 if self.fit_width.isChecked() else area.height()-2)

    def _update(self, box):
        index = self.shots.currentIndex()
        if index < 0:
            return
        self.crops[index] = self.canvas.box = tuple(box)
        self.canvas.update()
        current = next((i for i in range(self.options.count())
                        if tuple(self.options.itemData(i)) == self.canvas.box), -1)
        self.options.setCurrentIndex(current)
        x, y, r, b = pixel_box(self.canvas.box, self.canvas.original.size)
        self.dim.setText(f"{r-x} × {b-y} px")
        duplicate = len(set(self.crops)) != len(self.crops)
        clipped = any(region["kind"] == "dialogue" and cuts_region(self.canvas.box, region["box"])
                      for region in self.canvas.regions)
        message = "取景框可能切到对白" if clipped else self.warnings
        self.status.setText("取景重复，请拖动框选新的画面。" if duplicate else message)
        self.status.setVisible(bool(self.status.text()))
        self.apply.setEnabled(not duplicate)

    def _switch(self, index):
        if index >= 0:
            self._update(self.crops[index])

    def _rebuild(self, index):
        self.shots.blockSignals(True)
        self.shots.clear()
        for i in range(len(self.crops)):
            self.shots.addItem(f"镜头 {i + 1}")
        self.shots.setCurrentIndex(index)
        self.shots.blockSignals(False)
        self.remove.setEnabled(len(self.crops) > 1)
        self.apply.setText(f"应用 {len(self.crops)} 镜")
        self._switch(index)

    def _append(self):
        boxes = [tuple(self.options.itemData(i)) for i in range(1, self.options.count())]
        self.crops.append(next((box for box in boxes if box not in self.crops), FULL))
        self._rebuild(len(self.crops)-1)

    def _remove(self):
        if len(self.crops) > 1:
            self.crops.pop(self.shots.currentIndex())
            self._rebuild(len(self.crops)-1)
