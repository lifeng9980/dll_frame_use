"""Pure drift / noise metrics (zero Qt, zero hardware, floating point only).

This module is the *algorithm* face of the drift & flicker long-run test.  It is a
direct port of the frozen C++ references shipped with ``optmeas-usb/processing``:

* ``noise3d_dn.cpp`` — masked two-point calibration tables (K/B), the seven-term
  3-D noise decomposition (``DELTA_T`` … ``DELTA_SYS``) and its histograms, in both
  ORG and NUC frame domains.
* ``GjbDataProcess.cpp`` — fixed-reference NETD / blind-pixel criteria and the
  masked response / noise / NETD averages.
* ``FlickerPixelTest.cpp`` — spatial exceedance flicker (``|x - frame mean| >
  N·σ`` counted per pixel) on calibrated frames.

Contract highlights
-------------------
* **Float only** — every input is converted to ``float64``; non-finite input,
  wrong shapes, missing frames, empty rows/columns and non-positive reference
  values raise :class:`DriftMetricsError` (a ``ValueError``).  Nothing is
  silently clamped or passed.
* **Matrices are external artifacts** — the returned metric dictionaries hold
  scalars / small summaries only.  Full K/B maps, per-pixel noise maps and
  flicker masks stay inside the frozen result objects and are written with
  :func:`save_artifacts` to an external ``.npz`` work product.
* **Mask conventions follow their references** —
  :func:`compute_noise3d_dn` uses the frozen DLL convention (``mask != 0`` means
  *invalid/blind*), while calibration / flicker / GJB helpers use the
  ``Noise3dDataProcess`` / ``FlickerPixelTest`` convention (``mask != 0`` means
  *valid*).  Each function documents which one it takes.
* **Definitions shared with the UI rows** — ``drift_dn_per_min`` is the linear
  slope of slot means in DN/minute, ``noise_1f`` is the sigma of the residuals
  after removing that linear trend, ``flicker_index = noise_1f / bn_dn`` and
  every ``*_gap`` is ``measured − limit`` (``> 0`` = over the limit).

No device, serial port, power supply or Qt import is allowed here; the module is
safe to import from the headless runner and from offline analysis.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:  # numpy is a declared dependency; keep the module importable without it.
    import numpy as np
except ImportError:  # pragma: no cover - exercised only on a broken install
    np = None  # type: ignore[assignment]


__all__ = [
    "DriftMetricsError",
    "CalibrationResult",
    "VnBnResult",
    "NetdResult",
    "RESPONSE_HIGH_35",
    "RESPONSE_LOW_20",
    "DEFAULT_SATURATION_GUARD",
    "build_calibration_tables",
    "compute_noise3d_dn",
    "estimate_vn_bn",
    "verify_bn",
    "estimate_netd",
    "find_blind_pixels",
    "build_dual_temp_blind_mask",
    "saturation_metrics",
    "evaluate_well_fill_scalar",
    "analyze_flicker",
    "decompose_spatial_fpn_residual",
    "compute_nearstate_flicker_report",
    "linear_drift_dn_per_min",
    "noise_1f_dn",
    "flicker_index",
    "slow_drift_flicker_ratio",
    "evaluate_drift_point",
    "save_artifacts",
    "save_noise3d_artifacts",
    "save_flicker_masks",
]


#: ``high35`` response upper limit: mean response × 1.35 (+35 %).
RESPONSE_HIGH_35 = 1.35
#: ``low20`` response lower limit: mean response × 0.80 (−20 %).
RESPONSE_LOW_20 = 0.80
#: Default 70 % well-fill guard: ``mean_dn <= 0.70 * saturation_dn`` is safe.
DEFAULT_SATURATION_GUARD = 0.70

_EPS = 1.0e-12


class DriftMetricsError(ValueError):
    """Invalid input, missing frame or non-finite metric result."""


# --------------------------------------------------------------------------- helpers


def _req() -> Any:
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise DriftMetricsError("numpy 不可用：drift_metrics 需要 numpy 进行浮点运算")
    return np


def _as_float(value: Any, name: str) -> float:
    try:
        converted = float(value)
    except (TypeError, ValueError) as exc:
        raise DriftMetricsError(f"{name} 必须是浮点数，收到 {value!r}") from exc
    if not math.isfinite(converted):
        raise DriftMetricsError(f"{name} 必须是有限浮点数，收到 {value!r}")
    return converted


def _as_int(value: Any, name: str) -> int:
    try:
        converted = int(value)
    except (TypeError, ValueError) as exc:
        raise DriftMetricsError(f"{name} 必须是整数，收到 {value!r}") from exc
    return converted


def _fit_shape(values: Any, rows: int, cols: int, name: str) -> Any:
    """Return a finite ``float64`` array shaped ``(rows, cols)``."""

    np_mod = _req()
    array = np_mod.asarray(values, dtype=np_mod.float64)
    if array.ndim == 1:
        if array.size != rows * cols:
            raise DriftMetricsError(
                f"{name} 展平长度 {array.size} != rows*cols={rows * cols}"
            )
        array = array.reshape(rows, cols)
    if array.shape != (rows, cols):
        raise DriftMetricsError(f"{name} 形状 {array.shape} != ({rows}, {cols})")
    if not np_mod.all(np_mod.isfinite(array)):
        raise DriftMetricsError(f"{name} 含有 NaN/Inf，拒绝继续计算")
    return array


def _valid_mask(mask: Any, rows: int, cols: int, *, nonzero_is_valid: bool) -> Any:
    """Boolean valid-pixel mask; documents and enforces the caller convention."""

    np_mod = _req()
    if mask is None:
        return np_mod.ones((rows, cols), dtype=bool)
    array = np_mod.asarray(mask)
    if array.size != rows * cols:
        raise DriftMetricsError(
            f"mask 长度 {array.size} != rows*cols={rows * cols}"
        )
    if array.ndim == 1:
        array = array.reshape(rows, cols)
    if array.shape != (rows, cols):
        raise DriftMetricsError(f"mask 形状 {array.shape} != ({rows}, {cols})")
    if np_mod.issubdtype(array.dtype, np_mod.floating):
        if not np_mod.all(np_mod.isfinite(array)):
            raise DriftMetricsError("mask 含有 NaN/Inf，拒绝继续计算")
    return array != 0 if nonzero_is_valid else array == 0


def _seq_sum(values: Any) -> float:
    """Left-to-right sum, matching the C++ reference accumulation order."""

    np_mod = _req()
    array = np_mod.asarray(values, dtype=np_mod.float64).ravel()
    if array.size == 0:
        return 0.0
    return float(np_mod.cumsum(array)[-1])


def _sample_std_sum(total: float, squares: float, count: int) -> float:
    """Sample sigma from ``sum``/``sum of squares`` exactly like ``noise3d_dn.cpp``."""

    if count < 2:
        return 0.0
    numerator = squares - (total * total / float(count))
    if numerator < 0.0:
        if numerator > -1.0e-8:
            numerator = 0.0
        else:
            raise DriftMetricsError("浮点残差为负，无法计算样本标准差（数值无效）")
    return math.sqrt(numerator / float(count - 1))


def _sample_std_sequence(values: Any) -> float:
    """Two-pass sample sigma (``ddof=1``) in the reference's summation order."""

    np_mod = _req()
    array = np_mod.asarray(values, dtype=np_mod.float64).ravel()
    count = int(array.size)
    if count < 2:
        return 0.0
    mean = _seq_sum(array) / float(count)
    deviations = array - mean
    squares = _seq_sum(deviations * deviations)
    return math.sqrt(squares / float(count - 1))


def _median(values: Any) -> float | None:
    np_mod = _req()
    array = np_mod.asarray(values, dtype=np_mod.float64).ravel()
    array = array[np_mod.isfinite(array)]
    if array.size == 0:
        return None
    return float(np_mod.median(array))


def _check_geometry(rows: Any, cols: Any) -> tuple[int, int]:
    r = _as_int(rows, "rows")
    c = _as_int(cols, "cols")
    if r <= 0 or c <= 0:
        raise DriftMetricsError(f"rows/cols 必须为正，收到 {r}x{c}")
    return r, c


def save_artifacts(path: str | Path, **arrays: Any) -> str:
    """Persist metric matrices to an external ``.npz`` artifact (never JSON).

    Only arrays declared by the caller are written; the lightweight metric dicts
    stay matrix-free.  Returns the absolute path written.
    """

    np_mod = _req()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {name: np_mod.asarray(value) for name, value in arrays.items()}
    if not payload:
        raise DriftMetricsError("save_artifacts 未收到任何矩阵")
    np_mod.savez_compressed(target, **payload)
    return str(target)


# --------------------------------------------------------------------------- calibration


@dataclass(eq=False)
class CalibrationResult:
    """Masked two-point K/B calibration (``high35 / low20`` response window).

    ``k_map``/``b_map`` and the four masks are matrices: keep them out of UI rows
    and CSV/JSON exports and persist them with :func:`save_artifacts`.
    """

    rows: int
    cols: int
    calibration_id: str = ""
    gpol_v: float | None = None
    tint_us: int | None = None
    k_map: Any = field(default=None, repr=False)
    b_map: Any = field(default=None, repr=False)
    valid_mask: Any = field(default=None, repr=False)
    response_blind_mask: Any = field(default=None, repr=False)
    rms_blind_mask: Any = field(default=None, repr=False)
    total_blind_mask: Any = field(default=None, repr=False)
    response_mean: float = 0.0
    response_low: float = 0.0
    response_high: float = 0.0
    rms_mean: float = 0.0
    rms_low: float = 0.0
    rms_high: float = 0.0
    response_blind_count: int = 0
    rms_blind_count: int = 0
    total_blind_count: int = 0
    valid_count: int = 0
    b_avg: float = 0.0
    k_mean_valid: float = 0.0

    @property
    def pixel_count(self) -> int:
        return self.rows * self.cols

    def metrics(self) -> dict[str, Any]:
        """Lightweight, JSON-safe summary (no matrices)."""

        pixels = float(max(1, self.pixel_count))
        return {
            "calibration_id": self.calibration_id,
            "gpol_v": self.gpol_v,
            "tint_us": self.tint_us,
            "rows": self.rows,
            "cols": self.cols,
            "response_mean_dn": self.response_mean,
            "response_low_dn": self.response_low,
            "response_high_dn": self.response_high,
            "rms_mean_dn": self.rms_mean,
            "rms_low_dn": self.rms_low,
            "rms_high_dn": self.rms_high,
            "response_blind_count": self.response_blind_count,
            "response_blind_ratio": self.response_blind_count / pixels,
            "rms_blind_count": self.rms_blind_count,
            "rms_blind_ratio": self.rms_blind_count / pixels,
            "total_blind_count": self.total_blind_count,
            "total_blind_ratio": self.total_blind_count / pixels,
            "valid_count": self.valid_count,
            "valid_ratio": self.valid_count / pixels,
            "b_avg_dn": self.b_avg,
            "k_mean_valid": self.k_mean_valid,
        }

    def save_artifacts(self, path: str | Path) -> str:
        return save_artifacts(
            path,
            k_map=self.k_map,
            b_map=self.b_map,
            valid_mask=self.valid_mask,
            response_blind_mask=self.response_blind_mask,
            rms_blind_mask=self.rms_blind_mask,
            total_blind_mask=self.total_blind_mask,
        )


