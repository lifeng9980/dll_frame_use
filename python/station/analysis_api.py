"""Typed wrappers around ``IR_analysis.dll`` (FrameStatistics, GB/GJB, 3D noise, 2-point NUC, flicker).

All ctypes structures and DLL loading live in :mod:`sdk_binding`; this module only adds the
array shaping, keyword-only argument discipline and the result normalisation used by the
station purposes.  ``sample_std`` stays an explicit keyword everywhere because the published
metric definitions distinguish the population (``N``, GB/GJB) and sample (``N-1``,
``temporal_noise``) conventions.
"""
from __future__ import annotations

import ctypes as c
from typing import TYPE_CHECKING

import numpy as np

from sdk_binding import (  # noqa: F401 - re-exported for existing callers/tests
    D,
    I,
    IR_NOISE3D_MODE_NUC,
    IR_NOISE3D_MODE_ORG,
    IR_SPATIAL_FILTER_BOX_MEAN,
    IR_SPATIAL_FILTER_GAUSSIAN,
    IR_TYPE_U16,
    IR_TYPE_U32,
    IRArrayView,
    IRCalcParameters,
    IRFlickerSummary,
    IRGbBadPixelMasks,
    IRGbBadPixelSummary,
    IRGbCriteria,
    IRGbSummary,
    IRGjbBadPixelMasks,
    IRGjbBadPixelSummary,
    IRGjbClusterStats,
    IRGjbCriteria,
    IRGjbSummary,
    IRMapSummary,
    IRNoise3DCalibOutputs,
    IRNoise3DCalibParams,
    IRNoise3DComputeOutputs,
    IRNoise3DComputeParams,
    P,
    U8,
    bind_analysis_dll,
    call_sdk,
)

if TYPE_CHECKING:
    from config_loader import GbCriteria, GjbCalcParams, GjbCriteria, Noise3dCriteria


IR_NOISE3D_STAT_COUNT = 32
IR_NOISE3D_SCALAR_COUNT = 16

# ``IRNoise3DComputeOutputs.scalars`` / ``IRNoise3DCalibOutputs.stats`` indices (IR_analysis.h).
NOISE3D_SCALARS = {
    "delta_t": 0, "delta_i": 1, "delta_j": 2, "delta_ij": 3,
    "delta_ti": 4, "delta_tj": 5, "delta_tij": 6, "delta_total": 7,
    "delta_sys": 8, "global_mean": 9, "valid_pixel_count": 10,
    "valid_sample_count": 11, "frame_count": 12, "rows": 13, "cols": 14,
}

NOISE3D_CALIB_STATS = {
    "response_mean": 0, "response_low": 1, "response_high": 2,
    "response_blind_count": 3, "response_blind_ratio": 4,
    "rms_mean": 5, "rms_low": 6, "rms_high": 7,
    "rms_blind_count": 8, "rms_blind_ratio": 9,
    "total_blind_count": 10, "total_blind_ratio": 11,
    "valid_count": 12, "valid_ratio": 13, "b_avg": 14, "k_mean_valid": 15,
}


def _bind_analysis_dll(analysis_dll):
    """Backwards-compatible alias for :func:`sdk_binding.bind_analysis_dll`."""
    return bind_analysis_dll(analysis_dll)


def _call_analysis(analysis_dll, name, *args):
    """Backwards-compatible alias for :func:`sdk_binding.call_sdk`."""
    return call_sdk(analysis_dll, name, *args)


def _to_c_calc_params(calc: GjbCalcParams) -> IRCalcParameters:
    return IRCalcParameters(
        float(calc.t0_c),
        float(calc.t1_c),
        float(calc.pixel_pitch_um),
        float(calc.emissivity),
        float(calc.system_gain),
        float(calc.adc_swing_v),
        float(calc.f_number),
        float(calc.vmax_per_count),
        int(calc.integration_time_us),
        int(calc.invalid_integration_us),
        int(calc.digital_full),
        0,
    )


