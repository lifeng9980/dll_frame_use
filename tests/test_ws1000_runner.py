"""WS-1000 style runner window + direct hardware session tests (offscreen, no hardware)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDockWidget,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
    QWidget,
)

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ParamSpec,
    ProjectSpec,
    ResourceSpec,
    WidgetSpec,
    load_project,
    save_project,
)
from ir_test_runner.__main__ import _GUI_WINDOWS
from ir_test_runner.__main__ import main as runner_main
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession, discover_local_station
from ir_test_runner.engine import RunnerState
from ir_test_runner.ws_runner_window import WsRunnerWindow


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _node(node_id: str, module_id: str, name: str, **params) -> FlowNodeSpec:
    return FlowNodeSpec(id=node_id, module_id=module_id, name=name, params=params)


def _demo_project() -> ProjectSpec:
    """Multi-button WS-1000 style project: 4 actions, KPIs, LED, label, Plot1D, 2 pages."""
    return ProjectSpec(
        project_id="proj_ws1000_demo",
        name="WS-1000 演示工程",
        pages=[
            PageSpec(
                id="page_main",
                title="探测器控制",
                widgets=[
                    WidgetSpec(id="w_on", kind="button", title="探测器上电", x=24, y=24, w=150, h=42,
                               bind={"flow_id": "flow_det_on"}),
                    WidgetSpec(id="w_off", kind="button", title="探测器断电", x=190, y=24, w=150, h=42,
                               bind={"flow_id": "flow_det_off"}),
                    WidgetSpec(id="w_cooler", kind="button", title="制冷机上电", x=356, y=24, w=150, h=42,
                               bind={"flow_id": "flow_cooler_on"}),
                    WidgetSpec(id="w_dmm", kind="button", title="读取万用表", x=522, y=24, w=150, h=42,
                               bind={"flow_id": "flow_read_dmm"}),
                    WidgetSpec(id="w_kpi_dmm", kind="kpi", title="万用表读数", x=24, y=90, w=160, h=64,
                               bind={"source": "dmm_value"}),
                    WidgetSpec(id="w_kpi_mean", kind="kpi", title="Mean DN", x=200, y=90, w=160, h=64,
                               bind={"source": "mean_dn"}),
                    WidgetSpec(id="w_led", kind="status_led", title="探测器电源", x=376, y=90, w=150, h=42,
                               bind={"source": "det_on"}),
                    WidgetSpec(id="w_volts", kind="label", title="探测器电压", x=376, y=140, w=180, h=32,
                               bind={"source": "det_voltage"}),
                    WidgetSpec(id="w_plot", kind="plot1d", title="RAW 行均值", x=24, y=200, w=640, h=320,
                               bind={"source": "frame_curve"}),
                ],
            ),
            PageSpec(
                id="page_data",
                title="数据回放",
                widgets=[
                    WidgetSpec(id="w_plot2", kind="plot1d", title="电源电压趋势", x=24, y=24, w=480, h=280,
                               bind={"source": "det_voltage"}),
                    WidgetSpec(id="w_label_data", kind="label", title="最近批次", x=24, y=320, w=240, h=32,
                               bind={"source": "mean_dn"}),
                ],
            ),
        ],
        flows=[
            FlowSpec(
                id="flow_det_on",
                name="探测器上电",
                nodes=[
                    _node(
                        "n_on", "power.set_output", "探测器上电",
                        resource_id="res_det_pwr", enabled=True, voltage_v=5.0, current_limit_a=0.5,
                        _output_to_vars={"voltage_v": "det_voltage", "output_enabled": "det_on"},
                    )
                ],
            ),
            FlowSpec(
                id="flow_det_off",
                name="探测器断电",
                nodes=[
                    _node(
                        "n_off", "power.set_output", "探测器断电",
                        resource_id="res_det_pwr", enabled=False,
                        _output_to_vars={"output_enabled": "det_on"},
                    )
                ],
            ),
            FlowSpec(
                id="flow_cooler_on",
                name="制冷机上电",
                nodes=[
                    _node(
                        "n_cooler", "power.set_output", "制冷机上电",
                        resource_id="res_cooler", enabled=True, voltage_v=3.3, current_limit_a=0.8,
                        _output_to_vars={"voltage_v": "cooler_voltage"},
                    )
                ],
            ),
            FlowSpec(
                id="flow_read_dmm",
                name="读取万用表",
                nodes=[
                    _node("n_open", "capture.open", "打开采集", resource_id="res_cam"),
                    _node(
                        "n_acq", "capture.acquire_batch", "采集一批 RAW",
                        frames=32, discard=4,
                        _output_to_vars={"preview_curve": "frame_curve", "mean_dn": "mean_dn"},
                    ),
                    _node("n_noise", "analysis.noise3d", "Noise3D 评价"),
                    _node(
                        "n_dmm", "dmm.read", "读取万用表",
                        resource_id="res_dmm", _output_to_vars={"value": "dmm_value"},
                    ),
                    _node("n_stop", "capture.stop", "停止采集", resource_id="res_cam"),
                ],
            ),
        ],
        resources=[
            ResourceSpec(id="res_det_pwr", name="探测器电源", kind="power_supply", role="detector_power"),
            ResourceSpec(id="res_cooler", name="制冷机电源", kind="power_supply", role="cooler_power"),
            ResourceSpec(id="res_cam", name="FX3 采集卡", kind="camera", role="capture_source"),
            ResourceSpec(id="res_dmm", name="数字万用表", kind="dmm", role="dmm_main"),
        ],
        parameters=[ParamSpec(id="prm_tint", name="integration_us", type="int", default=5000, unit="us")],
    )


def _buttons(window: WsRunnerWindow) -> dict[str, QPushButton]:
    return {button.text(): button for button in window.findChildren(QPushButton)}


# --------------------------------------------------------------------------- window layout


def test_window_renders_all_pages_with_tab_bar_and_zero_designer_chrome() -> None:
    _app()
    win = WsRunnerWindow(_demo_project(), simulation=True)
    try:
        assert win.objectName() == "UcsRunnerClass"
        assert (win.width(), win.height()) == (1073, 796)
        title_bar = win.findChild(QWidget, "titleBar")
        assert title_bar is not None and title_bar.minimumHeight() == 40

        tab_bar = win.findChild(QWidget, "tabBar")
        assert tab_bar is not None
        assert win.tab_widget.pages.count() == 2
        assert win.tab_widget.tab_titles() == ["探测器控制", "数据回放"]
        assert len(win.findChildren(QWidget, "contentFrame")) == 2

        labels = _buttons(win)
        for title in ("探测器上电", "探测器断电", "制冷机上电", "读取万用表", "切换工位", "停止"):
            assert title in labels, title

        # Zero accidental Designer chrome: no step tree, no dock, no bottom log box.
        assert win.findChildren(QTreeWidget) == []
        assert win.findChildren(QDockWidget) == []
        assert win.findChildren(QPlainTextEdit) == []

        assert win.status_label.text() == "就绪"
        assert win.stop_btn.isEnabled() is False
        assert win.tab_widget.tab_buttons()[0].isChecked() is True

        # Tab buttons are mutually exclusive.
        win.tab_widget.tab_buttons()[1].click()
        assert win.tab_widget.pages.currentIndex() == 1
        assert win.tab_widget.tab_buttons()[0].isChecked() is False
    finally:
        win.close()


# --------------------------------------------------------------------------- click-to-run


def test_clicking_canvas_button_runs_flow_immediately_and_updates_live_widgets() -> None:
    _app()
    project = _demo_project()
    win = WsRunnerWindow(project, simulation=True)
    try:
        flow = next(f for f in project.flows if f.id == "flow_read_dmm")
        kpi_dmm = next(r for r in win.bound_widgets if r.spec.id == "w_kpi_dmm")
        kpi_mean = next(r for r in win.bound_widgets if r.spec.id == "w_kpi_mean")
        plot = next(r for r in win.bound_widgets if r.spec.id == "w_plot")

        assert kpi_dmm.value_label is not None and kpi_dmm.value_label.text() == "--"
        assert plot.widget.getCurve() is None

        QTest.mouseClick(_buttons(win)["读取万用表"], Qt.MouseButton.LeftButton)
        # No pre-flight step, no confirmation dialog: the flow is already running.
        assert win.is_running is True or win.last_report is not None
        assert win.status_label.text().startswith(("执行中：", "完成："))
        assert win.stop_btn.isEnabled() is (win.last_report is None)

        assert win.wait_for_idle(20000) is True
        report = win.last_report
        assert report is not None
        assert report.state == RunnerState.COMPLETED, report.error
        assert [item.module_id for item in report.trace] == [n.module_id for n in flow.nodes]
        assert all(item.status == "COMPLETED" for item in report.trace)

        # Step outputs reached the canvas KPI / plot1d through _output_to_vars.
        assert kpi_dmm.value_label is not None
        assert kpi_dmm.value_label.text() not in ("", "--")
        assert float(kpi_dmm.value_label.text()) == pytest.approx(report.vars["dmm_value"], rel=1e-6)
        assert kpi_mean.value_label is not None
        assert float(kpi_mean.value_label.text()) == pytest.approx(report.vars["mean_dn"], rel=1e-3)
        curve = plot.widget.getCurve()
        assert curve is not None
        assert len(curve.getData()[1]) == 64

        assert win.status_label.text().startswith("完成：读取万用表")
        assert win.stop_btn.isEnabled() is False
        assert win.is_running is False
    finally:
        win.close()


def test_power_and_led_flows_update_canvas_state_and_stop_after_completion() -> None:
    _app()
    project = _demo_project()
    win = WsRunnerWindow(project, simulation=True)
    try:
        led = next(r for r in win.bound_widgets if r.spec.id == "w_led")
        volts = next(r for r in win.bound_widgets if r.spec.id == "w_volts")

        _buttons(win)["探测器上电"].click()
        assert win.wait_for_idle(20000) is True
        assert win.last_report is not None and win.last_report.state == RunnerState.COMPLETED
        assert led.widget.text().endswith("是")
        assert "5" in volts.widget.text()

        _buttons(win)["探测器断电"].click()
        assert win.wait_for_idle(20000) is True
        assert win.last_report is not None and win.last_report.state == RunnerState.COMPLETED
        assert led.widget.text().endswith("否")
        assert win.stop_btn.isEnabled() is False
    finally:
        win.close()


def test_node_attribute_output_to_vars_reaches_canvas_kpi() -> None:
    _app()
    project = _demo_project()
    flow = next(f for f in project.flows if f.id == "flow_read_dmm")
    dmm_node = next(n for n in flow.nodes if n.module_id == "dmm.read")
    # Attribute style mapping (not a JSON param), honoured by the window on completion.
    dmm_node.output_to_vars = {"value": "dmm_attr_value"}
    project.pages[0].widgets.append(
        WidgetSpec(
            id="w_kpi_attr", kind="kpi", title="万用表(属性绑定)",
            x=24, y=540, w=200, h=64, bind={"source": "dmm_attr_value"},
        )
    )
    win = WsRunnerWindow(project, simulation=True)
    try:
        record = next(r for r in win.bound_widgets if r.spec.id == "w_kpi_attr")
        assert record.value_label is not None and record.value_label.text() == "--"
        win.run_flow("flow_read_dmm")
        assert win.wait_for_idle(20000) is True
        assert win.last_report is not None and win.last_report.state == RunnerState.COMPLETED
        assert record.value_label is not None
        assert float(record.value_label.text()) == pytest.approx(win.last_report.vars["value"], rel=1e-6)
        assert win.session.runtime_vars["dmm_attr_value"] == pytest.approx(win.last_report.vars["value"])
    finally:
        win.close()


# --------------------------------------------------------------------------- direct hardware


def test_direct_session_keeps_panel_setpoint_and_publishes_output_vars() -> None:
    session = DirectHardwareSession(None)
    handlers = session.handlers()
    ctx = RunContext()

    first = handlers["power.set_output"](
        ctx,
        {
            "resource_id": "res_det_pwr",
            "enabled": True,
            "voltage_v": 5.0,
            "current_limit_a": 0.5,
            "_output_to_vars": {"voltage_v": "det_voltage", "output_enabled": "det_on"},
        },
    )
    assert first["output_enabled"] is True
    assert first["voltage_v"] == pytest.approx(5.0)
    assert ctx.vars["det_voltage"] == pytest.approx(5.0)
    assert session.runtime_vars["det_on"] is True

    # voltage_v None must keep the panel setpoint instead of refusing to run.
    second = handlers["power.set_output"](ctx, {"enabled": True, "voltage_v": None})
    assert second["setpoint_v"] == pytest.approx(5.0)
    assert second["voltage_v"] == pytest.approx(5.0)

    read = handlers["power.read"](ctx, {})
    assert read["output_enabled"] is True
    assert read["voltage_v"] == pytest.approx(5.0)

    off = handlers["power.set_output"](ctx, {"enabled": False})
    assert off["output_enabled"] is False
    assert off["voltage_v"] == 0.0
    assert off["setpoint_v"] == pytest.approx(5.0)

    # No unrelated flow-rule gate: callback/params noise must not block execution.
    noisy = handlers["power.set_output"](
        ctx, {"enabled": True, "voltage_v": 12.0, "current_limit_a": 2.0, "unrelated": {"rule": "x"}}
    )
    assert noisy["output_enabled"] is True


def test_direct_session_simulation_nodes_use_numpy_stats() -> None:
    session = DirectHardwareSession(None)
    handlers = session.handlers()
    ctx = RunContext()

    opened = handlers["capture.open"](ctx, {"resource_id": "res_cam"})
    assert opened["opened"] is True
    batch = handlers["capture.acquire_batch"](ctx, {"frames": 8, "discard": 2})
    assert batch["shape"] == [8, 48, 64]
    assert len(batch["preview_curve"]) == 64

    noise = handlers["analysis.noise3d"](ctx, {"batch_ref": batch["batch_ref"]})
    assert noise["batch_ref"] == batch["batch_ref"]
    assert noise["frames"] == 8
    assert 0.0 < noise["noise3d_total"] < 100.0

    stopped = handlers["capture.stop"](ctx, {})
    assert stopped["stopped"] is True

    blackbody = handlers["blackbody.wait_stable"](ctx, {"target_c": 35.0})
    assert blackbody["stable"] is True and blackbody["actual_c"] == pytest.approx(35.0)

    dmm = handlers["dmm.read"](ctx, {"mode": "dcv"})
    assert dmm["valid"] is True and dmm["unit"] == "V"

    detector = handlers["detector.init"](ctx, {"integration_us": 8000, "frame_hz": 60})
    assert detector["ack_ok"] is True
    assert detector["integration_us"] == 8000

    countdown = handlers["flow.countdown"](ctx, {"duration_ms": 1})
    assert countdown["waited_ms"] == 1


def test_station_discovery_walks_up_three_parents_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    nested = root / "a" / "b" / "c"
    nested.mkdir(parents=True)
    station = root / "station.local.json"
    station.write_text(
        json.dumps(
            {
                "station_id": "local-demo",
                "sdk_prefix": "IR_station.dll",
                "devices": {"it6332a_main": {"kind": "power_supply"}},
                "power": {"device": "it6332a", "channel": 1, "voltage_v": 5.0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "not-a-station.json").write_text("{}", encoding="utf-8")

    monkeypatch.chdir(nested)
    assert discover_local_station() == station.resolve()

    deeper = nested / "d" / "e"
    deeper.mkdir(parents=True)
    monkeypatch.chdir(deeper)  # 5 levels below root: outside the 3-parent window
    assert discover_local_station() is None


def test_missing_sdk_station_refuses_simulation_fallback_with_chinese_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    station = tmp_path / "station.local.json"
    station.write_text(
        json.dumps(
            {
                "station_id": "hw-demo",
                "sdk_prefix": "IR_station.dll",
                "power": {"device": "it6332a", "channel": 1, "voltage_v": 5.0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    session = DirectHardwareSession(station)
    assert session.mode == "hardware"

    # Real mode must refuse instead of silently simulating a missing driver.
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        session.handlers()["power.set_output"](RunContext(), {"enabled": True, "voltage_v": 5.0})
    assert session.mode == "hardware"
    assert "真实模式禁止仿真降级" in session.load_error

    # An invalid station document is not a real run: an explicit station path aborts,
    # while an explicit simulation request keeps the diagnostic simulation path.
    bad = tmp_path / "broken.local.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        DirectHardwareSession(bad)
    fallback = DirectHardwareSession(bad, simulation=True)
    assert fallback.is_simulation
    assert "broken.local.json" in fallback.load_error


# --------------------------------------------------------------------------- CLI entry points


def test_module_smoke_exits_zero() -> None:
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "src")
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    result = subprocess.run(
        [sys.executable, "-m", "ir_test_runner", "--smoke"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_gui_entrypoint_loads_project_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _demo_project()
    save_project(project, tmp_path)
    _app()
    monkeypatch.setattr(QApplication, "exec", lambda self: 0)
    _GUI_WINDOWS.clear()
    try:
        assert runner_main(["--gui", str(tmp_path)]) == 0
        assert len(_GUI_WINDOWS) == 1
        window = _GUI_WINDOWS[-1]
        assert isinstance(window, WsRunnerWindow)
        assert window.project.name == project.name
        assert window.tab_widget.pages.count() == 2
        assert load_project(tmp_path).name == project.name
    finally:
        for window in list(_GUI_WINDOWS):
            window.close()
        _GUI_WINDOWS.clear()
