"""``FPA改`` production-test algorithms / criteria / report: zero-Qt guarantees and rules.

The module under test must stay importable without Qt, must expose the four ``FPA改`` node
kinds as declarative specs plus one handler table, and must reproduce the acceptance rules
from ``二类生产测试程序流程.xlsx`` (R01/R02/R08/R13/R20/R21): the 35 °C blackbody tolerance
split, the 0.01 K diode span, the 0.35 A cooler slope, the half-well / 50->20 Hz switch, the
two-point KB NUC and the atomic CSV+JSON production summary.
"""
from __future__ import annotations

import ast
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from ir_test_designer.core.modules import create_default_registry
from ir_test_runner import fpa_algorithms
from ir_test_runner.context import RunContext
from ir_test_runner.fpa_algorithms import (
    FPA_ALGORITHM_MODULES,
    FPA_REPORT_FIELDS,
    STABILITY_CRITERIA,
    apply_kb_nuc,
    build_fpa_algorithm_handlers,
    evaluate_stability,
    register_fpa_algorithm_modules,
    search_half_well,
)

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "ir_test_runner" / "fpa_algorithms.py"
FORBIDDEN_IMPORT_ROOTS = ("PySide6", "silx", "ir_test_designer.gui")
CSV_BOM = b"\xef\xbb\xbf"
EXPECTED_MODULES = {
    "analysis.stability_check",
    "analysis.half_well_search",
    "analysis.kb_nuc",
    "file.export_fpa_report",
}


# --------------------------------------------------------------------------- helpers


