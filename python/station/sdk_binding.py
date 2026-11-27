"""Single-source ctypes binding for the IR SDK pure C ABI (``IR_station.dll`` + ``IR_analysis.dll``).

Why this module exists
- ``bench.py`` and ``analysis_api.py`` used to hand-write overlapping ``ctypes.Structure``
  definitions; every layout was duplicated and could drift from ``include/IR_*.h``.
- This module is the only place that describes the ABI: structs, enum values, DLL loading,
  version probing, ``sizeof`` invariants and the error-buffer calling convention.

Guarantees
- Every struct layout is asserted against the Windows x64 / LP64 sizes at import time; a
  mismatch raises ``RuntimeError`` instead of silently corrupting memory.
- Loading a library queries ``IR_StationVersion`` / ``IR_AnalysisVersion`` and refuses empty,
  non-UTF-8 or control-character version strings.
- ``sdk_versions()`` is the never-raising probe used by reports (``result.json`` /
  ``summary.json``) so traceability metadata is either a real value or an explicit ``None``
  plus ``error``.

Nothing here talks to hardware: these are pure FFI declarations.
"""
from __future__ import annotations

import ctypes as c
import hashlib
import json
import os
from pathlib import Path

D = c.c_double
I = c.c_int32
I64 = c.c_int64
U8 = c.c_uint8
U16 = c.c_uint16
U32 = c.c_uint32
U64 = c.c_uint64
HANDLE = c.c_uint64
P = c.POINTER

# --------------------------------------------------------------------------- enum values
# IR_status.h
IR_OK = 0
IR_NULL_POINTER = 1
IR_BAD_ARGUMENT = 2
IR_BUFFER_TOO_SMALL = 3
IR_COMPUTATION_FAILED = 4
IR_INVALID_HANDLE = 5
IR_IO_ERROR = 6
IR_TIMEOUT = 7
IR_CANCELLED = 8
IR_BUSY = 9
IR_UNSUPPORTED = 10
IR_END_OF_STREAM = 11
IR_FRAME_GAP = 12

STATUS_NAMES = {
    IR_OK: "IR_OK",
    IR_NULL_POINTER: "IR_NULL_POINTER",
    IR_BAD_ARGUMENT: "IR_BAD_ARGUMENT",
    IR_BUFFER_TOO_SMALL: "IR_BUFFER_TOO_SMALL",
    IR_COMPUTATION_FAILED: "IR_COMPUTATION_FAILED",
    IR_INVALID_HANDLE: "IR_INVALID_HANDLE",
    IR_IO_ERROR: "IR_IO_ERROR",
    IR_TIMEOUT: "IR_TIMEOUT",
    IR_CANCELLED: "IR_CANCELLED",
    IR_BUSY: "IR_BUSY",
    IR_UNSUPPORTED: "IR_UNSUPPORTED",
    IR_END_OF_STREAM: "IR_END_OF_STREAM",
    IR_FRAME_GAP: "IR_FRAME_GAP",
}

# IR_types.h
IR_TYPE_U8 = 1
IR_TYPE_U16 = 2
IR_TYPE_U32 = 3
IR_TYPE_F64 = 4

# IR_station.h
IR_DIRECTSHOW = 1
IR_RAW_REPLAY = 2
IR_V4L2 = 3
IR_NI_IMAQ = 4

# IR_device.h
IR_PCN7LT = 2
IR_DCN1000 = 3
IR_IT6332A = 4
IR_OVEN_GWS_STEN = 5
IR_DMM6500 = 6
IR_DETECTOR_SERIAL = 7
IR_COOLER_MODBUS = 8
IR_UDP6730 = 9
IR_EXTERNAL_POWER = 10

IR_DMM_MODE_ANY = 0
IR_DMM_MODE_DCV = 1
IR_DMM_MODE_DCI = 2
IR_DMM_MODE_RES = 3
IR_DMM_MODE_DIODE = 4

