"""Runner responsiveness guards + 像素反转 switch + XY/PTC curve support.

Covers the regressions this module exists for:

* the GUI thread must never pay ``repr(ndarray)`` or a ``pop(0)`` histogram flatten for a
  full 512×640 frame, while a one-pixel edit in the middle of a frame must still reach
  the canvas;
* pages that are not the active tab defer their heavy repaints and are flushed exactly
  once when the operator switches to them, and ``last_reports`` stays bounded;
* the title-bar 像素反转 switch is the single polarity owner: it mirrors / locks the
  session, and a display-ready frame is never re-inverted in ``_poll_live_frame``;
* ``analysis.frame_stats`` reports the exact p05/median/p95 of the mean image cheaply, and
  a PTC ``plot1d`` can render a 5 %–95 % quantile band plus companion curves;
* the title-bar detector COM selector / 关串口 button drive the live session without
  touching the station file or the power fence, and lock while a flow runs.

``LiveCurveCanvas.addCurve(x, y, ...)`` was already X-agnostic, so these tests pin that
contract (arbitrary X ranges, non-monotonic PTC sweeps, real ``(X, Y)`` crosshair readout)
together with the newer band/multi-trace palette against future changes.
"""
from __future__ import annotations

import gc
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("numpy")
import numpy as np

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QPushButton

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ProjectSpec,
    WidgetSpec,
)
from ir_test_designer.gui.live_curve_canvas import LiveCurveCanvas
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession
from ir_test_runner.engine import RunReport, RunnerState
from ir_test_runner.instrument_modules import (
    _percentiles_linear,
    build_ws1000_instrument_handlers,
)
from ir_test_runner.telemetry_monitor import StationTelemetryMonitor
from ir_test_runner.ws_runner_window import (
    MAX_LAST_REPORTS,
    WsRunnerWindow,
)

FRAME_SHAPE = (512, 640)


# --------------------------------------------------------------------- helpers
@pytest.fixture(autouse=True)
def _release_qt_widgets():
    """Delete this module's closed windows and collect garbage after every test.

    The suite builds (and closes) several whole runner windows per test, and a closed
    ``QWidget`` only dies on ``deleteLater`` + GC. Releasing them keeps any following
    micro-benchmark in the same process honest instead of measuring a fragmented heap.
    """
    yield
    app = QApplication.instance()
    if app is not None:
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
    gc.collect()


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _ptc_rows() -> list[dict[str, float]]:
    """A PTC hysteresis sweep: X rises then falls, so the order must be preserved."""
    x_values = [1000.0, 1500.0, 2000.0, 2500.0, 3000.0, 2500.0, 2000.0, 1500.0, 1000.0]
    return [
        {"mean_dn": x, "rms2_dn2": 100.0 + 40.0 * index, "frame_index": index}
        for index, x in enumerate(x_values)
    ]


def _project() -> ProjectSpec:
    """Three pages: live image, statistics (histogram + table) and an XY/PTC curve."""
    return ProjectSpec(
        project_id="proj_perf_xy",
        name="Runner 性能与 XY 曲线工程",
        pages=[
            PageSpec(
                id="page_live",
                title="实时页",
                widgets=[
                    WidgetSpec(
                        id="w_live",
                        kind="plot2d",
                        title="实时图像",
                        x=24,
                        y=24,
                        w=320,
                        h=240,
                        bind={"source": "live"},
                    ),
                    WidgetSpec(
                        id="w_hist_main",
                        kind="histogram",
                        title="主页面直方图",
                        x=360,
                        y=24,
                        w=320,
                        h=240,
                        bind={"source": "noise_samples"},
                    ),
                ],
            ),
            PageSpec(
                id="page_stats",
                title="统计页",
                widgets=[
                    WidgetSpec(
                        id="w_hist",
                        kind="histogram",
                        title="噪声分布",
                        x=24,
                        y=24,
                        w=320,
                        h=240,
                        bind={"source": "noise_samples"},
                    ),
                    WidgetSpec(
                        id="w_table",
                        kind="table",
                        title="统计表",
                        x=360,
                        y=24,
                        w=320,
                        h=240,
                        bind={"source": "table_rows"},
                    ),
                ],
            ),
            PageSpec(
                id="page_ptc",
                title="PTC 曲线页",
                widgets=[
                    WidgetSpec(
                        id="w_ptc",
                        kind="plot1d",
                        title="PTC 曲线",
                        x=24,
                        y=24,
                        w=480,
                        h=280,
                        props={
                            "x_field": "mean_dn",
                            "y_field": "rms2_dn2",
                            "x_label": "均值 / DN",
                            "y_label": "RMS² / DN²",
                        },
                        bind={"source": "ptc_points"},
                    ),
                ],
            ),
        ],
        flows=[
            FlowSpec(
                id="flow_quick",
                name="快速流程",
                nodes=[
                    FlowNodeSpec(
                        id="n_wait",
                        module_id="flow.countdown",
                        name="等待",
                        params={"duration_ms": 350},
                    )
                ],
            )
        ],
    )


def _window() -> WsRunnerWindow:
    _app()
    window = WsRunnerWindow(_project(), simulation=True)
    window.show()
    QApplication.processEvents()
    return window


def _record(window: WsRunnerWindow, widget_id: str):
    return next(record for record in window.bound_widgets if record.spec.id == widget_id)