def _contig_f64(arr, rows=None, cols=None):
    out = np.ascontiguousarray(arr, dtype=np.float64)
    if out.ndim != 2:
        raise ValueError(f"期望二维矩阵，实际 shape={out.shape}")
    if rows is not None and out.shape != (rows, cols):
        raise ValueError(f"矩阵维度不一致: {out.shape} != {(rows, cols)}")
    if not np.isfinite(out).all():
        raise ValueError("输入二维矩阵包含 NaN 或 Inf")
    return out


def _contig_mask(mask, rows, cols):
    out = np.ascontiguousarray(mask, dtype=np.uint8)
    if out.shape != (rows, cols):
        raise ValueError(f"掩码维度不一致: {out.shape} != {(rows, cols)}")
    return out


def _ptr(array, ctype=D):
    return None if array is None else array.ctypes.data_as(P(ctype))


def _frame_view(frames_u16):
    """Validate a ``[F,H,W]`` uint16/uint32 stack and build its ``IRArrayView``."""
    arr = np.asarray(frames_u16)
    if arr.dtype == np.uint16:
        dtype_code = IR_TYPE_U16
    elif arr.dtype == np.uint32:
        dtype_code = IR_TYPE_U32
    else:
        raise TypeError(f"帧栈仅支持 uint16 或 uint32，当前 dtype={arr.dtype}")
    arr = np.ascontiguousarray(arr)
    if arr.ndim != 3:
        raise ValueError(f"帧栈必须为 3D [F,H,W]，实际 shape={arr.shape}")
    frames, rows, cols = arr.shape
    view = IRArrayView(arr.ctypes.data, arr.nbytes, dtype_code, cols, rows, frames)
    return arr, view, frames, rows, cols


# --------------------------------------------------------------------------- frame statistics
def compute_frame_stats(analysis_dll, frames_u16, *, sample_std: int):
    """Explicit keyword-only sample_std enforces N (0, GB/GJB) vs N-1 (1, temporal_noise) separation."""
    if sample_std not in (0, 1):
        raise ValueError("sample_std 必须为 0 (总体 N) 或 1 (样本 N-1)")
    arr, view, frames, rows, cols = _frame_view(frames_u16)
    del frames

    mean_map = np.empty((rows, cols), dtype=np.float64)
    std_map = np.empty((rows, cols), dtype=np.float64)
    summary = (D * 2)()
    _call_analysis(
        analysis_dll,
        "IR_FrameStatistics",
        c.byref(view),
        int(sample_std),
        mean_map.ctypes.data_as(P(D)),
        std_map.ctypes.data_as(P(D)),
        mean_map.size,
        summary,
        2,
    )
    return mean_map, std_map, (float(summary[0]), float(summary[1]))


def frame_statistics_nuc(analysis_dll, frames_u16, *, sample_std, k_map=None, b_map=None,
                         dark_map=None, valid_mask=None, with_maps=True):
    """``IR_FrameStatisticsNuc``: single-pass Welford statistics on ``k*raw + b - dark``.

    ``k_map``/``b_map`` must both be given or both omitted (SDK rule).  Only works for lossless
    U16/U32 raw frames.
    """
    if sample_std not in (0, 1):
        raise ValueError("sample_std 必须为 0 (总体 N) 或 1 (样本 N-1)")
    if (k_map is None) != (b_map is None):
        raise ValueError("k_map 与 b_map 必须同时提供或同时省略")
    arr, view, frames, rows, cols = _frame_view(frames_u16)

    k_arr = None if k_map is None else _contig_f64(k_map, rows, cols)
    b_arr = None if b_map is None else _contig_f64(b_map, rows, cols)
    dark_arr = None if dark_map is None else _contig_f64(dark_map, rows, cols)
    mask_arr = None if valid_mask is None else _contig_mask(valid_mask, rows, cols)

    mean_map = np.empty((rows, cols), dtype=np.float64)
    std_map = np.empty((rows, cols), dtype=np.float64)
    summary = (D * 2)()
    _call_analysis(
        analysis_dll,
        "IR_FrameStatisticsNuc",
        c.byref(view),
        int(sample_std),
        _ptr(k_arr),
        _ptr(b_arr),
        _ptr(dark_arr),
        _ptr(mask_arr, U8),
        mean_map.ctypes.data_as(P(D)),
        std_map.ctypes.data_as(P(D)),
        mean_map.size,
        summary,
        2,
    )
    result = {
        "frames": int(frames),
        "shape": [int(rows), int(cols)],
        "mean_dn": float(summary[0]),
        "temporal_noise_dn": float(summary[1]),
        "nuc_applied": k_arr is not None,
        "dark_subtracted": dark_arr is not None,
    }
    if with_maps:
        result["mean_map"] = mean_map
        result["std_map"] = std_map
    return result