# IR_analysis.h
IR_NOISE3D_MODE_ORG = 0
IR_NOISE3D_MODE_NUC = 1
IR_SPATIAL_FILTER_BOX_MEAN = 0
IR_SPATIAL_FILTER_GAUSSIAN = 1
IR_MAP_OP_SUB = 0
IR_MAP_OP_ADD = 1
IR_MAP_OP_MUL = 2
IR_MAP_OP_SAFE_DIV = 3
IR_MAP_OP_VARIANCE_SUBTRACT = 4
IR_WINDOW_RECTANGULAR = 0
IR_WINDOW_HANN = 1
IR_WINDOW_HAMMING = 2
IR_SPECTRUM_AXIS_COLUMNS = 0
IR_SPECTRUM_AXIS_ROWS = 1

DRIVER_KINDS = {
    "pcn7-lt": IR_PCN7LT,
    "dcn1000": IR_DCN1000,
    "it6332a": IR_IT6332A,
    "dmm6500": IR_DMM6500,
    "detector-serial": IR_DETECTOR_SERIAL,
    "udp6730": IR_UDP6730,
    "external-power": IR_EXTERNAL_POWER,
}


# --------------------------------------------------------------------------- IR_types.h
class IRGeometry(c.Structure):
    _fields_ = [("width", I), ("height", I), ("valid_bits", I)]


class IRFrameStamp(c.Structure):
    _fields_ = [("sequence", U64), ("driver_sequence", U64), ("timestamp_ns", c.c_int64),
                ("lost_frames", U32), ("fields", U32), ("time_origin", I), ("reserved", I)]


class IRArrayView(c.Structure):
    _fields_ = [("data", c.c_void_p), ("byte_size", U64), ("data_type", I),
                ("width", I), ("height", I), ("frames", I)]

    # ``bench.Array`` historically exposed ``type``; keep the alias so callers stay unchanged.
    @property
    def type(self):
        return self.data_type

    @type.setter
    def type(self, value):
        self.data_type = int(value)


# ``IRMutableArrayView`` has the same field layout as ``IRArrayView``; ctypes carries no const
# qualifier, so one class describes both the const input view and the mutable batch view
# (mixing two distinct classes would reject perfectly valid struct-by-value reuse).
IRMutableArrayView = IRArrayView


class IRFrameSourceInfo(c.Structure):
    _fields_ = [("geometry", IRGeometry), ("data_type", I)]

    @property
    def type(self):
        return self.data_type

    @type.setter
    def type(self, value):
        self.data_type = int(value)


class IRFrameBatchView(c.Structure):
    _fields_ = [("pixels", IRMutableArrayView), ("valid_bits", I),
                ("stamps", P(IRFrameStamp)), ("stamp_capacity", I)]

    @property
    def array(self):
        return self.pixels


# --------------------------------------------------------------------------- IR_station.h
class IRCaptureStats(c.Structure):
    _fields_ = [("frames_received", U64), ("frames_delivered", U64),
                ("frames_dropped", U64), ("preview_frames", U64),
                ("queue_capacity", I), ("queue_depth", I),
                ("width", I), ("height", I), ("running", I), ("reserved", I),
                ("estimated_fps", D)]


# --------------------------------------------------------------------------- IR_device.h
class IRBlackbodyReading(c.Structure):
    _fields_ = [("actual_c", D), ("setpoint_c", D), ("stable", I), ("reserved", I)]


class IRPowerReading(c.Structure):
    _fields_ = [("setpoint_v", D), ("current_limit_a", D), ("measured_v", D),
                ("measured_a", D), ("output_enabled", I), ("reserved", I)]


class IRPowerCurrentStableSpec(c.Structure):
    _fields_ = [("expected_voltage_v", D), ("voltage_tolerance_v", D),
                ("max_current_a", D), ("startup_threshold_a", D),
                ("stable_threshold_a", D), ("max_variation_a", D),
                ("startup_required_samples", I), ("startup_timeout_ms", I),
                ("stable_required_samples", I), ("sample_interval_ms", I),
                ("timeout_ms", I), ("reserved", I)]


class IROvenReading(c.Structure):
    _fields_ = [("actual_c", D), ("setpoint_c", D), ("mode", I), ("alarm_active", I)]


class IRDmmReading(c.Structure):
    _fields_ = [("value", D), ("mode", I), ("valid", I)]


class IRDetectorCurrentReading(c.Structure):
    _fields_ = [("raw_code", U32), ("reserved", U32),
                ("sense_voltage_v", D), ("current_ma", D)]


