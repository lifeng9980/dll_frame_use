"""Focused regressions for the WS-1000 simplification & dual-bill alignment pass."""
from __future__ import annotations

import importlib.util
import json
import os
import struct
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ParamSpec,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
)
from ir_test_runner import drift_metrics, drift_report
from ir_test_runner.drift_service import DriftPlan, DriftService, DriftWorkPoint
from ir_test_runner.station_config_dialog import (
    StationConfigDialog,
    validate_station_readiness,
)
from ir_test_runner.ws_runner_window import RUN_CONTROL_ACTIONS, WsRunnerWindow


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


# ------------------------------------------------------------ StationConfigDialog
def test_station_dialog_structured_power_sync_preserves_extras(tmp_path: Path) -> None:
    _app()
    fake = {
        "com_ports": ["COM9"],
        "visa_resources": ["USB0::0x05E6::0x6500::SN1::INSTR", "USB0::0x2EC7::0x6332::SN2::INSTR"],
        "fx3_devices": ["0"],
    }
    snap = {
        "detector_port": "",
        "detector_profile": "",
        "power_devices": {
            "pwr_it": {"kind": "it6332a", "connection": {"visa": "", "custom_flag": 7}},
            "pwr_udp": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}},
        },
        "power_roles": {"detector": {"device_id": "pwr_it", "channel": 1}},
        "manual_power_confirmed": False,
        "dmm_resource": "",
        "fx3_device": "",
        "blackbody_host": "",
        "blackbody_port": "",
    }
    dlg = StationConfigDialog(
        snap,
        enumerator=lambda: fake,
        save_path=tmp_path / "config" / "station.local.json",
    )
    assert dlg.power_connection_edit.isVisible() is False

    # Select IT6332A row and edit VISA through the structured dropdown.
    dlg.power_devices_table.selectRow(0)
    dlg.power_visa_combo.setCurrentText("USB0::0x2EC7::0x6332::SN2::INSTR")
    parsed_it = json.loads(dlg.power_connection_edit.toPlainText())
    assert parsed_it["visa_resource"] == "USB0::0x2EC7::0x6332::SN2::INSTR"
    assert parsed_it["custom_flag"] == 7

    dlg.power_devices_table.selectRow(1)
    dlg.udp_serial.setCurrentText("mock-other")
    dlg.udp_baud.setValue(19200)
    parsed_udp = json.loads(dlg.power_connection_edit.toPlainText())
    assert parsed_udp == {"port": "mock-other", "baud_rate": 19200}

    # Auto-fill fills only blank fields (detector_port, dmm_resource, fx3_device).
    dlg.dmm_model.setCurrentIndex(dlg.dmm_model.findData("dmm6500"))
    dlg.detector_port_combo.setCurrentText("")
    dlg.dmm_resource_combo.setCurrentText("")
    dlg.fx3_device_combo.setCurrentText("")
    filled = dlg.auto_fill_resources()
    assert filled["detector_port"] == "COM9"
    assert filled["dmm_resource"] == "USB0::0x05E6::0x6500::SN1::INSTR"
    assert filled["fx3_device"] == "0"
    assert dlg.power_devices_table.rowCount() == 2

    # Editing an already-filled value and calling auto_fill must NOT overwrite it.
    dlg.detector_port_combo.setCurrentText("COM42")
    assert "detector_port" not in dlg.auto_fill_resources()
    assert dlg.detector_port_combo.currentText() == "COM42"
    dlg.close()


def test_validate_station_readiness_is_read_only_and_explicit(tmp_path: Path) -> None:
    profile = tmp_path / "tc002a.jsonc"
    profile.write_text("{}", encoding="utf-8")
    res = {"com_ports": ["COM3", "mock-supply"], "visa_resources": ["USB0::DMM::INSTR"]}

    bad = validate_station_readiness(
        {
            "detector_port": "COM9",
            "detector_profile": "missing.jsonc",
            "power_devices": {"p1": {"kind": "it6332a", "connection": {"visa": ""}}},
            "power_roles": {},
            "manual_power_confirmed": False,
            "blackbody_host": "10.0.0.1",
            "blackbody_port": "99999",
        },
        res,
        base_dir=tmp_path,
    )
    levels = {lvl for lvl, _ in bad}
    assert "error" in levels and "warn" in levels
    assert any("missing.jsonc" in msg for _, msg in bad)
    assert any("IT6332A" in msg for _, msg in bad)
    assert any("黑体端口" in msg for _, msg in bad)

    good = validate_station_readiness(
        {
            "detector_port": "COM3",
            "detector_profile": str(profile),
            "power_devices": {"p1": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}}},
            "power_roles": {"detector": {"device_id": "p1", "channel": 1}},
            "manual_power_confirmed": False,
            "dmm_resource": "USB0::DMM::INSTR",
            "blackbody_host": "10.0.0.5",
            "blackbody_port": "5000",
        },
        res,
        base_dir=tmp_path,
    )
    assert all(lvl == "ok" for lvl, _ in good)


