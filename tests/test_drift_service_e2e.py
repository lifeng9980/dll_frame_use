"""Virtual-time drift service E2E: 5 h budget, recovery, faults, exports, bounded memory."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import threading
import time

import numpy as np
import pytest

from ir_test_designer.core.project import FlowNodeSpec, new_default_project
from ir_test_runner.context import CriticalFaultError, RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession
from ir_test_runner.drift_modules import build_drift_handlers, register_drift_modules
from ir_test_runner.drift_service import (
    BatchEvidence,
    DriftCalibrationError,
    DriftConfigError,
    DriftHooks,
    DriftPlan,
    DriftService,
    DriftStateError,
    DriftWorkPoint,
    PowerEvidence,
    TemperatureEvidence,
    VirtualClock,
    build_service_clock,
)
from ir_test_runner.engine import RunnerEngine, RunnerState


def _plan(
    *,
    duration_s: float = 18000.0,
    slot_s: float = 300.0,
    gpols: tuple[float, ...] = (0.0, 1.5),
    frames: int = 6,
    calib_frames: int = 8,
    **overrides: object,
) -> DriftPlan:
    plan = DriftPlan.create(
        duration_s=duration_s,
        slot_s=slot_s,
        gpol_values=gpols,
        frames=frames,
        calib_frames=calib_frames,
        discard=1,
        preheat_s=0.0,
        clock_source="virtual",
    )
    points = tuple(
        replace(point, height=24, width=32) for point in plan.work_points
    )
    return replace(plan, work_points=points, **overrides)


def _service(tmp_path: Path, plan: DriftPlan | None = None, **kwargs: object) -> DriftService:
    return DriftService(
        plan or _plan(),
        output_dir=tmp_path,
        create_run_subdir=False,
        **kwargs,
    )


def test_virtual_five_hour_end_to_end(tmp_path: Path) -> None:
    plan = _plan(max_calibration_maps=2)
    service = _service(tmp_path, plan)
    started = time.monotonic()
    result = service.run()
    assert time.monotonic() - started < 60
    assert plan.slot_count == 60
    assert result.state == "finished"
    assert result.committed_points == 60 * len(plan.hold_points)
    assert result.missed_slots == 0
    assert result.elapsed_s >= 59 * plan.slot_s
    assert result.clock_source == "virtual"
    assert set(result.exports) == {"csv", "html"}
    for path in result.exports.values():
        assert Path(path).exists()
    rows = service.ui_rows()
    hold_rows = [row for row in rows if row["samples"] > 0]
    assert len(hold_rows) == len(plan.hold_points)
    assert all(row["samples"] == 60 for row in hold_rows)
    assert all(row["clock_source"] == "virtual" for row in hold_rows)
    # Bounded memory: only summary rows are kept, maps use the configured LRU.
    assert len(service._maps) <= plan.max_calibration_maps
    assert service._rows.maxlen == plan.max_rows_in_memory
    for row in service.journal.rows:
        assert isinstance(row.get("frames"), int)
        assert not isinstance(row.get("mean_dn"), list)
        assert "frames_stack" not in row
    first = service.journal.rows[0]
    assert first["sampled_at"].startswith("2026-01-01T")
    from ir_test_runner.drift_service import _drift_metrics_api

    notes = " ".join(row["note"] for row in rows)
    if _drift_metrics_api() is None:
        assert "临时定义" in notes
    else:
        assert "临时定义" not in notes


def test_same_batch_analyzes_all_matching_points_once(tmp_path: Path) -> None:
    low_a = DriftWorkPoint("low-a", 20.0, 0.0, 0, frames=4, discard=1, height=4, width=4)
    low_b = DriftWorkPoint("low-b", 20.0, 0.0, 0, frames=4, discard=1, height=4, width=4)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=1, height=4, width=4)
    plan = DriftPlan(
        work_points=(high, low_a, low_b),
        duration_s=600.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=1,
        preheat_s=0.0,
        clock_source="virtual",
    ).normalized()
    calls: list[tuple[str, int]] = []

    def acquire(point, _plan, slot, _ctx):  # noqa: ANN001
        calls.append((point.point_id, int(slot)))
        base = 4000.0 if slot == -1 else 3200.0
        count = 6 if slot < 0 else 4
        rng = np.random.default_rng(len(calls) + slot + 5)
        frames = rng.normal(base, 5.0, (count, 4, 4)).astype("float32")
        return BatchEvidence(
            frames=frames,
            batch_ref=f"batch-{len(calls)}",
            source="test",
            frames_count=count,
            shape=frames.shape,
        )

    hooks = DriftHooks(
        confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5),
        set_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        read_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        acquire=acquire,
    )
    service = DriftService(plan, output_dir=tmp_path, create_run_subdir=False, hooks=hooks)
    result = service.run()
    assert result.state == "finished"
    # one calibration group => high + low + verify = 3 acquisitions, then 1 per slot.
    assert len(calls) == 3 + 2
    for slot in (0, 1):
        slot_rows = [
            row for row in service.journal.rows if row["slot_index"] == slot
        ]
        assert len(slot_rows) == 2
        assert len({row["batch_ref"] for row in slot_rows}) == 1
    assert [call[1] for call in calls if call[1] >= 0] == [0, 1]


def test_pause_across_slots_is_recorded_not_backfilled(tmp_path: Path) -> None:
    clock = VirtualClock()
    service = _service(tmp_path, _plan(duration_s=900.0, slot_s=300.0), clock=clock)
    service.preflight()
    service.calibrate(soak=False)
    service.begin_hold(soak=False)
    hold_start = service._hold_start_epoch
    assert hold_start is not None
    assert service.pause() is True
    clock.advance(700.0)
    assert service.resume() is True
    outcome = service.sample_slot(wait=True)
    assert outcome["slot_index"] == 2
    assert outcome["late_by_s"] >= 100.0
    assert [item["slot_index"] for item in service.journal.missed] == [0, 1]
    assert service.journal.next_slot == 3
    assert not service.journal.rows_for_slot(0)
    assert not service.journal.rows_for_slot(1)
    assert len(service.journal.rows_for_slot(2)) == len(service.plan.hold_points)


def test_partial_multi_point_slot_is_reconciled_as_missed(tmp_path: Path) -> None:
    service = _service(tmp_path, _plan(duration_s=300.0, slot_s=300.0))
    service.preflight()
    service.calibrate(soak=False)
    service.begin_hold(soak=False)
    first = service.plan.hold_points[0]
    row = service._point_row(first, None, None, 0, status="committed")
    service.journal.append_point_row(row)
    assert service.journal.next_slot == 0  # per-point commit did not close the slot
    reconciled = service._reconcile_partial_slot()
    assert reconciled == len(service.plan.hold_points) - 1
    slot_rows = service.journal.rows_for_slot(0)
    assert any(item["status"] == "missed" for item in slot_rows)
    assert service.journal.next_slot == 1
    outcome = service.sample_slot(wait=False)
    assert outcome["slot_index"] == 1


def test_missing_calibration_blocks_monitoring(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.preflight()
    with pytest.raises((DriftCalibrationError, DriftStateError, CriticalFaultError)):
        service.begin_hold(soak=False)
    assert service.state == "failed"


def test_bn_failure_blocks_monitoring(tmp_path: Path) -> None:
    plan = _plan(bn_abs_tolerance_dn=0.0, bn_rel_tolerance=0.0)
    service = _service(tmp_path, plan)
    service.preflight()
    with pytest.raises(CriticalFaultError):
        service.calibrate(soak=False)
    records = service.calibration_index.records
    assert records and all(record["bn_passed"] is False for record in records)
    with pytest.raises((DriftCalibrationError, DriftStateError)):
        service.begin_hold(soak=False)


def test_commit_failure_keeps_previous_atomic_row_and_blocks(tmp_path: Path) -> None:
    service = _service(tmp_path, _plan(duration_s=300.0, slot_s=300.0))
    service.preflight()
    service.calibrate(soak=False)
    service.begin_hold(soak=False)
    journal = service.journal
    original = journal._write_text
    calls = {"count": 0}

    def flaky(path: Path, text: str) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise OSError(28, "No space left on device")
        original(path, text)

    journal._write_text = flaky
    with pytest.raises(CriticalFaultError):
        service.sample_slot(wait=False)
    assert service.state == "failed"
    payload = json.loads(journal.path.read_text(encoding="utf-8"))
    assert len(payload["rows"]) == 1
    assert payload["rows"][0]["status"] == "committed"
    with pytest.raises(DriftStateError):
        service.sample_slot(wait=False)


def test_wrong_plan_resume_is_refused(tmp_path: Path) -> None:
    plan = _plan(duration_s=300.0, slot_s=300.0)
    service = _service(tmp_path, plan)
    service.run()
    assert service.journal.path.exists()
    from ir_test_runner.drift_service import DriftJournal

    changed = replace(service.plan, duration_s=600.0)
    with pytest.raises(DriftConfigError, match="指纹|不一致"):
        DriftJournal.load(service.journal.path, changed)


class _StrictSession:
    mode = "hardware"
    strict_hardware = True
    clock_source = "virtual"


def test_strict_hardware_clock_is_wall(monkeypatch) -> None:  # noqa: ANN001
    plan = replace(_plan(), clock_source="auto")
    clock = build_service_clock(plan, session=_StrictSession())
    assert clock.source == "wall" and clock.reason == "strict_hardware_auto"
    with pytest.raises(DriftConfigError, match="virtual"):
        build_service_clock(replace(plan, clock_source="virtual"), session=_StrictSession())


def test_exports_are_utf8_bom_offline_and_never_overwrite(tmp_path: Path) -> None:
    service = _service(tmp_path, _plan(duration_s=300.0, slot_s=300.0))
    service.run()
    first_csv = service.export_csv()
    second_csv = service.export_csv()
    first_html = service.export_html(notes=["操作员备注 & <script>alert(1)</script>"])
    second_html = service.export_html()
    assert first_csv != second_csv and Path(second_csv).exists()
    assert first_html != second_html and Path(second_html).exists()
    csv_bytes = Path(second_csv).read_bytes()
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    html = Path(first_html).read_text(encoding="utf-8")
    assert "<script" not in html.lower()
    assert "http" not in html
    assert "生成时间" in html
    assert "&lt;script&gt;" in html


def test_engine_flow_pause_resume_and_finish(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    session.pixels_inverted = False
    session.power_set_output(RunContext(), {"enabled": True, "channel": 1})
    project = new_default_project("drift-flow")
    params = {
        "recipe_id": "flow",
        "output_dir": str(tmp_path / "output"),
        "high_c": 35.0,
        "low_c": 20.0,
        "hold_c": 20.0,
        "duration_s": 600.0,
        "slot_s": 300.0,
        "preheat_s": 0.0,
        "gpol_values": "0,1.5",
        "frames": 6,
        "calib_frames": 8,
        "discard": 1,
        "clock_source": "virtual",
        "drift_limit_dn_per_min": 1000.0,
        "flicker_limit": 10.0,
    }
    slot_node = FlowNodeSpec(
        id="slot", module_id="drift.sample_slot", name="slot", params=params
    )
    loop = FlowNodeSpec(
        id="loop",
        module_id="flow.loop",
        name="5h slots",
        params={"mode": "count", "count": 2, "var_name": "i"},
        children=[slot_node],
    )
    project.flows[0].nodes = [
        FlowNodeSpec(id="plan", module_id="drift.plan", name="plan", params=params),
        FlowNodeSpec(id="pre", module_id="drift.preflight", name="pre", params=params),
        FlowNodeSpec(id="cal", module_id="drift.calibrate", name="cal", params=params),
        FlowNodeSpec(id="hold", module_id="drift.begin_hold", name="hold", params=params),
        loop,
        FlowNodeSpec(
            id="export", module_id="drift.export_report", name="export",
            params={**params, "format": "html"},
        ),
    ]
    from ir_test_runner.direct_hardware import create_runner_registry

    registry = create_runner_registry()
    register_drift_modules(registry)
    engine = RunnerEngine(
        registry=registry,
        handlers=build_drift_handlers(session),
        project_dir=tmp_path,
    )

    # Pause before run, then resume from the operator thread: the engine parks first.
    from ir_test_runner.context import RunContext as _Ctx

    ctx = _Ctx(initial_vars={"project_dir": str(tmp_path)})
    ctx.request_pause("operator")
    holder: dict[str, object] = {}
    worker = threading.Thread(target=lambda: holder.setdefault("report", engine.run(project, ctx=ctx)))
    worker.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not engine.pause_state().active:
        time.sleep(0.01)
    assert engine.pause_state().active is True
    assert ctx.resume() is True
    worker.join(30)
    report = holder["report"]
    assert report.state is RunnerState.COMPLETED, report.error
    assert ctx.get_var("drift_state") == "finished"
    assert ctx.get_var("drift_committed_count") == 4  # 2 slots × 2 hold points
    rows = ctx.get_var("drift_rows")
    assert len([row for row in rows if row["samples"] > 0]) == 2
    assert Path(ctx.get_var("drift_output_dir")).exists()


def test_finished_run_is_reused_for_export_after_service_drop(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    session.pixels_inverted = False
    session.power_set_output(RunContext(), {"enabled": True, "channel": 1})
    table = build_drift_handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = {
        "recipe_id": "export-reuse",
        "output_dir": str(tmp_path / "out"),
        "high_c": 35.0,
        "low_c": 20.0,
        "hold_c": 20.0,
        "duration_s": 300.0,
        "slot_s": 300.0,
        "preheat_s": 0.0,
        "gpol_values": "0,1.5",
        "frames": 6,
        "calib_frames": 8,
        "discard": 1,
        "clock_source": "virtual",
        "drift_limit_dn_per_min": 1000.0,
        "flicker_limit": 10.0,
    }
    for name in ("drift.plan", "drift.preflight", "drift.calibrate", "drift.begin_hold"):
        table[name](ctx, params)
    table["drift.sample_slot"](ctx, params)
    first = table["drift.export_report"](ctx, {**params, "format": "html"})
    assert first["row_count"] > 0
    # Simulate the page-4 export button running in a fresh session / after app restart.
    delattr(session, "_drift_service")
    second = table["drift.export_report"](ctx, {**params, "format": "html"})
    assert second["row_count"] == first["row_count"]
    assert Path(second["path"]).parent == Path(first["path"]).parent
    second_html = Path(second["path"]).read_text(encoding="utf-8")
    assert "<table" in second_html and "low_T20" in second_html


def test_saturation_guard_fails_instead_of_silent_pass(tmp_path: Path) -> None:
    plan = _plan(duration_s=900.0, slot_s=300.0, gpols=(0.0,), saturation_guard_ratio=0.5)
    points = tuple(
        replace(point, mean_dn=60000.0, noise_sigma_dn=5.0) for point in plan.work_points
    )
    plan = replace(plan, work_points=points)
    service = _service(tmp_path, plan)
    result = service.run()
    assert result.state == "finished"
    hold_rows = [row for row in service.ui_rows() if row["samples"] > 0]
    assert hold_rows
    for row in hold_rows:
        assert row["verdict"] == "fail"
        assert row["saturation_gap"] is not None and row["saturation_gap"] > 0
        assert "阱填充率" in row["note"]


def test_series_has_explicit_low_and_hold_keys(tmp_path: Path) -> None:
    plan = _plan(duration_s=600.0, slot_s=300.0, gpols=(0.0, 1.5))
    plan = replace(plan, hold_c=27.5)
    # plan.create generated hold points at low_c; move the low points to hold 27.5.
    points = tuple(
        replace(point, temperature_c=27.5) if abs(point.temperature_c - 20.0) < 1e-9 else point
        for point in plan.work_points
    )
    plan = replace(plan, work_points=points)
    service = _service(tmp_path, plan)
    result = service.run()
    assert result.state == "finished"
    series = service.series()
    assert set(series) == {"35", "20", "hold", "bn"}
    assert series["20"] and all(row["slot_index"] == -1 for row in series["20"])
    assert series["hold"] and all(row["slot_index"] >= 0 for row in series["hold"])
    assert {row["group"] for row in service.ui_rows() if row["samples"] > 0} == {"27.5"}


def test_calibration_key_is_identity_isolated() -> None:
    plan = _plan()
    point = plan.hold_points[0]
    normal = replace(plan, identity={"mode": "simulation", "polarity": "normal"})
    inverted = replace(plan, identity={"mode": "simulation", "polarity": "inverted"})
    assert point.calibration_key(normal) != point.calibration_key(inverted)
    assert point.calibration_key(normal) == point.calibration_key(
        replace(normal, identity={"mode": "simulation", "polarity": "normal"})
    )


def test_journal_carries_formal_metric_fields(tmp_path: Path) -> None:
    service = _service(tmp_path, _plan(duration_s=300.0, slot_s=300.0))
    result = service.run()
    assert result.state == "finished"
    row = next(row for row in service.journal.rows if row["status"] == "committed")
    assert row["metrics_source"] == "drift_metrics"
    assert row["noise3d_org"]["sigma_t_dn"] is not None
    assert row["noise3d_nuc"]["sigma_vh_dn"] is not None
    assert row["netd_mk"] is not None and row["netd_mk"] > 0
    assert row["blind"]["total_bad_count"] is not None
    assert row["flicker_org"]["pre_spatial_flicker_count"] is not None
    assert row["flicker_nuc"]["post_spatial_flicker_count"] is not None
    assert "metrics_noise3d_org_sigma_t_dn" in row


def test_operator_stop_keeps_stopped_state_in_journal(tmp_path: Path) -> None:
    service = _service(tmp_path, _plan(duration_s=600.0, slot_s=300.0))
    service.preflight()
    service.calibrate(soak=False)
    service.begin_hold(soak=False)
    ctx = RunContext()
    service.sample_slot(ctx, wait=False)
    ctx.request_cancel()
    service.complete(ctx)
    assert service.state == "stopped"
    assert service.journal.data["state"] == "stopped"
    assert "操作员停止" in service.journal.data["error"]
    assert ctx.get_var("drift_stopped") is True
    assert ctx.get_var("drift_state") == "stopped"
    assert ctx.get_var("drift_completion_note")
    assert ctx.get_var("drift_coverage_s") == 600.0


def test_independent_low_batch_rebiases_per_pixel_offsets(tmp_path: Path) -> None:
    from ir_test_runner.drift_service import analyze_same_batch

    low = DriftWorkPoint("low", 20.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    plan = DriftPlan(
        work_points=(high, low),
        duration_s=300.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=0,
        preheat_s=0.0,
        clock_source="virtual",
        persist_calibration_maps=True,
        bn_spatial_tolerance_dn=5.0,
    ).normalized()
    offset10 = np.zeros((8, 8), dtype="float64")
    offset10[:, ::2] = 10.0
    offset10[:, 1::2] = -10.0
    offset100 = offset10 * 10.0
    state = {"bad_verify": False}
    hold_batch: list[Any] = []

    def acquire(point, _plan, slot, _ctx):  # noqa: ANN001
        count = 6 if slot < 0 else 4
        base = 5000.0 if slot == -1 else 3200.0
        rng = np.random.default_rng(100 + slot)
        frames = base + rng.normal(0.0, 2.0, (count, 8, 8))
        if slot == -3:
            frames = frames + offset10  # independent 20 °C offset batch used for re-bias
        elif slot == -4:
            frames = frames + (offset100 if state["bad_verify"] else offset10)
        elif slot >= 0:
            frames = frames + offset10
            hold_batch.append(frames)
        return BatchEvidence(
            frames=frames,
            batch_ref=f"b{slot}-{len(hold_batch)}",
            source="test",
            frames_count=count,
            shape=frames.shape,
        )

    hooks = DriftHooks(
        confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5),
        set_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        read_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        acquire=acquire,
    )
    service = DriftService(plan, output_dir=tmp_path, create_run_subdir=False, hooks=hooks)
    result = service.run()
    assert result.state == "finished", result.error
    record = service.calibration_index.find(low)
    assert record is not None
    assert record["bias_source"] == "verify_batch_per_pixel"
    assert record["maps_file"]
    maps_path = tmp_path / record["maps_file"]
    maps_before = maps_path.read_bytes()
    hold_row = next(row for row in service.journal.rows if row["status"] == "committed")
    assert hold_row["nuc_applied"] is True
    assert hold_row["spatial_rms_dn"] < 4.0
    raw_rows, _stats = analyze_same_batch(hold_batch[0], (low,), nuc_by_point={})
    assert raw_rows[0].spatial_rms_dn > 6.0
    normal = service.verify_bn()
    assert normal["passed"] is True
    assert maps_path.read_bytes() == maps_before
    state["bad_verify"] = True
    with pytest.raises(CriticalFaultError):
        service.verify_bn()
    assert maps_path.read_bytes() == maps_before
    updated = service.calibration_index.find(low)
    assert updated is not None and updated.get("last_verify_spatial_passed") is False
    assert updated.get("bn_passed") is True


def test_single_bad_calibration_pixel_is_masked_everywhere(tmp_path: Path) -> None:
    low = DriftWorkPoint("low", 20.0, 0.0, 0, frames=4, discard=0, height=16, width=16)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=0, height=16, width=16)
    plan = DriftPlan(
        work_points=(high, low),
        duration_s=300.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=0,
        preheat_s=0.0,
        clock_source="virtual",
        persist_calibration_maps=True,
    ).normalized()

    def acquire(point, _plan, slot, _ctx):  # noqa: ANN001
        count = 6 if slot < 0 else 4
        base = 5000.0 if slot == -1 else 3200.0
        rng = np.random.default_rng(7 + slot)
        frames = base + rng.normal(0.0, 1.0, (count, 16, 16))
        if slot == -1:
            frames[:, 0, 0] = 65000.0  # high-temperature saturated pixel, low stays normal
        return BatchEvidence(
            frames=frames,
            batch_ref=f"s{slot}",
            source="test",
            frames_count=count,
            shape=frames.shape,
        )

    hooks = DriftHooks(
        confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5),
        set_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        read_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        acquire=acquire,
    )
    service = DriftService(plan, output_dir=tmp_path, create_run_subdir=False, hooks=hooks)
    result = service.run()
    assert result.state == "finished", result.error
    record = service.calibration_index.find(low)
    assert record is not None and record["maps_file"]
    mask = service._calibration_valid_mask(low)
    assert mask is not None and bool(mask[0, 0]) is False and bool(mask[1, 1]) is True
    row = next(row for row in service.journal.rows if row["status"] == "committed")
    assert row["valid_pixels"] == 255
    assert row["effective_pixel_ratio"] < 1.0
    assert row["netd_mk"] is not None and row["netd_mk"] > 0
    assert row["noise3d_org"]["sigma_t_dn"] is not None
    assert row["noise3d_nuc"]["sigma_vh_dn"] is not None
    assert row["blind"]["total_bad_count"] >= 1
    assert row["blind"]["total_bad_rate"] > 0
    # Reopened service loads the same mask from the npz, not an all-ones fallback.
    reopened = DriftService.resume_from(service.journal.path, hooks=hooks)
    reopened._maps.clear()
    reopened._map_masks.clear()
    reloaded = reopened._calibration_valid_mask(low)
    assert reloaded is not None and bool(reloaded[0, 0]) is False


# --------------------------------------------------------------------------- PR4 nearstate / e2e


def test_zero_response_calibration_fails_closed(tmp_path: Path) -> None:
    low = DriftWorkPoint("low", 20.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    plan = DriftPlan(
        work_points=(high, low),
        duration_s=300.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=0,
        preheat_s=0.0,
        clock_source="virtual",
    ).normalized()
    calls: list[int] = []

    def acquire(point, _plan, slot, _ctx):  # noqa: ANN001
        calls.append(int(slot))
        rng = np.random.default_rng(1)
        frames = (1000.0 + rng.normal(0.0, 1.0, (6, 8, 8))).astype("float32")
        return BatchEvidence(
            frames=frames,
            batch_ref=f"zero-{len(calls)}",
            source="test",
            frames_count=6,
            shape=frames.shape,
        )

    hooks = DriftHooks(
        confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5),
        set_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        read_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        acquire=acquire,
    )
    service = DriftService(plan, output_dir=tmp_path, create_run_subdir=False, hooks=hooks)
    service.preflight()
    with pytest.raises((CriticalFaultError, DriftCalibrationError)):
        service.calibrate(soak=False)
    assert service.state == "failed"
    with pytest.raises((DriftStateError, DriftCalibrationError)):
        service.begin_hold(soak=False)


def test_nearstate_mask_polarity_reference_images_and_cache_reload(tmp_path: Path) -> None:
    low = DriftWorkPoint("low", 20.0, 0.0, 0, frames=4, discard=0, height=16, width=16)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=0, height=16, width=16)
    plan = DriftPlan(
        work_points=(high, low),
        duration_s=300.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=0,
        preheat_s=0.0,
        clock_source="virtual",
        persist_calibration_maps=True,
        max_calibration_maps=1,
    ).normalized()

    holder = type("_Holder", (), {"mode": "simulation", "strict_hardware": False, "clock_source": "virtual", "_batches": {}})()

    def acquire(point, _plan, slot, _ctx):  # noqa: ANN001
        count = 6 if slot < 0 else 4
        base = 5000.0 if slot == -1 else 3200.0
        rng = np.random.default_rng(70 + slot)
        frames = base + rng.normal(0.0, 1.0, (count, 16, 16))
        if slot == -1:
            frames[:, 0, 0] = 65000.0
        ref = f"polarity-{slot}"
        holder._batches[ref] = frames
        return BatchEvidence(
            frames=frames,
            batch_ref=ref,
            source="test",
            frames_count=count,
            shape=frames.shape,
        )

    hooks = DriftHooks(
        confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5),
        set_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        read_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        acquire=acquire,
    )
    service = DriftService(plan, output_dir=tmp_path, create_run_subdir=False, hooks=hooks)
    service.session = holder
    result = service.run()
    assert result.state == "finished", result.error
    valid_mask = service._calibration_valid_mask(low)
    assert valid_mask is not None and bool(valid_mask[0, 0]) is False
    committed = next(row for row in service.journal.rows if row["status"] == "committed")

    # Near-state auto mask must invert calibration's True=valid into nonzero=blind.
    expected_valid = int(np.asarray(valid_mask, dtype=bool).sum())
    expected_blind = 16 * 16 - expected_valid
    assert expected_blind >= 1
    ns = service.nearstate_report(batch_ref=committed["batch_ref"], point_id=low.point_id)
    assert ns["blind_pixels"] == expected_blind
    assert ns["valid_pixels"] == expected_valid == committed["valid_pixels"]
    assert ns["mask_polarity"] == "calibration_valid_inverted_to_blind"
    assert ns["batch_view"]["batch_ref"] == committed["batch_ref"]
    assert "frames" not in ns["batch_view"]

    # Same batch view is read-only and never resamples or embeds the stack in trace.
    from ir_test_runner.drift_service import DriftBatchMismatch
    wrong = high if committed["point_id"] == low.point_id else low
    with pytest.raises(DriftBatchMismatch):
        service.current_batch_view(committed["batch_ref"], wrong.point_id)
    view = service.current_batch_view(committed["batch_ref"], committed["point_id"])
    from ir_test_runner.drift_modules import build_drift_handlers
    from ir_test_runner.context import RunContext
    holder._drift_service = service
    check = build_drift_handlers(holder)["drift.nearstate_check"]
    replayed = check(RunContext(), {"service_batch_ref": committed["batch_ref"],
                                    "b_mode": "split_b", "mode": "explore"})
    assert replayed["blind_pixels"] == expected_blind
    assert view.frames.flags.writeable is False
    assert view.frame_count == 4 and view.units == "DN"
    assert "frames" not in view.summary()
    assert "frames_stack" not in committed
    assert not any(isinstance(v, np.ndarray) for v in committed.values())

    # Reference images carry explicit units and separate raw/K/B domains.
    refs = service.reference_images(low.point_id)
    assert {
        key: refs["units"][key]
        for key in ("raw_mean_dn", "k_corrected_reference_dn", "b_intercept_dn")
    } == {
        "raw_mean_dn": "DN",
        "k_corrected_reference_dn": "DN",
        "b_intercept_dn": "DN",
    }
    assert refs["read_only"] is True
    for key in ("raw_mean_dn", "k_corrected_reference_dn", "b_intercept_dn"):
        image = refs["images"][key]
        assert image.shape == (16, 16) and image.flags.writeable is False
    np.testing.assert_allclose(
        refs["images"]["corrected_reference_dn"],
        refs["images"]["k_corrected_reference_dn"] + refs["images"]["b_intercept_dn"],
        equal_nan=True,
    )

    # Missing reference/batch fails directly without acquiring a new batch.
    with pytest.raises((DriftConfigError, DriftCalibrationError, Exception)):
        service.nearstate_report(batch_ref="does-not-exist", b_mode="external_b", external_b=refs["images"]["b_intercept_dn"])
    # Calibration cache eviction reloads mask + K/B from npz on demand.
    service._maps.clear()
    service._map_masks.clear()
    reloaded_view = service.current_batch_view(committed["batch_ref"], low.point_id)
    assert reloaded_view.shape == (4, 16, 16)
    assert service._calibration_valid_mask(low) is not None
    reloaded_refs = service.reference_images(low.point_id)
    assert reloaded_refs["images"]["b_intercept_dn"].shape == (16, 16)


def test_same_batch_isp_alignment_and_separate_unverified_metrics(tmp_path: Path) -> None:
    low = DriftWorkPoint("low", 20.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    plan = DriftPlan(
        work_points=(high, low),
        capture={"nearstate_mode": "split_b"},
        duration_s=300.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=0,
        preheat_s=0.0,
        clock_source="virtual",
    ).normalized()

    holder = type("_Holder", (), {"mode": "simulation", "strict_hardware": False, "clock_source": "virtual", "_batches": {}})()

    def acquire(point, _plan, slot, _ctx):  # noqa: ANN001
        count = 6 if slot < 0 else 4
        base = 5000.0 if slot == -1 else 3200.0
        rng = np.random.default_rng(123 + slot)
        frames = base + rng.normal(0.0, 1.0, (count, 8, 8))
        ref = f"isp-{slot}"
        holder._batches[ref] = frames
        return BatchEvidence(
            frames=frames, batch_ref=ref, source="test",
            frames_count=count, shape=frames.shape,
        )

    hooks = DriftHooks(
        confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5),
        set_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        read_temperature=lambda target, *_a: TemperatureEvidence(target, target, True, "test"),
        acquire=acquire,
    )
    service = DriftService(plan, output_dir=tmp_path, create_run_subdir=False, hooks=hooks)
    service.session = holder
    result = service.run()
    assert result.state == "finished", result.error
    row = next(row for row in service.journal.rows if row["status"] == "committed")
    assert row["isp_observations"]["shipment_standard"] is False
    assert row["isp_observations"]["verified"] is False
    assert row["isp_observations"]["batch_ref"] == row["batch_ref"]
    assert row["isp_observations"]["same_batch"] is False
    assert row["isp_observations"]["status"] == "unavailable"
    assert row["nearstate"]["b_mode"] == "split_b"
    assert row["nearstate"]["eval_frames"] > 0
    assert "frames" not in row["nearstate"]
    assert row["noise3d_org"]["sigma_t_dn"] is not None
    assert row["noise3d_nuc"]["sigma_vh_dn"] is not None
    assert row["netd_mk"] is not None
    assert row["blind"]["total_bad_count"] is not None
    assert row["flicker_org"]["pre_spatial_flicker_count"] is not None
    assert row["flicker_nuc"]["post_spatial_flicker_count"] is not None

    analyzed = service.analyze_batch(batch_ref=row["batch_ref"], apply_nuc=True)
    assert analyzed["batch_alignment"]["same_batch"] is True
    assert analyzed["batch_alignment"]["batch_ref"] == row["batch_ref"]
    assert analyzed["batch_alignment"]["frame_count"] == 4
    assert analyzed["isp_observations"]["shipment_standard"] is False
    assert analyzed["nearstate"]["b_mode"] == "split_b"


def test_fixed_offset_and_slow_jump_fixtures_trigger_service_diagnostics(tmp_path: Path) -> None:
    low = DriftWorkPoint("low", 20.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    high = DriftWorkPoint("high", 35.0, 0.0, 0, frames=4, discard=0, height=8, width=8)
    plan = DriftPlan(
        work_points=(high, low),
        duration_s=300.0,
        slot_s=300.0,
        calib_frames=6,
        sample_frames=4,
        discard=0,
        preheat_s=0.0,
        clock_source="virtual",
    ).normalized()

    class _BatchHolder:
        mode = "simulation"
        strict_hardware = False
        clock_source = "virtual"
        project_dir = "."
        _batches: dict[str, object] = {}

    holder = _BatchHolder()
    service = DriftService(
        plan, session=holder, output_dir=tmp_path, create_run_subdir=False,
        hooks=DriftHooks(confirm_power=lambda *_a: PowerEvidence(True, "test", True, 12.0, 0.5)),
    )
    rng = np.random.default_rng(51)
    base = 1000.0 + rng.normal(0.0, 0.2, (8, 8))
    noise = rng.normal(0.0, 0.8, (12, 8, 8))
    fixed = base[None] + noise
    fixed[:, 1, 1] += 90.0
    jump = base[None] + noise
    jump[6:, 2, 2] += 100.0
    holder._batches = {"fixed": fixed, "jump": jump}

    fixed_report = service.nearstate_report(
        batch_ref="fixed", point_id=low.point_id, b_mode="external_b",
        external_b=base, allow_partial_frames=True, dn_thresholds=(70.0,),
    )
    assert fixed_report["diagnostics"]["fixed_offset"]["triggered"] is True
    assert fixed_report["diagnostics"]["slow_jump"]["triggered"] is False
    jump_report = service.nearstate_report(
        batch_ref="jump", point_id=low.point_id, b_mode="external_b",
        external_b=base, allow_partial_frames=True, dn_thresholds=(70.0,),
    )
    assert jump_report["diagnostics"]["slow_jump"]["triggered"] is True
    assert jump_report["diagnostics"]["fixed_offset"]["triggered"] is False