class IRCoolerReading(c.Structure):
    _fields_ = [("raw_value", U32), ("valid", I), ("voltage_mv", D)]


# --------------------------------------------------------------------------- IR_analysis.h
class IRCalcParameters(c.Structure):
    _fields_ = [("t0_c", D), ("t1_c", D), ("pixel_pitch_um", D), ("emissivity", D),
                ("system_gain", D), ("adc_swing_v", D), ("f_number", D), ("vmax_per_count", D),
                ("integration_time_us", I), ("invalid_integration_us", I),
                ("digital_full", I), ("reserved", I)]


class IRGbCriteria(c.Structure):
    _fields_ = [("response_upper", D), ("response_lower", D), ("noise_upper", D),
                ("netd_upper", D), ("short_bad_threshold", D), ("open_bad_threshold", D),
                ("cycle_upper", I), ("reserved", I)]


class IRGbBadPixelSummary(c.Structure):
    _fields_ = [("total_bad_rate_pct", D), ("response_bad_count", I),
                ("response_upper_bad_count", I), ("response_lower_bad_count", I),
                ("noise_bad_count", I), ("netd_bad_count", I), ("total_bad_count", I),
                ("iteration_count", I), ("chip_grade", I),
                ("cluster_counts", (I * 5) * 3), ("reserved", I)]


class IRGbBadPixelMasks(c.Structure):
    _fields_ = [("valid_mask", P(U8)), ("total_bad_mask", P(U8)),
                ("response_bad_mask", P(U8)), ("noise_bad_mask", P(U8)),
                ("netd_bad_mask", P(U8)), ("short_bad_mask", P(U8)),
                ("open_bad_mask", P(U8)), ("pixel_capacity", I64)]


class IRGbSummary(c.Structure):
    _fields_ = [("before_avg_pixel_response_count", D), ("before_avg_pixel_response_voltage", D),
                ("volts_per_count", D), ("before_avg_snr", D), ("irradiance_power_diff", D),
                ("before_avg_blackbody_response", D), ("before_avg_noise_voltage_v", D),
                ("before_avg_netd_mk", D), ("before_avg_detectivity", D),
                ("before_avg_responsivity", D), ("before_sitf", D),
                ("after_response_mv_per_ms_k", D), ("after_avg_response_voltage_v", D),
                ("after_avg_responsivity", D), ("after_avg_nep_w", D),
                ("after_response_nonuniformity_pct", D), ("after_avg_noise_voltage_mv", D),
                ("after_avg_netd_mk", D), ("after_avg_detectivity", D),
                ("short_bad_pixel_count", I), ("open_bad_pixel_count", I),
                ("bad_pixels", IRGbBadPixelSummary)]


class IRGjbCriteria(c.Structure):
    _fields_ = [("k1", D), ("k2", D), ("k3", D), ("k4", D),
                ("cycle_upper", I), ("reserved", I)]


class IRGjbClusterStats(c.Structure):
    _fields_ = [("count_1_to_6", I), ("count_7_to_12", I), ("count_13_to_19", I),
                ("count_20_to_35", I), ("count_gt_35", I)]


class IRGjbBadPixelSummary(c.Structure):
    _fields_ = [("total_bad_rate_pct", D), ("total_bad_count", I), ("iteration_count", I),
                ("center_3x3_block_count", I), ("filtered_4x4_block_count", I),
                ("total_clusters", IRGjbClusterStats), ("center_clusters", IRGjbClusterStats),
                ("edge_clusters", IRGjbClusterStats), ("reserved", I)]


class IRGjbBadPixelMasks(c.Structure):
    _fields_ = [("valid_mask", P(U8)), ("total_bad_mask", P(U8)), ("k1_bad_mask", P(U8)),
                ("k2_bad_mask", P(U8)), ("k3_bad_mask", P(U8)), ("k4_bad_mask", P(U8)),
                ("block_filtered_bad_mask", P(U8)), ("pixel_capacity", I64)]