def build_calibration_tables(
    high_mean: Any,
    low_mean: Any,
    rms: Any,
    b_map: Any,
    rows: Any = None,
    cols: Any = None,
    *,
    valid_mask: Any = None,
    response_lower_mul: float = RESPONSE_LOW_20,
    response_upper_mul: float = RESPONSE_HIGH_35,
    rms_lower_mul: float = 0.0,
    rms_upper_mul: float = 2.0,
    k_epsilon: float = 1.0e-5,
    calibration_id: str = "",
    gpol_v: float | None = None,
    tint_us: int | None = None,
) -> CalibrationResult:
    """Build masked K/B maps from high/low temperature mean images.

    Port of ``Noise3D_BuildCalibTables_Dn`` with the production ``high35`` /
    ``low20`` defaults:

    * ``mask != 0`` means **valid** (``Noise3dDataProcess`` convention).  When a
      mask is given the response/RMS multiplier windows are skipped and the
      supplied mask is authoritative, exactly like the reference.
    * response = ``high_mean - low_mean`` must be positive on average; its mean
      is taken over pixels that pass the RMS window first, then the response
      window ``[response_mean*low_mul, response_mean*high_mul]`` is applied
      (defaults ``0.80`` / ``1.35`` = ``low20`` / ``high35``).
    * RMS blind window ``[rms_mean*0.0, rms_mean*2.0]`` by default.
    * ``k = response_mean / (response + k_epsilon)``, blind pixels get ``k = 0``;
      ``b`` is the supplied bias map, ``b_avg`` its mean over valid pixels.

    Raises :class:`DriftMetricsError` for non-finite maps, empty rows/columns or
    fewer than two valid pixels.
    """

    np_mod = _req()
    if rows is None and np_mod.asarray(high_mean).ndim == 2:
        rows, cols = np_mod.asarray(high_mean).shape
    rows, cols = _check_geometry(rows, cols)

    high = _fit_shape(high_mean, rows, cols, "high_mean")
    low = _fit_shape(low_mean, rows, cols, "low_mean")
    rms_map = _fit_shape(rms, rows, cols, "rms")
    bias = _fit_shape(b_map, rows, cols, "b_map")

    low_mul = _as_float(response_lower_mul, "response_lower_mul")
    high_mul = _as_float(response_upper_mul, "response_upper_mul")
    rms_low_mul = _as_float(rms_lower_mul, "rms_lower_mul")
    rms_high_mul = _as_float(rms_upper_mul, "rms_upper_mul")
    eps = _as_float(k_epsilon, "k_epsilon")
    if low_mul > high_mul:
        raise DriftMetricsError("response_lower_mul 不得大于 response_upper_mul")
    if rms_low_mul > rms_high_mul:
        raise DriftMetricsError("rms_lower_mul 不得大于 rms_upper_mul")
    if eps < 0.0:
        raise DriftMetricsError("k_epsilon 必须 >= 0")

    authoritative = valid_mask is not None
    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)

    pixel_count = rows * cols
    rms_mean = _seq_sum(rms_map) / float(pixel_count)
    rms_low = rms_low_mul * rms_mean
    rms_high = rms_high_mul * rms_mean

    if authoritative:
        rms_blind = np_mod.zeros((rows, cols), dtype=bool)
    else:
        rms_blind = (rms_map < rms_low) | (rms_map > rms_high)
    rms_blind_count = int(np_mod.count_nonzero(rms_blind))
    valid = valid & ~rms_blind
    if int(np_mod.count_nonzero(valid)) < 2:
        raise DriftMetricsError("RMS 过滤后有效像元不足两个")

    response = high - low
    response_mean = _seq_sum(response[valid]) / float(np_mod.count_nonzero(valid))
    if not response_mean > 0.0:
        raise DriftMetricsError(
            "平均响应必须为正：请检查 high/low 图顺序或反转（ORG/NUC 同域）"
        )

    response_low = low_mul * response_mean
    response_high = high_mul * response_mean
    if authoritative:
        response_blind = np_mod.zeros((rows, cols), dtype=bool)
    else:
        response_blind = ((response < response_low) | (response > response_high)) & valid
    response_blind_count = int(np_mod.count_nonzero(response_blind))
    valid = valid & ~response_blind

    valid_count = int(np_mod.count_nonzero(valid))
    if valid_count < 2:
        raise DriftMetricsError("响应窗口过滤后有效像元不足两个")

    row_counts = valid.sum(axis=1)
    col_counts = valid.sum(axis=0)
    if np_mod.any(row_counts == 0) or np_mod.any(col_counts == 0):
        raise DriftMetricsError("标定掩膜存在整行/整列无效像元（无法做行/列分解）")

    total_blind = ~valid
    k_map = np_mod.zeros((rows, cols), dtype=np_mod.float64)
    k_map[valid] = response_mean / (response[valid] + eps)
    k_values = k_map[valid]
    if not np_mod.all(np_mod.isfinite(k_values)):
        raise DriftMetricsError("K 图出现非有限值")

    b_values = bias[valid]
    b_avg = _seq_sum(b_values) / float(valid_count)
    k_mean_valid = _seq_sum(k_values) / float(valid_count)
    if not (math.isfinite(b_avg) and math.isfinite(k_mean_valid)):
        raise DriftMetricsError("B/K 平均值非有限")

    return CalibrationResult(
        rows=rows,
        cols=cols,
        calibration_id=str(calibration_id or ""),
        gpol_v=None if gpol_v is None else _as_float(gpol_v, "gpol_v"),
        tint_us=None if tint_us is None else _as_int(tint_us, "tint_us"),
        k_map=k_map,
        b_map=bias.copy(),
        valid_mask=valid.astype(np_mod.uint8),
        response_blind_mask=response_blind.astype(np_mod.uint8),
        rms_blind_mask=rms_blind.astype(np_mod.uint8),
        total_blind_mask=total_blind.astype(np_mod.uint8),
        response_mean=response_mean,
        response_low=response_low,
        response_high=response_high,
        rms_mean=rms_mean,
        rms_low=rms_low,
        rms_high=rms_high,
        response_blind_count=response_blind_count,
        rms_blind_count=rms_blind_count,
        total_blind_count=int(np_mod.count_nonzero(total_blind)),
        valid_count=valid_count,
        b_avg=b_avg,
        k_mean_valid=k_mean_valid,
    )


# --------------------------------------------------------------------------- 3-D noise

