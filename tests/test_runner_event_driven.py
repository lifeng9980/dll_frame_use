"""Event-driven runner timers + declarative ``props.telemetry_action`` background monitoring.

The runner window must cost 0% CPU while idle:

* ``_poll_timer`` (100 ms scalar/status pump) only ticks while a foreground flow runs and
  stops as soon as the queue drains;
* ``_frame_timer`` (60 ms fallback frame pump) only ticks while an FX3 stream is open, and
  live frames stay driven primarily by ``_live_frame_ready`` (queued from the capture thread);
* ``props.telemetry_action`` starts *daemon* power/DMM polls that stream into KPI + ``plot1d``
  widgets through a queued signal, never occupying the foreground flow queue.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QPushButton

from ir_test_designer.core.project import load_project
from ir_test_runner.engine import RunnerState
from ir_test_runner.project_tools import validate_ws_project
from ir_test_runner.ws_runner_window import (
    FRAME_POLL_INTERVAL_MS,
    POLL_INTERVAL_MS,
    WsRunnerWindow,
)


EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "ws1000-full-bench-control"

MONITOR_BUTTON = "连续监测：双路功耗 + DMM"
DMM_ONLY_BUTTON = "仅采 DMM6500 二极管曲线"
DET_ON_BUTTON = "开启探测器电源"
FX3_OPEN_BUTTON = "开启 FX3 实时画面"
FX3_STOP_BUTTON = "停止 FX3 采集"


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _window() -> WsRunnerWindow:
    _app()
    return WsRunnerWindow(load_project(EXAMPLE_DIR), simulation=True)


def _buttons(window: WsRunnerWindow) -> dict[str, QPushButton]:
    return {button.text(): button for button in window.findChildren(QPushButton)}


def _record(window: WsRunnerWindow, widget_id: str):
    return next(record for record in window.bound_widgets if record.spec.id == widget_id)


def _telemetry_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith("ir-telemetry")]


def _pump(predicate, timeout_s: float = 10.0) -> bool:
    """Process GUI events (delivering queued telemetry signals) until ``predicate`` holds."""
    app = _app()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _install_fake_station(window: WsRunnerWindow) -> None:
    """Deterministic ramping reads so telemetry samples are visibly distinct."""

    def fake_power_read(ctx, params):  # noqa: ANN001 - mimics the session handler
        resource_id = str(params.get("resource_id") or "")
        if resource_id == "res_cooler_pwr":
            fake_power_read.cooler = getattr(fake_power_read, "cooler", 0) + 1
            current = 1.0 + 0.01 * fake_power_read.cooler
            return {
                "output_enabled": True,
                "voltage_v": 12.0,
                "current_a": round(current, 4),
                # Owner-reported power wins over the derived value in the monitor.
                "power_w": round(12.0 * current, 4),
            }
        fake_power_read.det = getattr(fake_power_read, "det", 0) + 1
        current = 0.2 + 0.002 * fake_power_read.det
        return {
            "output_enabled": True,
            "voltage_v": 5.0,
            "current_a": round(current, 5),
        }

    def fake_dmm_read(ctx, params):  # noqa: ANN001 - mimics the session handler
        fake_dmm_read.count = getattr(fake_dmm_read, "count", 0) + 1
        value = 1.2 + 0.001 * fake_dmm_read.count
        return {"value": round(value, 5), "mode": "diode", "unit": "V", "valid": True}

    window.session.power_read = fake_power_read  # type: ignore[method-assign]
    window.session.dmm_read = fake_dmm_read  # type: ignore[method-assign]


# ------------------------------------------------------------------ idle timers
def test_idle_window_keeps_both_timers_stopped() -> None:
    """No flow and no FX3 stream: the runner window must not tick at all while idle."""
    window = _window()
    try:
        assert window._poll_timer.isActive() is False
        assert window._frame_timer.isActive() is False
        assert window._poll_timer.interval() == POLL_INTERVAL_MS == 100
        assert window._frame_timer.interval() == FRAME_POLL_INTERVAL_MS == 60
        assert window.is_running is False
    finally:
        window.close()
        QApplication.processEvents()


def test_poll_timer_runs_only_while_a_foreground_flow_is_active() -> None:
    """The 100 ms scalar/status pump starts with a flow and stops when the queue drains."""
    window = _window()
    try:
        # Keep the monitor flow short so the test observes a real running window.
        window.session.runtime_vars["monitor_samples"] = 8
        window.session.runtime_vars["monitor_interval_ms"] = 100
        assert window._poll_timer.isActive() is False

        window.run_flow("flow_monitor_power_dmm")
        assert _pump(lambda: window.is_running) is True
        assert window._poll_timer.isActive() is True

        assert window.wait_for_idle(20000) is True
        assert window.last_report is not None
        assert window.last_report.state == RunnerState.COMPLETED
        assert window._poll_timer.isActive() is False
        # A foreground flow never arms the FX3 frame pump.
        assert window._frame_timer.isActive() is False
    finally:
        window.close()
        QApplication.processEvents()


def test_frame_timer_tracks_capture_open_and_capture_stop() -> None:
    """The 60 ms fallback frame pump lives exactly as long as the FX3 stream."""
    window = _window()
    try:
        assert window._frame_timer.isActive() is False

        _buttons(window)[FX3_OPEN_BUTTON].click()
        assert window.wait_for_idle(20000) is True
        assert window.last_report is not None
        assert window.last_report.flow_id == "flow_fx3_live"
        assert window.last_report.state == RunnerState.COMPLETED
        assert window._frame_timer.isActive() is True
        assert window._poll_timer.isActive() is False

        _buttons(window)[FX3_STOP_BUTTON].click()
        assert window.wait_for_idle(20000) is True
        assert window.last_report.flow_id == "flow_fx3_stop"
        assert window._frame_timer.isActive() is False
        assert window._poll_timer.isActive() is False
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------------- declarative telemetry_action
def test_telemetry_action_streams_curves_and_never_blocks_the_flow_queue() -> None:
    """``toggle_all`` streams power + DMM samples while foreground clicks stay immediate."""
    window = _window()
    try:
        _install_fake_station(window)
        window.session.runtime_vars["monitor_interval_ms"] = 100
        threads_before = {thread.ident for thread in _telemetry_threads()}
        monitor_button = _buttons(window)[MONITOR_BUTTON]
        assert monitor_button.isEnabled() is True

        monitor_button.click()
        assert window._telemetry_monitors, "toggle_all must arm background channels"
        assert "power" in window._telemetry_monitors
        assert "dmm" in window._telemetry_monitors
        assert window.telemetry is not None
        # Background monitoring never starts a foreground flow or a timer.
        assert window.is_running is False
        assert window.presenter.queue_snapshot() == []
        assert window._poll_timer.isActive() is False
        assert window._frame_timer.isActive() is False

        cooler_plot = _record(window, "w_plot_cooler_w")
        det_plot = _record(window, "w_plot_det_w")
        dmm_plot = _record(window, "w_plot_dmm_v")
        assert _pump(
            lambda: min(len(cooler_plot.history), len(det_plot.history), len(dmm_plot.history)) >= 2
        ), "background telemetry never reached the plot1d widgets"

        # Scalar samples land on the curves and on the matching KPIs.
        assert max(cooler_plot.history) > min(cooler_plot.history)
        assert max(det_plot.history) > min(det_plot.history)
        assert max(dmm_plot.history) > min(dmm_plot.history)
        for widget_id, unit in (
            ("w_kpi_cooler_w", "W"),
            ("w_kpi_det_w", "W"),
            ("w_kpi_dmm_v", "V"),
        ):
            kpi = _record(window, widget_id)
            assert kpi.value_label is not None
            assert kpi.value_label.text().endswith(unit), kpi.value_label.text()
        runtime = window.session.runtime_vars
        assert float(runtime["cooler_power_w"]) > 0.0
        assert float(runtime["det_power_w"]) > 0.0
        assert float(runtime["dmm_voltage"]) > 0.0
        assert runtime["detector_on"] is True

        # A foreground button still executes immediately while telemetry keeps streaming.
        samples_before_click = len(cooler_plot.history)
        started = time.monotonic()
        _buttons(window)[DET_ON_BUTTON].click()
        assert window.wait_for_idle(20000) is True
        assert window.last_report is not None
        assert window.last_report.flow_id == "flow_det_on"
        assert window.last_report.state == RunnerState.COMPLETED
        assert time.monotonic() - started < 15.0
        assert window._telemetry_monitors, "foreground flow must not stop background telemetry"
        assert _pump(lambda: len(cooler_plot.history) > samples_before_click), (
            "background telemetry stalled while a foreground flow ran"
        )

        # Clicking the same button again stops every channel promptly and cleanly.
        monitor_button.click()
        assert window._telemetry_monitors == {}
        assert window.telemetry is None
        assert _pump(
            lambda: not [
                thread
                for thread in _telemetry_threads()
                if thread.ident not in threads_before
            ],
            timeout_s=6.0,
        ), "telemetry threads outlived the toggle_all stop"
        frozen = len(cooler_plot.history)
        assert _pump(lambda: len(cooler_plot.history) == frozen, timeout_s=1.0)
        assert len(cooler_plot.history) == frozen
    finally:
        window.close()
        QApplication.processEvents()


def test_telemetry_action_toggle_dmm_only_and_stop_all() -> None:
    """``toggle_dmm`` starts just the DMM channel; ``stop_all`` clears everything."""
    window = _window()
    try:
        _install_fake_station(window)
        window.session.runtime_vars["monitor_interval_ms"] = 100
        dmm_plot = _record(window, "w_plot_dmm_v")
        cooler_plot = _record(window, "w_plot_cooler_w")

        _buttons(window)[DMM_ONLY_BUTTON].click()
        assert set(window._telemetry_monitors) == {"dmm"}
        assert _pump(lambda: len(dmm_plot.history) >= 2)
        assert len(cooler_plot.history) == 0

        window._handle_telemetry_action("stop_all", "测试停止")
        assert window._telemetry_monitors == {}
        assert window.telemetry is None
    finally:
        window.close()
        QApplication.processEvents()


def test_telemetry_stops_on_project_switch_and_close() -> None:
    """``set_project`` / ``closeEvent`` tear every background poll down (no thread leaks)."""
    window = _window()
    threads_before = {thread.ident for thread in _telemetry_threads()}
    try:
        _install_fake_station(window)
        window.session.runtime_vars["monitor_interval_ms"] = 100
        _buttons(window)[MONITOR_BUTTON].click()
        assert window._telemetry_monitors

        assert window.set_project(load_project(EXAMPLE_DIR)) is True
        assert window._telemetry_monitors == {}
        assert window.telemetry is None
        assert window._poll_timer.isActive() is False
        assert window._frame_timer.isActive() is False
        assert _pump(
            lambda: not [
                thread for thread in _telemetry_threads() if thread.ident not in threads_before
            ],
            timeout_s=6.0,
        )
    finally:
        window.close()
        QApplication.processEvents()


def test_toggle_theme_retints_widgets_exposing_set_dark_theme() -> None:
    """Every ``bound_widgets`` widget with ``set_dark_theme`` follows the theme flip."""
    window = _window()
    try:
        record = _record(window, "w_kpi_cooler_w")
        seen: list[bool] = []
        record.widget.set_dark_theme = lambda dark: seen.append(bool(dark))  # type: ignore[attr-defined]
        assert window.toggle_theme() is True
        assert window.toggle_theme() is False
        assert seen == [True, False]
    finally:
        window.close()
        QApplication.processEvents()


# -------------------------------------------------------------------- manifest
def test_full_bench_project_validates_without_errors_or_warnings() -> None:
    """The upgraded example keeps ``validate_ws_project`` fully clean."""
    result = validate_ws_project(EXAMPLE_DIR)
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["warnings"] == []

    project = load_project(EXAMPLE_DIR)
    monitor = next(w for w in project.pages[0].widgets if w.id == "w_btn_mon_all")
    dmm_only = next(w for w in project.pages[0].widgets if w.id == "w_btn_dmm_only")
    assert monitor.props["telemetry_action"] == "toggle_all"
    assert dmm_only.props["telemetry_action"] == "toggle_dmm"
    # Declarative monitoring buttons own no foreground flow binding.
    assert (monitor.bind or {}).get("flow_id") in (None, "")
    assert (dmm_only.bind or {}).get("flow_id") in (None, "")
    flow_ids = {flow.id for flow in project.flows}
    assert {"flow_monitor_power_dmm", "flow_dmm_curve"} <= flow_ids