def _imported_modules(path: Path) -> list[str]:
    """Every module name referenced by an ``Import`` / ``ImportFrom`` statement."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def _handlers(session: Any = None) -> dict[str, Any]:
    return build_fpa_algorithm_handlers(session)


def _session(**runtime_vars: Any) -> SimpleNamespace:
    return SimpleNamespace(runtime_vars=dict(runtime_vars))


def _csv_rows(payload: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))


def _flat(count: int, value: float = 20.0) -> list[float]:
    return [value] * count


# --------------------------------------------------------------------------- zero-Qt guarantee


def test_module_source_has_no_qt_imports() -> None:
    modules = _imported_modules(MODULE_PATH)
    assert modules, "expected explicit imports in fpa_algorithms.py"
    offenders = [
        module
        for module in modules
        if any(module == root or module.startswith(f"{root}.") for root in FORBIDDEN_IMPORT_ROOTS)
    ]
    assert offenders == [], f"forbidden Qt imports in fpa_algorithms.py: {offenders}"
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in FORBIDDEN_IMPORT_ROOTS:
        assert token not in source


def test_module_imports_without_loading_qt() -> None:
    code = (
        "import sys\n"
        "import ir_test_runner.fpa_algorithms as module\n"
        "banned = [name for name in ('PySide6', 'silx', 'ir_test_designer.gui') if name in sys.modules]\n"
        "print(module.FPA_ALGORITHM_MODULES[0].module_id, len(module.FPA_ALGORITHM_MODULES), banned)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(MODULE_PATH.parents[2] / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    env.pop("QT_QPA_PLATFORM", None)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "analysis.stability_check 4 []"


# --------------------------------------------------------------------------- registry / specs


def test_modules_are_registered_idempotently() -> None:
    registry = create_default_registry()
    same = register_fpa_algorithm_modules(registry)
    assert same is registry
    register_fpa_algorithm_modules(registry)
    assert {spec.module_id for spec in FPA_ALGORITHM_MODULES} == EXPECTED_MODULES
    for module_id in EXPECTED_MODULES:
        assert registry.has(module_id)
        assert registry.get(module_id) == next(
            spec for spec in FPA_ALGORITHM_MODULES if spec.module_id == module_id
        )
    assert len([spec for spec in registry.list_all() if spec.module_id in EXPECTED_MODULES]) == 4


def test_module_specs_declare_fpa_params_and_outputs() -> None:
    specs = {spec.module_id: spec for spec in FPA_ALGORITHM_MODULES}

    stability = specs["analysis.stability_check"]
    assert (stability.name, stability.category) == ("稳定判据判定", "分析")
    assert stability.params[0].choices == STABILITY_CRITERIA
    assert [param.name for param in stability.params] == [
        "criterion",
        "samples",
        "setpoint",
        "min_points",
        "tail_points",
        "tolerance",
        "current_threshold_a",
    ]
    assert [out.name for out in stability.outputs] == [
        "stable",
        "criterion",
        "tail_span",
        "slope",
        "tolerance",
        "sample_count",
    ]

    half_well = specs["analysis.half_well_search"]
    assert (half_well.name, half_well.category) == ("积分时间扫描/半阱查找", "分析")
    assert [param.name for param in half_well.params] == [
        "tint_us_list",
        "mean_dn_list",
        "rms_dn_list",
        "cmin",
        "tolerance_dn",
        "max_50hz_us",
    ]
    assert [out.name for out in half_well.outputs] == [
        "cmin",
        "cmax",
        "half_well_dn",
        "tint_at_cmax_us",
        "tint_half_well_us",
        "within_tolerance",
        "recommended_hz",
    ]

    kb_nuc = specs["analysis.kb_nuc"]
    assert (kb_nuc.name, kb_nuc.category) == ("KB 两点校正", "分析")
    assert [param.default for param in kb_nuc.params] == ["mean_low", "mean_high", "mean_image"]
    assert [out.name for out in kb_nuc.outputs] == [
        "nuc_image",
        "k_mean",
        "b_mean",
        "nuc_mean_dn",
        "nuc_std_dn",
    ]

    report = specs["file.export_fpa_report"]
    assert (report.name, report.category) == ("导出产测汇总报表", "文件操作")
    assert [param.default for param in report.params] == ["output", "fpa_report", None]
    assert [out.name for out in report.outputs] == [
        "csv_path",
        "json_path",
        "summary_table",
        "row_count",
        "ok",
    ]
    assert FPA_REPORT_FIELDS == (
        "mean_dn",
        "rms_mean_dn",
        "img_over_count",
        "rms_over_count",
        "dmm_voltage",
        "fpa_pass",
        "cmin",
        "cmax",
        "half_well_dn",
        "tint_half_well_us",
    )


def test_handler_table_covers_every_declared_module() -> None:
    handlers = _handlers(None)
    assert set(handlers) == {spec.module_id for spec in FPA_ALGORITHM_MODULES}
    assert all(callable(handler) for handler in handlers.values())


# --------------------------------------------------------------------------- blackbody stability


def test_blackbody_stable_requires_30_points_and_uses_0002_c() -> None:
    handlers = _handlers(None)
    ctx = RunContext()

    flat = handlers["analysis.stability_check"](ctx, {"samples": _flat(30)})
    assert flat["stable"] is True
    assert flat["criterion"] == "blackbody"
    assert flat["tolerance"] == pytest.approx(0.002)
    assert flat["tail_span"] == 0.0
    assert flat["slope"] == pytest.approx(0.0, abs=1e-12)
    assert flat["sample_count"] == 30

    short = handlers["analysis.stability_check"](ctx, {"samples": _flat(29)})
    assert short["stable"] is False
    assert short["sample_count"] == 29


def test_blackbody_tail_deviation_boundary() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    # One 0.0015 C excursion in the 15 point tail -> max deviation 0.0014 C, inside 0.002.
    inside = _flat(30)
    inside[-1] = 20.0015
    accepted = handlers["analysis.stability_check"](ctx, {"samples": inside})
    assert accepted["stable"] is True
    assert accepted["tail_span"] == pytest.approx(0.0015)

    outside = _flat(30)
    outside[-1] = 20.003
    rejected = handlers["analysis.stability_check"](ctx, {"samples": outside})
    assert rejected["stable"] is False
    assert rejected["tolerance"] == pytest.approx(0.002)


def test_blackbody_tolerance_splits_at_35_c() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    samples = _flat(30)
    samples[-1] = 20.015

    cold = handlers["analysis.stability_check"](ctx, {"samples": samples, "setpoint": 20.0})
    assert cold["tolerance"] == pytest.approx(0.002)
    assert cold["stable"] is False

    edge = handlers["analysis.stability_check"](ctx, {"samples": samples, "setpoint": 35.0})
    assert edge["tolerance"] == pytest.approx(0.002)

    hot = handlers["analysis.stability_check"](ctx, {"samples": samples, "setpoint": 40.0})
    assert hot["tolerance"] == pytest.approx(0.016)
    assert hot["stable"] is True

    far = handlers["analysis.stability_check"](ctx, {"samples": samples, "setpoint": 100.0})
    assert far["tolerance"] == pytest.approx(0.04)


def test_blackbody_tolerance_override_and_tail_points() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    samples = _flat(30)
    samples[20] = 21.0  # inside the default 15 point tail, outside a 5 point tail

    strict = handlers["analysis.stability_check"](ctx, {"samples": samples})
    assert strict["stable"] is False

    relaxed = handlers["analysis.stability_check"](
        ctx, {"samples": samples, "setpoint": 25.0, "tolerance": 2.0}
    )
    assert relaxed["tolerance"] == pytest.approx(2.0)
    assert relaxed["stable"] is True

    # Only the last 5 points are judged, so a 21.0 C outlier at index 20 leaves the tail.
    tailed = handlers["analysis.stability_check"](
        ctx, {"samples": samples, "tail_points": 5, "tolerance": 0.002}
    )
    assert tailed["stable"] is True
    assert tailed["sample_count"] == 30


# --------------------------------------------------------------------------- diode stability


def test_diode_stable_requires_10_points_and_001_k() -> None:
    handlers = _handlers(None)
    ctx = RunContext()

    flat = handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": _flat(10, 25.0)}
    )
    assert flat["stable"] is True
    assert flat["criterion"] == "diode_temp"
    assert flat["tolerance"] == pytest.approx(0.01)
    assert flat["sample_count"] == 10

    short = handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": _flat(9, 25.0)}
    )
    assert short["stable"] is False


def test_diode_span_boundary_is_strict() -> None:
    handlers = _handlers(None)
    ctx = RunContext()

    inside = _flat(10, 25.0)
    inside[-1] = 25.0095
    assert handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": inside}
    )["stable"] is True

    outside = _flat(10, 25.0)
    outside[-1] = 25.0105
    rejected = handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": outside}
    )
    assert rejected["stable"] is False
    assert rejected["tail_span"] == pytest.approx(0.0105)

    # ``span < tolerance`` is strict: an exactly-equal span is rejected.
    exact = [1.0, 2.0]
    at_limit = handlers["analysis.stability_check"](
        ctx,
        {"criterion": "diode_temp", "samples": exact, "tolerance": 1.0, "min_points": 2},
    )
    assert at_limit["tail_span"] == pytest.approx(1.0)
    assert at_limit["stable"] is False
    above_limit = handlers["analysis.stability_check"](
        ctx,
        {"criterion": "diode_temp", "samples": exact, "tolerance": 1.0001, "min_points": 2},
    )
    assert above_limit["stable"] is True


def test_diode_judges_only_the_tail() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    samples = [30.0] * 5 + _flat(10, 25.0)
    assert handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": samples}
    )["stable"] is True

    polluted = _flat(10, 25.0)
    polluted[-1] = 30.0
    assert handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": polluted}
    )["stable"] is False


# --------------------------------------------------------------------------- cooler slope


def test_cooler_slope_skips_points_above_035_a() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    samples = [0.60, 0.50, 0.45] + [0.30 + 0.001 * index for index in range(10)]
    outputs = handlers["analysis.stability_check"](
        ctx, {"criterion": "cooler_slope", "samples": samples}
    )
    assert outputs["stable"] is True
    assert outputs["criterion"] == "cooler_slope"
    assert outputs["tolerance"] == pytest.approx(0.005)
    assert outputs["slope"] == pytest.approx(0.001, rel=1e-6)
    assert outputs["sample_count"] == 10

    steep = [0.30 + 0.01 * index for index in range(10)]
    rejected = handlers["analysis.stability_check"](
        ctx, {"criterion": "cooler_slope", "samples": steep}
    )
    assert rejected["stable"] is False
    assert rejected["slope"] == pytest.approx(0.01, rel=1e-6)


def test_cooler_slope_needs_enough_post_threshold_points() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    outputs = handlers["analysis.stability_check"](
        ctx, {"criterion": "cooler_slope", "samples": [0.6] * 5 + [0.30, 0.31]}
    )
    assert outputs["sample_count"] == 2
    assert outputs["stable"] is False

    # A series that never crosses 0.35 A is judged in full.
    never = handlers["analysis.stability_check"](
        ctx, {"criterion": "cooler_slope", "samples": _flat(12, 0.6)}
    )
    assert never["sample_count"] == 12
    assert never["stable"] is True
    assert never["slope"] == pytest.approx(0.0)

    # Raising the threshold keeps the pre-drop points, which then dominate the slope.
    raised = handlers["analysis.stability_check"](
        ctx,
        {
            "criterion": "cooler_slope",
            "samples": [0.60] + [0.30] * 9,
            "current_threshold_a": 0.70,
        },
    )
    assert raised["sample_count"] == 10
    assert raised["slope"] < 0


def test_stability_rejects_bad_input() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    with pytest.raises(RuntimeError, match="非空采样"):
        handlers["analysis.stability_check"](ctx, {"samples": []})
    with pytest.raises(KeyError, match="未找到采样变量"):
        handlers["analysis.stability_check"](ctx, {"samples": "missing_var"})
    with pytest.raises(ValueError, match="未知的稳定判据"):
        handlers["analysis.stability_check"](ctx, {"criterion": "magic", "samples": [1.0]})
    with pytest.raises(ValueError, match="非有限值"):
        handlers["analysis.stability_check"](ctx, {"samples": [1.0, float("nan")]})


def test_stability_resolves_variable_names() -> None:
    ctx = RunContext()
    ctx.vars["blackbody_samples"] = _flat(30)
    session = _session(diode_samples=_flat(10, 25.0))
    handlers = _handlers(session)

    from_vars = handlers["analysis.stability_check"](
        ctx, {"samples": "blackbody_samples"}
    )
    assert from_vars["stable"] is True

    from_session = handlers["analysis.stability_check"](
        ctx, {"criterion": "diode_temp", "samples": "diode_samples"}
    )
    assert from_session["stable"] is True


# --------------------------------------------------------------------------- half-well search


def test_half_well_search_uses_rms_peak_and_mean_midpoint() -> None:
    tints = [1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 10000.0]
    means = [1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 10000.0]
    rms = [10.0, 20.0, 30.0, 40.0, 50.0, 100.0]
    outputs = _handlers(None)["analysis.half_well_search"](
        RunContext(),
        {"tint_us_list": tints, "mean_dn_list": means, "rms_dn_list": rms},
    )
    assert outputs["cmin"] == pytest.approx(0.0)
    assert outputs["cmax"] == pytest.approx(10000.0)
    assert outputs["half_well_dn"] == pytest.approx(5000.0)
    assert outputs["tint_at_cmax_us"] == pytest.approx(10000.0)
    assert outputs["tint_half_well_us"] == pytest.approx(5000.0)
    assert outputs["within_tolerance"] is True
    assert outputs["recommended_hz"] == 50


def test_half_well_search_honours_cmin_and_50hz_limit() -> None:
    tints = [18000.0, 19500.0, 20000.0, 21000.0]
    means = [25000.0, 30000.0, 35000.0, 40000.0]
    rms = [1.0, 2.0, 3.0, 10.0]
    outputs = _handlers(None)["analysis.half_well_search"](
        RunContext(),
        {
            "tint_us_list": tints,
            "mean_dn_list": means,
            "rms_dn_list": rms,
            "cmin": 20000.0,
        },
    )
    assert outputs["cmin"] == pytest.approx(20000.0)
    assert outputs["cmax"] == pytest.approx(40000.0)
    assert outputs["half_well_dn"] == pytest.approx(30000.0)
    assert outputs["tint_half_well_us"] == pytest.approx(19500.0)
    assert outputs["within_tolerance"] is True
    # 19500 us is the limit itself, so 50 Hz stays available (strict >).
    assert outputs["recommended_hz"] == 50


def test_half_well_search_switches_to_20hz_beyond_the_limit() -> None:
    outputs = _handlers(None)["analysis.half_well_search"](
        RunContext(),
        {
            "tint_us_list": [10000.0, 19600.0, 20000.0, 22000.0],
            "mean_dn_list": [10000.0, 19900.0, 20000.0, 40000.0],
            "rms_dn_list": [1.0, 2.0, 3.0, 10.0],
        },
    )
    assert outputs["half_well_dn"] == pytest.approx(20000.0)
    assert outputs["tint_half_well_us"] == pytest.approx(20000.0)
    assert outputs["within_tolerance"] is True
    assert outputs["recommended_hz"] == 20


def test_half_well_search_tolerance_is_configurable() -> None:
    params = {
        "tint_us_list": [1000.0, 1500.0, 2000.0],
        "mean_dn_list": [1000.0, 11200.0, 20000.0],
        "rms_dn_list": [1.0, 2.0, 10.0],
    }
    handlers = _handlers(None)
    strict = handlers["analysis.half_well_search"](RunContext(), dict(params))
    assert strict["half_well_dn"] == pytest.approx(10000.0)
    assert strict["tint_half_well_us"] == pytest.approx(1500.0)
    assert strict["within_tolerance"] is False
    assert strict["recommended_hz"] == 50

    relaxed = handlers["analysis.half_well_search"](
        RunContext(), {**params, "tolerance_dn": 1500.0}
    )
    assert relaxed["within_tolerance"] is True


def test_half_well_search_rejects_bad_input() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    with pytest.raises(RuntimeError, match="半阱查找"):
        handlers["analysis.half_well_search"](ctx, {})
    with pytest.raises(ValueError, match="长度必须一致"):
        handlers["analysis.half_well_search"](
            ctx,
            {
                "tint_us_list": [1000.0, 2000.0],
                "mean_dn_list": [1000.0],
                "rms_dn_list": [1.0, 2.0],
            },
        )
    with pytest.raises(KeyError, match="未找到积分时间变量"):
        handlers["analysis.half_well_search"](
            ctx,
            {"tint_us_list": "tints", "mean_dn_list": [1.0], "rms_dn_list": [1.0]},
        )


def test_half_well_search_resolves_lists_from_variables() -> None:
    ctx = RunContext()
    session = _session(
        tint_us_list=[1000.0, 5000.0, 10000.0],
        mean_dn_list=[1000.0, 5000.0, 10000.0],
        rms_dn_list=[1.0, 2.0, 10.0],
    )
    outputs = _handlers(session)["analysis.half_well_search"](
        ctx,
        {
            "tint_us_list": "tint_us_list",
            "mean_dn_list": "mean_dn_list",
            "rms_dn_list": "rms_dn_list",
        },
    )
    assert outputs["tint_at_cmax_us"] == pytest.approx(10000.0)
    assert outputs["tint_half_well_us"] == pytest.approx(5000.0)


# --------------------------------------------------------------------------- KB two-point NUC


def _two_point_frames() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Low/high mean frames with a per-pixel response, plus a half-well scene frame."""
    offsets = np.array([[0.0, 10.0, -20.0, 5.0], [100.0, -50.0, 25.0, 60.0]])
    low = 1000.0 + offsets
    delta = np.array([[100.0, 200.0, 150.0, 120.0], [80.0, 250.0, 90.0, 110.0]])
    high = low + delta
    frame = low + 0.5 * delta
    return low, high, frame


