"""NumPy-facing operations backed by the frozen SDK's analysis library."""

from __future__ import annotations

import ctypes as ct
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import NDArray

if TYPE_CHECKING:
    from .sdk import InstalledSdk


@dataclass(frozen=True, slots=True)
class FrameStatistics:
    mean_map: NDArray[np.float64]
    noise_map: NDArray[np.float64]
    mean_dn: float
    temporal_noise_dn: float
    spatial_rms_dn: float


@dataclass(frozen=True, slots=True)
class NucCalibration:
    k_map: NDArray[np.float64]
    b_map: NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class Noise3D:
    components_dn: dict[str, float]
    total_dn: float
    global_mean_dn: float
    valid_pixel_count: int
    valid_sample_count: int
    map_ij: NDArray[np.float64]
    map_ti: NDArray[np.float64]
    map_tj: NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class BurstMetrics:
    """Population TN on raw evaluation data; RFPN on its two-point NUC mean.

    estimated_netd_mk is a ratio of global masked means, not mean(pixel NETD).
    RFPN is exposed both without subtraction and with factor-one temporal variance
    subtraction. All reductions use valid_mask==1; raw maps retain excluded pixels.
    """
    mean_dn: float
    tn_mean_dn: float
    tn_rms_dn: float
    estimated_netd_mk: float
    rfpn_dn: float
    rfpn_v: float
    rfpn_denoised_dn: float
    rfpn_denoised_v: float
    valid_pixel_count: int
    evaluation_frame_count: int
    low_mean_map: NDArray[np.float64]
    high_mean_map: NDArray[np.float64]
    evaluation_mean_map: NDArray[np.float64]
    noise_map: NDArray[np.float64]
    k_map: NDArray[np.float64]
    b_map: NDArray[np.float64]
    nuc_mean_map: NDArray[np.float64]
    nuc_noise_map: NDArray[np.float64]
    valid_mask: NDArray[np.uint8]
    temporal_ddof: int = 0
    spatial_ddof: int = 0


@dataclass(frozen=True, slots=True)
class ThresholdBlindPixels:
    """Classification masks: 1=bad; valid_mask: 1=valid. Base exclusions count as bad.

    Response/noise classifications only mark pixels in the supplied base valid mask;
    total_blind_mask also includes every base exclusion. No cluster/GB/GJB grading.
    """
    response_blind_mask: NDArray[np.uint8]
    noise_blind_mask: NDArray[np.uint8]
    total_blind_mask: NDArray[np.uint8]
    valid_mask: NDArray[np.uint8]
    bad_pixel_count: int


@dataclass(frozen=True, slots=True)
class Noise3DBlindPixels(ThresholdBlindPixels):
    """SDK noise-first, then relative response filtering; not GB/GJB iteration.

    Noise3D calibration uses k*(raw-offset_reference_map)+b_avg_dn, whereas
    NucCalibration uses the distinct affine convention k*raw+b.
    """
    k_map: NDArray[np.float64]
    offset_reference_map: NDArray[np.float64]
    b_avg_dn: float
    response_mean_dn: float
    noise_mean_dn: float


def _double(array: NDArray[np.float64]):
    return array.ctypes.data_as(ct.POINTER(ct.c_double))


def _map(array) -> NDArray[np.float64]:
    data = np.require(array, dtype=np.float64, requirements=("C", "A"))
    if data.ndim != 2 or not data.size:
        raise ValueError("Expected a nonempty two-dimensional map")
    return data


def _mask(array, shape: tuple[int, int]) -> NDArray[np.uint8]:
    data = np.asarray(array)
    if data.shape != shape or data.dtype.kind not in "bui" or not np.isin(data, (0, 1)).all():
        raise ValueError("Mask must contain only 0 or 1 and match the image shape")
    return np.ascontiguousarray(data, dtype=np.uint8)


def _frame_view(sdk: InstalledSdk, frames):
    array = np.asarray(frames)
    if array.ndim == 2:
        array = array[None, :, :]
    if array.ndim != 3 or not array.size:
        raise ValueError("Expected a nonempty image or a frame stack (N, Y, X)")
    if array.dtype.kind != "u" or array.dtype.itemsize not in (2, 4):
        raise TypeError("SDK frame analysis requires U16 or U32 pixels")
    array = np.require(array, dtype=array.dtype.newbyteorder("="), requirements=("C", "A"))
    count, rows, cols = array.shape
    binding = sdk.binding
    pixel_type = binding.IR_TYPE_U16 if array.dtype.itemsize == 2 else binding.IR_TYPE_U32
    return array, binding.IRArrayView(array.ctypes.data, array.nbytes, pixel_type, cols, rows, count)


