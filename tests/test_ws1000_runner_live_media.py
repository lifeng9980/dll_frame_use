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


# --------------------------------------------------------------------------- PR2 live feedback
V2_EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "ws1000-fpa-production-v2"


def _v2_window() -> WsRunnerWindow:
    return WsRunnerWindow(load_project(V2_EXAMPLE_DIR), simulation=True)


def _by_id(window: WsRunnerWindow, widget_id: str):
    return next(record for record in window.bound_widgets if record.spec.id == widget_id)


def _kpi_text(window: WsRunnerWindow, widget_id: str) -> str:
    record = _by_id(window, widget_id)
    assert record.value_label is not None
    return record.value_label.text()


def test_bench_current_auto_poll_and_silx_scan_guard(monkeypatch):
    import threading
    from ir_test_runner.telemetry_monitor import StationTelemetryMonitor

    app = _app()
    path = EXAMPLE_DIR.parent / "ws1000-fpa-bench"
    window = WsRunnerWindow(load_project(path), simulation=True, project_dir=path)
    calls = []
    replies = {"res_cooler_power": 0.276, "res_detector_power": 0.241}

    def read(params):
        key = params["resource_id"]
        calls.append(key)
        return {"source": "driver" if key in replies else "cache",
                "current_a": replies.get(key, 0), "output_enabled": True, "voltage_v": 12}

    try:
        with monkeypatch.context() as patch:
            patch.delenv("QT_QPA_PLATFORM", raising=False)
            patch.setattr(window.session, "mode", "hardware")
            patch.setattr(window.session, "power_status", read)
            patch.setattr(window.session, "power_read", lambda *a: pytest.fail("legacy read"))
            patch.setattr(StationTelemetryMonitor, "_power_loop", lambda *a: None)
            window._sync_initial_hardware_state()
            monitor = window._telemetry_monitors["power"]

            def tick():
                monitor._deliver_power(monitor._poll_channels_once(threading.Event()))
                app.processEvents()

            tick()
            assert calls == list(replies)
            window._apply_values({"cooler_current_a": 0})
            assert _kpi_text(window, "w_cool") == "0.276 A"
            assert "制冷机 0.276 A" in window.power_strip.text()
            del replies["res_cooler_power"]
            tick()
            assert _kpi_text(window, "w_cool") == "--"
            assert _kpi_text(window, "w_det") == "0.241 A"
            assert "制冷机 --" in window.power_strip.text()
            assert "探测器 0.241 A" in window.power_strip.text()
            window._current_timeout.timeout.emit()
            assert _kpi_text(window, "w_det") == "--"
            window._stop_telemetry()
        plots = [r.widget for r in window.bound_widgets if r.spec.kind in ("plot1d", "plot2d")]
        assert len(plots) == 3
        panel = window.flow_panel
        assert set(panel.entries) == {"flow_ready_init_preview", "flow_apply", "flow_scan"}
        window.flow_panel_button.click()
        scan, steps = panel.entries["flow_scan"]
        panel.tree.setCurrentItem(scan.child(0))
        panel.open_page.click()
        assert window.tab_widget.current_index() == 1
        assert window.last_report is None
        window.run_flow("flow_scan")
        assert not panel.open_page.isEnabled()
        for plot in plots:
            assert not plot._silx_btn.isEnabled()
            plot._silx_btn.click()
        assert window.wait_for_idle()
        assert panel.open_page.isEnabled()
        assert scan.text(1) == {"COMPLETED": "已完成", "FAILED": "失败"}[window.last_report.state.value]
        assert any(item.text(1) != "—" for item in steps.values())
        assert all(plot._silx_btn.isEnabled() for plot in plots)
    finally:
        window.close()


