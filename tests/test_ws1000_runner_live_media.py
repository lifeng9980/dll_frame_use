"""Live FX3 frames, DMM curve streaming and modern-widget canvas tests (offscreen)."""
from __future__ import annotations

import os
from pathlib import Path
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication, QPushButton

from ir_test_designer.core.project import load_project
from ir_test_designer.gui.widget_factory import ModernStatusLed, ModernToggleSwitch
from ir_test_runner.engine import RunnerState
from ir_test_runner.ws_runner_window import WsRunnerWindow


EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "ws1000-real-bench"

BUTTON_TITLES = (
    "探测器上电",
    "探测器断电",
    "制冷机上电",
    "制冷机断电",
    "探测器初始化",
    "开始实时看图",
    "停止看图",
    "采集 FPA 二极管电压曲线",
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _example_window() -> WsRunnerWindow:
    return WsRunnerWindow(load_project(EXAMPLE_DIR), simulation=True)


def _buttons(window: WsRunnerWindow) -> dict[str, QPushButton]:
    return {button.text(): button for button in window.findChildren(QPushButton)}


def _record(window: WsRunnerWindow, kind: str):
    return next(record for record in window.bound_widgets if record.spec.kind == kind)


def test_real_bench_project_is_portable_and_renders_clean_canvas() -> None:
    _app()
    raw = (EXAMPLE_DIR / "project.json").read_text(encoding="utf-8")
    assert not re.search(r"[A-Za-z]:[\\/]", raw), "工程不得包含本机绝对路径"
    for token in ("ASRL", "TCPIP", "USB::", "GPIB", "visa_resource", "VISA"):
        assert token not in raw, token
    assert not re.search(r"\bCOM\d+\b", raw), "工程不得包含串口号"

    window = _example_window()
    try:
        assert window.project.name == "WS-1000 实机联调台"
        assert window.tab_widget.tab_titles() == ["实机联调操作台"]

        buttons = _buttons(window)
        for title in BUTTON_TITLES:
            assert title in buttons, title
        assert buttons["探测器上电"].text() == "探测器上电"

        led = _record(window, "status_led")
        assert isinstance(led.widget, ModernStatusLed)
        assert led.widget.window() is window

        switch = _record(window, "switch")
        assert isinstance(switch.widget, ModernToggleSwitch)
        assert switch.spec.props["on_flow_id"] == "flow_live_view_start"
        assert switch.spec.props["off_flow_id"] == "flow_live_view_stop"

        kpi = _record(window, "kpi")
        assert kpi.value_label is not None
        assert kpi.spec.title == "FPA 二极管电压 (Diode)"
        assert kpi.spec.props.get("unit") == "V"

        plot2d = _record(window, "plot2d")
        assert hasattr(plot2d.widget, "addImage")
        assert (plot2d.spec.w, plot2d.spec.h) == (560, 440)

        plot1d = _record(window, "plot1d")
        assert hasattr(plot1d.widget, "addCurve")
        assert (plot1d.spec.w, plot1d.spec.h) == (440, 320)
    finally:
        window.close()


def test_live_fx3_uint16_frame_is_inverted_and_painted_into_plot2d() -> None:
    _app()
    window = _example_window()
    try:
        plot2d = _record(window, "plot2d")
        raw_frame = np.full((512, 640), 1000, dtype=np.uint16)
        window.session.pop_latest_frame = lambda: raw_frame  # type: ignore[attr-defined]

        # Tick the existing 40 ms UI timer exactly like the running window does.
        window._poll_timer.timeout.emit()

        image = plot2d.widget.getImage()
        assert image is not None
        assert image.getLegend() == "live"
        painted = image.getData()
        assert painted.shape == (512, 640)
        assert int(painted[0, 0]) == 65535 - 1000
        assert int(painted[-1, -1]) == 65535 - 1000
        assert window.session.runtime_vars["live_mean_dn"] == 65535 - 1000
        assert window.session.runtime_vars["live_p05_dn"] == 65535 - 1000
        assert window.session.runtime_vars["live_p95_dn"] == 65535 - 1000
        # Raw frame handed in by the session stays untouched.
        assert int(raw_frame[0, 0]) == 1000
        assert "实时图像 640×512" in window.status_label.text()
        assert "第 1 帧" in window.status_label.text()

        second_frame = np.full((512, 640), 2000, dtype=np.uint16)
        window.session.pop_latest_frame = lambda: second_frame  # type: ignore[attr-defined]
        window._poll_timer.timeout.emit()
        updated = plot2d.widget.getImage().getData()
        assert int(updated[0, 0]) == 65535 - 2000
        assert window.session.runtime_vars["live_mean_dn"] == 65535 - 2000
        assert window._live_frame_count == 2
    finally:
        window.close()


def test_looped_dmm_read_streams_points_into_plot1d_and_updates_kpi() -> None:
    _app()
    window = _example_window()
    try:
        samples = [round(1.0 + 0.05 * index, 3) for index in range(20)]
        cursor = {"index": 0}

        def fake_dmm_read(ctx, params):  # noqa: ANN001 - mimics a node handler
            index = min(cursor["index"], len(samples) - 1)
            cursor["index"] += 1
            value = samples[index]
            return {
                "value": value,
                "voltage_v": value,
                "mode": "dcv",
                "unit": "V",
                "valid": True,
            }

        for flow in window.project.flows:
            if flow.id == "flow_dmm_voltage_curve":
                flow.nodes[0].params["count"] = 15
                flow.nodes[0].children[1].params["duration_ms"] = 45

        window.session.dmm_read = fake_dmm_read  # type: ignore[method-assign]
        plot1d = _record(window, "plot1d")
        kpi = _record(window, "kpi")

        window.run_flow("flow_dmm_voltage_curve")
        assert window.wait_for_idle(15000) is True
        report = window.last_report
        assert report is not None
        assert report.state == RunnerState.COMPLETED, report.error

        # Repeated dmm.read samples inside the loop arrive through runtime_vars.
        assert len(plot1d.history) >= 10
        curve = plot1d.widget.getCurve()
        assert curve is not None
        assert len(curve.getData()[1]) == len(plot1d.history)
        assert max(plot1d.history) > min(plot1d.history)

        assert kpi.value_label is not None
        assert kpi.value_label.text().endswith(" V")
        assert float(kpi.value_label.text().split()[0]) == pytest.approx(
            report.vars["dmm_voltage"], rel=1e-6
        )
    finally:
        window.close()


def test_switch_runs_on_and_off_flows_and_led_reflects_power_state() -> None:
    _app()
    window = _example_window()
    try:
        switch = _record(window, "switch")
        led = _record(window, "status_led")

        switch.widget.click()
        assert window.wait_for_idle(20000) is True
        assert window.last_report is not None
        assert window.last_report.flow_id == "flow_live_view_start"
        assert window.session.runtime_vars["live_view_on"] is True
        assert switch.widget.isChecked() is True

        _buttons(window)["探测器上电"].click()
        assert window.wait_for_idle(20000) is True
        assert window.last_report.flow_id == "flow_detector_power_on"
        assert led.widget.text().endswith("是")
        assert led.widget.state().name() == "#10b981"

        switch.widget.click()
        assert window.wait_for_idle(20000) is True
        assert window.last_report.flow_id == "flow_live_view_stop"
        assert window.session.runtime_vars["live_view_on"] is False
    finally:
        window.close()


def test_close_event_stops_timer_and_closes_session() -> None:
    _app()
    window = _example_window()
    closed: list[bool] = []
    window.session.close = lambda: closed.append(True)  # type: ignore[method-assign]
    window.close()
    assert closed == [True]
    assert window._poll_timer.isActive() is False


def test_urgent_power_off_preempts_long_dmm_loop() -> None:
    _app()
    window = _example_window()
    try:
        # Turn detector power on first.
        _buttons(window)["探测器上电"].click()
        assert window.wait_for_idle(10000) is True
        assert window.session.runtime_vars["detector_on"] is True

        # Start the 600-point DMM loop, then immediately click 探测器断电.
        _buttons(window)["采集 FPA 二极管电压曲线"].click()
        app = _app()
        for _ in range(15):
            app.processEvents()
            if window.is_running:
                break
        assert window.is_running is True

        _buttons(window)["探测器断电"].click()
        assert window.wait_for_idle(10000) is True
        assert window.last_report is not None
        assert window.last_report.flow_id == "flow_detector_power_off"
        assert window.last_report.state == RunnerState.COMPLETED
        assert window.session.runtime_vars["detector_on"] is False
    finally:
        window.close()


def test_live_frame_shows_fps_and_preserves_error_banner() -> None:
    _app()
    window = _example_window()
    try:
        frame = np.full((512, 640), 1200, dtype=np.uint16)
        window.session.pop_latest_frame = lambda: frame  # type: ignore[attr-defined]

        window._poll_timer.timeout.emit()
        window._poll_timer.timeout.emit()
        assert "FPS" in window.status_label.text()
        assert "实时图像 640×512" in window.status_label.text()

        # Error banner must stay visible instead of being overwritten on the next 40 ms frame tick.
        window._set_status("失败：模拟电源错误", error=True)
        window._poll_timer.timeout.emit()
        assert "失败：模拟电源错误" in window.status_label.text()
    finally:
        window.close()


def test_plot1d_diode_curve_records_exact_points_and_centers_y_axis() -> None:
    _app()
    window = _example_window()
    try:
        samples = [0.9621 + 0.0001 * i for i in range(10)]
        cursor = {"i": 0}

        def fake_diode(ctx, params):  # noqa: ANN001
            idx = min(cursor["i"], len(samples) - 1)
            cursor["i"] += 1
            val = samples[idx]
            return {"value": val, "voltage_v": val, "mode": "diode", "unit": "V", "valid": True}

        for flow in window.project.flows:
            if flow.id == "flow_dmm_voltage_curve":
                flow.nodes[0].params["count"] = 10
                flow.nodes[0].children[1].params["duration_ms"] = 20

        window.session.dmm_read = fake_diode  # type: ignore[method-assign]
        plot1d = _record(window, "plot1d")

        window.run_flow("flow_dmm_voltage_curve")
        assert window.wait_for_idle(15000) is True
        assert window.last_report is not None
        assert window.last_report.state == RunnerState.COMPLETED
        assert len(plot1d.history) == 10

        y_min, y_max = plot1d.widget.getYAxis().getLimits()
        assert y_min < 0.9621
        assert y_max > 0.9630
        assert (y_max - y_min) < 0.05
    finally:
        window.close()
