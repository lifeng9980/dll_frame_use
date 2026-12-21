"""Drift node modules: zero-Qt guarantee, registry contract, safe-boundary pause, no power-on."""
from __future__ import annotations

import ast
from pathlib import Path
import threading
import time

import pytest

from ir_test_runner.context import CriticalFaultError, RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession, create_runner_registry
from ir_test_runner.drift_modules import (
    DRIFT_MODULE_IDS,
    DRIFT_MODULES,
    build_drift_handlers,
    register_drift_modules,
)
from ir_test_runner.drift_service import DriftConfigError, DriftService, DriftPlan

SRC = Path(__file__).resolve().parents[1] / "src" / "ir_test_runner"
FORBIDDEN_IMPORT_ROOTS = ("PySide6", "silx", "ir_test_designer.gui")


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def _handlers(session: DirectHardwareSession | None = None) -> dict[str, object]:
    return build_drift_handlers(session)


def _params(tmp_path: Path, **overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "recipe_id": "mod-test",
        "output_dir": str(tmp_path / "output"),
        "high_c": 35.0,
        "low_c": 20.0,
        "hold_c": 20.0,
        "duration_s": 600.0,
        "slot_s": 300.0,
        "preheat_s": 30.0,
        "gpol_values": "0,1.5",
        "frames": 6,
        "calib_frames": 8,
        "discard": 1,
        "clock_source": "virtual",
        "drift_limit_dn_per_min": 1000.0,
        "flicker_limit": 10.0,
    }
    params.update(overrides)
    return params


def _powered_session() -> DirectHardwareSession:
    session = DirectHardwareSession(None)
    session.pixels_inverted = False
    session.power_set_output(RunContext(), {"enabled": True, "channel": 1})
    return session


def test_zero_qt_imports() -> None:
    for name in ("drift_modules.py", "drift_service.py"):
        names = _imported_modules(SRC / name)
        assert not any(
            imported == root or imported.startswith(root + ".")
            for imported in names
            for root in FORBIDDEN_IMPORT_ROOTS
        ), (name, names)


def test_registry_registration_is_idempotent_and_complete() -> None:
    registry = create_runner_registry()
    register_drift_modules(registry)
    register_drift_modules(registry)
    for module_id in DRIFT_MODULE_IDS:
        spec = registry.get(module_id)
        assert spec.name and spec.category == "长测与漂移"
        param_names = {param.name for param in spec.params}
        assert {"recipe_path", "output_dir"} <= param_names
        assert spec.outputs
    export_spec = registry.get("drift.export_report")
    format_param = next(param for param in export_spec.params if param.name == "format")
    assert set(format_param.choices) == {"csv", "html"}
    assert len(DRIFT_MODULES) == len(DRIFT_MODULE_IDS)


def test_handlers_never_switch_power_on(tmp_path: Path) -> None:
    session = _powered_session()
    # If the drift path ever tries to switch power this test fails immediately.
    session.power_set_output = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("drift must never power on/off")
    )
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path)
    table["drift.plan"](ctx, params)
    assert table["drift.preflight"](ctx, params)["preflight_ok"] is True
    assert table["drift.calibrate"](ctx, params)["calibration_ok"] is True
    table["drift.begin_hold"](ctx, params)
    assert table["drift.sample_slot"](ctx, params)["committed"] == 2
    assert ctx.get_var("drift_power_ok") is True


def test_power_off_blocks_preflight_and_calibration(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)  # default channel is off
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path)
    table["drift.plan"](ctx, params)
    with pytest.raises(CriticalFaultError):
        table["drift.preflight"](ctx, params)
    assert ctx.get_var("drift_state") == "failed"
    assert ctx.get_var("drift_preflight_ok") is False
    assert any("供电未确认" in issue for issue in ctx.get_var("drift_preflight_issues"))
    service = getattr(session, "_drift_service")
    assert service.journal.rows == []