def _pump(predicate, timeout_s: float = 10.0) -> bool:
    app = _app()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _mouse_move(pos: QPointF) -> QMouseEvent:
    return QMouseEvent(
        QEvent.Type.MouseMove,
        pos,
        pos,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )


# ------------------------------------------------------- histogram (vectorised)
def test_histogram_samples_of_a_full_frame_are_fast_and_exact() -> None:
    """512×640 float32 must flatten in pure NumPy (well under 20 ms, exact values)."""
    rng = np.random.default_rng(20240409)
    frame = rng.random(FRAME_SHAPE, dtype=np.float32) * 4096.0
    frame[0, 0] = np.nan
    frame[1, 1] = np.inf

    timings: list[float] = []
    samples = None
    for _ in range(3):
        started = time.perf_counter()
        samples = WsRunnerWindow._histogram_samples(frame)
        timings.append((time.perf_counter() - started) * 1000.0)

    assert samples is not None
    assert min(timings) < 20.0, timings
    assert isinstance(samples, np.ndarray)
    assert samples.ndim == 1
    assert samples.dtype == np.float64

    expected = frame.astype(np.float64).ravel()
    expected = expected[np.isfinite(expected)]
    assert samples.size == expected.size == frame.size - 2
    # Exact finite payload, no rounding, no duplicated / dropped samples.
    assert np.array_equal(np.sort(samples), np.sort(expected))
    assert np.histogram(samples, bins=64)[0].sum() == samples.size


def test_histogram_samples_keep_the_tolerant_path_for_python_payloads() -> None:
    """Small/mixed Python sequences still skip ``None`` / bools / junk instead of raising."""
    assert WsRunnerWindow._histogram_samples([1, None, True, "x", 2.5]) == [1.0, 2.5]
    assert list(WsRunnerWindow._histogram_samples([[1.0, 2.0], [3.0]])) == [1.0, 2.0, 3.0]
    assert len(WsRunnerWindow._histogram_samples(None)) == 0
    assert len(WsRunnerWindow._histogram_samples("junk")) == 0


