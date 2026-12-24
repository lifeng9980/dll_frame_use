"""High-FPS native 1D curve / histogram canvas (zero matplotlib in the live path).

``LiveCurveCanvas`` mirrors :class:`~ir_test_designer.gui.live_image_canvas.LiveImageCanvas`
for scalar traces:

* every repaint is a single ``QPainter`` pass — polylines go through ``QPolygonF``,
  histograms through one stepped ``QPolygonF`` area fill (no matplotlib figure redraw,
  no silx backend event loop, no per-frame numpy → Agg conversion);
* device-space polygons are cached per item and only rebuilt when the data, the plot
  rectangle or the view limits change, so hovering/zooming a static curve is free;
* long traces are decimated to ~2 samples per device pixel column so 100 k-point runs
  stay at display speed;
* the widget duck-types the ``silx.gui.plot.Plot1D`` surface used by
  ``ir_test_runner.ws_runner_window`` (``addCurve`` / ``addHistogram`` / ``getCurve`` /
  ``getHistogram`` / ``getAllCurves`` / ``resetZoom`` / ``setGraph*`` …) so the runner and
  its existing tests keep working unchanged.  A ``silx 分析`` button freezes the current
  data into a real, non-modal ``silx.gui.plot.Plot1D(backend="matplotlib")`` window for
  publication-quality zoom / peak picking / export.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
from PySide6.QtCore import QLineF, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QDialog, QPushButton, QSizePolicy, QVBoxLayout, QWidget

#: Light palette — crisp white plot surface, thin slate grid, WS-1000 blue trace.
_LIGHT_THEME: dict[str, Any] = {
    "canvas": "#FFFFFF",
    "header": "#F8FAFC",
    "border": "#E2E8F0",
    "grid": "#E2E8F0",
    "axis": "#1E293B",
    "text": "#1E293B",
    "muted": "#64748B",
    "curve": "#2563EB",
    "crosshair": "#94A3B8",
}

#: Dark palette — deep neutral plot surface, bright blue trace readable at a glance.
_DARK_THEME: dict[str, Any] = {
    "canvas": "#181920",
    "header": "#111317",
    "border": "#2A2C38",
    "grid": "#2A2C38",
    "axis": "#D0D0D1",
    "text": "#D0D0D1",
    "muted": "#94A3B8",
    "curve": "#60A5FA",
    "crosshair": "#64748B",
}

_BUTTON_QSS = {
    False: {
        "clear": (
            "QPushButton { background:#F1F5F9; color:#334155; border:1px solid #CBD5E1;"
            " border-radius:3px; padding:0 4px; font-size:11px; }"
            "QPushButton:hover { background:#E2E8F0; border-color:#94A3B8; }"
        ),
        "auto": (
            "QPushButton { background:#F1F5F9; color:#334155; border:1px solid #CBD5E1;"
            " border-radius:3px; padding:0 4px; font-size:11px; }"
            "QPushButton:hover { background:#E2E8F0; border-color:#2563EB; color:#1D4ED8; }"
        ),
        "silx": (
            "QPushButton { background:#EFF6FF; color:#1D4ED8; border:1px solid #93C5FD;"
            " border-radius:3px; padding:0 4px; font-size:11px; }"
            "QPushButton:hover { background:#DBEAFE; border-color:#2563EB; }"
        ),
    },
    True: {
        "clear": (
            "QPushButton { background:#272A33; color:#E2E8F0; border:1px solid #475569;"
            " border-radius:3px; padding:0 4px; font-size:11px; }"
            "QPushButton:hover { background:#334155; border-color:#94A3B8; }"
        ),
        "auto": (
            "QPushButton { background:#272A33; color:#E2E8F0; border:1px solid #475569;"
            " border-radius:3px; padding:0 4px; font-size:11px; }"
            "QPushButton:hover { background:#334155; border-color:#60A5FA; color:#DBEAFE; }"
        ),
        "silx": (
            "QPushButton { background:#2B3248; color:#DBEAFE; border:1px solid #6877D4;"
            " border-radius:3px; padding:0 4px; font-size:11px; }"
            "QPushButton:hover { background:#3B4668; border-color:#93C5FD; }"
        ),
    },
}

#: Multi-curve palette: index 0 is the untouched single-curve default (theme blue), the
#: following entries are the high-contrast companions used by multi-trace / PTC canvases.
_MULTI_SERIES_COLORS: tuple[tuple[str, str], ...] = (
    ("#2563EB", "#60A5FA"),  # 蓝 (identical to the single-curve theme colour)
    ("#DC2626", "#F87171"),  # 红
    ("#059669", "#34D399"),  # 绿
    ("#D97706", "#FBBF24"),  # 橙
    ("#7C3AED", "#A78BFA"),  # 紫
)

#: Backwards-compatible flat alias of the light-theme multi-curve palette.
_SERIES_COLORS: tuple[str, ...] = tuple(light for light, _dark in _MULTI_SERIES_COLORS)

#: Alpha of the translucent 5 %–95 % quantile band fill (out of 255).
_BAND_ALPHA = 45


class _BandHandle:
    """One translucent low/high band (5 %–95 % quantile envelope) drawn beneath the curves."""

    __slots__ = ("_legend", "_x", "_low", "_high", "_color", "_rev", "_poly", "_poly_key")

    def __init__(
        self,
        legend: str,
        x: np.ndarray,
        low: np.ndarray,
        high: np.ndarray,
        color: str | None,
    ) -> None:
        self._legend = legend
        self._x = x
        self._low = low
        self._high = high
        self._color = color
        self._rev = 0
        self._poly: QPolygonF | None = None
        self._poly_key: tuple[Any, ...] | None = None

    def getLegend(self) -> str:  # noqa: N802 - silx-flavoured API
        return self._legend

    def getData(self, copy: bool = True) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if copy:
            return self._x.copy(), self._low.copy(), self._high.copy()
        return self._x, self._low, self._high

    def getColor(self) -> str | None:
        return self._color

    def touch(self) -> None:
        self._rev += 1
        self._poly = None


class _CurveHandle:
    """``silx.gui.plot.items.Curve``-compatible handle returned by ``getCurve()``."""

    __slots__ = ("_legend", "_x", "_y", "_color", "_rev", "_poly", "_poly_key")

    def __init__(self, legend: str, x: np.ndarray, y: np.ndarray, color: str | None) -> None:
        self._legend = legend
        self._x = x
        self._y = y
        self._color = color
        self._rev = 0
        self._poly: QPolygonF | None = None
        self._poly_key: tuple[Any, ...] | None = None

    # -- silx API ----------------------------------------------------------
    def getLegend(self) -> str:  # noqa: N802 - silx API
        return self._legend

    getName = getLegend  # noqa: N815 - silx alias

    def getData(self, copy: bool = True) -> tuple[np.ndarray, np.ndarray]:  # noqa: N802
        if copy:
            return self._x.copy(), self._y.copy()
        return self._x, self._y

    def getXData(self, copy: bool = True) -> np.ndarray:  # noqa: N802
        return self._x.copy() if copy else self._x

    def getYData(self, copy: bool = True) -> np.ndarray:  # noqa: N802
        return self._y.copy() if copy else self._y

    def setData(self, x: Any, y: Any) -> None:  # noqa: N802 - silx API
        self._x = np.asarray(x, dtype=float).ravel()
        self._y = np.asarray(y, dtype=float).ravel()
        self._rev += 1
        self._poly = None

    def getColor(self) -> str | None:  # noqa: N802 - silx API
        return self._color

    def setColor(self, color: Any) -> None:  # noqa: N802 - silx API
        text = _color_name(color)
        if text != self._color:
            self._color = text
            self._rev += 1

    def setVisible(self, _visible: bool) -> None:  # noqa: N802 - silx API (no hidden traces)
        return None

    # -- internals ---------------------------------------------------------
    def touch(self) -> None:
        self._rev += 1
        self._poly = None


class _HistogramHandle:
    """``silx.gui.plot.items.Histogram``-compatible handle returned by ``getHistogram()``."""

    __slots__ = ("_legend", "_counts", "_edges", "_color", "_rev", "_poly", "_poly_key", "_dividers")

    def __init__(self, legend: str, counts: np.ndarray, edges: np.ndarray, color: str | None) -> None:
        self._legend = legend
        self._counts = counts
        self._edges = edges
        self._color = color
        self._rev = 0
        self._poly: QPolygonF | None = None
        self._poly_key: tuple[Any, ...] | None = None
        self._dividers: list[QLineF] = []

    # -- silx API ----------------------------------------------------------
    def getLegend(self) -> str:  # noqa: N802 - silx API
        return self._legend

    getName = getLegend  # noqa: N815 - silx alias

    def getData(self, copy: bool = True) -> tuple[np.ndarray, np.ndarray, float]:  # noqa: N802
        counts = self._counts.copy() if copy else self._counts
        edges = self._edges.copy() if copy else self._edges
        return counts, edges, 0.0

    def getValueData(self, copy: bool = True) -> np.ndarray:  # noqa: N802
        return self._counts.copy() if copy else self._counts

    def getBinEdgesData(self, copy: bool = True) -> np.ndarray:  # noqa: N802
        return self._edges.copy() if copy else self._edges

    def getBaseline(self, copy: bool = True) -> float:  # noqa: N802
        return 0.0

    def getColor(self) -> str | None:  # noqa: N802 - silx API
        return self._color

    def setColor(self, color: Any) -> None:  # noqa: N802 - silx API
        text = _color_name(color)
        if text != self._color:
            self._color = text
            self._rev += 1

    def touch(self) -> None:
        self._rev += 1
        self._poly = None
        self._dividers = []


class _AxisHandle:
    """Minimal ``silx`` axis shim: ``setLimits`` / ``getLimits`` / ``getLabel``."""

    __slots__ = ("_canvas", "_which")

    def __init__(self, canvas: "LiveCurveCanvas", which: str) -> None:
        self._canvas = canvas
        self._which = which

    def setLimits(self, vmin: Any, vmax: Any) -> None:  # noqa: N802 - silx API
        self._canvas._set_axis_limits(self._which, vmin, vmax)

    def getLimits(self) -> tuple[float, float]:  # noqa: N802 - silx API
        return self._canvas._axis_limits(self._which)

    def getLabel(self) -> str:  # noqa: N802 - silx API
        return self._canvas._x_label if self._which == "x" else self._canvas._y_label


def _color_name(color: Any) -> str | None:
    """Normalize a silx/Qt color spec into ``#RRGGBB`` (``None`` keeps the theme color)."""
    if color is None:
        return None
    if isinstance(color, QColor):
        return color.name() if color.isValid() else None
    if isinstance(color, (tuple, list)) and len(color) in (3, 4):
        try:
            values = [int(round(float(v) * (255.0 if max(float(x) for x in color) <= 1.0 else 1.0))) for v in color[:3]]
            candidate = QColor(*values[:3])
            return candidate.name() if candidate.isValid() else None
        except Exception:
            return None
    text = str(color).strip()
    if not text:
        return None
    candidate = QColor(text)
    return candidate.name() if candidate.isValid() else None