def test_batch_mismatch_is_blocking_and_recorded(tmp_path: Path) -> None:
    session = _powered_session()
    original = session.capture_acquire_batch

    def truncated(ctx: RunContext, params: dict[str, object]) -> dict[str, object]:
        outputs = original(ctx, params)
        reference = str(outputs["batch_ref"])
        session._batches[reference] = session._batches[reference][:-2]
        return outputs

    session.capture_acquire_batch = truncated  # type: ignore[method-assign]
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path)
    table["drift.plan"](ctx, params)
    with pytest.raises(CriticalFaultError) as excinfo:
        table["drift.calibrate"](ctx, params)
    assert "帧数错误" in str(excinfo.value) or "错批" in str(excinfo.value)
    service = getattr(session, "_drift_service")
    assert service.state == "failed"
    assert service.journal.path.exists()


def test_ctx_vars_contract_and_pause_snapshot(tmp_path: Path) -> None:
    session = _powered_session()
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path)
    for name in ("drift.plan", "drift.preflight", "drift.calibrate", "drift.begin_hold"):
        table[name](ctx, params)
    table["drift.sample_slot"](ctx, params)
    required = {
        "drift_state",
        "drift_message",
        "drift_power_ok",
        "drift_point_id",
        "drift_point_index",
        "drift_point_total",
        "drift_group",
        "drift_temp_c",
        "drift_gpol_v",
        "drift_tint_us",
        "drift_frames",
        "drift_slot_index",
        "drift_elapsed_s",
        "drift_budget_s",
        "drift_remaining_s",
        "drift_missed_slots",
        "drift_last_committed",
        "drift_committed_count",
        "drift_batch_id",
        "drift_last_mean_image",
        "drift_last_rms_image",
        "drift_rows",
        "drift_series_35",
        "drift_series_20",
        "drift_series_bn",
        "drift_notes",
        "drift_preflight_ok",
        "drift_preflight_issues",
        "drift_work_points",
        "drift_budget_summary",
        "drift_paused",
        "drift_paused_since_s",
        "recipe_polarity_locked",
    }
    assert required <= set(ctx.vars)
    image = ctx.get_var("drift_last_mean_image")
    assert image and len(image) > 0 and len(image[0]) > 0
    assert all(len(row) == len(image[0]) for row in image)
    assert ctx.get_var("recipe_polarity") in {"normal", "inverted", None}
    assert ctx.get_var("drift_point_total") >= 2


def test_pause_is_honoured_at_safe_boundary(tmp_path: Path) -> None:
    session = _powered_session()
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path, duration_s=300.0, slot_s=300.0)
    for name in ("drift.plan", "drift.preflight", "drift.calibrate", "drift.begin_hold"):
        table[name](ctx, params)
    ctx.request_pause("操作员暂停长测")
    result: dict[str, object] = {}
    worker = threading.Thread(target=lambda: result.setdefault("out", table["drift.sample_slot"](ctx, params)))
    worker.start()
    time.sleep(0.15)
    assert worker.is_alive() and "out" not in result
    assert ctx.is_paused is True
    ctx.resume()
    worker.join(5)
    assert not worker.is_alive()
    assert result["out"]["committed"] == 2  # type: ignore[index]
    assert ctx.get_var("drift_paused") is False