# ----------------------------------------------------- fingerprint (single pixel)
def test_render_fingerprint_notices_a_single_centre_pixel_edit() -> None:
    """``repr`` elides the middle of a large array: the fingerprint must not."""
    frame = np.zeros(FRAME_SHAPE, dtype=np.float32)
    assert "..." in repr(frame), "repr must ellipsize, otherwise this test proves nothing"

    before = WsRunnerWindow._render_fingerprint(frame)
    frame[FRAME_SHAPE[0] // 2, FRAME_SHAPE[1] // 2] = 1.0
    after = WsRunnerWindow._render_fingerprint(frame)

    assert before != after
    # ... while an untouched frame keeps its token (no needless repaint).
    assert after == WsRunnerWindow._render_fingerprint(frame)


def test_render_fingerprint_is_cheap_and_handles_empty_arrays() -> None:
    frame = np.ones(FRAME_SHAPE, dtype=np.float32)
    started = time.perf_counter()
    for _ in range(5):
        WsRunnerWindow._render_fingerprint(frame)
    per_call_ms = (time.perf_counter() - started) * 1000.0 / 5.0
    assert per_call_ms < 20.0, per_call_ms

    empty = np.zeros((0, 4), dtype=np.float32)
    fingerprint = WsRunnerWindow._render_fingerprint(empty)
    assert len(fingerprint) == 4
    assert fingerprint[1] == (0, 4) and fingerprint[2] == "float32"
    # Non-array values keep the cheap repr contract.
    assert WsRunnerWindow._render_fingerprint(3.5) == "3.5"


def test_apply_values_repaints_when_only_the_centre_pixel_changed() -> None:
    """End-to-end: a centre-pixel edit must reach the widget, not be de-duplicated away."""
    window = _window()
    try:
        live = _record(window, "w_live")
        window.tab_widget.set_current_index(0)
        live.widget.clear()

        first = np.zeros(FRAME_SHAPE, dtype=np.float32)
        window._apply_values({"live": first})
        QApplication.processEvents()
        assert live.widget.getImage("live") is not None
        first_seen = live.last_render

        second = first.copy()
        second[FRAME_SHAPE[0] // 2, FRAME_SHAPE[1] // 2] = 7.0
        window._apply_values({"live": second})
        QApplication.processEvents()
        assert live.last_render != first_seen
        rendered = live.widget.getImage("live")
        assert rendered is not None
        assert float(np.asarray(rendered.getData())[FRAME_SHAPE[0] // 2, FRAME_SHAPE[1] // 2]) != 0.0
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------------------------- hidden tab deferral
def test_hidden_tab_defers_heavy_renders_and_flushes_on_switch() -> None:
    window = _window()
    try:
        hist = _record(window, "w_hist")  # page 1, hidden while page 0 is active
        table = _record(window, "w_table")  # page 1, hidden
        window.tab_widget.set_current_index(0)
        QApplication.processEvents()
        hist.widget.clear()

        rows = [{"mean_dn": 10.0 + index, "rms2_dn2": 100.0 * index} for index in range(6)]
        window._apply_values(
            {
                "noise_samples": np.arange(2048, dtype=np.float32),
                "table_rows": rows,
            }
        )
        QApplication.processEvents()

        # Nothing was painted while the page was hidden...
        assert hist.widget.getAllHistograms() == []
        assert hist.widget.has_data() is False
        assert table.widget.rowCount() <= 3  # untouched preview table
        assert hist.pending_render is True
        assert table.pending_render is True

        # ... and switching to that tab repaints the newest deferred value immediately.
        window.tab_widget.set_current_index(1)
        QApplication.processEvents()
        assert hist.pending_render is False
        assert table.pending_render is False
        assert hist.widget.has_data() is True
        assert len(hist.widget.getAllHistograms()) == 1
        assert table.widget.rowCount() == len(rows)
        assert table.widget.columnCount() == 2
    finally:
        window.close()
        QApplication.processEvents()


def test_visible_page_still_renders_immediately() -> None:
    """The deferral is strictly per hidden tab: the active page keeps live updates."""
    window = _window()
    try:
        hist_main = _record(window, "w_hist_main")  # page 0, the active tab
        window.tab_widget.set_current_index(0)
        hist_main.widget.clear()

        window._apply_values({"noise_samples": np.arange(512, dtype=np.float32)})
        QApplication.processEvents()

        assert hist_main.pending_render is False
        assert hist_main.widget.has_data() is True
        assert len(hist_main.widget.getAllHistograms()) == 1
    finally:
        window.close()
        QApplication.processEvents()


def test_hidden_tab_keeps_only_the_newest_deferred_value() -> None:
    window = _window()
    try:
        window.tab_widget.set_current_index(0)
        hist = _record(window, "w_hist")
        hist.widget.clear()

        window._apply_values({"noise_samples": np.arange(64, dtype=np.float32)})
        window._apply_values({"noise_samples": np.arange(64, dtype=np.float32) + 1000.0})
        assert hist.pending_render is True
        assert float(np.min(np.asarray(hist.pending_value))) == pytest.approx(1000.0)

        window.tab_widget.set_current_index(1)
        QApplication.processEvents()
        item = hist.widget.getAllHistograms()[0]
        counts, edges, _baseline = item.getData()
        # The newest payload (min 1000) is what got painted, not the older one.
        assert float(edges[0]) >= 999.0
        assert int(np.sum(counts)) == 64
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------------------------ history boundedness
def test_last_reports_history_is_capped_at_twenty() -> None:
    window = _window()
    try:
        for index in range(25):
            window._on_run_finished(
                RunReport(
                    run_id=f"run_{index}",
                    flow_id="flow_quick",
                    state=RunnerState.COMPLETED,
                    trace=[],
                    vars={},
                )
            )
        assert len(window.last_reports) == MAX_LAST_REPORTS == 20
        # The oldest runs are dropped first; the newest report always survives.
        assert window.last_reports[-1].run_id == "run_24"
        assert window.last_reports[0].run_id == "run_5"
        assert window.last_report is not None and window.last_report.run_id == "run_24"
    finally:
        window.close()
        QApplication.processEvents()


# ---------------------------------------------------------------- 像素反转 switch
def test_pixel_invert_check_is_present_and_mirrors_the_session() -> None:
    window = _window()
    try:
        check = window.findChild(QCheckBox, "pixelInvertCheck")
        assert check is not None and check is window.pixel_invert_check
        assert check.text() == "像素反转"
        assert "65535-x" in check.toolTip()
        assert check.isChecked() is bool(getattr(window.session, "pixels_inverted", True))
        assert check.isEnabled() is True

        # Toggling publishes to the session polarity owner (runtime var fallback here).
        check.setChecked(False)
        QApplication.processEvents()
        assert window.session.runtime_vars["pixel_inverted"] is False
        check.setChecked(True)
        QApplication.processEvents()
        assert window.session.runtime_vars["pixel_inverted"] is True
    finally:
        window.close()
        QApplication.processEvents()


def test_pixel_invert_check_is_locked_while_a_flow_runs() -> None:
    window = _window()
    try:
        check = window.pixel_invert_check
        assert check.isEnabled() is True

        window.run_flow("flow_quick")
        assert _pump(lambda: window.is_running) is True
        assert check.isEnabled() is False

        assert window.wait_for_idle(20000) is True
        assert window.is_running is False
        assert check.isEnabled() is True
    finally:
        window.close()
        QApplication.processEvents()


def test_pixel_invert_check_follows_a_station_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from ir_test_runner import ws_runner_window as window_module
    from ir_test_runner.direct_hardware import DirectHardwareSession

    window = _window()
    try:
        check = window.pixel_invert_check
        assert check.isChecked() is True

        class _InvertedStation(DirectHardwareSession):
            pixels_inverted = False

        monkeypatch.setattr(window_module, "DirectHardwareSession", _InvertedStation)
        window.set_station_path(None)
        QApplication.processEvents()

        assert isinstance(window.session, _InvertedStation)
        assert check.isChecked() is False
        assert check.isEnabled() is True
    finally:
        window.close()
        QApplication.processEvents()


def test_live_frame_submits_display_ready_polarity_without_double_inverting() -> None:
    window = _window()
    try:
        live = _record(window, "w_live")

        class _CachedCapture:
            def __init__(self) -> None:
                self.buffer = np.full((8, 16), 1234, dtype=np.uint16)

            def pop_latest_display_frame(self):
                return self.buffer

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

        capture = _CachedCapture()
        window.session._fx3 = capture
        submitted: dict[str, object] = {}

        def _record_submit(frame, **kwargs):
            submitted["frame"] = np.array(frame, copy=True)
            submitted.update(kwargs)

        live.widget.submit_raw_frame = _record_submit  # type: ignore[method-assign]

        window._poll_live_frame()

        assert submitted.get("invert_uint16") is False, submitted
        assert submitted.get("legend") == "live"
        # The triple-buffer frame is display-ready: handed over untouched (no second flip).
        assert int(np.asarray(submitted["frame"])[0, 0]) == 1234
        assert live.image_ready is True

        # Raw fallback: the window applies the session polarity exactly once itself.
        raw = np.full((8, 16), 1000, dtype=np.uint16)
        window.session.pop_latest_frame = lambda: raw  # type: ignore[attr-defined]
        submitted.clear()
        window._poll_live_frame()
        assert submitted.get("invert_uint16") is False
        assert int(np.asarray(submitted["frame"])[0, 0]) == 65535 - 1000
        assert int(raw[0, 0]) == 1000, "the session's raw frame must never be mutated"
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------------------------------ XY / PTC curve
def test_plot1d_with_xy_fields_draws_the_ptc_curve_1_to_1() -> None:
    window = _window()
    try:
        window.tab_widget.set_current_index(2)
        ptc = _record(window, "w_ptc")
        rows = _ptc_rows()

        window._apply_values({"ptc_points": rows})
        QApplication.processEvents()

        canvas = ptc.widget
        assert canvas.getAllCurves(just_legend=True) == ["PTC 曲线"]
        xs, ys = canvas.getCurve("PTC 曲线").getData()
        # Non-monotonic X keeps the measured order: never sorted, never re-indexed.
        assert list(xs) == [row["mean_dn"] for row in rows]
        assert list(ys) == [row["rms2_dn2"] for row in rows]
        assert canvas.getGraphXLabel() == "均值 / DN"
        assert canvas.getGraphYLabel() == "RMS² / DN²"
        # The X axis really covers the measured span (not 0..n-1).
        assert canvas.x_data_range() is not None
        x_limits = canvas.getXAxis().getLimits()
        assert x_limits[0] < 1000.0 <= 3000.0 < x_limits[1]
        assert isinstance(canvas, LiveCurveCanvas)
    finally:
        window.close()
        QApplication.processEvents()


def test_xy_curve_crosshair_reports_the_true_x_and_y() -> None:
    window = _window()
    try:
        window.tab_widget.set_current_index(2)
        ptc = _record(window, "w_ptc")
        ptc.widget.resize(480, 300)
        window._apply_values({"ptc_points": _ptc_rows()})
        QApplication.processEvents()

        canvas = ptc.widget
        canvas.mouseMoveEvent(_mouse_move(canvas._plot_rect().center()))
        readout = canvas.hover_readout()
        assert readout is not None
        x_limits = canvas.getXAxis().getLimits()
        y_limits = canvas.getYAxis().getLimits()
        assert readout[0] == pytest.approx((x_limits[0] + x_limits[1]) / 2.0, rel=1e-6)
        assert readout[1] == pytest.approx((y_limits[0] + y_limits[1]) / 2.0, rel=1e-6)
        # A real GPOL-like sweep keeps a genuinely non-zero X range on the canvas.
        assert x_limits[1] - x_limits[0] > 1500.0

        # Off-screen (non-finite) rows never reach the curve.
        window._apply_values(
            {
                "ptc_points": [
                    {"mean_dn": 5.0, "rms2_dn2": float("nan")},
                    {"mean_dn": float("inf"), "rms2_dn2": 1.0},
                    {"mean_dn": 7.0, "rms2_dn2": 9.0},
                ]
            }
        )
        QApplication.processEvents()
        xs, ys = canvas.getCurve("PTC 曲线").getData()
        assert list(xs) == [7.0] and list(ys) == [9.0]
    finally:
        window.close()
        QApplication.processEvents()


def test_plot1d_without_xy_fields_keeps_the_scalar_history() -> None:
    window = _window()
    try:
        window.tab_widget.set_current_index(2)
        ptc = _record(window, "w_ptc")
        ptc.spec.props = {key: value for key, value in ptc.spec.props.items() if "field" not in key}
        ptc.widget.clear()
        ptc.last_render = ""
        ptc.history.clear()

        window._apply_values({"ptc_points": 12})
        QApplication.processEvents()

        xs, ys = ptc.widget.getCurve("PTC 曲线").getData()
        assert list(ys) == [12.0]
        assert list(xs) == [0.0]  # index-based history, not an XY pair
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------------------------- close_async reaper
class _BlockingPowerSession:
    """Power read that stays inside the driver for as long as ``release`` is unset."""

    def __init__(self, release: threading.Event, started: threading.Event) -> None:
        self.release = release
        self.started = started

    def power_read(self, _ctx, _params):  # noqa: ANN001 - mimics the session handler
        self.started.set()
        self.release.wait(1.5)
        return {"output_enabled": True, "voltage_v": 12.0, "current_a": 0.5}

    def dmm_read(self, _ctx, _params):  # noqa: ANN001 - mimics the session handler
        return {"value": 1.0, "unit": "V", "mode": "dcv"}


def test_close_async_returns_immediately_and_drops_the_late_callback() -> None:
    release = threading.Event()
    started = threading.Event()
    delivered: list[dict] = []
    monitor = StationTelemetryMonitor(_BlockingPowerSession(release, started))
    try:
        monitor.start_power_poll(interval_s=0.01, on_update=delivered.append)
        assert started.wait(2.0), "the fake power read never started"

        began = time.perf_counter()
        monitor.close_async()
        elapsed_ms = (time.perf_counter() - began) * 1000.0

        assert elapsed_ms < 100.0, elapsed_ms
        # Detached immediately: status and snapshot are honest without waiting for the read.
        assert monitor.is_power_polling() is False
        assert monitor.snapshot()["power_polling"] is False

        release.set()
        assert _pump(
            lambda: not [t for t in threading.enumerate() if t.name == "ir-telemetry-power"],
            timeout_s=5.0,
        ), "the reaped poll thread outlived its join budget"
        assert delivered == [], "a late read was delivered after close_async()"
        # close() stays a safe idempotent no-op afterwards.
        monitor.close()
        assert monitor.snapshot()["power_polling"] is False
    finally:
        release.set()
        monitor.close()


def test_close_async_also_silences_the_dmm_channel() -> None:
    class _Session:
        def power_read(self, _ctx, _params):  # noqa: ANN001
            return {"output_enabled": False}

        def dmm_read(self, _ctx, _params):  # noqa: ANN001
            return {"value": 0.5, "unit": "V", "mode": "dcv"}

    samples: list[dict] = []
    monitor = StationTelemetryMonitor(_Session())
    try:
        monitor.start_dmm_trend(interval_s=0.01, on_sample=samples.append)
        assert _pump(lambda: len(samples) >= 1, timeout_s=5.0)
        monitor.close_async()
        assert monitor.is_dmm_running() is False
        frozen = len(samples)
        time.sleep(0.1)
        assert len(samples) == frozen
    finally:
        monitor.close()


def test_runner_stop_telemetry_prefers_the_async_close() -> None:
    """GUI-thread teardown must never block on a monitor's hardware read."""
    window = _window()
    try:
        calls: list[str] = []

        class _Monitor:
            def close(self) -> None:  # pragma: no cover - must not be used
                calls.append("close")

            def close_async(self) -> None:
                calls.append("close_async")

        monkey = _Monitor()
        window.telemetry = monkey  # type: ignore[assignment]
        window._telemetry_monitors["power:det"] = monkey  # type: ignore[assignment]

        window._stop_telemetry()

        assert calls == ["close_async"]
        assert window.telemetry is None
        assert window._telemetry_monitors == {}

        # closeEvent keeps the proven synchronous join for process shutdown.
        window.telemetry = monkey  # type: ignore[assignment]
        window._stop_telemetry(blocking=True)
        assert calls[-1] == "close"
    finally:
        window.close()
        QApplication.processEvents()


def test_hidden_tab_revert_a_b_a_does_not_flush_stale_b() -> None:
    """P1-1 regression: A (visible) -> B (hidden) -> A (hidden) -> tab switch must keep A."""
    window = _window()
    try:
        window.tab_widget.set_current_index(1)
        hist = _record(window, "w_hist")
        window._apply_values({"noise_samples": [1.0, 2.0, 3.0]})
        QApplication.processEvents()
        _, edges_a, _ = hist.widget.getAllHistograms()[0].getData()
        assert (float(edges_a[0]), float(edges_a[-1])) == pytest.approx((1.0, 3.0))

        # Switch away: queue B, then revert to A before switching back.
        window.tab_widget.set_current_index(0)
        window._apply_values({"noise_samples": [10.0, 20.0, 30.0]})
        assert hist.pending_render is True
        window._apply_values({"noise_samples": [1.0, 2.0, 3.0]})
        assert hist.pending_render is False
        assert hist.pending_value is None

        window.tab_widget.set_current_index(1)
        QApplication.processEvents()
        _, edges_after, _ = hist.widget.getAllHistograms()[0].getData()
        assert (float(edges_after[0]), float(edges_after[-1])) == pytest.approx((1.0, 3.0))
    finally:
        window.close()
        QApplication.processEvents()


def test_fingerprint_catches_balanced_in_place_pixel_edit() -> None:
    """P2 regression: +7 / -7 balanced edit in the same 512x640 ndarray still repaints."""
    window = _window()
    try:
        frame = np.zeros((512, 640), dtype=np.float32)
        fp_before = WsRunnerWindow._render_fingerprint(frame)
        frame[17, 23] = 7.0
        frame[400, 500] = -7.0
        fp_after = WsRunnerWindow._render_fingerprint(frame)
        assert fp_before != fp_after

        window.tab_widget.set_current_index(1)
        hist = _record(window, "w_hist")
        renders: list[int] = []
        orig = window._render_value

        def _spy(rec, val):
            if rec is hist:
                renders.append(1)
            return orig(rec, val)

        window._render_value = _spy  # type: ignore[method-assign]
        frame_2 = np.zeros((512, 640), dtype=np.float32)
        window._apply_values({"noise_samples": frame_2})
        assert len(renders) == 1
        frame_2[17, 23] = 7.0
        frame_2[400, 500] = -7.0
        window._apply_values({"noise_samples": frame_2})
        assert len(renders) == 2
    finally:
        window.close()
        QApplication.processEvents()


# --------------------------------------------------- frame_stats percentiles (5/50/95)
def test_frame_stats_reports_exact_p05_median_p95() -> None:
    """``analysis.frame_stats`` must report the exact percentiles of the mean image."""
    session = DirectHardwareSession(None)
    session._store_batch("ref_pct", np.full((3, 4, 5), 1234.0, dtype="float32"))
    handlers = build_ws1000_instrument_handlers(session)
    handler = handlers["analysis.frame_stats"]

    output = handler(RunContext(), {"batch_ref": "ref_pct"})

    mean_image = np.asarray(output["mean_image"], dtype=np.float64)
    expected_p05, expected_median, expected_p95 = np.percentile(mean_image, [5.0, 50.0, 95.0])
    assert output["p05_dn"] == pytest.approx(float(expected_p05), rel=1e-9)
    assert output["median_dn"] == pytest.approx(float(expected_median), rel=1e-9)
    assert output["p95_dn"] == pytest.approx(float(expected_p95), rel=1e-9)
    assert all(isinstance(output[key], float) for key in ("p05_dn", "median_dn", "p95_dn"))
    # A uniform frame collapses all three quantiles onto the mean.
    assert output["p05_dn"] == output["median_dn"] == output["p95_dn"] == pytest.approx(1234.0)

    # A gradient frame exercises the interpolation instead of a trivial constant.
    ramp = np.arange(1.0, 101.0, dtype=np.float32).reshape(10, 10)
    session._store_batch("ref_ramp", ramp[None, ...])
    ramp_output = handler(RunContext(), {"batch_ref": "ref_ramp"})
    ramp_p05, ramp_median, ramp_p95 = np.percentile(ramp.astype(np.float64), [5.0, 50.0, 95.0])
    assert ramp_output["p05_dn"] == pytest.approx(float(ramp_p05), rel=1e-9)
    assert ramp_output["median_dn"] == pytest.approx(float(ramp_median), rel=1e-9)
    assert ramp_output["p95_dn"] == pytest.approx(float(ramp_p95), rel=1e-9)
    assert ramp_output["p05_dn"] < ramp_output["median_dn"] < ramp_output["p95_dn"]

    # The values are scalars only: the mean image is not replaced/copied by the stats.
    assert np.asarray(ramp_output["mean_image"]).shape == ramp.shape


def test_frame_stats_percentiles_of_a_full_frame_stay_under_two_milliseconds() -> None:
    """512×640 percentile extraction is a single sort, not per-quantile partitions."""
    rng = np.random.default_rng(20240410)
    mean_image = (rng.random(FRAME_SHAPE, dtype=np.float32) * 4096.0).astype(np.float32)

    timings: list[float] = []
    values: tuple[float, ...] = ()
    for _ in range(3):
        started = time.perf_counter()
        values = _percentiles_linear(mean_image)
        timings.append((time.perf_counter() - started) * 1000.0)

    assert min(timings) < 2.0, timings
    expected = np.percentile(mean_image, [5.0, 50.0, 95.0])
    np.testing.assert_allclose(values, expected, rtol=1e-9)


# ------------------------------------------------- LiveCurveCanvas band / multi-trace
def _band_canvas() -> LiveCurveCanvas:
    _app()
    canvas = LiveCurveCanvas(title="PTC 分位带")
    canvas.resize(480, 300)
    canvas.show()
    QApplication.processEvents()
    return canvas


def test_canvas_add_band_stores_arrays_participates_in_range_and_clears() -> None:
    canvas = _band_canvas()
    try:
        xs = [1.0, 2.0, 3.0, 4.0, 3.0, 2.0, 1.0]  # non-monotonic PTC sweep
        lows = [1.0, 2.0, 3.0, 4.0, 3.0, 2.0, 1.0]
        highs = [4.0, 5.0, 6.0, 7.0, 6.0, 5.0, 4.0]
        canvas.addBand(xs, lows, highs)

        assert canvas.getBands(just_legend=True) == ["5%–95%"]
        stored_x, stored_low, stored_high = canvas.getBand("5%–95%").getData()
        np.testing.assert_allclose(stored_x, xs)
        np.testing.assert_allclose(stored_low, lows)
        np.testing.assert_allclose(stored_high, highs)
        assert canvas.has_data() is True

        # The band alone drives the auto-range (it exists before any curve does).
        x_limits = canvas.getXAxis().getLimits()
        y_limits = canvas.getYAxis().getLimits()
        assert x_limits[0] < 1.0 and x_limits[1] > 4.0
        assert y_limits[0] < 1.0 and y_limits[1] > 7.0

        # It really paints: the band centre is not the empty canvas background.
        canvas.clear()
        canvas.addBand([1.0, 4.0], [1.0, 1.0], [9.0, 9.0])
        QApplication.processEvents()
        rect = canvas._plot_rect()
        x_limits, y_limits = canvas._effective_limits()
        px, py = canvas._to_px(2.5, 5.0, rect, x_limits, y_limits)
        image = canvas.grab().toImage()
        painted = image.pixelColor(int(px), int(py))
        background = image.pixelColor(2, 2)
        assert painted.name() != background.name()

        # Replacing the same legend keeps one band; clear() drops it again.
        canvas.addBand([1.0, 4.0], [2.0, 2.0], [8.0, 8.0], replace=True)
        assert canvas.getBands(just_legend=True) == ["5%–95%"]
        canvas.clear()
        assert canvas.getBands() == []
        assert canvas.has_data() is False
        assert canvas.getXAxis().getLimits() == pytest.approx((0.0, 1.0))
    finally:
        canvas.close()


def test_canvas_multi_curve_palette_keeps_the_single_curve_default() -> None:
    canvas = _band_canvas()
    try:
        canvas.addCurve([0, 1], [0, 1], legend="主曲线")
        assert canvas._series_color(0, None).name() == "#2563eb"  # untouched default blue
        canvas.addCurve([0, 1], [1, 0], legend="中位数")
        canvas.addCurve([0, 1], [0.5, 0.5], legend="p05")
        assert canvas.getAllCurves(just_legend=True) == ["主曲线", "中位数", "p05"]
        assert canvas._series_color(1, None).name() == "#dc2626"  # 红
        assert canvas._series_color(2, None).name() == "#059669"  # 绿
        # An explicit colour still wins over the palette.
        assert canvas._series_color(1, "#123456").name() == "#123456"
        # Dark theme swaps to the brighter companion shades.
        canvas.set_dark_theme(True)
        assert canvas._series_color(1, None).name() == "#f87171"
        assert canvas._series_color(2, None).name() == "#34d399"
        # All three traces are really drawn.
        assert not canvas.grab().isNull()
        assert len(canvas.getAllCurves()) == 3
    finally:
        canvas.close()


# ---------------------------------------------------- runner 分位带 + 附加曲线渲染
def _percentile_rows() -> list[dict[str, float]]:
    """PTC rows carrying the main value plus the p05/p95/median companions."""
    rows: list[dict[str, float]] = []
    for index in range(8):
        mean_dn = 1000.0 + 250.0 * index
        spread = 40.0 + 5.0 * index
        rows.append(
            {
                "mean_dn": mean_dn,
                "rms2_dn2": (6.0 + index) ** 2,
                "median_dn": mean_dn - 5.0,
                "p05_dn": mean_dn - spread,
                "p95_dn": mean_dn + spread,
            }
        )
    return rows


def test_render_xy_curve_draws_the_quantile_band_and_companion_curves() -> None:
    window = _window()
    try:
        window.tab_widget.set_current_index(2)
        ptc = _record(window, "w_ptc")
        ptc.spec.props.update(
            {
                "band_low_field": "p05_dn",
                "band_high_field": "p95_dn",
                "extra_y_fields": "median_dn:中位数",
            }
        )
        rows = _percentile_rows()

        window._apply_values({"ptc_points": rows})
        QApplication.processEvents()

        canvas = ptc.widget
        assert canvas.getBands(just_legend=True) == ["5%–95%"]
        assert canvas.getAllCurves(just_legend=True) == ["PTC 曲线", "中位数"]

        band_x, band_low, band_high = canvas.getBand("5%–95%").getData()
        np.testing.assert_allclose(band_x, [row["mean_dn"] for row in rows])
        np.testing.assert_allclose(band_low, [row["p05_dn"] for row in rows])
        np.testing.assert_allclose(band_high, [row["p95_dn"] for row in rows])

        main_x, main_y = canvas.getCurve("PTC 曲线").getData()
        np.testing.assert_allclose(main_x, [row["mean_dn"] for row in rows])
        np.testing.assert_allclose(main_y, [row["rms2_dn2"] for row in rows])
        median_x, median_y = canvas.getCurve("中位数").getData()
        np.testing.assert_allclose(median_x, main_x)
        np.testing.assert_allclose(median_y, [row["median_dn"] for row in rows])

        # The band widens the Y auto-range beyond the main curve alone.
        y_limits = canvas.getYAxis().getLimits()
        assert y_limits[1] > max(row["rms2_dn2"] for row in rows)

        # A shorter retry clears the stale trace instead of leaving the old points behind.
        window._apply_values({"ptc_points": rows[:2]})
        QApplication.processEvents()
        assert canvas.getAllCurves(just_legend=True) == ["PTC 曲线", "中位数"]
        assert canvas.getCurve("PTC 曲线").getData()[0].size == 2
        assert canvas.getBand("5%–95%").getData()[0].size == 2
        x_limits = canvas.getXAxis().getLimits()
        assert x_limits[1] < rows[-1]["mean_dn"]  # the canvas really rescaled
    finally:
        window.close()
        QApplication.processEvents()


def test_render_xy_curve_parses_multiple_extra_fields_and_skips_missing_ones() -> None:
    window = _window()
    try:
        window.tab_widget.set_current_index(2)
        ptc = _record(window, "w_ptc")
        ptc.spec.props.update({"extra_y_fields": "median_dn:中位数, missing_field, rms2_dn2"})
        window._apply_values({"ptc_points": _percentile_rows()})
        QApplication.processEvents()

        # ``missing_field`` is skipped; a field without a legend uses the field name.
        assert ptc.widget.getAllCurves(just_legend=True) == ["PTC 曲线", "中位数", "rms2_dn2"]
        assert ptc.widget.getBands() == []
        assert window._extra_y_fields(ptc) == [
            ("median_dn", "中位数"),
            ("missing_field", "missing_field"),
            ("rms2_dn2", "rms2_dn2"),
        ]
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------- detector serial port (session methods)
def test_session_detector_port_roundtrip_never_writes_the_station_file() -> None:
    session = DirectHardwareSession(None)
    assert session.station_path is None
    assert session.detector_port() == ""
    # Nothing is open yet: releasing is a safe no-op.
    assert session.close_detector_serial() is False

    session.station = {
        "detector": {"location": "COM3", "device_id": "det_1"},
        "devices": {
            "det_1": {"kind": "detector", "location": "COM3"},
            "cam_1": {"kind": "camera", "location": "usb0"},
        },
    }
    assert session.detector_port() == "COM3"

    assert session.set_detector_port(" COM7 ") == "COM7"
    assert session.detector_port() == "COM7"
    assert session.station["detector"]["location"] == "COM7"
    assert session.station["devices"]["det_1"]["location"] == "COM7"
    # Unrelated devices keep their own location.
    assert session.station["devices"]["cam_1"]["location"] == "usb0"
    # Only the live session was re-pointed: nothing else was mutated.
    assert session.runtime_vars == {}
    assert session.station_path is None


def test_session_close_detector_serial_releases_before_switching_ports() -> None:
    session = DirectHardwareSession(None)
    session.station = {"detector": {"location": "COM3"}, "devices": {}}

    class _Driver:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    driver = _Driver()
    session._detector_driver = driver
    assert session.close_detector_serial() is True
    assert driver.closed == 1
    # The driver object stays cached (matching _release_detector_session): a second call
    # closes the reopened handle again instead of silently doing nothing.
    assert session._detector_driver is driver
    assert session.close_detector_serial() is True
    assert driver.closed == 2

    # Switching ports releases the old handle *before* the new name is published.
    order: list[str] = []
    original_close = driver.close

    def _tracked_close() -> None:
        order.append("close:" + session.station["detector"]["location"])
        original_close()

    driver.close = _tracked_close  # type: ignore[method-assign]
    assert session.set_detector_port("COM9") == "COM9"
    assert order == ["close:COM3"]
    assert session.detector_port() == "COM9"


# ------------------------------------------------ title-bar COM combo / 关串口 button
def test_title_bar_detector_port_combo_and_close_serial_button() -> None:
    window = _window()
    try:
        combo = window.findChild(QComboBox, "detectorPortCombo")
        assert combo is not None and combo is window.detector_port_combo
        assert combo.isEditable() is True
        button = window.findChild(QPushButton, "closeSerialBtn")
        assert button is not None and button is window.close_serial_btn
        assert button.text() == "关串口"
        assert "释放探测器串口长连接" in button.toolTip()
        assert combo.isEnabled() is True and button.isEnabled() is True

        # Choosing a port re-points the live session and reports it in the status bar.
        combo.setCurrentText("COM5")
        combo.activated.emit(0)
        QApplication.processEvents()
        assert window.session.detector_port() == "COM5"
        assert window._status_text == "探测器串口已切换为 COM5"
        assert combo.currentText() == "COM5"
        assert "COM5" in [combo.itemText(index) for index in range(combo.count())]

        # 关串口 releases the handle (no open session for a simulation station here).
        button.click()
        QApplication.processEvents()
        assert window._status_text == "已关闭探测器串口"
    finally:
        window.close()
        QApplication.processEvents()


def test_title_bar_serial_controls_lock_while_a_flow_runs() -> None:
    window = _window()
    try:
        combo = window.detector_port_combo
        button = window.close_serial_btn

        window.run_flow("flow_quick")
        assert _pump(lambda: window.is_running) is True
        assert combo.isEnabled() is False
        assert button.isEnabled() is False

        assert window.wait_for_idle(20000) is True
        assert window.is_running is False
        assert combo.isEnabled() is True
        assert button.isEnabled() is True
    finally:
        window.close()
        QApplication.processEvents()


def test_detector_port_combo_follows_a_station_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from ir_test_runner import ws_runner_window as window_module

    window = _window()
    try:

        class _StationWithPort(DirectHardwareSession):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.station = {"detector": {"location": "COM8"}, "devices": {}}

        monkeypatch.setattr(window_module, "DirectHardwareSession", _StationWithPort)
        window.set_station_path(None)
        QApplication.processEvents()

        assert isinstance(window.session, _StationWithPort)
        assert window.detector_port() == "COM8"
        assert window.detector_port_combo.currentText() == "COM8"
        assert "COM8" in [
            window.detector_port_combo.itemText(index)
            for index in range(window.detector_port_combo.count())
        ]
    finally:
        window.close()
        QApplication.processEvents()


def test_detector_port_combo_falls_back_to_the_station_port_without_pyserial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = _window()
    try:
        window.session.station = {"detector": {"location": "COM12"}, "devices": {}}
        monkeypatch.setattr(WsRunnerWindow, "_available_serial_ports", staticmethod(lambda: []))
        ports = window._populate_detector_ports()

        assert ports == ["COM12"]
        assert window.detector_port_combo.count() == 1
        assert window.detector_port_combo.currentText() == "COM12"
    finally:
        window.close()
        QApplication.processEvents()


def test_detector_port_combo_reenumerates_the_ports_when_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hot-plugged adapters must show up without restarting the runner."""
    window = _window()
    try:
        combo = window.detector_port_combo
        monkeypatch.setattr(
            WsRunnerWindow, "_available_serial_ports", staticmethod(lambda: ["COM1", "COM2"])
        )
        window._populate_detector_ports()
        assert [combo.itemText(index) for index in range(combo.count())] == ["COM1", "COM2"]

        monkeypatch.setattr(
            WsRunnerWindow,
            "_available_serial_ports",
            staticmethod(lambda: ["COM1", "COM2", "COM21"]),
        )
        try:
            combo.showPopup()
        finally:
            combo.hidePopup()
        assert "COM21" in [combo.itemText(index) for index in range(combo.count())]
    finally:
        window.close()
        QApplication.processEvents()