def test_kb_nuc_two_point_flattens_the_scene() -> None:
    low, high, frame = _two_point_frames()
    session = _session(frame=frame, low=low, high=high)
    outputs = _handlers(session)["analysis.kb_nuc"](
        RunContext(),
        {"frame_var": "frame", "mean_low_var": "low", "mean_high_var": "high"},
    )

    expected_gain = (high - low).mean() / (high - low)
    expected_offset = low.mean() - expected_gain * low
    nuc_image = outputs["nuc_image"]
    assert nuc_image.shape == frame.shape == (2, 4)
    assert nuc_image.dtype == np.float32
    assert outputs["k_mean"] == pytest.approx(float(expected_gain.mean()))
    assert outputs["b_mean"] == pytest.approx(float(expected_offset.mean()))
    assert outputs["nuc_mean_dn"] == pytest.approx(
        float(low.mean()) + 0.5 * float((high - low).mean()), rel=1e-6
    )
    assert outputs["nuc_std_dn"] == pytest.approx(0.0, abs=1e-4)
    assert outputs["nuc_std_dn"] < float(np.std(frame))


def test_kb_nuc_clamps_a_zero_response_pixel() -> None:
    low = np.full((2, 2), 1000.0)
    delta = np.array([[100.0, 0.0], [100.0, 100.0]])
    high = low + delta
    frame = low + 0.5 * delta
    outputs = apply_kb_nuc(frame, low, high)
    assert np.isfinite(outputs["nuc_image"]).all()
    assert outputs["nuc_image"][0, 1] == pytest.approx(1000.0, abs=1e-3)