class IRGjbSummary(c.Structure):
    _fields_ = [("before_avg_pixel_response_count", D), ("before_avg_pixel_response_voltage", D),
                ("volts_per_count", D), ("before_avg_snr", D), ("fov", D),
                ("irradiance_power_diff", D), ("before_avg_noise_voltage_v", D),
                ("before_avg_netd_mk", D), ("before_avg_detectivity", D),
                ("before_avg_responsivity", D), ("after_avg_response_voltage_v", D),
                ("after_avg_responsivity", D), ("after_avg_nep_w", D),
                ("after_response_nonuniformity_pct", D), ("after_avg_noise_voltage_mv", D),
                ("after_avg_netd_mk", D), ("after_avg_detectivity", D),
                ("after_spatial_noise", D), ("after_max_dynamic_range_db", D),
                ("after_rfpn_v", D), ("bad_pixels", IRGjbBadPixelSummary)]


class IRNoise3DCalibParams(c.Structure):
    _fields_ = [("response_lower_mul", D), ("response_upper_mul", D),
                ("rms_lower_mul", D), ("rms_upper_mul", D), ("k_epsilon", D)]


class IRNoise3DCalibOutputs(c.Structure):
    _fields_ = [("response_blind_mask", P(U8)), ("rms_blind_mask", P(U8)),
                ("total_blind_mask", P(U8)), ("valid_mask", P(U8)),
                ("k_map", P(D)), ("stats", P(D)),
                ("pixel_capacity", I64), ("stats_capacity", I), ("reserved", I)]


class IRNoise3DComputeParams(c.Structure):
    _fields_ = [("compute_mode", I), ("thread_count", I), ("hist_interval", I),
                ("reserved", I), ("b_avg", D), ("invalid_fill", D)]


class IRNoise3DComputeOutputs(c.Structure):
    _fields_ = [("scalars", P(D)), ("hist", P(D)), ("hist_meta", P(D)),
                ("map_ij", P(D)), ("map_ti", P(D)), ("map_tj", P(D)), ("meta", P(D)),
                ("hist_capacity", I64), ("map_ij_capacity", I64), ("map_ti_capacity", I64),
                ("map_tj_capacity", I64), ("scalars_capacity", I), ("hist_meta_capacity", I),
                ("meta_capacity", I), ("reserved", I)]


class IRMapSummary(c.Structure):
    _fields_ = [("mean", D), ("pop_std", D), ("sample_std", D), ("min_val", D),
                ("max_val", D), ("span", D), ("percentile_low", D),
                ("percentile_high", D), ("percentile_span", D), ("valid_count", I64)]


class IRGjbDriftContext(c.Structure):
    _fields_ = [("volts_per_count", D), ("delta_t_k", D), ("ref_response_count", D),
                ("ref_responsivity", D), ("vmax_per_count", D), ("noise_subtract_factor", D),
                ("burst_frame_count", I), ("noise_subtract_mode", I),
                ("lrnu_kernel_size", I), ("reserved", I)]


class IRGjbBurstMetrics(c.Structure):
    _fields_ = [("mean_dn", D), ("mean_v", D), ("span_dn", D), ("spatial_std_dn", D),
                ("spatial_std_v", D), ("spatial_std_denoised_dn", D),
                ("spatial_std_denoised_v", D), ("nonuniformity_pct", D),
                ("avg_temporal_noise_dn", D), ("avg_temporal_noise_mv", D),
                ("rms_temporal_noise_dn", D), ("estimated_netd_mk", D),
                ("estimated_nep_w", D), ("spatial_noise", D),
                ("max_dynamic_range_db", D), ("lrnu_std_dn", D), ("lrnu_span_dn", D),
                ("lrnu_pct", D), ("hrnu_std_dn", D), ("hrnu_pct", D),
                ("valid_pixel_count", I64)]


class IRFlickerSummary(c.Structure):
    _fields_ = [("std_dev_multiplier", D), ("flicker_ratio_pct", D),
                ("mean_frame_mean_dn", D), ("mean_frame_sigma_dn", D),
                ("exceed_count_threshold", I), ("frame_count", I),
                ("valid_pixel_count", I), ("flicker_count", I)]


class IRFft2dSummary(c.Structure):
    _fields_ = [("dc_magnitude", D), ("peak_ac_magnitude", D), ("total_ac_power", D),
                ("low_freq_power_ratio", D), ("high_freq_power_ratio", D),
                ("peak_ac_row", I), ("peak_ac_col", I), ("rows", I), ("cols", I),
                ("valid_pixel_count", I), ("reserved", I)]


