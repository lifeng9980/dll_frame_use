"""Synthetic class-II review via the same script and Runner buttons operators use."""
import csv
import json
import os
from pathlib import Path
import runpy

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import load_project
from ir_test_runner.project_tools import validate_ws_project
from ir_test_runner.ws_runner_window import WsRunnerWindow

ROOT = Path(__file__).resolve().parents[1] / "examples/ws1000-fpa-class-ii"


@pytest.fixture
def rows():
    with (ROOT / "demo.csv").open(encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def analyze(rows):
    return runpy.run_path(str(ROOT / "scripts/review.py"))["analyze"](rows, "rms")


def test_shutdown_reference_and_independent_verification(rows):
    result = analyze(rows)
    assert result["cmin_dn"] == 1000
    assert result["cmin_ref"] == "off-01"
    assert len(result["curve"]) == 59
    a, b = result["results"]
    assert a["target_dn"] == (1000 + a["rms_peak_dn"]) / 2
    assert a["target_dn"] != (a["rms_peak_dn"] + result["curve"][0]["mean0"]) / 2
    assert [a["hz"], b["hz"]] == [50, 20]
    assert [a["tint_us"], b["tint_us"]] == [15000, 25000]
    assert all(r["status"] == "复测命中" and r["verify_ref"] != r["search_ref"] for r in (a, b))


@pytest.mark.parametrize("field,value", [
    ("polarity", "inverted"), ("run_id", "other"), ("device_id", "other"),
    ("batch_ref", "off-01"), ("gpol_mv", "999"), ("mean_dn", "nan"),
    ("frame_hz", "50"), ("temp_c", "20"), ("integration_us", "30100"),
])
def test_mixed_or_invalid_input_refused(rows, field, value):
    rows[2][field] = value
    with pytest.raises(ValueError):
        analyze(rows)


def test_missing_point_tied_peak_and_incomplete_fallback(rows):
    with pytest.raises(ValueError):
        analyze(rows[:4] + rows[5:])
    for row in rows:
        if row["stage"] == "sweep" and row["group"] == "0":
            row["rms_dn"] = "5"
    outcome = analyze(rows)["results"]
    assert outcome[0]["status"] == "RMS 峰值不唯一或在边界"
    assert outcome[1]["status"] == "复测命中"


def test_20hz_requires_evidence_of_50hz_limit(rows):
    partial = [r for r in rows if not (r["group"] == "1" and r["stage"] == "search" and r["frame_hz"] == "50")]
    assert analyze(partial)["results"][1]["status"] == "缺少 50 Hz 上限证据"


def test_missing_verify_and_threshold_boundary(rows):
    verify = next(r for r in rows if r["stage"] == "verify" and r["group"] == "0")
    target = analyze(rows)["results"][0]["target_dn"]
    verify["mean_dn"] = str(target + 500)
    assert analyze(rows)["results"][0]["status"] == "复测命中"
    verify["mean_dn"] = str(target + 501)
    assert analyze(rows)["results"][0]["status"] == "复测超差"
    rows.remove(verify)
    assert analyze(rows)["results"][0]["status"] == "待独立复测"


def test_class_ii_real_buttons_no_device_nodes_and_export(tmp_path):
    app = QApplication.instance() or QApplication([])
    assert validate_ws_project(ROOT)["ok"]
    project = load_project(ROOT)
    assert all(n.module_id == "script.python" for flow in project.flows for n in flow.nodes)
    window = WsRunnerWindow(project, simulation=True, project_dir=ROOT)
    window.show()
    app.processEvents()
    controls = {r.spec.id: r.widget for r in window.bound_widgets}
    try:
        controls["output"].setText(str(tmp_path))
        controls["review"].click()
        assert window.wait_for_idle(30000)
        assert not window.last_report.error
        assert window.last_report.vars["hit_count"] == 2
        assert len(controls["mean"].getAllCurves()) == 2
        controls["export"].click()
        assert window.wait_for_idle(30000)
        assert not window.last_report.error
        report = json.loads(next(tmp_path.glob("*.json")).read_text(encoding="utf8"))
        assert report["source"] == "synthetic"
        assert report["cmin_ref"] == "off-01"
        assert len(report["curve"]) == 59
        assert len(report["measurements"]) == 124
        assert report["release_authorized"] is False
        controls["criterion"].setCurrentIndex(1)
        controls["export"].click()
        assert window.wait_for_idle(30000)
        assert "重新复核" in window.last_report.error
        controls["review"].click()
        assert window.wait_for_idle(30000)
        assert not window.last_report.error
        assert window.last_report.vars["used_method"] == "二阶差分"
        controls["input"].setText(str(tmp_path / "missing.csv"))
        controls["review"].click()
        assert window.wait_for_idle(30000)
        assert window.last_report.error
        assert not controls["mean"].getAllCurves()
        assert controls["points"].rowCount() == 0
        controls["export"].click()
        assert window.wait_for_idle(30000)
        assert window.last_report.error
        assert len(list(tmp_path.glob("*.json"))) == 1
    finally:
        window.close()
        app.processEvents()

def test_compare_methods_and_preserve_original_tint(rows):
    review = runpy.run_path(str(ROOT / "scripts/review.py"))["analyze"]
    rms = review(rows, "rms")
    knee = review(rows, "knee")
    assert rms["results"][0]["cmax_ref"] == "g0-19000"
    assert knee["results"][0]["cmax_ref"] == "g0-19500"
    assert rms["results"][1]["tint_us"] == 25000
    assert rms["results"][1]["limit_ref"] == "limit"


def test_no_20hz_fallback_if_50hz_overshot(rows):
    next(r for r in rows if r["batch_ref"] == "limit")["mean_dn"] = "35000"
    assert "需细扫" in analyze(rows)["results"][1]["status"]


def test_export_refuses_replaced_file_even_with_same_name(tmp_path):
    script = runpy.run_path(str(ROOT / "scripts/review.py"))["run"]
    path = tmp_path / "source.csv"
    path.write_bytes((ROOT / "demo.csv").read_bytes())
    values = {"csv_path": str(path), "output_dir": str(tmp_path), "method": "RMS 峰值"}
    values.update(script(None, values, {"action": "review"}))
    path.write_bytes(path.read_bytes().replace(b"demo-01", b"demo-02"))
    with pytest.raises(ValueError, match="重新复核"):
        script(None, values, {"action": "export"})
    assert not list(tmp_path.glob("*.json"))


@pytest.fixture
def stage_rows():
    with (ROOT / "demo_stage_select.csv").open(encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def analyze_stage(stage_rows, profile="FPA改 (±1000 DN)"):
    mod = runpy.run_path(str(ROOT / "scripts/stage_select_review.py"))
    return mod["analyze_stage_select"](stage_rows, profile)


def test_workpoint_handoff_module_is_zero_qt():
    import subprocess
    import sys

    code = (
        "import sys, ir_test_runner.workpoint_handoff as wh; "
        "bad = [m for m in sys.modules if m.startswith(('PySide6', 'silx', 'ir_test_designer.gui'))]; "
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_120c_three_bands_never_substitute_nearest_out_of_band_and_70c_dual_rules(stage_rows, tmp_path):
    report = analyze_stage(stage_rows, "FPA改 (±1000 DN)")
    assert report["gpol3"]["valid"] is True
    assert report["missing_band_count"] == 0
    assert report["eligible_for_handoff"] is True
    assert report["blocking_reasons"] == []
    assert report["rule_approved"] is False
    assert report["release_authorized"] is False

    cands = report["candidates_70c"]
    rule_a = cands["step_150mv"]
    rule_b = cands["fit_pm50mv"]
    assert rule_a is not None and rule_b is not None
    assert (rule_a["gpol0_mv"], rule_a["gpol1_mv"]) != (rule_b["gpol0_mv"], rule_b["gpol1_mv"])

    # Power tint cap & 0-frame flicker skip in stage report (20 Hz / 24000 us -> 50 Hz / 19500 us -> restore)
    assert report["power_plan"]["original_tint_us"] == 24000
    assert report["power_plan"]["original_frame_hz"] == 20
    assert report["power_plan"]["temporary_tint_us"] == 19500
    assert report["power_plan"]["temporary_frame_hz"] == 50
    assert report["power_plan"]["restore_tint_us"] == 24000
    assert report["power_plan"]["restore_frame_hz"] == 20
    assert report["flicker_verdict"]["status"] == "skipped"
    assert report["flicker_verdict"]["label"] == "跳过"

    # P1-3 Counterexample 1: 120 C reference out-of-tolerance (1000 DN) MUST block handoff export!
    bad_ref_rows = [dict(r) for r in stage_rows]
    next(r for r in bad_ref_rows if r["stage"] == "120c_ref")["mean_dn"] = "1000"
    bad_ref_report = analyze_stage(bad_ref_rows, "FPA改 (±1000 DN)")
    assert bad_ref_report["eligible_for_handoff"] is False
    assert any("120℃" in reason and "超差" in reason for reason in bad_ref_report["blocking_reasons"])
    bad_csv = tmp_path / "bad_120c_ref.csv"
    with bad_csv.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(bad_ref_rows[0].keys()))
        writer.writeheader()
        writer.writerows(bad_ref_rows)
    script_run = runpy.run_path(str(ROOT / "scripts/stage_select_review.py"))["run"]
    with pytest.raises(ValueError, match="禁止导出交接清单"):
        script_run(
            None,
            {
                "stage_csv_path": str(bad_csv),
                "stage_profile": "FPA改 (±1000 DN)",
                "handoff_rule": "候选A · GPOL3 减 150/300 mV",
                "handoff_output_dir": str(tmp_path / "no_out"),
            },
            {"action": "export_handoff"},
        )
    assert not list((tmp_path / "no_out").glob("*.json"))

    # P1-3 Counterexample 2: 70 C sweep at 100 Hz / 21000 us exceeds 10000 us frame period -> refused!
    bad_timing_rows = [dict(r) for r in stage_rows]
    for r in bad_timing_rows:
        if r["stage"] == "70c_gpol":
            r["frame_hz"] = "100"
            r["integration_us"] = "21000"
    with pytest.raises(ValueError, match="超过 100 Hz 的帧周期 10000 μs"):
        analyze_stage(bad_timing_rows, "FPA改 (±1000 DN)")

    # Shift the 45000 DN point to +620 DN: passes FPA改 (±1000), marks 缺档 under 组件 (±500).
    band_45k = next(r for r in stage_rows if r["batch_ref"] == "s120-g07")
    band_45k["mean_dn"] = "45620"
    assert analyze_stage(stage_rows, "FPA改 (±1000 DN)")["missing_band_count"] == 0
    comp = analyze_stage(stage_rows, "组件 (±500 DN)")
    assert comp["missing_band_count"] == 1
    assert comp["eligible_for_handoff"] is False
    b45 = next(b for b in comp["bands_120c"] if b["target_dn"] == 45000)
    assert b45["status"] == "缺档"
    assert b45["mean_dn"] is None
    assert b45["nearest_diagnostic_dn"] == 45620.0


def test_temporary_power_integration_ack_verification_frame_period_and_zero_frame_flicker():
    from ir_test_runner.context import CriticalFaultError
    from ir_test_runner.workpoint_handoff import (
        TemporaryPowerIntegrationScope,
        WorkpointHandoffError,
        evaluate_flicker_verdict,
        plan_temporary_power_integration,
    )

    # P1-4 Counterexample A: 50 Hz / 24000 us exceeds 20000 us frame period and MUST be rejected.
    with pytest.raises(WorkpointHandoffError, match="超过 50 Hz 的帧周期 20000 μs"):
        plan_temporary_power_integration(24000, frame_hz=50)

    # Physically valid 20 Hz / 24000 us switches temporarily to 50 Hz / 19500 us and restores 20 Hz / 24000 us.
    calls: list[tuple[int, int, int]] = []
    with TemporaryPowerIntegrationScope(
        tint0_us=24000,
        frame_hz=20,
        temp_frame_hz=50,
        apply_fn=lambda tint, hz, blank: (calls.append((tint, hz, blank)) or {"ack_ok": True}),
    ) as plan:
        assert (plan["temporary_tint_us"], plan["temporary_frame_hz"]) == (19500, 50)
        assert calls == [(19500, 50, 500)]
    assert calls == [(19500, 50, 500), (24000, 20, 26000)]

    # Must also restore original timing when power measurement raises an error.
    err_calls: list[tuple[int, int, int]] = []
    with pytest.raises(ZeroDivisionError):
        with TemporaryPowerIntegrationScope(
            tint0_us=22000,
            frame_hz=20,
            temp_frame_hz=50,
            blank_us=28000,
            apply_fn=lambda tint, hz, blank: (err_calls.append((tint, hz, blank)) or {"ack_ok": True}),
        ):
            _ = 1 / 0
    assert err_calls == [(19500, 50, 500), (22000, 20, 28000)]

    # P1-4 Counterexample B: None, {}, {"ack_ok": 0}, {"ack_ok": 1}, {"ack_ok": False} MUST all fail with CriticalFaultError!
    for bad_reply in (None, {}, {"ack_ok": 0}, {"ack_ok": 1}, {"ack_ok": False}, False):
        enter_bad = TemporaryPowerIntegrationScope(
            tint0_us=18000,
            frame_hz=50,
            apply_fn=lambda _t, _hz, _b, r=bad_reply: r,
        )
        with pytest.raises(CriticalFaultError):
            with enter_bad:
                pass
        assert enter_bad.entered is False
        assert enter_bad.restored is False

        step = {"n": 0}

        def restore_bad_apply(_t: int, _hz: int, _b: int, r=bad_reply):
            step["n"] += 1
            return {"ack_ok": True} if step["n"] == 1 else r

        restore_scope = TemporaryPowerIntegrationScope(
            tint0_us=18000,
            frame_hz=50,
            apply_fn=restore_bad_apply,
        )
        with pytest.raises(CriticalFaultError):
            with restore_scope:
                pass
        assert restore_scope.restored is False

    # 0-frame flicker batch must report skipped, never pass.
    skipped = evaluate_flicker_verdict(0, flicker_count=0, max_allowed=5)
    assert skipped["status"] == "skipped"
    assert skipped["label"] == "跳过"
    assert skipped["passed"] is None
    assert evaluate_flicker_verdict(100, flicker_count=2, max_allowed=5)["passed"] is True
    assert evaluate_flicker_verdict(100, flicker_count=7, max_allowed=5)["passed"] is False


def test_page2_handoff_allows_manual_json_edits_and_forwards_50hz_and_readout_mode_to_device(tmp_path):
    import numpy as np
    from ir_test_runner.context import RunContext
    from ir_test_runner.drift_modules import build_drift_handlers
    from ir_test_runner.drift_service import DriftConfigError
    from ir_test_runner.workpoint_handoff import (
        WorkpointHandoffError,
        validate_handoff_for_import,
    )

    app = QApplication.instance() or QApplication([])
    assert validate_ws_project(ROOT)["ok"]
    project = load_project(ROOT)
    window = WsRunnerWindow(project, simulation=True, project_dir=ROOT)
    window.show()
    app.processEvents()
    window.tab_widget.set_current_index(1)
    app.processEvents()
    controls = {r.spec.id: r.widget for r in window.bound_widgets}
    try:
        controls["st_output_dir"].setText(str(tmp_path))
        controls["st_review_btn"].click()
        assert window.wait_for_idle(30000)
        assert not window.last_report.error
        assert window.last_report.vars["stage_band_hits"] == "3 / 3"

        controls["st_export_btn"].click()
        assert window.wait_for_idle(30000)
        assert not window.last_report.error
        manifest_path = Path(window.last_report.vars["handoff_saved_path"])
        assert manifest_path.is_file()
    finally:
        window.close()
        app.processEvents()

    raw_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "sha256" not in raw_doc

    # SOP relaxation: TE manually edits voltage & readout_mode and adds a JSONC comment — imports cleanly!
    raw_doc["work_points"][0]["gpol_mv"] = 1660
    raw_doc["work_points"][0]["readout_mode"] = "IWR"
    raw_doc["work_points"][1]["readout_mode"] = "ITR"
    edited_path = tmp_path / "te_edited_handoff.jsonc"
    edited_path.write_text(
        "// TE manual tweak under SOP\n" + json.dumps(raw_doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Different chip/calibration labels produce SOP warnings instead of blocking import.
    verified = validate_handoff_for_import(
        edited_path,
        expected_device_id="OTHER-CHIP-SOP",
        expected_geometry=(640, 512),
        expected_polarity="normal",
        expected_calibration_version="cal-v2",
        target_mode="hardware",
        hold_c=27.5,
    )
    assert verified["prefill_only"] is True
    assert verified["candidate_count"] == 2
    assert "device_id" in verified["differences"]
    assert len(verified["warnings"]) >= 2

    # Hard runtime blocks still fire: busy runner, geometry mismatch, polarity mismatch.
    with pytest.raises(WorkpointHandoffError, match="禁止导入"):
        validate_handoff_for_import(edited_path, runner_busy=True)
    with pytest.raises(WorkpointHandoffError, match="阵列几何不匹配"):
        validate_handoff_for_import(edited_path, expected_geometry=(320, 256))
    with pytest.raises(WorkpointHandoffError, match="像素极性不匹配"):
        validate_handoff_for_import(edited_path, expected_polarity="inverted")

    # P1-1 End-to-end real DirectHardwareSession verification: 50 Hz and IWR/ITR MUST reach actual driver calls!
    from ir_test_runner.direct_hardware import DirectHardwareSession

    class SpyHardwareSession(DirectHardwareSession):
        def __init__(self) -> None:
            super().__init__(None, simulation=True)
            self.pixels_inverted = False
            self.station = {"capture": {"width": 640, "height": 512}}
            self.gpol_calls: list[dict] = []
            self.tint_calls: list[dict] = []
            self.field_calls: list[dict] = []

        def power_status(self, params=None):
            return {"output_enabled": True, "voltage_v": 5.0, "current_a": 0.25, "source": "hardware"}

        def detector_set_gpol(self, ctx, params):
            self.gpol_calls.append(dict(params))
            return super().detector_set_gpol(ctx, params)

        def detector_set_config_field(self, ctx, params):
            self.field_calls.append(dict(params))
            return super().detector_set_config_field(ctx, params)

        def detector_set_integration_time(self, ctx, params):
            self.tint_calls.append(dict(params))
            return super().detector_set_integration_time(ctx, params)

    spy = SpyHardwareSession()
    handlers = build_drift_handlers(spy)
    handlers["drift.calibrate"](
        RunContext(),
        {
            "handoff_manifest_path": str(edited_path),
            "hold_c": 27.5,
            "stage": "high",
            "soak": False,
            "calib_frames": 4,
            "discard": 0,
            "clock_source": "virtual",
            "output_dir": str(tmp_path / "spy_drift"),
        },
    )
    assert spy.tint_calls, "detector_set_integration_time was not called"
    assert all(call["frame_hz"] == 50 for call in spy.tint_calls), spy.tint_calls
    assert all(call["integration_us"] == 14200 for call in spy.tint_calls), spy.tint_calls
    assert [(c["field_id"], c["value"]) for c in spy.field_calls] == [("ITR", "0"), ("ITR", "1")]
    assert [round(c["gpol_v"], 3) for c in spy.gpol_calls] == [1.66, 1.5]

    # Continuing the SAME plan after stage="high" into stage="low" succeeds; switching to a DIFFERENT plan mid-calibration is rejected.
    handlers["drift.plan"](
        RunContext(),
        {
            "handoff_manifest_path": str(edited_path),
            "hold_c": 27.5,
            "calib_frames": 4,
            "discard": 0,
            "clock_source": "virtual",
            "output_dir": str(tmp_path / "spy_drift"),
        },
    )
    other_doc = dict(raw_doc)
    other_doc["work_points"] = [dict(raw_doc["work_points"][0], gpol_mv=1720), dict(raw_doc["work_points"][1])]
    other_path = tmp_path / "other_handoff.json"
    other_path.write_text(json.dumps(other_doc, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(DriftConfigError, match="禁止导入或更换"):
        handlers["drift.plan"](
            RunContext(),
            {
                "handoff_manifest_path": str(other_path),
                "hold_c": 27.5,
                "calib_frames": 4,
                "discard": 0,
                "clock_source": "virtual",
                "output_dir": str(tmp_path / "spy_drift"),
            },
        )

    # Dormant FX3 handle (is_streaming=False) does not block; active FX3 live stream (is_streaming=True) blocks.
    class _FakeFx3:
        def __init__(self, streaming: bool) -> None:
            self.is_streaming = streaming

    idle_spy = SpyHardwareSession()
    idle_spy._fx3 = _FakeFx3(False)
    idle_handlers = build_drift_handlers(idle_spy)
    idle_handlers["drift.plan"](
        RunContext(),
        {
            "handoff_manifest_path": str(edited_path),
            "hold_c": 27.5,
            "output_dir": str(tmp_path / "spy_dormant_ok"),
        },
    )

    streaming_spy = SpyHardwareSession()
    streaming_spy._fx3 = _FakeFx3(True)
    with pytest.raises(DriftConfigError, match="禁止导入"):
        build_drift_handlers(streaming_spy)["drift.plan"](
            RunContext(),
            {
                "handoff_manifest_path": str(edited_path),
                "hold_c": 27.5,
                "output_dir": str(tmp_path / "spy_busy"),
            },
        )

    # Authoritative station facts (320x256, inverted) cannot be overridden by smuggled capture/expected_polarity in manifest.
    smuggled_doc = dict(raw_doc)
    smuggled_doc["capture"] = {"width": 640, "height": 512}
    smuggled_doc["expected_polarity"] = "normal"
    smuggled_path = tmp_path / "smuggled_handoff.json"
    smuggled_path.write_text(json.dumps(smuggled_doc, ensure_ascii=False), encoding="utf-8")

    conflict_geom_spy = SpyHardwareSession()
    conflict_geom_spy.station = {"capture": {"width": 320, "height": 256}}
    with pytest.raises(DriftConfigError, match="物理尺寸"):
        build_drift_handlers(conflict_geom_spy)["drift.plan"](
            RunContext(),
            {
                "recipe_path": str(smuggled_path),
                "output_dir": str(tmp_path / "spy_smuggled_geom"),
            },
        )

    conflict_pol_spy = SpyHardwareSession()
    conflict_pol_spy.pixels_inverted = True
    with pytest.raises(DriftConfigError, match="物理极性"):
        build_drift_handlers(conflict_pol_spy)["drift.plan"](
            RunContext(),
            {
                "recipe_path": str(smuggled_path),
                "output_dir": str(tmp_path / "spy_smuggled_pol"),
            },
        )


def test_full_button_chain_class_ii_export_manual_edit_to_drift_5h_virtual_and_report(tmp_path):
    """End-to-end operator button test:
    Class-II review -> export JSON -> manual JSONC edit -> Drift import & preflight
    -> 35 C -> 20 C -> Bn -> verify Bn -> 5h virtual hold -> CSV & HTML report.
    """
    app = QApplication.instance() or QApplication([])
    drift_root = ROOT.parent / "ws1000-fpa-drift-flicker"
    assert validate_ws_project(drift_root)["ok"]

    # Step 1: Class-II Page 2 review & export JSON via real UI buttons
    c2_win = WsRunnerWindow(load_project(ROOT), simulation=True, project_dir=ROOT)
    c2_win.show()
    app.processEvents()
    c2_win.tab_widget.set_current_index(1)
    app.processEvents()
    c2_ctrls = {r.spec.id: r.widget for r in c2_win.bound_widgets}
    try:
        c2_ctrls["st_output_dir"].setText(str(tmp_path / "handoff_out"))
        c2_ctrls["st_review_btn"].click()
        assert c2_win.wait_for_idle(30000)
        assert not c2_win.last_report.error
        c2_ctrls["st_export_btn"].click()
        assert c2_win.wait_for_idle(30000)
        assert not c2_win.last_report.error
        exported_json = Path(c2_win.last_report.vars["handoff_saved_path"])
        assert exported_json.is_file()
    finally:
        c2_win.close()
        app.processEvents()

    # Step 2: TE manually edits the handoff file into a 5h virtual-clock experiment JSONC
    doc = json.loads(exported_json.read_text(encoding="utf-8"))
    doc["geometry"] = [64, 48]
    doc["work_points"][0]["gpol_mv"] = 1660
    doc["work_points"][0]["readout_mode"] = "IWR"
    doc["work_points"][1]["readout_mode"] = "ITR"
    doc.update(
        {
            "clock_source": "virtual",
            "duration_s": 18000.0,
            "slot_s": 3000.0,
            "preheat_s": 0.0,
            "bn_hold_s": 0.0,
            "calib_frames": 24,
            "sample_frames": 12,
            "discard": 2,
        }
    )
    lab_handoff = tmp_path / "lab_5h_handoff.jsonc"
    lab_handoff.write_text(
        "// Lab TE manual edit: 5h virtual run (6 slots x 3000s)\n"
        + json.dumps(doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Step 3: Open drift-flicker Runner window and click every real button in sequence
    df_win = WsRunnerWindow(load_project(drift_root), simulation=True, project_dir=drift_root)
    df_win.session.station = {"dut_id": "STATION-CHIP-99", "capture": {"width": 64, "height": 48}}
    df_win.session.pixels_inverted = False
    df_win.session.power_set_output(df_win._ctx, {"resource_id": "res_detector_power", "channel": 1, "enabled": True})
    df_win.show()
    app.processEvents()
    df_ctrls = {r.spec.id: r.widget for r in df_win.bound_widgets}
    try:
        df_out_dir = tmp_path / "drift_runs"
        df_ctrls["w_df_recipe_path"].setText(str(lab_handoff))
        df_ctrls["w_df_output_dir"].setText(str(df_out_dir))

        # 3a: Import & Preflight on Page 1
        df_ctrls["w_df_btn_import"].click()
        assert df_win.wait_for_idle(30000)
        assert not df_win.last_report.error, df_win.last_report.error

        # Verify 8-column workpoint confirmation table & visible SOP warnings in Page 1 preflight log
        table = df_ctrls["w_df_table_points"]
        headers = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
        assert headers == [
            "工作点",
            "温度 (°C)",
            "GPOL (V)",
            "积分时间 (μs)",
            "帧频 (Hz)",
            "模式",
            "来源",
            "状态",
        ]
        assert table.rowCount() == 6
        row_modes = {table.item(r, 5).text() for r in range(table.rowCount())}
        assert row_modes == {"IWR", "ITR"}
        assert all(table.item(r, 4).text() == "50" for r in range(table.rowCount()))
        assert all(table.item(r, 6).text() == "交接清单" for r in range(table.rowCount()))

        log_text = df_ctrls["w_df_log_preflight"].toPlainText()
        assert "器件编号差异" in log_text
        assert "尚未签批" in log_text

        # 3b: Page 2 sequential calibration buttons: 35 C -> 20 C -> Bn -> Verify Bn
        df_win.tab_widget.set_current_index(1)
        app.processEvents()
        for btn_id in ("w_df_btn_stage_35", "w_df_btn_stage_20", "w_df_btn_stage_bn", "w_df_btn_verify_bn"):
            df_ctrls[btn_id].click()
            assert df_win.wait_for_idle(30000)
            assert not df_win.last_report.error, f"{btn_id} failed: {df_win.last_report.error}"

        # 3c: Page 3 5h virtual long-run button
        df_win.tab_widget.set_current_index(2)
        app.processEvents()
        df_ctrls["w_df_btn_long_start"].click()
        assert df_win.wait_for_idle(60000)
        assert not df_win.last_report.error, df_win.last_report.error
        assert float(df_win.last_report.vars["drift_elapsed_s"]) == 18000.0
        assert int(df_win.last_report.vars["drift_committed_count"]) == 12

        # 3d: Page 4 CSV & HTML report export buttons
        df_win.tab_widget.set_current_index(3)
        app.processEvents()
        df_ctrls["w_df_btn_csv"].click()
        assert df_win.wait_for_idle(30000)
        assert not df_win.last_report.error, df_win.last_report.error
        csv_path = Path(df_win.last_report.vars["drift_csv_path"])
        assert csv_path.is_file()

        df_ctrls["w_df_btn_html"].click()
        assert df_win.wait_for_idle(30000)
        assert not df_win.last_report.error, df_win.last_report.error
        html_path = Path(df_win.last_report.vars["drift_html_path"])
        assert html_path.is_file()
        html_body = html_path.read_text(encoding="utf-8")
        assert "器件编号差异" in html_body
        assert "尚未签批" in html_body
    finally:
        df_win.close()
        app.processEvents()

