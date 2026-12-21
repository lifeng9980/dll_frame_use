"""Tests for the native ``QPainter`` 1D curve / histogram canvas.

Covers the high-FPS micro-benchmark (200 appends + repaints on a 500-point curve must stay
under 1 ms per update), the ``silx.gui.plot.Plot1D`` duck-typing used by
``ir_test_runner.ws_runner_window``, theme switching, hover/zoom/pan interaction, the
non-modal ``silx 分析`` dialog and the ``widget_factory`` run-mode wiring.
"""
from __future__ import annotations

import math
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QDialog

from ir_test_designer.core.project import WidgetSpec
from ir_test_designer.gui.live_curve_canvas import LiveCurveCanvas
from ir_test_designer.gui.widget_factory import create_widget_instance

#: 200 appends on a 500-point curve must finish well inside this budget (ms).
BENCHMARK_UPDATES = 200
BENCHMARK_POINTS = 500
BENCHMARK_BUDGET_MS = 200.0


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _canvas(**kwargs) -> LiveCurveCanvas:
    app = _app()
    canvas = LiveCurveCanvas(**kwargs)
    canvas.resize(480, 300)
    canvas.show()
    app.processEvents()
    return canvas


def _spec(kind: str, title: str = "", **props) -> WidgetSpec:
    return WidgetSpec(id=f"w_{kind}", kind=kind, title=title or kind, w=420, h=240, props=dict(props))


def _mouse_event(kind: QEvent.Type, pos: QPointF, button: Qt.MouseButton, buttons: Qt.MouseButton) -> QMouseEvent:
    return QMouseEvent(
        kind,
        pos,
        pos,
        button,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )


# --------------------------------------------------------------------- factory
def test_factory_returns_live_curve_canvas_in_run_mode_only() -> None:
    _app()
    curve = create_widget_instance(_spec("plot1d", "万用表电压", unit="V"), None, design_mode=False)
    assert isinstance(curve, LiveCurveCanvas)
    assert curve.getGraphTitle() == "万用表电压"
    assert curve.mode() == "curve"
    assert curve.unit() == "V"
    assert curve.has_data() is False

    histogram = create_widget_instance(_spec("histogram", "灰度直方图"), None, design_mode=False)
    assert isinstance(histogram, LiveCurveCanvas)
    assert histogram.mode() == "histogram"
    assert histogram.getGraphTitle() == "灰度直方图"

    # Design mode keeps the static dark-slate preview card untouched.
    preview_curve = create_widget_instance(_spec("plot1d", "万用表电压"), None, design_mode=True)
    assert type(preview_curve).__name__ == "_ChartPreview"
    preview_hist = create_widget_instance(_spec("histogram", "灰度直方图"), None, design_mode=True)
    assert type(preview_hist).__name__ == "_ChartPreview"
    assert preview_hist.bars is not None

    for widget in (curve, histogram, preview_curve, preview_hist):
        widget.close()


# ------------------------------------------------------------------ benchmark
def test_curve_append_and_repaint_is_under_one_millisecond_per_update() -> None:
    app = _app()
    canvas = _canvas(title="高速曲线", unit="V")
    try:
        xs = list(range(BENCHMARK_POINTS))
        ys = [0.9 + 0.02 * math.sin(index / 12.0) for index in range(BENCHMARK_POINTS)]
        # Warm up font/paint caches so the benchmark measures the steady-state path.
        canvas.addCurve(xs, ys, legend="live", resetzoom=True)
        canvas.repaint()
        app.processEvents()

        started = time.perf_counter()
        for step in range(BENCHMARK_UPDATES):
            ys[step % BENCHMARK_POINTS] = 0.9 + 0.01 * step
            canvas.addCurve(xs, ys, legend="live", resetzoom=True)
            canvas.repaint()
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        per_update_ms = elapsed_ms / BENCHMARK_UPDATES
        print(
            f"\nLiveCurveCanvas: {BENCHMARK_UPDATES} updates x {BENCHMARK_POINTS} pts in "
            f"{elapsed_ms:.1f} ms -> {per_update_ms:.3f} ms/update"
        )
        assert elapsed_ms < BENCHMARK_BUDGET_MS, f"{elapsed_ms:.1f} ms >= {BENCHMARK_BUDGET_MS} ms"
        assert per_update_ms < 1.0

        # The fast path really kept the data (no silently dropped frames).
        curve = canvas.getCurve("live")
        assert curve is not None
        data_x, data_y = curve.getData()
        assert data_x.shape == (BENCHMARK_POINTS,)
        assert data_y.shape == (BENCHMARK_POINTS,)
        assert data_y[BENCHMARK_UPDATES - 1] == pytest.approx(0.9 + 0.01 * (BENCHMARK_UPDATES - 1))
    finally:
        canvas.close()