_SCALARS = (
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


def _build_histogram(np_mod: Any, values: Any, bins: int) -> tuple[list[float], list[float], list[float]]:
    """Reference histogram: uniform bins, ``width=1.0`` when ``max == min``."""

    array = np_mod.asarray(values, dtype=np_mod.float64).ravel()
    if array.size == 0:
        return [0.0] * bins, [0.0, 0.0, 1.0][:3], [0.0] * 0
    minimum = float(array.min())
    maximum = float(array.max())
    width = (maximum - minimum) / float(bins) if maximum > minimum else 1.0
    counts = [0.0] * bins
    for value in array.tolist():
        index = 0
        if maximum > minimum:
            index = int((value - minimum) / width)
            if index >= bins:
                index = bins - 1
            if index < 0:
                index = 0
        counts[index] += 1.0
    x = [minimum + (float(index) + 0.5) * width for index in range(bins)]
    return counts, x, [minimum, maximum, width]


def _nuc_transform(np_mod: Any, frames: Any, k_map: Any, b_map: Any, b_avg: float) -> Any:
    k = np_mod.asarray(k_map, dtype=np_mod.float64)
    b = np_mod.asarray(b_map, dtype=np_mod.float64)
    if not (np_mod.all(np_mod.isfinite(k)) and np_mod.all(np_mod.isfinite(b))):
        raise DriftMetricsError("NUC 模式要求 kMap/bMap 全图为有限浮点")
    return k[None, :, :] * (frames - b[None, :, :]) + b_avg


def _clamp_u16(np_mod: Any, values: Any) -> Any:
    rounded = np_mod.where(values >= 0.0, np_mod.floor(values + 0.5), np_mod.ceil(values - 0.5))
    return np_mod.clip(rounded, 0.0, 65535.0).astype(np_mod.uint16)


_EXACT_TIJ_SAMPLES = 1_000_000


def _frame_stack(frames: Any, rows: int, cols: int, name: str = "frames") -> Any:
    """Validate a frame stack without converting the whole batch to float64.

    Integer / float frames are kept in their source dtype; :func:`compute_noise3d_dn`
    converts one frame at a time so a 100x512x640 batch never materialises several
    260 MB float64 intermediates.
    """

    np_mod = _req()
    raw = np_mod.asarray(frames)
    pixels = rows * cols
    if raw.ndim == 1:
        if raw.size == 0 or raw.size % pixels != 0:
            raise DriftMetricsError(
                f"{name} 展平长度 {raw.size} 不是 rows*cols={pixels} 的整数倍（缺帧或错批）"
            )
        raw = raw.reshape(-1, rows, cols)
    elif raw.ndim == 2 and raw.shape == (rows, cols):
        raw = raw.reshape(1, rows, cols)
    if raw.ndim != 3 or raw.shape[1:] != (rows, cols):
        raise DriftMetricsError(f"{name} 形状 {raw.shape} != (T, {rows}, {cols})")
    if raw.dtype.kind not in "biuf":
        raise DriftMetricsError(f"{name} 必须是数值数组，收到 dtype={raw.dtype}")
    return raw


def compute_noise3d_dn(
    frames: Any,
    mask: Any,
    rows: Any,
    cols: Any,
    frame_count: Any = None,
    compute_mode: Any = 0,
    k_map: Any = None,
    b_map: Any = None,
    b_avg: Any = 0.0,
    hist_interval: Any = 100,
    invalid_fill: Any = -1.0,
    thread_count: Any = 0,
    include_maps: bool = False,
    include_histograms: bool = False,
    include_nuc_frames: bool = False,
) -> dict[str, Any]:
    """Seven-term 3-D noise decomposition, port of ``Noise3D_ComputeFrames_Dn``.

    ``mask != 0`` means **invalid/blind** (frozen DLL convention).  ``frames``
    may be ``(T, rows, cols)`` or a flat ``T*rows*cols`` sequence.  ``compute_mode``
    is ``0 = ORG`` and ``1 = NUC`` (``k*(org-b)+b_avg``).

    Batch memory is bounded: the input stack is validated in its source dtype and
    processed one frame at a time, so a 100x512x640 uint16 batch (65 MB RAW) only
    adds a single float64 frame, one per-pixel sum and the small row/column maps
    (~6 MB total) instead of keeping several 260 MB float64 copies.  Pass an
    existing ``uint16`` ndarray (or ``np.memmap``) to avoid the one-time flatten
    copy of a Python list.

    The returned dictionary is lightweight by default: nine ``DELTA_*`` scalars,
    counters and the two named groupings — **ORG four terms**
    ``σ_t / σ_tv / σ_th / σ_tvh`` (T, TI, TJ, TIJ) and **NUC three terms**
    ``σ_vh / σ_v / σ_h`` (IJ, I, J).  Pass ``include_maps`` /
    ``include_histograms`` / ``include_nuc_frames`` to attach matrices for
    :func:`save_artifacts` (``residual_tij`` is only materialised for batches
    below 1 M samples).

    Every invalid contract raises :class:`DriftMetricsError`; nothing returns a
    silent zero result.
    """

    np_mod = _req()
    rows, cols = _check_geometry(rows, cols)
    raw = _frame_stack(frames, rows, cols)
    total_frames = int(raw.shape[0])
    if frame_count is not None:
        declared = _as_int(frame_count, "frame_count")
        if declared != total_frames:
            raise DriftMetricsError(
                f"声明帧数 {declared} != 实际帧数 {total_frames}（缺帧或错批）"
            )
    if total_frames < 2:
        raise DriftMetricsError("frameCount 必须 >= 2（至少两帧才能算时间噪声）")

    mode = _as_int(compute_mode, "compute_mode")
    if mode not in (0, 1):
        raise DriftMetricsError(f"compute_mode 必须为 0(ORG) 或 1(NUC)，收到 {mode}")
    bins = _as_int(hist_interval, "hist_interval")
    if bins <= 0:
        raise DriftMetricsError("hist_interval 必须为正")
    _as_int(thread_count, "thread_count")  # accepted for API parity; numpy decides
    fill = _as_float(invalid_fill, "invalid_fill")
    filler = _as_float(b_avg, "b_avg")

    valid = _valid_mask(mask, rows, cols, nonzero_is_valid=False)
    valid_count = int(np_mod.count_nonzero(valid))
    if valid_count < 2:
        raise DriftMetricsError("至少需要两个有效像元")
    row_counts = valid.sum(axis=1)
    col_counts = valid.sum(axis=0)
    if np_mod.any(row_counts == 0) or np_mod.any(col_counts == 0):
        raise DriftMetricsError("每一行/每一列都必须保留至少一个有效像元")

    k_full = b_full = None
    if mode == 1:
        if k_map is None or b_map is None:
            raise DriftMetricsError("NUC 模式需要 kMap 与 bMap")
        k_full = _fit_shape(k_map, rows, cols, "kMap")
        b_full = _fit_shape(b_map, rows, cols, "bMap")

    nuc_frames = None
    if include_nuc_frames:
        nuc_frames = np_mod.full(
            (total_frames, rows, cols), float(_clamp_u16(np_mod, np_mod.asarray([filler]))[0]),
            dtype=np_mod.uint16,
        )

    def frame_at(index: int) -> Any:
        frame = np_mod.array(raw[index], dtype=np_mod.float64, copy=True)
        if not np_mod.all(np_mod.isfinite(frame)):
            raise DriftMetricsError(f"第 {index + 1} 帧含有 NaN/Inf（无效输入）")
        if mode == 1:
            frame = k_full * (frame - b_full) + filler
            if not np_mod.all(np_mod.isfinite(frame)):
                raise DriftMetricsError(f"第 {index + 1} 帧 NUC 结果非有限")
            if nuc_frames is not None:
                clamped = _clamp_u16(np_mod, frame)
                nuc_frames[index][valid] = clamped[valid]
        return frame

    frame_sums = np_mod.empty(total_frames, dtype=np_mod.float64)
    pixel_sums = np_mod.zeros((rows, cols), dtype=np_mod.float64)
    for index in range(total_frames):
        frame = frame_at(index)
        frame_sums[index] = _seq_sum(frame[valid])
        pixel_sums[valid] += frame[valid]
    global_sum = _seq_sum(frame_sums)
    valid_samples = valid_count * total_frames
    global_mean = global_sum / float(valid_samples)

    frame_mean = frame_sums / float(valid_count) - global_mean
    pixel_mean = pixel_sums / float(total_frames) - global_mean

    row_mean = np_mod.zeros(rows, dtype=np_mod.float64)
    col_mean = np_mod.zeros(cols, dtype=np_mod.float64)
    for index in range(rows):
        row_valid = valid[index]
        row_mean[index] = _seq_sum(pixel_mean[index][row_valid]) / float(row_counts[index])
    for index in range(cols):
        col_valid = valid[:, index]
        col_mean[index] = _seq_sum(pixel_mean[col_valid, index]) / float(col_counts[index])
    del pixel_sums

    map_ij = np_mod.full((rows, cols), fill, dtype=np_mod.float64)
    map_ij[valid] = (pixel_mean - row_mean[:, None] - col_mean[None, :])[valid]

    ti_sums = np_mod.zeros((total_frames, rows), dtype=np_mod.float64)
    tj_sums = np_mod.zeros((total_frames, cols), dtype=np_mod.float64)
    for index in range(total_frames):
        frame = frame_at(index)
        frame -= global_mean
        for row in range(rows):
            row_valid = valid[row]
            ti_sums[index, row] = _seq_sum(frame[row][row_valid])
        for col in range(cols):
            col_valid = valid[:, col]
            tj_sums[index, col] = _seq_sum(frame[col_valid, col])
    map_ti = ti_sums / row_counts[None, :] - frame_mean[:, None] - row_mean[None, :]
    map_tj = tj_sums / col_counts[None, :] - frame_mean[:, None] - col_mean[None, :]
    del ti_sums, tj_sums

    scalars: dict[str, float] = {}
    scalars["DELTA_T"] = _sample_std_sequence(frame_mean)
    scalars["DELTA_I"] = _sample_std_sequence(row_mean)
    scalars["DELTA_J"] = _sample_std_sequence(col_mean)

    ij_values = map_ij[valid]
    scalars["DELTA_IJ"] = _sample_std_sum(
        _seq_sum(ij_values), _seq_sum(ij_values * ij_values), valid_count
    )
    del ij_values
    ti_values = map_ti.ravel()
    scalars["DELTA_TI"] = _sample_std_sum(
        _seq_sum(ti_values), _seq_sum(ti_values * ti_values), int(ti_values.size)
    )
    tj_values = map_tj.ravel()
    scalars["DELTA_TJ"] = _sample_std_sum(
        _seq_sum(tj_values), _seq_sum(tj_values * tj_values), int(tj_values.size)
    )
    del ti_values, tj_values

    flat_valid = np_mod.flatnonzero(valid.ravel())
    row_of_pixel, col_of_pixel = np_mod.unravel_index(flat_valid, (rows, cols))
    map_ij_flat = map_ij.ravel()[flat_valid]
    exact = valid_samples <= _EXACT_TIJ_SAMPLES
    residual_store: list[Any] | None = [] if exact else None

    def residual_frame(index: int, frame: Any) -> Any:
        return (
            frame[valid] - global_mean
            - frame_mean[index]
            - row_mean[row_of_pixel]
            - col_mean[col_of_pixel]
            - map_ij_flat
            - map_ti[index, row_of_pixel]
            - map_tj[index, col_of_pixel]
        )

    tij_sum = 0.0
    tij_squares = 0.0
    tij_min = math.inf
    tij_max = -math.inf
    tij_all = None
    for index in range(total_frames):
        residual = residual_frame(index, frame_at(index))
        if residual_store is not None:
            residual_store.append(residual)
        else:
            tij_sum += _seq_sum(residual)
            tij_squares += _seq_sum(residual * residual)
            tij_min = min(tij_min, float(residual.min()))
            tij_max = max(tij_max, float(residual.max()))
    if residual_store is not None:
        tij_all = np_mod.concatenate(residual_store) if residual_store else np_mod.zeros(0)
        residual_store = None
        tij_sum = _seq_sum(tij_all)
        tij_squares = _seq_sum(tij_all * tij_all)
        if tij_all.size:
            tij_min = float(tij_all.min())
            tij_max = float(tij_all.max())
    scalars["DELTA_TIJ"] = _sample_std_sum(tij_sum, tij_squares, valid_samples)

    total_squares = _seq_sum(
        np_mod.asarray([scalars[name] for name in _SCALARS[:7]], dtype=np_mod.float64) ** 2
    )
    scalars["DELTA_TOTAL"] = math.sqrt(total_squares)
    scalars["DELTA_SYS"] = math.sqrt(
        scalars["DELTA_IJ"] ** 2 + scalars["DELTA_TIJ"] ** 2
    )
    scalars["GLOBAL_MEAN"] = global_mean
    scalars["VALID_PIXEL_COUNT"] = float(valid_count)
    scalars["VALID_SAMPLE_COUNT"] = float(valid_samples)
    scalars["FRAME_COUNT"] = float(total_frames)
    scalars["ROWS"] = float(rows)
    scalars["COLS"] = float(cols)
    if not all(math.isfinite(value) for value in scalars.values()):
        raise DriftMetricsError("3-D 噪声结果出现非有限值")

    result: dict[str, Any] = {
        "status": 0,
        "compute_mode": "NUC" if mode == 1 else "ORG",
        "scalars": dict(scalars),
        **scalars,
        # ORG 数据四项：时域 σ_t / σ_tv / σ_th / σ_tvh（T, TI, TJ, TIJ）。
        "org_components": {
            "sigma_t_dn": scalars["DELTA_T"],
            "sigma_tv_dn": scalars["DELTA_TI"],
            "sigma_th_dn": scalars["DELTA_TJ"],
            "sigma_tvh_dn": scalars["DELTA_TIJ"],
            "total_dn": scalars["DELTA_TOTAL"],
        },
        # NUC 数据三项：空域 σ_vh / σ_v / σ_h（IJ, I, J）。
        "nuc_components": {
            "sigma_vh_dn": scalars["DELTA_IJ"],
            "sigma_v_dn": scalars["DELTA_I"],
            "sigma_h_dn": scalars["DELTA_J"],
        },
    }
    if include_histograms:
        result["histograms"] = {
            "T": _build_histogram(np_mod, frame_mean, bins),
            "I": _build_histogram(np_mod, row_mean, bins),
            "J": _build_histogram(np_mod, col_mean, bins),
            "TIJ": _stream_tij_histogram(
                np_mod, bins, tij_all, tij_min, tij_max,
                residual_frame if tij_all is None else None, total_frames, frame_at,
            ),
        }
    if include_maps:
        maps: dict[str, Any] = {"map_ij": map_ij, "map_ti": map_ti, "map_tj": map_tj}
        if tij_all is not None:
            maps["residual_tij"] = tij_all
        else:
            result["note"] = "批次样本数超过 1M，residual_tij 未整体保留（内存安全）"
        result["maps"] = maps
    if nuc_frames is not None:
        result["nuc_frames"] = nuc_frames
    return result


def _stream_tij_histogram(
    np_mod: Any,
    bins: int,
    tij_all: Any,
    minimum: float,
    maximum: float,
    residual_frame: Any,
    total_frames: int,
    frame_at: Any,
) -> tuple[list[float], list[float], list[float]]:
    """TIJ histogram, streaming residuals when the batch is too large to keep."""

    width = (maximum - minimum) / float(bins) if maximum > minimum else 1.0
    counts = [0.0] * bins
    if tij_all is not None:
        for value in tij_all.tolist():
            index = 0
            if maximum > minimum:
                index = int((value - minimum) / width)
                index = 0 if index < 0 else (bins - 1 if index >= bins else index)
            counts[index] += 1.0
    else:
        for index in range(total_frames):
            residual = residual_frame(index, frame_at(index))
            if maximum > minimum:
                indexes = ((residual - minimum) / width).astype(np_mod.int64)
                np_mod.clip(indexes, 0, bins - 1, out=indexes)
                counts = (np_mod.asarray(counts) + np_mod.bincount(indexes, minlength=bins)).tolist()
            else:
                counts[0] += float(residual.size)
    x = [minimum + (float(index) + 0.5) * width for index in range(bins)]
    return counts, x, [minimum, maximum, width]


def save_noise3d_artifacts(path: str | Path, result: Mapping[str, Any]) -> str:
    """Persist the matrices of a ``compute_noise3d_dn(include_maps=True)`` result."""

    maps = result.get("maps")
    if not isinstance(maps, Mapping):
        raise DriftMetricsError("结果不含 maps；请用 include_maps=True 重新计算")
    payload = dict(maps)
    if "nuc_frames" in result:
        payload["nuc_frames"] = result["nuc_frames"]
    return save_artifacts(path, **payload)


# --------------------------------------------------------------------------- Vn / Bn

@dataclass(eq=False)
class VnBnResult:
    """Independent temporal noise ``Vn`` and bias ``Bn`` of one captured batch.

    ``vn_map`` / ``bn_map`` / ``valid_mask`` are matrices (external artifacts);
    :meth:`metrics` returns the lightweight medians used by the UI rows.
    """

    rows: int
    cols: int
    vn_map: Any = field(default=None, repr=False)
    bn_map: Any = field(default=None, repr=False)
    valid_mask: Any = field(default=None, repr=False)
    vn_dn: float | None = None
    bn_dn: float | None = None
    vn_mean_dn: float | None = None
    bn_mean_dn: float | None = None
    valid_count: int = 0
    frame_count: int = 0
    nuc_applied: bool = False

    def metrics(self) -> dict[str, Any]:
        pixels = float(max(1, self.rows * self.cols))
        return {
            "vn_dn": self.vn_dn,
            "bn_dn": self.bn_dn,
            "vn_mean_dn": self.vn_mean_dn,
            "bn_mean_dn": self.bn_mean_dn,
            "valid_count": self.valid_count,
            "valid_ratio": self.valid_count / pixels,
            "frame_count": self.frame_count,
            "nuc_applied": self.nuc_applied,
        }

    def save_artifacts(self, path: str | Path) -> str:
        return save_artifacts(
            path, vn_map=self.vn_map, bn_map=self.bn_map, valid_mask=self.valid_mask
        )


def estimate_vn_bn(
    frames: Any,
    rows: Any = None,
    cols: Any = None,
    *,
    valid_mask: Any = None,
    k_map: Any = None,
    b_map: Any = None,
    b_avg: float = 0.0,
    nuc: bool = False,
) -> VnBnResult:
    """Independent ``Vn`` (per-pixel temporal sigma) and ``Bn`` (per-pixel bias).

    ``mask != 0`` means **valid** here.  ``Vn`` is the sample sigma across frames
    (``ddof=1``, ``0`` for a single frame) in DN; ``Bn`` is the per-pixel mean of
    the (optionally NUC-corrected) frames.  The reported scalars are the medians
    over valid pixels, matching the ``bn_dn`` / ``rms_dn`` UI contract; the full
    maps are external artifacts only.

    Frames are accumulated one at a time (sum / sum of squares per pixel), so the
    batch is never expanded into a full float64 stack.
    """

    np_mod = _req()
    if rows is None:
        probe = np_mod.asarray(frames)
        if probe.ndim == 3:
            _, rows, cols = probe.shape
    rows, cols = _check_geometry(rows, cols)
    raw = _frame_stack(frames, rows, cols)
    frame_count = int(raw.shape[0])
    if frame_count < 1:
        raise DriftMetricsError("至少需要一帧才能估算 Vn/Bn")

    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)
    valid_count = int(np_mod.count_nonzero(valid))
    if valid_count == 0:
        raise DriftMetricsError("没有任何有效像元，无法估算 Vn/Bn")

    k_full = b_full = None
    nuc_applied = bool(nuc)
    if nuc_applied:
        if k_map is None or b_map is None:
            raise DriftMetricsError("nuc=True 需要 kMap 与 bMap")
        k_full = _fit_shape(k_map, rows, cols, "kMap")
        b_full = _fit_shape(b_map, rows, cols, "bMap")
    filler = _as_float(b_avg, "b_avg")

    sums = np_mod.zeros((rows, cols), dtype=np_mod.float64)
    squares = np_mod.zeros((rows, cols), dtype=np_mod.float64)
    for index in range(frame_count):
        frame = np_mod.array(raw[index], dtype=np_mod.float64, copy=True)
        if not np_mod.all(np_mod.isfinite(frame)):
            raise DriftMetricsError(f"第 {index + 1} 帧含有 NaN/Inf（无效输入）")
        if nuc_applied:
            frame = k_full * (frame - b_full) + filler
            if not np_mod.all(np_mod.isfinite(frame)):
                raise DriftMetricsError(f"第 {index + 1} 帧 NUC 结果非有限")
        sample = frame[valid]
        sums[valid] += sample
        squares[valid] += sample * sample

    mean = sums / float(frame_count)
    if frame_count >= 2:
        numerator = squares - (sums * sums) / float(frame_count)
        numerator = np_mod.where(numerator < 0.0, 0.0, numerator)
        vn_map = np_mod.sqrt(numerator / float(frame_count - 1))
        vn_map[~valid] = 0.0
    else:
        vn_map = np_mod.zeros((rows, cols), dtype=np_mod.float64)
    bn_map = np_mod.where(valid, mean, 0.0)
    if not (np_mod.all(np_mod.isfinite(vn_map)) and np_mod.all(np_mod.isfinite(bn_map))):
        raise DriftMetricsError("Vn/Bn 图出现非有限值（输入无效）")

    vn_dn = _median(vn_map[valid])
    bn_dn = _median(bn_map[valid])
    vn_mean = _seq_sum(vn_map[valid]) / float(valid_count)
    bn_mean = _seq_sum(bn_map[valid]) / float(valid_count)
    return VnBnResult(
        rows=rows,
        cols=cols,
        vn_map=vn_map,
        bn_map=bn_map,
        valid_mask=valid.astype(np_mod.uint8),
        vn_dn=vn_dn,
        bn_dn=bn_dn,
        vn_mean_dn=vn_mean,
        bn_mean_dn=bn_mean,
        valid_count=valid_count,
        frame_count=frame_count,
        nuc_applied=nuc_applied,
    )