def frame_statistics(sdk: InstalledSdk, frames, *, sample_std: bool = False) -> FrameStatistics:
    """Return per-pixel mean and noise, plus spatial RMS of the mean map, in DN."""
    array, view = _frame_view(sdk, frames)
    mean = np.empty(array.shape[1:], dtype=np.float64)
    noise = np.empty_like(mean)
    summary = (ct.c_double * 2)()
    sdk.binding.call_sdk(
        sdk.libraries.analysis, "IR_FrameStatistics", ct.byref(view), int(sample_std),
        _double(mean), _double(noise), mean.size, summary, len(summary),
    )
    return FrameStatistics(mean, noise, summary[0], summary[1], float(mean.std()))


def two_point_nuc(sdk: InstalledSdk, low_mean, high_mean, *, valid_mask=None) -> NucCalibration:
    """Build an SDK affine calibration from two explicitly selected mean maps."""
    low = _map(low_mean)
    high = _map(high_mean)
    if low.shape != high.shape:
        raise ValueError("Low and high mean maps must have the same shape")
    rows, cols = low.shape
    mask = None if valid_mask is None else _mask(valid_mask, low.shape)
    mask_buffer = None if mask is None else mask.ctypes.data_as(ct.POINTER(ct.c_uint8))
    gain = np.empty_like(low)
    offset = np.empty_like(low)
    sdk.binding.call_sdk(
        sdk.libraries.analysis, "IR_BuildTwoPointNucF64", _double(low), _double(high),
        mask_buffer, None, rows, cols, low.size, _double(gain), _double(offset), None, 0,
    )
    return NucCalibration(gain, offset)


def apply_nuc(sdk: InstalledSdk, image, calibration: NucCalibration) -> NDArray[np.float64]:
    """Apply one affine calibration to a separate image."""
    image = _map(image)
    gain = _map(calibration.k_map)
    offset = _map(calibration.b_map)
    if image.shape != gain.shape or image.shape != offset.shape:
        raise ValueError("Calibration and image shapes must match")
    rows, cols = image.shape
    result = np.empty_like(image)
    sdk.binding.call_sdk(
        sdk.libraries.analysis, "IR_ApplyAffineMapF64", _double(image), _double(gain),
        _double(offset), rows, cols, image.size, _double(result),
    )
    return result


def noise3d(sdk: InstalledSdk, frames, *, blind_mask=None) -> Noise3D:
    """Calculate the seven SDK Noise3D components for uncorrected raw frames."""
    array, view = _frame_view(sdk, frames)
    count, rows, cols = array.shape
    binding = sdk.binding
    mask = np.zeros((rows, cols), dtype=np.uint8) if blind_mask is None else _mask(blind_mask, (rows, cols))

    histogram_bins = 100
    groups = binding.IR_NOISE3D_HIST_GROUP_COUNT
    params = binding.IRNoise3DComputeParams(binding.IR_NOISE3D_MODE_ORG, 1, histogram_bins, 0, 0.0, -999.0)
    scalars = (ct.c_double * binding.IR_NOISE3D_SCALAR_COUNT)()
    histogram = (ct.c_double * (groups * histogram_bins))()
    histogram_meta = (ct.c_double * (groups * 3))()
    ij = np.empty((rows, cols), dtype=np.float64)
    ti = np.empty((count, rows), dtype=np.float64)
    tj = np.empty((count, cols), dtype=np.float64)
    outputs = binding.IRNoise3DComputeOutputs(
        scalars, histogram, histogram_meta, _double(ij), _double(ti), _double(tj), None,
        len(histogram), ij.size, ti.size, tj.size, len(scalars), len(histogram_meta), 0, 0,
    )
    binding.call_sdk(
        sdk.libraries.analysis, "IR_Noise3DComputeFramesDn", ct.byref(view),
        mask.ctypes.data_as(ct.POINTER(ct.c_uint8)), mask.size, None, None, 0,
        ct.byref(params), ct.byref(outputs),
    )
    components = {
        axis: scalars[getattr(binding, f"IR_NOISE3D_SCALAR_DELTA_{axis.upper()}")]
        for axis in ("t", "i", "j", "ij", "ti", "tj", "tij")
    }
    return Noise3D(
        components, scalars[binding.IR_NOISE3D_SCALAR_DELTA_TOTAL],
        scalars[binding.IR_NOISE3D_SCALAR_GLOBAL_MEAN],
        int(scalars[binding.IR_NOISE3D_SCALAR_VALID_PIXEL_COUNT]),
        int(scalars[binding.IR_NOISE3D_SCALAR_VALID_SAMPLE_COUNT]), ij, ti, tj,
    )


def _finite_number(value, label, *, positive=False):
    if (isinstance(value, (bool, np.bool_)) or
            not isinstance(value, (int, float, np.integer, np.floating))):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f"{label} must be a finite number") from None
    if not np.isfinite(number) or (positive and number <= 0):
        raise ValueError(f"{label} must be finite{' and positive' if positive else ''}")
    return number