# ------------------------------------------------------------- silx duck typing
def test_add_curve_replaces_same_legend_and_exposes_silx_getters() -> None:
    app = _app()
    canvas = _canvas(title="电压", unit="V")
    try:
        canvas.addCurve([0, 1, 2], [0.9, 0.92, 0.9188], legend="dmm", resetzoom=True)
        assert canvas.getAllCurves(just_legend=True) == ["dmm"]
        curve = canvas.getCurve("dmm")
        assert curve is not None
        assert curve.getLegend() == "dmm"
        data_x, data_y = curve.getData()
        assert list(data_x) == [0.0, 1.0, 2.0]
        assert list(data_y) == pytest.approx([0.9, 0.92, 0.9188])
        # Runner style: same legend + replace keeps exactly one curve.
        canvas.addCurve([0, 1, 2, 3], [0.9, 0.92, 0.9188, 0.93], legend="dmm", replace=True, resetzoom=True)
        assert len(canvas.getAllCurves()) == 1
        assert canvas.getCurve().getData()[1].size == 4
        assert canvas.getCurve() is canvas.getCurve("dmm")
        assert canvas.getCurve("缺失") is None

        # Latest value readout in the 24 px header: ``0.9300 V``.
        assert canvas.latest_value_text() == "0.9300 V"

        # Titles / axis labels round-trip like silx.
        canvas.setGraphTitle("万用表电压")
        canvas.setGraphXLabel("采样点")
        canvas.setGraphYLabel("电压")
        assert canvas.getGraphTitle() == "万用表电压"
        assert canvas.getGraphXLabel() == "采样点"
        assert canvas.getGraphYLabel() == "电压"

        # Axis shims used by ws_runner_window (_render_plot centres the Y axis).
        canvas.getYAxis().setLimits(0.85, 0.95)
        assert canvas.getYAxis().getLimits() == pytest.approx((0.85, 0.95))
        canvas.resetZoom()
        y_min, y_max = canvas.getYAxis().getLimits()
        assert y_min < 0.9 < y_max

        # An explicit silx colour is honoured (the runner passes ``#6877D4``).
        canvas.addCurve([0, 1], [1.0, 2.0], legend="彩色", color="#6877D4", resetzoom=False)
        assert canvas.getCurve("彩色").getColor() == "#6877d4"

        app.processEvents()
        assert not canvas.grab().isNull()
    finally:
        canvas.close()


def test_histogram_renders_and_reports_silx_histogram_data() -> None:
    app = _app()
    canvas = _canvas(title="灰度直方图", mode="histogram")
    try:
        samples = np.arange(0, 4096, 7, dtype=float)
        counts, edges = np.histogram(samples, bins=64)
        canvas.addHistogram(counts, edges, legend="直方图", fill=True, replace=True, resetzoom=True)

        item = canvas.getHistogram()
        assert item is not None
        assert item.getLegend() == "直方图"
        got_counts, got_edges, _baseline = item.getData()
        assert np.asarray(got_counts, dtype=float).shape == (64,)
        assert np.asarray(got_edges, dtype=float).shape == (65,)
        assert float(np.asarray(got_counts).sum()) == pytest.approx(float(samples.size))
        assert canvas.getAllHistograms(just_legend=True) == ["直方图"]
        assert canvas.getHistogram("直方图") is item
        assert canvas.getHistogram("不存在") is None
        assert canvas.getAllCurves() == []

        # Re-adding with the same legend replaces in place (no flicker / no duplicates).
        canvas.addHistogram(counts * 2.0, edges, legend="直方图", replace=True, resetzoom=True)
        assert len(canvas.getAllHistograms()) == 1
        assert float(np.max(canvas.getHistogram().getData()[0])) == pytest.approx(float(np.max(counts)) * 2.0)

        app.processEvents()
        pixmap = canvas.grab()
        assert not pixmap.isNull()
        assert canvas.latest_value_text().startswith("峰值 ")

        # clear() drops data and the readout.
        canvas.clear()
        assert canvas.getAllHistograms() == []
        assert canvas.getHistogram() is None
        assert canvas.latest_value_text() == ""
        assert not canvas.has_data()
    finally:
        canvas.close()


