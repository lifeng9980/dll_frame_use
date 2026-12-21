"""``examples/ws1000-fpa-drift-flicker`` 样板工程回归（离屏、仿真、无硬件）。

覆盖四条主线：

1. **静态契约**——4 页签、1008 px 栅格无重叠、``validate_ws_project`` 零错误；
   每个页面按钮都绑定真实 ``drift.*`` 编排节点（长测三态按钮绑定 ``drift_action``），
   不是用前端假数据冒充；
2. **配方与预检**——导入实机/仿真配方后发布离散工作点、5 h 或 6 s 预算、只读预检结果，
   并按配方 ``polarity`` 锁定像素反转开关；
3. **35→20→Bn 独立验证**——两点标定 + 独立 Bn 复验各自产出真实序列，失败不会被静默吞掉；
4. **长测与归档**——``begin_hold`` + 分时槽循环、停止/继续走 RunContext 协作暂停，
   结束后导出 UTF-8-SIG CSV 与单文件离线 HTML（无脚本、无外链），run_* 目录不覆盖。

仿真数据仅用于验证流程/接口契约，测试从不把它表述为实机测量。
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import load_project
from ir_test_runner.context import RunContext
from ir_test_runner.engine import RunnerState
from ir_test_runner.project_tools import inspect_ws_project, validate_ws_project
from ir_test_runner.ws_runner_window import WsRunnerWindow

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "ws1000-fpa-drift-flicker"
SCRIPTS = EXAMPLE / "scripts"

TAB_TITLES = ("配方与预检", "35→20→Bn 独立验证", "长测监控", "全组比较与归档")
GRID_LEFT = 16
GRID_RIGHT = 1024
GRID_BOTTOM = 680


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _wait_until(predicate, *, timeout_s: float = 30.0, message: str) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def _load_script(name: str):
    import types

    path = SCRIPTS / f"{name}.py"
    module = types.ModuleType(f"df_{name}")
    module.__file__ = str(path)
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module


# --------------------------------------------------------------------------- static contract
def test_four_tabs_grid_and_zero_validation_errors() -> None:
    report = inspect_ws_project(EXAMPLE)
    assert [page["title"] for page in report["pages"]] == list(TAB_TITLES)
    for page in report["pages"]:
        for widget in page["widgets"]:
            assert widget["x"] >= GRID_LEFT
            assert widget["x"] + widget["w"] <= GRID_RIGHT
            assert widget["y"] + widget["h"] <= GRID_BOTTOM

    validation = validate_ws_project(EXAMPLE)
    assert validation["ok"] is True
    assert validation["errors"] == [], validation["errors"]
    # The only warnings are the service-published runtime sources (documented dynamic bindings).
    assert all("动态脚本来源" in warning or "数据源" in warning for warning in validation["warnings"])


def test_designer_registry_knows_the_drift_modules() -> None:
    """Designer palette/validation must share the runner drift.* ModuleSpec catalog."""
    from ir_test_designer.gui.ws_config_page import create_ws_module_registry

    registry = create_ws_module_registry()
    for module_id in (
        "drift.plan",
        "drift.preflight",
        "drift.calibrate",
        "drift.verify_bn",
        "drift.begin_hold",
        "drift.sample_slot",
        "drift.analyze",
        "drift.run",
        "drift.export_report",
    ):
        assert registry.has(module_id), module_id


def test_real_buttons_bind_drift_nodes_and_tristate_actions() -> None:
    report = inspect_ws_project(EXAMPLE)
    pages = {page["id"]: {w["id"]: w for w in page["widgets"]} for page in report["pages"]}
    flows = {flow["id"]: flow for flow in report["flows"]}

    recipe = pages["page_df_recipe"]
    assert recipe["w_df_btn_import"]["bind"]["flow_id"] == "flow_df_import_preflight"
    import_nodes = [n["module_id"] for n in flows["flow_df_import_preflight"]["nodes"]]
    assert import_nodes == ["drift.plan", "script.python", "drift.preflight", "script.python"]

    verify = pages["page_df_verify"]
    for stage, button_id in (("35", "w_df_btn_stage_35"), ("20", "w_df_btn_stage_20"), ("bn", "w_df_btn_stage_bn")):
        flow_id = verify[button_id]["bind"]["flow_id"]
        assert flow_id == f"flow_df_stage_{stage}"
        stage_flow = flows[flow_id]
        modules = [n["module_id"] for n in stage_flow["nodes"]]
        assert modules[:3] == ["drift.plan", "drift.preflight", "script.python"]
        assert "drift.calibrate" in [n["module_id"] for n in stage_flow["nodes"]]
        calibrate = next(n for n in stage_flow["nodes"] if n["module_id"] == "drift.calibrate")
        expected_stage = {"35": "high", "20": "low", "bn": "bn"}[stage]
        assert calibrate["params"]["stage"] == expected_stage
    assert verify["w_df_btn_verify_bn"]["bind"]["flow_id"] == "flow_df_verify_bn"
    assert "drift.verify_bn" in {n["module_id"] for n in flows["flow_df_verify_bn"]["nodes"]}

    long_page = pages["page_df_long"]
    assert long_page["w_df_btn_long_start"]["bind"]["flow_id"] == "flow_df_long_run"
    assert long_page["w_df_btn_pause"]["props"]["drift_action"] == "pause"
    assert long_page["w_df_btn_resume"]["props"]["drift_action"] == "resume"
    assert long_page["w_df_btn_stop_run"]["props"]["drift_action"] == "stop"
    assert long_page["w_df_btn_note"]["props"]["drift_action"] == "note"
    assert long_page["w_df_note"]["props"]["drift_note_input"] is True

    long_nodes = flows["flow_df_long_run"]["nodes"]
    modules = [n["module_id"] for n in long_nodes]
    assert modules == [
        "drift.plan",
        "drift.preflight",
        "script.python",
        "drift.begin_hold",
        "flow.loop",
        "script.python",
        "drift.export_report",
        "drift.export_report",
    ]
    loop = next(n for n in long_nodes if n["module_id"] == "flow.loop")
    assert [n["module_id"] for n in loop["children"]] == ["drift.sample_slot"]

    compare = pages["page_df_compare"]
    assert compare["w_df_btn_csv"]["bind"]["flow_id"] == "flow_df_export_csv"
    assert compare["w_df_btn_html"]["bind"]["flow_id"] == "flow_df_export_html"
    assert compare["w_df_table_all"]["bind"]["source"] == "drift_rows"
    assert compare["w_df_kpi_gap_hold"]["bind"]["source"] == "drift_gap_hold"
    assert compare["w_df_kpi_verdict_hold"]["bind"]["source"] == "drift_verdict_hold"
    assert compare["w_df_kpi_gap_bn"]["bind"]["source"] == "drift_gap_bn"
    assert compare["w_df_xy_hold"]["bind"]["source"] == "drift_series_hold"
    assert compare["w_df_xy4_bn"]["bind"]["source"] == "drift_series_bn"
    assert compare["w_df_table_group_summary"]["bind"]["source"] == "drift_group_summary"


def test_example_scripts_are_zero_qt_and_gap_math_is_explicit() -> None:
    for name in ("drift_recipe_polarity", "drift_group_gaps"):
        text = (SCRIPTS / f"{name}.py").read_text(encoding="utf-8")
        for forbidden in ("PySide6", "silx", "ir_test_designer.gui"):
            assert forbidden not in text

    polarity = _load_script("drift_recipe_polarity")
    result = polarity.run(None, {}, {"recipe_path": "recipe/drift_flicker.recipe.jsonc"})
    assert result["recipe_polarity"] == "normal"
    assert result["recipe_polarity_locked"] is True
    assert result["recipe_id"] == "ws1000-fpa-drift-flicker"

    gaps = _load_script("drift_group_gaps")
    verify_rows = [
        {"group": "35", "mean_dn": 5200.0, "rms_dn": 14.0, "status": "calibrated"},
        {"group": "20", "mean_dn": 3300.0, "rms_dn": 10.0, "status": "calibrated"},
    ]
    bn_rows = [
        {"bn_reference_dn": 10.0, "bn_residual_dn": 0.2, "bn_passed": True},
    ]
    series_hold = [
        {"mean_dn": 4200.0, "rms_dn": 12.0, "gap": -0.4},
        {"mean_dn": 4201.0, "rms_dn": 12.5, "gap": 0.2},
    ]
    out = gaps.run(
        None,
        {},
        {
            "rows": [{"group": "27.5", "mean_dn": 4201.0, "rms_dn": 12.5}],
            "verify_rows": verify_rows,
            "bn_rows": bn_rows,
            "series_hold": series_hold,
            "series_bn": [{"mean_dn": 10.0, "rms_dn": 0.2, "gap": None}],
            "min_samples": 1,
            "bn_abs_tolerance_dn": 0.75,
            "bn_rel_tolerance": 0.15,
        },
    )
    assert out["gap_hold"] == 0.2 and out["verdict_hold"] == "fail"
    assert out["gap_bn"] is not None and out["gap_bn"] < 0 and out["verdict_bn"] == "pass"
    summary = {row["group"]: row for row in out["drift_group_summary"]}
    assert set(summary) == {"35", "20", "27.5", "bn"}
    assert summary["27.5"]["max_gap"] == 0.2 and summary["27.5"]["verdict"] == "fail"
    assert summary["35"]["verdict"] == "pass"

    # No samples / no reference must stay invalid, never a fabricated 0 gap.
    empty = gaps.run(None, {}, {"rows": [], "verify_rows": [], "bn_rows": [], "series_hold": [], "series_bn": [], "min_samples": 1})
    assert empty["gap_hold"] is None and empty["verdict_hold"] == "invalid"
    assert empty["gap_bn"] is None and empty["verdict_bn"] == "invalid"

# --------------------------------------------------------------------------- simulated e2e
def _widgets(window: WsRunnerWindow) -> dict[str, object]:
    return {record.spec.id: record.widget for record in window.bound_widgets}


def _power_on(session) -> None:
    ctx = RunContext()
    for channel in (1,):
        session.power_set_output(
            ctx,
            {
                "resource_id": "res_detector_power",
                "channel": channel,
                "enabled": True,
                "voltage_v": 12.0,
                "current_limit_a": 2.0,
            },
        )


def test_recipe_preflight_calibration_long_run_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # a wrong cwd must never receive the exports
    app = _app()
    project = load_project(EXAMPLE)
    window = WsRunnerWindow(project, simulation=True, project_dir=EXAMPLE)
    output_dir = tmp_path / "drift_output"
    try:
        window.show()
        app.processEvents()
        _power_on(window.session)
        # Station truth for this regression: raw (non-inverted) polarity.  The recipe lock
        # then only verifies the lock, it does not mutate the station identity mid-session.
        window.session.set_pixels_inverted(False)
        window.session.runtime_vars["df_recipe_path"] = "recipe/drift_flicker.sim.recipe.jsonc"  # relative to project_dir, not cwd
        window.session.runtime_vars["df_output_dir"] = str(output_dir)

        # --- 1) recipe + preflight: real plan outputs, budget and recipe polarity lock
        window.run_flow("flow_df_import_preflight")
        assert window.wait_for_idle(30000), "预检流程未结束"
        report = window.last_report
        assert report is not None and report.state == RunnerState.COMPLETED, report.error
        values = report.vars
        assert values["drift_preflight_ok"] is True, values["drift_preflight_issues"]
        assert len(values["drift_work_points"]) == 12  # 3 temps × 2 GPOL × 2 Tint
        assert values["drift_budget_s"] == 6.0
        assert values["drift_slot_count"] == 3
        combos = {(row["gpol_v"], row["integration_us"]) for row in values["drift_work_points"]}
        assert combos == {(3.0, 3000), (3.0, 5000), (3.3, 3000), (3.3, 5000)}
        assert values["drift_clock_source"] == "virtual", "离线 sim 配方必须如实使用 virtual 时钟"
        assert values["recipe_polarity"] == "normal"
        assert values["recipe_polarity_locked"] is True
        check = window.pixel_invert_check
        assert check.isEnabled() is False
        assert check.isChecked() is False
        assert window.session.pixels_inverted is False
        assert "配方已锁定" in check.toolTip()

        # --- 2) three independent stage runs: 35 → 20 → Bn, each with its own verdict
        for flow_id, stage in (
            ("flow_df_stage_35", "high"),
            ("flow_df_stage_20", "low"),
            ("flow_df_stage_bn", "bn"),
        ):
            window.run_flow(flow_id)
            assert window.wait_for_idle(60000), f"{stage} 阶段流程未结束"
            stage_report = window.last_report
            assert stage_report is not None and stage_report.state == RunnerState.COMPLETED, stage_report.error
            assert stage_report.vars["drift_stage"] == stage
            assert stage_report.vars["drift_stage_complete"] is (stage == "bn")
            stage_rows = stage_report.vars["drift_verify_rows"]
            assert stage_rows, f"{stage} 阶段未产出标定行"
            expected_label = {"high": "35", "low": "20", "bn": "bn"}[stage]
            assert {row["group"] for row in stage_rows} == {expected_label}
            assert {round(row["temperature_c"], 1) for row in stage_rows} >= {20.0, 27.5, 35.0} if stage != "bn" else True
        final_stage = window.last_report
        assert final_stage.vars["drift_calibration_ok"] is True, final_stage.vars.get("drift_verify_failures")
        assert len(final_stage.vars["drift_calibration_ids"]) == 12  # 12 个工作点逐点索引（同组合共用 K/B）
        # 标定阶段已发布 35/Bn 序列；hold(27.5) 序列要等长测分时槽产生提交行。
        for key in ("drift_series_35", "drift_series_bn"):
            assert final_stage.vars[key], f"{key} 为空：独立 Bn 序列未发布"
        assert {row["group"] for row in final_stage.vars["drift_verify_rows"]} == {"bn"}

        # --- 3) long run (3 × 2 s slots) + CSV/HTML export in one real flow
        window.run_flow("flow_df_long_run")
        assert window.wait_for_idle(120000), "长测流程未结束"
        run = window.last_report
        assert run is not None and run.state == RunnerState.COMPLETED, run.error
        assert len(run.vars["drift_rows"]) == 12, "全组比较表应覆盖 3 温度 × 4 组合"
        hold_rows = [row for row in run.vars["drift_rows"] if row["group"] == "27.5"]
        assert len(hold_rows) == 4 and all(row["samples"] >= 1 for row in hold_rows)
        assert run.vars["drift_committed_count"] >= 4
        assert run.vars["drift_slot_index"] >= 0
        assert run.vars["drift_series_hold"], "hold(27.5) 逐槽序列未发布"
        # Finished-state display must match the run report (budget elapsed), while the last
        # sample instant is a separate, explicitly labelled KPI.
        assert run.vars["drift_elapsed_s"] == 6.0
        assert run.vars["drift_sampled_until_s"] == 4.0
        assert "预算 6s" in run.vars["drift_completion_note"]
        window._poll_live_values()
        app.processEvents()
        records = {record.spec.id: record for record in window.bound_widgets}
        assert records["w_df_kpi_elapsed"].value_label.text().strip() == "6 s"
        assert records["w_df_kpi_sampled_until"].value_label.text().strip() == "4 s"
        csv_path = Path(run.vars["drift_csv_path"])
        html_path = Path(run.vars["drift_html_path"])
        assert csv_path.is_file() and html_path.is_file(), (csv_path, html_path)
        assert output_dir.resolve() in csv_path.resolve().parents
        assert output_dir.resolve() in html_path.resolve().parents
        assert not (tmp_path / "output").exists(), "导出不得随启动 cwd 漂移"

        csv_bytes = csv_path.read_bytes()
        assert csv_bytes.startswith(b"\xef\xbb\xbf"), "CSV 必须为 UTF-8-SIG"
        header = csv_bytes.decode("utf-8-sig").splitlines()[0]
        for column in ("point_id", "group", "drift_dn_per_min", "flicker_index", "verdict", "clock_source"):
            assert column in header
        html_text = html_path.read_text(encoding="utf-8")
        assert "<script" not in html_text.lower()
        assert not re.search(r"https?://", html_text, re.IGNORECASE)
        assert "长测" in html_text or "drift" in html_text.lower()
        summary = run.vars["drift_group_summary"]
        assert {row["group"] for row in summary} == {"35", "20", "27.5", "bn"}
        hold_summary = next(row for row in summary if row["group"] == "27.5")
        assert hold_summary["samples"] > 0
        assert hold_summary["verdict"] in ("pass", "fail")
        bn_summary = next(row for row in summary if row["group"] == "bn")
        assert bn_summary["verdict"] in ("pass", "fail")
    finally:
        window.close()
        app.processEvents()


def test_long_run_pause_note_resume_uses_real_safe_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pause/continue + operator note on the real drift flow (not a UI-only stub)."""
    monkeypatch.chdir(tmp_path)
    app = _app()
    project = load_project(EXAMPLE)
    window = WsRunnerWindow(project, simulation=True, project_dir=EXAMPLE)
    output_dir = tmp_path / "drift_pause_output"
    try:
        window.show()
        app.processEvents()
        _power_on(window.session)
        window.session.set_pixels_inverted(False)
        window.session.runtime_vars["df_recipe_path"] = "recipe/drift_flicker.sim.recipe.jsonc"  # relative to project_dir, not cwd
        window.session.runtime_vars["df_output_dir"] = str(output_dir)
        window.run_flow("flow_df_import_preflight")
        assert window.wait_for_idle(30000)
        for flow_id in ("flow_df_stage_35", "flow_df_stage_20", "flow_df_stage_bn"):
            window.run_flow(flow_id)
            assert window.wait_for_idle(60000)

        window.run_flow("flow_df_long_run")
        _wait_until(
            lambda: window._ctx is not None
            and window._ctx.get_var("drift_state") in ("running", "paused"),
            timeout_s=30.0,
            message="长测未启动",
        )
        # --- pause: cooperative, honoured at the next safe boundary
        widgets = _widgets(window)
        widgets["w_df_btn_pause"].click()
        assert window._ctx.pause_state().requested is True
        window._poll_live_values()
        app.processEvents()
        assert "长测已暂停" in window.status_label.toolTip()

        # --- note: queued for the service; drained after resume at a safe boundary
        note_text = "27.5 °C 第 1 槽出现瞬时条纹，记录待复核"
        widgets["w_df_note"].setText(note_text)
        widgets["w_df_btn_note"].click()
        requests = window._ctx.get_var("drift_note_requests")
        assert requests and requests[-1]["text"] == note_text

        widgets["w_df_btn_resume"].click()
        assert window._ctx.pause_state().requested is False
        assert window.wait_for_idle(120000), "继续后长测未结束"
        report = window.last_report
        assert report is not None and report.state == RunnerState.COMPLETED, report.error
        notes = report.vars.get("drift_notes") or []
        assert any("[操作员备注]" in str(item.get("message") or "") and note_text in str(item.get("message")) for item in notes), notes
        html_text = Path(report.vars["drift_html_path"]).read_text(encoding="utf-8")
        assert note_text in html_text, "备注未进入离线 HTML 导出"
        assert not report.vars.get("drift_note_requests"), "已落盘的备注队列应被服务清空"
    finally:
        window.close()
        app.processEvents()