# --------------------------------------------------------------------------- back-compat aliases
# ``bench.py`` exported these short names; keep them pointing at the exact same classes so
# callers (and pickled/isinstance checks in tests) keep working without duplicate structs.
Geometry = IRGeometry
Array = IRArrayView
Source = IRFrameSourceInfo
Stamp = IRFrameStamp
Batch = IRFrameBatchView
Dmm = IRDmmReading
PowerReading = IRPowerReading
BlackbodyReading = IRBlackbodyReading
CaptureStats = IRCaptureStats


# --------------------------------------------------------------------------- ABI invariants
# Windows x64 / LP64 sizes derived field-by-field from include/IR_*.h.  Any drift means the
# ctypes mirror no longer matches the compiled SDK; fail loudly instead of corrupting memory.
EXPECTED_SIZES = {
    "IRGeometry": 12,
    "IRFrameStamp": 40,
    "IRArrayView": 32,
    "IRMutableArrayView": 32,
    "IRFrameSourceInfo": 16,
    "IRFrameBatchView": 56,
    "IRCaptureStats": 64,
    "IRBlackbodyReading": 24,
    "IRPowerReading": 40,
    "IRPowerCurrentStableSpec": 72,
    "IROvenReading": 24,
    "IRDmmReading": 16,
    "IRDetectorCurrentReading": 24,
    "IRCoolerReading": 16,
    "IRCalcParameters": 80,
    "IRGbCriteria": 56,
    "IRGbBadPixelSummary": 104,
    "IRGbBadPixelMasks": 64,
    "IRGbSummary": 264,
    "IRGjbCriteria": 40,
    "IRGjbClusterStats": 20,
    "IRGjbBadPixelSummary": 88,
    "IRGjbBadPixelMasks": 64,
    "IRGjbSummary": 248,
    "IRNoise3DCalibParams": 40,
    "IRNoise3DCalibOutputs": 64,
    "IRNoise3DComputeParams": 32,
    "IRNoise3DComputeOutputs": 104,
    "IRMapSummary": 80,
    "IRGjbDriftContext": 64,
    "IRGjbBurstMetrics": 168,
    "IRFlickerSummary": 48,
    "IRFft2dSummary": 64,
}


def verify_struct_sizes():
    """Return ``{name: sizeof}`` after asserting every struct matches the C ABI."""
    mismatch = []
    sizes = {}
    for name, expected in EXPECTED_SIZES.items():
        struct = globals()[name]
        actual = c.sizeof(struct)
        sizes[name] = actual
        if actual != expected:
            mismatch.append(f"{name}: ctypes.sizeof={actual} 期望 {expected}")
    if mismatch:
        raise RuntimeError("IR SDK ctypes 结构与 C ABI 尺寸不一致: " + "; ".join(mismatch))
    return sizes


STRUCT_SIZES = verify_struct_sizes()


# --------------------------------------------------------------------------- signatures
_ERR_ARGS = (c.c_char_p, I)