# ------------------------------------------------------------ generic Runner controls
def test_runner_generic_run_control_and_session_lock() -> None:
    _app()
    assert "pause" in RUN_CONTROL_ACTIONS and "note" in RUN_CONTROL_ACTIONS
    proj = ProjectSpec(
        project_id="proj_gen_ctl",
        name="通用控制",
        parameters=[
            ParamSpec(id="p_pol", name="session_polarity", type="str", default="normal"),
            ParamSpec(id="p_lock", name="session_polarity_locked", type="bool", default=False),
        ],
        pages=[
            PageSpec(
                id="p1",
                title="控制",
                widgets=[
                    WidgetSpec(
                        id="w_note",
                        kind="text_input",
                        title="备注",
                        x=16,
                        y=16,
                        w=200,
                        h=32,
                        props={"run_note_input": True},
                    ),
                    WidgetSpec(
                        id="w_btn_stop",
                        kind="button",
                        title="停止",
                        x=16,
                        y=60,
                        w=100,
                        h=32,
                        props={"run_control": "stop"},
                    ),
                ],
            )
        ],
        flows=[
            FlowSpec(
                id="f1",
                name="noop",
                nodes=[FlowNodeSpec(id="n1", module_id="script.python", name="s", params={"script_id": "s1"})],
            )
        ],
        scripts=[ScriptSpec(id="s1", name="s1", path="scripts/s1.py", content="def run(ctx, inputs, params):\n    return {}\n")],
    )
    win = WsRunnerWindow(proj)
    try:
        win._apply_values({"session_polarity_locked": True, "session_polarity": "inverted"})
        assert win._recipe_polarity_locked is True
        assert win.pixel_invert_check.isEnabled() is False
        assert win.pixel_invert_check.isChecked() is True
        win._apply_values({"session_polarity_locked": False})
        assert win._recipe_polarity_locked is False
        assert win.pixel_invert_check.isEnabled() is True
        win._handle_run_control_action("stop", "停止", {"run_control": "stop"})
        assert "没有运行中" in win.status_label.text()
    finally:
        win.close()


# ------------------------------------------------------------ dual-temp & dual-bill metrics
def test_dual_temp_blind_mask_catches_high_temp_only_noisy_pixel() -> None:
    dead = np.zeros((4, 4), dtype=np.uint8)
    dead[0, 0] = 1
    vn_low = np.full((4, 4), 10.0)
    vn_low[1, 1] = 30.0  # > 2 * mean(low)
    vn_high = np.full((4, 4), 10.0)
    vn_high[2, 2] = 40.0  # high-temp only noisy pixel

    res = drift_metrics.build_dual_temp_blind_mask(dead, vn_low, vn_high)
    assert res["dead_count"] == 1
    assert res["old_blind_count"] == 2
    assert res["extra_vn_high_only_count"] == 1
    assert res["dual_blind_count"] == 3
    assert bool(res["valid_mask"][2, 2]) is False
    assert bool(res["valid_mask"][3, 3]) is True