def test_kb_nuc_single_point_reference_falls_back_to_offset_correction() -> None:
    offsets = np.array([[0.0, 10.0, -20.0, 5.0], [100.0, -50.0, 25.0, 60.0]])
    low = 1000.0 + offsets
    frame = low + 30.0
    outputs = _handlers(_session(frame=frame, low=low))["analysis.kb_nuc"](
        RunContext(), {"frame_var": "frame", "mean_low_var": "low", "mean_high_var": "missing"}
    )
    expected = frame - low + low.mean()
    np.testing.assert_allclose(outputs["nuc_image"], expected, rtol=1e-6)
    assert outputs["k_mean"] == pytest.approx(1.0)
    assert outputs["b_mean"] == pytest.approx(0.0, abs=1e-6)
    assert outputs["nuc_std_dn"] == pytest.approx(0.0, abs=1e-4)


def test_kb_nuc_without_references_passes_the_frame_through() -> None:
    _, _, frame = _two_point_frames()
    outputs = _handlers(_session(mean_image=frame.astype(np.float32)))["analysis.kb_nuc"](
        RunContext(), {}
    )
    np.testing.assert_array_equal(
        outputs["nuc_image"], frame.astype(np.float32)
    )
    assert outputs["k_mean"] == pytest.approx(1.0)
    assert outputs["b_mean"] == pytest.approx(0.0)
    assert outputs["nuc_mean_dn"] == pytest.approx(float(frame.mean()), rel=1e-6)
    assert outputs["nuc_std_dn"] == pytest.approx(float(frame.std()), rel=1e-6)


