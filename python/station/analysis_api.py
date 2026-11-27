"""Thin pure-C ABI ctypes bindings for IR_analysis.dll (GB, GJB, Noise3D, FrameStatistics)."""
from __future__ import annotations

import ctypes as c
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from config_loader import GbCriteria, GjbCalcParams, GjbCriteria


D = c.c_double
I = c.c_int32
I64 = c.c_int64
U8 = c.c_uint8
U64 = c.c_uint64
P = c.POINTER

IR_TYPE_U16 = 2
IR_TYPE_U32 = 3
IR_NOISE3D_MODE_ORG = 0
IR_NOISE3D_MODE_NUC = 1


class IRArrayView(c.Structure):
    _fields_ = [
        ("data", c.c_void_p),
        ("byte_size", U64),
        ("data_type", I),
        ("width", I),
        ("height", I),
        ("frames", I),
    ]


class IRCalcParameters(c.Structure):
    _fields_ = [
        ("t0_c", D),
        ("t1_c", D),
        ("pixel_pitch_um", D),
        ("emissivity", D),
        ("system_gain", D),
        ("adc_swing_v", D),
        ("f_number", D),
        ("vmax_per_count", D),
        ("integration_time_us", I),
        ("invalid_integration_us", I),
        ("digital_full", I),
        ("reserved", I),
    ]


class IRGbCriteria(c.Structure):
    _fields_ = [
        ("response_upper", D),
        ("response_lower", D),
        ("noise_upper", D),
        ("netd_upper", D),
        ("short_bad_threshold", D),
        ("open_bad_threshold", D),
        ("cycle_upper", I),
        ("reserved", I),
    ]


class IRGbBadPixelSummary(c.Structure):
    _fields_ = [
        ("total_bad_rate_pct", D),
        ("response_bad_count", I),
        ("response_upper_bad_count", I),
        ("response_lower_bad_count", I),
        ("noise_bad_count", I),
        ("netd_bad_count", I),
        ("total_bad_count", I),
        ("iteration_count", I),
        ("chip_grade", I),
        ("cluster_counts", (I * 5) * 3),
        ("reserved", I),
    ]


class IRGbBadPixelMasks(c.Structure):
    _fields_ = [
        ("valid_mask", P(U8)),
        ("total_bad_mask", P(U8)),
        ("response_bad_mask", P(U8)),
        ("noise_bad_mask", P(U8)),
        ("netd_bad_mask", P(U8)),
        ("short_bad_mask", P(U8)),
        ("open_bad_mask", P(U8)),
        ("pixel_capacity", I64),
    ]


class IRGbSummary(c.Structure):
    _fields_ = [
        ("before_avg_pixel_response_count", D),
        ("before_avg_pixel_response_voltage", D),
        ("volts_per_count", D),
        ("before_avg_snr", D),
        ("irradiance_power_diff", D),
        ("before_avg_blackbody_response", D),
        ("before_avg_noise_voltage_v", D),
        ("before_avg_netd_mk", D),
        ("before_avg_detectivity", D),
        ("before_avg_responsivity", D),
        ("before_sitf", D),
        ("after_response_mv_per_ms_k", D),
        ("after_avg_response_voltage_v", D),
        ("after_avg_responsivity", D),
        ("after_avg_nep_w", D),
        ("after_response_nonuniformity_pct", D),
        ("after_avg_noise_voltage_mv", D),
        ("after_avg_netd_mk", D),
        ("after_avg_detectivity", D),
        ("short_bad_pixel_count", I),
        ("open_bad_pixel_count", I),
        ("bad_pixels", IRGbBadPixelSummary),
    ]


class IRGjbCriteria(c.Structure):
    _fields_ = [
        ("k1", D),
        ("k2", D),
        ("k3", D),
        ("k4", D),
        ("cycle_upper", I),
        ("reserved", I),
    ]


class IRGjbClusterStats(c.Structure):
    _fields_ = [
        ("count_1_to_6", I),
        ("count_7_to_12", I),
        ("count_13_to_19", I),
        ("count_20_to_35", I),
        ("count_gt_35", I),
    ]


class IRGjbBadPixelSummary(c.Structure):
    _fields_ = [
        ("total_bad_rate_pct", D),
        ("total_bad_count", I),
        ("iteration_count", I),
        ("center_3x3_block_count", I),
        ("filtered_4x4_block_count", I),
        ("total_clusters", IRGjbClusterStats),
        ("center_clusters", IRGjbClusterStats),
        ("edge_clusters", IRGjbClusterStats),
        ("reserved", I),
    ]