# name -> leading argtypes; the trailing (char *err, int32_t err_bytes) is appended.
STATION_SIGNATURES = (
    ("IR_OpenFrames", (I, c.c_char_p, I, P(IRFrameSourceInfo))),
    ("IR_StartFrames", ()),
    ("IR_ReadFrames", (I, P(IRFrameBatchView))),
    ("IR_FlushFrames", (I, I, P(I))),
    ("IR_StopFrames", ()),
    ("IR_CloseFrames", ()),
    ("IR_SetFrameQueueCapacity", (I,)),
    ("IR_TryReadLatestFrame", (P(IRFrameBatchView),)),
    ("IR_GetCaptureStats", (P(IRCaptureStats),)),
    ("IR_OpenDevice", (I, c.c_char_p, P(HANDLE))),
    ("IR_CloseDevice", (HANDLE,)),
    ("IR_SetBlackbody", (HANDLE, D, P(D))),
    ("IR_ReadBlackbody", (HANDLE, P(IRBlackbodyReading))),
    ("IR_WaitBlackbodyStable", (HANDLE, D, D, I, I, I, P(IRBlackbodyReading))),
    ("IR_SetPowerChannel", (HANDLE, I, D, D, P(IRPowerReading))),
    ("IR_SetPowerOutput", (HANDLE, I, I, P(IRPowerReading))),
    ("IR_ReadPower", (HANDLE, I, P(IRPowerReading))),
    ("IR_WaitPowerCurrentStable", (HANDLE, I, P(IRPowerCurrentStableSpec), P(IRPowerReading))),
    ("IR_ListSerialPorts", (c.c_char_p, I, P(I))),
    ("IR_ListCaptureDevices", (I, c.c_char_p, I, P(I))),
    ("IR_SetOven", (HANDLE, D, P(D))),
    ("IR_ReadOven", (HANDLE, P(IROvenReading))),
    ("IR_StopOven", (HANDLE,)),
    ("IR_WaitOvenStable", (HANDLE, D, D, I, I, I, P(IROvenReading))),
    ("IR_SetDmmMode", (HANDLE, I)),
    ("IR_ReadDmm", (HANDLE, I, P(IRDmmReading))),
    ("IR_SetDetectorTiming", (HANDLE, I, I, I)),
    ("IR_SetDetectorGpol", (HANDLE, D)),
    ("IR_SetDetectorRegister", (HANDLE, U8, P(U8), I)),
    ("IR_MeasureDetectorCurrent", (HANDLE, I, U16, P(IRDetectorCurrentReading))),
    ("IR_ReadCooler", (HANDLE, P(IRCoolerReading))),
)

ANALYSIS_SIGNATURES = (
    ("IR_FrameStatistics", (P(IRArrayView), I, P(D), P(D), I64, P(D), I)),
    ("IR_ROIMean", (P(IRArrayView), I, I, I, I, P(D))),
    ("IR_Noise3DBuildCalibDn", (P(D), P(D), P(D), P(D), I, I, I64,
                               P(IRNoise3DCalibParams), P(IRNoise3DCalibOutputs))),
    ("IR_Noise3DComputeFramesDn", (P(IRArrayView), P(U8), I64, P(D), P(D), I64,
                                   P(IRNoise3DComputeParams), P(IRNoise3DComputeOutputs))),
    ("IR_GbProcessBadPixels", (P(D), P(D), P(D), I, I, I64, P(IRGbCriteria),
                              P(IRGbBadPixelSummary), P(IRGbBadPixelMasks))),
    ("IR_GbEvaluateMaps", (P(D), P(D), P(D), I, I, I64, P(IRCalcParameters),
                          P(IRGbCriteria), P(IRGbSummary), P(IRGbBadPixelMasks))),
    ("IR_GjbProcessBadPixels", (P(D), P(D), P(D), P(D), P(D), I, I, I64, P(IRGjbCriteria),
                               P(IRGjbBadPixelSummary), P(IRGjbBadPixelMasks))),
    ("IR_GjbEvaluateMaps", (P(D), P(D), P(D), P(D), I, I, I64, P(IRCalcParameters),
                           P(IRGjbCriteria), P(IRGjbSummary), P(IRGjbBadPixelMasks))),
    ("IR_BuildTwoPointNucF64", (P(D), P(D), P(U8), P(D), I, I, I64, P(D), P(D), P(D), I)),
    ("IR_ApplyAffineMapF64", (P(D), P(D), P(D), I, I, I64, P(D))),
    ("IR_FrameStatisticsNuc", (P(IRArrayView), I, P(D), P(D), P(D), P(U8), P(D), P(D), I64,
                               P(D), I)),
    ("IR_MapSummaryF64", (P(D), P(U8), I, I, I64, I, I, I, I, D, D, P(IRMapSummary))),
    ("IR_SpatialLowHighPassF64", (P(D), P(U8), I, I, I64, I, I, I, P(D), P(D))),
    ("IR_MapBinaryOpF64", (P(D), P(D), I, I, I64, I, D, P(D))),
    ("IR_ThresholdMaskF64", (P(D), P(U8), I, I, I64, I, D, D, P(U8), P(I), P(I))),
    ("IR_MaskCombine", (P(U8), P(U8), I, I, I64, I, P(U8), P(I))),
    ("IR_ComputeRfft1D", (P(D), I, D, I, I, P(D), P(D), P(D), I)),
    ("IR_ChannelSpectrum", (P(IRArrayView), I, I, D, I, P(D), I, P(D), I64, P(D), I64,
                            P(D), P(D), I)),
    ("IR_GjbEvaluateBurstMetrics", (P(D), P(D), P(U8), I, I, I64, P(IRGjbDriftContext),
                                    P(IRGjbBurstMetrics))),
    ("IR_FlickerDetect", (P(IRArrayView), P(D), P(D), P(U8), D, I, P(IRFlickerSummary),
                          P(I), P(U8), I64, P(D), P(D), I)),
    ("IR_Fft2dMagnitudeF64", (P(D), P(U8), I, I, I64, I, I, I, P(IRFft2dSummary), P(D), P(D))),
)