def test_kb_nuc_reads_ctx_vars_and_nested_runtime_outputs() -> None:
    low, high, frame = _two_point_frames()
    ctx = RunContext({"frame": frame})
    session = SimpleNamespace(
        runtime_vars={"analysis.frame_stats": {"mean_low": low, "mean_high": high}}
    )
    outputs = _handlers(session)["analysis.kb_nuc"](
        ctx, {"frame_var": "frame", "mean_low_var": "mean_low", "mean_high_var": "mean_high"}
    )
    assert outputs["nuc_std_dn"] == pytest.approx(0.0, abs=1e-4)


def test_kb_nuc_rejects_missing_or_malformed_frames() -> None:
    handlers = _handlers(None)
    with pytest.raises(RuntimeError, match="KB 两点校正"):
        handlers["analysis.kb_nuc"](RunContext(), {})
    with pytest.raises(ValueError, match="必须是二维图像"):
        apply_kb_nuc(np.zeros((2, 3, 4)))


# --------------------------------------------------------------------------- report export


def _kpi_session() -> SimpleNamespace:
    return _session(
        mean_dn=1234.5,
        rms_mean_dn=12.75,
        img_over_count=0,
        rms_over_count=3,
        dmm_voltage=4.95,
        fpa_pass=True,
        cmin=100.0,
        cmax=9000.0,
        half_well_dn=4550.0,
        tint_half_well_us=5000.0,
        unrelated_var="keep out",
    )


