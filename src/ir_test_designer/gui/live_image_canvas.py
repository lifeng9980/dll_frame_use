"""High-FPS CPU live image widget modeled on ``irworkbench.gui.live_canvas.LiveCanvas``.

Key optimizations over matplotlib-backed ``silx.gui.plot.Plot2D``:
- Single-slot pending frame + ``QPainter.drawImage(QImage.Format_Grayscale8)`` (no matplotlib replot).
- 65536-entry ``uint8`` LUT for ``uint16`` frames with optional ``65535 - x`` inversion folded
  directly into the LUT (zero float32/uint16 temporary array allocation per frame).
- Subsampled ``[::4, ::4]`` 2%–98% percentile auto-levels updated periodically (every 15 frames)
  instead of sorting all 327,680 pixels every frame.
- Drop-in ``addImage`` / ``getImage`` compatibility shim for Runner and tests.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QWidget


class _ImageHandle:
    """Lightweight ``silx`` ImageData-compatible handle returned by ``getImage()``."""

    def __init__(self, legend: str, data: np.ndarray, *, invert_uint16: bool = False) -> None:
        self._legend = legend
        self._data = data
        self._invert_uint16 = invert_uint16

    def getLegend(self) -> str:  # noqa: N802 - silx API
        return self._legend

    def getData(self) -> np.ndarray:  # noqa: N802 - silx API
        if self._invert_uint16 and self._data.dtype == np.uint16:
            return (np.uint16(65535) - self._data).astype(np.uint16, copy=False)
        return self._data


class LiveImageCanvas(QWidget):
    """Bounded-latency live 2D grayscale viewer for 50+ FPS infrared frame streams."""

    _BAR_HEIGHT = 22
    _COLORBAR_WIDTH = 48
    _AUTO_LEVEL_STRIDE = 15

    def __init__(self, parent: QWidget | None = None, *, title: str = "") -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMouseTracking(True)
        self._title = title
        self._legend = "live"
        self._pending: np.ndarray | None = None
        self._pending_invert = False
        self._current: np.ndarray | None = None
        self._current_invert = False
        self._image = QImage()
        self._gray_buf: np.ndarray | None = None  # keeps QImage backing buffer alive
        self._levels: tuple[float, float] = (0.0, 65535.0)
        self._auto_levels = True
        self._frame_counter = 0
        self._lut_key: tuple[int, int, bool] | None = None
        self._lut: np.ndarray | None = None
        self._hover_pos: QPointF | None = None
        self._hover_text = ""

    # -- fast live API -----------------------------------------------------
    def submit_raw_frame(self, frame: np.ndarray, *, invert_uint16: bool = True, legend: str = "live") -> None:
        """Queue the newest raw 2D frame without allocating an inverted copy."""
        arr = np.asarray(frame)
        if arr.ndim != 2 or arr.size == 0:
            return
        self._legend = legend
        self._pending = arr
        self._pending_invert = bool(invert_uint16 and arr.dtype == np.uint16)
        self.update()

    # -- silx Plot2D compatibility shim ------------------------------------
    def addImage(  # noqa: N802 - silx API
        self,
        data: Any,
        *,
        legend: str = "live",
        colormap: Any = None,
        replace: bool = True,
        resetzoom: bool = False,
        **_kwargs: Any,
    ) -> None:
        """Accept an already-prepared 2D array (compatibility with ``silx.Plot2D``)."""
        arr = np.asarray(data)
        if arr.ndim != 2 or arr.size == 0:
            return
        if colormap is not None:
            vmin = getattr(colormap, "getVMin", lambda: None)()
            vmax = getattr(colormap, "getVMax", lambda: None)()
            if vmin is not None and vmax is not None and math.isfinite(float(vmin)) and math.isfinite(float(vmax)) and float(vmax) > float(vmin):
                self._levels = (float(vmin), float(vmax))
                self._auto_levels = False
        self._legend = legend
        self._pending = arr
        self._pending_invert = False
        self.update()

    def getImage(self, legend: str | None = None) -> _ImageHandle | None:  # noqa: N802 - silx API
        frame = self._pending if self._pending is not None else self._current
        if frame is None:
            return None
        invert = self._pending_invert if self._pending is not None else self._current_invert
        if legend is not None and legend != self._legend:
            return None
        return _ImageHandle(self._legend, frame, invert_uint16=invert)

    def clear(self) -> None:
        self._pending = None
        self._current = None
        self._image = QImage()
        self._gray_buf = None
        self._hover_text = ""
        self.update()

    # -- conversion --------------------------------------------------------
    def _update_auto_levels(self, frame: np.ndarray, invert: bool) -> None:
        """Fast 2%–98% percentile on a 1/16th strided view (~0.16 ms for 640×512)."""
        sub = frame[::4, ::4]
        if invert:
            p2, p98 = np.percentile(sub, (2.0, 98.0))
            lo = float(65535.0 - float(p98))
            hi = float(65535.0 - float(p2))
        else:
            p2, p98 = np.percentile(sub, (2.0, 98.0))
            lo, hi = float(p2), float(p98)
        if math.isfinite(lo) and math.isfinite(hi) and hi > lo:
            self._levels = (lo, hi)

    def _lut_for_uint16(self, lo: float, hi: float, invert: bool) -> np.ndarray:
        key = (int(round(lo)), int(round(hi)), invert)
        if self._lut_key == key and self._lut is not None:
            return self._lut
        vals = np.arange(65536, dtype=np.float32)
        if invert:
            vals = 65535.0 - vals
        span = max(hi - lo, 1.0)
        scaled = (vals - float(lo)) * (255.0 / span)
        np.clip(scaled, 0.0, 255.0, out=scaled)
        self._lut = scaled.astype(np.uint8)
        self._lut_key = key
        return self._lut

    def _convert(self, frame: np.ndarray, invert: bool) -> None:
        self._frame_counter += 1
        if self._auto_levels and (self._frame_counter == 1 or self._frame_counter % self._AUTO_LEVEL_STRIDE == 0):
            self._update_auto_levels(frame, invert)
        lo, hi = self._levels
        if frame.dtype == np.uint16:
            lut = self._lut_for_uint16(lo, hi, invert)
            gray = np.ascontiguousarray(lut[frame])
        else:
            span = hi - lo
            if span <= 0.0:
                gray = np.zeros(frame.shape, dtype=np.uint8)
            else:
                scaled = frame.astype(np.float32, copy=True)
                scaled -= float(lo)
                scaled *= 255.0 / float(span)
                np.clip(scaled, 0.0, 255.0, out=scaled)
                gray = np.ascontiguousarray(scaled.astype(np.uint8))
        height, width = gray.shape
        self._gray_buf = gray
        self._image = QImage(gray.data, width, height, int(gray.strides[0]), QImage.Format.Format_Grayscale8)

    # -- geometry & hover --------------------------------------------------
    def _image_rect(self) -> QRectF:
        area = QRectF(
            6.0,
            6.0,
            max(1.0, self.width() - self._COLORBAR_WIDTH - 14.0),
            max(1.0, self.height() - self._BAR_HEIGHT - 10.0),
        )
        if self._image.isNull():
            return area
        scale = min(area.width() / self._image.width(), area.height() / self._image.height())
        w = self._image.width() * scale
        h = self._image.height() * scale
        return QRectF(area.center().x() - w / 2.0, area.center().y() - h / 2.0, w, h)

    def _update_hover(self) -> None:
        if self._current is None or self._hover_pos is None:
            self._hover_text = ""
            return
        rect = self._image_rect()
        if rect.isEmpty() or not rect.contains(self._hover_pos):
            self._hover_text = ""
            return
        h, w = self._current.shape
        x = min(w - 1, max(0, int((self._hover_pos.x() - rect.left()) * w / rect.width())))
        y = min(h - 1, max(0, int((self._hover_pos.y() - rect.top()) * h / rect.height())))
        raw = int(self._current[y, x])
        dn = (65535 - raw) if self._current_invert else raw
        self._hover_text = f"X: {x}   Y: {y}   DN: {dn}"

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hover_pos = event.position()
        self._update_hover()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hover_pos = None
        self._hover_text = ""
        self.update()
        super().leaveEvent(event)

    # -- paint -------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._pending is not None:
            self._current = self._pending
            self._current_invert = self._pending_invert
            self._pending = None
            self._convert(self._current, self._current_invert)
            self._update_hover()

        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#181b20"))

        img_rect = self._image_rect()
        if not self._image.isNull():
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawImage(img_rect, self._image)
        else:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(img_rect, Qt.AlignmentFlag.AlignCenter, self._title or "等待实时图像…")

        # Thin grayscale colorbar on the right.
        cb_x = self.width() - self._COLORBAR_WIDTH + 6
        cb_top = 18
        cb_h = max(24, self.height() - self._BAR_HEIGHT - 34)
        cb_rect = QRectF(cb_x, cb_top, 12, cb_h)
        grad = QLinearGradient(cb_rect.topLeft(), cb_rect.bottomLeft())
        grad.setColorAt(0.0, QColor("#ffffff"))
        grad.setColorAt(1.0, QColor("#000000"))
        painter.fillRect(cb_rect, grad)
        painter.setPen(QPen(QColor("#475569"), 1))
        painter.drawRect(cb_rect)

        font = QFont(self.font())
        font.setPointSize(8)
        painter.setFont(font)
        painter.setPen(QColor("#cbd5e1"))
        lo, hi = self._levels
        painter.drawText(QRectF(cb_x - 4, 2, self._COLORBAR_WIDTH, 14), Qt.AlignmentFlag.AlignLeft, f"{hi:.0f}")
        painter.drawText(
            QRectF(cb_x - 4, cb_top + cb_h + 2, self._COLORBAR_WIDTH, 14),
            Qt.AlignmentFlag.AlignLeft,
            f"{lo:.0f}",
        )

        # Bottom status strip.
        bar_rect = QRectF(0, self.height() - self._BAR_HEIGHT, self.width(), self._BAR_HEIGHT)
        painter.fillRect(bar_rect, QColor("#111317"))
        dims = f"Dims: {self._current.shape[1]}×{self._current.shape[0]}" if self._current is not None else "Dims: --"
        info = f"{self._hover_text}   {dims}" if self._hover_text else dims
        painter.setPen(QColor("#cbd5e1"))
        painter.drawText(bar_rect.adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, info)
        painter.end()