def test_live_kpi_follows_new_frame_after_apply_gpol_and_keeps_report_snapshot() -> None:
    """Real button: mean 1234 -> 下发 GPOL -> new frame 4321 must update the visible KPI."""
    _app()
    window = _v2_window()
    try:
        holder = {"frame": np.full((256, 320), 1234, dtype=np.uint16)}
        window.session.pop_latest_display_frame = lambda: holder["frame"]  # type: ignore[method-assign]
        window.session.runtime_vars["live_view_on"] = True

        window._poll_timer.timeout.emit()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "1234 DN"

        apply_btn = _by_id(window, "w_v2_btn_apply_gpol").widget
        apply_btn.click()
        assert window.wait_for_idle(15000) is True
        assert window.last_report is not None
        assert window.last_report.state == RunnerState.COMPLETED, window.last_report.error
        assert _kpi_text(window, "w_v2_kpi_live_gpol_scan") == "2.75 V"

        # Confirmed GPOL is a finished-flow report snapshot; live mean belongs to the stream.
        holder["frame"] = np.full((256, 320), 4321, dtype=np.uint16)
        window._poll_timer.timeout.emit()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "4321 DN"
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(4321.0)
        assert window.session.runtime_vars["live_delta_dn"] == pytest.approx(3087.0)
        holder["frame"] = np.full((256, 320), 4322, dtype=np.uint16)
        window._poll_timer.timeout.emit()
        assert window.session.runtime_vars["live_delta_dn"] == pytest.approx(3088.0)
        assert _kpi_text(window, "w_v2_kpi_live_gpol_scan") == "2.75 V"
        assert window.session.runtime_vars["live_stream_status"] == "稳定"
        assert window.session.runtime_vars["live_stat_scope"].startswith("抽样")
    finally:
        window.close()


def test_live_kpi_follows_new_frame_after_integration_button_and_pause() -> None:
    _app()
    window = _v2_window()
    try:
        holder = {"frame": np.full((64, 80), 1500, dtype=np.uint16)}
        window.session.pop_latest_display_frame = lambda: holder["frame"]  # type: ignore[method-assign]
        window.session.runtime_vars["live_view_on"] = True
        window._poll_timer.timeout.emit()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "1500 DN"

        timing_btn = _by_id(window, "w_v2_btn_apply_timing").widget
        timing_btn.click()
        assert window.wait_for_idle(15000) is True
        assert window.last_report is not None
        assert window.last_report.state == RunnerState.COMPLETED, window.last_report.error
        assert _kpi_text(window, "w_v2_kpi_live_tint_scan") == "5000 us"

        holder["frame"] = np.full((64, 80), 2600, dtype=np.uint16)
        window._poll_timer.timeout.emit()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "2600 DN"
        assert _kpi_text(window, "w_v2_kpi_live_tint_scan") == "5000 us"

        # Pause action is represented by a live RunContext; polling must keep live KPIs fresh.
        from ir_test_runner.context import RunContext

        window._ctx = RunContext(initial_vars={})
        window._running = True
        window._ctx.request_pause("test")
        holder["frame"] = np.full((64, 80), 3100, dtype=np.uint16)
        window._poll_live_values()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "3100 DN"
    finally:
        window.close()


def test_live_freshness_rejects_late_and_stale_frames_and_marks_stabilizing() -> None:
    import time

    _app()
    window = _v2_window()
    try:
        import ir_test_runner.ws_runner_window as runner_window

        holder: dict[str, object] = {}
        window.session.pop_latest_display_frame = lambda: holder.get("frame")  # type: ignore[method-assign]
        window.session.runtime_vars["live_view_on"] = True

        now = time.monotonic()
        holder["frame"] = {
            "frame": np.full((64, 80), 1234, dtype=np.uint16),
            "frame_no": 1,
            "timestamp": now,
            "stream_generation": window._live_stream_generation,
        }
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(1234.0)
        assert window.session.runtime_vars["live_stream_status"] == "稳定"

        apply_btn = _by_id(window, "w_v2_btn_apply_gpol").widget
        apply_btn.click()
        assert window.wait_for_idle(15000) is True
        assert window.session.runtime_vars["live_stream_status"] == "待稳定"

        # A buffered frame captured before the command confirmation is not proof of the new config.
        late_ts = min(now, (window._live_command_confirmed_at or now) - 0.05)
        holder["frame"] = {
            "frame": np.full((64, 80), 999, dtype=np.uint16),
            "frame_no": 2,
            "timestamp": late_ts,
            "stream_generation": window._live_stream_generation,
        }
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(1234.0)
        assert window.session.runtime_vars["live_stream_status"] == "待稳定"

        # Fresh post-confirmation frame updates metrics and clears stabilizing.
        holder["frame"] = {
            "frame": np.full((64, 80), 4321, dtype=np.uint16),
            "frame_no": 3,
            "timestamp": time.monotonic(),
            "stream_generation": window._live_stream_generation,
        }
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(4321.0)
        assert window.session.runtime_vars["live_stream_status"] == "稳定"

        # A frame tagged for an older stream generation (old session/station) is ignored.
        holder["frame"] = {
            "frame": np.full((64, 80), 888, dtype=np.uint16),
            "frame_no": 9,
            "timestamp": time.monotonic(),
            "stream_generation": window._live_stream_generation - 1,
        }
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(4321.0)

        # Duplicate frame number and stale latency are ignored; old value stays visible.
        holder["frame"] = {
            "frame": np.full((64, 80), 555, dtype=np.uint16),
            "frame_no": 3,
            "timestamp": time.monotonic(),
            "stream_generation": window._live_stream_generation,
        }
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(4321.0)

        holder["frame"] = {
            "frame": np.full((64, 80), 777, dtype=np.uint16),
            "frame_no": 4,
            "timestamp": time.monotonic() - runner_window.LIVE_FRAME_MAX_AGE_S * 2.0,
            "stream_generation": window._live_stream_generation,
        }
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(4321.0)
    finally:
        window.close()