def test_report_writes_atomic_csv_and_json(tmp_path: Path) -> None:
    session = _kpi_session()
    target = tmp_path / "reports"
    outputs = _handlers(session)["file.export_fpa_report"](
        RunContext(), {"output_dir": str(target), "prefix": "siteA"}
    )

    csv_path = Path(outputs["csv_path"])
    json_path = Path(outputs["json_path"])
    assert csv_path == target / "siteA.csv"
    assert json_path == target / "siteA.json"
    assert csv_path.is_file() and json_path.is_file()
    assert outputs["ok"] is True
    assert outputs["row_count"] == len(FPA_REPORT_FIELDS) == 10
    assert len(outputs["summary_table"]) == 10
    assert list(target.glob(".*.tmp")) == []

    payload = csv_path.read_bytes()
    assert payload.startswith(CSV_BOM)
    rows = _csv_rows(payload)
    assert rows[0] == ["指标", "数值"]
    assert [row[0] for row in rows[1:]] == list(FPA_REPORT_FIELDS)
    assert rows[1] == ["mean_dn", "1234.5"]
    assert rows[6] == ["fpa_pass", "True"]
    assert rows[3] == ["img_over_count", "0"]

    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert isinstance(report["timestamp"], str) and report["timestamp"]
    assert report["prefix"] == "siteA"
    assert list(report["kpis"]) == list(FPA_REPORT_FIELDS)
    assert report["kpis"]["mean_dn"] == pytest.approx(1234.5)
    assert report["kpis"]["fpa_pass"] is True
    assert report["summary_table"] == outputs["summary_table"]
    assert report["missing_fields"] == []
    assert all(set(row) == {"指标", "数值"} for row in outputs["summary_table"])


