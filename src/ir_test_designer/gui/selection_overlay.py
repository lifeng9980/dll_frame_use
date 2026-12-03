"""Independent 8-direction selection handle overlay with masked center pass-through."""
from __future__ import annotations

from enum import Enum

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QRegion
from PySide6.QtWidgets import QWidget


class HandlePos(Enum):
    TOP_LEFT = 0
    TOP = 1
    TOP_RIGHT = 2
    RIGHT = 3
    BOTTOM_RIGHT = 4
    BOTTOM = 5
    BOTTOM_LEFT = 6
    LEFT = 7


_HANDLE_CURSORS: dict[HandlePos, Qt.CursorShape] = {
    HandlePos.TOP_LEFT: Qt.CursorShape.SizeFDiagCursor,
    HandlePos.BOTTOM_RIGHT: Qt.CursorShape.SizeFDiagCursor,
    HandlePos.TOP_RIGHT: Qt.CursorShape.SizeBDiagCursor,
    HandlePos.BOTTOM_LEFT: Qt.CursorShape.SizeBDiagCursor,
    HandlePos.TOP: Qt.CursorShape.SizeVerCursor,
    HandlePos.BOTTOM: Qt.CursorShape.SizeVerCursor,
    HandlePos.LEFT: Qt.CursorShape.SizeHorCursor,
    HandlePos.RIGHT: Qt.CursorShape.SizeHorCursor,
}


class ResizeHandleOverlay(QWidget):
    """8-handle overlay masked to handle rects so center clicks pass straight to the widget."""

    HANDLE_SIZE = 7
    MARGIN = 4

    handle_pressed = Signal(str, object, QPoint)  # widget_id, HandlePos, global_pos
    handle_moved = Signal(QPoint)  # global_pos
    handle_released = Signal()

    def __init__(self, widget_id: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.widget_id = widget_id
        self.is_primary = True
        self._handles: dict[HandlePos, QRect] = {}
        self._dragging_handle = False
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setMouseTracking(True)

    def sync_to_rect(self, target_rect: QRect, *, is_primary: bool) -> None:
        self.is_primary = is_primary
        m = self.MARGIN
        self.setGeometry(target_rect.adjusted(-m, -m, m, m))
        w, h = self.width(), self.height()
        s = self.HANDLE_SIZE
        hs = s // 2
        cx, cy = w // 2, h // 2
        self._handles = {
            HandlePos.TOP_LEFT: QRect(0, 0, s, s),
            HandlePos.TOP: QRect(cx - hs, 0, s, s),
            HandlePos.TOP_RIGHT: QRect(w - s, 0, s, s),
            HandlePos.RIGHT: QRect(w - s, cy - hs, s, s),
            HandlePos.BOTTOM_RIGHT: QRect(w - s, h - s, s, s),
            HandlePos.BOTTOM: QRect(cx - hs, h - s, s, s),
            HandlePos.BOTTOM_LEFT: QRect(0, h - s, s, s),
            HandlePos.LEFT: QRect(0, cy - hs, s, s),
        }
        region = QRegion()
        for rect in self._handles.values():
            region = region.united(QRegion(rect.adjusted(-1, -1, 1, 1)))
        self.setMask(region)
        self.raise_()
        self.show()
        self.update()

    def hit_test(self, local_pos: QPoint) -> HandlePos | None:
        for hp, rect in self._handles.items():
            if rect.adjusted(-2, -2, 2, 2).contains(local_pos):
                return hp
        return None

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        border_color = QColor("#2563eb") if self.is_primary else QColor("#60a5fa")
        fill_color = QColor("#2563eb") if self.is_primary else QColor("#ffffff")
        painter.setPen(QPen(border_color, 1.5 if self.is_primary else 1.0))
        for rect in self._handles.values():
            painter.fillRect(rect, fill_color)
            painter.drawRect(rect)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging_handle:
            self.handle_moved.emit(event.globalPosition().toPoint())
            event.accept()
            return
        hp = self.hit_test(event.position().toPoint())
        if hp is not None:
            self.setCursor(_HANDLE_CURSORS[hp])
            event.accept()
            return
        self.setCursor(Qt.CursorShape.ArrowCursor)
        event.ignore()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            hp = self.hit_test(event.position().toPoint())
            if hp is not None:
                self._dragging_handle = True
                self.handle_pressed.emit(self.widget_id, hp, event.globalPosition().toPoint())
                event.accept()
                return
        event.ignore()

    def mouseReleaseEvent(self, event) -> None:
        if self._dragging_handle and event.button() == Qt.MouseButton.LeftButton:
            self._dragging_handle = False
            self.handle_released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)