def test_nearstate_flicker_report_separates_slow_rts_and_fpn_drift() -> None:
    rng = np.random.default_rng(7)
    base = np.full((8, 8), 1000.0)
    stack = base + rng.normal(0.0, 2.0, size=(20, 8, 8))
    # Slow RTS pixel: low state in first half, +100 DN in second half.
    stack[10:, 1, 1] += 100.0
    # self_b cancels half of the 100 DN step -> 50 DN; indep_b/split_b preserve full 100 DN.
    self_rep = drift_metrics.compute_nearstate_flicker_report(stack, b_mode="self_b")
    split_rep = drift_metrics.compute_nearstate_flicker_report(stack, b_mode="split_b")
    indep_rep = drift_metrics.compute_nearstate_flicker_report(stack, b_mode="indep_b", b_frames=8)
    assert any("self_b" in w for w in self_rep["warnings"])
    assert indep_rep["combined_dn_exceedance"]["70dn"]["gt_5"]["net_count"] >= 1
    assert split_rep["combined_dn_exceedance"]["70dn"]["gt_5"]["net_count"] >= 1
    assert self_rep["combined_dn_exceedance"]["70dn"]["gt_5"]["net_count"] == 0

    # External stale B shifted by +90 DN creates Bill B fixed residual > 70 DN.
    stale_b = base.copy()
    stale_b[3, 3] -= 90.0
    ext_rep = drift_metrics.compute_nearstate_flicker_report(
        stack, b_mode="external_b", external_b=stale_b
    )
    assert ext_rep["bill_b_fpn_drift"]["fixed_residual_counts"]["70dn"]["net_count"] >= 1
    assert drift_metrics.slow_drift_flicker_ratio(0.2, 2.0) == pytest.approx(0.1)


def test_evaluate_well_fill_scalar_and_save_raw_bundle(tmp_path: Path) -> None:
    safe = drift_metrics.evaluate_well_fill_scalar(40000, 65000, guard_ratio=0.70)
    assert safe["verdict"] == "pass" and safe["saturation_gap"] < 0
    over = drift_metrics.evaluate_well_fill_scalar(50000, 65000, guard_ratio=0.70)
    assert over["verdict"] == "fail" and over["saturation_gap"] > 0
    off = drift_metrics.evaluate_well_fill_scalar(10000, 65000, guard_ratio=0.0)
    assert off["verdict"] == "invalid"

    cube = np.arange(3 * 4 * 5, dtype=np.uint16).reshape(3, 4, 5)
    saved = drift_report.save_raw_batch_bundle(
        tmp_path, cube, label="cal/high 35", metadata={"gpol_v": 2.65}
    )
    raw_path = Path(saved["raw_path"])
    meta = json.loads(Path(saved["meta_path"]).read_text(encoding="utf-8"))
    assert raw_path.is_file() and saved["dtype"] == "uint16"
    assert meta["shape"] == [3, 4, 5] and meta["gpol_v"] == 2.65
    loaded = np.fromfile(raw_path, dtype="<u2").reshape(3, 4, 5)
    np.testing.assert_array_equal(loaded, cube)


def test_drift_service_save_raw_batches_opt_in(tmp_path: Path) -> None:
    def _plan(save_raw: bool, out_dir: Path) -> DriftPlan:
        return DriftPlan(
            recipe_id="raw_opt_in",
            high_c=35.0,
            low_c=20.0,
            hold_c=20.0,
            duration_s=1.0,
            slot_s=1.0,
            preheat_s=0.0,
            bn_hold_s=0.0,
            calib_frames=6,
            sample_frames=6,
            discard=1,
            clock_source="virtual",
            output_dir=str(out_dir),
            save_raw_batches=save_raw,
            work_points=(
                DriftWorkPoint("h", 35.0, 3.0, 3000, frames=6, discard=1, height=4, width=4, mean_dn=5000.0, noise_sigma_dn=5.0),
                DriftWorkPoint("l", 20.0, 3.0, 3000, frames=6, discard=1, height=4, width=4, mean_dn=3000.0, noise_sigma_dn=5.0),
            ),
        )

    svc_off = DriftService(_plan(False, tmp_path / "off"))
    svc_off.calibrate(stage="high")
    assert not (svc_off.output_dir / "raw_frames").exists()

    svc_on = DriftService(_plan(True, tmp_path / "on"))
    svc_on.calibrate(stage="high")
    raws = list((svc_on.output_dir / "raw_frames").glob("*.raw"))
    metas = list((svc_on.output_dir / "raw_frames").glob("*.meta.json"))
    assert len(raws) >= 1 and len(raws) == len(metas)