def test_report_fields_filter_missing_and_ctx_precedence(tmp_path: Path) -> None:
    ctx = RunContext({"mean_dn": 1.0})
    outputs = _handlers(_kpi_session())["file.export_fpa_report"](
        ctx,
        {
            "output_dir": str(tmp_path),
            "prefix": "subset",
            "fields": ["mean_dn", "absent_kpi", "rms_mean_dn"],
        },
    )
    assert outputs["row_count"] == 2
    assert [row["指标"] for row in outputs["summary_table"]] == ["mean_dn", "rms_mean_dn"]
    assert outputs["summary_table"][0]["数值"] == pytest.approx(1.0)

    rows = _csv_rows(Path(outputs["csv_path"]).read_bytes())
    assert rows == [["指标", "数值"], ["mean_dn", "1.0"], ["rms_mean_dn", "12.75"]]

    report = json.loads(Path(outputs["json_path"]).read_text(encoding="utf-8"))
    assert report["missing_fields"] == ["absent_kpi"]
    assert "absent_kpi" not in report["kpis"]


def test_report_prefix_and_defaults_are_sanitized(tmp_path: Path) -> None:
    outputs = _handlers(_session(mean_dn=7.0))["file.export_fpa_report"](
        RunContext(), {"output_dir": str(tmp_path / "nested" / "dir"), "prefix": "run.csv"}
    )
    assert Path(outputs["csv_path"]).name == "run.csv"
    assert Path(outputs["json_path"]).name == "run.json"
    assert Path(outputs["csv_path"]).parent == tmp_path / "nested" / "dir"


def test_report_with_no_kpis_still_writes_a_header_only_file(tmp_path: Path) -> None:
    outputs = _handlers(None)["file.export_fpa_report"](
        RunContext(), {"output_dir": str(tmp_path), "prefix": "empty"}
    )
    assert outputs["row_count"] == 0
    assert outputs["summary_table"] == []
    assert outputs["ok"] is True
    rows = _csv_rows(Path(outputs["csv_path"]).read_bytes())
    assert rows == [["指标", "数值"]]
    report = json.loads(Path(outputs["json_path"]).read_text(encoding="utf-8"))
    assert report["kpis"] == {}
    assert report["missing_fields"] == list(FPA_REPORT_FIELDS)


def test_report_converts_numpy_kpis_to_plain_json(tmp_path: Path) -> None:
    session = _session(
        mean_dn=np.float32(1234.5),
        rms_mean_dn=np.float64(12.75),
        img_over_count=np.int64(4),
        fpa_pass=np.bool_(False),
        curve=np.array([1.0, 2.0]),
    )
    outputs = _handlers(session)["file.export_fpa_report"](
        RunContext(),
        {"output_dir": str(tmp_path), "prefix": "numpy", "fields": ["mean_dn", "fpa_pass", "curve"]},
    )
    report = json.loads(Path(outputs["json_path"]).read_text(encoding="utf-8"))
    assert report["kpis"] == {"mean_dn": 1234.5, "fpa_pass": False, "curve": [1.0, 2.0]}
    assert outputs["summary_table"][2]["数值"] == [1.0, 2.0]


# --------------------------------------------------------------------------- pure functions


def test_pure_algorithms_match_handler_results() -> None:
    assert evaluate_stability(_flat(30))["stable"] is True
    assert evaluate_stability([1.0, 2.0], "diode_temp", min_points=1, tolerance=2.0)["stable"] is True
    half = search_half_well([1000.0, 5000.0], [1000.0, 5000.0], [1.0, 10.0])
    assert half["tint_half_well_us"] == pytest.approx(1000.0)
    assert half["recommended_hz"] == 50

    low, high, frame = _two_point_frames()
    direct = apply_kb_nuc(frame, low, high)
    assert direct["nuc_std_dn"] == pytest.approx(0.0, abs=1e-4)


def test_module_has_no_hardcoded_paths_or_ports() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "COM1" not in source
    assert "C:\\" not in source
    assert fpa_algorithms.DEFAULT_REPORT_DIR == "output"