class IRGjbBadPixelMasks(c.Structure):
    _fields_ = [
        ("valid_mask", P(U8)),
        ("total_bad_mask", P(U8)),
        ("k1_bad_mask", P(U8)),
        ("k2_bad_mask", P(U8)),
        ("k3_bad_mask", P(U8)),
        ("k4_bad_mask", P(U8)),
        ("block_filtered_bad_mask", P(U8)),
        ("pixel_capacity", I64),
    ]


class IRGjbSummary(c.Structure):
    _fields_ = [
        ("before_avg_pixel_response_count", D),
        ("before_avg_pixel_response_voltage", D),
        ("volts_per_count", D),
        ("before_avg_snr", D),
        ("fov", D),
        ("irradiance_power_diff", D),
        ("before_avg_noise_voltage_v", D),
        ("before_avg_netd_mk", D),
        ("before_avg_detectivity", D),
        ("before_avg_responsivity", D),
        ("after_avg_response_voltage_v", D),
        ("after_avg_responsivity", D),
        ("after_avg_nep_w", D),
        ("after_response_nonuniformity_pct", D),
        ("after_avg_noise_voltage_mv", D),
        ("after_avg_netd_mk", D),
        ("after_avg_detectivity", D),
        ("after_spatial_noise", D),
        ("after_max_dynamic_range_db", D),
        ("after_rfpn_v", D),
        ("bad_pixels", IRGjbBadPixelSummary),
    ]


class IRNoise3DCalibParams(c.Structure):
    _fields_ = [
        ("response_lower_mul", D),
        ("response_upper_mul", D),
        ("rms_lower_mul", D),
        ("rms_upper_mul", D),
        ("k_epsilon", D),
    ]


class IRNoise3DCalibOutputs(c.Structure):
    _fields_ = [
        ("response_blind_mask", P(U8)),
        ("rms_blind_mask", P(U8)),
        ("total_blind_mask", P(U8)),
        ("valid_mask", P(U8)),
        ("k_map", P(D)),
        ("stats", P(D)),
        ("pixel_capacity", I64),
        ("stats_capacity", I),
        ("reserved", I),
    ]


class IRNoise3DComputeParams(c.Structure):
    _fields_ = [
        ("compute_mode", I),
        ("thread_count", I),
        ("hist_interval", I),
        ("reserved", I),
        ("b_avg", D),
        ("invalid_fill", D),
    ]


class IRNoise3DComputeOutputs(c.Structure):
    _fields_ = [
        ("scalars", P(D)),
        ("hist", P(D)),
        ("hist_meta", P(D)),
        ("map_ij", P(D)),
        ("map_ti", P(D)),
        ("map_tj", P(D)),
        ("meta", P(D)),
        ("hist_capacity", I64),
        ("map_ij_capacity", I64),
        ("map_ti_capacity", I64),
        ("map_tj_capacity", I64),
        ("scalars_capacity", I),
        ("hist_meta_capacity", I),
        ("meta_capacity", I),
        ("reserved", I),
    ]


# Windows x64 ABI layout invariants verified against include/IR_analysis.h.
assert c.sizeof(IRCalcParameters) == 80
assert c.sizeof(IRGbCriteria) == 56
assert c.sizeof(IRGbBadPixelSummary) == 104
assert c.sizeof(IRGbBadPixelMasks) == 64
assert c.sizeof(IRGbSummary) == 264
assert c.sizeof(IRGjbCriteria) == 40
assert c.sizeof(IRGjbClusterStats) == 20
assert c.sizeof(IRGjbBadPixelSummary) == 88
assert c.sizeof(IRGjbBadPixelMasks) == 64
assert c.sizeof(IRGjbSummary) == 248
assert c.sizeof(IRNoise3DCalibParams) == 40
assert c.sizeof(IRNoise3DCalibOutputs) == 64
assert c.sizeof(IRNoise3DComputeParams) == 32
assert c.sizeof(IRNoise3DComputeOutputs) == 104