def verify_bn(
    calibration_bn_dn: Any,
    measured_bn_dn: Any,
    *,
    rel_tolerance: Any = 0.15,
    abs_tolerance_dn: Any = 0.75,
) -> dict[str, Any]:
    """Independent Bn verification residual (never a silent pass).

    ``residual_dn = measured - calibrated`` and
    ``tolerance_dn = max(abs_tolerance_dn, rel_tolerance*|calibrated|)``.
    Missing/non-finite values give ``verdict="invalid"``; an over-tolerance
    residual gives ``verdict="fail"`` plus an explicit note.
    """

    rel = _as_float(rel_tolerance, "rel_tolerance")
    absolute = _as_float(abs_tolerance_dn, "abs_tolerance_dn")
    if rel < 0.0 or absolute < 0.0:
        raise DriftMetricsError("Bn 容差必须 >= 0")
    if calibration_bn_dn is None or measured_bn_dn is None:
        return {
            "calibration_bn_dn": calibration_bn_dn,
            "measured_bn_dn": measured_bn_dn,
            "residual_dn": None,
            "tolerance_dn": None,
            "verdict": "invalid",
            "passed": False,
            "note": "缺少独立 Bn 或标定 Bn，无法验证",
        }
    calibrated = _as_float(calibration_bn_dn, "calibration_bn_dn")
    measured = _as_float(measured_bn_dn, "measured_bn_dn")
    residual = measured - calibrated
    tolerance = max(absolute, rel * abs(calibrated))
    passed = abs(residual) <= tolerance + _EPS
    note = ""
    if not passed:
        note = (
            f"独立 Bn 残差 {residual:+.4f} DN 超出容差 {tolerance:.4f} DN"
            f"（实测 {measured:.4f} / 标定 {calibrated:.4f}）"
        )
    return {
        "calibration_bn_dn": calibrated,
        "measured_bn_dn": measured,
        "residual_dn": residual,
        "tolerance_dn": tolerance,
        "verdict": "pass" if passed else "fail",
        "passed": passed,
        "note": note,
    }


# --------------------------------------------------------------------------- NETD / blind

@dataclass(eq=False)
class NetdResult:
    """Fixed-reference NETD estimate (``GjbDataProcess::calculateBefore``)."""

    rows: int
    cols: int
    netd_map_mk: Any = field(default=None, repr=False)
    response_map_dn: Any = field(default=None, repr=False)
    snr_map: Any = field(default=None, repr=False)
    valid_mask: Any = field(default=None, repr=False)
    netd_mk: float | None = None
    response_mean_dn: float | None = None
    snr_mean: float | None = None
    delta_t_k: float = 0.0
    valid_count: int = 0

    def metrics(self) -> dict[str, Any]:
        pixels = float(max(1, self.rows * self.cols))
        return {
            "netd_mk": self.netd_mk,
            "response_mean_dn": self.response_mean_dn,
            "snr_mean": self.snr_mean,
            "delta_t_k": self.delta_t_k,
            "valid_count": self.valid_count,
            "valid_ratio": self.valid_count / pixels,
        }

    def save_artifacts(self, path: str | Path) -> str:
        return save_artifacts(
            path,
            netd_map_mk=self.netd_map_mk,
            response_map_dn=self.response_map_dn,
            snr_map=self.snr_map,
            valid_mask=self.valid_mask,
        )


def estimate_netd(
    high_mean: Any,
    low_mean: Any,
    vn: Any,
    rows: Any = None,
    cols: Any = None,
    *,
    delta_t_k: Any,
    valid_mask: Any = None,
) -> NetdResult:
    """NETD in mK from a fixed two-temperature reference and an independent Vn.

    ``response = |high - low|`` (DN), ``SNR = response / Vn`` and
    ``NETD[mK] = deltaT[K]*1000 / SNR``.  ``deltaT = 0.1 K`` (the ``100 mK``
    direction golden) therefore yields ``NETD = 100 / SNR`` mK.  Swapping
    high/low gives the same NETD because the response is an absolute difference.

    ``mask != 0`` means **valid**.  Non-finite / non-positive Vn raises.
    """

    np_mod = _req()
    if rows is None and np_mod.asarray(high_mean).ndim == 2:
        rows, cols = np_mod.asarray(high_mean).shape
    rows, cols = _check_geometry(rows, cols)
    high = _fit_shape(high_mean, rows, cols, "high_mean")
    low = _fit_shape(low_mean, rows, cols, "low_mean")
    noise = _fit_shape(vn, rows, cols, "vn")
    delta = _as_float(delta_t_k, "delta_t_k")
    if delta <= 0.0:
        raise DriftMetricsError("delta_t_k 必须 > 0（温度差方向需明确）")
    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)
    if not np_mod.any(valid):
        raise DriftMetricsError("没有有效像元，无法估算 NETD")
    usable = valid & (noise > 0.0)
    if not np_mod.any(usable):
        raise DriftMetricsError("有效像元的 Vn 全为 0/负，无法估算 NETD")

    response = np_mod.abs(high - low)
    snr_map = np_mod.zeros((rows, cols), dtype=np_mod.float64)
    snr_map[usable] = response[usable] / noise[usable]
    if np_mod.any(snr_map[usable] <= 0.0):
        raise DriftMetricsError("SNR <= 0：固定参考响应为零或方向错误")
    netd_map = np_mod.full((rows, cols), np_mod.nan, dtype=np_mod.float64)
    netd_map[usable] = delta * 1000.0 / snr_map[usable]
    if not np_mod.all(np_mod.isfinite(netd_map[usable])):
        raise DriftMetricsError("NETD 图出现非有限值")

    usable_count = int(np_mod.count_nonzero(usable))
    return NetdResult(
        rows=rows,
        cols=cols,
        netd_mk=_seq_sum(netd_map[usable]) / float(usable_count),
        response_map_dn=response,
        snr_map=snr_map,
        valid_mask=usable.astype(np_mod.uint8),
        netd_map_mk=netd_map,
        response_mean_dn=_seq_sum(response[usable]) / float(usable_count),
        snr_mean=_seq_sum(snr_map[usable]) / float(usable_count),
        delta_t_k=delta,
        valid_count=usable_count,
    )


def find_blind_pixels(
    response: Any,
    vn: Any,
    netd_mk: Any,
    rows: Any = None,
    cols: Any = None,
    *,
    valid_mask: Any = None,
    response_lower_mul: Any = RESPONSE_LOW_20,
    response_upper_mul: Any = RESPONSE_HIGH_35,
    noise_upper_mul: Any = 2.0,
    netd_upper_mk: Any = None,
    cycle_upper: Any = 4,
    include_masks: bool = False,
) -> dict[str, Any]:
    """Iterative fixed-reference blind-pixel detection (GJB k1..k4 family).

    ``mask != 0`` means **valid**.  Each iteration re-estimates the masked means
    and removes pixels whose response is outside the ``low20/high35`` window, or
    whose Vn exceeds ``noise_upper_mul * mean(Vn)``, or whose NETD exceeds
    ``netd_upper_mk`` (when given).  Category masks accumulate independently
    (a pixel may be both response- and noise-blind), ``valid`` is the final
    intersection.  Stops when no new pixel is flagged or the new rate is below
    0.1 %, exactly like ``GjbDataProcess::processBadPixels``.

    Returns a lightweight dict (counts, rates and final masked means).  Pass
    ``include_masks=True`` to attach category masks for :func:`save_artifacts`.
    """

    np_mod = _req()
    if rows is None and np_mod.asarray(response).ndim == 2:
        rows, cols = np_mod.asarray(response).shape
    rows, cols = _check_geometry(rows, cols)
    response_map = _fit_shape(response, rows, cols, "response")
    noise_map = _fit_shape(vn, rows, cols, "vn")
    netd_map = _fit_shape(netd_mk, rows, cols, "netd_mk")
    low_mul = _as_float(response_lower_mul, "response_lower_mul")
    high_mul = _as_float(response_upper_mul, "response_upper_mul")
    noise_mul = _as_float(noise_upper_mul, "noise_upper_mul")
    cycles = _as_int(cycle_upper, "cycle_upper")
    if cycles < 1:
        raise DriftMetricsError("cycle_upper 必须 >= 1")
    netd_limit = None if netd_upper_mk is None else _as_float(netd_upper_mk, "netd_upper_mk")
    if netd_limit is not None and netd_limit <= 0.0:
        raise DriftMetricsError("netd_upper_mk 必须 > 0")

    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)
    response_bad = np_mod.zeros((rows, cols), dtype=bool)
    noise_bad = np_mod.zeros((rows, cols), dtype=bool)
    netd_bad = np_mod.zeros((rows, cols), dtype=bool)
    total_pixels = rows * cols
    iteration_count = 0
    for _ in range(cycles):
        iteration_count += 1
        count = int(np_mod.count_nonzero(valid))
        if count < 2:
            raise DriftMetricsError("去盲元后有效像元不足两个")
        response_mean = _seq_sum(response_map[valid]) / float(count)
        noise_mean = _seq_sum(noise_map[valid]) / float(count)
        if not response_mean > 0.0:
            raise DriftMetricsError("平均响应必须为正")
        response_pass = (response_map >= response_mean * low_mul) & (
            response_map <= response_mean * high_mul
        )
        noise_pass = noise_map <= noise_mean * noise_mul
        netd_pass = (
            np_mod.ones((rows, cols), dtype=bool)
            if netd_limit is None
            else (netd_map <= netd_limit)
        )
        response_bad |= valid & ~response_pass
        noise_bad |= valid & ~noise_pass
        netd_bad |= valid & ~netd_pass
        next_valid = valid & response_pass & noise_pass & netd_pass
        new_bad = int(np_mod.count_nonzero(valid & ~next_valid))
        valid = next_valid
        if new_bad == 0:
            break
        if new_bad / float(total_pixels) < 0.001:
            break

    valid_count = int(np_mod.count_nonzero(valid))
    result: dict[str, Any] = {
        "rows": rows,
        "cols": cols,
        "iteration_count": iteration_count,
        "response_bad_count": int(np_mod.count_nonzero(response_bad)),
        "noise_bad_count": int(np_mod.count_nonzero(noise_bad)),
        "netd_bad_count": int(np_mod.count_nonzero(netd_bad)),
        "total_bad_count": int(np_mod.count_nonzero(~valid)),
        "total_bad_rate": 100.0 * float(np_mod.count_nonzero(~valid)) / float(total_pixels),
        "valid_count": valid_count,
        "valid_ratio": float(valid_count) / float(total_pixels),
        "response_mean_dn": (
            _seq_sum(response_map[valid]) / float(valid_count) if valid_count else None
        ),
        "noise_mean_dn": (
            _seq_sum(noise_map[valid]) / float(valid_count) if valid_count else None
        ),
        "netd_mean_mk": (
            _seq_sum(netd_map[valid]) / float(valid_count) if valid_count else None
        ),
        "response_lower_mul": low_mul,
        "response_upper_mul": high_mul,
        "noise_upper_mul": noise_mul,
        "netd_upper_mk": netd_limit,
    }
    if include_masks:
        result["masks"] = {
            "response_bad_mask": response_bad.astype(np_mod.uint8),
            "noise_bad_mask": noise_bad.astype(np_mod.uint8),
            "netd_bad_mask": netd_bad.astype(np_mod.uint8),
            "valid_mask": valid.astype(np_mod.uint8),
        }
    return result



# --------------------------------------------------------------------------- saturation