def test_live_unproven_drain_stays_stabilizing_without_updating_metrics() -> None:
    _app()
    window = _v2_window()
    try:
        calls = {"n": 0}

        class _FlakyDrainCapture:
            def pop_latest_display_frame(self):
                calls["n"] += 1
                if calls["n"] == 1:
                    return np.full((64, 80), 1234, dtype=np.uint16)
                if calls["n"] == 2:  # confirmation drain fails: ownership not proven
                    raise RuntimeError("drain failed")
                return np.full((64, 80), 4321, dtype=np.uint16)

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

        window.session._fx3 = _FlakyDrainCapture()
        window.session.runtime_vars["live_view_on"] = True
        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(1234.0)

        apply_btn = _by_id(window, "w_v2_btn_apply_gpol").widget
        apply_btn.click()
        assert window.wait_for_idle(15000) is True
        assert window.session.runtime_vars["live_stream_status"] == "待稳定"

        window._poll_live_frame()
        assert window.session.runtime_vars["live_mean_dn"] == pytest.approx(1234.0)
        assert window.session.runtime_vars["live_stream_status"] == "待稳定"
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "1234 DN"
    finally:
        window.close()


def test_live_nak_preserves_last_successful_confirmed_value_and_retry_recovers() -> None:
    _app()
    window = _v2_window()
    try:
        holder = {"frame": np.full((64, 80), 2000, dtype=np.uint16)}
        window.session.pop_latest_display_frame = lambda: holder["frame"]  # type: ignore[method-assign]
        window.session.runtime_vars["live_view_on"] = True
        window._poll_live_frame()

        # First successful command records the confirmed value.
        apply_btn = _by_id(window, "w_v2_btn_apply_gpol").widget
        apply_btn.click()
        assert window.wait_for_idle(15000) is True
        assert _kpi_text(window, "w_v2_kpi_live_gpol_scan") == "2.75 V"

        original_handlers = window.session.handlers
        failing = original_handlers()
        failing["detector.set_gpol"] = lambda ctx, params: {
            "ack_ok": False,
            "mode": "sim",
            "voltage_v": 3.3,
        }
        window.session.handlers = lambda: failing  # type: ignore[method-assign]
        apply_btn.click()
        assert window.wait_for_idle(15000) is True
        # NAK must not replace the last successful confirmed value with the requested 3.3 V.
        assert _kpi_text(window, "w_v2_kpi_live_gpol_scan") == "2.75 V"
        assert "NAK" in window.session.runtime_vars["live_stream_status"] or "未确认" in window.session.runtime_vars["live_stream_status"]
        assert window.session.runtime_vars["gpol_applied_v"] == pytest.approx(2.75)

        # Retry with a successful handler recovers and updates both confirmed and live fields.
        window.session.handlers = original_handlers  # type: ignore[method-assign]
        param = next(p for p in window.project.parameters if p.name == "cmax_gpol_v")
        param.default = 2.8
        holder["frame"] = np.full((64, 80), 2800, dtype=np.uint16)
        apply_btn.click()
        assert window.wait_for_idle(15000) is True
        assert _kpi_text(window, "w_v2_kpi_live_gpol_scan") == "2.8 V"
        window._poll_timer.timeout.emit()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "2800 DN"
        assert window.session.runtime_vars["live_stream_status"] == "稳定"
    finally:
        window.close()