def _mask_pointer(mask):
    return mask.ctypes.data_as(ct.POINTER(ct.c_uint8))


def burst_metrics(sdk: InstalledSdk, low_frames, high_frames, evaluation_frames, *,
                  delta_t_c, volts_per_dn, valid_mask=None) -> BurstMetrics:
    """Evaluate three explicitly selected U16/U32 frame stacks using the frozen SDK.

    Upper layers enforce independent calibration/evaluation provenance and matching
    acquisition conditions. delta_t_c is high-minus-low *actual* temperature (>0);
    volts_per_dn is an explicit positive conversion. Every included high-low response
    must be positive: zero/reversed pixels require an explicit exclusion, never an
    implicit epsilon or SDK safe-divide zero.

    Evaluation needs N>=2. sigma is each raw pixel's population temporal std (ddof=0).
    TN mean=mean(sigma), TN RMS=sqrt(mean(sigma**2)); estimated NETD (mK) is
    1000*delta_t_c*mean(sigma)/mean(high_mean-low_mean), over valid pixels.
    SDK two-point NUC is applied in double precision to the independent evaluation.
    RFPN=population spatial std of its temporal mean, in DN and V. Denoised RFPN is
    sqrt(max(0, RFPN**2-mean(nuc_sigma**2)/N)), factor=1; both are always returned.
    No blackbody emissivity, spectral responsivity or physical NEP is inferred.
    """
    delta_t = _finite_number(delta_t_c, "delta_t_c", positive=True)
    conversion = _finite_number(volts_per_dn, "volts_per_dn", positive=True)
    low_array, _ = _frame_view(sdk, low_frames)
    high_array, _ = _frame_view(sdk, high_frames)
    evaluation, view = _frame_view(sdk, evaluation_frames)
    shape = evaluation.shape[1:]
    if low_array.shape[1:] != shape or high_array.shape[1:] != shape:
        raise ValueError("Calibration and evaluation image shapes must match")
    if len(evaluation) < 2:
        raise ValueError("Evaluation requires at least 2 frames for temporal noise")
    mask = np.ones(shape, dtype=np.uint8) if valid_mask is None else _mask(valid_mask, shape).copy()
    valid = mask.astype(bool)
    if not valid.any():
        raise ValueError("At least one valid pixel is required")
    low = frame_statistics(sdk, low_array).mean_map
    high = frame_statistics(sdk, high_array).mean_map
    response = high - low
    if np.any(response[valid] <= 0):
        raise ValueError("Every valid high-minus-low response must be positive; mask zero/reversed response pixels")
    reference = float(response[valid].mean())
    calibration = two_point_nuc(sdk, low, high, valid_mask=mask)
    raw = frame_statistics(sdk, evaluation)
    nuc_mean, nuc_noise = np.empty(shape), np.empty(shape)
    summary = (ct.c_double * 2)()
    binding = sdk.binding
    binding.call_sdk(sdk.libraries.analysis, "IR_FrameStatisticsNuc", ct.byref(view), 0,
                     _double(calibration.k_map), _double(calibration.b_map), None, _mask_pointer(mask),
                     _double(nuc_mean), _double(nuc_noise), nuc_mean.size, summary, len(summary))

    def evaluate(mean, noise):
        context = binding.IRGjbDriftContext(conversion, delta_t, reference, 0., 0., 1.,
                                            len(evaluation), binding.IR_NOISE_SUBTRACT_VARIANCE_QUADRATURE, 1, 0)
        result = binding.IRGjbBurstMetrics()
        rows, cols = shape
        binding.call_sdk(sdk.libraries.analysis, "IR_GjbEvaluateBurstMetrics", _double(mean), _double(noise),
                         _mask_pointer(mask), rows, cols, mean.size, ct.byref(context), ct.byref(result))
        return result

    org = evaluate(raw.mean_map, raw.noise_map)
    corrected = evaluate(nuc_mean, nuc_noise)
    scalars = (org.mean_dn, org.avg_temporal_noise_dn, org.rms_temporal_noise_dn, org.estimated_netd_mk,
               corrected.spatial_std_dn, corrected.spatial_std_v,
               corrected.spatial_std_denoised_dn, corrected.spatial_std_denoised_v)
    if not all(np.isfinite(value) for value in scalars):
        raise ValueError("Burst metric conversion produced non-finite results")
    return BurstMetrics(*scalars, int(org.valid_pixel_count), len(evaluation),
                        low, high, raw.mean_map, raw.noise_map, calibration.k_map, calibration.b_map,
                        nuc_mean, nuc_noise, mask)