def test_clear_and_reset_zoom_reset_view_limits_and_data() -> None:
    app = _app()
    canvas = _canvas(title="曲线")
    try:
        canvas.addCurve([0, 1, 2, 3], [1.0, 2.0, 3.0, 4.0], legend="a")
        canvas.getXAxis().setLimits(0.5, 1.5)
        canvas.getYAxis().setLimits(1.5, 2.5)
        assert canvas.getXAxis().getLimits() == pytest.approx((0.5, 1.5))
        assert canvas.getYAxis().getLimits() == pytest.approx((1.5, 2.5))

        canvas.resetZoom()
        x_min, x_max = canvas.getXAxis().getLimits()
        assert x_min < 0.0 and x_max > 3.0
        y_min, y_max = canvas.getYAxis().getLimits()
        assert y_min < 1.0 and y_max > 4.0

        canvas.clear()
        assert canvas.getAllCurves() == []
        assert canvas.getCurve() is None
        assert not canvas.has_data()
        # An empty canvas still paints the muted "waiting" hint instead of raising.
        app.processEvents()
        assert not canvas.grab().isNull()
    finally:
        canvas.close()


# ----------------------------------------------------------------------- theme
def test_dark_and_light_theme_switch_repaints_cleanly() -> None:
    app = _app()
    canvas = _canvas(title="主题")
    try:
        canvas.addCurve([0, 1, 2], [3.0, 4.0, 5.0], legend="a")
        assert canvas.is_dark_theme() is False
        light = canvas.grab().toImage()
        assert light.pixelColor(4, canvas.height() - 4).name() == "#ffffff"
        assert light.pixelColor(canvas.width() // 2, 2).name() == "#f8fafc"

        canvas.set_dark_theme(True)
        assert canvas.is_dark_theme() is True
        app.processEvents()
        dark = canvas.grab().toImage()
        assert dark.pixelColor(4, canvas.height() - 4).name() == "#181920"
        assert dark.pixelColor(canvas.width() // 2, 2).name() == "#111317"

        canvas.set_dark_theme(False)
        assert canvas.is_dark_theme() is False
        again = canvas.grab().toImage()
        assert again.pixelColor(4, canvas.height() - 4).name() == "#ffffff"
        # Theme switching must not disturb the data.
        assert canvas.getCurve("a").getData()[1].size == 3
    finally:
        canvas.close()


# ---------------------------------------------------------------- interaction
def test_mouse_hover_zoom_pan_and_double_click_keep_limits_sane() -> None:
    app = _app()
    canvas = _canvas(title="交互")
    try:
        canvas.addCurve(list(range(50)), [float(index) for index in range(50)], legend="a")
        rect = canvas._plot_rect()
        center = rect.center()

        canvas.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, center, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton))
        readout = canvas.hover_readout()
        assert readout is not None
        x_limits = canvas.getXAxis().getLimits()
        y_limits = canvas.getYAxis().getLimits()
        # Hovering the plot centre reports the exact middle of both axis ranges.
        assert readout[0] == pytest.approx((x_limits[0] + x_limits[1]) / 2.0, rel=1e-6)
        assert readout[1] == pytest.approx((y_limits[0] + y_limits[1]) / 2.0, rel=1e-6)

        baseline_x = x_limits
        baseline_y = y_limits
        wheel = QWheelEvent(
            center,
            center,
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        canvas.wheelEvent(wheel)
        zoomed_x = canvas.getXAxis().getLimits()
        zoomed_y = canvas.getYAxis().getLimits()
        assert (zoomed_x[1] - zoomed_x[0]) < (baseline_x[1] - baseline_x[0])
        assert (zoomed_y[1] - zoomed_y[0]) < (baseline_y[1] - baseline_y[0])

        # Double-click restores the auto-range.
        canvas.mouseDoubleClickEvent(
            _mouse_event(QEvent.Type.MouseButtonDblClick, center, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        )
        assert canvas.getXAxis().getLimits() == pytest.approx(baseline_x)
        assert canvas.getYAxis().getLimits() == pytest.approx(baseline_y)

        # Left-drag pans: the span is preserved and the view shifts.
        drag_start = QPointF(center.x(), center.y())
        drag_end = QPointF(center.x() + 40.0, center.y())
        canvas.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, drag_start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        )
        canvas.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, drag_end, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton))
        canvas.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, drag_end, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        )
        panned_x = canvas.getXAxis().getLimits()
        assert panned_x[1] < baseline_x[1]
        assert (panned_x[1] - panned_x[0]) == pytest.approx(baseline_x[1] - baseline_x[0])

        canvas.resetZoom()
        app.processEvents()
        assert canvas.getXAxis().getLimits() == pytest.approx(baseline_x)
        assert not canvas.grab().isNull()
    finally:
        canvas.close()


