"""Bounded CPU live display, independent from the offline silx plots.

All methods run on the GUI thread. Contiguous, read-only U16/U32 frames may
share an immutable allocation of exactly one frame. Other inputs are copied
so a slice cannot retain its acquisition batch.
"""
from time import monotonic

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets


class LiveCanvas(QtWidgets.QWidget):
    """One pending frame plus one displayed frame; conversion occurs on paint.

    frame_painted is emitted after QPainter.end() for a newly submitted frame.
    It observes Qt painting, not OS compositor presentation or detector FPS.
    Repaints/exposures of the same frame increment paint_events only.
    """

    frame_painted = QtCore.Signal(int, float)
    pixel_hovered = QtCore.Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMouseTracking(True)
        self._pending = self._current = None
        self._sequence = self._pending_sequence = self._current_sequence = 0
        self._image = QtGui.QImage()
        self._levels = None
        self._levels_dirty = False
        self._hover_position = None
        self.reset_metrics()

    @property
    def current_frame(self):
        """The original DN array for the last drawn frame (read-only)."""
        return self._current

    @property
    def display_image(self):
        return QtGui.QImage(self._image)

    def reset_metrics(self):
        """Reset counters/times without requesting or fabricating a paint."""
        self._received = self._painted = self._paint_events = self._replaced = 0
        self._first_paint = self._last_paint = None

    def display_metrics(self):
        return dict(received_frames=self._received, painted_frames=self._painted,
                    paint_events=self._paint_events, replaced_frames=self._replaced,
                    pending_frames=int(self._pending is not None),
                    first_paint_at=self._first_paint, last_paint_at=self._last_paint,
                    last_painted_sequence=self._current_sequence)

    def clear(self):
        self._pending = self._current = None
        self._image = QtGui.QImage()
        self._hover_position = None
        self.pixel_hovered.emit(None)
        self.update()

    def submit_frame(self, frame):
        """Queue the latest frame; no per-frame timer, conversion or histogram."""
        if (not isinstance(frame, np.ndarray) or frame.ndim != 2 or not frame.size
                or frame.dtype not in (np.dtype("uint16"), np.dtype("uint32"))):
            raise ValueError("Live display requires a nonempty native U16/U32 image")
        owner = frame if frame.flags.owndata else frame.base
        if not (frame.flags.c_contiguous and not frame.flags.writeable
                and isinstance(owner, np.ndarray) and owner.flags.owndata
                and not owner.flags.writeable and owner.nbytes == frame.nbytes):
            frame = np.array(frame, copy=True, order="C")
            frame.flags.writeable = False
        if self._pending is not None:
            self._replaced += 1
        self._received += 1
        self._sequence += 1
        self._pending, self._pending_sequence = frame, self._sequence
        self.update()

    def set_levels(self, low=None, high=None):
        """None/None selects per-frame min/max; otherwise use explicit DN limits."""
        if low is None and high is None:
            levels = None
        else:
            if low is None or high is None or not np.isfinite([low, high]).all() or high <= low:
                raise ValueError("Gray limits must be finite with upper > lower")
            levels = (float(low), float(high))
        if levels != self._levels:
            self._levels = levels
            self._levels_dirty = True
            self.update()

    def image_rect(self):
        """Aspect-preserving image rectangle, in widget logical coordinates."""
        if self._image.isNull():
            return QtCore.QRectF()
        area = QtCore.QRectF(self.contentsRect())
        factor = min(area.width() / self._image.width(), area.height() / self._image.height())
        width, height = self._image.width() * factor, self._image.height() * factor
        return QtCore.QRectF(area.center().x() - width / 2, area.center().y() - height / 2, width, height)

    def pixel_at(self, position):
        rect = self.image_rect()
        if (self._current is None or rect.isEmpty() or not rect.contains(position)
                or position.x() >= rect.right() or position.y() >= rect.bottom()):
            return None
        height, width = self._current.shape
        x = min(width - 1, int((position.x() - rect.left()) * width / rect.width()))
        y = min(height - 1, int((position.y() - rect.top()) * height / rect.height()))
        return x, y, int(self._current[y, x])

    def mouseMoveEvent(self, event):
        self._hover_position = event.position()
        self.pixel_hovered.emit(self.pixel_at(self._hover_position))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_position = None
        self.pixel_hovered.emit(None)
        super().leaveEvent(event)

    def _convert(self):
        frame = self._current
        low, high = self._levels if self._levels is not None else (int(frame.min()), int(frame.max()))
        if high <= low:
            gray = np.zeros(frame.shape, dtype=np.uint8)
        else:
            # U32 needs float64 to preserve small differences near its upper range.
            scaled = frame.astype(np.float64 if frame.dtype.itemsize == 4 else np.float32)
            scaled -= low
            scaled /= high - low
            scaled *= 255.0
            np.clip(scaled, 0, 255, out=scaled)
            gray = scaled.astype(np.uint8)
        height, width = gray.shape
        self._image = QtGui.QImage(gray.data, width, height, gray.strides[0],
                                  QtGui.QImage.Format.Format_Grayscale8).copy()
        self._levels_dirty = False

    def paintEvent(self, event):
        new_frame = self._pending is not None
        if new_frame:
            self._current, self._pending = self._pending, None
            self._current_sequence = self._pending_sequence
        if self._current is not None and (new_frame or self._levels_dirty):
            self._convert()
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), self.palette().brush(QtGui.QPalette.ColorRole.Dark))
        if not self._image.isNull():
            painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawImage(self.image_rect(), self._image)
        painter.end()
        self._paint_events += 1
        if new_frame:
            when = monotonic()
            self._painted += 1
            if self._first_paint is None:
                self._first_paint = when
            self._last_paint = when
            if self._hover_position is not None:
                self.pixel_hovered.emit(self.pixel_at(self._hover_position))
            self.frame_painted.emit(self._current_sequence, when)