def test_cancel_wins_over_pause(tmp_path: Path) -> None:
    session = _powered_session()
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path, duration_s=300.0, slot_s=300.0)
    for name in ("drift.plan", "drift.preflight", "drift.calibrate", "drift.begin_hold"):
        table[name](ctx, params)
    ctx.request_pause("operator")
    result: dict[str, object] = {}

    def run() -> None:
        try:
            table["drift.sample_slot"](ctx, params)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            result["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    time.sleep(0.1)
    ctx.request_cancel()
    worker.join(5)
    assert not worker.is_alive()
    assert isinstance(result.get("error"), BaseException)


class _StrictSession:
    mode = "hardware"
    strict_hardware = True
    clock_source = "wall"
    project_dir = "."


def test_strict_hardware_refuses_simulation_fallback(tmp_path: Path) -> None:
    plan = DriftPlan.create(duration_s=300.0, slot_s=300.0, frames=4, calib_frames=6, discard=1)
    with pytest.raises(DriftConfigError, match="禁止仿真回退"):
        DriftService(plan, session=_StrictSession(), output_dir=tmp_path, create_run_subdir=False)
    from ir_test_runner.drift_service import DriftHooks

    dummy = DriftHooks(
        confirm_power=lambda *_args: None,
        set_temperature=lambda *_args: None,
        read_temperature=lambda *_args: None,
        acquire=lambda *_args: None,
    )
    from dataclasses import replace as dc_replace

    with pytest.raises(DriftConfigError, match="virtual"):
        DriftService(
            dc_replace(plan, clock_source="virtual"),
            session=_StrictSession(),
            output_dir=tmp_path,
            create_run_subdir=False,
            hooks=dummy,
        )


# --------------------------------------------------------------------------- fake station


class _FakeStation:
    mode = "simulation"
    strict_hardware = False
    clock_source = "wall"
    project_dir = "."

    def __init__(self) -> None:
        self._blackbody = {"actual_c": 20.0, "target_c": 20.0, "stable": True}
        self._power = {"enabled": True}
        self._batches: dict[str, object] = {}
        self.calls: list[tuple[str, object]] = []
        self.gpol_calls = 0
        self.fail_gpol_from_call = 10**9

    def power_status(self, params: dict[str, object]) -> dict[str, object]:
        return {
            "output_enabled": True,
            "enabled": True,
            "voltage_v": 12.0,
            "current_a": 0.5,
            "channel": 1,
            "source": "driver",
        }

    def blackbody_wait_stable(self, ctx: RunContext, params: dict[str, object]) -> dict[str, object]:
        target = float(params["target_c"])
        self._blackbody.update({"target_c": target, "actual_c": target, "stable": True})
        return {"actual_c": target, "setpoint_c": target, "stable": True}

    def detector_set_gpol(self, ctx: RunContext, params: dict[str, object]) -> dict[str, object]:
        self.gpol_calls += 1
        if self.gpol_calls >= self.fail_gpol_from_call:
            raise RuntimeError("GPOL NAK")
        self.calls.append(("gpol", float(params["voltage_v"])))
        return {"ack_ok": True}

    def detector_set_integration_time(
        self, ctx: RunContext, params: dict[str, object]
    ) -> dict[str, object]:
        self.calls.append(("tint", int(params["integration_us"])))
        return {"ack_ok": True}

    def capture_acquire_batch(self, ctx: RunContext, params: dict[str, object]) -> dict[str, object]:
        import numpy as np

        count = int(params["frames"])
        base = float(params.get("mean_dn", 3200.0))
        rng = np.random.default_rng(len(self.calls) + 1)
        stack = (rng.normal(base, 6.0, (count, 8, 8)) + rng.normal(0, 2, (8, 8))).astype("float32")
        reference = f"fake_{len(self.calls)}"
        self._batches[reference] = stack
        self.calls.append(("capture", reference))
        return {
            "batch_ref": reference,
            "frames": count,
            "shape": list(stack.shape),
            "mean_dn": float(stack.mean()),
            "source": "fake",
            "pixel_inverted": False,
        }

    def captures(self) -> list[tuple[str, object]]:
        return [call for call in self.calls if call[0] == "capture"]


def _fake_plan(**overrides: object):
    from dataclasses import replace

    plan = DriftPlan.create(
        duration_s=300.0,
        slot_s=300.0,
        gpol_values=(0.0, 1.5),
        frames=6,
        calib_frames=6,
        discard=1,
        preheat_s=0.0,
        clock_source="virtual",
    )
    points = tuple(
        replace(point, integration_us=1000, height=8, width=8) for point in plan.work_points
    )
    return replace(plan, work_points=points, **overrides)


def test_detector_gpol_tint_are_set_before_every_capture(tmp_path: Path) -> None:
    station = _FakeStation()
    table = _handlers(station)  # type: ignore[arg-type]
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path, preheat_s=0.0, gpol_values="0,1.5", tint_values="1000")
    table["drift.plan"](ctx, params)
    result = table["drift.calibrate"](ctx, params)
    assert result["calibration_ok"] is True
    calls = station.calls
    captures = [index for index, call in enumerate(calls) if call[0] == "capture"]
    assert captures, calls
    for index in captures:
        assert index >= 2
        assert calls[index - 2][0] == "gpol"
        assert calls[index - 1][0] == "tint"
        assert calls[index - 1][1] == 1000
    gpol_values = [call[1] for call in calls if call[0] == "gpol"]
    assert 0.0 in gpol_values and 1.5 in gpol_values