# ------------------------------------------------------------ silx analysis
def test_open_silx_analysis_opens_non_modal_dialog_with_a_frozen_copy() -> None:
    pytest.importorskip("silx.gui.plot")
    app = _app()
    canvas = _canvas(title="离线分析")
    try:
        # No data yet -> nothing to analyse, and no dialog is created.
        assert canvas.open_silx_analysis() is None
        assert canvas._analysis_dialogs == []

        xs = [float(index) for index in range(32)]
        ys = [0.5 + 0.01 * index for index in range(32)]
        canvas.addCurve(xs, ys, legend="曲线A")
        dlg = canvas.open_silx_analysis()
        assert isinstance(dlg, QDialog)
        assert dlg.isModal() is False
        assert dlg.isVisible() is True
        assert dlg in canvas._analysis_dialogs
        assert "32" in dlg.windowTitle()

        # The frozen copy is independent: later live updates must not touch the dialog data.
        canvas.addCurve(xs, [value * 10.0 for value in ys], legend="曲线A")
        from silx.gui.plot import Plot1D

        plot = dlg.findChild(Plot1D)
        assert plot is not None
        frozen = plot.getCurve("曲线A")
        assert frozen is not None
        assert float(np.asarray(frozen.getData()[1])[-1]) == pytest.approx(ys[-1])

        dlg.close()
        app.processEvents()
        assert dlg not in canvas._analysis_dialogs

        # Histograms are frozen into the same dialog flavour.
        canvas.clear()
        counts, edges = np.histogram(np.linspace(0.0, 1.0, 512), bins=32)
        canvas.addHistogram(counts, edges, legend="直方图A")
        hist_dlg = canvas.open_silx_analysis()
        assert isinstance(hist_dlg, QDialog)
        hist_plot = hist_dlg.findChild(Plot1D)
        assert hist_plot is not None
        assert hist_plot.getHistogram("直方图A") is not None
        hist_dlg.close()
        app.processEvents()
        assert hist_dlg not in canvas._analysis_dialogs
    finally:
        canvas.close()


def test_band_replace_discards_invalid_old_envelope() -> None:
    canvas = _canvas()
    for _ in range(10):
        canvas.addBand([3, 1, 1], [20, np.nan, 10], [5, 7, 11], legend="A")
    assert canvas.getBands(True) == ["A"]
    x, low, high = canvas.getBands()[0].getData()
    assert x.tolist() == [3, 1] and low.tolist() == [5, 10] and high.tolist() == [20, 11]
    canvas.addBand([0], [2], [3], legend="B")
    canvas.addBand([0], [np.nan], [np.inf], legend="A")
    assert canvas.getBands(True) == ["B"]
    canvas.addBand([], [], [], legend="B")
    assert not canvas.getBands()
    canvas.close()