def test_live_stop_stream_clears_image_and_metrics_and_blocks_late_frame() -> None:
    _app()
    window = _v2_window()
    try:
        holder = {"frame": np.full((64, 80), 1700, dtype=np.uint16)}
        window.session.pop_latest_display_frame = lambda: holder["frame"]  # type: ignore[method-assign]
        window.session.runtime_vars["live_view_on"] = True
        window._poll_live_frame()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "1700 DN"
        plot = _by_id(window, "w_v2_plot_live_fx3_scan")
        assert plot.widget.getImage() is not None

        stop_btn = _by_id(window, "w_v2_btn_live_stop_scan").widget
        stop_btn.click()
        assert window.wait_for_idle(15000) is True
        assert window.last_report is not None
        assert window.last_report.state == RunnerState.COMPLETED, window.last_report.error
        assert plot.widget.getImage() is None
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "--"
        assert "停止" in window.session.runtime_vars["live_stream_status"]

        # A late frame still sitting in the old stream must not repaint or overwrite KPIs.
        window._poll_live_frame()
        assert plot.widget.getImage() is None
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "--"
    finally:
        window.close()


def test_live_canvas_fixed_lut_delta_and_sampled_vs_full_statistics_scope() -> None:
    from ir_test_designer.gui.live_image_canvas import LiveImageCanvas

    app = _app()
    canvas = LiveImageCanvas()
    try:
        canvas.resize(320, 240)
        canvas.show()
        app.processEvents()
        canvas.set_fixed_levels(0.0, 65535.0)
        canvas.set_simulation_mode(True)

        frame_a = np.full((64, 80), 1000, dtype=np.uint16)
        canvas.submit_raw_frame(frame_a, invert_uint16=True, frame_seq=1)
        canvas.repaint()
        app.processEvents()
        stats_a = canvas.getStats()
        assert canvas.getLevels() == (0.0, 65535.0)
        assert stats_a["sample_scope"].startswith("抽样")
        assert stats_a["sample_pixels"] < stats_a["total_pixels"]
        assert stats_a["mean_dn"] == pytest.approx(65535.0 - 1000.0)
        gray_a = int(canvas.grab().toImage().pixelColor(80, 80).red())

        frame_b = np.full((64, 80), 2000, dtype=np.uint16)
        canvas.submit_raw_frame(frame_b, invert_uint16=True, frame_seq=2)
        canvas.repaint()
        app.processEvents()
        stats_b = canvas.getStats()
        assert canvas.getLevels() == (0.0, 65535.0), "fixed range must not auto-rescale"
        assert stats_b["delta_dn"] == pytest.approx(-1000.0)
        assert stats_b["mean_dn"] == pytest.approx(65535.0 - 2000.0)
        gray_b = int(canvas.grab().toImage().pixelColor(80, 80).red())
        assert gray_a > gray_b, "inverted fixed LUT: smaller raw value is brighter"

        canvas.set_statistics_mode("full")
        canvas.submit_raw_frame(frame_b, invert_uint16=True, frame_seq=3)
        canvas.repaint()
        app.processEvents()
        stats_full = canvas.getStats()
        assert stats_full["sample_scope"].startswith("全阵列")
        assert stats_full["sample_pixels"] == stats_full["total_pixels"] == 64 * 80
        assert stats_full["mean_dn"] == pytest.approx(65535.0 - 2000.0)
        assert canvas.is_simulation_mode() is True
        assert "仿真无响应模型" in canvas.getSimulationNote()
    finally:
        canvas.close()