def test_failed_preflight_is_red_failed_and_never_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read-only preflight must FAIL the flow and publish drift_state=failed."""
    monkeypatch.chdir(tmp_path)
    app = _app()
    project = load_project(EXAMPLE)
    window = WsRunnerWindow(project, simulation=True, project_dir=EXAMPLE)
    try:
        window.show()
        app.processEvents()
        # No power-on: the simulated power channel is off, so preflight must fail honestly.
        window.session.set_pixels_inverted(False)
        window.session.runtime_vars["df_recipe_path"] = "recipe/drift_flicker.sim.recipe.jsonc"  # relative to project_dir, not cwd
        window.session.runtime_vars["df_output_dir"] = str(tmp_path / "failed_preflight")
        window.run_flow("flow_df_import_preflight")
        assert window.wait_for_idle(30000)
        report = window.last_report
        assert report is not None and report.state == RunnerState.FAILED, report.state
        assert "预检未通过" in report.error
        assert report.vars.get("drift_state") == "failed"
        assert report.vars.get("drift_preflight_ok") is False
        assert report.vars.get("drift_preflight_issues")
        records = {record.spec.id: record for record in window.bound_widgets}
        preflight_record = records["w_df_kpi_preflight"]
        assert preflight_record.value_label is not None
        assert preflight_record.value_label.text().strip() == "否"
        assert "失败" in window.status_label.toolTip()
        assert "完成" not in window.status_label.toolTip()
        # The preflight LED must not turn green/ok on failure.
        led = _widgets(window)["w_df_led_preflight"]
        state_fn = getattr(led, "state", None)
        assert (state_fn() if callable(state_fn) else "") not in ("ok", "green")
    finally:
        window.close()
        app.processEvents()


def test_recipe_polarity_change_keeps_the_plan_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Locking a different recipe polarity must not look like a new plan to the service."""
    monkeypatch.chdir(tmp_path)
    app = _app()
    project = load_project(EXAMPLE)
    window = WsRunnerWindow(project, simulation=True, project_dir=EXAMPLE)
    try:
        window.show()
        app.processEvents()
        _power_on(window.session)
        assert window.session.pixels_inverted is True  # station default before the recipe
        window.session.runtime_vars["df_recipe_path"] = "recipe/drift_flicker.sim.recipe.jsonc"
        window.session.runtime_vars["df_output_dir"] = str(tmp_path / "polarity_output")

        window.run_flow("flow_df_import_preflight")
        assert window.wait_for_idle(30000)
        assert window.last_report.state == RunnerState.COMPLETED, window.last_report.error
        assert window.session.pixels_inverted is False
        assert window.pixel_invert_check.isChecked() is False
        assert window.pixel_invert_check.isEnabled() is False

        # The next stage must still match the same plan (identity is not part of the fingerprint).
        window.run_flow("flow_df_stage_35")
        assert window.wait_for_idle(60000)
        assert window.last_report.state == RunnerState.COMPLETED, window.last_report.error
        assert "计划" not in window.last_report.error
        assert window.session.pixels_inverted is False
    finally:
        window.close()
        app.processEvents()


def test_warmup_trial_ten_virtual_slots(tmp_path: Path) -> None:
    app = _app()
    window = WsRunnerWindow(load_project(EXAMPLE), simulation=True, project_dir=EXAMPLE)
    try:
        window.show()
        app.processEvents()
        _power_on(window.session)
        window.session.set_pixels_inverted(False)
        window.session.runtime_vars.update(
            df_recipe_path="recipe/warmup_10x100.sim.recipe.jsonc",
            df_output_dir=str(tmp_path),
        )
        for flow in ("flow_df_import_preflight", "flow_df_stage_35", "flow_df_stage_20",
                     "flow_df_stage_bn", "flow_df_long_run"):
            window.run_flow(flow)
            assert window.wait_for_idle(120000), flow
            assert window.last_report.state == RunnerState.COMPLETED, window.last_report.error
        result = window.last_report.vars
        assert result["drift_committed_count"] == 10
        assert result["drift_sampled_until_s"] == 1080
        assert result["drift_elapsed_s"] == 1200
        assert result["drift_missed_slots"] == 0
    finally:
        window.close()
        app.processEvents()