def _bind_analysis_dll(analysis_dll):
    if getattr(analysis_dll, "_ir_analysis_bound", False):
        return
    err_args = (c.c_char_p, I)
    specs = (
        ("IR_FrameStatistics", (P(IRArrayView), I, P(D), P(D), I64, P(D), I, *err_args)),
        ("IR_GbProcessBadPixels", (P(D), P(D), P(D), I, I, I64, P(IRGbCriteria), P(IRGbBadPixelSummary), P(IRGbBadPixelMasks), *err_args)),
        ("IR_GbEvaluateMaps", (P(D), P(D), P(D), I, I, I64, P(IRCalcParameters), P(IRGbCriteria), P(IRGbSummary), P(IRGbBadPixelMasks), *err_args)),
        ("IR_GjbEvaluateMaps", (P(D), P(D), P(D), P(D), I, I, I64, P(IRCalcParameters), P(IRGjbCriteria), P(IRGjbSummary), P(IRGjbBadPixelMasks), *err_args)),
        ("IR_Noise3DBuildCalibDn", (P(D), P(D), P(D), P(D), I, I, I64, P(IRNoise3DCalibParams), P(IRNoise3DCalibOutputs), *err_args)),
        ("IR_Noise3DComputeFramesDn", (P(IRArrayView), P(U8), I64, P(D), P(D), I64, P(IRNoise3DComputeParams), P(IRNoise3DComputeOutputs), *err_args)),
    )
    for name, argtypes in specs:
        fn = getattr(analysis_dll, name)
        fn.argtypes = argtypes
        fn.restype = I
    setattr(analysis_dll, "_ir_analysis_bound", True)


def _call_analysis(analysis_dll, name, *args):
    _bind_analysis_dll(analysis_dll)
    err = c.create_string_buffer(1024)
    status = getattr(analysis_dll, name)(*args, err, len(err))
    if status != 0:
        raise RuntimeError(f"{name} ({status}) {err.value.decode('utf-8', errors='replace')}")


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


def compute_frame_stats(analysis_dll, frames_u16, *, sample_std: int):
    """Explicit keyword-only sample_std enforces N (0, GB/GJB) vs N-1 (1, temporal_noise) separation."""
    if sample_std not in (0, 1):
        raise ValueError("sample_std 必须为 0 (总体 N) 或 1 (样本 N-1)")
    arr = np.asarray(frames_u16)
    if arr.dtype == np.uint16:
        dtype_code = IR_TYPE_U16
    elif arr.dtype == np.uint32:
        dtype_code = IR_TYPE_U32
    else:
        raise TypeError(f"frames_u16 仅支持 uint16 或 uint32，当前 dtype={arr.dtype}")
    arr = np.ascontiguousarray(arr)
    if arr.ndim != 3:
        raise ValueError(f"frames_u16 必须为 3D [F,H,W]，实际 shape={arr.shape}")

    frames, rows, cols = arr.shape
    mean_map = np.empty((rows, cols), dtype=np.float64)
    std_map = np.empty((rows, cols), dtype=np.float64)
    summary = (D * 2)()
    view = IRArrayView(arr.ctypes.data, arr.nbytes, dtype_code, cols, rows, frames)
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


def evaluate_gb_maps(analysis_dll, v1_map, v2_map, vn_map, calc_params: GjbCalcParams, criteria: GbCriteria, with_masks=True):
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
        for key in ("valid_mask", "total_bad_mask", "response_bad_mask", "noise_bad_mask", "netd_bad_mask", "short_bad_mask", "open_bad_mask"):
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


def evaluate_gjb_maps(analysis_dll, v1_map, v2_map, vn_map, vm_map, calc_params: GjbCalcParams, criteria: GjbCriteria, with_masks=True):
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
        for key in ("valid_mask", "total_bad_mask", "k1_bad_mask", "k2_bad_mask", "k3_bad_mask", "k4_bad_mask", "block_filtered_bad_mask"):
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
    scalars = (D * 16)()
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
        16,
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
    return {
        "delta_t": float(scalars[0]),
        "delta_i": float(scalars[1]),
        "delta_j": float(scalars[2]),
        "delta_ij": float(scalars[3]),
        "delta_ti": float(scalars[4]),
        "delta_tj": float(scalars[5]),
        "delta_tij": float(scalars[6]),
        "delta_total": float(scalars[7]),
        "delta_sys": float(scalars[8]),
        "global_mean": float(scalars[9]),
        "valid_pixel_count": int(scalars[10]),
        "frame_count": int(scalars[12]),
    }