# ------------------------------------------------------------ append_scan_point 2D TIFF
def test_append_scan_point_opt_in_2d_float32_tiff(tmp_path: Path) -> None:
    script_path = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "ws1000-fpa-production-v2"
        / "scripts"
        / "append_scan_point.py"
    )
    spec = importlib.util.spec_from_file_location("append_scan_point_test", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _Ctx:
        def get_var(self, key: str):
            return str(tmp_path) if key == "$project_dir" else None

    mean_img = np.array([[10.5, 20.25], [30.75, 40.0]], dtype=np.float32)
    rms_img = np.array([[1.2, 2.3], [3.4, 4.5]], dtype=np.float32)

    out_off = mod.run(_Ctx(), {"mean_image": mean_img, "rms_image": rms_img}, {"gpol_v": 2.65, "integration_us": 5000})
    assert "mean_tiff_path" not in out_off["scan_points"][0]
    assert not (tmp_path / "output" / "scan_tiffs").exists()

    out_on = mod.run(
        _Ctx(),
        {"mean_image": mean_img, "rms_image": rms_img},
        {"gpol_v": 2.65, "integration_us": 5000, "save_2d_tiff": True, "tiff_dir": "output/scan_tiffs"},
    )
    entry = out_on["scan_points"][0]
    mean_path = Path(entry["mean_tiff_path"])
    rms_path = Path(entry["rms_tiff_path"])
    assert mean_path.is_file() and rms_path.is_file()
    raw = mean_path.read_bytes()
    assert raw[:2] == b"II" and struct.unpack("<H", raw[2:4])[0] == 42
    # Payload follows 8-byte header + 2-byte count + 10*12-byte IFD + 4-byte next IFD.
    pixels = np.frombuffer(raw[8 + 2 + 120 + 4 :], dtype="<f4").reshape(2, 2)
    np.testing.assert_allclose(pixels, mean_img, rtol=0, atol=0)

    with pytest.raises(ValueError, match="越界"):
        mod.run(_Ctx(), {"mean_image": mean_img}, {"save_2d_tiff": True, "tiff_dir": "../escape"})


# ------------------------------------------------------------ isolated script execution & drift.nearstate_check
def test_engine_isolated_script_mode_and_timeout() -> None:
    from ir_test_runner.engine import RunnerEngine, RunnerState

    def _proj(code: str, params: dict) -> ProjectSpec:
        return ProjectSpec(
            project_id="proj_iso",
            name="隔离脚本",
            pages=[PageSpec(id="p1", title="主")],
            flows=[
                FlowSpec(
                    id="f_iso",
                    name="iso",
                    nodes=[
                        FlowNodeSpec(
                            id="n_iso",
                            module_id="script.python",
                            name="iso",
                            params={"script_id": "s_iso", **params},
                        )
                    ],
                )
            ],
            scripts=[ScriptSpec(id="s_iso", name="s_iso", path="scripts/s_iso.py", content=code)],
        )

    ok_proj = _proj("def run(ctx, inputs, params):\n    return {'sum': params['a'] + params['b']}\n", {"execution_mode": "isolated", "a": 3, "b": 4, "timeout_s": 5.0})
    eng = RunnerEngine()
    rep = eng.run(ok_proj, flow_id="f_iso")
    assert rep.state == RunnerState.COMPLETED
    assert rep.vars["sum"] == 7

    bad_proj = _proj("def run(ctx, inputs, params):\n    import time\n    time.sleep(5)\n    return {}\n", {"execution_mode": "isolated", "timeout_s": 0.3})
    rep_bad = eng.run(bad_proj, flow_id="f_iso")
    assert rep_bad.state == RunnerState.FAILED
    assert "超时" in rep_bad.error


def test_drift_nearstate_check_node_and_production_v2_ready_flow() -> None:
    from ir_test_designer.core.project import load_project
    from ir_test_runner.context import RunContext
    from ir_test_runner.drift_modules import build_drift_handlers

    handlers = build_drift_handlers()
    rng = np.random.default_rng(11)
    stack = np.full((12, 6, 6), 1000.0) + rng.normal(0.0, 1.5, size=(12, 6, 6))
    stack[6:, 2, 2] += 100.0
    vn_low = np.full((6, 6), 10.0)
    vn_high = np.full((6, 6), 10.0)
    vn_high[4, 4] = 50.0
    ctx = RunContext()
    ctx.update_vars({"frames": stack, "vn_low": vn_low, "vn_high": vn_high})
    out = handlers["drift.nearstate_check"](
        ctx,
        {"frames_var": "frames", "b_mode": "split_b", "vn_low_var": "vn_low", "vn_high_var": "vn_high"},
    )
    assert out["dual_temp_mask_summary"]["extra_vn_high_only_count"] == 1
    assert out["combined_dn_exceedance"]["70dn"]["gt_5"]["net_count"] >= 1

    proj = load_project(Path(__file__).resolve().parents[1] / "examples" / "ws1000-fpa-production-v2")
    ready = next(f for f in proj.flows if f.id == "flow_ready_init_preview")
    module_ids = [n.module_id for n in ready.nodes]
    assert module_ids == ["detector.init", "capture.open"]
    assert "power.set_output" not in module_ids


def test_spatial_fpn_decomposition_separates_row_drift_from_highfreq_vh() -> None:
    # Pure row-stripe drift (+20 DN on even rows, -20 DN on odd rows): zero high-freq VH!
    row_stripe = np.zeros((8, 10), dtype=np.float64)
    row_stripe[::2, :] = 20.0
    row_stripe[1::2, :] = -20.0
    dec_row = drift_metrics.decompose_spatial_fpn_residual(row_stripe)
    assert dec_row["v_row_dn"] > 20.0
    assert dec_row["h_col_dn"] == pytest.approx(0.0, abs=1e-9)
    assert dec_row["vh_highfreq_dn"] == pytest.approx(0.0, abs=1e-9)

    # Pure checkerboard high-frequency FPN: zero row/col mean drift, all energy in VH!
    idx_r, idx_c = np.indices((8, 10))
    checker = np.where((idx_r + idx_c) % 2 == 0, 15.0, -15.0)
    dec_vh = drift_metrics.decompose_spatial_fpn_residual(checker)
    assert dec_vh["v_row_dn"] == pytest.approx(0.0, abs=1e-9)
    assert dec_vh["h_col_dn"] == pytest.approx(0.0, abs=1e-9)
    assert dec_vh["vh_highfreq_dn"] > 15.0


def test_runner_connect_bar_separation_kpi_latest_scalar_and_dark_parity() -> None:
    _app()
    from PySide6.QtWidgets import QWidget
    from ir_test_designer.gui.widget_factory import LabeledLineEdit, create_widget_instance
    from ir_test_designer.gui.ws_theme import load_runner_qss

    proj = ProjectSpec(
        project_id="proj_chrome",
        name="WS-1000 FPA 产测 2.0 完整长标题不截断验证",
        pages=[
            PageSpec(
                id="p_wide",
                title="宽页",
                widgets=[
                    WidgetSpec(id="w_kpi", kind="kpi", title="制冷功耗", x=16, y=16, w=180, h=60, props={"unit": "W"}, bind={"source": "pwr_trace"}),
                    WidgetSpec(id="w_narrow", kind="text_input", title="Cmax GPOL(V)", x=210, y=16, w=66, h=64),
                    WidgetSpec(id="w_hint", kind="label", title="实时响应", x=290, y=16, w=320, h=48, props={"text": "观察新帧与分位数。"}),
                    WidgetSpec(id="w_far", kind="button", title="远端", x=1296, y=16, w=240, h=40, props={"variant": "default"}),
                ],
            )
        ],
        flows=[],
        scripts=[],
    )
    win = WsRunnerWindow(proj, simulation=True)
    try:
        # #titleBar holds ONLY icon, title and the 4 window buttons; station controls live in #connectWidget.
        title_children = {w.objectName() for w in win.title_bar.findChildren(QWidget, options=pytest.importorskip("PySide6.QtCore").Qt.FindChildOption.FindDirectChildrenOnly) if w.objectName()}
        assert title_children == {"icoLabel", "titleLabel", "moreBtn", "minBtn", "maxBtn", "closeBtn"}
        assert win.connect_widget.objectName() == "connectWidget"
        assert win.station_config_btn.parent() is win.connect_widget
        assert win.detector_port_combo.parent() is win.connect_widget

        # Multi-sample telemetry trace renders latest scalar in KPI card instead of list dump.
        win._apply_values({"pwr_trace": [18.1, 18.25, 18.4]})
        kpi_rec = next(r for r in win.bound_widgets if r.spec.id == "w_kpi")
        assert kpi_rec.value_label is not None
        assert kpi_rec.value_label.text() == "18.4 W"

        # 66x64 tall narrow text_input uses LabeledLineEdit top-caption mode; label renders props.text.
        narrow_rec = next(r for r in win.bound_widgets if r.spec.id == "w_narrow")
        assert isinstance(narrow_rec.widget, LabeledLineEdit)
        hint_rec = next(r for r in win.bound_widgets if r.spec.id == "w_hint")
        assert "观察新帧与分位数" in hint_rec.widget.text()

        # Wide page surfaces expose fitPageBtn and toggle width cleanly.
        assert win.fit_page_btn.isHidden() is False
        expanded_w = win.toggle_fit_page_width()
        assert expanded_w > 1073
        assert win.toggle_fit_page_width() == 1073

        # Dark theme styles #kpiCard, #connectWidget and default-variant buttons without white inline QSS.
        far_rec = next(r for r in win.bound_widgets if r.spec.id == "w_far")
        assert far_rec.widget.styleSheet() == ""
        dark_qss = load_runner_qss(dark=True)
        for selector in ("#connectWidget", "#kpiCard", '#contentFrame QPushButton[wsVariant="default"]', "#stepGuideBanner"):
            assert selector in dark_qss
    finally:
        win.close()


def test_designer_studio_zero_false_errors_flow_jump_and_resource_automatch(monkeypatch) -> None:
    _app()
    from ir_test_designer.core.project import ResourceSpec, load_project
    from ir_test_designer.gui import ws_config_page as ws_cfg
    from ir_test_designer.gui.main_window import IrTestDesignerWindow

    root = Path(__file__).resolve().parents[1]
    for rel in ("examples/ws1000-fpa-production-v2", "examples/ws1000-fpa-drift-flicker"):
        proj = load_project(root / rel)
        win = IrTestDesignerWindow(project=proj)
        try:
            assert win._issues == [], f"{rel} had unexpected validation issues: {win._issues}"
        finally:
            win.close()

    # Selecting a flow-bound button on Canvas enables 1-click jump to THAT exact flow, plus back to Canvas.
    proj_v2 = load_project(root / "examples/ws1000-fpa-production-v2")
    win = IrTestDesignerWindow(project=proj_v2)
    try:
        win.canvas.select_widget("w_v2_btn_det_on")
        assert win.btn_edit_bound_flow.isEnabled() is True
        assert win.open_selected_widget_flow() is True
        assert win.center_tabs.currentIndex() == 1
        assert win.flow_editor._flow is not None and win.flow_editor._flow.id == "flow_det_on"
        assert win.flow_editor.flow_combo.count() == len(proj_v2.flows)
        win.flow_editor.btn_back_canvas.click()
        assert win.center_tabs.currentIndex() == 0

        # Wide-canvas toggle hides/restores widget_box_view.
        win.btn_wide_canvas.setChecked(True)
        assert win.widget_box_view.isHidden() is True
        win.btn_wide_canvas.setChecked(False)
        assert win.widget_box_view.isHidden() is False

        # Clickable issue status button opens ValidationIssuesDialog cleanly.
        dlg = win.show_issues_dialog()
        assert dlg.objectName() == "ValidationIssuesDialog"
        dlg.close()
    finally:
        win.close()

    # ResourcePage.auto_match_resources binds empty instruments without overwriting bound ones.
    p_res = ProjectSpec(
        project_id="p_res",
        name="资源自动匹配",
        resources=[
            ResourceSpec(id="r_det", name="探测器", kind="detector", params={"address": "COM42"}),
            ResourceSpec(id="r_dmm", name="万用表", kind="dmm"),
            ResourceSpec(id="r_ser", name="串口", kind="serial"),
        ],
    )
    monkeypatch.setattr(ws_cfg, "enumerate_serial_ports", lambda: [("COM7", "USB-SERIAL")])
    monkeypatch.setattr(ws_cfg, "enumerate_visa_resources", lambda: ["USB0::0x05E6::0x6500::DMM::INSTR"])
    monkeypatch.setattr(ws_cfg, "load_pinned_connections", lambda _k: [])
    monkeypatch.setattr(ws_cfg, "discover_station_config", lambda *a, **kw: None)
    page = ws_cfg.ResourcePage(p_res)
    page.set_project(p_res)
    matched = page.auto_match_resources()
    assert "r_det" not in matched
    assert p_res.resources[0].params["address"] == "COM42"
    assert matched["r_dmm"] == "USB0::0x05E6::0x6500::DMM::INSTR"
    assert matched["r_ser"] == "COM7"


def test_frameless_runner_chrome_edge_resize_and_responsive_scaling() -> None:
    app = _app()
    from PySide6.QtCore import QPoint, Qt
    from ir_test_designer.core.project import load_project
    from ir_test_designer.gui.main_window import IrTestDesignerWindow
    from ir_test_runner.ws_runner_window import WsRunnerWindow

    root = Path(__file__).resolve().parents[1]
    proj = load_project(root / "examples/ws1000-fpa-class-ii")
    win = WsRunnerWindow(proj, simulation=True, project_dir=root / "examples/ws1000-fpa-class-ii")
    try:
        flags = win.windowFlags()
        assert bool(flags & Qt.WindowType.FramelessWindowHint) is True
        assert bool(flags & Qt.WindowType.WindowMinMaxButtonsHint) is True

        win.show()
        app.processEvents()
        controls = {r.spec.id: r.widget for r in win.bound_widgets}
        base_specs = {r.spec.id: r.spec for r in win.bound_widgets}

        # At default 1073x796 size, top-level widgets preserve 1:1 blueprint geometry.
        assert controls["mean"].geometry().width() == base_specs["mean"].w
        assert controls["mean"].geometry().height() == base_specs["mean"].h
        assert controls["points"].geometry().width() == base_specs["points"].w

        # 8-edge hit-testing detects outer frame borders and corners (disabled when maximized).
        assert win._hit_resize_edges(QPoint(2, 2)) == (Qt.Edge.TopEdge | Qt.Edge.LeftEdge)
        assert win._hit_resize_edges(QPoint(win.width() - 2, win.height() - 2)) == (
            Qt.Edge.BottomEdge | Qt.Edge.RightEdge
        )
        assert win._hit_resize_edges(QPoint(200, 200)) == Qt.Edge(0)

        # Fallback edge resize expands the window and stretches plots/tables edge-to-edge without overlap.
        win._resize_edges = Qt.Edge.BottomEdge | Qt.Edge.RightEdge
        win._resize_press_global = QPoint(1073, 796)
        win._resize_orig_geom = win.geometry()
        win._apply_fallback_resize(QPoint(1920, 1080))
        win._resize_edges = Qt.Edge(0)
        app.processEvents()

        assert win.width() == 1920 and win.height() == 1080
        assert controls["mean"].width() > base_specs["mean"].w + 350
        assert controls["rms"].width() > base_specs["rms"].w + 350
        assert controls["mean"].height() > base_specs["mean"].h + 100
        assert controls["points"].width() > 1750
        assert controls["points"].height() > base_specs["points"].h + 60
        # Buttons stay compact instead of ballooning vertically.
        assert controls["review"].height() < base_specs["review"].h + 24

        # Pairwise non-overlap across every widget on the expanded page.
        top_rects = [
            r.widget.geometry()
            for r in win.bound_widgets
            if r.page_index == 0 and not r.spec.parent_id
        ]
        for i, ra in enumerate(top_rects):
            for rb in top_rects[i + 1 :]:
                assert not ra.intersects(rb), f"Overlapping widgets after resize: {ra} vs {rb}"
    finally:
        win.close()
        app.processEvents()

    # Designer hides duplicate Undo/Redo buttons on ToolBar.Project while Canvas QActionToolBar is active.
    dwin = IrTestDesignerWindow(project=proj)
    try:
        dwin.show()
        app.processEvents()
        assert dwin._tb_act_undo.isVisible() is False
        dwin.set_mode_page(0)
        app.processEvents()
        assert dwin._tb_act_undo.isVisible() is True
        dwin.set_mode_page(1)
        app.processEvents()
        assert dwin._tb_act_undo.isVisible() is False
    finally:
        dwin.close()
        app.processEvents()

    # Nested group_box children extending beyond parent nominal bounds are never clipped.
    from ir_test_designer.core.project import WidgetSpec
    from ir_test_designer.core.responsive_layout import compute_page_base_size

    nested = [
        WidgetSpec(id="grp", kind="group_box", title="组", x=100, y=100, w=300, h=200),
        WidgetSpec(id="child", kind="button", title="子", x=50, y=150, w=400, h=200, parent_id="grp"),
    ]
    bw, bh = compute_page_base_size(nested, min_width=200, min_height=200, pad_x=12, pad_y=12)
    assert bw == 550 + 12
    assert bh == 450 + 12