def test_failed_detector_write_prevents_capture_and_success_rows(tmp_path: Path) -> None:
    station = _FakeStation()
    station.fail_gpol_from_call = 2  # first acquisition succeeds, then every write NAKs
    table = _handlers(station)  # type: ignore[arg-type]
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path, preheat_s=0.0, gpol_values="0,1.5", tint_values="1000")
    table["drift.plan"](ctx, params)
    with pytest.raises(CriticalFaultError):
        table["drift.calibrate"](ctx, params)
    assert len(station.captures()) == 1  # no capture after the failed GPOL write
    service = getattr(station, "_drift_service", None)
    assert service is not None and service.state == "failed"
    assert all(row.get("status") != "committed" for row in service.journal.rows)


def test_three_stage_calibration_buttons(tmp_path: Path) -> None:
    session = _powered_session()
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path, preheat_s=0.0, gpol_values="0,1.5")
    table["drift.plan"](ctx, params)
    table["drift.preflight"](ctx, params)
    high = table["drift.calibrate"](ctx, {**params, "stage": "high"})
    assert high["calibration_ok"] is True and high["stage_complete"] is False
    assert high["calibration_ids"] == []
    low = table["drift.calibrate"](ctx, {**params, "stage": "low"})
    assert low["calibration_ok"] is True and low["stage_complete"] is False
    bn = table["drift.calibrate"](ctx, {**params, "stage": "bn"})
    assert bn["calibration_ok"] is True and bn["stage_complete"] is True
    assert bn["calibration_ids"]
    service = getattr(session, "_drift_service")
    assert list((service.output_dir / "calibration").glob("stage_*.npz"))
    assert table["drift.begin_hold"](ctx, params)["next_slot"] == 0
    assert table["drift.sample_slot"](ctx, params)["committed"] == 2


def test_operator_note_requests_are_drained_and_exported(tmp_path: Path) -> None:
    from pathlib import Path as _Path

    session = _powered_session()
    table = _handlers(session)
    ctx = RunContext(initial_vars={"project_dir": str(tmp_path)})
    params = _params(tmp_path, preheat_s=0.0)
    for name in ("drift.plan", "drift.preflight", "drift.calibrate", "drift.begin_hold"):
        table[name](ctx, params)
    ctx.set_var("drift_note_requests", [{"text": "暂停期间观察", "elapsed_s": 12.5}])
    table["drift.sample_slot"](ctx, params)
    notes = ctx.get_var("drift_notes")
    assert any("暂停期间观察" in str(item.get("message")) for item in notes)
    assert ctx.get_var("drift_note_requests") == []
    export = table["drift.export_report"](ctx, {**params, "format": "html"})
    text = _Path(export["path"]).read_text(encoding="utf-8")
    assert "暂停期间观察" in text


class _BrokenTemperatureStation(_FakeStation):
    mode = "hardware"
    strict_hardware = True

    def __init__(self) -> None:
        super().__init__()
        self._blackbody = {"actual_c": "bad-readback", "target_c": 20.0}


def test_strict_temperature_readback_fails_closed() -> None:
    from ir_test_runner.drift_modules import _session_hooks

    station = _BrokenTemperatureStation()
    plan = _fake_plan()
    ctx = RunContext()
    hooks = _session_hooks(station)
    assert hooks.read_temperature is not None
    with pytest.raises(CriticalFaultError):
        hooks.read_temperature(20.0, plan, ctx)
    station._blackbody = {"actual_c": 0.0, "target_c": 0.0}
    evidence = hooks.read_temperature(0.0, plan, ctx)
    assert evidence is not None and evidence.actual_c == 0.0


# --------------------------------------------------------------------------- nearstate PR4