def saturation_metrics(
    frames: Any,
    saturation_dn: Any,
    rows: Any = None,
    cols: Any = None,
    *,
    valid_mask: Any = None,
    guard_ratio: Any = DEFAULT_SATURATION_GUARD,
    max_saturated_ratio: Any = 0.01,
) -> dict[str, Any]:
    """Well-fill / saturation guard used by the 70 % defence line.

    Field contract (confirmed with the metrics group):

    * ``well_fill_ratio = mean_dn / saturation_dn`` over valid samples
      (all frames × valid pixels).
    * ``guard_ratio = 0.70`` means the safe region is
      ``mean_dn <= 0.70 * saturation_dn``; ``well_fill_gap`` is
      ``well_fill_ratio - guard_ratio`` (``> 0`` = over the line).
    * ``saturated_ratio`` is the fraction of valid samples ``>= saturation_dn``.
    * ``verdict`` is never silently ``pass``: over-fill or too many saturated
      samples give ``fail`` with an explicit Chinese note; missing/invalid
      inputs raise; a disabled guard (``0``) is reported as ``invalid`` when the
      configured saturation limit cannot be evaluated.

    ``mask != 0`` means **valid**.
    """

    np_mod = _req()
    if rows is None and np_mod.asarray(frames).ndim == 3:
        _, rows, cols = np_mod.asarray(frames).shape
    rows, cols = _check_geometry(rows, cols)
    raw = _frame_stack(frames, rows, cols)
    full = _as_float(saturation_dn, "saturation_dn")
    if full <= 0.0:
        raise DriftMetricsError("saturation_dn 必须 > 0")
    guard = _as_float(guard_ratio, "guard_ratio")
    max_saturated = _as_float(max_saturated_ratio, "max_saturated_ratio")
    if not 0.0 <= guard <= 1.0:
        raise DriftMetricsError("guard_ratio 必须在 0..1（0=关闭防线）")
    if not 0.0 <= max_saturated <= 1.0:
        raise DriftMetricsError("max_saturated_ratio 必须在 0..1")

    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)
    valid_count = int(np_mod.count_nonzero(valid))
    if valid_count == 0:
        raise DriftMetricsError("没有有效像元，无法计算饱和防线")

    total = 0.0
    sample_count = 0
    saturated_count = 0
    for index in range(int(raw.shape[0])):
        frame = _finite_frame(np_mod, raw, index)
        samples = frame[valid]
        total += _seq_sum(samples)
        sample_count += int(samples.size)
        saturated_count += int(np_mod.count_nonzero(samples >= full))
    mean_dn = total / float(sample_count)
    well_fill = mean_dn / full
    saturated_ratio = float(saturated_count) / float(sample_count)
    well_fill_gap = well_fill - guard if guard > 0.0 else None
    saturated_gap = saturated_ratio - max_saturated

    notes: list[str] = []
    verdict = "pass"
    if guard > 0.0 and well_fill > guard + _EPS:
        verdict = "fail"
        notes.append(
            f"阱填充率 {well_fill:.4f} 超过 {guard:.0%} 饱和防线"
            f"（mean {mean_dn:.2f} DN / 满阱 {full:.0f} DN）"
        )
    if saturated_ratio > max_saturated + _EPS:
        verdict = "fail"
        notes.append(
            f"饱和采样比 {saturated_ratio:.4f} 超过上限 {max_saturated:.4f}"
        )
    if guard <= 0.0:
        verdict = "invalid" if verdict == "pass" else verdict
        notes.append("saturation guard 已关闭（guard_ratio=0），无法判定 70% 防线")

    return {
        "mean_dn": mean_dn,
        "saturation_dn": full,
        "well_fill_ratio": well_fill,
        "guard_ratio": guard,
        "well_fill_limit_ratio": guard,
        "well_fill_gap": well_fill_gap,
        "saturated_ratio": saturated_ratio,
        "max_saturated_ratio": max_saturated,
        "saturated_gap": saturated_gap,
        "sample_count": sample_count,
        "valid_count": valid_count,
        "verdict": verdict,
        "note": "；".join(notes),
    }



# --------------------------------------------------------------------------- flicker

def _finite_frame(np_mod: Any, raw: Any, index: int) -> Any:
    frame = np_mod.array(raw[index], dtype=np_mod.float64, copy=True)
    if not np_mod.all(np_mod.isfinite(frame)):
        raise DriftMetricsError(f"第 {index + 1} 帧含有 NaN/Inf（无效输入）")
    return frame


def _flicker_spatial(
    np_mod: Any, raw: Any, valid: Any, multiplier: float, threshold: int
) -> dict[str, Any]:
    total_frames = int(raw.shape[0])
    means = np_mod.empty(total_frames, dtype=np_mod.float64)
    sigmas = np_mod.empty(total_frames, dtype=np_mod.float64)
    for index in range(total_frames):
        frame = _finite_frame(np_mod, raw, index)
        observed = valid & (frame != 0.0)
        count = int(np_mod.count_nonzero(observed))
        if count == 0:
            raise DriftMetricsError(f"第 {index + 1} 帧没有有效非零像元（无效帧/缺帧）")
        samples = frame[observed]
        mean = _seq_sum(samples) / float(count)
        means[index] = mean
        sigmas[index] = math.sqrt(max(0.0, _seq_sum((samples - mean) ** 2) / float(count)))
    counts = np_mod.zeros(raw.shape[1:], dtype=np_mod.int64)
    seen = np_mod.zeros(raw.shape[1:], dtype=bool)
    for index in range(total_frames):
        frame = _finite_frame(np_mod, raw, index)
        observed = valid & (frame != 0.0)
        seen |= observed
        counts += (
            observed & (np_mod.abs(frame - means[index]) > multiplier * sigmas[index])
        ).astype(np_mod.int64)
    flicker = seen & (counts > threshold)
    valid_count = int(np_mod.count_nonzero(seen))
    flicker_count = int(np_mod.count_nonzero(flicker))
    return {
        "valid_pixel_count": valid_count,
        "flicker_count": flicker_count,
        "flicker_ratio_percent": (
            100.0 * flicker_count / float(valid_count) if valid_count else 0.0
        ),
        "max_exceed_count": int(counts.max()) if counts.size else 0,
        "masks": {"exceed_count": counts, "flicker_mask": flicker.astype(np_mod.uint8)},
    }


def _flicker_temporal(
    np_mod: Any,
    raw: Any,
    valid: Any,
    multiplier: float,
    threshold: int,
    jump_limit_dn: float | None,
) -> dict[str, Any]:
    total_frames = int(raw.shape[0])
    if total_frames < 2:
        return {
            "valid_pixel_count": 0,
            "jump_count": 0,
            "jump_ratio_percent": 0.0,
            "jump_limit_dn": jump_limit_dn,
            "jump_source": "explicit" if jump_limit_dn is not None else "auto",
            "max_jump_count": 0,
            "masks": {
                "jump_count": np_mod.zeros(raw.shape[1:], dtype=np_mod.int64),
                "temporal_flicker_mask": np_mod.zeros(raw.shape[1:], dtype=np_mod.uint8),
            },
        }
    if jump_limit_dn is None:
        total = 0.0
        squares = 0.0
        sample_count = 0
        previous = _finite_frame(np_mod, raw, 0)
        for index in range(1, total_frames):
            current = _finite_frame(np_mod, raw, index)
            observed = valid & (current != 0.0) & (previous != 0.0)
            samples = (current - previous)[observed]
            total += _seq_sum(samples)
            squares += _seq_sum(samples * samples)
            sample_count += int(samples.size)
            previous = current
        if sample_count == 0:
            raise DriftMetricsError("没有可用于时间跳变估计的相邻有效样本")
        mean = total / float(sample_count)
        sigma = math.sqrt(max(0.0, squares / float(sample_count) - mean * mean))
        limit = multiplier * sigma
        source = "auto"
    else:
        limit = float(jump_limit_dn)
        source = "explicit"
    if not math.isfinite(limit) or limit < 0.0:
        raise DriftMetricsError("时间跳变限值必须为正有限值")
    if jump_limit_dn is not None and limit <= 0.0:
        raise DriftMetricsError("显式时间跳变限值必须 > 0")

    counts = np_mod.zeros(raw.shape[1:], dtype=np_mod.int64)
    seen = np_mod.zeros(raw.shape[1:], dtype=bool)
    previous = _finite_frame(np_mod, raw, 0)
    for index in range(1, total_frames):
        current = _finite_frame(np_mod, raw, index)
        observed = valid & (current != 0.0) & (previous != 0.0)
        seen |= observed
        if limit > 0.0:
            counts += (observed & (np_mod.abs(current - previous) > limit)).astype(np_mod.int64)
        previous = current
    mask = seen & (counts > threshold)
    valid_count = int(np_mod.count_nonzero(seen))
    jump_count = int(np_mod.count_nonzero(mask))
    return {
        "valid_pixel_count": valid_count,
        "jump_count": jump_count,
        "jump_ratio_percent": 100.0 * jump_count / float(valid_count) if valid_count else 0.0,
        "jump_limit_dn": limit,
        "jump_source": source,
        "max_jump_count": int(counts.max()) if counts.size else 0,
        "masks": {"jump_count": counts, "temporal_flicker_mask": mask.astype(np_mod.uint8)},
    }


def analyze_flicker(
    raw_frames: Any,
    corrected_frames: Any = None,
    rows: Any = None,
    cols: Any = None,
    *,
    valid_mask: Any = None,
    std_dev_multiplier: Any = 3.0,
    exceed_count_threshold: Any = 0,
    temporal_jump_dn: Any = None,
    sequence: Sequence[Any] | None = None,
    include_masks: bool = False,
) -> dict[str, Any]:
    """Flicker pixels before and after NUC: spatial exceedance + temporal jumps.

    ``mask != 0`` means **valid** (``FlickerPixelTest`` / GJB convention).  For
    each frame the spatial gate is ``|x - frame mean| > N * sigma`` with the
    population sigma over the observed (valid, non-zero) pixels; a pixel is a
    spatial flicker pixel when its exceed count is **strictly greater** than
    ``exceed_count_threshold``.  The temporal gate compares consecutive frames
    and flags ``count > threshold`` jumps above ``temporal_jump_dn`` (or
    ``N * sigma`` of the frame differences when no explicit DN limit is given).

    Pass ``corrected_frames`` (K/B corrected) to report the before/after pair;
    omit it to evaluate the raw frames only.  ``sequence`` is optional but, when
    supplied, a gap or out-of-order frame raises (missing frames are never
    silently averaged).

    Frames are read one at a time, so ``before`` and ``after`` never coexist as
    two full float64 stacks.  The returned dict is lightweight; masks are stored
    in an external artifact via :func:`save_flicker_masks` when
    ``include_masks=True``.
    """

    np_mod = _req()
    if rows is None:
        probe = np_mod.asarray(raw_frames)
        if probe.ndim == 3:
            _, rows, cols = probe.shape
    rows, cols = _check_geometry(rows, cols)
    raw = _frame_stack(raw_frames, rows, cols, "raw_frames")
    corrected = raw
    if corrected_frames is not None:
        corrected = _frame_stack(corrected_frames, rows, cols, "corrected_frames")
        if corrected.shape != raw.shape:
            raise DriftMetricsError(
                f"校正前后帧数/尺寸不一致：{corrected.shape} != {raw.shape}（缺帧）"
            )
    if sequence is not None:
        indexes = [_as_int(value, "sequence") for value in sequence]
        if len(indexes) != int(raw.shape[0]):
            raise DriftMetricsError(
                f"sequence 长度 {len(indexes)} != 帧数 {raw.shape[0]}（缺帧）"
            )
        for previous, current in zip(indexes, indexes[1:]):
            if current != previous + 1:
                raise DriftMetricsError(
                    f"帧序号不连续：{previous} -> {current}（缺帧，结果无效）"
                )

    multiplier = _as_float(std_dev_multiplier, "std_dev_multiplier")
    if multiplier <= 0.0:
        raise DriftMetricsError("std_dev_multiplier 必须 > 0")
    threshold = _as_int(exceed_count_threshold, "exceed_count_threshold")
    if threshold < 0 or threshold >= int(raw.shape[0]):
        raise DriftMetricsError("exceed_count_threshold 必须在 0..帧数-1（必须小于测试帧数）")
    jump_limit = (
        None if temporal_jump_dn is None else _as_float(temporal_jump_dn, "temporal_jump_dn")
    )

    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)
    pre_spatial = _flicker_spatial(np_mod, raw, valid, multiplier, threshold)
    post_spatial = (
        pre_spatial
        if corrected is raw
        else _flicker_spatial(np_mod, corrected, valid, multiplier, threshold)
    )
    pre_temporal = _flicker_temporal(np_mod, raw, valid, multiplier, threshold, jump_limit)
    post_temporal = (
        pre_temporal
        if corrected is raw
        else _flicker_temporal(np_mod, corrected, valid, multiplier, threshold, jump_limit)
    )

    result: dict[str, Any] = {
        "std_dev_multiplier": multiplier,
        "exceed_count_threshold": threshold,
        "temporal_jump_dn": post_temporal["jump_limit_dn"],
        "temporal_jump_source": post_temporal["jump_source"],
        "frame_count": int(raw.shape[0]),
        "corrected_supplied": corrected_frames is not None,
        "pre": {
            "spatial": {key: value for key, value in pre_spatial.items() if key != "masks"},
            "temporal": {key: value for key, value in pre_temporal.items() if key != "masks"},
        },
        "post": {
            "spatial": {key: value for key, value in post_spatial.items() if key != "masks"},
            "temporal": {key: value for key, value in post_temporal.items() if key != "masks"},
        },
        "note": "闪元掩膜为矩阵，已按外部工件（npz）保存，未写入 UI/CSV 行",
    }
    if include_masks:
        result["masks"] = {
            "pre_exceed_count": pre_spatial["masks"]["exceed_count"],
            "pre_flicker_mask": pre_spatial["masks"]["flicker_mask"],
            "post_exceed_count": post_spatial["masks"]["exceed_count"],
            "post_flicker_mask": post_spatial["masks"]["flicker_mask"],
            "pre_jump_count": pre_temporal["masks"]["jump_count"],
            "pre_temporal_mask": pre_temporal["masks"]["temporal_flicker_mask"],
            "post_jump_count": post_temporal["masks"]["jump_count"],
            "post_temporal_mask": post_temporal["masks"]["temporal_flicker_mask"],
        }
    return result