# --------------------------------------------------------------------------- two-point NUC
def build_two_point_nuc(analysis_dll, v1_map, v2_map, *, valid_mask=None,
                        single_point_ref_map=None):
    """``IR_BuildTwoPointNucF64``: K = (mean1-mean2)/(v1-v2), B = mean1 - K*v1 (DN domain).

    Zero-difference pixels (``v1 == v2``) are handled inside the SDK by ``safeDivide`` which
    yields ``K = 0``, ``B = mean1`` — the published library behaviour is never altered here;
    callers detect those pixels from their own inputs.
    """
    v1 = _contig_f64(v1_map)
    rows, cols = v1.shape
    v2 = _contig_f64(v2_map, rows, cols)
    mask = None if valid_mask is None else _contig_mask(valid_mask, rows, cols)
    ref = None if single_point_ref_map is None else _contig_f64(single_point_ref_map, rows, cols)

    k_map = np.empty((rows, cols), dtype=np.float64)
    b_map = np.empty((rows, cols), dtype=np.float64)
    summary = (D * 4)()
    _call_analysis(
        analysis_dll,
        "IR_BuildTwoPointNucF64",
        v1.ctypes.data_as(P(D)),
        v2.ctypes.data_as(P(D)),
        _ptr(mask, U8),
        _ptr(ref),
        rows,
        cols,
        v1.size,
        k_map.ctypes.data_as(P(D)),
        b_map.ctypes.data_as(P(D)),
        summary,
        4,
    )
    return {
        "k_map": k_map,
        "b_map": b_map,
        "mean_v1": float(summary[0]),
        "mean_v2": float(summary[1]),
        "mean_ref": float(summary[2]),
        "valid_count": int(summary[3]),
    }


def apply_affine_map(analysis_dll, in_map, k_map, b_map):
    """``IR_ApplyAffineMapF64``: ``out = k * in + b`` elementwise."""
    source = _contig_f64(in_map)
    rows, cols = source.shape
    k_arr = _contig_f64(k_map, rows, cols)
    b_arr = _contig_f64(b_map, rows, cols)
    out = np.empty((rows, cols), dtype=np.float64)
    _call_analysis(
        analysis_dll,
        "IR_ApplyAffineMapF64",
        source.ctypes.data_as(P(D)),
        k_arr.ctypes.data_as(P(D)),
        b_arr.ctypes.data_as(P(D)),
        rows,
        cols,
        source.size,
        out.ctypes.data_as(P(D)),
    )
    return out