# The only functions outside the (..., char *err, int32_t err_bytes) convention are the two
# version probes and IR_RequestStop; they are bound explicitly in ``_bind``.


def _bind(library, signatures, flag):
    if getattr(library, flag, False):
        return
    for name, leading in signatures:
        function = getattr(library, name)
        function.argtypes = (*leading, *_ERR_ARGS)
        function.restype = I
    for name in ("IR_StationVersion", "IR_AnalysisVersion"):
        if hasattr(library, name):
            function = getattr(library, name)
            function.argtypes = ()
            function.restype = c.c_char_p
    if hasattr(library, "IR_RequestStop"):
        function = library.IR_RequestStop
        function.argtypes = ()
        function.restype = None
    setattr(library, flag, True)


def bind_station_dll(station_dll):
    """Declare every ``IR_station.h`` / ``IR_device.h`` signature on the loaded library."""
    _bind(station_dll, STATION_SIGNATURES, "_ir_station_bound")
    return station_dll


def bind_analysis_dll(analysis_dll):
    """Declare every ``IR_analysis.h`` signature on the loaded library."""
    _bind(analysis_dll, ANALYSIS_SIGNATURES, "_ir_analysis_bound")
    return analysis_dll


# --------------------------------------------------------------------------- error convention
def status_name(status):
    return STATUS_NAMES.get(int(status), f"IR_STATUS_{int(status)}")


def error_text(buffer):
    """Decode an ``char *err`` buffer; the SDK always NUL-terminates when it writes."""
    return buffer.value.decode("utf-8", errors="replace")


def call_sdk(library, name, *args):
    """Invoke ``name(*args, err, err_bytes)`` and raise ``RuntimeError`` on a non-zero status."""
    error = c.create_string_buffer(1024)
    status = getattr(library, name)(*args, error, len(error))
    if status != IR_OK:
        raise RuntimeError(f"{name} ({status}) {error_text(error)}")
    return status


# ``analysis_api`` predates this module and used the private name ``_call_analysis``.
_call_analysis = call_sdk


# --------------------------------------------------------------------------- DLL loading
_VERSION_MAX_CHARS = 128
_DLL_DIR_HANDLES = []
_LIBRARY_CACHE = {}


def default_sdk_dir():
    env = os.environ.get("IR_SDK_BIN_DIR")
    if env:
        return Path(env)
    repo = Path(__file__).resolve().parents[3]
    return repo / "dll_frame" / "实验" / "build-release" / "bin"


def _library_names():
    if os.name == "nt":
        return "IR_station.dll", "IR_analysis.dll"
    return "libIR_station.so", "libIR_analysis.so"


def _add_dll_directory(path):
    add = getattr(os, "add_dll_directory", None)
    if add is None:
        return None
    handle = add(str(path))
    # Hold the handle for the process lifetime: later ``LoadLibrary`` on plugins/backends
    # resolves against this directory too.
    _DLL_DIR_HANDLES.append(handle)
    return handle


def _read_version(library, name):
    raw = getattr(library, name)()
    if not raw:
        raise RuntimeError(f"{name}() 返回空指针，SDK 版本串不可用")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:  # pragma: no cover - defensive
        raise RuntimeError(f"{name}() 返回值不是有效 UTF-8: {raw!r}") from exc
    text = text.strip()
    if not text:
        raise RuntimeError(f"{name}() 返回空白版本串")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise RuntimeError(f"{name}() 版本串含控制字符: {text!r}")
    if len(text) > _VERSION_MAX_CHARS:
        raise RuntimeError(f"{name}() 版本串过长: {len(text)} 字符")
    return text