def save_flicker_masks(path: str | Path, result: Mapping[str, Any]) -> str:
    """Persist flicker / temporal-jump masks from ``analyze_flicker``."""

    masks = result.get("masks")
    if not isinstance(masks, Mapping):
        raise DriftMetricsError("结果不含 masks；请用 include_masks=True 重新计算")
    return save_artifacts(path, **dict(masks))


# --------------------------------------------------------------------------- drift series

def _series_pairs(rows: Iterable[Any]) -> list[tuple[float, float]]:
    pairs: list[tuple[float, float]] = []
    for row in rows:
        if isinstance(row, Mapping):
            elapsed = row.get("elapsed_s")
            value = row.get("mean_dn")
        else:
            try:
                elapsed, value = row[0], row[1]
            except (TypeError, IndexError) as exc:
                raise DriftMetricsError(f"无法解析采样行：{row!r}") from exc
        try:
            x = float(elapsed)
            y = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(x) and math.isfinite(y):
            pairs.append((x, y))
    return pairs


def linear_drift_dn_per_min(samples: Iterable[Any]) -> float | None:
    """Least-squares slope of slot means in DN/minute (UI ``drift_dn_per_min``)."""

    pairs = _series_pairs(samples)
    if len(pairs) < 2:
        return None
    mean_x = sum(x for x, _ in pairs) / len(pairs)
    mean_y = sum(y for _, y in pairs) / len(pairs)
    denominator = sum((x - mean_x) ** 2 for x, _ in pairs)
    if denominator <= 1e-12:
        return None
    slope_per_s = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / denominator
    return float(slope_per_s * 60.0)


def noise_1f_dn(samples: Iterable[Any]) -> float | None:
    """Sigma of the residuals after removing the linear trend (UI ``noise_1f``)."""

    pairs = _series_pairs(samples)
    if len(pairs) < 3:
        return None
    mean_x = sum(x for x, _ in pairs) / len(pairs)
    mean_y = sum(y for _, y in pairs) / len(pairs)
    denominator = sum((x - mean_x) ** 2 for x, _ in pairs)
    if denominator <= 1e-12:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / denominator
    residuals = [y - (mean_y + slope * (x - mean_x)) for x, y in pairs]
    return float(math.sqrt(sum(value * value for value in residuals) / len(residuals)))


def flicker_index(noise_1f: Any, bn_dn: Any) -> float | None:
    """UI ``flicker_index = noise_1f / bn_dn`` (``None`` when undefined)."""

    if noise_1f is None or bn_dn is None:
        return None
    noise = float(noise_1f)
    bias = float(bn_dn)
    if not (math.isfinite(noise) and math.isfinite(bias)):
        raise DriftMetricsError("flicker_index 输入必须为有限值")
    if bias <= 0.0:
        return None
    return float(noise / bias)


def slow_drift_flicker_ratio(noise_1f: Any, bn_dn: Any) -> float | None:
    """Explicit alias for the long-run ratio ``noise_1f / bn_dn`` (NOT GJB 1006 flicker)."""
    return flicker_index(noise_1f, bn_dn)


def evaluate_well_fill_scalar(
    mean_dn: Any,
    saturation_dn: Any,
    *,
    guard_ratio: Any = DEFAULT_SATURATION_GUARD,
    saturated_ratio: Any = None,
    max_saturated_ratio: Any = 0.01,
) -> dict[str, Any]:
    """Canonical scalar well-fill / 70 % guard calculation shared by service and reports."""
    mean_val = _as_float(mean_dn, "mean_dn")
    full = _as_float(saturation_dn, "saturation_dn")
    if full <= 0.0:
        raise DriftMetricsError("saturation_dn 必须 > 0")
    guard = _as_float(guard_ratio, "guard_ratio")
    max_sat = _as_float(max_saturated_ratio, "max_saturated_ratio")
    if not 0.0 <= guard <= 1.0:
        raise DriftMetricsError("guard_ratio 必须在 0..1（0=关闭防线）")
    if not 0.0 <= max_sat <= 1.0:
        raise DriftMetricsError("max_saturated_ratio 必须在 0..1")
    fill = mean_val / full
    gap = fill - guard if guard > 0.0 else None
    sat = None if saturated_ratio is None else _as_float(saturated_ratio, "saturated_ratio")
    notes: list[str] = []
    verdict = "pass"
    if guard > 0.0 and fill > guard + _EPS:
        verdict = "fail"
        notes.append(f"阱填充率 {fill:.4f} 超过 {guard:.0%} 饱和防线（mean {mean_val:.2f} DN / {full:.0f} DN）")
    if sat is not None and sat > max_sat + _EPS:
        verdict = "fail"
        notes.append(f"饱和采样比 {sat:.4f} 超过上限 {max_sat:.4f}")
    if guard <= 0.0 and verdict == "pass":
        verdict = "invalid"
        notes.append("saturation guard 已关闭（guard_ratio=0），无法判定 70% 防线")
    return {
        "well_fill_ratio": fill,
        "saturation_gap": gap,
        "well_fill_gap": gap,
        "saturation_guard_ratio": guard,
        "saturated_ratio": sat,
        "verdict": verdict,
        "note": "；".join(notes),
    }


def build_dual_temp_blind_mask(
    dead_mask: Any,
    vn_low: Any,
    vn_high: Any,
    *,
    threshold_factor: Any = 2.0,
    rows: Any = None,
    cols: Any = None,
) -> dict[str, Any]:
    """Compare single-temp (``M_old``) vs dual-temp (``M_dual``) blind-pixel masks.

    Input convention: ``dead_mask != 0`` marks **dead/blind** pixels (same as DLL output).
    Returned ``valid_mask`` uses ``True`` = **valid** (``~dual_blind_mask``).

    * ``M_old  = dead | (vn_low  > factor * mean(vn_low[~dead]))``
    * ``M_dual = M_old | (vn_high > factor * mean(vn_high[~dead]))``
    """
    np_mod = _req()
    low_arr = np_mod.asarray(vn_low, dtype=np_mod.float64)
    if rows is None and low_arr.ndim == 2:
        rows, cols = low_arr.shape
    rows, cols = _check_geometry(rows, cols)
    low = _fit_shape(vn_low, rows, cols, "vn_low")
    high = _fit_shape(vn_high, rows, cols, "vn_high")
    factor = _as_float(threshold_factor, "threshold_factor")
    if factor <= 0.0:
        raise DriftMetricsError("threshold_factor 必须 > 0")
    if dead_mask is None:
        dead = np_mod.zeros((rows, cols), dtype=bool)
    else:
        dead = ~_valid_mask(dead_mask, rows, cols, nonzero_is_valid=False)
    alive = ~dead
    if int(np_mod.count_nonzero(alive)) == 0:
        raise DriftMetricsError("没有非死像元，无法计算双温过噪阈值")
    low_mean = float(np_mod.mean(low[alive]))
    high_mean = float(np_mod.mean(high[alive]))
    low_thr = factor * low_mean
    high_thr = factor * high_mean
    over_low = alive & (low > low_thr)
    over_high = alive & (high > high_thr)
    old_blind = dead | over_low
    dual_blind = old_blind | over_high
    extra_high_only = over_high & ~old_blind
    return {
        "rows": rows,
        "cols": cols,
        "total_pixels": rows * cols,
        "threshold_factor": factor,
        "vn_low_mean": low_mean,
        "vn_low_threshold": low_thr,
        "vn_high_mean": high_mean,
        "vn_high_threshold": high_thr,
        "dead_count": int(np_mod.count_nonzero(dead)),
        "vn_low_over_count": int(np_mod.count_nonzero(over_low)),
        "vn_high_over_count": int(np_mod.count_nonzero(over_high)),
        "extra_vn_high_only_count": int(np_mod.count_nonzero(extra_high_only)),
        "old_blind_count": int(np_mod.count_nonzero(old_blind)),
        "dual_blind_count": int(np_mod.count_nonzero(dual_blind)),
        "old_blind_mask": old_blind,
        "dual_blind_mask": dual_blind,
        "valid_mask": ~dual_blind,
    }


