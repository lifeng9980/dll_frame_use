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
from ir_test_designer.core.preview_stats import preview_stats
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QDialog, QPushButton, QVBoxLayout, QWidget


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
    """Bounded-latency live 2D grayscale viewer for 50–200+ FPS infrared frame streams."""

    _HEADER_HEIGHT = 26
    _BAR_HEIGHT = 22
    _COLORBAR_WIDTH = 48
    _AUTO_LEVEL_STRIDE = 15

    def __init__(self, parent: QWidget | None = None, *, title: str = "") -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMouseTracking(True)
        self._title = title or "FX3 实时图像"
        self._legend = "live"
        self._pending: np.ndarray | None = None
        self._pending_invert = False
        self._pending_seq: int | None = None
        self._pending_generation: int = 0
        self._current: np.ndarray | None = None
        self._current_invert = False
        self._current_seq: int | None = None
        self._image = QImage()
        self._gray_buf: np.ndarray | None = None  # keeps QImage backing buffer alive
        self._levels: tuple[float, float] = (0.0, 65535.0)
        self._fixed_levels: tuple[float, float] | None = None
        self._auto_levels = True
        self._frame_counter = 0
        self._frame_no = 0
        self._lut_key: tuple[int, int, bool] | None = None
        self._lut: np.ndarray | None = None
        self._hover_pos: QPointF | None = None
        self._hover_text = ""
        self._analysis_dialogs: list[QDialog] = []
        self._statistics_mode = "sampled"
        self._stream_generation = 0
        self._last_seq: int | None = None
        self._preview_dropped = 0
        self._prev_mean_dn: float | None = None
        self._stats: dict[str, Any] = {}
        self._simulation_mode = False
        self._simulation_note = ""
        self._status_text = ""

        self._autoscale_btn = QPushButton("自动色阶", self)
        self._autoscale_btn.setToolTip("按当前帧 2%–98% 重新拉伸灰度")
        self._autoscale_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._autoscale_btn.setStyleSheet(
            "QPushButton { background:#272a33; color:#e2e8f0; border:1px solid #475569;"
            " border-radius:3px; padding:1px 6px; font-size:11px; }"
            "QPushButton:hover { background:#334155; border-color:#6877D4; }"
        )
        self._autoscale_btn.clicked.connect(self._reset_auto_levels)
        self._lock_btn = QPushButton("锁色阶", self)
        self._lock_btn.setCheckable(True)
        self._lock_btn.setToolTip("锁定当前灰度范围，对比调参前后亮度")
        self._lock_btn.setStyleSheet(self._autoscale_btn.styleSheet() +
                                     "QPushButton:checked { background:#245da0; }")
        self._lock_btn.clicked.connect(self._toggle_levels)

        self._silx_btn = QPushButton("silx 分析", self)
        self._silx_btn.setToolTip("定格当前帧并在完整 silx Plot2D 窗口中做剖面/ROI/伪彩/导出")
        self._silx_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._silx_btn.setStyleSheet(
            "QPushButton { background:#2b3248; color:#e2e8f0; border:1px solid #6877D4;"
            " border-radius:3px; padding:1px 6px; font-size:11px; }"
            "QPushButton:hover { background:#3b4668; }"
        )
        self._silx_btn.clicked.connect(self.open_silx_analysis)
        self._analysis_tip = self._silx_btn.toolTip()
        self._position_header_buttons()

    def _position_header_buttons(self) -> None:
        w = max(self.width(), 200)
        self._silx_btn.setGeometry(w - 72, 3, 66, 20)
        self._autoscale_btn.setGeometry(w - 142, 3, 66, 20)
        self._lock_btn.setGeometry(w - 204, 3, 58, 20)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._position_header_buttons()
        super().resizeEvent(event)

    def setGraphTitle(self, title: str) -> None:  # noqa: N802 - silx API
        if title != self._title:
            self._title = title
            self.update()

    def set_fixed_levels(self, lo: float, hi: float) -> None:
        """Pin the display LUT so brightness changes reflect DN changes (no auto-rescale)."""
        lo_f, hi_f = float(lo), float(hi)
        if not (math.isfinite(lo_f) and math.isfinite(hi_f)) or hi_f <= lo_f:
            raise ValueError(f"固定显示量程非法: {lo!r}..{hi!r}")
        self._lock_btn.setChecked(True)
        self._fixed_levels = (lo_f, hi_f)
        self._levels = (lo_f, hi_f)
        self._auto_levels = False
        self._prev_mean_dn = None
        self._lut_key = None
        self._lut = None
        self.update()

    def set_auto_levels(self) -> None:
        self._lock_btn.setChecked(False)
        self._fixed_levels = None
        self._auto_levels = True
        self._frame_counter = 0
        self._prev_mean_dn = None
        self.update()

    def getLevels(self) -> tuple[float, float]:  # noqa: N802 - silx API
        return self._levels

    def set_statistics_mode(self, mode: str) -> None:
        """``sampled`` (strided, fast preview) or ``full`` (all pixels, exact)."""
        token = str(mode or "").strip().lower()
        if token in ("full", "all", "全阵列"):
            token = "full"
        elif token in ("sampled", "sample", "抽样"):
            token = "sampled"
        else:
            raise ValueError(f"未知统计模式: {mode!r}")
        self._statistics_mode = token

    def set_stream_generation(self, generation: int) -> None:
        gen = int(generation)
        if gen == self._stream_generation:
            return
        self._reset_stream(gen)

    def _reset_stream(self, generation: int) -> None:
        self._stream_generation = int(generation)
        self._pending = None
        self._pending_seq = None
        self._current = None
        self._current_seq = None
        self._last_seq = None
        self._frame_no = 0
        self._prev_mean_dn = None
        self._stats = {}
        self._image = QImage()
        self._gray_buf = None
        self._hover_text = ""
        self.update()

    def set_simulation_mode(self, enabled: bool, note: str | None = None) -> None:
        self._simulation_mode = bool(enabled)
        if enabled:
            self._simulation_note = str(
                note or "仿真无响应模型：画面不代表探测器对 GPOL/积分时间的真实响应"
            )
        else:
            self._simulation_note = str(note or "")
        self.update()

    def is_simulation_mode(self) -> bool:
        return self._simulation_mode

    def getSimulationNote(self) -> str:
        return self._simulation_note

    def set_status_text(self, text: str) -> None:
        value = str(text or "")
        if value != self._status_text:
            self._status_text = value
            self.update()

    def getStats(self) -> dict[str, Any]:
        return dict(self._stats)

    def getPreviewDroppedFrames(self) -> int:
        return int(self._preview_dropped)

    def _toggle_levels(self, checked: bool) -> None:
        if checked:
            self.set_fixed_levels(*self._levels)
        else:
            self._reset_auto_levels()

    def _reset_auto_levels(self) -> None:
        self.set_auto_levels()
        if self._current is not None:
            self._update_auto_levels(self._current, self._current_invert)
            self._convert(self._current, self._current_invert)
            self.update()

    def set_analysis_busy(self, busy: bool) -> None:
        self._silx_btn.setEnabled(not busy)
        self._silx_btn.setText("流程中" if busy else "silx 分析")
        self._silx_btn.setToolTip("流程结束后可打开 silx 分析" if busy else self._analysis_tip)

    def open_silx_analysis(self) -> None:
        """Freeze the current frame into a full-featured ``silx.gui.plot.Plot2D`` window."""
        if not self._silx_btn.isEnabled():
            return
        handle = self.getImage()
        if handle is None:
            return
        data = np.array(handle.getData(), copy=True)
        try:
            from silx.gui.colors import Colormap
            from silx.gui.plot import Plot2D
        except Exception:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"silx 离线帧分析 - {data.shape[1]}×{data.shape[0]}")
        dlg.resize(780, 620)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(4, 4, 4, 4)
        plot = Plot2D(dlg, backend="matplotlib")
        lo, hi = self._levels
        cm = Colormap(name="gray", vmin=float(lo), vmax=float(hi)) if hi > lo else None
        if cm is not None:
            plot.addImage(data, legend="snapshot", colormap=cm, replace=True, resetzoom=True)
        else:
            plot.addImage(data, legend="snapshot", replace=True, resetzoom=True)
        y_axis = plot.getYAxis()
        if hasattr(y_axis, "setInverted"):
            y_axis.setInverted(True)
        plot.resetZoom()
        layout.addWidget(plot)
        self._analysis_dialogs.append(dlg)
        dlg.finished.connect(lambda _code, d=dlg: self._analysis_dialogs.remove(d) if d in self._analysis_dialogs else None)
        dlg.show()

    # -- fast live API -----------------------------------------------------
    def submit_raw_frame(
        self,
        frame: np.ndarray,
        *,
        invert_uint16: bool = True,
        legend: str = "live",
        frame_seq: int | None = None,
        stream_generation: int | None = None,
        timestamp: float | None = None,
    ) -> None:
        """Queue only the newest raw 2D frame (single-slot preview, no backlog)."""
        if stream_generation is not None and int(stream_generation) != self._stream_generation:
            self._reset_stream(int(stream_generation))
        arr = np.asarray(frame)
        if arr.ndim != 2 or arr.size == 0:
            return
        if frame_seq is not None:
            try:
                seq = int(frame_seq)
            except (TypeError, ValueError):
                seq = None
            if seq is not None and self._last_seq is not None and seq <= self._last_seq:
                return  # stale / duplicated frame number for this stream generation
            if seq is not None:
                self._last_seq = seq
                self._pending_seq = seq
        if self._pending is not None:
            self._preview_dropped += 1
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
        self._pending_seq = None
        self._current = None
        self._current_seq = None
        self._last_seq = None
        self._frame_no = 0
        self._prev_mean_dn = None
        self._stats = {}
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
        if self._fixed_levels is not None:
            self._levels = self._fixed_levels
            self._auto_levels = False
        elif self._auto_levels and (self._frame_counter == 1 or self._frame_counter % self._AUTO_LEVEL_STRIDE == 0):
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
        self._update_stats(frame, invert, lo, hi)
        height, width = gray.shape
        self._gray_buf = gray
        self._image = QImage(gray.data, width, height, int(gray.strides[0]), QImage.Format.Format_Grayscale8)

    def _update_stats(self, frame: np.ndarray, invert: bool, lo: float, hi: float) -> None:
        """Compute DN statistics for the shown frame, labelling sampled vs full-array scope."""
        sample = preview_stats(frame, invert=invert, full=self._statistics_mode == "full")
        if not sample:
            self._stats = {}
            return
        mean_dn = sample["mean_dn"]
        delta = None if self._prev_mean_dn is None else mean_dn - self._prev_mean_dn
        self._prev_mean_dn = mean_dn
        self._stats = {
            **sample,
            "delta_dn": delta,
            "levels": (float(lo), float(hi)),
            "fixed_levels": self._fixed_levels is not None,
            "frame_seq": self._current_seq,
            "frame_no": int(self._frame_no),
            "stream_generation": int(self._stream_generation),
        }

    # -- geometry & hover --------------------------------------------------
    def _image_rect(self) -> QRectF:
        top = float(self._HEADER_HEIGHT + 4)
        area = QRectF(
            6.0,
            top,
            max(1.0, self.width() - self._COLORBAR_WIDTH - 14.0),
            max(1.0, self.height() - top - self._BAR_HEIGHT - 6.0),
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
            self._current_seq = self._pending_seq
            self._pending = None
            self._pending_seq = None
            self._frame_no += 1
            self._convert(self._current, self._current_invert)
            self._update_hover()

        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#181b20"))

        # Top header bar showing live stream state / FPS clearly.
        hdr_rect = QRectF(0, 0, self.width(), self._HEADER_HEIGHT)
        painter.fillRect(hdr_rect, QColor("#111317"))
        hdr_font = QFont(self.font())
        hdr_font.setPointSize(9)
        painter.setFont(hdr_font)
        if "出图中" in self._title:
            painter.setPen(QColor("#34d399"))
        elif "未上电" in self._title or "无信号" in self._title or "等待" in self._title:
            painter.setPen(QColor("#fbbf24"))
        else:
            painter.setPen(QColor("#cbd5e1"))
        header_title = self._title
        if self._simulation_mode and "仿真" not in header_title:
            header_title = f"{header_title} · 仿真无响应模型"
        if self._status_text:
            header_title = f"{header_title} · {self._status_text}"
        if self.width() < 460:
            header_title = ("仿真 · " if self._simulation_mode else "") + (self._status_text or "实时图像")
        painter.drawText(
            hdr_rect.adjusted(8, 0, -208, 0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            header_title,
        )

        img_rect = self._image_rect()
        if not self._image.isNull():
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawImage(img_rect, self._image)
        else:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(img_rect, Qt.AlignmentFlag.AlignCenter, self._title or "等待实时图像…")

        # Thin grayscale colorbar on the right.
        cb_x = self.width() - self._COLORBAR_WIDTH + 6
        cb_top = self._HEADER_HEIGHT + 18
        cb_h = max(24, self.height() - self._HEADER_HEIGHT - self._BAR_HEIGHT - 36)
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
        painter.drawText(QRectF(cb_x - 4, self._HEADER_HEIGHT + 2, self._COLORBAR_WIDTH, 14), Qt.AlignmentFlag.AlignLeft, f"{hi:.0f}")
        painter.drawText(
            QRectF(cb_x - 4, cb_top + cb_h + 2, self._COLORBAR_WIDTH, 14),
            Qt.AlignmentFlag.AlignLeft,
            f"{lo:.0f}",
        )

        # Bottom status strip.
        bar_rect = QRectF(0, self.height() - self._BAR_HEIGHT, self.width(), self._BAR_HEIGHT)
        painter.fillRect(bar_rect, QColor("#111317"))
        dims = f"Dims: {self._current.shape[1]}×{self._current.shape[0]}" if self._current is not None else "Dims: --"
        pieces = [self._hover_text, dims] if self._hover_text else [dims]
        if self._stats:
            mean = self._stats.get("mean_dn")
            delta = self._stats.get("delta_dn")
            if mean is not None:
                pieces.append(f"均值 {float(mean):.1f} DN")
            if delta is not None:
                pieces.append(f"帧间差 {float(delta):+.1f}")
            if self._stats.get("sample_scope"):
                pieces.append(str(self._stats["sample_scope"]))
            range_kind = "固定" if self._stats.get("fixed_levels") else "自动"
            pieces.append(f"量程[{range_kind}] {self._levels[0]:.0f}–{self._levels[1]:.0f}")
        if self._simulation_mode and self._simulation_note:
            pieces.append(self._simulation_note)
        if self.width() < 460 and self._stats:
            pieces = [dims, f"均值 {self._stats['mean_dn']:.1f} DN", f"{range_kind}色阶"]
        info = "   ".join(piece for piece in pieces if piece)
        painter.setPen(QColor("#cbd5e1"))
        painter.drawText(bar_rect.adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, info)
        painter.end()