def test_live_canvas_preview_keeps_only_latest_frame_and_rejects_stale_sequence() -> None:
    from ir_test_designer.gui.live_image_canvas import LiveImageCanvas

    app = _app()
    canvas = LiveImageCanvas()
    try:
        canvas.resize(320, 240)
        canvas.show()
        app.processEvents()
        canvas.set_statistics_mode("full")
        canvas.set_stream_generation(3)
        first = np.full((32, 40), 1000, dtype=np.uint16)
        latest = np.full((32, 40), 2000, dtype=np.uint16)
        canvas.submit_raw_frame(first, invert_uint16=False, frame_seq=1, stream_generation=3)
        canvas.submit_raw_frame(latest, invert_uint16=False, frame_seq=2, stream_generation=3)
        canvas.repaint()
        app.processEvents()
        stats = canvas.getStats()
        assert stats["frame_seq"] == 2
        assert stats["frame_no"] == 1, "only one painted frame after coalescing the pending slot"
        assert stats["mean_dn"] == pytest.approx(2000.0)
        assert canvas.getPreviewDroppedFrames() == 1

        stale = np.full((32, 40), 900, dtype=np.uint16)
        canvas.submit_raw_frame(stale, invert_uint16=False, frame_seq=1, stream_generation=3)
        canvas.repaint()
        app.processEvents()
        assert canvas.getStats()["mean_dn"] == pytest.approx(2000.0)

        # Switching replay material (new stream generation) drops the previous material's frame.
        canvas.submit_raw_frame(stale, invert_uint16=False, frame_seq=1, stream_generation=4)
        canvas.repaint()
        app.processEvents()
        switched = canvas.getStats()
        assert switched["stream_generation"] == 4
        assert switched["mean_dn"] == pytest.approx(900.0)
        assert switched["delta_dn"] is None
    finally:
        canvas.close()


def test_live_disconnect_watchdog_marks_no_signal_and_recovers_on_new_frame() -> None:
    import time

    _app()
    window = _v2_window()
    try:
        holder = {"frame": np.full((64, 80), 2000, dtype=np.uint16)}
        window.session.pop_latest_display_frame = lambda: holder["frame"]  # type: ignore[method-assign]
        window.session.runtime_vars["live_view_on"] = True
        window.session.runtime_vars["detector_on"] = False
        window._poll_live_frame()
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "2000 DN"
        assert window.session.runtime_vars["live_stream_status"] == "稳定"

        # No new frame for longer than the watchdog window: mark disconnect clearly.
        holder["frame"] = None
        window.presenter._last_frame_at = time.monotonic() - 5.0
        window._poll_live_values()
        assert window.session.runtime_vars["live_stream_status"] == "断流（无新帧）"
        assert "断流" in window.status_label.text()
        assert any(token in window.status_label.text() for token in ("无信号", "未上电"))
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "2000 DN"

        # New frame after reconnect clears the disconnect state and updates the visible KPI.
        window.session.runtime_vars["detector_on"] = True
        holder["frame"] = np.full((64, 80), 2500, dtype=np.uint16)
        window._poll_live_values()
        assert window.session.runtime_vars["live_stream_status"] == "稳定"
        assert _kpi_text(window, "w_v2_kpi_live_mean_scan") == "2500 DN"
    finally:
        window.close()


def test_scan_workspace_fits_standard_width_and_locks_levels():
    app = _app()
    window = _v2_window()
    try:
        window.show()
        window.tab_widget.tab_buttons()[1].click()
        window.resize(1073, 796)
        app.processEvents()
        assert window.tab_widget.pages.currentWidget().horizontalScrollBar().maximum() == 0
        canvas = _by_id(window, "w_v2_plot_live_fx3_scan").widget
        frame = np.arange(256 * 320, dtype=np.uint16).reshape(256, 320)
        window.session.pop_latest_display_frame = lambda: frame
        window.session.runtime_vars["live_view_on"] = True
        window._poll_timer.timeout.emit()
        canvas.repaint()
        app.processEvents()
        stats = canvas.getStats()
        assert stats["mean_dn"] == window.session.runtime_vars["live_mean_dn"]
        assert stats["sample_scope"] == window.session.runtime_vars["live_stat_scope"]
        canvas._lock_btn.click()
        levels = canvas.getLevels()
        canvas.addImage(np.full((32, 32), 1234, dtype=np.uint16))
        assert canvas.getLevels() == levels
        canvas._autoscale_btn.click()
        assert not canvas._lock_btn.isChecked()
    finally:
        window.close()