def threshold_blind_pixels(sdk: InstalledSdk, response_map, noise_map, *, response_min_dn,
                           response_max_dn, noise_max_dn, valid_mask=None) -> ThresholdBlindPixels:
    """Absolute DN thresholds, inclusive at both endpoints; no default DUT criteria.

    Response passes [response_min_dn, response_max_dn]; population temporal noise
    passes [0, noise_max_dn]. Non-finite values fail. A base exclusion only appears
    in total_blind_mask; response/noise masks classify base-valid pixels separately.
    """
    response, noise = _map(response_map), _map(noise_map)
    if response.shape != noise.shape:
        raise ValueError("Response and noise map shapes must match")
    lower = _finite_number(response_min_dn, "response_min_dn")
    upper = _finite_number(response_max_dn, "response_max_dn")
    noise_max = _finite_number(noise_max_dn, "noise_max_dn")
    if lower > upper or noise_max < 0:
        raise ValueError("Threshold ranges must be ordered and noise_max_dn nonnegative")
    base = np.ones(response.shape, dtype=np.uint8) if valid_mask is None else _mask(valid_mask, response.shape)
    rows, cols = response.shape

    def classify(data, low, high):
        passed = np.empty(response.shape, dtype=np.uint8)
        sdk.binding.call_sdk(sdk.libraries.analysis, "IR_ThresholdMaskF64", _double(data), _mask_pointer(base),
                             rows, cols, data.size, sdk.binding.IR_THRESH_ABSOLUTE, low, high,
                             _mask_pointer(passed), None, None)
        return np.bitwise_and(base, 1-passed)

    response_bad = classify(response, lower, upper)
    noise_bad = classify(noise, 0., noise_max)
    total = np.bitwise_or(1-base, np.bitwise_or(response_bad, noise_bad))
    return ThresholdBlindPixels(response_bad, noise_bad, total, 1-total, int(np.count_nonzero(total)))


def noise3d_blind_pixels(sdk: InstalledSdk, low_mean, high_mean, noise_map, *, response_lower_mul,
                        response_upper_mul, noise_lower_mul, noise_upper_mul, k_epsilon) -> Noise3DBlindPixels:
    """Wrap Noise3D calibration filtering with explicit mean-relative multipliers.

    SDK first filters noise against its full-map mean, then calculates response mean
    only over noise-pass pixels and filters response. Both ranges include endpoints.
    Inputs must be finite; noise nonnegative; at least two valid pixels must remain.
    Offset reference is the supplied low mean (copied), so use the Noise3D convention
    k*(raw-low_mean)+b_avg_dn, not affine k*raw+b. Masks: 1=blind; valid_mask: 1=valid.
    k_epsilon is an explicit nonnegative denominator regularizer, never a hidden DUT
    response threshold. All thresholds must be supplied by the caller.
    """
    low, high, noise = _map(low_mean), _map(high_mean), _map(noise_map)
    if low.shape != high.shape or low.shape != noise.shape:
        raise ValueError("Calibration and noise map shapes must match")
    params = [_finite_number(value, label) for value, label in (
        (response_lower_mul, "response_lower_mul"), (response_upper_mul, "response_upper_mul"),
        (noise_lower_mul, "noise_lower_mul"), (noise_upper_mul, "noise_upper_mul"), (k_epsilon, "k_epsilon"))]
    if min(params) < 0 or params[0] > params[1] or params[2] > params[3]:
        raise ValueError("Noise3D thresholds must be nonnegative and ordered")
    if not all(np.isfinite(data).all() for data in (low, high, noise)) or np.any(noise < 0):
        raise ValueError("Noise3D maps must be finite and noise nonnegative")
    binding = sdk.binding
    rows, cols = low.shape
    masks = [np.empty(low.shape, dtype=np.uint8) for _ in range(4)]
    gain = np.empty_like(low)
    stats = (ct.c_double * binding.IR_NOISE3D_STATS_COUNT)()
    settings = binding.IRNoise3DCalibParams(*params)
    outputs = binding.IRNoise3DCalibOutputs(*(_mask_pointer(mask) for mask in masks),
                                           _double(gain), stats, low.size, len(stats), 0)
    binding.call_sdk(sdk.libraries.analysis, "IR_Noise3DBuildCalibDn", _double(high), _double(low),
                     _double(noise), _double(low), rows, cols, low.size, ct.byref(settings), ct.byref(outputs))
    if not np.isfinite(gain).all():
        raise ValueError("Noise3D calibration produced non-finite gains")
    return Noise3DBlindPixels(*masks, int(stats[binding.IR_NOISE3D_STAT_TOTAL_BLIND_COUNT]),
                              gain, low.copy(), stats[binding.IR_NOISE3D_STAT_B_AVG],
                              stats[binding.IR_NOISE3D_STAT_RESPONSE_MEAN], stats[binding.IR_NOISE3D_STAT_RMS_MEAN])
