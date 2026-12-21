"""Drift metrics (pure algorithms) — golden vectors, contracts, memory & grouping.

Authority for the 3-D noise cases: the frozen ``noise3d_dn.cpp`` reference compiled
to ``golden_gen.exe``; the JSON vectors live in ``tests/data/noise3d_golden``.
"""

from __future__ import annotations

import ast
import json
import math
import time
import tracemalloc
from pathlib import Path

import numpy as np
import pytest

from ir_test_runner import drift_metrics as dm
from ir_test_runner import drift_service

SRC = Path(__file__).resolve().parents[1] / "src" / "ir_test_runner"
GOLDEN = Path(__file__).resolve().parent / "data" / "noise3d_golden"
SCALARS = (
    "DELTA_T",
    "DELTA_I",
    "DELTA_J",
    "DELTA_IJ",
    "DELTA_TI",
    "DELTA_TJ",
    "DELTA_TIJ",
    "DELTA_TOTAL",
    "DELTA_SYS",
)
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


def _case(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))


def _call_case(case: dict) -> dict:
    inp = case["input"]
    return dm.compute_noise3d_dn(
        frames=inp["frames"],
        mask=inp["mask"],
        rows=inp["rows"],
        cols=inp["cols"],
        frame_count=inp.get("frameCount"),
        compute_mode=inp.get("computeMode", 0),
        k_map=inp.get("kMap"),
        b_map=inp.get("bMap"),
        b_avg=inp.get("bAvg", 0.0),
        hist_interval=inp.get("histInterval", 100),
        invalid_fill=inp.get("invalidFill", -1.0),
    )


def _close(actual: float, expected: float, tol: float = 1e-9) -> bool:
    return abs(actual - expected) <= tol * max(1.0, abs(actual), abs(expected))


# --------------------------------------------------------------------------- zero Qt


def test_module_is_zero_qt_and_pure() -> None:
    names = _imported_modules(SRC / "drift_metrics.py")
    assert not any(
        imported == root or imported.startswith(root + ".")
        for imported in names
        for root in FORBIDDEN_IMPORT_ROOTS
    ), names
    for forbidden in ("serial", "nidaqmx", "direct_hardware", "ws_runner_window", "snapshot"):
        assert forbidden not in names


# --------------------------------------------------------------------------- calibration


def _calibration_inputs() -> dict:
    high = np.array(
        [[120.0, 100.0, 90.0, 80.0, 99.0], [100.0, 100.0, 100.0, 100.0, 100.0],
         [100.0, 100.0, 100.0, 100.0, 100.0], [100.0, 100.0, 100.0, 100.0, 100.0]]
    )
    low = high - np.array(
        [[120.0, 100.0, 90.0, 50.0, 200.0], [100.0, 100.0, 100.0, 100.0, 100.0],
         [100.0, 100.0, 100.0, 100.0, 100.0], [100.0, 100.0, 100.0, 100.0, 100.0]]
    )
    rms = np.ones((4, 5))
    rms[3, 4] = 5.0  # outside [0, 2*mean]
    bias = np.full((4, 5), 50.0)
    bias[0, 0] = 60.0
    return {"high_mean": high, "low_mean": low, "rms": rms, "b_map": bias}


def test_calibration_high35_low20_masks_and_kb() -> None:
    cal = dm.build_calibration_tables(
        **_calibration_inputs(), calibration_id="high_T35_G3_I3000us", gpol_v=3.0, tint_us=3000
    )
    metrics = cal.metrics()
    assert metrics["calibration_id"] == "high_T35_G3_I3000us"
    assert metrics["gpol_v"] == 3.0 and metrics["tint_us"] == 3000
    # response window 0.80*mean .. 1.35*mean: responses 50 and 200 are blind
    assert metrics["response_blind_count"] == 2
    assert metrics["rms_blind_count"] == 1  # (3,4) rms = 5
    assert metrics["total_blind_count"] == 3
    assert metrics["valid_count"] == 17
    assert metrics["b_avg_dn"] == pytest.approx(860.0 / 17.0)
    # masked K is zero; valid K follows responseMean/(response+eps)
    assert cal.k_map[0, 3] == 0.0 and cal.k_map[0, 4] == 0.0 and cal.k_map[3, 4] == 0.0
    response = _calibration_inputs()["high_mean"] - _calibration_inputs()["low_mean"]
    assert cal.k_map[0, 0] == pytest.approx(cal.response_mean / (response[0, 0] + 1e-5))
    assert cal.valid_mask.dtype == np.uint8 and cal.total_blind_mask[0, 3] == 1


