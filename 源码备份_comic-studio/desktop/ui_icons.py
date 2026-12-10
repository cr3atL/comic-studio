# -*- coding: utf-8 -*-
"""
漫创工坊 ComicStudio — 高清抗锯齿矢量线稿图标引擎（纯 PyQt6 QPainter，零外部 SVG 依赖）
替代全界面粗糙系统 Emoji，保证在任意 Windows 10/11、任意 DPI 下呈现 Linear / Figma 级锐利矢量图标。
"""
import math
from PyQt6.QtCore import Qt, QPointF, QRectF
from PyQt6.QtGui import QIcon, QPixmap, QPainter, QPen, QColor, QPainterPath, QBrush

_ICON_CACHE = {}


def make_icon(name: str, color: str = "#cbd5e1", size: int = 16, stroke: float = 1.75) -> QIcon:
    key = (name, color, size, round(stroke, 2))
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    # 2x 超采样抗锯齿，在高分屏上边缘极度顺滑
    dpr = 2
    px = size * dpr
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(px / 24.0, px / 24.0)

    col = QColor(color)
    pen = QPen(col, stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    _draw_glyph(p, name, col)
    p.end()

    pm.setDevicePixelRatio(dpr)
    ico = QIcon(pm)
    _ICON_CACHE[key] = ico
    return ico


def make_pixmap(name: str, color: str = "#cbd5e1", size: int = 24, stroke: float = 1.75) -> QPixmap:
    return make_icon(name, color=color, size=size, stroke=stroke).pixmap(size, size)


def _draw_glyph(p: QPainter, name: str, col: QColor):
    if name == "library":
        p.drawRoundedRect(QRectF(3, 4, 4, 16), 0.8, 0.8)
        p.drawRoundedRect(QRectF(9, 4, 4, 16), 0.8, 0.8)
        p.drawLine(QPointF(15, 4.5), QPointF(20.5, 20))
    elif name == "brand":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        p.drawRoundedRect(QRectF(1, 1, 22, 22), 3, 3)
        p.setBrush(QColor("#212528"))
        path = QPainterPath()
        path.moveTo(5.5, 5.5)
        path.lineTo(18, 5.5)
        path.lineTo(10, 13.5)
        path.lineTo(5.5, 13.5)
        path.closeSubpath()
        path.moveTo(18.5, 7)
        path.lineTo(18.5, 18.5)
        path.lineTo(7, 18.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "more":
        p.setBrush(QBrush(col))
        for x in (5, 12, 19):
            p.drawEllipse(QPointF(x, 12), 1, 1)
    elif name == "tools":
        p.drawRoundedRect(QRectF(3, 8, 18, 12), 2, 2)
        p.drawRoundedRect(QRectF(9, 4, 6, 4), 1, 1)
        p.drawLine(QPointF(3, 12.5), QPointF(21, 12.5))
    elif name == "restore":
        p.drawArc(QRectF(4.5, 4, 15.5, 16), -95 * 16, 255 * 16)
        p.drawLine(QPointF(3.5, 5.5), QPointF(3.5, 11))
        p.drawLine(QPointF(3.5, 11), QPointF(9, 11))
    elif name == "grid":
        for x, y in ((3.5, 3.5), (13.5, 3.5), (3.5, 13.5), (13.5, 13.5)):
            p.drawRoundedRect(QRectF(x, y, 7, 7), 1.8, 1.8)

    elif name == "plus":
        p.drawLine(QPointF(12, 5), QPointF(12, 19))
        p.drawLine(QPointF(5, 12), QPointF(19, 12))

    elif name == "minus":
        p.drawLine(QPointF(5, 12), QPointF(19, 12))

    elif name == "close":
        p.drawLine(QPointF(6.5, 6.5), QPointF(17.5, 17.5))
        p.drawLine(QPointF(17.5, 6.5), QPointF(6.5, 17.5))

    elif name == "arrow_left":
        p.drawLine(QPointF(19, 12), QPointF(5.5, 12))
        p.drawLine(QPointF(11.5, 6), QPointF(5.5, 12))
        p.drawLine(QPointF(11.5, 18), QPointF(5.5, 12))

    elif name == "arrow_right":
        p.drawLine(QPointF(5, 12), QPointF(18.5, 12))
        p.drawLine(QPointF(12.5, 6), QPointF(18.5, 12))
        p.drawLine(QPointF(12.5, 18), QPointF(18.5, 12))

    elif name == "arrow_up":
        p.drawLine(QPointF(12, 18.5), QPointF(12, 5.5))
        p.drawLine(QPointF(6.5, 11), QPointF(12, 5.5))
        p.drawLine(QPointF(17.5, 11), QPointF(12, 5.5))

    elif name == "arrow_down":
        p.drawLine(QPointF(12, 5.5), QPointF(12, 18.5))
        p.drawLine(QPointF(6.5, 13), QPointF(12, 18.5))
        p.drawLine(QPointF(17.5, 13), QPointF(12, 18.5))

    elif name == "refresh":
        p.drawArc(QRectF(4.5, 4.5, 15, 15), 35 * 16, 285 * 16)
        p.drawLine(QPointF(19.5, 4.5), QPointF(19.5, 9.5))
        p.drawLine(QPointF(19.5, 9.5), QPointF(14.8, 9.5))

    elif name == "search":
        p.drawEllipse(QRectF(4, 4, 12.5, 12.5))
        p.drawLine(QPointF(15, 15), QPointF(20, 20))

    elif name == "trash":
        p.drawLine(QPointF(4, 6.5), QPointF(20, 6.5))
        p.drawRoundedRect(QRectF(9, 3.5, 6, 3), 1, 1)
        path = QPainterPath()
        path.moveTo(6, 6.5)
        path.lineTo(7, 19.5)
        path.quadTo(7.2, 20.8, 8.5, 20.8)
        path.lineTo(15.5, 20.8)
        path.quadTo(16.8, 20.8, 17, 19.5)
        path.lineTo(18, 6.5)
        p.drawPath(path)
        p.drawLine(QPointF(10, 10.5), QPointF(10, 17))
        p.drawLine(QPointF(14, 10.5), QPointF(14, 17))

    elif name == "edit":
        path = QPainterPath()
        path.moveTo(15.5, 4.5)
        path.lineTo(19.5, 8.5)
        path.lineTo(9, 19)
        path.lineTo(4.5, 19.5)
        path.lineTo(5, 15)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(13.2, 6.8), QPointF(17.2, 10.8))

    elif name == "folder":
        path = QPainterPath()
        path.moveTo(3.5, 7)
        path.quadTo(3.5, 5, 5.5, 5)
        path.lineTo(9.5, 5)
        path.lineTo(11.5, 7.5)
        path.lineTo(18.5, 7.5)
        path.quadTo(20.5, 7.5, 20.5, 9.5)
        path.lineTo(20.5, 17.5)
        path.quadTo(20.5, 19.5, 18.5, 19.5)
        path.lineTo(5.5, 19.5)
        path.quadTo(3.5, 19.5, 3.5, 17.5)
        path.closeSubpath()
        p.drawPath(path)

    elif name == "download":
        p.drawLine(QPointF(12, 4), QPointF(12, 15))
        p.drawLine(QPointF(7.5, 10.8), QPointF(12, 15.3))
        p.drawLine(QPointF(16.5, 10.8), QPointF(12, 15.3))
        path = QPainterPath()
        path.moveTo(4, 16)
        path.lineTo(4, 18.5)
        path.quadTo(4, 20, 5.5, 20)
        path.lineTo(18.5, 20)
        path.quadTo(20, 20, 20, 18.5)
        path.lineTo(20, 16)
        p.drawPath(path)

    elif name == "upload":
        p.drawLine(QPointF(12, 15.5), QPointF(12, 4.5))
        p.drawLine(QPointF(7.5, 8.8), QPointF(12, 4.3))
        p.drawLine(QPointF(16.5, 8.8), QPointF(12, 4.3))
        path = QPainterPath()
        path.moveTo(4, 16)
        path.lineTo(4, 18.5)
        path.quadTo(4, 20, 5.5, 20)
        path.lineTo(18.5, 20)
        path.quadTo(20, 20, 20, 18.5)
        path.lineTo(20, 16)
        p.drawPath(path)

    elif name == "scissors":
        p.drawEllipse(QRectF(4, 4.5, 4.8, 4.8))
        p.drawEllipse(QRectF(4, 14.7, 4.8, 4.8))
        p.drawLine(QPointF(8.2, 8.4), QPointF(19.5, 18))
        p.drawLine(QPointF(8.2, 15.6), QPointF(19.5, 6))

    elif name == "target":
        p.drawEllipse(QRectF(4, 4, 16, 16))
        p.drawEllipse(QRectF(8.5, 8.5, 7, 7))
        p.setBrush(QBrush(col))
        p.drawEllipse(QRectF(11.1, 11.1, 1.8, 1.8))

    elif name == "camera":
        p.drawRoundedRect(QRectF(3.5, 7, 17, 12.5), 2.2, 2.2)
        path = QPainterPath()
        path.moveTo(8, 7)
        path.lineTo(9.5, 4.5)
        path.lineTo(14.5, 4.5)
        path.lineTo(16, 7)
        p.drawPath(path)
        p.drawEllipse(QRectF(8.7, 10, 6.6, 6.6))

    elif name == "save":
        p.drawRoundedRect(QRectF(4, 4, 16, 16), 2.2, 2.2)
        p.drawRect(QRectF(7.5, 4, 9, 5.5))
        p.drawRoundedRect(QRectF(7.5, 13, 9, 7), 1, 1)

    elif name == "sparkles":
        path = QPainterPath()
        path.moveTo(11, 3.5)
        path.quadTo(11.4, 10.6, 18.5, 11)
        path.quadTo(11.4, 11.4, 11, 18.5)
        path.quadTo(10.6, 11.4, 3.5, 11)
        path.quadTo(10.6, 10.6, 11, 3.5)
        p.drawPath(path)
        p.drawLine(QPointF(18.5, 16), QPointF(18.5, 20))
        p.drawLine(QPointF(16.5, 18), QPointF(20.5, 18))

    elif name == "broom":
        p.drawLine(QPointF(19, 4.5), QPointF(11, 12.5))
        path = QPainterPath()
        path.moveTo(9, 11)
        path.lineTo(13, 15)
        path.lineTo(8.5, 20)
        path.lineTo(4, 15.5)
        path.closeSubpath()
        p.drawPath(path)

    elif name == "zap":
        path = QPainterPath()
        path.moveTo(13.5, 3)
        path.lineTo(5.5, 13.2)
        path.lineTo(11.5, 13.2)
        path.lineTo(10.5, 21)
        path.lineTo(18.5, 10.8)
        path.lineTo(12.5, 10.8)
        path.closeSubpath()
        p.drawPath(path)

    elif name == "shield":
        path = QPainterPath()
        path.moveTo(12, 3.5)
        path.lineTo(19.2, 6.4)
        path.lineTo(19.2, 12.2)
        path.quadTo(19.2, 17.6, 12, 20.8)
        path.quadTo(4.8, 17.6, 4.8, 12.2)
        path.lineTo(4.8, 6.4)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(9.2, 12.2), QPointF(11.2, 14.3))
        p.drawLine(QPointF(11.2, 14.3), QPointF(15.2, 9.8))

    elif name == "music":
        p.drawLine(QPointF(9, 17.5), QPointF(9, 6.2))
        p.drawLine(QPointF(18.5, 15.5), QPointF(18.5, 4.5))
        p.drawLine(QPointF(9, 6.2), QPointF(18.5, 4.5))
        p.drawEllipse(QRectF(5, 15.5, 4, 3.5))
        p.drawEllipse(QRectF(14.5, 13.5, 4, 3.5))

    elif name == "subtitles":
        p.drawRoundedRect(QRectF(3.5, 5, 17, 14), 2.2, 2.2)
        p.drawLine(QPointF(7, 11.5), QPointF(13.5, 11.5))
        p.drawLine(QPointF(15.5, 11.5), QPointF(17, 11.5))
        p.drawLine(QPointF(7, 15), QPointF(10, 15))
        p.drawLine(QPointF(12.2, 15), QPointF(17, 15))

    elif name == "mic":
        p.drawRoundedRect(QRectF(9, 3.5, 6, 10.5), 3, 3)
        p.drawArc(QRectF(5.5, 7.5, 13, 10), 180 * 16, 180 * 16)
        p.drawLine(QPointF(12, 17.5), QPointF(12, 20.5))
        p.drawLine(QPointF(8.5, 20.5), QPointF(15.5, 20.5))

    elif name == "globe":
        p.drawEllipse(QRectF(3.5, 3.5, 17, 17))
        p.drawEllipse(QRectF(8, 3.5, 8, 17))
        p.drawLine(QPointF(3.8, 12), QPointF(20.2, 12))

    elif name == "rocket":
        path = QPainterPath()
        path.moveTo(12, 3.2)
        path.quadTo(17.5, 6.5, 16.5, 14.5)
        path.lineTo(12, 18)
        path.lineTo(7.5, 14.5)
        path.quadTo(6.5, 6.5, 12, 3.2)
        p.drawPath(path)
        p.drawEllipse(QRectF(10.3, 8.2, 3.4, 3.4))
        p.drawLine(QPointF(7.5, 14.5), QPointF(4.8, 17.2))
        p.drawLine(QPointF(16.5, 14.5), QPointF(19.2, 17.2))
        p.drawLine(QPointF(12, 18), QPointF(12, 20.8))

    elif name == "eye":
        path = QPainterPath()
        path.moveTo(3, 12)
        path.quadTo(12, 4.5, 21, 12)
        path.quadTo(12, 19.5, 3, 12)
        p.drawPath(path)
        p.drawEllipse(QRectF(9.4, 9.4, 5.2, 5.2))

    elif name == "settings":
        p.drawEllipse(QRectF(8.8, 8.8, 6.4, 6.4))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            x1 = 12 + math.cos(rad) * 6.2
            y1 = 12 + math.sin(rad) * 6.2
            x2 = 12 + math.cos(rad) * 8.6
            y2 = 12 + math.sin(rad) * 8.6
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    elif name == "film":
        p.drawRoundedRect(QRectF(3.5, 4.5, 17, 15), 2.2, 2.2)
        p.drawLine(QPointF(7.5, 4.5), QPointF(7.5, 19.5))
        p.drawLine(QPointF(16.5, 4.5), QPointF(16.5, 19.5))
        p.drawLine(QPointF(3.5, 9.5), QPointF(7.5, 9.5))
        p.drawLine(QPointF(3.5, 14.5), QPointF(7.5, 14.5))
        p.drawLine(QPointF(16.5, 9.5), QPointF(20.5, 9.5))
        p.drawLine(QPointF(16.5, 14.5), QPointF(20.5, 14.5))

    elif name == "book":
        p.drawRoundedRect(QRectF(4.5, 3.8, 15, 16.4), 2, 2)
        p.drawLine(QPointF(8.5, 3.8), QPointF(8.5, 20.2))
        p.drawLine(QPointF(11.5, 8.5), QPointF(16.5, 8.5))
        p.drawLine(QPointF(11.5, 12), QPointF(15.5, 12))

    elif name == "image":
        p.drawRoundedRect(QRectF(3.5, 4.5, 17, 15), 2.2, 2.2)
        p.drawEllipse(QRectF(7.2, 7.6, 2.6, 2.6))
        path = QPainterPath()
        path.moveTo(4.5, 17.5)
        path.lineTo(10, 12.2)
        path.lineTo(13.5, 15.5)
        path.lineTo(16.2, 12.8)
        path.lineTo(19.5, 16.8)
        p.drawPath(path)

    elif name == "file_text":
        path = QPainterPath()
        path.moveTo(6, 3.5)
        path.lineTo(14.5, 3.5)
        path.lineTo(18.5, 7.5)
        path.lineTo(18.5, 20.5)
        path.lineTo(6, 20.5)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(9, 11), QPointF(15.5, 11))
        p.drawLine(QPointF(9, 14.5), QPointF(15.5, 14.5))
        p.drawLine(QPointF(9, 17.5), QPointF(13, 17.5))

    elif name == "sidebar":
        p.drawRoundedRect(QRectF(3.5, 4.5, 17, 15), 2.2, 2.2)
        p.drawLine(QPointF(9.5, 4.5), QPointF(9.5, 19.5))

    else:
        p.drawEllipse(QRectF(6, 6, 12, 12))