class SdkLibraries:
    """One loaded pair of SDK libraries, with the versions reported by the DLLs themselves."""

    def __init__(self, sdk_dir):
        self.sdk_dir = Path(sdk_dir).resolve()
        if not self.sdk_dir.is_dir():
            raise FileNotFoundError(f"SDK 目录不存在: {self.sdk_dir}")
        station_name, analysis_name = _library_names()
        station_path = self.sdk_dir / station_name
        analysis_path = self.sdk_dir / analysis_name
        for path in (station_path, analysis_path):
            if not path.is_file():
                raise FileNotFoundError(f"缺少 SDK 动态库: {path}")
        _add_dll_directory(self.sdk_dir)
        self.station = bind_station_dll(c.CDLL(str(station_path)))
        self.analysis = bind_analysis_dll(c.CDLL(str(analysis_path)))
        self.station_version = _read_version(self.station, "IR_StationVersion")
        self.analysis_version = _read_version(self.analysis, "IR_AnalysisVersion")

    def __repr__(self):  # pragma: no cover - diagnostics only
        return (f"SdkLibraries(sdk_dir={str(self.sdk_dir)!r}, "
                f"station={self.station_version!r}, analysis={self.analysis_version!r})")


def load_sdk(sdk_dir=None):
    """Load (and cache per directory) the ``IR_station`` / ``IR_analysis`` library pair."""
    directory = Path(sdk_dir or default_sdk_dir()).resolve()
    libs = _LIBRARY_CACHE.get(str(directory))
    if libs is None:
        libs = _LIBRARY_CACHE[str(directory)] = SdkLibraries(directory)
    return libs


def sdk_versions(sdk_dir=None):
    """Never-raising version probe for report traceability (``None`` + ``error`` on failure)."""
    directory = Path(sdk_dir) if sdk_dir is not None else None
    try:
        libs = load_sdk(directory)
    except Exception as exc:  # noqa: BLE001 - reports must never fail on a missing SDK
        return {"sdk_dir": str(directory) if directory is not None else None,
                "station": None, "analysis": None,
                "error": f"{type(exc).__name__}: {exc}"}
    return {"sdk_dir": str(libs.sdk_dir), "station": libs.station_version,
            "analysis": libs.analysis_version, "error": None}


# --------------------------------------------------------------------------- traceability
def canonical_json(payload):
    """Canonical JSON used for hashes: sorted keys, UTF-8, no pretty whitespace."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)


def canonical_sha256(payload):
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# Run-scoped keys that are injected per execution (temp replay dir, run output dir).  They are
# excluded from the station fingerprint so the hash identifies the *bench configuration*.
VOLATILE_CONFIG_KEYS = ("output_dir", "raw_source")


def station_config_fingerprint(config, *, exclude=VOLATILE_CONFIG_KEYS):
    """SHA-256 of the canonical station config without run-scoped keys (``None`` if absent)."""
    if config is None:
        return None
    excluded = set(exclude or ())
    return canonical_sha256({key: value for key, value in config.items() if key not in excluded})


def statistics_mode(sample_std):
    """Map ``sample_std`` (0 = population N, non-zero = sample N-1) to a report label."""
    try:
        value = int(sample_std)
    except (TypeError, ValueError):
        return "sample" if sample_std else "population"
    return "sample" if value != 0 else "population"


def traceability_metadata(config=None, *, sample_std=0, profile=None, sdk_dir=None):
    """The five traceability fields shared by ``result.json`` and ``summary.json``."""
    sdk_dir = sdk_dir if sdk_dir is not None else (config or {}).get("sdk_dir")
    versions = sdk_versions(sdk_dir)
    return {
        "sdk_station_version": versions["station"],
        "sdk_analysis_version": versions["analysis"],
        "sdk_version_error": versions["error"],
        "sdk_dir": versions["sdk_dir"],
        "station_config_hash": station_config_fingerprint(config),
        "detector_profile_hash": canonical_sha256(profile) if profile is not None else None,
        "statistics_mode": statistics_mode(sample_std),
    }
