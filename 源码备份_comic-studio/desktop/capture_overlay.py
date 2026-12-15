"""Capture a stable frame before entering either selection mode."""
import numpy as np
from PyQt6 import sip
from PyQt6.QtCore import QPoint, QRect, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QWidget

from desktop.chrome_view import ChromeView
from engines.slicer import detect_visible_panels, find_panel_at_point


def _qpixmap_to_rgb_array(pixmap: QPixmap) -> np.ndarray:
    """高安全、兼容任意宽度的 QPixmap -> RGB uint8 numpy 数组（正确处理 32-bit 行对齐填充）。"""
    qimg = pixmap.toImage().convertToFormat(QImage.Format.Format_RGB888)
    w, h = qimg.width(), qimg.height()
    if w <= 0 or h <= 0:
        return np.zeros((1, 1, 3), dtype=np.uint8)
    bpl = qimg.bytesPerLine()
    ptr = qimg.constBits()
    ptr.setsize(h * bpl)
    buf = np.frombuffer(ptr, dtype=np.uint8).reshape((h, bpl))
    # 必须强制 copy=True，防止 qimg 离开作用域释放 C++ 缓冲区导致悬空指针崩溃
    return np.array(buf[:, : w * 3].reshape((h, w, 3)), dtype=np.uint8, copy=True)


def _freeze_tabs(tabs):
    frame = tabs.grab()
    view = tabs.currentWidget()
    area = QRect()
    page = None
    if isinstance(view, ChromeView):
        page = view.grab()
        if page.isNull():
            return QPixmap(), None, area
        area = QRect(view.mapTo(tabs, QPoint()), view.size())
        painter = QPainter(frame)
        painter.drawPixmap(area, page)
        painter.end()
    return frame, page, area


class _CaptureOverlay(QWidget):
    captured = pyqtSignal(QPixmap)
    cancelled = pyqtSignal()

    def __init__(self, target_widget):
        super().__init__(target_widget)
        self.target_widget = target_widget
        self._return_focus = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.hide()

    def _show_capture(self):
        self._return_focus = QApplication.focusWidget()
        self.show()
        self.raise_()
        self.setFocus(Qt.FocusReason.OtherFocusReason)

    def dismiss(self):
        # Hiding the focused overlay triggers Qt's Tab traversal. WebEngine then
        # focuses an HTML control (often the chapter footer) and scrolls to it.
        previous, self._return_focus = self._return_focus, None
        if self.hasFocus():
            if (previous is not None and previous is not self and not sip.isdeleted(previous)
                    and previous.isVisible() and previous.isEnabled() and previous.window() is self.window()):
                previous.setFocus(Qt.FocusReason.OtherFocusReason)
            if self.hasFocus():
                self.clearFocus()
        self.hide()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            self.cancelled.emit()


class SnipOverlay(_CaptureOverlay):
    """覆盖在左侧浏览区上的零闪烁高清框选截图蒙版（冻结帧，丝滑 60fps 拖拽）"""

    def __init__(self, target_widget):
        super().__init__(target_widget)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.frozen_pixmap = QPixmap()
        self.origin = QPoint()
        self.current = QPoint()
        self.dragging = False

    def activate(self):
        # 激活瞬间冻结当前浏览器画面，拖拽时完全零卡顿、零重绘闪烁
        self.frozen_pixmap, self.page_frame, self.page_area = _freeze_tabs(self.target_widget)
        self.setGeometry(self.target_widget.rect())
        self.origin = QPoint()
        self.current = QPoint()
        self.dragging = False
        self._show_capture()

    def paintEvent(self, event):
        p = QPainter(self)
        if not self.frozen_pixmap.isNull():
            p.drawPixmap(self.rect(), self.frozen_pixmap)
        p.fillRect(self.rect(), QColor(15, 23, 42, 85))
        if self.dragging:
            r = QRect(self.origin, self.current).normalized()
            if r.width() > 2 and r.height() > 2 and not self.frozen_pixmap.isNull():
                dpr = self.frozen_pixmap.devicePixelRatio()
                src_r = QRect(
                    int(r.x() * dpr),
                    int(r.y() * dpr),
                    int(r.width() * dpr),
                    int(r.height() * dpr),
                )
                p.drawPixmap(r, self.frozen_pixmap, src_r)
            pen = QPen(QColor("#10b981"), 2)
            p.setPen(pen)
            p.drawRect(r)

            label = f" {r.width()} × {r.height()} "
            tag_rect = QRect(r.left(), max(4, r.top() - 24), 104, 20)
            p.fillRect(tag_rect, QColor(15, 23, 42, 220))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.dragging = True
            self.origin = event.position().toPoint()
            self.current = self.origin
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.dismiss()
            self.cancelled.emit()

    def mouseMoveEvent(self, event):
        if self.dragging:
            self.current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.dragging:
            self.dragging = False
            self.current = event.position().toPoint()
            r = QRect(self.origin, self.current).normalized()
            self.dismiss()
            if r.width() >= 12 and r.height() >= 12 and not self.frozen_pixmap.isNull():
                source = self.frozen_pixmap
                if self.page_frame is not None and self.page_area.contains(r):
                    # Convert relative to the actual renderer, so fractional Windows
                    # scaling never rounds the tab frame into the selected pixels.
                    source = self.page_frame
                    r.translate(-self.page_area.topLeft())
                dpr = source.devicePixelRatio()
                src_r = QRect(
                    int(r.x() * dpr),
                    int(r.y() * dpr),
                    int(r.width() * dpr),
                    int(r.height() * dpr),
                )
                pix = source.copy(src_r)
                pix.setDevicePixelRatio(1.0)
                self.captured.emit(pix)
            else:
                self.cancelled.emit()


