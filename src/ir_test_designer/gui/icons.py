"""Lightweight industry-standard alignment & layout icons for toolbar actions."""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap


def _draw_icon(kind: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    pen = QPen(QColor("#334155"), 1.2)
    accent = QColor("#2563eb")
    fill = QColor("#94a3b8")
    p.setPen(pen)

    if kind == "left":
        p.setPen(QPen(accent, 1.5)); p.drawLine(2, 2, 2, 14)
        p.fillRect(4, 3, 9, 4, fill); p.fillRect(4, 9, 6, 4, fill)
    elif kind == "right":
        p.setPen(QPen(accent, 1.5)); p.drawLine(14, 2, 14, 14)
        p.fillRect(3, 3, 9, 4, fill); p.fillRect(6, 9, 6, 4, fill)
    elif kind == "center_h":
        p.setPen(QPen(accent, 1.2)); p.drawLine(8, 1, 8, 15)
        p.fillRect(3, 3, 10, 4, fill); p.fillRect(5, 9, 6, 4, fill)
    elif kind == "top":
        p.setPen(QPen(accent, 1.5)); p.drawLine(2, 2, 14, 2)
        p.fillRect(3, 4, 4, 9, fill); p.fillRect(9, 4, 4, 6, fill)
    elif kind == "bottom":
        p.setPen(QPen(accent, 1.5)); p.drawLine(2, 14, 14, 14)
        p.fillRect(3, 3, 4, 9, fill); p.fillRect(9, 6, 4, 6, fill)
    elif kind == "center_v":
        p.setPen(QPen(accent, 1.2)); p.drawLine(1, 8, 15, 8)
        p.fillRect(3, 3, 4, 10, fill); p.fillRect(9, 5, 4, 6, fill)
    elif kind == "same_width":
        p.fillRect(3, 3, 10, 4, fill); p.fillRect(3, 9, 10, 4, accent)
    elif kind == "same_height":
        p.fillRect(3, 3, 4, 10, fill); p.fillRect(9, 3, 4, 10, accent)
    elif kind == "same_size":
        p.drawRect(QRectF(2, 2, 7, 7)); p.fillRect(6, 6, 8, 8, accent)
    elif kind == "distribute_h":
        p.fillRect(2, 4, 3, 8, fill); p.fillRect(7, 4, 3, 8, accent); p.fillRect(12, 4, 3, 8, fill)
    elif kind == "distribute_v":
        p.fillRect(4, 2, 8, 3, fill); p.fillRect(4, 7, 8, 3, accent); p.fillRect(4, 12, 8, 3, fill)
    elif kind == "front":
        p.drawRect(QRectF(2, 2, 8, 8)); p.fillRect(6, 6, 8, 8, accent)
    elif kind == "back":
        p.fillRect(2, 2, 8, 8, accent); p.drawRect(QRectF(6, 6, 8, 8))
    p.end()
    return QIcon(pm)


_CACHE: dict[str, QIcon] = {}


def alignment_icon(kind: str) -> QIcon:
    if kind not in _CACHE:
        _CACHE[kind] = _draw_icon(kind)
    return _CACHE[kind]