def test_calibration_authoritative_mask_skips_multiplier_windows() -> None:
    inputs = _calibration_inputs()
    mask = np.ones((4, 5), dtype=np.uint8)
    mask[3, 4] = 0  # only the RMS outlier is invalid; the 50 DN response stays valid
    cal = dm.build_calibration_tables(**inputs, valid_mask=mask)
    assert cal.metrics()["response_blind_count"] == 0
    assert cal.metrics()["rms_blind_count"] == 0
    assert cal.valid_mask[0, 3] == 1
    assert cal.k_map[0, 3] > 0.0


def test_calibration_rejects_invalid_inputs() -> None:
    inputs = _calibration_inputs()
    with pytest.raises(dm.DriftMetricsError):
        dm.build_calibration_tables(**{**inputs, "high_mean": [1.0, 2.0]}, rows=4, cols=5)
    bad = inputs["high_mean"].copy()
    bad[0, 0] = math.nan
    with pytest.raises(dm.DriftMetricsError):
        dm.build_calibration_tables(**{**inputs, "high_mean": bad})
    with pytest.raises(dm.DriftMetricsError):
        dm.build_calibration_tables(**{**inputs, "response_lower_mul": 2.0, "response_upper_mul": 1.0})
    empty_row = inputs["rms"].copy()
    empty_row[0, :] = 10.0  # every pixel in row 0 is RMS-blind
    with pytest.raises(dm.DriftMetricsError):
        dm.build_calibration_tables(**{**inputs, "rms": empty_row})
    with pytest.raises(dm.DriftMetricsError):
        dm.build_calibration_tables(**{**inputs, "b_map": np.full((4, 5), np.inf)})


# --------------------------------------------------------------------------- noise3d golden


@pytest.mark.parametrize("name", sorted(p.stem for p in GOLDEN.glob("*.json")))
def test_noise3d_golden_vectors(name: str) -> None:
    case = _case(name)
    expected = case["expected"]
    if expected["status"] != 0:
        with pytest.raises(dm.DriftMetricsError):
            _call_case(case)
        return
    result = _call_case(case)
    assert result["status"] == 0
    for scalar in SCALARS:
        assert _close(result[scalar], expected["scalars"][scalar]), (
            name,
            scalar,
            result[scalar],
            expected["scalars"][scalar],
        )


def test_noise3d_grouping_is_org_four_and_nuc_three() -> None:
    case = _case("rowcol_components")
    result = _call_case(case)
    s = result["scalars"]
    assert result["org_components"] == pytest.approx(
        {
            "sigma_t_dn": s["DELTA_T"],
            "sigma_tv_dn": s["DELTA_TI"],
            "sigma_th_dn": s["DELTA_TJ"],
            "sigma_tvh_dn": s["DELTA_TIJ"],
            "total_dn": s["DELTA_TOTAL"],
        }
    )
    assert result["nuc_components"] == pytest.approx(
        {
            "sigma_vh_dn": s["DELTA_IJ"],
            "sigma_v_dn": s["DELTA_I"],
            "sigma_h_dn": s["DELTA_J"],
        }
    )
    # explicit: ORG never labels I/J/TIJ as the four grouped terms
    assert set(result["org_components"]) == {
        "sigma_t_dn", "sigma_tv_dn", "sigma_th_dn", "sigma_tvh_dn", "total_dn"
    }
    assert set(result["nuc_components"]) == {"sigma_vh_dn", "sigma_v_dn", "sigma_h_dn"}