class LiveCurveCanvas(QWidget):
    """Bounded-latency 1D curve + histogram viewer for live scalar/histogram streams."""

    _HEADER_HEIGHT = 24
    _LEFT_MARGIN = 54
    _RIGHT_MARGIN = 14
    _TOP_MARGIN = 10
    _TICK_ROW = 15
    _INFO_ROW = 16
    _MARKER_LIMIT = 60
    _HEAVY_STROKE_LIMIT = 120
    _TARGET_TICKS = 5

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str = "",
        unit: str = "",
        mode: str = "curve",
        dark: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(140, 96)

        self._title = title or ("直方图" if mode == "histogram" else "实时曲线")
        self._unit = str(unit or "")
        self._mode = "histogram" if str(mode).lower() == "histogram" else "curve"
        self._dark = bool(dark)
        self._x_label = "数值" if self._mode == "histogram" else ""
        self._y_label = "计数" if self._mode == "histogram" else ""

        self._curves: list[_CurveHandle] = []
        self._histograms: list[_HistogramHandle] = []
        self._bands: list[_BandHandle] = []

        # View limits: ``None`` means "auto-fit the data" (resetZoom / 自动量程).
        self._xlim: tuple[float, float] | None = None
        self._ylim: tuple[float, float] | None = None

        self._hover_pos: QPointF | None = None
        self._hover_data: tuple[float, float] | None = None
        self._pan_origin: QPointF | None = None
        self._pan_limits: tuple[tuple[float, float], tuple[float, float]] | None = None
        self._analysis_dialogs: list[QDialog] = []

        self._clear_btn = QPushButton("清除", self)
        self._clear_btn.setToolTip("清空当前曲线 / 直方图数据")
        self._clear_btn.clicked.connect(self.clear)
        self._auto_btn = QPushButton("自动量程", self)
        self._auto_btn.setToolTip("恢复自适应坐标范围（等同双击画布）")
        self._auto_btn.clicked.connect(self.resetZoom)
        self._silx_btn = QPushButton("silx 分析", self)
        self._silx_btn.setToolTip("定格当前数据并在完整 silx Plot1D 窗口中缩放 / 峰值 / 导出")
        self._silx_btn.clicked.connect(self.open_silx_analysis)
        self._analysis_tip = self._silx_btn.toolTip()
        for button in (self._clear_btn, self._auto_btn, self._silx_btn):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setFixedHeight(18)
        self._apply_button_theme()
        self._position_header_buttons()

    # ------------------------------------------------------------------ theme
    def is_dark_theme(self) -> bool:
        return self._dark

    def set_dark_theme(self, dark: bool) -> None:
        """Switch the canvas between the light and the dark WS-1000 palette."""
        dark = bool(dark)
        if dark == self._dark:
            return
        self._dark = dark
        self._apply_button_theme()
        self.update()

    @property
    def _palette(self) -> dict[str, Any]:
        return _DARK_THEME if self._dark else _LIGHT_THEME

    def _apply_button_theme(self) -> None:
        qss = _BUTTON_QSS[self._dark]
        self._clear_btn.setStyleSheet(qss["clear"])
        self._auto_btn.setStyleSheet(qss["auto"])
        self._silx_btn.setStyleSheet(qss["silx"])

    # ------------------------------------------------------------------ header
    def _position_header_buttons(self) -> None:
        width = max(self.width(), 160)
        silx_w, auto_w, clear_w = 66, 62, 42
        gap = 4
        y = max(1, (self._HEADER_HEIGHT - 18) // 2)
        silx_x = width - self._RIGHT_MARGIN // 2 - silx_w
        auto_x = silx_x - gap - auto_w
        clear_x = auto_x - gap - clear_w
        self._silx_btn.setGeometry(silx_x, y, silx_w, 18)
        self._auto_btn.setGeometry(auto_x, y, auto_w, 18)
        self._clear_btn.setGeometry(max(0, clear_x), y, clear_w, 18)

    def _header_buttons_left(self) -> float:
        return float(self._clear_btn.geometry().left())

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._position_header_buttons()
        super().resizeEvent(event)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(420, 240)

    # ------------------------------------------------------------------ titles
    def setGraphTitle(self, title: str) -> None:  # noqa: N802 - silx API
        title = "" if title is None else str(title)
        if title != self._title:
            self._title = title
            self.update()

    def getGraphTitle(self) -> str:  # noqa: N802 - silx API
        return self._title

    def setGraphXLabel(self, label: str) -> None:  # noqa: N802 - silx API
        label = "" if label is None else str(label)
        if label != self._x_label:
            self._x_label = label
            self.update()

    def getGraphXLabel(self) -> str:  # noqa: N802 - silx API
        return self._x_label

    def setGraphYLabel(self, label: str) -> None:  # noqa: N802 - silx API
        label = "" if label is None else str(label)
        if label != self._y_label:
            self._y_label = label
            self.update()

    def getGraphYLabel(self) -> str:  # noqa: N802 - silx API
        return self._y_label

    def title_text(self) -> str:
        return self._title

    def mode(self) -> str:
        """``"curve"`` or ``"histogram"`` — the render style this canvas was built for."""
        return self._mode

    def unit(self) -> str:
        return self._unit

    # ------------------------------------------------------------------ data API
    def addCurve(  # noqa: N802 - silx API
        self,
        x: Any,
        y: Any,
        legend: str = "curve",
        resetzoom: bool = True,
        replace: bool = True,
        **_kwargs: Any,
    ) -> None:
        """Add or replace one 1D trace (``silx.gui.plot.Plot1D.addCurve`` compatible).

        ``x`` may be *any* real sequence, not just ``0..n-1`` samples: GPOL sweeps and
        non-monotonic PTC curves (``mean_dn`` vs ``rms²``) are drawn strictly 1:1 in the
        given order (never re-sorted), both axes auto-range over the real X data, and the
        crosshair readout keeps reporting the true ``(X, Y)`` pair under the cursor.
        """
        xs, ys = _as_xy(x, y)
        if xs is None:
            return
        color = _color_name(_kwargs.get("color"))
        legend = str(legend or "curve")
        handle = self._find_curve(legend) if replace else None
        if handle is None:
            # A fresh legend opens an additional trace (silx keeps them all).
            handle = _CurveHandle(legend, xs, ys, color)
            self._curves.append(handle)
        else:
            handle._x = xs
            handle._y = ys
            if color is not None:
                handle._color = color
            handle.touch()
        if resetzoom:
            self.resetZoom()
        else:
            self.update()

    def addBand(
        self,
        x: Any,
        y_low: Any,
        y_high: Any,
        legend: str = "5%–95%",
        color: Any = None,
        *,
        replace: bool = True,
        resetzoom: bool = True,
    ) -> None:
        """Add (or replace) one translucent ``y_low``/``y_high`` band behind the curves.

        The band is the inexpensive way to show a 5 %–95 % quantile envelope around a PTC
        curve: it stores three 1D float arrays, participates in the auto-range and is
        cleared with :meth:`clear`; samples are paired 1:1 in the given X order (a
        non-monotonic sweep keeps its shape).
        """
        text = str(legend or "5%–95%")
        handle = self._find_band(text) if replace else None
        xs, lows, highs = (_finite_1d(values) for values in (x, y_low, y_high))
        if xs is None or lows is None or highs is None:
            xs = lows = highs = np.empty(0)
        size = min(xs.size, lows.size, highs.size)
        xs, lows, highs = xs[:size], lows[:size], highs[:size]
        mask = np.isfinite(xs) & np.isfinite(lows) & np.isfinite(highs)
        if not mask.any():
            if handle is not None:
                self._bands.remove(handle)
                if resetzoom:
                    self.resetZoom()
                else:
                    self.update()
            return
        xs, lows, highs = xs[mask], lows[mask], highs[mask]
        low, high = np.minimum(lows, highs), np.maximum(lows, highs)
        explicit = _color_name(color)
        if handle is None:
            self._bands.append(_BandHandle(text, xs, low, high, explicit))
        else:
            handle._x, handle._low, handle._high = xs, low, high
            if explicit is not None:
                handle._color = explicit
            handle.touch()
        if resetzoom:
            self.resetZoom()
        else:
            self.update()

    def addHistogram(  # noqa: N802 - silx API
        self,
        histogram: Any,
        edges: Any = None,
        legend: str = "histogram",
        fill: bool = True,
        replace: bool = True,
        **kwargs: Any,
    ) -> None:
        """Add or replace one histogram (``Plot1D.addHistogram`` compatible)."""
        counts = np.asarray(histogram, dtype=float).ravel() if histogram is not None else None
        bins = np.asarray(edges, dtype=float).ravel() if edges is not None else None
        if counts is None or counts.size == 0:
            return
        if bins is None or bins.size == counts.size + 1:
            if bins is None or bins.size != counts.size + 1:
                bins = np.linspace(0.0, float(counts.size), counts.size + 1)
        elif bins.size == counts.size:
            bins = _edges_from_centers(bins)
        else:  # pragma: no cover - malformed payload: keep the shape consistent
            bins = np.linspace(float(bins[0]), float(bins[-1]), counts.size + 1)
        legend = str(legend or "histogram")
        color = _color_name(kwargs.get("color"))
        handle = self._find_histogram(legend) if replace else None
        if handle is None:
            handle = _HistogramHandle(legend, counts, bins, color)
            self._histograms.append(handle)
        else:
            handle._counts = counts
            handle._edges = bins
            if color is not None:
                handle._color = color
            handle.touch()
        resetzoom = bool(kwargs.get("resetzoom", True))
        if resetzoom:
            self.resetZoom()
        else:
            self.update()

    def clear(self) -> None:
        """Drop every curve/histogram/band and return to auto-range (silx semantic)."""
        self._curves.clear()
        self._histograms.clear()
        self._bands.clear()
        self._hover_data = None
        self._pan_origin = None
        self._pan_limits = None
        self._xlim = None
        self._ylim = None
        self.update()

    def resetZoom(self) -> None:  # noqa: N802 - silx API
        """Auto-fit both axes to the current data (the ``自动量程`` behaviour)."""
        self._xlim = None
        self._ylim = None
        self._pan_origin = None
        self._pan_limits = None
        self.update()

    def has_data(self) -> bool:
        return bool(self._curves or self._histograms or self._bands)

    def getBands(self, just_legend: bool = False) -> list[Any]:
        """Every quantile band on this canvas (legends only when ``just_legend``)."""
        if just_legend:
            return [band.getLegend() for band in self._bands]
        return list(self._bands)

    def getBand(self, legend: str | None = None) -> _BandHandle | None:
        if legend is None:
            return self._bands[-1] if self._bands else None
        return self._find_band(str(legend))

    # -- silx item accessors ------------------------------------------------
    def getAllCurves(self, just_legend: bool = False) -> list[Any]:  # noqa: N802 - silx API
        if just_legend:
            return [curve.getLegend() for curve in self._curves]
        return list(self._curves)

    def getCurve(self, legend: str | None = None) -> _CurveHandle | None:  # noqa: N802
        if legend is None:
            return self._curves[-1] if self._curves else None
        return self._find_curve(str(legend))

    def getAllHistograms(self, just_legend: bool = False) -> list[Any]:  # noqa: N802
        if just_legend:
            return [item.getLegend() for item in self._histograms]
        return list(self._histograms)

    getAllItems = getAllCurves  # noqa: N815 - loose silx alias

    def getHistogram(self, legend: str | None = None) -> _HistogramHandle | None:  # noqa: N802
        if legend is None:
            return self._histograms[-1] if self._histograms else None
        return self._find_histogram(str(legend))

    def getActiveCurve(self) -> _CurveHandle | None:  # noqa: N802 - silx API
        return self._curves[-1] if self._curves else None

    def getXAxis(self) -> _AxisHandle:  # noqa: N802 - silx API
        return _AxisHandle(self, "x")

    def getYAxis(self) -> _AxisHandle:  # noqa: N802 - silx API
        return _AxisHandle(self, "y")

    def _find_curve(self, legend: str) -> _CurveHandle | None:
        for curve in self._curves:
            if curve.getLegend() == legend:
                return curve
        return None

    def _find_histogram(self, legend: str) -> _HistogramHandle | None:
        for item in self._histograms:
            if item.getLegend() == legend:
                return item
        return None

    def _find_band(self, legend: str) -> _BandHandle | None:
        for band in self._bands:
            if band.getLegend() == legend:
                return band
        return None

    # -- axis shims ---------------------------------------------------------
    def _set_axis_limits(self, which: str, vmin: Any, vmax: Any) -> None:
        try:
            lo, hi = float(vmin), float(vmax)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
            return
        if which == "x":
            self._xlim = (lo, hi)
        else:
            self._ylim = (lo, hi)
        self._pan_origin = None
        self._pan_limits = None
        self.update()

    def _axis_limits(self, which: str) -> tuple[float, float]:
        xlim, ylim = self._effective_limits()
        return xlim if which == "x" else ylim

    # ------------------------------------------------------------------ limits
    def _data_bounds(self) -> tuple[float, float, float, float] | None:
        xmin = ymin = math.inf
        xmax = ymax = -math.inf
        found = False
        for curve in self._curves:
            xs, ys = curve._x, curve._y
            if xs.size == 0:
                continue
            found = True
            xmin = min(xmin, float(np.min(xs)))
            xmax = max(xmax, float(np.max(xs)))
            ymin = min(ymin, float(np.min(ys)))
            ymax = max(ymax, float(np.max(ys)))
        for item in self._histograms:
            edges, counts = item._edges, item._counts
            if edges.size < 2 or counts.size == 0:
                continue
            found = True
            xmin = min(xmin, float(edges[0]))
            xmax = max(xmax, float(edges[-1]))
            ymin = min(ymin, 0.0)
            ymax = max(ymax, float(np.max(counts)))
        for band in self._bands:
            if band._x.size == 0:
                continue
            found = True
            xmin = min(xmin, float(np.min(band._x)))
            xmax = max(xmax, float(np.max(band._x)))
            ymin = min(ymin, float(np.min(band._low)))
            ymax = max(ymax, float(np.max(band._high)))
        if not found or not (math.isfinite(xmin) and math.isfinite(xmax)):
            return None
        return xmin, xmax, ymin, ymax

    def _effective_limits(self) -> tuple[tuple[float, float], tuple[float, float]]:
        bounds = self._data_bounds()
        if bounds is None:
            auto_x = (0.0, 1.0)
            auto_y = (0.0, 1.0)
        else:
            xmin, xmax, ymin, ymax = bounds
            auto_x = _pad_range(xmin, xmax, horizontal=not self._histograms)
            auto_y = _pad_range(ymin, ymax, horizontal=False)
        xlim = self._xlim or auto_x
        ylim = self._ylim or auto_y
        return xlim, ylim

    # ------------------------------------------------------------------ plotting helpers
    def _plot_rect(self) -> QRectF:
        left = min(float(self._LEFT_MARGIN), max(8.0, self.width() * 0.2))
        top = float(self._HEADER_HEIGHT + self._TOP_MARGIN)
        right = max(left + 12.0, self.width() - self._RIGHT_MARGIN)
        bottom = max(top + 12.0, self.height() - self._TICK_ROW - self._INFO_ROW)
        return QRectF(left, top, right - left, bottom - top)

    @staticmethod
    def _to_px(x: float, y: float, rect: QRectF, xlim: tuple[float, float], ylim: tuple[float, float]) -> tuple[float, float]:
        xspan = xlim[1] - xlim[0]
        yspan = ylim[1] - ylim[0]
        fx = 0.0 if xspan == 0.0 else (x - xlim[0]) / xspan
        fy = 0.0 if yspan == 0.0 else (y - ylim[0]) / yspan
        return rect.left() + fx * rect.width(), rect.bottom() - fy * rect.height()

    def _curve_polygon(self, curve: _CurveHandle, rect: QRectF, xlim, ylim) -> QPolygonF | None:
        key = (curve._rev, rect.x(), rect.y(), rect.width(), rect.height(), xlim, ylim)
        if curve._poly_key == key and curve._poly is not None:
            return curve._poly
        xs, ys = curve._x, curve._y
        count = xs.size
        if count == 0:
            curve._poly = None
            curve._poly_key = key
            return None
        stride = 1
        columns = max(32, int(rect.width()))
        if count > columns * 2:
            stride = int(count // (columns * 2))
        left, right = rect.left(), rect.right()
        top, bottom = rect.top(), rect.bottom()
        x0 = xlim[0]
        y0 = ylim[0]
        xspan = xlim[1] - xlim[0]
        yspan = ylim[1] - ylim[0]
        width = rect.width()
        height = rect.height()
        # Vectorised data -> device transform (~10 us for 500 points); building the
        # QPointF list is then the only unavoidable per-point Python cost.
        source_x = xs if stride == 1 else xs[::stride]
        source_y = ys if stride == 1 else ys[::stride]
        if xspan != 0.0:
            px_values = left + (source_x - x0) * (width / xspan)
        else:
            px_values = np.full(source_x.shape, left, dtype=float)
        if yspan != 0.0:
            py_values = bottom - (source_y - y0) * (height / yspan)
        else:
            py_values = np.full(source_y.shape, bottom, dtype=float)
        # Clamp far off-screen coordinates so Qt never sees absurd integers.
        np.clip(px_values, left - 4096.0, right + 4096.0, out=px_values)
        np.clip(py_values, top - 4096.0, bottom + 4096.0, out=py_values)
        points = [QPointF(px, py) for px, py in zip(px_values.tolist(), py_values.tolist())]
        if count > 1 and stride > 1:
            last_x = left + ((float(xs[-1]) - x0) / xspan) * width if xspan else left
            last_y = bottom - ((float(ys[-1]) - y0) / yspan) * height if yspan else bottom
            points.append(QPointF(last_x, last_y))
        poly = QPolygonF(points)
        curve._poly = poly
        curve._poly_key = key
        return poly

    def _band_polygon(self, band: _BandHandle, rect: QRectF, xlim, ylim) -> QPolygonF | None:
        """Device-space polygon of one low/high band (forward lows, reversed highs)."""
        key = (band._rev, rect.x(), rect.y(), rect.width(), rect.height(), xlim, ylim)
        if band._poly_key == key and band._poly is not None:
            return band._poly
        xs, lows, highs = band._x, band._low, band._high
        if xs.size == 0:
            band._poly = None
            band._poly_key = key
            return None
        left, top = rect.left(), rect.top()
        width, height = rect.width(), rect.height()
        xspan = xlim[1] - xlim[0]
        yspan = ylim[1] - ylim[0]
        if xspan != 0.0:
            px = left + (xs - xlim[0]) * (width / xspan)
        else:
            px = np.full(xs.shape, left, dtype=float)
        if yspan != 0.0:
            py_low = rect.bottom() - (lows - ylim[0]) * (height / yspan)
            py_high = rect.bottom() - (highs - ylim[0]) * (height / yspan)
        else:
            py_low = np.full(lows.shape, rect.bottom(), dtype=float)
            py_high = np.full(highs.shape, rect.bottom(), dtype=float)
        np.clip(px, left - 4096.0, rect.right() + 4096.0, out=px)
        np.clip(py_low, top - 4096.0, rect.bottom() + 4096.0, out=py_low)
        np.clip(py_high, top - 4096.0, rect.bottom() + 4096.0, out=py_high)
        points = [QPointF(x_value, y_value) for x_value, y_value in zip(px.tolist(), py_low.tolist())]
        points.extend(
            QPointF(x_value, y_value)
            for x_value, y_value in zip(px[::-1].tolist(), py_high[::-1].tolist())
        )
        polygon = QPolygonF(points)
        band._poly = polygon
        band._poly_key = key
        return polygon

    def _histogram_polygon(
        self, item: _HistogramHandle, rect: QRectF, xlim, ylim
    ) -> tuple[QPolygonF | None, list[QLineF]]:
        key = (item._rev, rect.x(), rect.y(), rect.width(), rect.height(), xlim, ylim)
        if item._poly_key == key and item._poly is not None:
            return item._poly, item._dividers
        counts, edges = item._counts, item._edges
        if counts.size == 0 or edges.size < 2:
            item._poly = None
            item._poly_key = key
            return None, []
        area: list[QPointF] = []
        dividers: list[QLineF] = []
        base_y = rect.bottom()
        x0 = xlim[0]
        xspan = xlim[1] - xlim[0]
        yspan = ylim[1] - ylim[0]
        left, width = rect.left(), rect.width()
        bottom, height = rect.bottom(), rect.height()
        counts_list = counts.tolist()
        edges_list = edges.tolist()
        x_pixels = [left + ((edge - x0) / xspan) * width for edge in edges_list]
        y_pixels = [bottom - ((value - ylim[0]) / yspan) * height for value in counts_list]
        point = QPointF
        area.append(point(x_pixels[0], base_y))
        for index, py in enumerate(y_pixels):
            area.append(point(x_pixels[index], py))
            area.append(point(x_pixels[index + 1], py))
        area.append(point(x_pixels[-1], base_y))
        poly = QPolygonF(area)
        if len(y_pixels) <= 128:
            # Thin vertical bin dividers keep the classic bar read on a filled area.
            for index in range(len(y_pixels) - 1):
                top_px = min(y_pixels[index], y_pixels[index + 1])
                dividers.append(QLineF(x_pixels[index + 1], base_y, x_pixels[index + 1], top_px))
        item._poly = poly
        item._dividers = dividers
        item._poly_key = key
        return poly, dividers

    def _series_color(self, index: int, explicit: str | None) -> QColor:
        """Trace colour for ``index``: theme blue first, then high-contrast companions.

        Index 0 keeps the original single-curve theme colour, so a one-trace canvas looks
        exactly as before; the second and third traces switch to red/green (the old palette
        used a near-identical green/blue pair that made multi-curve comparisons unreadable).
        """
        if explicit:
            return QColor(explicit)
        light, dark = _MULTI_SERIES_COLORS[index % len(_MULTI_SERIES_COLORS)]
        return QColor(dark if self._dark else light)

    # ------------------------------------------------------------------ interaction
    def _mouse_in_plot(self, pos: QPointF) -> bool:
        return self._plot_rect().contains(pos)

    def _update_hover(self) -> None:
        pos = self._hover_pos
        rect = self._plot_rect()
        if pos is None or not rect.contains(pos):
            self._hover_data = None
            return
        xlim, ylim = self._effective_limits()
        fx = (pos.x() - rect.left()) / (rect.width() or 1.0)
        fy = (rect.bottom() - pos.y()) / (rect.height() or 1.0)
        self._hover_data = (xlim[0] + fx * (xlim[1] - xlim[0]), ylim[0] + fy * (ylim[1] - ylim[0]))

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        pos = event.position()
        if self._pan_origin is not None and self._pan_limits is not None and self._mouse_in_plot(pos):
            rect = self._plot_rect()
            origin = self._pan_origin
            xlim, ylim = self._pan_limits
            dx = (pos.x() - origin.x()) / (rect.width() or 1.0) * (xlim[1] - xlim[0])
            dy = (pos.y() - origin.y()) / (rect.height() or 1.0) * (ylim[1] - ylim[0])
            self._xlim = (xlim[0] - dx, xlim[1] - dx)
            self._ylim = (ylim[0] + dy, ylim[1] + dy)
        self._hover_pos = pos
        self._update_hover()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hover_pos = None
        self._hover_data = None
        self._pan_origin = None
        self._pan_limits = None
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._mouse_in_plot(event.position()):
            self._pan_origin = event.position()
            self._pan_limits = self._effective_limits()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self._pan_origin = None
            self._pan_limits = None
            self.unsetCursor()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt API
        self.resetZoom()
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt API
        rect = self._plot_rect()
        pos = event.position()
        if not rect.contains(pos):
            super().wheelEvent(event)
            return
        steps = event.angleDelta().y() / 120.0
        if steps == 0.0:
            steps = event.angleDelta().x() / 120.0
        if steps == 0.0:
            super().wheelEvent(event)
            return
        factor = 0.85 ** steps
        xlim, ylim = self._effective_limits()
        fx = (pos.x() - rect.left()) / (rect.width() or 1.0)
        fy = (rect.bottom() - pos.y()) / (rect.height() or 1.0)
        anchor_x = xlim[0] + fx * (xlim[1] - xlim[0])
        anchor_y = ylim[0] + fy * (ylim[1] - ylim[0])
        self._xlim = (anchor_x - (anchor_x - xlim[0]) * factor, anchor_x + (xlim[1] - anchor_x) * factor)
        self._ylim = (anchor_y - (anchor_y - ylim[0]) * factor, anchor_y + (ylim[1] - anchor_y) * factor)
        self._update_hover()
        self.update()
        event.accept()

    # ------------------------------------------------------------------ silx analysis
    def set_analysis_busy(self, busy: bool) -> None:
        self._silx_btn.setEnabled(not busy)
        self._silx_btn.setText("流程中" if busy else "silx 分析")
        self._silx_btn.setToolTip("流程结束后可打开 silx 分析" if busy else self._analysis_tip)

    def open_silx_analysis(self) -> QDialog | None:
        """Freeze the current data into a non-modal ``silx.gui.plot.Plot1D`` window."""
        if not self._silx_btn.isEnabled():
            return
        if not self.has_data():
            return None
        try:
            from silx.gui.plot import Plot1D
        except Exception:  # pragma: no cover - silx is an optional analysis backend
            return None

        curves = [(curve.getLegend(), curve._x.copy(), curve._y.copy(), curve._color) for curve in self._curves]
        histograms = [
            (item.getLegend(), item._counts.copy(), item._edges.copy(), item._color) for item in self._histograms
        ]
        points = sum(int(y.size) for _l, _x, y, _c in curves) + sum(int(c.size) for _l, c, _e, _cc in histograms)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"silx 数据分析 - {self._title} ({points} 点)")
        dlg.resize(780, 520)
        dlg.setModal(False)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(4, 4, 4, 4)
        plot = Plot1D(dlg, backend="matplotlib")
        for index, (legend, xs, ys, color) in enumerate(curves):
            kwargs: dict[str, Any] = {"legend": legend, "replace": False, "resetzoom": False}
            resolved = self._series_color(index, color).name()
            kwargs["color"] = resolved
            plot.addCurve(xs, ys, **kwargs)
        for index, (legend, counts, edges, color) in enumerate(histograms):
            plot.addHistogram(
                counts,
                edges,
                legend=legend,
                color=self._series_color(index + len(curves), color).name(),
                fill=True,
                resetzoom=False,
            )
        if self._x_label:
            plot.setGraphXLabel(self._x_label)
        if self._y_label:
            plot.setGraphYLabel(self._y_label)
        plot.setGraphTitle(self._title)
        plot.resetZoom()
        # Preserve an operator-adjusted view; a live auto-range freezes as auto-range.
        if self._xlim is not None:
            try:
                plot.getXAxis().setLimits(*self._xlim)
            except Exception:  # pragma: no cover - older silx axis API
                pass
        if self._ylim is not None:
            try:
                plot.getYAxis().setLimits(*self._ylim)
            except Exception:  # pragma: no cover - older silx axis API
                pass
        layout.addWidget(plot)

        self._analysis_dialogs.append(dlg)
        dlg.finished.connect(
            lambda _code, d=dlg: self._analysis_dialogs.remove(d) if d in self._analysis_dialogs else None
        )
        dlg.show()
        return dlg

    # ------------------------------------------------------------------ paint
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        palette = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.fillRect(self.rect(), QColor(palette["canvas"]))

        rect = self._plot_rect()
        xlim, ylim = self._effective_limits()
        x_ticks = _nice_ticks(xlim[0], xlim[1], self._TARGET_TICKS)
        y_ticks = _nice_ticks(ylim[0], ylim[1], max(3, self._TARGET_TICKS - 1))

        self._paint_grid(painter, rect, xlim, ylim, x_ticks, y_ticks, palette)
        self._paint_series(painter, rect, xlim, ylim, palette)
        self._paint_axis_labels(painter, rect, xlim, ylim, x_ticks, y_ticks, palette)
        self._paint_header(painter, palette)
        self._paint_crosshair(painter, rect, xlim, ylim, palette)
        painter.end()

    def _paint_grid(self, painter, rect, xlim, ylim, x_ticks, y_ticks, palette) -> None:
        grid_pen = QPen(QColor(palette["grid"]), 1.0)
        grid_pen.setCosmetic(True)
        painter.setPen(grid_pen)
        height = rect.height()
        for value in x_ticks:
            px, _ = self._to_px(value, ylim[0], rect, xlim, ylim)
            if rect.left() <= px <= rect.right():
                painter.drawLine(QPointF(px, rect.top()), QPointF(px, rect.top() + height))
        for value in y_ticks:
            _, py = self._to_px(xlim[0], value, rect, xlim, ylim)
            if rect.top() <= py <= rect.bottom():
                painter.drawLine(QPointF(rect.left(), py), QPointF(rect.left() + rect.width(), py))

    def _paint_series(self, painter, rect, xlim, ylim, palette) -> None:
        painter.save()
        painter.setClipRect(rect)

        # Quantile bands are the backdrop: translucent fill only, so the curves stay crisp.
        for band in self._bands:
            polygon = self._band_polygon(band, rect, xlim, ylim)
            if polygon is None or polygon.isEmpty():
                continue
            fill = QColor(band._color or palette["curve"])
            fill.setAlpha(_BAND_ALPHA)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawPolygon(polygon)

        for index, item in enumerate(self._histograms):
            polygon, dividers = self._histogram_polygon(item, rect, xlim, ylim)
            if polygon is None or polygon.isEmpty():
                continue
            color = self._series_color(index, item._color)
            fill = QColor(color)
            fill.setAlpha(96 if self._dark else 82)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawPolygon(polygon)
            # Bin dividers keep the classic "bars" read at low bin counts.
            if dividers:
                separator = QColor(color)
                separator.setAlpha(90)
                painter.setPen(QPen(separator, 1.0))
                painter.drawLines(dividers)
            outline = QPen(color, 1.4)
            outline.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
            painter.setPen(outline)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPolyline(polygon)

        for index, curve in enumerate(self._curves):
            polygon = self._curve_polygon(curve, rect, xlim, ylim)
            if polygon is None or polygon.isEmpty():
                continue
            color = self._series_color(index, curve._color)
            # Qt only has a fast anti-aliased line rasteriser for a 1 px cosmetic stroke;
            # dense live traces therefore use the crisp 1 px scope look (~0.06 ms for
            # 500 points) instead of the heavier 1.6 px stroke used by short traces.
            pen = QPen(color, 1.6 if curve._y.size <= self._HEAVY_STROKE_LIMIT else 1.0)
            pen.setCosmetic(True)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if polygon.size() == 1:
                point = polygon.at(0)
                painter.drawPoint(point)
            else:
                painter.drawPolyline(polygon)
            if curve._y.size <= self._MARKER_LIMIT and polygon.size() == curve._y.size:
                marker_pen = QPen(color.darker(115), 1.0)
                marker_pen.setCosmetic(True)
                painter.setPen(marker_pen)
                painter.setBrush(color.lighter(118))
                radius = 2.4
                for point_index in range(polygon.size()):
                    point = polygon.at(point_index)
                    painter.drawEllipse(QRectF(point.x() - radius, point.y() - radius, radius * 2.0, radius * 2.0))

        painter.restore()

        painter.setPen(QPen(QColor(palette["border"]), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)
        if not self.has_data():
            message = "等待实时直方图数据…" if self._mode == "histogram" else "等待实时曲线数据…"
            painter.setPen(QColor(palette["muted"]))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), message)

    def _paint_axis_labels(self, painter, rect, xlim, ylim, x_ticks, y_ticks, palette) -> None:
        font = QFont(self.font())
        font.setPointSizeF(7.5)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        painter.setPen(QColor(palette["muted"]))
        x_step = x_ticks[1] - x_ticks[0] if len(x_ticks) > 1 else max(xlim[1] - xlim[0], 1e-9)
        y_step = y_ticks[1] - y_ticks[0] if len(y_ticks) > 1 else max(ylim[1] - ylim[0], 1e-9)
        tick_row = QRectF(rect.left(), rect.bottom() + 1.0, rect.width(), self._TICK_ROW - 1.0)
        for value in x_ticks:
            px, _ = self._to_px(value, ylim[0], rect, xlim, ylim)
            text = _format_tick(value, x_step)
            width = metrics.horizontalAdvance(text) + 6.0
            painter.drawText(
                QRectF(px - width / 2.0, tick_row.top(), width, tick_row.height()),
                int(Qt.AlignmentFlag.AlignCenter),
                text,
            )
        for value in y_ticks:
            _, py = self._to_px(xlim[0], value, rect, xlim, ylim)
            if not (rect.top() - 2.0 <= py <= rect.bottom() + 2.0):
                continue
            text = _format_tick(value, y_step)
            painter.drawText(
                QRectF(2.0, py - 7.0, rect.left() - 8.0, 14.0),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                text,
            )

        # Axis labels: X right-aligned in the bottom info row (never collides with the last
        # tick label), Y as a compact unit tag inside the plot corner (keeps the narrow left
        # margin free for the tick labels).
        painter.setPen(QColor(palette["muted"]))
        if self._x_label:
            painter.drawText(
                QRectF(rect.left(), self.height() - self._INFO_ROW, rect.width(), self._INFO_ROW),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                self._x_label + "  ",
            )
        if self._y_label:
            tag_font = QFont(font)
            tag_font.setPointSizeF(7.0)
            painter.setFont(tag_font)
            painter.drawText(
                QRectF(rect.left() + 5.0, rect.top() + 2.0, max(20.0, rect.width() - 10.0), 12.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop),
                self._y_label,
            )

    def _paint_header(self, painter, palette) -> None:
        header = QRectF(0.0, 0.0, float(self.width()), float(self._HEADER_HEIGHT))
        painter.fillRect(header, QColor(palette["header"]))
        painter.setPen(QPen(QColor(palette["border"]), 1.0))
        painter.drawLine(QPointF(0.0, header.bottom()), QPointF(header.width(), header.bottom()))

        font = QFont(self.font())
        font.setPointSizeF(8.5)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        metrics = painter.fontMetrics()

        available_right = self._header_buttons_left() - 8.0
        readout = self._readout_text()
        readout_width = metrics.horizontalAdvance(readout) + 4.0 if readout else 0.0
        title_right = max(4.0, available_right - readout_width)
        painter.setPen(QColor(palette["text"]))
        title_rect = QRectF(8.0, 0.0, max(0.0, title_right - 8.0), float(self._HEADER_HEIGHT))
        painter.drawText(
            title_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            metrics.elidedText(self._title, Qt.TextElideMode.ElideRight, int(title_rect.width())),
        )

        if readout:
            accent = QFont(font)
            accent.setWeight(QFont.Weight.Bold)
            painter.setFont(accent)
            painter.setPen(QColor(palette["curve"]))
            painter.drawText(
                QRectF(title_right, 0.0, max(0.0, available_right - title_right), float(self._HEADER_HEIGHT)),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                readout,
            )

    def _paint_crosshair(self, painter, rect, xlim, ylim, palette) -> None:
        pos = self._hover_pos
        if pos is None or not rect.contains(pos):
            return
        pen = QPen(QColor(palette["crosshair"]), 1.0, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawLine(QPointF(rect.left(), pos.y()), QPointF(rect.right(), pos.y()))
        painter.drawLine(QPointF(pos.x(), rect.top()), QPointF(pos.x(), rect.bottom()))

        font = QFont(self.font())
        font.setPointSizeF(7.5)
        painter.setFont(font)
        painter.setPen(QColor(palette["text"]))
        if self._hover_data is not None:
            x_value, y_value = self._hover_data
            text = f"({_format_reading(x_value, xlim)}, {_format_reading(y_value, ylim)})"
        else:
            text = "( -- , -- )"
        info_row = QRectF(8.0, self.height() - self._INFO_ROW, self.width() * 0.6, self._INFO_ROW)
        painter.drawText(
            info_row,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            text,
        )

    # ------------------------------------------------------------------ readouts
    def _readout_text(self) -> str:
        if self._curves:
            curve = self._curves[-1]
            if curve._y.size:
                return _format_value(float(curve._y[-1]), self._unit)
        if self._histograms:
            item = self._histograms[-1]
            if item._counts.size:
                return f"峰值 {_format_value(float(np.max(item._counts)))}"
        return ""

    def latest_value_text(self) -> str:
        """Public readout of the newest sample (used by tests / tooling)."""
        return self._readout_text()

    def x_data_range(self) -> tuple[float, float] | None:
        """Real X span of the current traces (``None`` when there is no data).

        XY / PTC canvases use this to prove the drawn X axis came from the measured values
        rather than from the sample index.
        """
        bounds = self._data_bounds()
        if bounds is None:
            return None
        return float(bounds[0]), float(bounds[1])

    def hover_readout(self) -> tuple[float, float] | None:
        return self._hover_data


# ---------------------------------------------------------------------- helpers
def _finite_1d(value: Any) -> np.ndarray | None:
    """Best-effort 1D float array (``None`` for junk); non-finite entries are kept."""
    if value is None:
        return None
    try:
        array = np.asarray(value, dtype=float)
    except (TypeError, ValueError):
        return None
    return array.reshape(-1) if array.ndim == 0 else array.ravel()


def _as_xy(x: Any, y: Any) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Normalize ``addCurve`` arguments into equal-length float arrays."""
    y_arr = np.asarray(y, dtype=float).ravel() if y is not None else None
    if y_arr is None or y_arr.size == 0:
        return None, None
    if x is None:
        return np.arange(y_arr.size, dtype=float), y_arr
    x_arr = np.asarray(x, dtype=float)
    if x_arr.ndim == 0:
        start = float(x_arr)
        return start + np.arange(y_arr.size, dtype=float), y_arr
    x_arr = x_arr.ravel()
    if x_arr.size != y_arr.size:
        if x_arr.size == 1:
            return float(x_arr[0]) + np.arange(y_arr.size, dtype=float), y_arr
        size = min(x_arr.size, y_arr.size)
        x_arr, y_arr = x_arr[:size], y_arr[:size]
    return x_arr, y_arr


def _edges_from_centers(centers: np.ndarray) -> np.ndarray:
    """Rebuild ``n + 1`` bin edges from ``n`` bin centers (silx histogram parity)."""
    count = centers.size
    if count == 0:
        return np.array([0.0, 1.0])
    if count == 1:
        return np.array([float(centers[0]) - 0.5, float(centers[0]) + 0.5])
    step = float(np.median(np.diff(centers)))
    if not math.isfinite(step) or step <= 0.0:
        step = 1.0
    edges = np.empty(count + 1, dtype=float)
    edges[1:-1] = (centers[:-1] + centers[1:]) / 2.0
    edges[0] = float(centers[0]) - step / 2.0
    edges[-1] = float(centers[-1]) + step / 2.0
    return edges


def _pad_range(low: float, high: float, *, horizontal: bool) -> tuple[float, float]:
    """Pad a data range so the trace never touches the plot frame."""
    if not (math.isfinite(low) and math.isfinite(high)):
        return (0.0, 1.0)
    if high <= low:
        span = abs(low) * 0.05 or 0.5
        return (low - span, low + span)
    pad = (high - low) * (0.06 if horizontal else 0.08)
    return (low - pad, high + pad)


def _nice_ticks(low: float, high: float, target: int = 5) -> list[float]:
    """Return readable tick values covering ``[low, high]`` (1/2/2.5/5 steps)."""
    if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
        return []
    span = high - low
    raw = span / max(1, target - 1)
    magnitude = 10.0 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    step = magnitude * 10.0
    for candidate in (1.0, 2.0, 2.5, 5.0, 10.0):
        step = magnitude * candidate
        if step >= raw:
            break
    start = math.ceil(low / step) * step
    ticks: list[float] = []
    value = start
    guard = 0
    while value <= high + step * 1e-6 and guard < 32:
        ticks.append(0.0 if abs(value) < step * 1e-9 else value)
        value += step
        guard += 1
    return ticks


def _format_tick(value: float, step: float) -> str:
    """Format an axis tick with the precision implied by its step size."""
    if not math.isfinite(value) or not math.isfinite(step) or step <= 0.0:
        return f"{value:g}"
    if abs(value) >= 1e5 or (value != 0.0 and abs(value) < 1e-4):
        return f"{value:.3g}"
    decimals = max(0, min(4, -int(math.floor(math.log10(step)))))
    return f"{value:.{decimals}f}"


def _format_value(value: float, unit: str = "") -> str:
    """Compact engineering readout (``0.9188 V`` / ``7.32 W``)."""
    if not math.isfinite(value):
        return f"{value} {unit}".strip()
    magnitude = abs(value)
    if magnitude >= 1e6 or (0.0 < magnitude < 1e-4):
        text = f"{value:.3e}"
    elif magnitude >= 10000:
        text = f"{value:.0f}"
    elif magnitude >= 100:
        text = f"{value:.1f}"
    elif magnitude >= 1:
        text = f"{value:.2f}"
    else:
        text = f"{value:.4f}"
    return f"{text} {unit}".strip()


def _format_reading(value: float, limits: tuple[float, float]) -> str:
    span = limits[1] - limits[0]
    return _format_tick(value, span / 100.0 if span > 0 else 0.01)