# --------------------------------------------------------------------------- GB / GJB
def evaluate_gb_maps(analysis_dll, v1_map, v2_map, vn_map, calc_params: GjbCalcParams,
                     criteria: GbCriteria, with_masks=True):
    v1 = _contig_f64(v1_map)
    rows, cols = v1.shape
    v2 = _contig_f64(v2_map, rows, cols)
    vn = _contig_f64(vn_map, rows, cols)
    c_params = _to_c_calc_params(calc_params)
    c_crit = IRGbCriteria(
        float(criteria.response_upper),
        float(criteria.response_lower),
        float(criteria.noise_upper),
        float(criteria.netd_upper),
        float(criteria.short_bad_threshold),
        float(criteria.open_bad_threshold),
        int(criteria.cycle_upper),
        0,
    )
    summary = IRGbSummary()
    masks_ptr = None
    mask_arrays = {}
    if with_masks:
        for key in ("valid_mask", "total_bad_mask", "response_bad_mask", "noise_bad_mask",
                    "netd_bad_mask", "short_bad_mask", "open_bad_mask"):
            mask_arrays[key] = np.empty((rows, cols), dtype=np.uint8)
        masks_struct = IRGbBadPixelMasks(
            mask_arrays["valid_mask"].ctypes.data_as(P(U8)),
            mask_arrays["total_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["response_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["noise_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["netd_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["short_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["open_bad_mask"].ctypes.data_as(P(U8)),
            v1.size,
        )
        masks_ptr = c.byref(masks_struct)

    _call_analysis(
        analysis_dll,
        "IR_GbEvaluateMaps",
        v1.ctypes.data_as(P(D)),
        v2.ctypes.data_as(P(D)),
        vn.ctypes.data_as(P(D)),
        rows,
        cols,
        v1.size,
        c.byref(c_params),
        c.byref(c_crit),
        c.byref(summary),
        masks_ptr,
    )
    return {
        "volts_per_count": float(summary.volts_per_count),
        "before_avg_netd_mk": float(summary.before_avg_netd_mk),
        "after_avg_netd_mk": float(summary.after_avg_netd_mk),
        "after_avg_responsivity": float(summary.after_avg_responsivity),
        "after_response_nonuniformity_pct": float(summary.after_response_nonuniformity_pct),
        "after_avg_detectivity": float(summary.after_avg_detectivity),
        "short_bad_pixel_count": int(summary.short_bad_pixel_count),
        "open_bad_pixel_count": int(summary.open_bad_pixel_count),
        "total_bad_count": int(summary.bad_pixels.total_bad_count),
        "total_bad_rate_pct": float(summary.bad_pixels.total_bad_rate_pct),
        "chip_grade": int(summary.bad_pixels.chip_grade),
        "masks": mask_arrays,
    }


def evaluate_gjb_maps(analysis_dll, v1_map, v2_map, vn_map, vm_map, calc_params: GjbCalcParams,
                      criteria: GjbCriteria, with_masks=True):
    v1 = _contig_f64(v1_map)
    rows, cols = v1.shape
    v2 = _contig_f64(v2_map, rows, cols)
    vn = _contig_f64(vn_map, rows, cols)
    vm = _contig_f64(vm_map, rows, cols)

    c_params = _to_c_calc_params(calc_params)
    c_crit = IRGjbCriteria(
        float(criteria.k1),
        float(criteria.k2),
        float(criteria.k3),
        float(criteria.k4),
        int(criteria.cycle_upper),
        0,
    )
    summary = IRGjbSummary()
    masks_ptr = None
    mask_arrays = {}
    if with_masks:
        for key in ("valid_mask", "total_bad_mask", "k1_bad_mask", "k2_bad_mask",
                    "k3_bad_mask", "k4_bad_mask", "block_filtered_bad_mask"):
            mask_arrays[key] = np.empty((rows, cols), dtype=np.uint8)
        masks_struct = IRGjbBadPixelMasks(
            mask_arrays["valid_mask"].ctypes.data_as(P(U8)),
            mask_arrays["total_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["k1_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["k2_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["k3_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["k4_bad_mask"].ctypes.data_as(P(U8)),
            mask_arrays["block_filtered_bad_mask"].ctypes.data_as(P(U8)),
            v1.size,
        )
        masks_ptr = c.byref(masks_struct)

    _call_analysis(
        analysis_dll,
        "IR_GjbEvaluateMaps",
        v1.ctypes.data_as(P(D)),
        v2.ctypes.data_as(P(D)),
        vn.ctypes.data_as(P(D)),
        vm.ctypes.data_as(P(D)),
        rows,
        cols,
        v1.size,
        c.byref(c_params),
        c.byref(c_crit),
        c.byref(summary),
        masks_ptr,
    )
    bp = summary.bad_pixels
    return {
        "before_avg_pixel_response_count": float(summary.before_avg_pixel_response_count),
        "before_avg_pixel_response_voltage": float(summary.before_avg_pixel_response_voltage),
        "volts_per_count": float(summary.volts_per_count),
        "before_avg_snr": float(summary.before_avg_snr),
        "fov": float(summary.fov),
        "irradiance_power_diff": float(summary.irradiance_power_diff),
        "before_avg_noise_voltage_v": float(summary.before_avg_noise_voltage_v),
        "before_avg_netd_mk": float(summary.before_avg_netd_mk),
        "before_avg_detectivity": float(summary.before_avg_detectivity),
        "before_avg_responsivity": float(summary.before_avg_responsivity),
        "after_avg_response_voltage_v": float(summary.after_avg_response_voltage_v),
        "after_avg_responsivity": float(summary.after_avg_responsivity),
        "after_avg_nep_w": float(summary.after_avg_nep_w),
        "after_response_nonuniformity_pct": float(summary.after_response_nonuniformity_pct),
        "after_avg_noise_voltage_mv": float(summary.after_avg_noise_voltage_mv),
        "after_avg_netd_mk": float(summary.after_avg_netd_mk),
        "after_avg_detectivity": float(summary.after_avg_detectivity),
        "after_spatial_noise": float(summary.after_spatial_noise),
        "after_max_dynamic_range_db": float(summary.after_max_dynamic_range_db),
        "after_rfpn_v": float(summary.after_rfpn_v),
        "bad_pixels": {
            "total_bad_rate_pct": float(bp.total_bad_rate_pct),
            "total_bad_count": int(bp.total_bad_count),
            "iteration_count": int(bp.iteration_count),
            "center_3x3_block_count": int(bp.center_3x3_block_count),
            "filtered_4x4_block_count": int(bp.filtered_4x4_block_count),
            "total_clusters_gt_35": int(bp.total_clusters.count_gt_35),
        },
        "masks": mask_arrays,
    }


# --------------------------------------------------------------------------- 3D noise
def compute_noise3d_org(analysis_dll, frames_u16, total_blind_mask=None, hist_interval=100):
    arr = np.asarray(frames_u16)
    if arr.dtype != np.uint16:
        raise TypeError(f"compute_noise3d_org 仅支持 uint16 帧栈，当前 dtype={arr.dtype}")
    arr = np.ascontiguousarray(arr)
    if arr.ndim != 3:
        raise ValueError(f"frames_u16 必须为 3D [F,H,W]，实际 shape={arr.shape}")
    frames, rows, cols = arr.shape
    if total_blind_mask is None:
        mask = np.zeros((rows, cols), dtype=np.uint8)
    else:
        mask = np.ascontiguousarray(total_blind_mask, dtype=np.uint8)
        if mask.shape != (rows, cols):
            raise ValueError(f"total_blind_mask shape {mask.shape} != {(rows, cols)}")

    params = IRNoise3DComputeParams(IR_NOISE3D_MODE_ORG, 1, int(hist_interval), 0, 0.0, -999.0)
    scalars = (D * IR_NOISE3D_SCALAR_COUNT)()
    hist = (D * (4 * int(hist_interval)))()
    hist_meta = (D * 12)()
    map_ij = np.empty((rows, cols), dtype=np.float64)
    map_ti = np.empty((frames, rows), dtype=np.float64)
    map_tj = np.empty((frames, cols), dtype=np.float64)
    outputs = IRNoise3DComputeOutputs(
        scalars,
        hist,
        hist_meta,
        map_ij.ctypes.data_as(P(D)),
        map_ti.ctypes.data_as(P(D)),
        map_tj.ctypes.data_as(P(D)),
        None,
        4 * int(hist_interval),
        rows * cols,
        frames * rows,
        frames * cols,
        IR_NOISE3D_SCALAR_COUNT,
        12,
        0,
        0,
    )
    view = IRArrayView(arr.ctypes.data, arr.nbytes, IR_TYPE_U16, cols, rows, frames)
    _call_analysis(
        analysis_dll,
        "IR_Noise3DComputeFramesDn",
        c.byref(view),
        mask.ctypes.data_as(P(U8)),
        mask.size,
        None,
        None,
        0,
        c.byref(params),
        c.byref(outputs),
    )
    result = {name: float(scalars[index]) for name, index in NOISE3D_SCALARS.items()}
    for name in ("valid_pixel_count", "valid_sample_count", "frame_count", "rows", "cols"):
        result[name] = int(scalars[NOISE3D_SCALARS[name]])
    return result


def calib_params_from_criteria(criteria: Noise3dCriteria) -> IRNoise3DCalibParams:
    """Map ``analysis.noise3d_criteria`` onto the SDK first-stage calibration parameters."""
    return IRNoise3DCalibParams(
        float(criteria.response_lower_mul),
        float(criteria.response_upper_mul),
        float(criteria.rms_lower_mul),
        float(criteria.rms_upper_mul),
        float(criteria.k_epsilon),
    )


def build_noise3d_calib(analysis_dll, mean_high_map, mean_low_map, rms_map, b_map,
                        *, params=None, with_masks=True):
    """``IR_Noise3DBuildCalibDn``: first-stage blind-pixel masks plus the K map."""
    high = _contig_f64(mean_high_map)
    rows, cols = high.shape
    low = _contig_f64(mean_low_map, rows, cols)
    rms = _contig_f64(rms_map, rows, cols)
    bias = _contig_f64(b_map, rows, cols)
    c_params = params if params is not None else IRNoise3DCalibParams(0.6, 1.6, 0.0, 2.0, 1.0e-5)

    stats = (D * IR_NOISE3D_STAT_COUNT)()
    mask_arrays = {}
    if with_masks:
        for key in ("response_blind_mask", "rms_blind_mask", "total_blind_mask", "valid_mask"):
            mask_arrays[key] = np.empty((rows, cols), dtype=np.uint8)
    k_map = np.empty((rows, cols), dtype=np.float64)
    outputs = IRNoise3DCalibOutputs(
        _ptr(mask_arrays.get("response_blind_mask"), U8),
        _ptr(mask_arrays.get("rms_blind_mask"), U8),
        _ptr(mask_arrays.get("total_blind_mask"), U8),
        _ptr(mask_arrays.get("valid_mask"), U8),
        k_map.ctypes.data_as(P(D)),
        stats,
        k_map.size,
        IR_NOISE3D_STAT_COUNT,
        0,
    )
    _call_analysis(
        analysis_dll,
        "IR_Noise3DBuildCalibDn",
        high.ctypes.data_as(P(D)),
        low.ctypes.data_as(P(D)),
        rms.ctypes.data_as(P(D)),
        bias.ctypes.data_as(P(D)),
        rows,
        cols,
        high.size,
        c.byref(c_params),
        c.byref(outputs),
    )
    result = {"k_map": k_map, "masks": mask_arrays}
    for name, index in NOISE3D_CALIB_STATS.items():
        result[name] = (int(stats[index]) if name.endswith("_count")
                        else float(stats[index]))
    return result


# --------------------------------------------------------------------------- flicker (RTS)
def flicker_detect(analysis_dll, frames_u16, *, std_dev_multiplier=5.0,
                   exceed_count_threshold=5, k_map=None, b_map=None, valid_mask=None,
                   with_maps=True):
    """``IR_FlickerDetect``: per-frame population-sigma exceedance counting.

    The SDK skips pixels whose raw value is 0 (or whose NUC value is 0/non-finite), so the
    caller must treat ``valid_pixel_count`` as the denominator of the flicker ratio.
    """
    if (k_map is None) != (b_map is None):
        raise ValueError("k_map 与 b_map 必须同时提供或同时省略")
    arr, view, frames, rows, cols = _frame_view(frames_u16)
    k_arr = None if k_map is None else _contig_f64(k_map, rows, cols)
    b_arr = None if b_map is None else _contig_f64(b_map, rows, cols)
    mask_arr = None if valid_mask is None else _contig_mask(valid_mask, rows, cols)

    summary = IRFlickerSummary()
    exceed = np.zeros((rows, cols), dtype=np.int32) if with_maps else None
    flicker_mask = np.zeros((rows, cols), dtype=np.uint8) if with_maps else None
    frame_means = np.zeros((frames,), dtype=np.float64) if with_maps else None
    frame_sigmas = np.zeros((frames,), dtype=np.float64) if with_maps else None
    _call_analysis(
        analysis_dll,
        "IR_FlickerDetect",
        c.byref(view),
        _ptr(k_arr),
        _ptr(b_arr),
        _ptr(mask_arr, U8),
        float(std_dev_multiplier),
        int(exceed_count_threshold),
        c.byref(summary),
        None if exceed is None else exceed.ctypes.data_as(P(I)),
        None if flicker_mask is None else flicker_mask.ctypes.data_as(P(U8)),
        rows * cols,
        None if frame_means is None else frame_means.ctypes.data_as(P(D)),
        None if frame_sigmas is None else frame_sigmas.ctypes.data_as(P(D)),
        int(frames),
    )
    result = {
        "std_dev_multiplier": float(summary.std_dev_multiplier),
        "flicker_ratio_pct": float(summary.flicker_ratio_pct),
        "mean_frame_mean_dn": float(summary.mean_frame_mean_dn),
        "mean_frame_sigma_dn": float(summary.mean_frame_sigma_dn),
        "exceed_count_threshold": int(summary.exceed_count_threshold),
        "frame_count": int(summary.frame_count),
        "valid_pixel_count": int(summary.valid_pixel_count),
        "flicker_count": int(summary.flicker_count),
        "nuc_applied": k_arr is not None,
    }
    if with_maps:
        result["exceed_count_map"] = exceed
        result["flicker_mask"] = flicker_mask
        result["frame_means"] = frame_means
        result["frame_sigmas"] = frame_sigmas
        result["max_exceed_frames"] = int(exceed.max()) if exceed.size else 0
    return result


# --------------------------------------------------------------------------- map summary
def map_summary(analysis_dll, map_f64, *, valid_mask=None, roi=None, percentile_low=0.0,
                percentile_high=100.0):
    """``IR_MapSummaryF64``: mean/pop-std/sample-std/min/max/span and percentile span."""
    source = _contig_f64(map_f64)
    rows, cols = source.shape
    mask = None if valid_mask is None else _contig_mask(valid_mask, rows, cols)
    roi_x, roi_y, roi_w, roi_h = (0, 0, 0, 0) if roi is None else tuple(int(v) for v in roi)
    summary = IRMapSummary()
    _call_analysis(
        analysis_dll,
        "IR_MapSummaryF64",
        source.ctypes.data_as(P(D)),
        _ptr(mask, U8),
        rows,
        cols,
        source.size,
        roi_x,
        roi_y,
        roi_w,
        roi_h,
        float(percentile_low),
        float(percentile_high),
        c.byref(summary),
    )
    return {
        "mean": float(summary.mean),
        "pop_std": float(summary.pop_std),
        "sample_std": float(summary.sample_std),
        "min_val": float(summary.min_val),
        "max_val": float(summary.max_val),
        "span": float(summary.span),
        "percentile_low": float(summary.percentile_low),
        "percentile_high": float(summary.percentile_high),
        "percentile_span": float(summary.percentile_span),
        "valid_count": int(summary.valid_count),
    }