def _mixed_frames(rows: int, cols: int, frames: int) -> tuple[np.ndarray, np.ndarray]:
    """Additive four-component structure with one masked pixel (closed form)."""

    t = np.arange(frames) - (frames - 1) / 2.0
    i = np.arange(rows) - (rows - 1) / 2.0
    j = np.arange(cols) - (cols - 1) / 2.0
    a = np.array([10.0, -10.0, 20.0, -20.0, 5.0, -5.0, 0.0, 3.0])[:frames]
    b = np.array([5.0, -5.0, 10.0, -10.0, 2.0])[:rows]
    c = np.array([0.0, 10.0, -10.0, 20.0, -20.0, 4.0])[:cols]
    u = np.array([2.0, -2.0, 2.0, -2.0, 1.0])[:rows]
    v = np.array([1.0, -1.0, 1.0, -1.0, 0.0, 1.0])[:cols]
    p = np.array([3.0, -3.0, 3.0, -3.0, 1.0, -1.0, 0.0, 1.0])[:frames]
    q = np.array([2.0, -2.0, 2.0, -2.0, 1.0])[:rows]
    r = np.array([3.0, -3.0, 3.0, -3.0, 1.0, -1.0, 0.0, 1.0])[:frames]
    s = np.array([2.0, -2.0, 2.0, -2.0, 0.0, 1.0])[:cols]
    x = np.array([1.0, -1.0, 1.0, -1.0, 0.0, 1.0, -1.0, 1.0])[:frames]
    y = np.array([2.0, -2.0, 2.0, -2.0, 1.0])[:rows]
    z = np.array([1.0, -1.0, 1.0, -1.0, 0.0, 1.0])[:cols]
    frame = 1000.0 + a[:, None, None] + b[None, :, None] + c[None, None, :]
    frame = frame + (u[:, None] * v[None, :])[None, :, :]
    frame = frame + (p[:, None] * q[None, :])[:, :, None]
    frame = frame + (r[:, None] * s[None, :])[:, None, :]
    frame = frame + (x[:, None, None] * y[None, :, None] * z[None, None, :])
    mask = np.zeros((rows, cols), dtype=np.uint8)
    mask[rows // 2, cols // 2] = 1
    return np.rint(frame).astype(np.uint16), mask


def test_noise3d_mixed_components_with_masked_pixel() -> None:
    frames, mask = _mixed_frames(4, 6, 5)
    result = dm.compute_noise3d_dn(frames, mask, 4, 6)
    assert result["VALID_PIXEL_COUNT"] == 23
    # the blind pixel keeps invalid_fill in map_ij and is excluded from every mean
    maps = dm.compute_noise3d_dn(frames, mask, 4, 6, include_maps=True)["maps"]
    assert maps["map_ij"][2, 3] == -1.0
    assert maps["map_ij"].shape == (4, 6) and maps["map_ti"].shape == (5, 4)
    assert result["DELTA_TOTAL"] == pytest.approx(
        math.sqrt(sum(result[name] ** 2 for name in SCALARS[:7]))
    )
    assert result["DELTA_SYS"] == pytest.approx(
        math.sqrt(result["DELTA_IJ"] ** 2 + result["DELTA_TIJ"] ** 2)
    )


# --------------------------------------------------------------------------- invalid input


def test_noise3d_rejects_missing_frames_and_bad_input() -> None:
    frames = np.arange(4 * 2 * 3, dtype=np.uint16).reshape(4, 2, 3)
    mask = np.zeros((2, 3), dtype=np.uint8)
    with pytest.raises(dm.DriftMetricsError, match="帧数"):
        dm.compute_noise3d_dn(frames, mask, 2, 3, frame_count=5)
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(frames[:1], mask, 2, 3)  # minimum two frames
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(np.arange(10, dtype=np.uint16), mask, 2, 3)  # partial frame
    bad = frames.astype(np.float64)
    bad[1, 0, 0] = np.nan
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(bad, mask, 2, 3)
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(frames, mask, 2, 3, compute_mode=1)  # NUC needs maps
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(frames, mask, 2, 3, compute_mode=2)
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(frames, mask, 2, 3, hist_interval=0)
    with pytest.raises(dm.DriftMetricsError):
        dm.compute_noise3d_dn(frames, mask, 2, 3, invalid_fill=math.inf)
    # an all-blind row / column must fail, not silently drop
    row_mask = mask.copy()
    row_mask[0, :] = 1
    with pytest.raises(dm.DriftMetricsError, match="每一行"):
        dm.compute_noise3d_dn(frames, row_mask, 2, 3)


def test_noise3d_nuc_frames_are_external_and_clamped() -> None:
    frames = np.full((4, 2, 3), 100, dtype=np.uint16)
    k = np.full((2, 3), 2.0)
    b = np.full((2, 3), 50.0)
    mask = np.zeros((2, 3), dtype=np.uint8)
    mask[0, 0] = 1
    result = dm.compute_noise3d_dn(
        frames, mask, 2, 3, compute_mode=1, k_map=k, b_map=b, b_avg=50.5,
        include_nuc_frames=True,
    )
    nuc = result["nuc_frames"]
    assert nuc.dtype == np.uint16 and nuc.shape == (4, 2, 3)
    # blind pixel pre-filled with clamp(b_avg); valid pixels k*(100-50)+50.5 = 150.5
    assert int(nuc[0, 0, 0]) == 51
    assert int(nuc[0, 1, 1]) == 151  # std::round(150.5)
    assert "maps" not in result and "nuc_frames" not in dm.compute_noise3d_dn(
        frames, mask, 2, 3, compute_mode=1, k_map=k, b_map=b
    )


def _peak_bytes(frames: int, rows: int, cols: int) -> tuple[int, float, dict]:
    raw = (np.arange(frames * rows * cols, dtype=np.uint32) % 4000).astype(np.uint16)
    raw = raw.reshape(frames, rows, cols)
    mask = np.zeros((rows, cols), dtype=np.uint8)
    tracemalloc.start()
    start = time.perf_counter()
    result = dm.compute_noise3d_dn(raw, mask, rows, cols)
    elapsed = time.perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak, elapsed, result


def test_noise3d_large_batch_memory_and_runtime_budget() -> None:
    """Frames are streamed: peak memory does not grow with the frame stack."""

    rows, cols = 128, 160
    frame_bytes = rows * cols * 8
    small_peak, small_elapsed, small = _peak_bytes(8, rows, cols)
    large_peak, large_elapsed, large = _peak_bytes(64, rows, cols)
    assert small["status"] == 0 and large["status"] == 0
    # a full float64 stack would add 56 frames here; streaming adds ~nothing
    assert large_peak - small_peak < 8 * frame_bytes, (small_peak, large_peak, frame_bytes)
    assert large_elapsed < 30.0 and small_elapsed < 15.0

    # the 100x512x640 production batch is ~2 s / bounded memory (measured); this
    # test keeps CI small while pinning the streaming contract above.


# --------------------------------------------------------------------------- Vn / Bn


def test_estimate_vn_bn_is_independent_and_nuc_aware() -> None:
    frames = np.zeros((5, 2, 2), dtype=np.float64)
    for index in range(5):
        frames[index] = index * 2.0  # 0,2,4,6,8 -> mean 4, sample std sqrt(10)
    result = dm.estimate_vn_bn(frames)
    metrics = result.metrics()
    assert metrics["vn_dn"] == pytest.approx(math.sqrt(10.0))
    assert metrics["bn_dn"] == pytest.approx(4.0)
    assert metrics["frame_count"] == 5 and metrics["valid_count"] == 4
    assert not metrics["nuc_applied"]
    # NUC domain: corrected = k*(x-b)+b_avg
    k = np.full((2, 2), 0.5)
    b = np.full((2, 2), 2.0)
    nuc = dm.estimate_vn_bn(frames, k_map=k, b_map=b, b_avg=10.0, nuc=True)
    assert nuc.metrics()["bn_dn"] == pytest.approx(0.5 * (4.0 - 2.0) + 10.0)
    assert nuc.metrics()["vn_dn"] == pytest.approx(0.5 * math.sqrt(10.0))
    single = dm.estimate_vn_bn(frames[:1])
    assert single.metrics()["vn_dn"] == 0.0
    mask = np.ones((2, 2), dtype=np.uint8)
    mask[1, 1] = 0
    masked = dm.estimate_vn_bn(frames, valid_mask=mask)
    assert masked.metrics()["valid_count"] == 3


def test_estimate_vn_bn_rejects_invalid_input() -> None:
    frames = np.zeros((4, 2, 2))
    with pytest.raises(dm.DriftMetricsError):
        dm.estimate_vn_bn(frames, valid_mask=np.zeros((2, 2)))
    with pytest.raises(dm.DriftMetricsError):
        dm.estimate_vn_bn(frames, nuc=True)
    bad = frames.copy()
    bad[0, 0, 0] = np.nan
    with pytest.raises(dm.DriftMetricsError):
        dm.estimate_vn_bn(bad)


def test_verify_bn_residual_and_verdict() -> None:
    passed = dm.verify_bn(10.0, 10.5, rel_tolerance=0.15, abs_tolerance_dn=0.75)
    assert passed["residual_dn"] == pytest.approx(0.5)
    assert passed["tolerance_dn"] == pytest.approx(1.5)
    assert passed["verdict"] == "pass" and passed["passed"]
    failed = dm.verify_bn(100.0, 120.0, rel_tolerance=0.15, abs_tolerance_dn=0.75)
    assert failed["verdict"] == "fail" and not failed["passed"] and failed["note"]
    invalid = dm.verify_bn(None, 12.0)
    assert invalid["verdict"] == "invalid" and invalid["residual_dn"] is None
    with pytest.raises(dm.DriftMetricsError):
        dm.verify_bn(1.0, 2.0, rel_tolerance=-1.0)


# --------------------------------------------------------------------------- NETD / blind


def test_netd_100mk_direction_and_masking() -> None:
    high = np.full((3, 4), 1100.0)
    low = np.full((3, 4), 1000.0)
    vn = np.full((3, 4), 10.0)
    result = dm.estimate_netd(high, low, vn, delta_t_k=0.1)  # 100 mK direction
    assert result.metrics()["netd_mk"] == pytest.approx(10.0)  # 100/SNR, SNR=10
    assert result.metrics()["snr_mean"] == pytest.approx(10.0)
    reversed_result = dm.estimate_netd(low, high, vn, delta_t_k=0.1)
    assert reversed_result.metrics()["netd_mk"] == pytest.approx(10.0)
    mask = np.ones((3, 4), dtype=np.uint8)
    mask[0, 0] = 0
    masked = dm.estimate_netd(high, low, vn, delta_t_k=0.1, valid_mask=mask)
    assert masked.metrics()["valid_count"] == 11
    with pytest.raises(dm.DriftMetricsError):
        dm.estimate_netd(high, low, vn, delta_t_k=0.0)
    with pytest.raises(dm.DriftMetricsError):
        dm.estimate_netd(high, low, np.zeros((3, 4)), delta_t_k=0.1)


def test_find_blind_pixels_categories_and_iterations() -> None:
    response = np.array([[100.0, 100.0, 100.0, 200.0], [100.0, 100.0, 100.0, 100.0],
                         [100.0, 100.0, 100.0, 100.0]])
    vn = np.array([[1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 10.0, 1.0]])
    netd = np.array([[10.0, 10.0, 10.0, 10.0], [10.0, 10.0, 10.0, 10.0],
                     [10.0, 10.0, 10.0, 500.0]])
    result = dm.find_blind_pixels(response, vn, netd, netd_upper_mk=100.0, cycle_upper=5)
    assert result["response_bad_count"] == 1
    assert result["noise_bad_count"] >= 1
    assert result["netd_bad_count"] >= 1
    assert result["total_bad_count"] >= 3  # union, not sum
    assert result["total_bad_rate"] > 0.0 and result["iteration_count"] >= 1
    assert result["valid_ratio"] < 1.0
    with pytest.raises(dm.DriftMetricsError):
        dm.find_blind_pixels(response, vn, netd, cycle_upper=0)
    with pytest.raises(dm.DriftMetricsError):
        dm.find_blind_pixels(response, vn, netd, netd_upper_mk=-1.0)


# --------------------------------------------------------------------------- saturation


def test_saturation_70_percent_guard_is_never_silent_pass() -> None:
    safe = np.full((4, 2, 2), 700.0)
    result = dm.saturation_metrics(safe, 1000.0)
    assert result["well_fill_ratio"] == pytest.approx(0.70)
    assert result["well_fill_gap"] == pytest.approx(0.0)
    assert result["verdict"] == "pass" and result["note"] == ""

    over = np.full((4, 2, 2), 701.0)
    failed = dm.saturation_metrics(over, 1000.0)
    assert failed["well_fill_ratio"] == pytest.approx(0.701)
    assert failed["well_fill_gap"] > 0.0
    assert failed["verdict"] == "fail"
    assert "70%" in failed["note"]

    saturated = np.full((4, 2, 2), 100.0)
    saturated[0, :, :] = 1000.0  # 25% of samples at full well
    sat_result = dm.saturation_metrics(saturated, 1000.0)
    assert sat_result["saturated_ratio"] == pytest.approx(0.25)
    assert sat_result["verdict"] == "fail"
    assert "饱和采样比" in sat_result["note"]

    disabled = dm.saturation_metrics(safe, 1000.0, guard_ratio=0.0)
    assert disabled["verdict"] == "invalid" and disabled["note"]
    with pytest.raises(dm.DriftMetricsError):
        dm.saturation_metrics(safe, 0.0)
    with pytest.raises(dm.DriftMetricsError):
        dm.saturation_metrics(safe, 1000.0, guard_ratio=1.5)
    with pytest.raises(dm.DriftMetricsError):
        dm.saturation_metrics(safe, 1000.0, valid_mask=np.zeros((2, 2)))


# --------------------------------------------------------------------------- flicker


def _flicker_frames(frames: int = 6, rows: int = 8, cols: int = 8) -> np.ndarray:
    rng = np.random.default_rng(11)
    data = np.rint(100.0 + rng.normal(0.0, 1.0, size=(frames, rows, cols))).astype(np.float64)
    return data


def test_flicker_spatial_and_temporal_before_and_after_correction() -> None:
    raw = _flicker_frames()
    raw[:, 0, 0] += np.array([0.0, 60.0, -60.0, 60.0, -60.0, 60.0])  # spatial hot pixel
    corrected = raw.copy()
    corrected[:, 0, 0] = 100.0  # NUC removes the spatial offset
    corrected[0, 1, 1] = 100.0
    corrected[3, 1, 1] = 400.0  # a temporal jump that survives NUC

    result = dm.analyze_flicker(
        raw, corrected, temporal_jump_dn=100.0, std_dev_multiplier=4.0,
        sequence=list(range(raw.shape[0])),
    )
    assert result["corrected_supplied"] is True
    assert result["post"]["spatial"]["flicker_count"] == 1  # the temporal jump is also a per-frame outlier
    assert result["pre"]["spatial"]["flicker_count"] >= 1
    assert result["post"]["temporal"]["jump_count"] == 1
    assert result["post"]["temporal"]["jump_limit_dn"] == 100.0
    assert result["post"]["temporal"]["jump_source"] == "explicit"
    assert result["post"]["temporal"]["valid_pixel_count"] == 64
    assert result["temporal_jump_dn"] == 100.0


def test_flicker_auto_temporal_limit_and_invalid_contracts() -> None:
    rng = np.random.default_rng(3)
    frames = np.rint(500.0 + rng.normal(0.0, 1.0, size=(8, 3, 3))).astype(np.float64)
    auto = dm.analyze_flicker(frames)
    assert auto["post"]["temporal"]["jump_source"] == "auto"
    assert auto["post"]["temporal"]["jump_limit_dn"] > 0.0
    with pytest.raises(dm.DriftMetricsError, match="缺帧"):
        dm.analyze_flicker(frames, sequence=[0, 1, 3, 4, 5, 6, 7, 8])
    with pytest.raises(dm.DriftMetricsError):
        dm.analyze_flicker(frames, sequence=[0, 1, 2])
    with pytest.raises(dm.DriftMetricsError):
        dm.analyze_flicker(frames, exceed_count_threshold=8)
    with pytest.raises(dm.DriftMetricsError):
        dm.analyze_flicker(frames, std_dev_multiplier=0.0)
    with pytest.raises(dm.DriftMetricsError):
        dm.analyze_flicker(frames, np.full((7, 3, 3), 500.0))
    bad = frames.copy()
    bad[2, 1, 1] = np.inf
    with pytest.raises(dm.DriftMetricsError):
        dm.analyze_flicker(bad)


# --------------------------------------------------------------------------- drift series


def _series() -> list[tuple[float, float]]:
    return [(0.0, 100.0), (60.0, 101.0), (120.0, 100.5), (180.0, 102.0)]


def test_drift_series_matches_drift_service_definitions() -> None:
    rows = [{"elapsed_s": x, "mean_dn": y} for x, y in _series()]
    slope = dm.linear_drift_dn_per_min(rows)
    service_slope = drift_service._linear_slope_minutes(_series())
    assert slope == pytest.approx(service_slope)
    noise = dm.noise_1f_dn(rows)
    service_noise = drift_service._noise_1f(
        [{"elapsed_s": x, "mean_dn": y} for x, y in _series()]
    )
    assert noise == pytest.approx(service_noise)
    assert dm.flicker_index(noise, 10.0) == pytest.approx(noise / 10.0)
    assert dm.flicker_index(noise, 0.0) is None
    assert dm.linear_drift_dn_per_min([(0.0, 1.0)]) is None
    assert dm.noise_1f_dn([(0.0, 1.0), (1.0, 2.0)]) is None


def test_evaluate_drift_point_gap_and_verdict() -> None:
    passing = dm.evaluate_drift_point(
        _series(), drift_limit_dn_per_min=1.0, flicker_limit=0.5, bn_dn=10.0
    )
    assert passing["drift_dn_per_min"] is not None
    assert passing["flicker_index"] == pytest.approx(passing["noise_1f"] / 10.0)
    assert passing["gap"] == max(
        value for value in (passing["drift_gap"], passing["flicker_gap"]) if value is not None
    )
    assert passing["verdict"] in {"pass", "fail"}

    over = dm.evaluate_drift_point(
        [(0.0, 0.0), (60.0, 1000.0), (120.0, 2000.0)],
        drift_limit_dn_per_min=1.0,
        flicker_limit=0.5,
        bn_dn=10.0,
    )
    assert over["drift_gap"] > 0.0 and over["verdict"] == "fail" and over["note"]

    saturated = dm.evaluate_drift_point(
        _series(), drift_limit_dn_per_min=1.0, flicker_limit=0.5, bn_dn=10.0,
        well_fill_ratio=0.8,
    )
    assert saturated["verdict"] == "fail" and "阱填充率" in saturated["note"]

    invalid = dm.evaluate_drift_point(
        [(0.0, 1.0)], drift_limit_dn_per_min=1.0, flicker_limit=0.5, bn_dn=10.0
    )
    assert invalid["verdict"] == "invalid" and invalid["note"]


# --------------------------------------------------------------------------- artifacts


def test_matrices_are_external_artifacts(tmp_path: Path) -> None:
    inputs = _calibration_inputs()
    cal = dm.build_calibration_tables(**inputs)
    cal_metrics = cal.metrics()
    assert not any(isinstance(value, np.ndarray) for value in cal_metrics.values())
    cal_path = cal.save_artifacts(tmp_path / "calibration" / "cal_1.npz")
    with np.load(cal_path) as saved:
        assert saved["k_map"].shape == (4, 5)
        assert saved["valid_mask"].dtype == np.uint8

    frames, mask = _mixed_frames(4, 6, 5)
    noise = dm.compute_noise3d_dn(frames, mask, 4, 6, include_maps=True, include_histograms=True)
    assert not any(isinstance(value, np.ndarray) for value in noise["scalars"].values())
    noise_path = dm.save_noise3d_artifacts(tmp_path / "noise" / "noise_1.npz", noise)
    with np.load(noise_path) as saved:
        assert set(saved.files) == {"map_ij", "map_ti", "map_tj", "residual_tij"}

    flicker = dm.analyze_flicker(_flicker_frames(), include_masks=True)
    flicker_path = dm.save_flicker_masks(tmp_path / "flicker" / "flicker_1.npz", flicker)
    with np.load(flicker_path) as saved:
        assert "post_flicker_mask" in saved.files
    with pytest.raises(dm.DriftMetricsError):
        dm.save_flicker_masks(tmp_path / "x.npz", {})


# --------------------------------------------------------------------------- nearstate PR4


def _nearstate_stack(frames: int = 200, rows: int = 8, cols: int = 8) -> np.ndarray:
    rng = np.random.default_rng(20261219)
    stack = 1000.0 + rng.normal(0.0, 1.5, size=(frames, rows, cols))
    return stack


def test_nearstate_standard_frame_contract_100_199_200_and_external_b() -> None:
    stack = _nearstate_stack(200)
    ok = dm.compute_nearstate_flicker_report(
        stack, b_mode="indep_b", b_frames=100, eval_frames=100
    )
    assert ok["split_at"] == 100
    assert ok["eval_frames"] == 100
    assert ok["frame_contract"]["exact"] is True
    assert ok["split_record"]["truncated_b_frames"] == 0
    assert not any("缩短" in item or "切分" in item for item in ok["warnings"])

    with pytest.raises(dm.DriftMetricsError, match="精确|不足|禁止缩短"):
        dm.compute_nearstate_flicker_report(
            stack[:199], b_mode="indep_b", b_frames=100, eval_frames=100
        )
    with pytest.raises(dm.DriftMetricsError, match="精确|不足|禁止缩短"):
        dm.compute_nearstate_flicker_report(
            stack[:100], b_mode="indep_b", b_frames=100, eval_frames=100
        )

    partial_100 = dm.compute_nearstate_flicker_report(
        stack[:100], b_mode="indep_b", b_frames=100, eval_frames=100, allow_partial_frames=True
    )
    assert partial_100["split_at"] == 98 and partial_100["eval_frames"] == 2
    assert partial_100["split_record"]["truncated_b_frames"] == 2
    assert partial_100["frame_contract"]["exact"] is False
    assert partial_100["warnings"]

    partial_199 = dm.compute_nearstate_flicker_report(
        stack[:199], b_mode="indep_b", b_frames=100, eval_frames=100, allow_partial_frames=True
    )
    assert partial_199["split_at"] == 100 and partial_199["eval_frames"] == 99
    assert partial_199["split_record"]["truncated_b_frames"] == 0
    assert partial_199["frame_contract"]["exact"] is False

    with pytest.raises(dm.DriftMetricsError, match="external_b"):
        dm.compute_nearstate_flicker_report(stack[:100], b_mode="external_b")
    external_b = np.full((8, 8), 1000.0)
    external_b[2, 2] -= 90.0
    ext = dm.compute_nearstate_flicker_report(
        stack[:100], b_mode="external_b", external_b=external_b,
        dn_thresholds=(50.0, 70.0), min_exceed_counts=(5,),
    )
    assert ext["b_mode"] == "external_b"
    assert ext["eval_frames"] == 100
    assert ext["bill_b_fpn_drift"]["fixed_residual_counts"]["70dn"]["net_count"] >= 1


def test_nearstate_same_eval_comparison_diagnostics_dual_temp_and_stripes() -> None:
    rows = cols = 12
    rng = np.random.default_rng(41)
    base = 1000.0 + rng.normal(0.0, 0.3, size=(rows, cols))
    frames = base[None, :, :] + rng.normal(0.0, 1.0, size=(20, rows, cols))
    # Fixed offset fixture: pixel (1, 1) is +90 DN in every frame.
    frames[:, 1, 1] += 90.0
    # Slow jump fixture: pixel (2, 2) steps +100 DN only in the last 10 frames.
    frames[10:, 2, 2] += 100.0
    # Overlap fixture: pixel (3, 3) has both fixed offset and slow jump.
    frames[:, 3, 3] += 90.0
    frames[10:, 3, 3] += 100.0
    b_map = base.copy()
    dead = np.zeros((rows, cols), dtype=np.uint8)
    dead[0, 0] = 1
    dead_count = int(dead.sum())
    vn_low = np.full((rows, cols), 10.0)
    vn_high = np.full((rows, cols), 10.0)
    vn_high[4, 4] = 50.0

    report = dm.compute_nearstate_flicker_report(
        frames, b_mode="external_b", external_b=b_map, blind_mask=dead,
        dn_thresholds=(70.0,), mad_factors=(4.0,), min_exceed_counts=(5,),
        vn_low=vn_low, vn_high=vn_high, dead_mask=dead, threshold_factor=2.0,
    )
    diag = report["diagnostics"]
    assert diag["fixed_offset"]["triggered"] is True
    assert diag["fixed_offset"]["pixel_count"] >= 2
    assert diag["slow_jump"]["triggered"] is True
    assert diag["slow_jump"]["pixel_count"] >= 2
    assert diag["blind_pixels_from_fixed_residual"] == 0
    # fixed residual is never automatically subtracted into the blind mask
    assert report["blind_pixels"] == dead_count
    assert report["valid_pixels"] == rows * cols - dead_count

    comparison = report["same_eval_comparison"]
    columns = comparison["columns"]
    assert any(col["kind"] == "fixed_dn" and col["comparator"] == ">" for col in columns)
    assert any(col["kind"] == "full_array_sigma" for col in columns)
    assert any(col["kind"] == "mad" for col in columns)
    for col in columns:
        assert col["threshold"] is not None
        assert col["comparator"] in {">", ">="}
        assert "exceed_frame_count" in col and "jump_count" in col
        assert col["denominator_pixels"] > 0 and col["denominator_frames"] == 20
    assert comparison["fixed_residual_pixels"] >= 2
    assert comparison["temporal_anomaly_pixels"] >= 1
    assert comparison["intersection_pixels"] >= 1

    cross = report["dual_temp_cross_check"]
    assert cross["threshold_factor"] == 2.0
    assert cross["extra_blind_pixels"] == 1
    assert cross["single_valid_pixels"] == rows * cols - dead_count
    assert cross["dual_valid_pixels"] == rows * cols - dead_count - 1
    assert "fixed_exceed_single" in cross and "fixed_exceed_dual" in cross
    report_strict_factor = dm.compute_nearstate_flicker_report(
        frames, b_mode="external_b", external_b=b_map, blind_mask=dead,
        vn_low=vn_low, vn_high=vn_high, dead_mask=dead, threshold_factor=5.0,
    )
    assert report_strict_factor["dual_temp_cross_check"]["extra_blind_pixels"] == 0

    # Row stripes are retained as noise with raw + excluded comparison, not blind pixels.
    stripe_frames = base[None, :, :] + rng.normal(0.0, 0.5, size=(12, rows, cols))
    stripe_frames[:, ::2, :] += 25.0
    stripe_b = np.full((rows, cols), 1000.0)
    stripe_report = dm.compute_nearstate_flicker_report(
        stripe_frames, b_mode="external_b", external_b=stripe_b, blind_mask=dead,
        dn_thresholds=(10.0,), min_exceed_counts=(5,),
    )
    stripes = stripe_report["stripe_analysis"]
    assert stripes["detected"] is True and stripes["retained_as_noise"] is True
    assert stripes["raw"]["fixed_exceed_pixels"] > 0
    assert "excluded" in stripes and stripes["excluded"]["denominator_pixels"] < rows * cols
    assert stripes["excluded_from_blind"] is False
    assert stripe_report["blind_pixels"] == dead_count


def test_nearstate_fixed_offset_and_slow_jump_triggered_separately() -> None:
    rows = cols = 8
    rng = np.random.default_rng(99)
    base = 1000.0 + rng.normal(0.0, 0.2, size=(rows, cols))
    noise = rng.normal(0.0, 0.8, size=(20, rows, cols))

    fixed_frames = base[None] + noise
    fixed_frames[:, 1, 1] += 90.0
    fixed_report = dm.compute_nearstate_flicker_report(
        fixed_frames, b_mode="external_b", external_b=base, dn_thresholds=(70.0,)
    )
    assert fixed_report["diagnostics"]["fixed_offset"]["triggered"] is True
    assert fixed_report["diagnostics"]["slow_jump"]["triggered"] is False

    jump_frames = base[None] + noise
    jump_frames[10:, 2, 2] += 100.0
    jump_report = dm.compute_nearstate_flicker_report(
        jump_frames, b_mode="external_b", external_b=base, dn_thresholds=(70.0,)
    )
    assert jump_report["diagnostics"]["slow_jump"]["triggered"] is True
    assert jump_report["diagnostics"]["fixed_offset"]["triggered"] is False