def test_nearstate_module_standard_exact_200_and_explore_split() -> None:
    import numpy as np

    handlers = _handlers()
    ctx = RunContext()
    rng = np.random.default_rng(5)
    stack = 1000.0 + rng.normal(0.0, 1.0, size=(200, 6, 6))
    ctx.set_var("frames", stack)

    out = handlers["drift.nearstate_check"](
        ctx,
        {"frames_var": "frames", "b_mode": "indep_b", "b_frames": 100},
    )
    assert out["split_record"]["split_at"] == 100
    assert out["split_record"]["eval_frames"] == 100
    assert out["frame_contract"]["exact"] is True
    assert out["b_mode"] == "indep_b"

    with pytest.raises(DriftConfigError, match="精确|不足|禁止缩短"):
        handlers["drift.nearstate_check"](
            ctx, {"frames_var": "frames", "b_mode": "indep_b", "b_frames": 100, "eval_frames": 101}
        )
    ctx.set_var("frames", stack[:199])
    with pytest.raises(DriftConfigError, match="精确|不足|禁止缩短"):
        handlers["drift.nearstate_check"](
            ctx, {"frames_var": "frames", "b_mode": "indep_b", "b_frames": 100}
        )

    explore = handlers["drift.nearstate_check"](
        ctx,
        {"frames_var": "frames", "b_mode": "indep_b", "b_frames": 100, "mode": "explore"},
    )
    assert explore["b_mode"] == "indep_b"
    assert explore["split_record"]["truncated_b_frames"] == 0
    assert explore["split_record"]["eval_frames"] == 99
    assert explore["frame_contract"]["exact"] is False
    assert explore["warnings"]
    assert ctx.get_var("nearstate_split")["eval_frames"] == 99

    ctx.set_var("frames", stack[:100])
    partial = handlers["drift.nearstate_check"](
        ctx,
        {"frames_var": "frames", "b_mode": "indep_b", "b_frames": 100, "mode": "explore"},
    )
    assert partial["split_record"]["split_at"] == 98
    assert partial["split_record"]["eval_frames"] == 2
    assert partial["split_record"]["truncated_b_frames"] == 2


def test_nearstate_module_external_b_missing_fails_and_present_works() -> None:
    import numpy as np
    from ir_test_runner import drift_metrics

    handlers = _handlers()
    ctx = RunContext()
    rng = np.random.default_rng(8)
    stack = 1000.0 + rng.normal(0.0, 1.0, size=(100, 5, 5))
    base = np.full((5, 5), 1000.0)
    base[2, 2] -= 90.0
    ctx.update_vars({"frames": stack, "ext_b": base})

    with pytest.raises(DriftConfigError, match="external_b"):
        handlers["drift.nearstate_check"](
            ctx, {"frames_var": "frames", "b_mode": "external_b"}
        )
    out = handlers["drift.nearstate_check"](
        ctx,
        {"frames_var": "frames", "b_mode": "external_b", "external_b_var": "ext_b"},
    )
    assert out["b_mode"] == "external_b"
    assert out["bill_b_fpn_drift"]["fixed_residual_counts"]["70dn"]["net_count"] >= 1

    # dual temp threshold factor cross-check is surfaced by the module
    vn_low = np.full((5, 5), 10.0)
    vn_high = np.full((5, 5), 10.0)
    vn_high[1, 1] = 50.0
    ctx.update_vars({"vn_low": vn_low, "vn_high": vn_high})
    dual = handlers["drift.nearstate_check"](
        ctx,
        {
            "frames_var": "frames", "b_mode": "external_b", "external_b_var": "ext_b",
            "vn_low_var": "vn_low", "vn_high_var": "vn_high", "threshold_factor": 2.0,
        },
    )
    assert dual["dual_temp_mask_summary"]["extra_vn_high_only_count"] == 1
    assert dual["dual_temp_cross_check"]["threshold_factor"] == 2.0
    strict = handlers["drift.nearstate_check"](
        ctx,
        {
            "frames_var": "frames", "b_mode": "external_b", "external_b_var": "ext_b",
            "vn_low_var": "vn_low", "vn_high_var": "vn_high", "threshold_factor": 5.0,
        },
    )
    assert strict["dual_temp_cross_check"]["extra_blind_pixels"] == 0