def compute_nearstate_flicker_report(
    frames: Any,
    *,
    b_mode: str = "indep_b",
    b_frames: int = 100,
    eval_frames: Any = None,
    external_b: Any = None,
    blind_mask: Any = None,
    dn_thresholds: Sequence[float] = (50.0, 70.0, 100.0),
    mad_factors: Sequence[float] = (4.0, 5.0),
    min_exceed_counts: Sequence[int] = (5, 10, 15, 20),
    rows: Any = None,
    cols: Any = None,
    allow_partial_frames: bool = False,
    vn_low: Any = None,
    vn_high: Any = None,
    dead_mask: Any = None,
    threshold_factor: Any = 2.0,
    stripe_mask: Any = None,
    reference_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Decouple pure temporal flicker (**Bill A**) from FPN B-drift (**Bill B**).

    ``b_mode``:
    * ``"indep_b"`` — use first ``b_frames`` mean as independent B.  By default
      the standard recipe contract requires the full ``b_frames`` prefix and at
      least 2 evaluation frames (and an exact ``b_frames + eval_frames`` total
      when ``eval_frames`` is supplied); the prefix is never silently shortened.
      Exploration must opt in with ``allow_partial_frames=True`` and the observed
      split is recorded in ``split_record`` / ``frame_contract`` / ``warnings``.
    * ``"split_b"`` — use first half mean as B, evaluate second half;
    * ``"self_b"`` — subtract full-stack mean (emits a warning: can cancel 90%+ of slow RTS);
    * ``"external_b"`` — subtract caller-supplied ``external_b`` (e.g. ``prev_B`` or ``B30``).

    Mask convention: ``blind_mask != 0`` marks **blind** pixels excluded from ``net_*`` counts
    while ``raw_*`` counts cover the full array (GJB 1006 dual-scope reporting).  Fixed
    residual is reported separately and is never automatically subtracted into the blind
    mask.  ``stripe_mask != 0`` marks stripe pixels excluded only in the comparison view.
    """
    np_mod = _req()
    raw_arr = np_mod.asarray(frames)
    if rows is None and raw_arr.ndim == 3:
        _, rows, cols = raw_arr.shape
    rows, cols = _check_geometry(rows, cols)
    stack = _frame_stack(frames, rows, cols)
    n_frames = int(stack.shape[0])
    mode = str(b_mode or "indep_b").strip().lower()
    if mode not in ("indep_b", "self_b", "split_b", "external_b"):
        raise DriftMetricsError(f"不支持的 b_mode: {b_mode!r}")

    warnings: list[str] = []
    requested_b = _as_int(b_frames, "b_frames") if mode == "indep_b" else None
    expected_eval = None if eval_frames is None else _as_int(eval_frames, "eval_frames")
    if expected_eval is not None and expected_eval < 1:
        raise DriftMetricsError("eval_frames 必须 >= 1")
    expected_total = (
        int(requested_b) + int(expected_eval)
        if mode == "indep_b" and requested_b is not None and expected_eval is not None
        else None
    )
    split_at = 0
    if mode == "indep_b":
        if requested_b < 1:
            raise DriftMetricsError("b_frames 必须 >= 1")
        if n_frames < 4:
            raise DriftMetricsError("indep_b 模式至少需要 4 帧（前段求 B，后段评估）")
        if allow_partial_frames:
            split_at = min(requested_b, n_frames - 2)
        else:
            if expected_total is not None and n_frames != expected_total:
                raise DriftMetricsError(
                    f"indep_b 标准配方要求精确 {expected_total} 帧（{requested_b}+{expected_eval}），"
                    f"收到 {n_frames}；禁止缩短前段（探索模式请显式开启 allow_partial_frames）"
                )
            if n_frames < requested_b + 2:
                raise DriftMetricsError(
                    f"indep_b 需要完整前段 {requested_b} 帧和至少 2 帧评价，总帧数 {n_frames} 不足；"
                    "禁止缩短前段（探索模式请显式开启 allow_partial_frames）"
                )
            split_at = requested_b
        if split_at != requested_b:
            warnings.append(
                f"探索模式：总帧数 {n_frames} 不足以截取 {requested_b} 帧独立 B，已显式按 "
                f"{split_at}+{n_frames - split_at} 帧切分"
            )
        elif allow_partial_frames and expected_total is not None and n_frames != expected_total:
            warnings.append(
                f"探索模式：标准要求 {expected_total} 帧，实际 {n_frames}，已显式按 "
                f"{split_at}+{n_frames - split_at} 帧切分"
            )
        b_map = np_mod.mean(stack[:split_at], axis=0)
        eval_stack = stack[split_at:]
    elif mode == "self_b":
        if n_frames < 2:
            raise DriftMetricsError("self_b 模式至少需要 2 帧")
        warnings.append("self_b 会把秒级慢 RTS 自对消（实测漏检率可达 90%），推荐使用 indep_b 或 split_b")
        b_map = np_mod.mean(stack, axis=0)
        eval_stack = stack
        split_at = 0
    elif mode == "split_b":
        if n_frames < 4:
            raise DriftMetricsError("split_b 模式至少需要 4 帧（前半求 B，后半评估）")
        half = n_frames // 2
        b_map = np_mod.mean(stack[:half], axis=0)
        eval_stack = stack[half:]
        split_at = half
    else:
        if external_b is None:
            raise DriftMetricsError("external_b 模式必须提供 external_b 二维基准图")
        if n_frames < 2:
            raise DriftMetricsError("external_b 模式至少需要 2 帧")
        b_map = _fit_shape(external_b, rows, cols, "external_b")
        eval_stack = stack
        split_at = 0

    eval_count = int(eval_stack.shape[0])
    exact_contract = bool(expected_total is not None and n_frames == expected_total) if mode == "indep_b" else True
    frame_contract = {
        "b_mode": mode,
        "requested_b_frames": requested_b,
        "requested_eval_frames": expected_eval,
        "expected_total_frames": expected_total,
        "actual_total_frames": n_frames,
        "split_at": int(split_at),
        "eval_frames": eval_count,
        "allow_partial_frames": bool(allow_partial_frames),
        "exact": exact_contract,
    }
    truncated_b = int(requested_b - split_at) if mode == "indep_b" and requested_b is not None else 0
    split_record = {
        "b_mode": mode,
        "requested_b_frames": requested_b,
        "split_at": int(split_at),
        "b_frames": int(split_at),
        "eval_frames": eval_count,
        "truncated_b_frames": truncated_b,
        "truncated": bool(truncated_b > 0),
        "exact": exact_contract,
        "allow_partial_frames": bool(allow_partial_frames),
        "note": (
            "标准精确帧数"
            if exact_contract and not allow_partial_frames
            else f"显式记录切分 {split_at}+{eval_count}（总 {n_frames} 帧）"
        ),
    }

    valid = (
        np_mod.ones((rows, cols), dtype=bool)
        if blind_mask is None
        else _valid_mask(blind_mask, rows, cols, nonzero_is_valid=False)
    )
    valid_count = int(np_mod.count_nonzero(valid))
    if valid_count == 0:
        raise DriftMetricsError("没有有效像元，无法计算净闪元指标")

    eval_mean = np_mod.mean(eval_stack, axis=0)
    fixed_res = eval_mean - b_map
    fixed_abs = np_mod.abs(fixed_res)
    diff_b = eval_stack - b_map
    diff_b_abs = np_mod.abs(diff_b)
    centered = eval_stack - eval_mean
    pix_std = np_mod.std(eval_stack, axis=0, ddof=1)
    # Robust spatial MAD scale of the temporal residual distribution (valid pixels).
    med_std = float(np_mod.median(pix_std[valid]))
    mad_raw = float(np_mod.median(np_mod.abs(pix_std[valid] - med_std)))
    sigma_mad = 1.4826 * mad_raw if mad_raw > 0.0 else med_std
    # Effective temporal noise floor for N*MAD absolute exceedance.
    centered_valid = centered[:, valid]
    frame_med = float(np_mod.median(centered_valid))
    abs_mad = 1.4826 * float(np_mod.median(np_mod.abs(centered_valid - frame_med)))

    # Streaming per-threshold exceedance / jump statistics on the SAME eval frames.
    dn_values = [float(_as_float(thr, "dn_threshold")) for thr in dn_thresholds]
    min_counts = [int(_as_int(min_cnt, "min_exceed_count")) for min_cnt in min_exceed_counts]
    diag_thr = dn_values[0] if dn_values else 50.0

    def _temporal_threshold_stats(threshold: float, *, relative_to: str) -> dict[str, int]:
        counts = np_mod.zeros((rows, cols), dtype=np_mod.int64)
        exceed_events = 0
        jump_events = 0
        previous: Any = None
        for index in range(eval_count):
            current = np_mod.asarray(eval_stack[index], dtype=np_mod.float64)
            residual = current - b_map if relative_to == "b" else current - eval_mean
            exceeded = valid & (np_mod.abs(residual) > threshold)
            counts += exceeded.astype(np_mod.int64)
            exceed_events += int(np_mod.count_nonzero(exceeded))
            if previous is not None:
                jump_events += int(
                    np_mod.count_nonzero(valid & (np_mod.abs(current - previous) > threshold))
                )
            previous = current
        return {
            "exceed_frame_count": int(exceed_events),
            "max_exceed_frames_per_pixel": int(counts[valid].max()) if valid_count else 0,
            "pixels_exceeding": int(np_mod.count_nonzero(counts > 0)),
            "pixel_count_gt_min": int(
                np_mod.count_nonzero(counts > (min_counts[0] if min_counts else 0))
            ),
            "jump_count": int(jump_events),
        }

    comparison_columns: list[dict[str, Any]] = []
    fixed_summary: dict[str, dict[str, int]] = {}
    dn_matrix: dict[str, dict[str, dict[str, int]]] = {}
    for thr_val in dn_values:
        key = f"{thr_val:g}dn"
        fixed_summary[key] = {
            "raw_count": int(np_mod.count_nonzero(fixed_abs > thr_val)),
            "net_count": int(np_mod.count_nonzero((fixed_abs > thr_val) & valid)),
        }
        exceed_counts = np_mod.sum(diff_b_abs > thr_val, axis=0)
        entry: dict[str, dict[str, int]] = {}
        for c in min_counts:
            entry[f"gt_{c}"] = {
                "raw_count": int(np_mod.count_nonzero(exceed_counts > c)),
                "net_count": int(np_mod.count_nonzero((exceed_counts > c) & valid)),
            }
        dn_matrix[key] = entry
        stats = _temporal_threshold_stats(thr_val, relative_to="b")
        comparison_columns.append(
            {
                "kind": "fixed_dn",
                "scope": "valid",
                "threshold": thr_val,
                "unit": "DN",
                "comparator": ">",
                "exceed_pixels": fixed_summary[key]["net_count"],
                "raw_exceed_pixels": fixed_summary[key]["raw_count"],
                **stats,
                "denominator_pixels": valid_count,
                "denominator_frames": eval_count,
            }
        )

    # Post-blind sigma over valid pixels, applied to both full-array raw and net counts.
    full_array_sigma = (
        float(np_mod.std(fixed_res[valid], ddof=1)) if valid_count > 1 else 0.0
    )
    if full_array_sigma > 0.0:
        sigma_stats = _temporal_threshold_stats(full_array_sigma, relative_to="b")
        comparison_columns.append(
            {
                "kind": "full_array_sigma",
                "scope": "full_array",
                "threshold": full_array_sigma,
                "threshold_sigma_dn": full_array_sigma,
                "unit": "DN",
                "comparator": ">",
                "exceed_pixels": int(
                    np_mod.count_nonzero((fixed_abs > full_array_sigma) & valid)
                ),
                "raw_exceed_pixels": int(np_mod.count_nonzero(fixed_abs > full_array_sigma)),
                **sigma_stats,
                "denominator_pixels": valid_count,
                "denominator_frames": eval_count,
            }
        )

    mad_matrix: dict[str, dict[str, Any]] = {}
    for factor in mad_factors:
        fac = _as_float(factor, "mad_factor")
        thr_dn = fac * abs_mad
        key = f"{fac:g}mad"
        exceed_counts = (
            np_mod.sum(np_mod.abs(centered) > thr_dn, axis=0)
            if thr_dn > 0
            else np_mod.zeros((rows, cols), dtype=np_mod.int64)
        )
        counts_map: dict[str, dict[str, int]] = {}
        for c in min_counts:
            counts_map[f"gt_{c}"] = {
                "raw_count": int(np_mod.count_nonzero(exceed_counts > c)),
                "net_count": int(np_mod.count_nonzero((exceed_counts > c) & valid)),
            }
        mad_matrix[key] = {"threshold_dn": thr_dn, "counts": counts_map}
        mad_stats = _temporal_threshold_stats(thr_dn, relative_to="mean") if thr_dn > 0 else {
            "exceed_frame_count": 0,
            "max_exceed_frames_per_pixel": 0,
            "pixels_exceeding": 0,
            "pixel_count_gt_min": 0,
            "jump_count": 0,
        }
        comparison_columns.append(
            {
                "kind": "mad",
                "scope": "valid",
                "threshold": thr_dn,
                "mad_factor": fac,
                "unit": "DN",
                "comparator": ">",
                "exceed_pixels": int(np_mod.count_nonzero((exceed_counts > 0) & valid)),
                "raw_exceed_pixels": int(np_mod.count_nonzero(exceed_counts > 0)),
                **mad_stats,
                "denominator_pixels": valid_count,
                "denominator_frames": eval_count,
            }
        )

    # Bill A vs Bill B separation summaries (pure high-noise pixels vs B-drift fixed residuals).
    high_noise_thr = 2.0 * med_std if med_std > 0.0 else 0.0
    high_noise_mask = valid & (pix_std > high_noise_thr) if high_noise_thr > 0.0 else np_mod.zeros((rows, cols), dtype=bool)
    high_noise_net = int(np_mod.count_nonzero(high_noise_mask))

    # Temporal range / consecutive jumps for fixed-offset vs slow-jump diagnostics.
    t_min = np_mod.full((rows, cols), np_mod.inf, dtype=np_mod.float64)
    t_max = np_mod.full((rows, cols), -np_mod.inf, dtype=np_mod.float64)
    jump_mask = np_mod.zeros((rows, cols), dtype=bool)
    previous: Any = None
    for index in range(eval_count):
        current = np_mod.asarray(eval_stack[index], dtype=np_mod.float64)
        t_min = np_mod.minimum(t_min, current)
        t_max = np_mod.maximum(t_max, current)
        if previous is not None and diag_thr > 0.0:
            jump_mask |= (np_mod.abs(current - previous) > diag_thr)
        previous = current
    temporal_range = t_max - t_min
    fixed_offset_mask = valid & (fixed_abs > diag_thr)
    slow_jump_mask = valid & (temporal_range > diag_thr)
    temporal_anomaly_mask = valid & (high_noise_mask | (temporal_range > diag_thr) | jump_mask)
    fixed_residual_mask = valid & (fixed_abs > diag_thr)
    intersection_mask = temporal_anomaly_mask & fixed_residual_mask
    same_eval_comparison = {
        "rule": "同一评估帧分别计算时域异常与固定残差及交集",
        "fixed_residual_pixels": int(np_mod.count_nonzero(fixed_residual_mask)),
        "temporal_anomaly_pixels": int(np_mod.count_nonzero(temporal_anomaly_mask)),
        "intersection_pixels": int(np_mod.count_nonzero(intersection_mask)),
        "union_pixels": int(np_mod.count_nonzero(temporal_anomaly_mask | fixed_residual_mask)),
        "threshold_dn": float(diag_thr),
        "comparator": ">",
        "denominator_pixels": valid_count,
        "denominator_frames": eval_count,
        "columns": comparison_columns,
    }

    # Stripe noise: keep raw result and show an exclusion comparison, never flip to blind.
    if stripe_mask is not None:
        provided = np_mod.asarray(stripe_mask)
        stripe_pixels = _valid_mask(provided, rows, cols, nonzero_is_valid=True)
        stripe_rows: list[int] = []
        stripe_cols: list[int] = []
        row_spread = col_spread = 0.0
        detected = bool(np_mod.any(stripe_pixels))
    else:
        stripe_pixels = np_mod.zeros((rows, cols), dtype=bool)
        row_means = []
        for r in range(rows):
            if bool(valid[r].any()):
                row_means.append(float(np_mod.mean(fixed_res[r, valid[r]])))
        col_means = []
        for c in range(cols):
            if bool(valid[:, c].any()):
                col_means.append(float(np_mod.mean(fixed_res[valid[:, c], c])))
        row_spread = (
            float(np_mod.std(np_mod.asarray(row_means), ddof=1))
            if len(row_means) > 1 else 0.0
        )
        col_spread = (
            float(np_mod.std(np_mod.asarray(col_means), ddof=1))
            if len(col_means) > 1 else 0.0
        )
        stripe_rows = []
        stripe_cols = []
        for r in range(rows):
            if bool(valid[r].any()):
                row_val = float(np_mod.mean(fixed_res[r, valid[r]]))
                row_base = float(np_mod.median(row_means)) if row_means else 0.0
                if abs(row_val - row_base) > diag_thr:
                    stripe_rows.append(r)
        for c in range(cols):
            if bool(valid[:, c].any()):
                col_val = float(np_mod.mean(fixed_res[valid[:, c], c]))
                col_base = float(np_mod.median(col_means)) if col_means else 0.0
                if abs(col_val - col_base) > diag_thr:
                    stripe_cols.append(c)
        for r in stripe_rows:
            stripe_pixels[r, :] = True
        for c in stripe_cols:
            stripe_pixels[:, c] = True
        stripe_strength = max(row_spread, col_spread)
        detected = bool(
            stripe_strength > max(2.0 * abs_mad, diag_thr) and bool(stripe_pixels.any())
        )
        if not detected:
            stripe_rows = []
            stripe_cols = []
            stripe_pixels[:] = False
    excluded_valid = valid & ~stripe_pixels
    excluded_count = int(np_mod.count_nonzero(excluded_valid))
    stripe_analysis = {
        "detected": bool(detected),
        "retained_as_noise": True,
        "excluded_from_blind": False,
        "stripe_row_count": int(len(stripe_rows)),
        "stripe_col_count": int(len(stripe_cols)),
        "stripe_pixels": int(np_mod.count_nonzero(stripe_pixels & valid)),
        "stripe_strength_dn": float(max(row_spread, col_spread)),
        "raw": {
            "fixed_exceed_pixels": int(np_mod.count_nonzero((fixed_abs > diag_thr) & valid)),
            "denominator_pixels": valid_count,
        },
        "excluded": {
            "fixed_exceed_pixels": int(
                np_mod.count_nonzero((fixed_abs > diag_thr) & excluded_valid)
            ),
            "denominator_pixels": excluded_count,
        },
        "mask_unchanged": True,
        "note": "斜纹按噪声保留原始结果并给出排除对照；禁止自动并入盲元掩膜",
    }

    spatial_decomp = decompose_spatial_fpn_residual(fixed_res, valid_mask=valid)

    dual_temp_summary: dict[str, Any] | None = None
    dual_cross_check: dict[str, Any] | None = None
    if vn_low is not None or vn_high is not None:
        if vn_low is None or vn_high is None:
            raise DriftMetricsError("双温盲元交叉对照需要同时提供 vn_low 与 vn_high")
        dual = build_dual_temp_blind_mask(
            dead_mask,
            vn_low,
            vn_high,
            threshold_factor=threshold_factor,
            rows=rows,
            cols=cols,
        )
        dual_temp_summary = {
            key: value
            for key, value in dual.items()
            if not key.endswith("_mask")
        }
        single_valid = ~dual["old_blind_mask"]
        dual_valid = dual["valid_mask"]
        single_valid_count = int(np_mod.count_nonzero(single_valid))
        dual_valid_count = int(np_mod.count_nonzero(dual_valid))
        dual_cross_check = {
            "threshold_factor": float(dual["threshold_factor"]),
            "vn_low_threshold_dn": float(dual["vn_low_threshold"]),
            "vn_high_threshold_dn": float(dual["vn_high_threshold"]),
            "single_valid_pixels": single_valid_count,
            "dual_valid_pixels": dual_valid_count,
            "extra_blind_pixels": int(dual["dual_blind_count"] - dual["old_blind_count"]),
            "fixed_exceed_single": int(
                np_mod.count_nonzero(fixed_residual_mask & single_valid)
            ),
            "fixed_exceed_dual": int(
                np_mod.count_nonzero(fixed_residual_mask & dual_valid)
            ),
            "temporal_anomaly_single": int(
                np_mod.count_nonzero(temporal_anomaly_mask & single_valid)
            ),
            "temporal_anomaly_dual": int(
                np_mod.count_nonzero(temporal_anomaly_mask & dual_valid)
            ),
            "denominator_pixels_single": single_valid_count,
            "denominator_pixels_dual": dual_valid_count,
            "note": "单温/双温掩膜与过噪系数交叉对照，仅作诊断分栏",
        }

    diagnostics = {
        "fixed_offset": {
            "triggered": bool(fixed_offset_mask.any()),
            "pixel_count": int(np_mod.count_nonzero(fixed_offset_mask)),
            "threshold_dn": float(diag_thr),
            "comparator": ">",
            "denominator_pixels": valid_count,
            "note": "固定残差超阈（时域范围另栏判定）",
        },
        "slow_jump": {
            "triggered": bool(slow_jump_mask.any()),
            "pixel_count": int(np_mod.count_nonzero(slow_jump_mask)),
            "threshold_dn": float(diag_thr),
            "comparator": ">",
            "denominator_pixels": valid_count,
            "denominator_frames": eval_count,
            "note": "评估帧时域范围/跳变超阈",
        },
        "blind_pixels_from_fixed_residual": 0,
        "note": "固定残差仅作诊断，禁止自动扣作盲元",
    }

    return {
        "b_mode": mode,
        "total_frames": n_frames,
        "eval_frames": eval_count,
        "split_at": int(split_at),
        "frame_contract": frame_contract,
        "split_record": split_record,
        "total_pixels": rows * cols,
        "valid_pixels": valid_count,
        "blind_pixels": rows * cols - valid_count,
        "reference_meta": dict(reference_meta or {}),
        "bill_a_temporal": {
            "pix_std_median_dn": med_std,
            "pix_std_sigma_mad_dn": sigma_mad,
            "temporal_abs_mad_dn": abs_mad,
            "high_noise_gt_2x_median_net": high_noise_net,
            "mad_exceedance": mad_matrix,
        },
        "bill_b_fpn_drift": {
            "total_residual_rms_dn": spatial_decomp["total_residual_rms_dn"],
            "v_row_dn": spatial_decomp["v_row_dn"],
            "h_col_dn": spatial_decomp["h_col_dn"],
            "vh_highfreq_dn": spatial_decomp["vh_highfreq_dn"],
            "vh_residual_rms_dn": spatial_decomp["vh_highfreq_dn"],
            "vh_residual_max_abs_dn": float(np_mod.max(fixed_abs[valid])),
            "fixed_residual_counts": fixed_summary,
        },
        "combined_dn_exceedance": dn_matrix,
        "same_eval_comparison": same_eval_comparison,
        "diagnostics": diagnostics,
        "stripe_analysis": stripe_analysis,
        "dual_temp_mask_summary": dual_temp_summary,
        "dual_temp_cross_check": dual_cross_check,
        "warnings": warnings,
    }

def decompose_spatial_fpn_residual(
    residual_2d: Any,
    *,
    valid_mask: Any = None,
) -> dict[str, float]:
    """Decompose a 2D FPN residual map into ``v_row_dn``, ``h_col_dn`` and ``vh_highfreq_dn``.

    Follows the 3D-noise spatial ANOVA convention (``mask != 0`` means valid):
    low-frequency row drift (``v_row_dn``, ``DELTA_I``) and column drift (``h_col_dn``,
    ``DELTA_J``) are separated from pixel-level high-frequency spatial FPN
    (``vh_highfreq_dn``, ``DELTA_IJ``), because ISP absorbs low-frequency row drift while
    high-frequency ``VH`` couples directly into post-ISP fluctuations.
    """
    np_mod = _req()
    arr = np_mod.asarray(residual_2d, dtype=np_mod.float64)
    if arr.ndim != 2:
        raise DriftMetricsError(f"residual_2d 必须是二维数组，收到 {arr.shape}")
    if not np_mod.all(np_mod.isfinite(arr)):
        raise DriftMetricsError("residual_2d 含 NaN/Inf")
    rows, cols = arr.shape
    _check_geometry(rows, cols)
    valid = _valid_mask(valid_mask, rows, cols, nonzero_is_valid=True)
    valid_count = int(np_mod.count_nonzero(valid))
    if valid_count < 2:
        raise DriftMetricsError("空间残差分解有效像元不足两个")

    total_rms = float(np_mod.sqrt(np_mod.mean(arr[valid] ** 2)))
    global_mean = float(np_mod.mean(arr[valid]))
    centered = arr - global_mean

    row_counts = valid.sum(axis=1)
    col_counts = valid.sum(axis=0)
    row_mean = np_mod.zeros(rows, dtype=np_mod.float64)
    col_mean = np_mod.zeros(cols, dtype=np_mod.float64)
    for r in range(rows):
        if row_counts[r] > 0:
            row_mean[r] = float(np_mod.mean(centered[r, valid[r]]))
    for c in range(cols):
        if col_counts[c] > 0:
            col_mean[c] = float(np_mod.mean(centered[valid[:, c], c]))

    valid_rows = row_mean[row_counts > 0]
    valid_cols = col_mean[col_counts > 0]
    v_row = _sample_std_sequence(valid_rows) if valid_rows.size >= 2 else 0.0
    h_col = _sample_std_sequence(valid_cols) if valid_cols.size >= 2 else 0.0
    ij_vals = (centered - row_mean[:, None] - col_mean[None, :])[valid]
    vh_hf = _sample_std_sum(_seq_sum(ij_vals), _seq_sum(ij_vals * ij_vals), valid_count)
    return {
        "global_offset_dn": global_mean,
        "total_residual_rms_dn": total_rms,
        "v_row_dn": float(v_row),
        "h_col_dn": float(h_col),
        "vh_highfreq_dn": float(vh_hf),
    }


def evaluate_drift_point(
    rows: Iterable[Any],
    *,
    drift_limit_dn_per_min: Any,
    flicker_limit: Any,
    bn_dn: Any = None,
    min_samples: Any = 3,
    well_fill_ratio: Any = None,
    guard_ratio: Any = DEFAULT_SATURATION_GUARD,
    saturated_ratio: Any = None,
    max_saturated_ratio: Any = 0.01,
) -> dict[str, Any]:
    """Hold-group verdict with the exact UI-row field semantics.

    * ``drift_dn_per_min`` = linear slope in DN/minute.
    * ``noise_1f`` = sigma of slot means with the linear trend removed.
    * ``flicker_index = noise_1f / bn_dn``.
    * ``drift_gap = drift - drift_limit`` and ``flicker_gap = flicker - flicker_limit``;
      ``gap = max`` of them; **any gap > 0 is over the limit**.
    * ``verdict`` is ``invalid`` when samples/metrics are missing, ``fail`` on an
      over-limit gap, saturation guard or saturated ratio, otherwise ``pass``.
      A failure always carries a Chinese ``note`` (never a silent pass).
    """

    samples = _series_pairs(rows)
    drift_limit = _as_float(drift_limit_dn_per_min, "drift_limit_dn_per_min")
    flicker_limit_value = _as_float(flicker_limit, "flicker_limit")
    minimum = _as_int(min_samples, "min_samples")
    if minimum < 1:
        raise DriftMetricsError("min_samples 必须 >= 1")
    guard = _as_float(guard_ratio, "guard_ratio")
    max_saturated = _as_float(max_saturated_ratio, "max_saturated_ratio")

    drift = linear_drift_dn_per_min(samples)
    noise = noise_1f_dn(samples)
    index = flicker_index(noise, bn_dn)
    drift_gap = None if drift is None else drift - drift_limit
    flicker_gap = None if index is None else index - flicker_limit_value
    gaps = [value for value in (drift_gap, flicker_gap) if value is not None]
    gap = max(gaps) if gaps else None
    fill = None if well_fill_ratio is None else _as_float(well_fill_ratio, "well_fill_ratio")
    filled = None if saturated_ratio is None else _as_float(saturated_ratio, "saturated_ratio")
    fill_gap = None if (fill is None or guard <= 0.0) else fill - guard

    notes: list[str] = []
    if len(samples) < minimum:
        verdict = "invalid"
        notes.append(f"有效样本 {len(samples)} < {minimum}")
    elif guard > 0.0 and fill is not None and fill > guard + _EPS:
        verdict = "fail"
        notes.append(f"阱填充率 {fill:.4f} 超过 {guard:.0%} 饱和防线")
    elif filled is not None and filled > max_saturated + _EPS:
        verdict = "fail"
        notes.append(f"饱和采样比 {filled:.4f} 超过上限 {max_saturated:.4f}")
    elif any(value is not None and value > 0.0 for value in (drift_gap, flicker_gap)):
        verdict = "fail"
        if drift_gap is not None and drift_gap > 0.0:
            notes.append(f"漂移 {drift:.4f} DN/min 超过限值 {drift_limit:g}")
        if flicker_gap is not None and flicker_gap > 0.0:
            notes.append(f"闪变指数 {index:.4f} 超过限值 {flicker_limit_value:g}")
    elif drift is None or index is None:
        verdict = "invalid"
        notes.append("缺少漂移或闪变指标（样本不足/无 Bn）")
    else:
        verdict = "pass"

    return {
        "samples": len(samples),
        "mean_dn": samples[-1][1] if samples else None,
        "drift_dn_per_min": drift,
        "noise_1f": noise,
        "flicker_index": index,
        "slow_drift_flicker_ratio": index,
        "bn_dn": None if bn_dn is None else float(bn_dn),
        "drift_limit": drift_limit,
        "flicker_limit": flicker_limit_value,
        "drift_gap": drift_gap,
        "flicker_gap": flicker_gap,
        "gap": gap,
        "well_fill_ratio": fill,
        "well_fill_gap": fill_gap,
        "saturated_ratio": filled,
        "verdict": verdict,
        "note": "；".join(notes),
    }