class SmartSnapOverlay(_CaptureOverlay):
    """
    🎯 F3 智能吸格点截蒙版：
    - 激活瞬间冻结当前浏览器画面并自动识别当前屏幕内所有漫画分镜格（~0.1s）
    - 鼠标移动即 60fps 实时吸附所在分镜格，左键单击一下直接截进右侧分镜表，无需拉框！
    - 按住左键拖拽 >= 8px 时自动切换为自定义框选（想截人物局部特写随时拖）
    - 按住 Shift + 点击可连拍当前屏多格不退出；右键 / ESC 退出
    """

    def __init__(self, target_widget):
        super().__init__(target_widget)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.frozen_pixmap = QPixmap()
        self.dpr = 1.0
        self.boxes_phys = []       # 检测到的所有分镜格（物理像素坐标）
        self.hovered_box = None    # 当前鼠标吸附的格（物理像素坐标）
        self.captured_boxes = []   # 连拍模式下已截取过的格（用于视觉打勾反馈）
        self.press_pos = QPoint()
        self.cur_pos = QPoint()
        self.mouse_down = False
        self.custom_dragging = False

    def activate(self, content_rect_logical=None, col_hint_phys=None):
        """
        content_rect_logical: QRect，当前激活内容区在 target_widget 内的逻辑区域（排除顶部标签栏）。
        col_hint_phys: 可选 (x1, x2) 漫画主栏在 content_rect 内的物理像素参考。
        """
        self.frozen_pixmap, _, _ = _freeze_tabs(self.target_widget)
        self.dpr = float(self.frozen_pixmap.devicePixelRatio() or 1.0)
        self.setGeometry(self.target_widget.rect())
        self.captured_boxes = []
        self.mouse_down = False
        self.custom_dragging = False
        self.hovered_box = None

        arr = _qpixmap_to_rgb_array(self.frozen_pixmap)
        fh, fw = arr.shape[:2]

        if content_rect_logical is not None and not content_rect_logical.isEmpty():
            ox = max(0, int(round(content_rect_logical.x() * self.dpr)))
            oy = max(0, int(round(content_rect_logical.y() * self.dpr)))
            ow = min(fw - ox, int(round(content_rect_logical.width() * self.dpr)))
            oh = min(fh - oy, int(round(content_rect_logical.height() * self.dpr)))
        else:
            ox, oy, ow, oh = 0, 0, fw, fh

        if ow >= 60 and oh >= 60:
            sub = arr[oy : oy + oh, ox : ox + ow]
            raw_boxes = detect_visible_panels(sub, col_hint=col_hint_phys, sensitivity="standard", split_side_by_side=True)
            self.boxes_phys = [(x1 + ox, y1 + oy, x2 + ox, y2 + oy) for (x1, y1, x2, y2) in raw_boxes]
        else:
            self.boxes_phys = []

        # 立刻根据当前鼠标所在位置预选吸附格
        local_mouse = self.mapFromGlobal(self.cursor().pos())
        self.cur_pos = local_mouse
        self._update_hover(local_mouse)

        self._show_capture()
        self.update()

    def _phys_to_logical_rect(self, b):
        x1, y1, x2, y2 = b
        return QRect(
            int(round(x1 / self.dpr)),
            int(round(y1 / self.dpr)),
            max(1, int(round((x2 - x1) / self.dpr))),
            max(1, int(round((y2 - y1) / self.dpr))),
        )

    def _update_hover(self, pos):
        px = int(round(pos.x() * self.dpr))
        py = int(round(pos.y() * self.dpr))
        self.hovered_box = find_panel_at_point(self.boxes_phys, px, py)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.frozen_pixmap.isNull():
            p.drawPixmap(self.rect(), self.frozen_pixmap)
        p.fillRect(self.rect(), QColor(15, 23, 42, 105))

        # 1. 淡淡虚线标出当前屏已识别到的所有分镜格轮廓
        dash_pen = QPen(QColor(255, 255, 255, 110), 1, Qt.PenStyle.DashLine)
        p.setPen(dash_pen)
        for b in self.boxes_phys:
            p.drawRect(self._phys_to_logical_rect(b))

        # 2. 连拍时标出已截过的格
        for cb in self.captured_boxes:
            lr = self._phys_to_logical_rect(cb)
            p.fillRect(lr, QColor(16, 185, 129, 38))
            p.setPen(QPen(QColor("#34d399"), 1.5))
            p.drawRect(lr)
            badge = QRect(lr.left() + 6, lr.top() + 6, 56, 20)
            p.fillRect(badge, QColor(5, 150, 105, 225))
            p.setPen(QColor("#ffffff"))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, "✓ 已截")

        # 3. 高亮当前吸附格或自定义拖拽框
        if self.custom_dragging:
            r = QRect(self.press_pos, self.cur_pos).normalized()
            if r.width() > 2 and r.height() > 2 and not self.frozen_pixmap.isNull():
                src_r = QRect(
                    int(round(r.x() * self.dpr)),
                    int(round(r.y() * self.dpr)),
                    int(round(r.width() * self.dpr)),
                    int(round(r.height() * self.dpr)),
                )
                p.drawPixmap(r, self.frozen_pixmap, src_r)
            p.setPen(QPen(QColor("#38bdf8"), 2.5))
            p.drawRect(r)
            label = f" ✂ 自定义 {int(r.width() * self.dpr)}×{int(r.height() * self.dpr)} "
            tag_rect = QRect(r.left(), max(34, r.top() - 24), 165, 22)
            p.fillRect(tag_rect, QColor(2, 132, 199, 235))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)
        elif self.hovered_box is not None:
            x1, y1, x2, y2 = self.hovered_box
            lr = self._phys_to_logical_rect(self.hovered_box)
            src_r = QRect(x1, y1, x2 - x1, y2 - y1)
            p.drawPixmap(lr, self.frozen_pixmap, src_r)
            p.setPen(QPen(QColor("#10b981"), 3))
            p.drawRect(lr)

            pw, ph = x2 - x1, y2 - y1
            label = f" 🎯 {pw}×{ph} · 点一下即截 "
            tag_w = 178
            tag_y = lr.top() - 25 if lr.top() >= 58 else lr.top() + 6
            tag_rect = QRect(max(6, min(self.width() - tag_w - 6, lr.left())), tag_y, tag_w, 22)
            p.fillRect(tag_rect, QColor(5, 150, 105, 238))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)

        # 4. 顶部悬浮引导条
        hud_rect = QRect(8, 6, self.width() - 16, 26)
        p.fillRect(hud_rect, QColor(15, 23, 42, 220))
        p.setPen(QColor("#e2e8f0"))
        f = QFont("Microsoft YaHei", 9)
        f.setBold(True)
        p.setFont(f)
        hud_txt = (
            f"🎯 智能吸格已识别 {len(self.boxes_phys)} 格：左键点一下即截 ｜ 按住拖框可自定义 ｜ "
            f"Shift+点击连拍不退出 ｜ 右键/ESC退出"
        )
        p.drawText(hud_rect, Qt.AlignmentFlag.AlignCenter, hud_txt)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.mouse_down = True
            self.custom_dragging = False
            self.press_pos = event.position().toPoint()
            self.cur_pos = self.press_pos
            self._update_hover(self.cur_pos)
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.dismiss()
            self.cancelled.emit()

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint()
        self.cur_pos = pos
        if self.mouse_down:
            if not self.custom_dragging and (pos - self.press_pos).manhattanLength() >= 10:
                self.custom_dragging = True
                self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self._update_hover(pos)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self.mouse_down:
            return
        self.mouse_down = False
        keep_open = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        src_r = None
        snapped_box = None

        if self.custom_dragging:
            self.custom_dragging = False
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            r = QRect(self.press_pos, event.position().toPoint()).normalized()
            if r.width() >= 12 and r.height() >= 12:
                src_r = QRect(
                    int(round(r.x() * self.dpr)),
                    int(round(r.y() * self.dpr)),
                    int(round(r.width() * self.dpr)),
                    int(round(r.height() * self.dpr)),
                )
        elif self.hovered_box is not None:
            x1, y1, x2, y2 = self.hovered_box
            src_r = QRect(x1, y1, x2 - x1, y2 - y1)
            snapped_box = self.hovered_box

        if src_r is not None and not self.frozen_pixmap.isNull():
            pix = self.frozen_pixmap.copy(src_r)
            pix.setDevicePixelRatio(1.0)
            if not keep_open:
                self.dismiss()
            else:
                if snapped_box is not None:
                    self.captured_boxes.append(snapped_box)
                self.update()
            self.captured.emit(pix)
        elif not keep_open:
            self.dismiss()
            self.cancelled.emit()
