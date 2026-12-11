"""Long-duration FPA drift test service (zero Qt, offline capable).

The service implements the ``35 °C → 20 °C → independent Bₙ verification → recipe
temperature → 5 h time-sliced sampling`` flow used by the FPA long-run ("长测") station.

Design rules
------------
* **Zero Qt** — this module is importable from a headless shell; the runner handlers
  live in :mod:`ir_test_runner.drift_modules` and inject the station through duck-typed
  hooks.  Nothing here imports ``PySide6``, ``silx`` or ``ir_test_designer.gui``.
* **No automatic power-on** — the service *reads* the power state before every phase.
  A missing/off channel is a critical fault, never something this module switches on.
* **Explicit time provenance** — every committed row records ``clock_source``
  (``virtual`` / ``wall``) and ``sampled_at``.  Virtual time is only used when the plan
  says so or when the offline service has no station; a real station never silently
  falls back to a simulated clock.
* **Bounded memory** — RAW batches are streamed into O(H×W) accumulators (mean, temporal
  variance and pairwise-difference variance) and dropped immediately; only summary rows
  and a small LRU of calibration maps are retained.
* **Atomic per-point commit** — each work point is committed through a temp-file +
  ``os.replace`` journal rewrite (and the calibration index is written the same way), so
  a crash or a disk-full error can never leave a half-written row.
* **Recovery semantics** — the journal stores the plan fingerprint, hold start, missed
  slots and all committed rows.  A resumed run continues at the next slot, records the
  slots that elapsed while it was down/paused, and refuses to resume a different recipe.
* **Fault tolerance** — transient acquisition errors are retried a bounded number of
  times; a wrong batch, an unconfirmed supply, an unstable temperature, a failed Bₙ
  gate or a commit error are critical and block every following point.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import math
import os
import tempfile
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ir_test_runner.context import CriticalFaultError

try:  # numpy is a declared dependency; keep the module importable without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


SCHEMA = "ir.drift.journal/1"
PLAN_SCHEMA = "ir.drift.plan/1"
POINT_SCHEMA = "ir.drift.point/1"
CALIBRATION_SCHEMA = "ir.drift.calibration/1"
CALIBRATION_INDEX_SCHEMA = "ir.drift.calibration-index/1"

CLOCK_SOURCES = ("auto", "virtual", "wall")
GROUPS = ("35", "20", "bn")

#: Journal / index file names (all relative to the run directory).
JOURNAL_NAME = "drift_journal.json"
CALIBRATION_NAME = "calibration_index.json"

#: Rows that describe a work point (never a raw frame stack).
POINT_ROW_FIELDS = (
    "record_type",
    "slot_index",
    "point_id",
    "point_index",
    "group",
    "temperature_c",
    "hold_c",
    "gpol_v",
    "integration_us",
    "frames",
    "discard",
    "mean_dn",
    "rms_dn",
    "bn_dn",
    "temporal_noise_dn",
    "spatial_rms_dn",
    "effective_pixel_ratio",
    "saturated_ratio",
    "valid_pixels",
    "saturated_pixels",
    "frame_count",
    "calibration_id",
    "nuc_applied",
    "batch_ref",
    "batch_source",
    "pixel_inverted",
    "clock_source",
    "sampled_at",
    "sampled_epoch",
    "elapsed_s",
    "late_by_s",
    "status",
    "error",
    "metrics_source",
    "power_source",
    "temp_source",
)

#: UI comparison-row fields (page 4 table + CSV/HTML share this contract).
#: Every field name carries its unit where one applies: ``_dn`` (数字量),
#: ``_mk`` (mK), ``_per_min`` (DN/min), ``_pixels`` (像元), ``_percent`` (%),
#: ``_ratio`` (无量纲).
UI_ROW_FIELDS = (
    "point_id",
    "point_index",
    "slot_index",
    "group",
    "status",
    "run_state",
    "temp_c",
    "hold_c",
    "gpol_v",
    "tint_us",
    "frames",
    "discard",
    "frame_count",
    "samples",
    "sampled_at",
    "elapsed_s",
    "committed_at",
    "clock_source",
    "calibration_id",
    "bn_hold_s",
    "bn_hold_interval_s",
    "metrics_source",
    "mean_dn",
    "rms_dn",
    "bn_dn",
    "bn_reference_dn",
    "bn_residual_dn",
    "vn_dn",
    "diff_noise_dn",
    "noise3d_org_T",
    "noise3d_org_TI",
    "noise3d_org_TJ",
    "noise3d_org_TIJ",
    "noise3d_org_total_dn",
    "noise3d_nuc_IJ",
    "noise3d_nuc_I",
    "noise3d_nuc_J",
    "netd_mk",
    "blind_rate",
    "blind_total_bad_count",
    "blind_valid_ratio",
    "flicker_org_pixels",
    "flicker_org_ratio_percent",
    "flicker_org_temporal_pixels",
    "flicker_nuc_pixels",
    "flicker_nuc_ratio_percent",
    "flicker_nuc_temporal_pixels",
    "well_fill_ratio",
    "saturation_gap",
    "well_fill_gap",
    "saturation_guard_ratio",
    "drift_dn_per_min",
    "flicker_index",
    "noise_1f",
    "drift_limit",
    "flicker_limit",
    "drift_gap",
    "flicker_gap",
    "verdict",
    "note",
)

#: Unit legend embedded in the offline HTML report (CSV keeps unit suffixes in
#: the column names themselves).
EXPORT_UNIT_LEGEND = (
    "单位约定：DN=数字量；mK=毫开；DN/min=每分钟数字量；px=像元；%=百分比；ratio=无量纲；"
    "ORG 四项=T/TI/TJ/TIJ 时域分解；NUC 三项=IJ/I/J 空域分解。"
)


# --------------------------------------------------------------------------- errors


class DriftError(RuntimeError):
    """Base class for every drift service error."""


class DriftConfigError(DriftError, ValueError):
    """Invalid / inconsistent plan or parameters."""


class DriftStateError(DriftError):
    """The service is not in a state that allows the requested operation."""


class DriftPreflightError(DriftError):
    """Supply / temperature / calibration gate failed before sampling."""


class DriftBatchMismatch(DriftError):
    """Acquired batch does not match the expected frame count / shape (blocking)."""


class DriftCalibrationError(DriftError):
    """Calibration is missing or the independent Bₙ verification did not pass."""


class DriftCommitError(DriftError):
    """Atomic journal / index write failed (e.g. disk full); blocks later points."""


class DriftStopped(DriftError):
    """Cooperative cancellation requested."""


# --------------------------------------------------------------------------- helpers


def _is_finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _as_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            value = float(text)
        except ValueError:
            return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _as_int(value: Any, default: int) -> int:
    number = _as_float(value, None)
    return default if number is None else int(number)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是", "真"}:
        return True
    if text in {"0", "false", "no", "off", "否", "假"}:
        return False
    return default


def _as_text(value: Any, default: str = "") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip()
    return text or default


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_sequence(value: Any) -> tuple[Any, ...]:
    if value is None or isinstance(value, (str, bytes, Mapping)):
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return (value,)


def _jsonable(value: Any, *, max_items: int = 100000) -> Any:
    """Convert numpy scalars/arrays and nested containers into JSON-safe values."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v, max_items=max_items) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item, max_items=max_items) for item in value[:max_items]]
    if np is not None:
        if isinstance(value, np.ndarray):
            array = value
            if array.ndim == 0:
                return _jsonable(array.item())
            flat = array.ravel()[:max_items]
            return [_jsonable(item) for item in flat.tolist()]
        if isinstance(value, np.generic):
            return _jsonable(value.item())
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return number if math.isfinite(number) else None


def _canonical_json(data: Any) -> str:
    return json.dumps(_jsonable(data), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso_from_epoch(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return _utc_now_iso()


def _strip_jsonc(text: str) -> str:
    """Remove ``//`` and ``/* ... */`` comments outside JSON strings (best effort)."""
    out: list[str] = []
    i = 0
    in_string = False
    escaped = False
    length = len(text)
    while i < length:
        char = text[i]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            i += 1
            continue
        if char == "/" and i + 1 < length and text[i + 1] == "/":
            while i < length and text[i] not in "\r\n":
                i += 1
            continue
        if char == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(char)
        i += 1
    return "".join(out)


def load_recipe_json(path: str | Path) -> dict[str, Any]:
    """Load a JSON/JSONC recipe file and return its mapping."""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise DriftConfigError(f"读取配方失败 {file_path}: {exc}") from exc
    try:
        data = json.loads(_strip_jsonc(text))
    except json.JSONDecodeError as exc:
        raise DriftConfigError(f"配方不是合法 JSON/JSONC {file_path}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise DriftConfigError(f"配方根节点必须是对象: {file_path}")
    return dict(data)


def _atomic_write_text(path: Path, text: str) -> None:
    """Same-directory temp file + fsync + ``os.replace`` (atomic on NTFS/POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        try:  # POSIX directory fsync; harmless no-op on Windows.
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _unique_path(path: Path) -> Path:
    """Never overwrite: append ``-2``, ``-3`` ... before the suffix."""
    if not path.exists():
        return path
    for index in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise DriftCommitError(f"无法为 {path} 找到不覆盖的文件名")


def unique_run_dir(base: Path, *, now: datetime | None = None) -> Path:
    """``<base>/run_YYYYmmdd_HHMMSS_xxx`` that never collides with an existing run."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d_%H%M%S")
    base.mkdir(parents=True, exist_ok=True)
    for attempt in range(1000):
        suffix = f"{stamp}_{os.getpid() % 10000:04d}{attempt:02d}"
        candidate = base / f"run_{suffix}"
        if not candidate.exists():
            return candidate
    raise DriftCommitError(f"无法在 {base} 下创建不覆盖的运行目录")


# --------------------------------------------------------------------------- work points


@dataclass(frozen=True)
class DriftWorkPoint:
    """One recipe working point: temperature × GPOL × integration time."""

    point_id: str
    temperature_c: float
    gpol_v: float = 0.0
    integration_us: int = 0
    frames: int = 0  # 0 -> plan.sample_frames
    discard: int = 0  # 0 -> plan.discard
    height: int = 0
    width: int = 0
    saturation_dn: float = 65000.0
    #: Simulation hints only (never part of the real calibration key).
    mean_dn: float = 3200.0
    noise_sigma_dn: float = 12.0
    seed: int | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if not str(self.point_id).strip():
            raise DriftConfigError("工作点 point_id 不能为空")
        if not _is_finite(self.temperature_c) or not (-273.15 < float(self.temperature_c) < 2000.0):
            raise DriftConfigError(f"工作点 {self.point_id} 温度非法: {self.temperature_c!r}")
        if not _is_finite(self.gpol_v):
            raise DriftConfigError(f"工作点 {self.point_id} GPOL 非法: {self.gpol_v!r}")
        if int(self.integration_us) < 0 or int(self.frames) < 0 or int(self.discard) < 0:
            raise DriftConfigError(f"工作点 {self.point_id} 帧数/积分时间不能为负")
        if int(self.height) < 0 or int(self.width) < 0:
            raise DriftConfigError(f"工作点 {self.point_id} 图像尺寸不能为负")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DriftWorkPoint":
        if not isinstance(data, Mapping):
            raise DriftConfigError("工作点必须是对象")
        return cls(
            point_id=_as_text(data.get("point_id") or data.get("id")),
            temperature_c=_as_float(data.get("temperature_c", data.get("temp_c")), 0.0) or 0.0,
            gpol_v=_as_float(data.get("gpol_v", data.get("gpol")), 0.0) or 0.0,
            integration_us=_as_int(data.get("integration_us", data.get("tint_us", data.get("tint"))), 0),
            frames=_as_int(data.get("frames"), 0),
            discard=_as_int(data.get("discard"), 0),
            height=_as_int(data.get("height"), 0),
            width=_as_int(data.get("width"), 0),
            saturation_dn=_as_float(data.get("saturation_dn"), 65000.0) or 65000.0,
            mean_dn=_as_float(data.get("mean_dn"), 3200.0) or 3200.0,
            noise_sigma_dn=_as_float(data.get("noise_sigma_dn"), 12.0) or 12.0,
            seed=None if data.get("seed") is None else _as_int(data.get("seed"), 0),
            note=_as_text(data.get("note")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "point_id": self.point_id,
            "temperature_c": float(self.temperature_c),
            "gpol_v": float(self.gpol_v),
            "integration_us": int(self.integration_us),
            "frames": int(self.frames),
            "discard": int(self.discard),
            "height": int(self.height),
            "width": int(self.width),
            "saturation_dn": float(self.saturation_dn),
            "mean_dn": float(self.mean_dn),
            "noise_sigma_dn": float(self.noise_sigma_dn),
            "seed": self.seed,
            "note": self.note,
        }

    def resolved_frames(self, plan: "DriftPlan") -> int:
        return max(2, int(self.frames or plan.sample_frames))

    def resolved_discard(self, plan: "DriftPlan") -> int:
        return max(0, int(self.discard or plan.discard))

    def acquisition_key(self, plan: "DriftPlan") -> str:
        """Physical acquisition configuration (simulation hints excluded)."""
        payload = {
            "gpol_v": float(self.gpol_v),
            "integration_us": int(self.integration_us),
            "frames": self.resolved_frames(plan),
            "discard": self.resolved_discard(plan),
            "height": int(self.height),
            "width": int(self.width),
            "saturation_dn": float(self.saturation_dn),
        }
        return _sha(_canonical_json(payload), 16)

    def calibration_key(self, plan: "DriftPlan") -> str:
        """Key used to look up this point's calibration (point id + acquisition config)."""
        payload = {
            "point_id": self.point_id,
            "acquisition": self.acquisition_key(plan),
            "high_c": float(plan.high_c),
            "low_c": float(plan.low_c),
            "calib_frames": int(plan.calib_frames),
            "calib_discard": int(plan.discard),
            "capture": _as_dict(plan.capture),
            "identity": _as_dict(plan.identity),
        }
        return _sha(_canonical_json(payload), 20)

    def fingerprint(self) -> str:
        return _sha(_canonical_json(self.to_dict()), 20)


DEFAULT_GPOL_VALUES = (0.0,)
DEFAULT_TINT_VALUES = (0,)


@dataclass(frozen=True)
class DriftPlan:
    """Validated long-run plan.  ``normalized()`` is called before any device access."""

    recipe_id: str = "fpa-drift"
    recipe_version: str = "1"
    work_points: tuple[DriftWorkPoint, ...] = ()
    high_c: float = 35.0
    low_c: float = 20.0
    hold_c: float = 20.0
    duration_s: float = 18000.0
    slot_s: float = 300.0
    preheat_s: float = 600.0
    bn_hold_s: float = 60.0
    temp_setpoint_tolerance_c: float = 0.1
    temp_stability_c: float = 0.01
    temp_stability_points: int = 3
    temp_stable_window_ms: int = 3000
    temp_stable_timeout_ms: int = 120000
    calib_frames: int = 100
    sample_frames: int = 100
    discard: int = 12
    clock_source: str = "auto"
    virtual_epoch: str = "2026-01-01T00:00:00+00:00"
    output_dir: str = ""
    power: dict[str, Any] = field(default_factory=dict)
    blackbody: dict[str, Any] = field(default_factory=dict)
    capture: dict[str, Any] = field(default_factory=dict)
    power_min_voltage_v: float = 0.0
    power_min_current_a: float = 0.0
    power_allow_cache_source: bool | None = None
    max_batch_retries: int = 1
    max_temp_retries: int = 2
    block_on_temp_unstable: bool = True
    fail_fast: bool = False
    max_consecutive_failures: int = 3
    bn_rel_tolerance: float = 0.15
    bn_abs_tolerance_dn: float = 0.75
    bn_spatial_tolerance_dn: float = 5.0
    drift_limit_dn_per_min: float = 1.0
    flicker_limit: float = 0.5
    min_valid_ratio: float = 0.95
    max_saturated_ratio: float = 0.01
    saturation_guard_ratio: float = 0.70
    min_samples_for_verdict: int = 3
    max_rows_in_memory: int = 10000
    max_log_lines: int = 5000
    max_calibration_maps: int = 8
    persist_calibration_maps: bool = True
    publish_images: bool = True
    export_csv_name: str = "drift_points.csv"
    export_html_name: str = "drift_report.html"
    identity: dict[str, Any] = field(default_factory=dict)
    notes: tuple[str, ...] = ()

    # -- construction ------------------------------------------------------
    @classmethod
    def create(
        cls,
        *,
        high_c: float = 35.0,
        mid_c: float = 27.5,
        low_c: float = 20.0,
        hold_c: float | None = None,
        duration_s: float = 18000.0,
        slot_s: float = 300.0,
        gpol_values: Sequence[float] = DEFAULT_GPOL_VALUES,
        tint_values: Sequence[int] = DEFAULT_TINT_VALUES,
        frames: int = 100,
        calib_frames: int = 100,
        discard: int = 12,
        **overrides: Any,
    ) -> "DriftPlan":
        """Build the three-reference / N-configuration work-point matrix.

        ``gpol_values`` × ``tint_values`` × (high, mid, low) points are generated; each
        reference point is calibrated independently so switching work points can never
        reuse another point's K/B or Bₙ.  ``mid_c`` may equal ``low_c`` to omit the
        intermediate reference.
        """
        hold = float(low_c if hold_c is None else hold_c)
        high_value = float(high_c)
        low_value = float(low_c)
        if high_value <= low_value:
            raise DriftConfigError("high_c 必须高于 low_c（35→20 两点标定）")
        temperatures: list[tuple[float, str]] = [(high_value, "high")]
        mid_value = float(mid_c)
        if low_value < mid_value < high_value:
            temperatures.append((mid_value, "mid"))
        temperatures.append((low_value, "low"))
        points: list[DriftWorkPoint] = []
        for gpol in gpol_values or DEFAULT_GPOL_VALUES:
            for tint in tint_values or DEFAULT_TINT_VALUES:
                for temperature, role in temperatures:
                    point_id = f"{role}_T{temperature:g}_G{float(gpol):g}_I{int(tint)}us"
                    points.append(
                        DriftWorkPoint(
                            point_id=point_id,
                            temperature_c=float(temperature),
                            gpol_v=float(gpol),
                            integration_us=int(tint),
                            frames=int(frames),
                            discard=int(discard),
                            note=role,
                        )
                    )
        return cls(
            work_points=tuple(points),
            high_c=high_value,
            low_c=low_value,
            hold_c=hold,
            duration_s=float(duration_s),
            slot_s=float(slot_s),
            calib_frames=int(calib_frames),
            sample_frames=int(frames),
            discard=int(discard),
            **overrides,
        ).normalized()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DriftPlan":
        if not isinstance(data, Mapping):
            raise DriftConfigError("计划根节点必须是对象")
        points_raw = data.get("work_points", data.get("points", ()))
        if isinstance(points_raw, Mapping):
            points_raw = list(points_raw.values())
        points = tuple(DriftWorkPoint.from_dict(item) for item in _as_sequence(points_raw))
        notes = tuple(_as_text(item) for item in _as_sequence(data.get("notes")) if _as_text(item))
        known = {
            "recipe_id": _as_text,
            "recipe_version": _as_text,
            "high_c": _as_float,
            "low_c": _as_float,
            "hold_c": _as_float,
            "duration_s": _as_float,
            "slot_s": _as_float,
            "preheat_s": _as_float,
            "bn_hold_s": _as_float,
            "temp_setpoint_tolerance_c": _as_float,
            "temp_stability_c": _as_float,
            "temp_stability_points": _as_int,
            "temp_stable_window_ms": _as_int,
            "temp_stable_timeout_ms": _as_int,
            "calib_frames": _as_int,
            "sample_frames": _as_int,
            "discard": _as_int,
            "clock_source": _as_text,
            "virtual_epoch": _as_text,
            "output_dir": _as_text,
            "power_min_voltage_v": _as_float,
            "power_min_current_a": _as_float,
            "max_batch_retries": _as_int,
            "max_temp_retries": _as_int,
            "max_consecutive_failures": _as_int,
            "bn_rel_tolerance": _as_float,
            "bn_abs_tolerance_dn": _as_float,
            "bn_spatial_tolerance_dn": _as_float,
            "drift_limit_dn_per_min": _as_float,
            "flicker_limit": _as_float,
            "min_valid_ratio": _as_float,
            "max_saturated_ratio": _as_float,
            "saturation_guard_ratio": _as_float,
            "min_samples_for_verdict": _as_int,
            "max_rows_in_memory": _as_int,
            "max_log_lines": _as_int,
            "max_calibration_maps": _as_int,
            "export_csv_name": _as_text,
            "export_html_name": _as_text,
        }
        values: dict[str, Any] = {"work_points": points, "notes": notes}
        for key, caster in known.items():
            if key not in data or data[key] is None:
                continue
            default = getattr(cls, key)
            if caster is _as_int:
                values[key] = _as_int(data[key], int(default))
            elif caster is _as_float:
                converted = _as_float(data[key], float(default))
                values[key] = float(default) if converted is None else converted
            elif caster is _as_text:
                values[key] = _as_text(data[key], str(default))
            else:  # pragma: no cover - defensive
                values[key] = data[key]
        bool_fields = (
            "power_allow_cache_source",
            "block_on_temp_unstable",
            "fail_fast",
            "persist_calibration_maps",
            "publish_images",
        )
        for key in bool_fields:
            if key in data:
                values[key] = _as_bool(data[key], bool(getattr(cls, key)))
        for key in ("power", "blackbody", "capture", "identity"):
            if key in data:
                values[key] = _as_dict(data[key])
        return cls(**values).normalized()

    def to_dict(self, *, include_runtime: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": PLAN_SCHEMA,
            "recipe_id": self.recipe_id,
            "recipe_version": self.recipe_version,
            "work_points": [point.to_dict() for point in self.work_points],
            "high_c": float(self.high_c),
            "low_c": float(self.low_c),
            "hold_c": float(self.hold_c),
            "duration_s": float(self.duration_s),
            "slot_s": float(self.slot_s),
            "preheat_s": float(self.preheat_s),
            "bn_hold_s": float(self.bn_hold_s),
            "temp_setpoint_tolerance_c": float(self.temp_setpoint_tolerance_c),
            "temp_stability_c": float(self.temp_stability_c),
            "temp_stability_points": int(self.temp_stability_points),
            "temp_stable_window_ms": int(self.temp_stable_window_ms),
            "temp_stable_timeout_ms": int(self.temp_stable_timeout_ms),
            "calib_frames": int(self.calib_frames),
            "sample_frames": int(self.sample_frames),
            "discard": int(self.discard),
            "clock_source": self.clock_source,
            "virtual_epoch": self.virtual_epoch,
            "power": _jsonable(self.power),
            "blackbody": _jsonable(self.blackbody),
            "capture": _jsonable(self.capture),
            "power_min_voltage_v": float(self.power_min_voltage_v),
            "power_min_current_a": float(self.power_min_current_a),
            "power_allow_cache_source": bool(self.power_allow_cache_source),
            "max_batch_retries": int(self.max_batch_retries),
            "max_temp_retries": int(self.max_temp_retries),
            "block_on_temp_unstable": bool(self.block_on_temp_unstable),
            "fail_fast": bool(self.fail_fast),
            "max_consecutive_failures": int(self.max_consecutive_failures),
            "bn_rel_tolerance": float(self.bn_rel_tolerance),
            "bn_abs_tolerance_dn": float(self.bn_abs_tolerance_dn),
            "bn_spatial_tolerance_dn": float(self.bn_spatial_tolerance_dn),
            "drift_limit_dn_per_min": float(self.drift_limit_dn_per_min),
            "flicker_limit": float(self.flicker_limit),
            "min_valid_ratio": float(self.min_valid_ratio),
            "max_saturated_ratio": float(self.max_saturated_ratio),
            "saturation_guard_ratio": float(self.saturation_guard_ratio),
            "min_samples_for_verdict": int(self.min_samples_for_verdict),
            "max_rows_in_memory": int(self.max_rows_in_memory),
            "max_log_lines": int(self.max_log_lines),
            "max_calibration_maps": int(self.max_calibration_maps),
            "persist_calibration_maps": bool(self.persist_calibration_maps),
            "publish_images": bool(self.publish_images),
            "export_csv_name": self.export_csv_name,
            "export_html_name": self.export_html_name,
            "identity": _jsonable(self.identity),
            "notes": list(self.notes),
        }
        if include_runtime:
            data["output_dir"] = self.output_dir
        return data

    # -- validation / derived views ----------------------------------------
    def normalized(self) -> "DriftPlan":
        if self.clock_source not in CLOCK_SOURCES:
            raise DriftConfigError(f"clock_source 必须是 {CLOCK_SOURCES}，收到 {self.clock_source!r}")
        if not self.work_points:
            raise DriftConfigError("计划至少需要一个工作点")
        if len(self.work_points) < 2:
            raise DriftConfigError("长测计划至少需要两个工作点（覆盖 ≥2 档）")
        ids = [point.point_id for point in self.work_points]
        if len(set(ids)) != len(ids):
            raise DriftConfigError(f"工作点 point_id 重复: {ids}")
        if not (float(self.high_c) > float(self.low_c)):
            raise DriftConfigError("high_c 必须高于 low_c")
        if not (0.0 < float(self.slot_s)):
            raise DriftConfigError("slot_s 必须大于 0")
        if float(self.duration_s) < 0.0:
            raise DriftConfigError("duration_s 不能为负")
        if float(self.bn_hold_s) < 0:
            raise DriftConfigError("bn_hold_s 不能为负")
        if not (0.0 < float(self.temp_stability_c) < 100.0):
            raise DriftConfigError("temp_stability_c 非法")
        if int(self.temp_stability_points) < 1:
            raise DriftConfigError("temp_stability_points 至少为 1")
        if int(self.calib_frames) < 2:
            raise DriftConfigError("calib_frames 至少为 2（独立 Bₙ 需要 ≥2 帧）")
        if int(self.sample_frames) < 2:
            raise DriftConfigError("sample_frames 至少为 2（独立 Bₙ 需要 ≥2 帧）")
        if int(self.discard) < 0 or int(self.discard) >= int(self.calib_frames):
            raise DriftConfigError("discard 必须 >=0 且小于 calib_frames")
        if not (0.0 <= float(self.min_valid_ratio) <= 1.0):
            raise DriftConfigError("min_valid_ratio 必须在 0..1")
        if not (0.0 <= float(self.max_saturated_ratio) <= 1.0):
            raise DriftConfigError("max_saturated_ratio 必须在 0..1")
        if not (0.0 <= float(self.saturation_guard_ratio) <= 1.0):
            raise DriftConfigError("saturation_guard_ratio 必须在 0..1（0=关闭防线）")
        if float(self.bn_rel_tolerance) < 0 or float(self.bn_abs_tolerance_dn) < 0:
            raise DriftConfigError("Bₙ 容差不能为负")
        if float(self.bn_spatial_tolerance_dn) < 0:
            raise DriftConfigError("Bₙ 空间残差容差不能为负")
        if float(self.drift_limit_dn_per_min) < 0 or float(self.flicker_limit) < 0:
            raise DriftConfigError("漂移/闪烁阈值不能为负")
        distinct = {round(float(point.temperature_c), 6) for point in self.work_points}
        if len(distinct) < 2:
            raise DriftConfigError("工作点温度至少覆盖两档")
        if not any(abs(float(point.temperature_c) - float(self.hold_c)) <= 1e-6 for point in self.work_points):
            raise DriftConfigError(f"hold_c={self.hold_c:g}°C 没有对应的工作点")
        return self

    def fingerprint(self) -> str:
        payload = self.to_dict(include_runtime=False)
        # Identity (DUT/profile/polarity/serial) is persisted with calibration records,
        # but it is not recipe/acquisition semantics: a polarity lock between two flows
        # must not look like a different plan.
        payload.pop("notes", None)
        payload.pop("identity", None)
        return _sha(_canonical_json(payload), 24)

    @property
    def hold_points(self) -> tuple[DriftWorkPoint, ...]:
        return tuple(
            point
            for point in self.work_points
            if abs(float(point.temperature_c) - float(self.hold_c)) <= 1e-6
        )

    @property
    def slot_count(self) -> int:
        if float(self.slot_s) <= 0:
            return 0
        return max(0, int(math.ceil(float(self.duration_s) / float(self.slot_s))))

    def group_of(self, point: DriftWorkPoint) -> str:
        if abs(float(point.temperature_c) - float(self.high_c)) <= 1e-6:
            return "35"
        if abs(float(point.temperature_c) - float(self.low_c)) <= 1e-6:
            return "20"
        return f"{float(point.temperature_c):g}"

    def point_by_id(self, point_id: str) -> DriftWorkPoint:
        for point in self.work_points:
            if point.point_id == point_id:
                return point
        raise DriftConfigError(f"未知工作点: {point_id}")

    def hold_groups(self) -> "OrderedDict[str, tuple[DriftWorkPoint, ...]]":
        groups: "OrderedDict[str, list[DriftWorkPoint]]" = OrderedDict()
        for point in self.hold_points:
            groups.setdefault(point.acquisition_key(self), []).append(point)
        return OrderedDict((key, tuple(value)) for key, value in groups.items())

    def calibration_groups(self) -> "OrderedDict[str, tuple[DriftWorkPoint, ...]]":
        groups: "OrderedDict[str, list[DriftWorkPoint]]" = OrderedDict()
        for point in self.work_points:
            groups.setdefault(point.acquisition_key(self), []).append(point)
        return OrderedDict((key, tuple(value)) for key, value in groups.items())

    def budget_summary(self) -> dict[str, Any]:
        slots = self.slot_count
        hold = self.hold_points
        return {
            "duration_s": float(self.duration_s),
            "slot_s": float(self.slot_s),
            "slot_count": slots,
            "preheat_s": float(self.preheat_s),
            "estimated_sample_s": slots * float(self.slot_s),
            "hold_point_ids": [point.point_id for point in hold],
            "hold_group_count": len(self.hold_groups()),
            "work_point_count": len(self.work_points),
            "calibration_group_count": len(self.calibration_groups()),
            "clock_source": self.clock_source,
        }


# --------------------------------------------------------------------------- metrics


@dataclass(frozen=True)
class BatchStatistics:
    """Streaming batch statistics: O(H×W) memory, independent of frame count."""

    frame_count: int
    shape: tuple[int, int]
    mean_image: Any
    time_std_image: Any
    diff_sigma_image: Any
    valid_mask: Any
    saturated_mask: Any
    valid_pixels: int
    saturated_pixels: int
    finite_pixels: int
    source: str = ""
    note: str = ""

    @property
    def effective_pixel_ratio(self) -> float:
        total = int(self.shape[0]) * int(self.shape[1])
        return (float(self.valid_pixels) / total) if total else 0.0

    @property
    def saturated_ratio(self) -> float:
        total = int(self.shape[0]) * int(self.shape[1])
        return (float(self.saturated_pixels) / total) if total else 0.0


def _drift_metrics_api() -> Any:
    """Optional formal metrics module (golden-vector aligned); ``None`` if absent."""
    try:
        from ir_test_runner import drift_metrics as metrics

        return metrics
    except Exception:  # pragma: no cover - module may not be installed yet
        return None


def _require_numpy() -> Any:
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise DriftConfigError("漂移分析需要 NumPy；当前环境未安装")
    return np


def _as_frames(value: Any) -> Any:
    np_mod = _require_numpy()
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], (list, tuple)):
        # Ambiguous: one 2-D image is not a batch.
        array = np_mod.asarray(value, dtype="float64")
    else:
        array = np_mod.asarray(value, dtype="float64")
    if array.ndim == 2:
        array = array[None, :, :]
    if array.ndim != 3:
        raise DriftBatchMismatch(f"批次必须是 (frames, height, width)，收到 shape={array.shape}")
    return array


def batch_statistics(
    frames: Any,
    *,
    saturation_dn: float = 65000.0,
    min_dn: float = -1e9,
    source: str = "",
) -> BatchStatistics:
    """Accumulate mean / temporal σ / pairwise-difference σ without stacking copies.

    ``diff_sigma_image`` is the independent Bₙ estimator: for white noise of σ, the
    first difference has σ·√2, so ``σ = std(frame[t] - frame[t-1]) / √2``.  It removes
    fixed-pattern (spatial) noise and is therefore independent of a K/B calibration.
    """
    np_mod = _require_numpy()
    array = _as_frames(frames)
    count, height, width = (int(value) for value in array.shape)
    if count < 2:
        raise DriftBatchMismatch("独立 Bₙ 至少需要 2 帧")
    total = float(count)
    sum_image = np_mod.zeros((height, width), dtype="float64")
    square_sum = np_mod.zeros((height, width), dtype="float64")
    diff_square_sum = np_mod.zeros((height, width), dtype="float64")
    sat_mask = np_mod.zeros((height, width), dtype=bool)
    finite_mask = np_mod.ones((height, width), dtype=bool)
    previous: Any = None
    for index in range(count):
        frame = array[index]
        finite = np_mod.isfinite(frame)
        if not bool(finite.all()):
            finite_mask &= finite
        cleaned = np_mod.where(finite, frame, 0.0)
        sum_image += cleaned
        square_sum += cleaned * cleaned
        sat_mask |= frame >= float(saturation_dn)
        if previous is not None:
            delta = cleaned - previous
            diff_square_sum += delta * delta
        previous = cleaned
    mean_image = sum_image / total
    variance = np_mod.maximum(square_sum / total - mean_image * mean_image, 0.0)
    time_std = np_mod.sqrt(variance)
    diff_sigma = np_mod.sqrt(diff_square_sum / float(count - 1) / 2.0)
    valid = finite_mask & (~sat_mask) & (mean_image >= float(min_dn))
    valid_pixels = int(valid.sum())
    saturated_pixels = int(sat_mask.sum())
    return BatchStatistics(
        frame_count=count,
        shape=(height, width),
        mean_image=mean_image,
        time_std_image=time_std,
        diff_sigma_image=diff_sigma,
        valid_mask=valid,
        saturated_mask=sat_mask,
        valid_pixels=valid_pixels,
        saturated_pixels=saturated_pixels,
        finite_pixels=int(finite_mask.sum()),
        source=source,
    )


@dataclass(frozen=True)
class PointMetrics:
    """Per-point statistics computed from one shared batch (same-batch analysis)."""

    point_id: str
    mean_dn: float
    rms_dn: float
    bn_dn: float  # true Bn bias (median mean DN)
    vn_dn: float  # Vn temporal sigma (median)
    diff_noise_dn: float  # independent differential-noise estimate
    temporal_noise_dn: float
    spatial_rms_dn: float
    effective_pixel_ratio: float
    saturated_ratio: float
    valid_pixels: int
    saturated_pixels: int
    frame_count: int
    nuc_applied: bool
    metrics_source: str
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "point_id": self.point_id,
            "mean_dn": float(self.mean_dn),
            "rms_dn": float(self.rms_dn),
            "bn_dn": float(self.bn_dn),
            "vn_dn": float(self.vn_dn),
            "diff_noise_dn": float(self.diff_noise_dn),
            "temporal_noise_dn": float(self.temporal_noise_dn),
            "spatial_rms_dn": float(self.spatial_rms_dn),
            "effective_pixel_ratio": float(self.effective_pixel_ratio),
            "saturated_ratio": float(self.saturated_ratio),
            "valid_pixels": int(self.valid_pixels),
            "saturated_pixels": int(self.saturated_pixels),
            "frame_count": int(self.frame_count),
            "nuc_applied": bool(self.nuc_applied),
            "metrics_source": self.metrics_source,
        }


def two_point_nuc(high_mean: Any, low_mean: Any, valid_mask: Any) -> tuple[Any, Any, dict[str, Any]]:
    """Classic two-point K/B from 35 °C / 20 °C mean images.

    ``K = mean(high - low) / (high - low)`` per pixel, ``B = mean(low) - K·low`` so the
    corrected scene keeps the global low/high means while removing pixel gain/offset FPN.
    Pixels with a non-positive response difference get ``K=1, B=0`` and are counted.
    """
    np_mod = _require_numpy()
    high = np_mod.asarray(high_mean, dtype="float64")
    low = np_mod.asarray(low_mean, dtype="float64")
    if high.shape != low.shape:
        raise DriftBatchMismatch(f"高/低温均值图形状不一致: {high.shape} vs {low.shape}")
    mask = np_mod.asarray(valid_mask, dtype=bool) if valid_mask is not None else np_mod.ones(high.shape, dtype=bool)
    delta = high - low
    usable = mask & np_mod.isfinite(delta) & (np_mod.abs(delta) > 1e-6)
    if not bool(usable.any()):
        raise DriftCalibrationError("两点标定失败：没有可用的高/低温响应像元")
    global_delta = float(delta[usable].mean())
    if abs(global_delta) < 1e-9:
        raise DriftCalibrationError("两点标定失败：高/低温全局均值差为 0")
    k = np_mod.ones(high.shape, dtype="float64")
    k[usable] = global_delta / delta[usable]
    # Guard pathological gains so a single hot/dead pixel cannot dominate monitoring.
    k = np_mod.clip(k, 0.1, 10.0)
    b = float(low[usable].mean()) - k * low
    stats = {
        "k_mean": float(k[usable].mean()),
        "k_std": float(k[usable].std()),
        "b_mean": float(b[usable].mean()),
        "b_std": float(b[usable].std()),
        "usable_pixels": int(usable.sum()),
        "clamped_pixels": int((~usable).sum()),
        "global_delta_dn": global_delta,
    }
    return k, b, stats


def metrics_for_point(
    stats: BatchStatistics,
    point: DriftWorkPoint,
    nuc: tuple[Any, Any] | None = None,
) -> PointMetrics:
    """Reduce shared batch statistics to one work point (NUC applied, bounded memory)."""
    np_mod = _require_numpy()
    valid = stats.valid_mask
    if not bool(valid.any()):
        raise DriftBatchMismatch(f"工作点 {point.point_id} 没有有效像元（全部饱和/非有限）")
    mean_image = stats.mean_image
    time_image = stats.time_std_image
    diff_image = stats.diff_sigma_image
    applied = nuc is not None
    if nuc is not None:
        k, b = nuc
        k_array = np_mod.asarray(k, dtype="float64")
        b_array = np_mod.asarray(b, dtype="float64")
        if k_array.shape != mean_image.shape or b_array.shape != mean_image.shape:
            raise DriftBatchMismatch(
                f"工作点 {point.point_id} 的 K/B 形状 {k_array.shape} 与批次 {mean_image.shape} 不一致"
            )
        mean_image = mean_image * k_array + b_array
        scale = np_mod.abs(k_array)
        time_image = time_image * scale
        diff_image = diff_image * scale
    mean_dn = float(mean_image[valid].mean())
    vn_dn = float(np_mod.median(time_image[valid]))
    bn_dn = float(np_mod.median(mean_image[valid]))  # true Bn bias
    diff_noise_dn = float(np_mod.median(diff_image[valid]))
    spatial = float(np_mod.std(mean_image[valid]))
    return PointMetrics(
        point_id=point.point_id,
        mean_dn=mean_dn,
        rms_dn=vn_dn,
        bn_dn=bn_dn,
        vn_dn=vn_dn,
        diff_noise_dn=diff_noise_dn,
        temporal_noise_dn=vn_dn,
        spatial_rms_dn=spatial,
        effective_pixel_ratio=float(valid.sum()) / float(valid.size),
        saturated_ratio=stats.saturated_ratio,
        valid_pixels=int(valid.sum()),
        saturated_pixels=int(stats.saturated_pixels),
        frame_count=int(stats.frame_count),
        nuc_applied=applied,
        metrics_source="independent_temporal_diff",
    )


def analyze_same_batch(
    frames: Any,
    points: Sequence[DriftWorkPoint],
    *,
    nuc_by_point: Mapping[str, tuple[Any, Any]] | None = None,
    saturation_dn: float = 65000.0,
    source: str = "",
) -> tuple[list[PointMetrics], BatchStatistics]:
    """Analyze one batch for every requested point with a single streaming pass."""
    stats = batch_statistics(frames, saturation_dn=saturation_dn, source=source)
    nuc_by_point = nuc_by_point or {}
    rows = [metrics_for_point(stats, point, nuc_by_point.get(point.point_id)) for point in points]
    return rows, stats




# --------------------------------------------------------------------------- clock


class ServiceClock:
    """Monotonic clock used by the offline service (no Qt, no station requirement)."""

    source = "wall"
    reason = ""

    def monotonic(self) -> float:  # pragma: no cover - overridden
        raise NotImplementedError

    def sleep(self, seconds: float) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class VirtualClock(ServiceClock):
    """Deterministic clock: sleeping advances virtual time instantly."""

    source = "virtual"

    def __init__(self, start: float = 0.0, *, reason: str = "plan_virtual") -> None:
        self._value = float(start)
        self.reason = reason

    def monotonic(self) -> float:
        return self._value

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._value += float(seconds)

    def advance(self, seconds: float) -> None:
        self.sleep(seconds)

    def advance_to(self, value: float) -> None:
        self._value = max(self._value, float(value))


class WallClock(ServiceClock):
    """Real monotonic clock; sleeping releases the CPU for the requested duration."""

    source = "wall"

    def __init__(self, *, reason: str = "plan_wall") -> None:
        self.reason = reason

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(min(float(seconds), 0.25))


def _ctx_clock_is_injected(ctx: Any) -> bool:
    """``True`` when a RunContext carries a non-default clock callable."""
    if ctx is None:
        return False
    clock = getattr(ctx, "clock", None)
    if clock is None:
        return False
    name = getattr(clock, "__name__", "")
    return name not in {"_default_clock", "monotonic"}


def build_service_clock(plan: DriftPlan, *, session: Any = None, ctx: Any = None) -> ServiceClock:
    """Resolve the clock and keep its provenance explicit (never silently virtual on HW)."""
    mode = str(getattr(session, "mode", "") or "")
    strict = bool(getattr(session, "strict_hardware", False)) or mode == "hardware"
    requested = str(plan.clock_source or "auto")
    if requested == "virtual":
        if strict:
            raise DriftConfigError("真实硬件模式禁止使用 virtual 时钟；请改用 wall 并如实记录时间")
        return VirtualClock(reason="plan_virtual")
    if requested == "wall":
        return WallClock(reason="plan_wall")
    # Strict hardware always wins over an injected virtual session clock: a real run
    # must never claim virtual provenance, even if a test injected one by mistake.
    if strict:
        return WallClock(reason="strict_hardware_auto")
    if session is not None:
        source = str(getattr(session, "clock_source", "") or "")
        if source == "virtual":
            return VirtualClock(reason="session_clock_virtual")
        if source == "wall":
            return WallClock(reason="session_clock_wall")
    if ctx is not None:
        if _ctx_clock_is_injected(ctx):
            return VirtualClock(reason="ctx_clock_injected")
        return WallClock(reason="ctx_clock_default")
    return VirtualClock(reason="offline_no_session")


# --------------------------------------------------------------------------- evidence


@dataclass(frozen=True)
class PowerEvidence:
    confirmed: bool
    source: str
    enabled: bool | None = None
    voltage_v: float | None = None
    current_a: float | None = None
    channel: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmed": bool(self.confirmed),
            "source": self.source,
            "enabled": self.enabled,
            "voltage_v": self.voltage_v,
            "current_a": self.current_a,
            "channel": self.channel,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class TemperatureEvidence:
    target_c: float
    actual_c: float
    stable: bool
    source: str
    tolerance_c: float = 0.1
    spread_c: float = 0.0
    detail: str = ""
    points: tuple[float, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_c": float(self.target_c),
            "actual_c": float(self.actual_c),
            "stable": bool(self.stable),
            "source": self.source,
            "tolerance_c": float(self.tolerance_c),
            "spread_c": float(self.spread_c),
            "detail": self.detail,
            "points": [float(value) for value in self.points],
        }


@dataclass(frozen=True)
class BatchEvidence:
    """One acquired RAW batch plus the provenance needed for the journal."""

    frames: Any
    batch_ref: str = ""
    source: str = ""
    frames_count: int | None = None
    shape: tuple[int, ...] = ()
    pixel_inverted: bool | None = None
    mean_dn_hint: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_ref": self.batch_ref,
            "source": self.source,
            "frames_count": self.frames_count,
            "shape": list(self.shape),
            "pixel_inverted": self.pixel_inverted,
            "mean_dn_hint": self.mean_dn_hint,
        }


@dataclass
class DriftHooks:
    """Station/simulation seams.  ``None`` means the offline deterministic default."""

    confirm_power: Callable[[DriftWorkPoint, DriftPlan, Any], PowerEvidence] | None = None
    set_temperature: Callable[[float, DriftPlan, Any], TemperatureEvidence] | None = None
    read_temperature: Callable[[float, DriftPlan, Any], TemperatureEvidence] | None = None
    acquire: Callable[[DriftWorkPoint, DriftPlan, int, Any], BatchEvidence] | None = None
    analyze: Callable[[Any, Sequence[DriftWorkPoint], DriftPlan, Any], list[PointMetrics]] | None = None
    write_text: Callable[[Path, str], None] | None = None
    source: str = "simulation"


# --------------------------------------------------------------------------- journal


class DriftJournal:
    """Single JSON journal rewritten atomically on every committed point.

    Rewriting the whole (small, summary-only) document is what makes a per-point commit
    atomic without a second write-ahead log: a crash leaves either the previous or the
    new complete document, never a torn row.
    """

    def __init__(
        self,
        path: Path,
        plan: DriftPlan,
        *,
        clock_source: str,
        time_base_epoch: float,
        write_text: Callable[[Path, str], None] | None = None,
        now_iso: Callable[[], str] | None = None,
        existing: Mapping[str, Any] | None = None,
    ) -> None:
        self.path = Path(path)
        self.plan = plan
        self.clock_source = clock_source
        self.time_base_epoch = float(time_base_epoch)
        self._write_text = write_text or _atomic_write_text
        self._now_iso = now_iso or _utc_now_iso
        if existing is not None:
            self.data = json.loads(_canonical_json(existing))
        else:
            created = _iso_from_epoch(self.time_base_epoch)
            self.data = {
                "schema": SCHEMA,
                "plan": plan.to_dict(include_runtime=True),
                "plan_fingerprint": plan.fingerprint(),
                "time_base_epoch": self.time_base_epoch,
                "clock_source": clock_source,
                "created_at": created,
                "updated_at": created,
                "state": "idle",
                "phase": "idle",
                "error": "",
                "hold_started_at": "",
                "hold_start_epoch": None,
                "next_slot": 0,
                "rows": [],
                "calibration_rows": [],
                "missed": [],
                "events": [],
                "notes": [],
                "exports": {},
                "calibration_ids": [],
                "paused_total_s": 0.0,
            }

    @classmethod
    def load(cls, path: Path, plan: DriftPlan) -> "DriftJournal":
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise DriftCommitError(f"读取长测日志失败 {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise DriftCommitError(f"长测日志损坏 {path}: {exc}") from exc
        if not isinstance(payload, Mapping) or payload.get("schema") != SCHEMA:
            raise DriftConfigError(f"不是长测日志: {path}")
        journal = cls(
            Path(path),
            plan,
            clock_source=str(payload.get("clock_source") or "wall"),
            time_base_epoch=float(payload.get("time_base_epoch") or 0.0),
            existing=payload,
        )
        stored = str(payload.get("plan_fingerprint") or "")
        if stored and stored != plan.fingerprint():
            raise DriftConfigError(
                "长测日志的配方/计划指纹与当前计划不一致，拒绝恢复（不会覆盖已有结果）"
            )
        return journal

    @property
    def rows(self) -> list[dict[str, Any]]:
        rows = self.data.get("rows")
        return rows if isinstance(rows, list) else []

    @property
    def calibration_rows(self) -> list[dict[str, Any]]:
        rows = self.data.get("calibration_rows")
        return rows if isinstance(rows, list) else []

    @property
    def missed(self) -> list[dict[str, Any]]:
        rows = self.data.get("missed")
        return rows if isinstance(rows, list) else []

    @property
    def events(self) -> list[dict[str, Any]]:
        rows = self.data.get("events")
        return rows if isinstance(rows, list) else []

    @property
    def notes(self) -> list[dict[str, Any]]:
        rows = self.data.get("notes")
        return rows if isinstance(rows, list) else []

    @property
    def next_slot(self) -> int:
        return max(0, _as_int(self.data.get("next_slot"), 0))

    def set_state(self, state: str, *, phase: str | None = None, error: str = "") -> None:
        self.data["state"] = str(state)
        if phase is not None:
            self.data["phase"] = str(phase)
        if error or state in {"finished", "failed", "stopped"}:
            self.data["error"] = str(error)
        self.save()

    def set_hold_start(self, epoch: float) -> None:
        self.data["hold_start_epoch"] = float(epoch)
        self.data["hold_started_at"] = _iso_from_epoch(epoch)
        self.save()

    def append_point_row(self, row: Mapping[str, Any]) -> None:
        # Deliberately does NOT advance ``next_slot``: a slot with several work points is
        # only finished after every point has a row.  A crash in the middle leaves
        # ``next_slot`` on that slot so resume can record the missing points explicitly.
        self.rows.append(_jsonable(dict(row)))
        self.save()

    def finish_slot(self, slot_index: int) -> None:
        """Mark one slot complete after every planned point has a committed/missed row."""
        slot = int(slot_index)
        if slot < 0:
            return
        self.data["next_slot"] = max(self.next_slot, slot + 1)
        self.save()

    def rows_for_slot(self, slot_index: int) -> list[dict[str, Any]]:
        slot = int(slot_index)
        return [row for row in self.rows if _as_int(row.get("slot_index"), -1) == slot]

    def append_calibration_row(self, row: Mapping[str, Any]) -> None:
        self.calibration_rows.append(_jsonable(dict(row)))
        self.save()

    def record_missed(self, slot_index: int, reason: str, *, at: str = "") -> None:
        slot = int(slot_index)
        if any(_as_int(item.get("slot_index"), -1) == slot for item in self.missed):
            return
        self.missed.append(
            {
                "slot_index": slot,
                "reason": str(reason or "missed"),
                "at": at or self._now_iso(),
            }
        )
        self.data["next_slot"] = max(self.next_slot, slot + 1)
        self.save()

    def event(self, message: str, *, level: str = "info", phase: str = "", slot_index: int = -1) -> None:
        at = self._now_iso()
        item = {
            "at": at,
            "level": str(level),
            "message": str(message),
            "phase": str(phase or self.data.get("phase") or ""),
            "slot_index": int(slot_index),
        }
        limit = max(10, int(self.plan.max_log_lines))
        self.events.append(item)
        if len(self.events) > limit:
            del self.events[: len(self.events) - limit]
        note = {"at": at, "level": item["level"], "message": item["message"]}
        self.notes.append(note)
        if len(self.notes) > limit:
            del self.notes[: len(self.notes) - limit]

    def set_exports(self, exports: Mapping[str, Any]) -> None:
        self.data["exports"] = {str(k): str(v) for k, v in exports.items()}
        self.save()

    def set_paused_total(self, seconds: float) -> None:
        self.data["paused_total_s"] = max(0.0, float(seconds))

    def save(self) -> None:
        self.data["updated_at"] = self._now_iso()
        try:
            self._write_text(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))
        except OSError as exc:
            raise DriftCommitError(f"原子提交长测日志失败 {self.path}: {exc}") from exc


# --------------------------------------------------------------------------- calibration index


class CalibrationIndex:
    """Per-work-point K/B + independent Bₙ records, atomically persisted."""

    def __init__(
        self,
        path: Path,
        plan: DriftPlan,
        *,
        write_text: Callable[[Path, str], None] | None = None,
        now_iso: Callable[[], str] | None = None,
    ) -> None:
        self.path = Path(path)
        self.plan = plan
        self._write_text = write_text or _atomic_write_text
        self._now_iso = now_iso or _utc_now_iso
        self.records: list[dict[str, Any]] = []
        self.updated_at = ""
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                raise DriftCommitError(f"读取标定索引失败 {self.path}: {exc}") from exc
            if isinstance(payload, Mapping):
                stored = payload.get("records")
                if isinstance(stored, list):
                    self.records = [dict(item) for item in stored if isinstance(item, Mapping)]
                self.updated_at = str(payload.get("updated_at") or "")

    def find(self, point: DriftWorkPoint) -> dict[str, Any] | None:
        key = point.calibration_key(self.plan)
        for record in self.records:
            if str(record.get("calibration_key") or "") == key:
                return record
        return None

    def require(self, points: Sequence[DriftWorkPoint]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        missing: list[str] = []
        failed: list[str] = []
        for point in points:
            record = self.find(point)
            if record is None:
                missing.append(point.point_id)
                continue
            if _as_bool(record.get("bn_passed"), False) is not True:
                failed.append(point.point_id)
                continue
            found.append(record)
        if missing or failed:
            detail = []
            if missing:
                detail.append(f"缺少标定: {', '.join(missing)}")
            if failed:
                detail.append(f"独立 Bₙ 验证未通过: {', '.join(failed)}")
            raise DriftCalibrationError("；".join(detail))
        return found

    def record(self, record: Mapping[str, Any]) -> None:
        item = _jsonable(dict(record))
        key = str(item.get("calibration_key") or "")
        calibration_id = str(item.get("calibration_id") or "")
        self.records = [
            existing
            for existing in self.records
            if str(existing.get("calibration_key") or "") != key
            and str(existing.get("calibration_id") or "") != calibration_id
        ]
        self.records.append(item)
        self.updated_at = self._now_iso()
        self.save()

    def save(self) -> None:
        payload = {
            "schema": CALIBRATION_INDEX_SCHEMA,
            "recipe_id": self.plan.recipe_id,
            "recipe_version": self.plan.recipe_version,
            "plan_fingerprint": self.plan.fingerprint(),
            "updated_at": self.updated_at or _utc_now_iso(),
            "records": self.records,
        }
        try:
            self._write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError as exc:
            raise DriftCommitError(f"原子提交标定索引失败 {self.path}: {exc}") from exc


# --------------------------------------------------------------------------- status


@dataclass(frozen=True)
class DriftStatus:
    state: str
    phase: str
    message: str
    point_id: str = ""
    group: str = ""
    slot_index: int = 0
    slot_count: int = 0
    elapsed_s: float = 0.0
    active_s: float = 0.0
    paused_s: float = 0.0
    budget_s: float = 0.0
    remaining_s: float = 0.0
    coverage_s: float = 0.0
    sampled_until_s: float = 0.0
    completion_note: str = ""
    missed_slots: int = 0
    committed_points: int = 0
    last_committed: str = ""
    clock_source: str = ""
    power_ok: bool | None = None
    calibration_ids: tuple[str, ...] = ()
    output_dir: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {field_name: _jsonable(getattr(self, field_name)) for field_name in self.__dataclass_fields__}


@dataclass(frozen=True)
class DriftRunResult:
    state: str
    phase: str
    error: str = ""
    committed_points: int = 0
    missed_slots: int = 0
    slot_count: int = 0
    elapsed_s: float = 0.0
    coverage_s: float = 0.0
    sampled_until_s: float = 0.0
    completion_note: str = ""
    clock_source: str = ""
    calibration_ids: tuple[str, ...] = ()
    exports: dict[str, str] = field(default_factory=dict)
    output_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {field_name: _jsonable(getattr(self, field_name)) for field_name in self.__dataclass_fields__}




# --------------------------------------------------------------------------- service


class DriftService:
    """One long-run drift session: preflight → calibration → 5 h slots → export."""

    def __init__(
        self,
        plan: DriftPlan,
        *,
        session: Any = None,
        output_dir: str | Path | None = None,
        hooks: DriftHooks | None = None,
        clock: ServiceClock | None = None,
        ctx: Any = None,
        create_run_subdir: bool = True,
        resume: bool = True,
    ) -> None:
        self.plan = plan.normalized()
        self.session = session
        self.hooks = hooks or DriftHooks()
        self._ctx = ctx
        base = Path(output_dir or self.plan.output_dir or "output")
        self.base_output_dir = base
        self.create_run_subdir = bool(create_run_subdir)
        self.output_dir = unique_run_dir(base) if create_run_subdir else base
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if session is not None and bool(getattr(session, "strict_hardware", False)):
            missing = [
                name
                for name in ("confirm_power", "set_temperature", "read_temperature", "acquire")
                if getattr(self.hooks, name) is None
            ]
            if missing:
                raise DriftConfigError(
                    "真实硬件模式禁止仿真回退，缺少工位钩子: " + ", ".join(missing)
                )
        self.session_clock_source = self._resolve_clock_source(ctx)
        self.clock = clock or build_service_clock(self.plan, session=session, ctx=ctx)
        self._ctx_clock_authoritative = bool(
            ctx is not None
            and self.session_clock_source == "virtual"
            and _ctx_clock_is_injected(ctx)
        )
        self.clock_source = (
            "virtual"
            if self._ctx_clock_authoritative
            else str(self.clock.source)
        )
        self._lock = threading.RLock()
        self._pause_cond = threading.Condition(self._lock)
        self._run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_requested = False
        self._paused_active = False
        self._paused_total = 0.0
        self._state = "idle"
        self._phase = "idle"
        self._message = ""
        self._error = ""
        self._power_ok: bool | None = None
        self._current: dict[str, Any] = {}
        self._preflight: dict[str, Any] = {}
        self._last_mean_image: Any = None
        self._last_rms_image: Any = None
        self._last_batch_ref = ""
        self._pixel_inverted: bool | None = None
        self._metrics_source = "independent_temporal_diff"
        self._consecutive_failures = 0
        self._paused_since_epoch: float | None = None
        self._stage_stats: dict[str, dict[str, tuple[BatchEvidence, BatchStatistics, list[PointMetrics]]]] = {}
        self._stage_epochs: dict[str, float] = {}
        self._bn_hold_interval_s = 0.0
        self._maps: "OrderedDict[str, tuple[Any, Any]]" = OrderedDict()
        self._map_masks: "OrderedDict[str, Any]" = OrderedDict()
        self._export_paths: dict[str, str] = {}
        self._thread: threading.Thread | None = None
        self._journal: DriftJournal | None = None
        self._calibration_index: CalibrationIndex | None = None
        self._rows: deque[dict[str, Any]] = deque(maxlen=max(1, int(self.plan.max_rows_in_memory)))
        self._time_base_epoch = 0.0
        self._next_slot = 0
        self._hold_start_epoch: float | None = None
        self._calibration_ids: list[str] = []
        self._load_existing(resume=resume)
        self._time_base_epoch = self._initial_time_base()
        if self._journal is not None:
            self._journal._now_iso = lambda: self._iso(self._ctx)

    # -- construction / recovery ------------------------------------------
    def _resolve_clock_source(self, ctx: Any) -> str:
        strict = bool(getattr(self.session, "strict_hardware", False)) if self.session is not None else False
        if strict:
            if str(self.plan.clock_source) == "virtual":
                raise DriftConfigError("真实硬件模式禁止 virtual 时钟：长测必须使用 wall 时钟")
            return "wall"
        if ctx is not None:
            if self.plan.clock_source == "virtual":
                if strict:
                    raise DriftConfigError("真实硬件模式禁止 virtual 时钟：长测必须使用 wall 时钟")
                return "virtual"
            if self.plan.clock_source == "wall":
                return "wall"
            if self.session is not None:
                reported = str(getattr(self.session, "clock_source", "wall") or "wall")
                if reported == "virtual" or _ctx_clock_is_injected(ctx):
                    return "virtual"
                return "wall"
            if _ctx_clock_is_injected(ctx):
                return "virtual"
            return "wall"
        return build_service_clock(self.plan, session=self.session, ctx=None).source

    def _load_existing(self, *, resume: bool) -> None:
        journal_path = self.output_dir / JOURNAL_NAME
        index_path = self.output_dir / CALIBRATION_NAME
        self._calibration_index = CalibrationIndex(
            index_path,
            self.plan,
            write_text=self.hooks.write_text,
            now_iso=lambda: self._iso(self._ctx),
        )
        if not journal_path.exists():
            return
        if not resume:
            raise DriftConfigError(f"输出目录已存在长测日志且 resume=False: {journal_path}")
        journal = DriftJournal.load(journal_path, self.plan)
        self._journal = journal
        self._state = str(journal.data.get("state") or "idle")
        self._phase = str(journal.data.get("phase") or "idle")
        self._error = str(journal.data.get("error") or "")
        self._next_slot = journal.next_slot
        hold_start = journal.data.get("hold_start_epoch")
        self._hold_start_epoch = None if hold_start is None else float(hold_start)
        self._paused_total = max(0.0, _as_float(journal.data.get("paused_total_s"), 0.0) or 0.0)
        self._rows.extend(journal.rows[-self._rows.maxlen :])
        self._calibration_ids = [
            str(value) for value in _as_sequence(journal.data.get("calibration_ids")) if str(value)
        ]
        self._export_paths = {
            str(key): str(value) for key, value in _as_dict(journal.data.get("exports")).items()
        }

    def _initial_time_base(self) -> float:
        if self._journal is not None:
            base = float(self._journal.time_base_epoch)
            if self.clock_source == "virtual":
                last_epoch = max(
                    (_as_float(row.get("sampled_epoch"), 0.0) or 0.0 for row in self._journal.rows),
                    default=0.0,
                )
                if last_epoch > 0:
                    return last_epoch - self.clock.monotonic()
            return base
        if self.clock_source == "virtual":
            try:
                origin = datetime.fromisoformat(str(self.plan.virtual_epoch).replace("Z", "+00:00"))
                if origin.tzinfo is None:
                    origin = origin.replace(tzinfo=timezone.utc)
                epoch = origin.timestamp()
            except ValueError as exc:
                raise DriftConfigError(f"virtual_epoch 非法: {self.plan.virtual_epoch!r}") from exc
            return epoch - self._now(self._ctx)
        return time.time() - self._now(self._ctx)

    @classmethod
    def resume_from(
        cls,
        journal_path: str | Path,
        *,
        session: Any = None,
        hooks: DriftHooks | None = None,
        ctx: Any = None,
    ) -> "DriftService":
        path = Path(journal_path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DriftConfigError(f"无法读取长测日志 {path}: {exc}") from exc
        if not isinstance(payload, Mapping) or not isinstance(payload.get("plan"), Mapping):
            raise DriftConfigError(f"长测日志缺少计划: {path}")
        plan = DriftPlan.from_dict(payload["plan"])
        plan = replace(plan, output_dir=str(path.parent))
        return cls(
            plan,
            session=session,
            hooks=hooks,
            output_dir=path.parent,
            ctx=ctx,
            create_run_subdir=False,
            resume=True,
        )

    # -- clock / provenance ------------------------------------------------
    @property
    def clock_is_virtual(self) -> bool:
        return self.clock_source == "virtual"

    def _now(self, ctx: Any = None) -> float:
        # A service-owned virtual clock keeps its own timeline even when the engine ctx
        # carries an unlabelled wall clock; hardware runs never take this branch.
        if self.clock_is_virtual and not self._ctx_clock_authoritative:
            return self.clock.monotonic()
        if ctx is not None:
            try:
                return float(ctx.now())
            except Exception:  # pragma: no cover - hostile ctx
                return self.clock.monotonic()
        return self.clock.monotonic()

    def _epoch(self, ctx: Any = None) -> float:
        return self._time_base_epoch + self._now(ctx)

    def _iso(self, ctx: Any = None) -> str:
        return _iso_from_epoch(self._epoch(ctx))

    def _elapsed(self, ctx: Any = None) -> float:
        if self._hold_start_epoch is None:
            return 0.0
        return max(0.0, self._epoch(ctx) - float(self._hold_start_epoch))

    # -- state --------------------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    @property
    def journal(self) -> DriftJournal:
        self._ensure_runtime()
        assert self._journal is not None
        return self._journal

    @property
    def calibration_index(self) -> CalibrationIndex:
        if self._calibration_index is None:
            self._calibration_index = CalibrationIndex(
                self.output_dir / CALIBRATION_NAME, self.plan, write_text=self.hooks.write_text
            )
        return self._calibration_index

    def _ensure_runtime(self) -> None:
        with self._lock:
            if self._journal is not None:
                return
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self._journal = DriftJournal(
                self.output_dir / JOURNAL_NAME,
                self.plan,
                clock_source=self.clock_source,
                time_base_epoch=self._time_base_epoch,
                write_text=self.hooks.write_text,
                now_iso=lambda: self._iso(self._ctx),
            )
            self._journal.event(
                f"创建长测运行目录 clock_source={self.clock_source} ({getattr(self.clock, 'reason', '')})",
                phase=self._phase,
            )
            self._journal.save()
            if self._calibration_index is None:
                self._calibration_index = CalibrationIndex(
                    self.output_dir / CALIBRATION_NAME,
                    self.plan,
                    write_text=self.hooks.write_text,
                    now_iso=lambda: self._iso(self._ctx),
                )

    def _set_state(
        self,
        state: str,
        *,
        phase: str | None = None,
        message: str = "",
        error: str = "",
    ) -> None:
        with self._lock:
            self._state = str(state)
            if phase is not None:
                self._phase = str(phase)
            if message:
                self._message = str(message)
            if error or state in {"failed", "finished", "stopped"}:
                self._error = str(error)
            if self._journal is not None:
                if message:
                    self._journal.event(
                        message, level="error" if state == "failed" else "info", phase=self._phase
                    )
                self._journal.set_state(self._state, phase=self._phase, error=self._error)

    def _set_current(self, point: DriftWorkPoint | None = None, group: str = "", *, slot: int | None = None) -> None:
        if point is not None:
            self._current = {
                "point_id": point.point_id,
                "temperature_c": float(point.temperature_c),
                "gpol_v": float(point.gpol_v),
                "integration_us": int(point.integration_us),
                "frames": int(point.resolved_frames(self.plan)),
                "group": group or self.plan.group_of(point),
            }
        if slot is not None:
            self._current["slot_index"] = int(slot)

    def log(self, message: str, *, level: str = "info", slot_index: int = -1, ctx: Any = None) -> None:
        with self._lock:
            if self._journal is not None:
                self._journal.event(message, level=level, phase=self._phase, slot_index=slot_index)
                self._journal.save()
            if ctx is not None:
                try:
                    ctx.log(f"[drift] {message}")
                except Exception:  # pragma: no cover - ctx is duck-typed
                    pass

    def status(self, ctx: Any = None) -> DriftStatus:
        if ctx is None:
            ctx = self._ctx
        elapsed = self._elapsed(ctx)
        budget = float(self.plan.duration_s)
        slot_count = int(self.plan.slot_count)
        coverage = slot_count * float(self.plan.slot_s)
        sampled_until = max(0.0, (slot_count - 1) * float(self.plan.slot_s)) if slot_count else 0.0
        completion_note = (
            f"最后一槽截止 {sampled_until:g}s，槽覆盖 {coverage:g}s，预算 {budget:g}s；"
            "完成判据为全部槽已提交/补记，而非等到预算末尾"
        )
        missed = len(self._journal.missed) if self._journal is not None else 0
        last = ""
        if self._journal is not None and self._journal.rows:
            last = str(self._journal.rows[-1].get("sampled_at") or "")
        return DriftStatus(
            state=self._state,
            phase=self._phase,
            message=self._message,
            point_id=str(self._current.get("point_id") or ""),
            group=str(self._current.get("group") or ""),
            slot_index=max(int(self._current.get("slot_index") or 0), self._next_slot - 1, 0),
            slot_count=slot_count,
            elapsed_s=elapsed,
            active_s=max(0.0, elapsed - self._paused_total),
            paused_s=self._paused_total,
            budget_s=budget,
            remaining_s=max(0.0, budget - elapsed),
            coverage_s=coverage,
            sampled_until_s=sampled_until,
            completion_note=completion_note,
            missed_slots=missed,
            committed_points=sum(
                1 for row in (self._journal.rows if self._journal is not None else ()) if row.get("status") == "committed"
            ),
            last_committed=last,
            clock_source=self.clock_source,
            power_ok=self._power_ok,
            calibration_ids=tuple(self._calibration_ids),
            output_dir=str(self.output_dir),
            error=self._error,
        )

    # -- operator controls --------------------------------------------------
    def pause(self, reason: str = "操作员暂停长测") -> bool:
        with self._lock:
            if self._state in {"finished", "failed", "stopped", "idle"}:
                return False
            self._pause_requested = True
            self._message = f"暂停请求：{reason or '操作员暂停'}"
            ctx = self._ctx
        with self._pause_cond:
            self._pause_cond.notify_all()
        if ctx is not None:
            try:
                ctx.request_pause(reason)
            except Exception:  # pragma: no cover - ctx is duck-typed
                pass
        return True

    def resume(self) -> bool:
        with self._lock:
            was = self._pause_requested or self._paused_active
            self._pause_requested = False
            self._paused_active = False
            self._message = "已恢复长测"
            ctx = self._ctx
        with self._pause_cond:
            self._pause_cond.notify_all()
        if ctx is not None:
            try:
                ctx.resume()
            except Exception:  # pragma: no cover
                pass
        return was

    def request_stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._state = "stopping"
            self._message = "收到停止请求，将在安全边界收尾"
            ctx = self._ctx
        with self._pause_cond:
            self._pause_cond.notify_all()
        if ctx is not None:
            try:
                ctx.request_cancel()
            except Exception:  # pragma: no cover
                pass

    def start(self, ctx: Any = None) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            raise DriftStateError("长测服务已在运行")
        if ctx is not None:
            self._ctx = ctx
        self._thread = threading.Thread(target=self._thread_main, name="ir-drift-service", daemon=True)
        self._thread.start()
        return self._thread

    def _thread_main(self) -> None:
        try:
            self.run(self._ctx)
        except BaseException:  # pragma: no cover - surfaced through status/journal
            pass

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _raise_if_stopped(self, ctx: Any = None) -> None:
        if self._stop_event.is_set() or (ctx is not None and bool(ctx.is_stopped())):
            raise DriftStopped("长测已取消")

    def _pause_gate(self, ctx: Any = None) -> None:
        self._raise_if_stopped(ctx)
        if ctx is not None:
            before = self._epoch(ctx)
            try:
                ok = bool(ctx.wait_while_paused())
            except Exception:  # pragma: no cover - hostile ctx
                ok = True
            after = self._epoch(ctx)
            if after > before:
                self._paused_total += after - before
            if not ok:
                raise DriftStopped("长测已取消")
            self._raise_if_stopped(ctx)
            return
        if not self._pause_requested:
            return
        start = self.clock.monotonic()
        with self._pause_cond:
            self._paused_active = True
            while self._pause_requested and not self._stop_event.is_set():
                self._pause_cond.wait(0.05)
            self._paused_active = False
        self._paused_total += max(0.0, self.clock.monotonic() - start)
        self._raise_if_stopped(None)

    def _wait_until(self, deadline_epoch: float, ctx: Any = None) -> None:
        step = 1.0 if self.clock_is_virtual else 0.2
        while True:
            self._pause_gate(ctx)
            remaining = float(deadline_epoch) - self._epoch(ctx)
            if remaining <= 1e-6:
                return
            chunk = min(remaining, step)
            if ctx is not None and (
                not self.clock_is_virtual or self._ctx_clock_authoritative
            ):
                if not bool(ctx.wait_ms(chunk * 1000.0)):
                    raise DriftStopped("长测已取消")
            else:
                self.clock.sleep(chunk)

    # -- default (offline) device hooks -------------------------------------
    def _default_acquire(self, point: DriftWorkPoint, slot: int) -> BatchEvidence:
        np_mod = _require_numpy()
        frames = point.resolved_frames(self.plan)
        discard = point.resolved_discard(self.plan)
        height = int(point.height or _as_int(_as_dict(self.plan.capture).get("height"), 48))
        width = int(point.width or _as_int(_as_dict(self.plan.capture).get("width"), 64))
        sigma = float(point.noise_sigma_dn)
        tag = int(slot)
        seed = int(point.seed or 0) ^ int(_sha(f"{point.point_id}:{tag}", 8), 16)
        rng_point = np_mod.random.default_rng(seed)
        fpn = rng_point.normal(0.0, sigma * 0.35, (height, width))
        scene = float(point.mean_dn)
        if tag == -1:
            scene += 800.0
        elif tag in (-2, -3, -4):
            scene -= 800.0
        elif tag >= 0:
            scene += float(self.plan.drift_limit_dn_per_min) * 0.25 * (tag * float(self.plan.slot_s)) / 60.0
        rng = np_mod.random.default_rng(seed ^ 0x5EED)
        stack = rng.normal(scene, sigma, (frames + discard, height, width)) + fpn
        stack = stack[discard:]
        return BatchEvidence(
            frames=stack.astype("float32", copy=False),
            batch_ref=f"sim_drift_{_sha(point.point_id + str(tag), 8)}",
            source="simulation",
            frames_count=int(stack.shape[0]),
            shape=tuple(int(v) for v in stack.shape),
            pixel_inverted=False,
            mean_dn_hint=float(stack.mean()),
        )

    def _confirm_power(self, point: DriftWorkPoint, ctx: Any = None) -> PowerEvidence:
        hook = self.hooks.confirm_power
        if hook is not None:
            evidence = hook(point, self.plan, ctx)
            if evidence is None:
                evidence = PowerEvidence(True, "simulation_hook_none", True, 12.0, 0.5, detail="hook returned None")
        else:
            evidence = PowerEvidence(True, "simulation", True, 12.0, 0.5, detail="离线服务未接工位，按仿真供电记录")
        confirmed = bool(evidence.confirmed)
        detail = evidence.detail
        if confirmed and str(evidence.source) == "cache" and self.plan.power_allow_cache_source is False:
            confirmed = False
            detail = "只读供电来源为 cache，计划禁止 cache 作为证据"
        if confirmed and float(self.plan.power_min_voltage_v) > 0:
            voltage = _as_float(evidence.voltage_v, 0.0) or 0.0
            if voltage < float(self.plan.power_min_voltage_v):
                confirmed = False
                detail = f"电压 {voltage:g}V < 要求 {self.plan.power_min_voltage_v:g}V"
        if confirmed and float(self.plan.power_min_current_a) > 0:
            current = _as_float(evidence.current_a, 0.0) or 0.0
            if current < float(self.plan.power_min_current_a):
                confirmed = False
                detail = f"电流 {current:g}A < 要求 {self.plan.power_min_current_a:g}A"
        self._power_ok = confirmed
        return replace(evidence, confirmed=confirmed, detail=detail)

    def _default_temperature(self, target: float, *, source: str = "simulation") -> TemperatureEvidence:
        return TemperatureEvidence(
            target_c=float(target),
            actual_c=float(target),
            stable=True,
            source=source,
            tolerance_c=float(self.plan.temp_setpoint_tolerance_c),
            spread_c=0.0,
        )

    def _read_temperature(self, target: float, ctx: Any = None) -> TemperatureEvidence:
        hook = self.hooks.read_temperature
        if hook is None:
            return self._default_temperature(target, source="simulation_no_readback")
        return hook(float(target), self.plan, ctx)

    def _settle_temperature(self, target: float, ctx: Any = None, *, soak: bool) -> TemperatureEvidence:
        hook = self.hooks.set_temperature
        last: TemperatureEvidence | None = None
        error = ""
        for attempt in range(max(0, int(self.plan.max_temp_retries)) + 1):
            self._pause_gate(ctx)
            try:
                if hook is not None:
                    evidence = hook(float(target), self.plan, ctx)
                    if evidence is None:
                        evidence = self._default_temperature(target)
                else:
                    evidence = self._default_temperature(target)
                last = evidence
                if evidence.stable and abs(evidence.actual_c - target) <= float(self.plan.temp_setpoint_tolerance_c):
                    break
                error = f"温度未达稳：实际 {evidence.actual_c:g}°C / 目标 {target:g}°C"
            except (DriftStopped, CriticalFaultError):
                raise
            except Exception as exc:
                error = str(exc)
                last = None
            if attempt < int(self.plan.max_temp_retries):
                self.log(f"温度设置重试 {attempt + 1}/{self.plan.max_temp_retries}: {error}", level="warning")
        if last is None or not last.stable or abs(last.actual_c - target) > float(self.plan.temp_setpoint_tolerance_c):
            if self.plan.block_on_temp_unstable:
                raise DriftPreflightError(f"黑体未达稳/未到位: {error or '无读数'}")
            return last or self._default_temperature(target)
        if soak and float(self.plan.preheat_s) > 0:
            self.log(f"预热/浸泡 {self.plan.preheat_s:g}s @ {target:g}°C（clock={self.clock_source}）")
            self._wait_until(self._epoch(ctx) + float(self.plan.preheat_s), ctx)
        return self._confirm_temperature(target, ctx, fallback=last)

    def _confirm_temperature(
        self, target: float, ctx: Any = None, *, fallback: TemperatureEvidence | None = None
    ) -> TemperatureEvidence:
        count = max(1, int(self.plan.temp_stability_points))
        readings: list[float] = []
        source = "simulation_no_readback"
        for index in range(count):
            self._raise_if_stopped(ctx)
            evidence = self._read_temperature(target, ctx)
            readings.append(float(evidence.actual_c))
            source = evidence.source
            if index + 1 < count:
                if ctx is not None and (
                    not self.clock_is_virtual or self._ctx_clock_authoritative
                ):
                    if not bool(ctx.wait_ms(100)):
                        raise DriftStopped("长测已取消")
                elif not self.clock_is_virtual:
                    self.clock.sleep(0.1)
        spread = max(readings) - min(readings) if readings else 0.0
        actual = sum(readings) / len(readings) if readings else float(target)
        stable = spread <= float(self.plan.temp_stability_c) and abs(actual - target) <= float(
            self.plan.temp_setpoint_tolerance_c
        )
        if fallback is not None and source == "simulation_no_readback":
            stable = stable and fallback.stable
        return TemperatureEvidence(
            target_c=float(target),
            actual_c=float(actual),
            stable=bool(stable),
            source=source,
            tolerance_c=float(self.plan.temp_setpoint_tolerance_c),
            spread_c=float(spread),
            detail="" if stable else f"ΔT={spread:g}°C 超过稳定判据 {self.plan.temp_stability_c:g}°C",
            points=tuple(readings),
        )

    # -- acquisition / analysis ---------------------------------------------
    def _validate_batch(self, evidence: BatchEvidence, point: DriftWorkPoint, expected_frames: int) -> BatchEvidence:
        array = _as_frames(evidence.frames)
        count, height, width = (int(value) for value in array.shape)
        label = f"工作点 {point.point_id}"
        if count != int(expected_frames):
            raise DriftBatchMismatch(
                f"{label} 批次帧数错误：期望 {expected_frames}，收到 {count}（疑似错批）"
            )
        if evidence.frames_count is not None and int(evidence.frames_count) != count:
            raise DriftBatchMismatch(
                f"{label} 批次元数据帧数 {evidence.frames_count} 与实际 {count} 不一致（疑似错批）"
            )
        declared = tuple(int(value) for value in evidence.shape or ())
        if declared and declared != (count, height, width):
            raise DriftBatchMismatch(
                f"{label} 批次 shape 元数据 {declared} 与实际 {(count, height, width)} 不一致（疑似错批）"
            )
        if int(point.height) > 0 and int(point.height) != height:
            raise DriftBatchMismatch(f"{label} 批次高度 {height} != 工作点 {point.height}（疑似错批）")
        if int(point.width) > 0 and int(point.width) != width:
            raise DriftBatchMismatch(f"{label} 批次宽度 {width} != 工作点 {point.width}（疑似错批）")
        if evidence.pixel_inverted is not None:
            self._pixel_inverted = bool(evidence.pixel_inverted)
        self._last_batch_ref = str(evidence.batch_ref or "")
        return replace(
            evidence,
            frames=array,
            frames_count=count,
            shape=(count, height, width),
        )

    def _acquire(
        self,
        point: DriftWorkPoint,
        slot: int,
        ctx: Any = None,
        *,
        expected_frames: int | None = None,
    ) -> BatchEvidence:
        frames = int(expected_frames if expected_frames is not None else point.resolved_frames(self.plan))
        hook = self.hooks.acquire
        last_error = ""
        for attempt in range(max(0, int(self.plan.max_batch_retries)) + 1):
            self._pause_gate(ctx)
            self._set_current(point, self.plan.group_of(point), slot=slot if slot >= 0 else None)
            try:
                evidence = hook(point, self.plan, slot, ctx) if hook is not None else self._default_acquire(point, slot)
                if evidence is None:
                    evidence = self._default_acquire(point, slot)
                return self._validate_batch(evidence, point, frames)
            except DriftBatchMismatch:
                raise
            except (DriftStopped, CriticalFaultError):
                raise
            except Exception as exc:
                last_error = str(exc)
                if attempt < int(self.plan.max_batch_retries):
                    self.log(
                        f"采集失败，重试 {attempt + 1}/{self.plan.max_batch_retries}: {last_error}",
                        level="warning",
                        slot_index=max(slot, -1),
                        ctx=ctx,
                    )
        raise DriftError(f"采集失败（已重试 {self.plan.max_batch_retries} 次）: {last_error or '未知错误'}")

    def _reference_stats(self, label: str, group_id: str) -> BatchStatistics | None:
        cached = self._stage_stats.get(label, {}).get(group_id)
        if cached is not None:
            return cached[1]
        loaded = self._load_stage_stats(label, group_id)
        return loaded[1] if loaded is not None else None

    def _nuc_raw_maps(self, point: DriftWorkPoint) -> tuple[Any, Any, float] | None:
        maps = self._nuc_for(point, required=False)
        if maps is None:
            return None
        np_mod = _require_numpy()
        k, b_effective = maps
        k_array = np_mod.asarray(k, dtype="float64")
        b_eff = np_mod.asarray(b_effective, dtype="float64")
        safe_k = np_mod.where(np_mod.abs(k_array) > 1e-12, k_array, 1.0)
        return k_array, -b_eff / safe_k, 0.0

    def _nuc_frames(self, frames: Any, k: Any, b_raw: Any, b_avg: float) -> Any:
        np_mod = _require_numpy()
        raw = np_mod.asarray(frames)
        out = np_mod.empty(raw.shape, dtype="float32")
        for index in range(raw.shape[0]):
            out[index] = (k * (raw[index].astype("float64") - b_raw) + b_avg).astype("float32")
        return out

    def _metrics_extras(
        self,
        evidence: BatchEvidence,
        stats: BatchStatistics,
        points: Sequence[DriftWorkPoint],
        *,
        valid_mask: Any | None = None,
    ) -> dict[str, Any]:
        metrics = _drift_metrics_api()
        if metrics is None or not points:
            return {}
        np_mod = _require_numpy()
        extras: dict[str, Any] = {"metrics_source": "drift_metrics"}
        rows, cols = stats.shape
        valid = np_mod.asarray(stats.valid_mask if valid_mask is None else valid_mask, dtype=bool)
        invalid_mask = (~valid).astype(np_mod.uint8)
        frames = evidence.frames
        try:
            org = metrics.compute_noise3d_dn(
                frames, invalid_mask, rows, cols, frame_count=stats.frame_count, compute_mode=0
            )
            extras["noise3d_org"] = dict(org.get("org_components") or {})
            extras["noise3d_org_total_dn"] = _as_float(
                (org.get("org_components") or {}).get("total_dn"), None
            )
        except Exception as exc:
            extras["noise3d_org_error"] = str(exc)
        point = points[0]
        nuc_maps = self._nuc_raw_maps(point)
        if nuc_maps is not None:
            k_map, b_raw, b_avg = nuc_maps
            try:
                nuc = metrics.compute_noise3d_dn(
                    frames,
                    invalid_mask,
                    rows,
                    cols,
                    frame_count=stats.frame_count,
                    compute_mode=1,
                    k_map=k_map,
                    b_map=b_raw,
                    b_avg=b_avg,
                )
                extras["noise3d_nuc"] = dict(nuc.get("nuc_components") or {})
            except Exception as exc:
                extras["noise3d_nuc_error"] = str(exc)
        vn_map = None
        try:
            vn_result = metrics.estimate_vn_bn(frames, rows, cols, valid_mask=valid)
            vn_map = vn_result.vn_map
            extras["vn_map_bn_dn"] = _as_float(vn_result.bn_dn, None)
        except Exception as exc:
            extras["vn_error"] = str(exc)
        group_id = point.acquisition_key(self.plan)
        high_stats = self._reference_stats("35", group_id)
        low_stats = self._reference_stats("20", group_id)
        netd_map = None
        if vn_map is not None and high_stats is not None and low_stats is not None:
            delta_t = abs(float(self.plan.high_c) - float(self.plan.low_c)) or 15.0
            try:
                netd = metrics.estimate_netd(
                    high_stats.mean_image,
                    low_stats.mean_image,
                    vn_map,
                    rows,
                    cols,
                    delta_t_k=delta_t,
                    valid_mask=valid,
                )
                extras["netd_mk"] = float(netd.netd_mk)
                netd_map = netd.netd_map_mk
            except Exception as exc:
                extras["netd_error"] = str(exc)
        if netd_map is not None and high_stats is not None and low_stats is not None:
            try:
                netd_input = np_mod.where(np_mod.isfinite(netd_map), netd_map, 0.0)
                blind = metrics.find_blind_pixels(
                    np_mod.abs(high_stats.mean_image - low_stats.mean_image),
                    vn_map,
                    netd_input,
                    rows,
                    cols,
                    valid_mask=valid,
                )
                extras["blind"] = {
                    key: blind.get(key)
                    for key in (
                        "iteration_count",
                        "response_bad_count",
                        "noise_bad_count",
                        "netd_bad_count",
                        "total_bad_count",
                        "total_bad_rate",
                        "valid_count",
                        "valid_ratio",
                        "response_mean_dn",
                        "noise_mean_dn",
                        "netd_mean_mk",
                    )
                }
            except Exception as exc:
                extras["blind_error"] = str(exc)
        try:
            org_flicker = metrics.analyze_flicker(
                frames, None, rows, cols, valid_mask=valid
            )
            pre = org_flicker.get("pre") or {}
            post = org_flicker.get("post") or {}
            extras["flicker_org"] = {
                "pre_spatial_flicker_count": (pre.get("spatial") or {}).get("flicker_count"),
                "pre_spatial_flicker_ratio": (pre.get("spatial") or {}).get("flicker_ratio_percent"),
                "pre_temporal_jump_count": (pre.get("temporal") or {}).get("jump_count"),
                "post_spatial_flicker_count": (post.get("spatial") or {}).get("flicker_count"),
            }
            if nuc_maps is not None:
                corrected = self._nuc_frames(frames, nuc_maps[0], nuc_maps[1], nuc_maps[2])
                nuc_flicker = metrics.analyze_flicker(
                    frames, corrected, rows, cols, valid_mask=valid
                )
                post = nuc_flicker.get("post") or {}
                extras["flicker_nuc"] = {
                    "post_spatial_flicker_count": (post.get("spatial") or {}).get("flicker_count"),
                    "post_spatial_flicker_ratio": (post.get("spatial") or {}).get("flicker_ratio_percent"),
                    "post_temporal_jump_count": (post.get("temporal") or {}).get("jump_count"),
                }
        except Exception as exc:
            extras["flicker_error"] = str(exc)
        return extras

    def _analyze(
        self, evidence: BatchEvidence, points: Sequence[DriftWorkPoint], ctx: Any = None
    ) -> tuple[list[PointMetrics], BatchStatistics]:
        frames = evidence.frames
        stats: BatchStatistics | None = None
        hook = self.hooks.analyze
        if hook is not None:
            try:
                metrics = list(hook(frames, tuple(points), self.plan, ctx))
            except (DriftStopped, CriticalFaultError):
                raise
            except Exception as exc:
                raise DriftError(f"指标计算失败: {exc}") from exc
            if len(metrics) != len(points):
                raise DriftError(f"指标钩子返回 {len(metrics)} 行，期望 {len(points)} 行")
            stats = batch_statistics(
                frames,
                saturation_dn=float(points[0].saturation_dn),
                source=evidence.source,
            )
            self._metrics_source = "drift_metrics_hook"
            return metrics, stats
        nuc: dict[str, tuple[Any, Any]] = {}
        for point in points:
            maps = self._nuc_for(point, required=False)
            if maps is not None:
                nuc[point.point_id] = maps
        rows, stats = analyze_same_batch(
            frames,
            points,
            nuc_by_point=nuc,
            saturation_dn=float(points[0].saturation_dn),
            source=evidence.source,
        )
        calibration_mask = self._calibration_valid_mask(points[0])
        analysis_stats = stats
        if calibration_mask is not None:
            combined = stats.valid_mask & calibration_mask
            if bool(combined.any()):
                analysis_stats = replace(
                    stats,
                    valid_mask=combined,
                    valid_pixels=int(combined.sum()),
                )
                rows = [
                    metrics_for_point(analysis_stats, point, nuc.get(point.point_id))
                    for point in points
                ]
        extras = self._metrics_extras(
            evidence, analysis_stats, points, valid_mask=analysis_stats.valid_mask
        )
        if extras:
            rows = [
                replace(metric, extras=dict(extras), metrics_source="drift_metrics")
                for metric in rows
            ]
            self._metrics_source = "drift_metrics"
        else:
            self._metrics_source = "independent_temporal_diff"
        return rows, stats

    # -- calibration maps ----------------------------------------------------
    def _maps_path(self, calibration_id: str) -> Path:
        return self.output_dir / "calibration" / f"{calibration_id}.npz"

    def _calibration_valid_mask(self, point: DriftWorkPoint) -> Any | None:
        """Calibration ∩ independent-bias valid mask persisted alongside K/B."""
        if point.point_id in self._map_masks:
            self._map_masks.move_to_end(point.point_id)
            return self._map_masks[point.point_id]
        # K/B may still be in the map LRU while its mask was evicted; reload the mask
        # from the same npz instead of silently falling back to an all-valid mask.
        record = self.calibration_index.find(point)
        maps_file = _as_text(record.get("maps_file")) if record is not None else ""
        if maps_file:
            path = self.output_dir / maps_file
            if path.exists():
                np_mod = _require_numpy()
                try:
                    with np_mod.load(path, allow_pickle=False) as payload:
                        if "valid_mask" in payload:
                            mask = np_mod.asarray(payload["valid_mask"], dtype=bool)
                            self._map_masks[point.point_id] = mask
                            self._map_masks.move_to_end(point.point_id)
                            return mask
                except Exception as exc:
                    raise DriftCalibrationError(
                        f"读取工作点 {point.point_id} 的标定有效掩膜失败: {exc}"
                    ) from exc
        # Legacy record without a persisted mask: force a normal load, then report None.
        self._nuc_for(point, required=False)
        return self._map_masks.get(point.point_id)

    def _calibrate_maps(
        self,
        point: DriftWorkPoint,
        high_stats: BatchStatistics,
        low_stats: BatchStatistics,
        calibration_id: str,
        *,
        bias_stats: BatchStatistics | None = None,
    ) -> tuple[Any, Any, dict[str, Any], str, Any]:
        metrics = _drift_metrics_api()
        if metrics is not None:
            try:
                result = metrics.build_calibration_tables(
                    high_stats.mean_image,
                    low_stats.mean_image,
                    low_stats.time_std_image,
                    low_stats.mean_image,
                    gpol_v=float(point.gpol_v),
                    tint_us=int(point.integration_us),
                    calibration_id=calibration_id,
                )
            except Exception as exc:
                raise DriftCalibrationError(f"两点标定失败（drift_metrics）: {exc}") from exc
            k_map = np.asarray(result.k_map, dtype="float64")
            bias_map = np.asarray(result.b_map, dtype="float64")
            calibration_valid = np.asarray(result.valid_mask, dtype=bool)
            # Blind pixels get K=0 from the reference implementation; NUC must still be
            # finite for the service's observation mask, so use identity gain there.
            k_map = np.where(calibration_valid, k_map, 1.0)
            # metrics NUC: k*(raw - b_map) + b_avg  ->  effective B = b_avg - k*b_map
            b_effective = float(result.b_avg) - k_map * bias_map
            summary = result.metrics()
            stats = {
                "k_mean": float(summary.get("k_mean_valid") or 0.0),
                "k_std": float(np.std(k_map[np.asarray(result.valid_mask, dtype=bool)])),
                "b_mean": float(result.b_avg),
                "b_std": float(np.std(b_effective[np.asarray(result.valid_mask, dtype=bool)])),
                "usable_pixels": int(summary.get("valid_count") or 0),
                "clamped_pixels": int(summary.get("total_blind_count") or 0),
                "global_delta_dn": float(summary.get("response_mean_dn") or 0.0),
                "calibration_summary": summary,
            }
            combined_mask = calibration_valid
            if bias_stats is not None:
                combined_mask = calibration_valid & bias_stats.valid_mask
                b_effective, bias_info = self._bias_from_batch(
                    k_map, bias_stats, valid_mask=combined_mask
                )
                stats.update(bias_info)
            stats["calibration_valid_ratio"] = float(calibration_valid.mean())
            stats["bias_valid_ratio"] = (
                float(bias_stats.valid_mask.mean()) if bias_stats is not None else None
            )
            stats["combined_valid_ratio"] = float(np.asarray(combined_mask, dtype=bool).mean())
            return k_map, b_effective, stats, "drift_metrics.build_calibration_tables", combined_mask
        k_map, b_map, stats = two_point_nuc(
            high_stats.mean_image,
            low_stats.mean_image,
            high_stats.valid_mask & low_stats.valid_mask,
        )
        combined_mask = high_stats.valid_mask & low_stats.valid_mask
        if bias_stats is not None:
            combined_mask = combined_mask & bias_stats.valid_mask
            b_map, bias_info = self._bias_from_batch(k_map, bias_stats, valid_mask=combined_mask)
            stats.update(bias_info)
        stats["calibration_valid_ratio"] = float(combined_mask.mean())
        stats["bias_valid_ratio"] = (
            float(bias_stats.valid_mask.mean()) if bias_stats is not None else None
        )
        stats["combined_valid_ratio"] = float(np.asarray(combined_mask, dtype=bool).mean())
        return k_map, b_map, stats, "independent_two_point", combined_mask

    def _bias_from_batch(
        self, k: Any, bias_stats: BatchStatistics, *, valid_mask: Any | None = None
    ) -> tuple[Any, dict[str, Any]]:
        """Re-bias from the **just acquired** low-temperature batch (per-pixel mean).

        ``corrected = k*(org - bias_mean) + ref``; the common reference ``ref`` preserves
        the global level, so a per-pixel +10/-10 offset is kept in ORG and removed in NUC.
        """
        np_mod = _require_numpy()
        valid = (
            np.asarray(valid_mask, dtype=bool)
            if valid_mask is not None
            else bias_stats.valid_mask
        )
        if not bool(valid.any()):
            raise DriftCalibrationError("重新取偏置时没有有效像元")
        bias_mean = np_mod.asarray(bias_stats.mean_image, dtype="float64")
        k_map = np_mod.asarray(k, dtype="float64")
        ref = float(np_mod.mean(bias_mean[valid]))
        b_effective = ref - k_map * bias_mean
        residual = np_mod.asarray([], dtype="float64")
        return b_effective, {
            "bias_reference_dn": ref,
            "bias_source": "verify_batch_per_pixel",
            "bias_batch_mean_dn": float(np_mod.mean(bias_mean[valid])),
            "bias_std_dn": float(np_mod.std(bias_mean[valid])),
        }

    def _store_maps(
        self,
        point: DriftWorkPoint,
        k: Any,
        b: Any,
        calibration_id: str,
        *,
        valid_mask: Any | None = None,
    ) -> str:
        maps_file = ""
        if self.plan.persist_calibration_maps:
            path = self._maps_path(calibration_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            np_mod = _require_numpy()
            fd, temp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".npz", dir=str(path.parent))
            temp_path = Path(temp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    if valid_mask is None:
                        np_mod.savez(handle, k=k, b=b)
                    else:
                        np_mod.savez(
                            handle,
                            k=k,
                            b=b,
                            valid_mask=np_mod.asarray(valid_mask, dtype=np.uint8),
                        )
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, path)
                maps_file = str(path.relative_to(self.output_dir))
            except BaseException:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        self._maps[point.point_id] = (k, b)
        self._maps.move_to_end(point.point_id)
        if valid_mask is not None:
            self._map_masks[point.point_id] = np.asarray(valid_mask, dtype=bool).copy()
            self._map_masks.move_to_end(point.point_id)
        limit = max(1, int(self.plan.max_calibration_maps))
        while len(self._maps) > limit:
            self._maps.popitem(last=False)
        while len(self._map_masks) > limit:
            self._map_masks.popitem(last=False)
        return maps_file

    def _nuc_for(self, point: DriftWorkPoint, *, required: bool = False) -> tuple[Any, Any] | None:
        cached = self._maps.get(point.point_id)
        if cached is not None:
            self._maps.move_to_end(point.point_id)
            return cached
        record = self.calibration_index.find(point)
        if record is None:
            if required:
                raise DriftCalibrationError(f"工作点 {point.point_id} 缺少标定，不能进入监测")
            return None
        if not _as_bool(record.get("bn_passed"), False):
            if required:
                raise DriftCalibrationError(f"工作点 {point.point_id} 的独立 Bₙ 验证未通过，不能进入监测")
            return None
        maps_file = _as_text(record.get("maps_file"))
        if maps_file:
            path = self.output_dir / maps_file
            if path.exists():
                np_mod = _require_numpy()
                try:
                    with np_mod.load(path, allow_pickle=False) as payload:
                        k = np_mod.asarray(payload["k"], dtype="float64")
                        b = np_mod.asarray(payload["b"], dtype="float64")
                        mask_array = (
                            np_mod.asarray(payload["valid_mask"], dtype=bool)
                            if "valid_mask" in payload
                            else None
                        )
                except Exception as exc:
                    raise DriftCalibrationError(f"读取工作点 {point.point_id} 的 K/B 失败: {exc}") from exc
                self._maps[point.point_id] = (k, b)
                self._maps.move_to_end(point.point_id)
                if mask_array is not None:
                    self._map_masks[point.point_id] = mask_array
                    self._map_masks.move_to_end(point.point_id)
                limit = max(1, int(self.plan.max_calibration_maps))
                while len(self._maps) > limit:
                    self._maps.popitem(last=False)
                return k, b
        if required:
            raise DriftCalibrationError(
                f"工作点 {point.point_id} 有标定记录但 K/B 不在内存且未持久化，无法监测"
            )
        return None




    # -- preflight -----------------------------------------------------------
    def preflight(self, ctx: Any = None) -> dict[str, Any]:
        if ctx is not None:
            self._ctx = ctx
        self._ensure_runtime()
        issues: list[str] = []
        warnings: list[str] = []
        self._set_state("running", phase="preflight", message="长测预检")
        hold_points = self.plan.hold_points
        if not hold_points:
            issues.append(f"hold_c={self.plan.hold_c:g}°C 没有工作点")
        if len(self.plan.work_points) < 2:
            issues.append("工作点少于 2 个")
        power = self._confirm_power(hold_points[0] if hold_points else self.plan.work_points[0], ctx)
        if not power.confirmed:
            issues.append(f"供电未确认（来源 {power.source}）：{power.detail or '通道未开启'}")
        temperature = self._read_temperature(float(self.plan.hold_c), ctx)
        temp_ready = (
            abs(float(temperature.actual_c) - float(self.plan.hold_c))
            <= float(self.plan.temp_setpoint_tolerance_c)
        )
        if not temp_ready:
            warnings.append(
                f"当前温度 {temperature.actual_c:g}°C 未在 hold {self.plan.hold_c:g}°C；begin_hold 将控温并预热"
            )
        missing_calibration: list[str] = []
        for point in hold_points:
            record = self.calibration_index.find(point)
            if record is None:
                missing_calibration.append(point.point_id)
            elif not _as_bool(record.get("bn_passed"), False):
                missing_calibration.append(f"{point.point_id}(Bₙ 未通过)")
        if missing_calibration:
            warnings.append("进入长测前需完成标定: " + ", ".join(missing_calibration))
        probe_error = ""
        try:
            probe = self.output_dir / ".drift_write_probe"
            writer = self.hooks.write_text or _atomic_write_text
            writer(probe, "ok")
            probe.unlink(missing_ok=True)
        except Exception as exc:
            probe_error = str(exc)
            issues.append(f"输出目录不可写: {exc}")
        ok = not issues
        self._preflight = {
            "preflight_ok": bool(ok),
            "issues": issues,
            "warnings": warnings,
            "power_ok": bool(power.confirmed),
            "power": power.to_dict(),
            "temp_ok": bool(temp_ready),
            "temp": temperature.to_dict(),
            "clock_source": self.clock_source,
            "clock_reason": str(getattr(self.clock, "reason", "")),
            "missing_calibration": missing_calibration,
            "work_points": [point.to_dict() for point in self.plan.work_points],
            "hold_points": [point.point_id for point in hold_points],
            "budget": self.plan.budget_summary(),
            "output_dir": str(self.output_dir),
            "write_probe_error": probe_error,
        }
        self._journal.event(
            "预检通过" if ok else "预检发现问题: " + "；".join(issues), level="info" if ok else "error"
        )
        self._journal.save()
        self._message = "预检通过" if ok else "；".join(issues)
        self.publish(ctx)
        return dict(self._preflight)

    def _fail_critical(self, message: str, ctx: Any = None) -> None:
        """Record a blocking fault (power/batch/calibration/commit) and stop this run."""
        self._error = str(message)
        self._message = str(message)
        try:
            self._set_state("failed", message=str(message), error=str(message))
            self.log(message, level="error", ctx=ctx)
            self.publish(ctx)
        except Exception:  # disk-full while recording must not hide the critical fault
            pass
        if ctx is not None:
            try:
                ctx.stop_critical(message)
            except Exception:  # pragma: no cover - duck-typed
                pass
        raise CriticalFaultError(str(message))

    # -- staged calibration (35 / 20 / Bn buttons) --------------------------
    def _stage_path(self, label: str, group_id: str) -> Path:
        return self.output_dir / "calibration" / f"stage_{label}_{group_id}.npz"

    def _save_stage_stats(
        self,
        label: str,
        group_id: str,
        evidence: BatchEvidence,
        stats: BatchStatistics,
        *,
        epoch: float | None = None,
    ) -> None:
        np_mod = _require_numpy()
        path = self._stage_path(label, group_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".npz", dir=str(path.parent))
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                np_mod.savez(
                    handle,
                    mean_image=stats.mean_image,
                    time_std_image=stats.time_std_image,
                    diff_sigma_image=stats.diff_sigma_image,
                    valid_mask=stats.valid_mask,
                    saturated_mask=stats.saturated_mask,
                    frame_count=np_mod.asarray(stats.frame_count),
                    shape=np_mod.asarray(stats.shape),
                    valid_pixels=np_mod.asarray(stats.valid_pixels),
                    saturated_pixels=np_mod.asarray(stats.saturated_pixels),
                    source=np_mod.asarray(evidence.source),
                    batch_ref=np_mod.asarray(evidence.batch_ref),
                    pixel_inverted=np_mod.asarray(-1 if evidence.pixel_inverted is None else int(bool(evidence.pixel_inverted))),
                    stage_epoch=np_mod.asarray(float(epoch if epoch is not None else 0.0)),
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _load_stage_stats(self, label: str, group_id: str):
        path = self._stage_path(label, group_id)
        if not path.exists():
            return None
        np_mod = _require_numpy()
        try:
            with np_mod.load(path, allow_pickle=False) as payload:
                mean_image = np_mod.asarray(payload["mean_image"], dtype="float64")
                time_std = np_mod.asarray(payload["time_std_image"], dtype="float64")
                diff_sigma = np_mod.asarray(payload["diff_sigma_image"], dtype="float64")
                valid = np_mod.asarray(payload["valid_mask"], dtype=bool)
                saturated = np_mod.asarray(payload["saturated_mask"], dtype=bool)
                frame_count = int(payload["frame_count"])
                shape = tuple(int(value) for value in payload["shape"].tolist())
                source = str(payload["source"])
                batch_ref = str(payload["batch_ref"])
                inverted_raw = int(payload["pixel_inverted"])
                valid_pixels = int(payload["valid_pixels"])
                saturated_pixels = int(payload["saturated_pixels"])
                stage_epoch = float(payload["stage_epoch"]) if "stage_epoch" in payload else 0.0
        except Exception as exc:
            raise DriftCalibrationError(f"读取 {label} 阶段标定数据失败 {path}: {exc}") from exc
        stats = BatchStatistics(
            frame_count=frame_count,
            shape=(int(shape[0]), int(shape[1])),
            mean_image=mean_image,
            time_std_image=time_std,
            diff_sigma_image=diff_sigma,
            valid_mask=valid,
            saturated_mask=saturated,
            valid_pixels=valid_pixels,
            saturated_pixels=saturated_pixels,
            finite_pixels=valid_pixels,
            source=source,
        )
        evidence = BatchEvidence(
            frames=None,
            batch_ref=batch_ref,
            source=source,
            frames_count=frame_count,
            shape=(frame_count, int(shape[0]), int(shape[1])),
            pixel_inverted=None if inverted_raw < 0 else bool(inverted_raw),
        )
        if stage_epoch > 0:
            self._stage_epochs[label] = stage_epoch
        return evidence, stats, []


    # -- calibration ---------------------------------------------------------
    def calibrate(
        self,
        ctx: Any = None,
        *,
        soak: bool = True,
        require_bn_pass: bool = True,
        stage: str = "all",
    ) -> dict[str, Any]:
        stage = str(stage or "all").strip().lower()
        if stage not in {"all", "high", "low", "bn"}:
            raise DriftConfigError(f"未知标定阶段 {stage!r}（all/high/low/bn）")
        if ctx is not None:
            self._ctx = ctx
        if self._state in {"finished", "stopped"}:
            raise DriftStateError(f"当前状态 {self._state} 不能标定")
        self._ensure_runtime()
        self._drain_note_requests(ctx)
        self._set_state(
            "running",
            phase=f"calibrating_{stage}",
            message=(
                "35→20 两点标定与独立 Bₙ 验证"
                if stage == "all"
                else {"high": "35 °C 高点标定", "low": "20 °C 低点标定", "bn": "独立 Bₙ 验证"}[stage]
            ),
        )
        groups = self.plan.calibration_groups()
        if not groups:
            raise DriftConfigError("没有可标定的工作点")
        rep_any = next(iter(groups.values()))[0]
        power = self._confirm_power(rep_any, ctx)
        if not power.confirmed:
            self._fail_critical(
                f"标定前供电未确认（来源 {power.source}）：{power.detail or '通道未开启'}", ctx
            )
        calibration_rows: list[dict[str, Any]] = []
        acquired: dict[str, dict[str, tuple[BatchEvidence, BatchStatistics, list[PointMetrics]]]] = {
            gid: {} for gid in groups
        }
        for gid in groups:
            for label in ("35", "20"):
                cached = self._stage_stats.get(label, {}).get(gid)
                if cached is None:
                    cached = self._load_stage_stats(label, gid)
                if cached is not None:
                    acquired[gid][label] = cached
        stages = []
        if stage in {"all", "high"}:
            stages.append((float(self.plan.high_c), -1, "35"))
        if stage in {"all", "low"}:
            stages.append((float(self.plan.low_c), -2, "20"))
        if stage == "low":
            missing_high = [
                gid for gid, points in groups.items() if "35" not in acquired[gid]
            ]
            if missing_high:
                raise DriftCalibrationError(
                    "20 °C 低点标定缺少 35 °C 高点数据，请先完成高点标定: "
                    + ", ".join(gid[:8] for gid in missing_high)
                )
        for temperature, tag, label in stages:
            evidence_temp = self._settle_temperature(temperature, ctx, soak=soak)
            if not evidence_temp.stable:
                self._fail_critical(
                    f"标定温度 {temperature:g}°C 未稳定: {evidence_temp.detail}", ctx
                )
            for gid, points in groups.items():
                representative = points[0]
                reference = next(
                    (
                        item
                        for item in points
                        if abs(float(item.temperature_c) - float(temperature)) <= 1e-6
                    ),
                    representative,
                )
                template = replace(
                    reference,
                    frames=int(self.plan.calib_frames),
                    discard=int(self.plan.discard),
                )
                self._set_current(template, label)
                try:
                    evidence = self._acquire(template, tag, ctx, expected_frames=int(self.plan.calib_frames))
                    metrics, stats = self._analyze(evidence, points, ctx)
                except DriftBatchMismatch as exc:
                    self._fail_critical(f"标定采集出现错批: {exc}", ctx)
                    raise
                except (DriftStopped, CriticalFaultError):
                    raise
                except Exception as exc:
                    self._fail_critical(f"标定采集/分析失败 @ {temperature:g}°C: {exc}", ctx)
                    raise
                acquired[gid][label] = (evidence, stats, metrics)
                self._stage_stats.setdefault(label, {})[gid] = (evidence, stats, metrics)
                self._stage_epochs[label] = self._epoch(ctx)
                try:
                    self._save_stage_stats(
                        label, gid, evidence, stats, epoch=self._stage_epochs[label]
                    )
                except OSError as exc:
                    self._fail_critical(f"持久化 {label} 阶段标定数据失败: {exc}", ctx)
                    raise
                for point, metric in zip(points, metrics):
                    row = self._calibration_row(point, metric, evidence, label, status="calibrated")
                    self._journal.append_calibration_row(row)
                    calibration_rows.append(row)
                    if ctx is not None:
                        try:
                            ctx.mark_committed()
                        except Exception:  # pragma: no cover
                            pass
                self._last_mean_image = stats.mean_image
                self._last_rms_image = stats.time_std_image
                self.publish(ctx)
                self.log(f"标定采样 {temperature:g}°C group={gid[:8]} {len(points)} 个工作点", ctx=ctx)

        if stage in {"high", "low"}:
            self._set_current(None, "")
            self._set_state(
                "running",
                phase=f"calibrated_{stage}",
                message=f"{'35' if stage == 'high' else '20'} °C 阶段标定完成；请继续下一阶段",
            )
            self.publish(ctx)
            return {
                "calibration_ok": True,
                "stage": stage,
                "stage_complete": False,
                "calibration_ids": list(self._calibration_ids),
                "point_count": len(self.plan.work_points),
                "group_count": len(groups),
                "verify": {},
                "failures": [],
                "rows": calibration_rows,
                "clock_source": self.clock_source,
                "output_dir": str(self.output_dir),
            }
        if stage == "bn":
            missing = [
                gid
                for gid, points in groups.items()
                if not (acquired[gid].get("35") and acquired[gid].get("20"))
            ]
            if missing:
                raise DriftCalibrationError(
                    "独立 Bₙ 验证缺少 35/20 阶段数据，请先完成高点与低点标定: "
                    + ", ".join(gid[:8] for gid in missing)
                )
            self._settle_temperature(float(self.plan.low_c), ctx, soak=False)
        low_epoch = self._stage_epochs.get("20")
        if low_epoch:
            target_epoch = float(low_epoch) + float(self.plan.bn_hold_s)
            if target_epoch > self._epoch(ctx):
                self.log(
                    f"20 °C 低点标定后保持 {self.plan.bn_hold_s:g}s 再采独立 Bₙ 批"
                    f"（clock={self.clock_source}）",
                    ctx=ctx,
                )
                self._wait_until(target_epoch, ctx)
            self._bn_hold_interval_s = max(0.0, self._epoch(ctx) - float(low_epoch))
        else:
            self._bn_hold_interval_s = 0.0
            self.log("未找到 20 °C 阶段时间戳，独立 Bₙ 间隔记为 0", level="warning", ctx=ctx)
        verify: dict[str, dict[str, Any]] = {}
        for gid, points in groups.items():
            representative = points[0]
            reference = next(
                (
                    item
                    for item in points
                    if abs(float(item.temperature_c) - float(self.plan.low_c)) <= 1e-6
                ),
                representative,
            )
            template = replace(
                reference, frames=int(self.plan.calib_frames), discard=int(self.plan.discard)
            )
            self._set_current(template, "bn")
            try:
                evidence = self._acquire(template, -3, ctx, expected_frames=int(self.plan.calib_frames))
                metrics, stats = self._analyze(evidence, points, ctx)
            except DriftBatchMismatch as exc:
                self._fail_critical(f"独立 Bₙ 验证出现错批: {exc}", ctx)
                raise
            except (DriftStopped, CriticalFaultError):
                raise
            except Exception as exc:
                self._fail_critical(f"独立 Bₙ 验证采集/分析失败: {exc}", ctx)
                raise
            low_stats = acquired[gid]["20"][1]
            high_stats = acquired[gid]["35"][1]
            calibration_mask = self._calibrate_maps(
                points[0], high_stats, low_stats, "mask-probe", bias_stats=stats
            )[4]
            low_valid = low_stats.valid_mask & calibration_mask
            verify_valid = stats.valid_mask & calibration_mask
            bn_reference = self._independent_bn(
                replace(
                    low_stats,
                    valid_mask=low_valid,
                    valid_pixels=int(low_valid.sum()),
                )
            )
            bn_verify = self._independent_bn(
                replace(
                    stats,
                    valid_mask=verify_valid,
                    valid_pixels=int(verify_valid.sum()),
                )
            )
            check = self._bn_check(bn_reference, bn_verify)
            tolerance = float(check["tolerance_dn"])
            residual = float(check["residual_dn"])
            rel_residual = float(check["rel_residual"])
            passed = bool(check["passed"])
            verify[gid] = {
                "passed": bool(passed),
                "bn_reference_dn": bn_reference,
                "bn_verify_dn": bn_verify,
                "residual_dn": residual,
                "rel_residual": rel_residual,
                "tolerance_dn": tolerance,
                "batch_ref": evidence.batch_ref,
                "batch_source": evidence.source,
                "effective_pixel_ratio": stats.effective_pixel_ratio,
                "saturated_ratio": stats.saturated_ratio,
            }
            maps_id = "maps-" + _sha(
                _canonical_json(
                    [
                        gid,
                        acquired[gid]["35"][0].batch_ref,
                        acquired[gid]["20"][0].batch_ref,
                        evidence.batch_ref,
                    ]
                ),
                12,
            )
            for point, metric in zip(points, metrics):
                calibration_id = "cal-" + _sha(
                    _canonical_json(
                        [self.plan.fingerprint(), point.calibration_key(self.plan), maps_id]
                    ),
                    12,
                )
                try:
                    k, b, nuc_stats, metrics_source, calibration_mask = self._calibrate_maps(
                        point, high_stats, low_stats, calibration_id, bias_stats=stats
                    )
                except DriftCalibrationError as exc:
                    self._fail_critical(f"工作点 {point.point_id} 两点标定失败: {exc}", ctx)
                    raise
                try:
                    maps_file = self._store_maps(
                        point, k, b, maps_id, valid_mask=calibration_mask
                    )
                except OSError as exc:
                    self._fail_critical(f"持久化 K/B 失败: {exc}", ctx)
                    raise
                record = {
                    "schema": CALIBRATION_SCHEMA,
                    "calibration_id": calibration_id,
                    "calibration_key": point.calibration_key(self.plan),
                    "point_id": point.point_id,
                    "point_index": self.plan.work_points.index(point),
                    "group": self.plan.group_of(point),
                    "recipe_id": self.plan.recipe_id,
                    "recipe_version": self.plan.recipe_version,
                    "plan_fingerprint": self.plan.fingerprint(),
                    "high_c": float(self.plan.high_c),
                    "low_c": float(self.plan.low_c),
                    "high_batch": acquired[gid]["35"][0].batch_ref,
                    "low_batch": acquired[gid]["20"][0].batch_ref,
                    "verify_batch": evidence.batch_ref,
                    "high_source": acquired[gid]["35"][0].source,
                    "low_source": acquired[gid]["20"][0].source,
                    "verify_source": evidence.source,
                    "bn_reference_dn": float(bn_reference),
                    "bn_verify_dn": float(bn_verify),
                    "diff_noise_reference_dn": float(self._independent_diff_noise(low_stats)),
                    "diff_noise_verify_dn": float(self._independent_diff_noise(stats)),
                    "bn_residual_dn": float(residual),
                    "bn_rel_residual": float(rel_residual),
                    "bn_tolerance_dn": float(tolerance),
                    "bn_passed": bool(passed),
                    "bn_hold_interval_s": float(self._bn_hold_interval_s),
                    "effective_pixel_ratio": float(low_stats.effective_pixel_ratio),
                    "saturated_ratio": float(low_stats.saturated_ratio),
                    "k_mean": nuc_stats["k_mean"],
                    "k_std": nuc_stats["k_std"],
                    "b_mean": nuc_stats["b_mean"],
                    "b_std": nuc_stats["b_std"],
                    "bias_reference_dn": nuc_stats.get("bias_reference_dn"),
                    "bias_source": nuc_stats.get("bias_source", "two_point_low"),
                    "bias_std_dn": nuc_stats.get("bias_std_dn"),
                    "bias_batch_mean_dn": nuc_stats.get("bias_batch_mean_dn"),
                    "maps_file": maps_file,
                    "created_at": self._iso(ctx),
                    "clock_source": self.clock_source,
                    "metrics_source": metrics_source,
                    "identity": _jsonable(self.plan.identity),
                    "note": "" if passed else "独立 Bₙ 验证残差超过容差，禁止进入监测",
                }
                self.calibration_index.record(record)
                if calibration_id not in self._calibration_ids:
                    self._calibration_ids.append(calibration_id)
                row = self._calibration_row(
                    point,
                    metric,
                    evidence,
                    "bn",
                    status="calibrated" if passed else "failed",
                    calibration_id=calibration_id,
                    bn_passed=bool(passed),
                    note=str(record["note"]),
                )
                row["bn_reference_dn"] = float(bn_reference)
                row["bn_residual_dn"] = float(residual)
                row["bn_hold_interval_s"] = float(self._bn_hold_interval_s)
                self._journal.append_calibration_row(row)
                calibration_rows.append(row)
                if ctx is not None:
                    try:
                        ctx.mark_committed()
                    except Exception:  # pragma: no cover
                        pass
            self._journal.data["calibration_ids"] = list(self._calibration_ids)
            self._journal.save()
            self.publish(ctx)
            self.log(
                f"独立 Bₙ 验证 group={gid[:8]} ref={bn_reference:.3f}DN verify={bn_verify:.3f}DN "
                f"residual={residual:.3f}DN {'通过' if passed else '未通过'}",
                level="info" if passed else "error",
                ctx=ctx,
            )
        failed = [
            point.point_id
            for gid, points in groups.items()
            if not verify[gid]["passed"]
            for point in points
        ]
        self._set_current(None, "")
        self._set_state(
            "running",
            phase="calibrated",
            message="标定完成" if not failed else "标定完成但独立 Bₙ 验证未通过",
            error="" if not failed else "独立 Bₙ 验证未通过: " + ", ".join(failed),
        )
        self.publish(ctx)
        result = {
            "calibration_ok": not failed,
            "stage": stage,
            "stage_complete": True,
            "stages": sorted(self._stage_stats.keys()),
            "calibration_ids": list(self._calibration_ids),
            "point_count": len(self.plan.work_points),
            "group_count": len(groups),
            "verify": {key: dict(value) for key, value in verify.items()},
            "failures": failed,
            "rows": calibration_rows,
            "clock_source": self.clock_source,
            "output_dir": str(self.output_dir),
        }
        if failed and require_bn_pass:
            self._fail_critical("独立 Bₙ 验证未通过: " + ", ".join(failed), ctx)
        return result

    def _bn_check(self, reference: float, measured: float) -> dict[str, Any]:
        metrics = _drift_metrics_api()
        if metrics is not None:
            try:
                check = metrics.verify_bn(
                    reference,
                    measured,
                    rel_tolerance=float(self.plan.bn_rel_tolerance),
                    abs_tolerance_dn=float(self.plan.bn_abs_tolerance_dn),
                )
                residual = abs(_as_float(check.get("residual_dn"), 0.0) or 0.0)
                return {
                    "passed": bool(check.get("passed")),
                    "residual_dn": residual,
                    "residual_signed_dn": _as_float(check.get("residual_dn"), 0.0) or 0.0,
                    "tolerance_dn": _as_float(check.get("tolerance_dn"), 0.0) or 0.0,
                    "rel_residual": residual / max(abs(reference), 1e-9),
                    "note": str(check.get("note") or ""),
                    "verdict": str(check.get("verdict") or "invalid"),
                    "source": "drift_metrics.verify_bn",
                }
            except Exception:
                pass
        tolerance = max(
            float(self.plan.bn_abs_tolerance_dn),
            float(self.plan.bn_rel_tolerance) * max(abs(reference), 1e-9),
        )
        residual = abs(measured - reference)
        return {
            "passed": residual <= tolerance,
            "residual_dn": residual,
            "residual_signed_dn": measured - reference,
            "tolerance_dn": tolerance,
            "rel_residual": residual / max(abs(reference), 1e-9),
            "note": "",
            "verdict": "pass" if residual <= tolerance else "fail",
            "source": "independent_residual",
        }

    @staticmethod
    def _independent_bn(stats: BatchStatistics) -> float:
        """True Bn bias: median per-pixel mean DN over valid pixels."""
        np_mod = _require_numpy()
        valid = stats.valid_mask
        if not bool(valid.any()):
            raise DriftCalibrationError("独立 Bₙ 没有有效像元")
        return float(np_mod.median(stats.mean_image[valid]))

    @staticmethod
    def _independent_diff_noise(stats: BatchStatistics) -> float:
        """Differential-noise estimate (kept separately named from Bn bias)."""
        np_mod = _require_numpy()
        valid = stats.valid_mask
        if not bool(valid.any()):
            raise DriftCalibrationError("差分噪声没有有效像元")
        return float(np_mod.median(stats.diff_sigma_image[valid]))

    # -- hold / sampling ------------------------------------------------------
    def begin_hold(self, ctx: Any = None, *, soak: bool = True) -> dict[str, Any]:
        if ctx is not None:
            self._ctx = ctx
        self._ensure_runtime()
        self._drain_note_requests(ctx)
        if self._state in {"finished", "stopped", "failed"}:
            raise DriftStateError(f"当前状态 {self._state} 不能开始长测")
        hold_points = self.plan.hold_points
        try:
            records = self.calibration_index.require(hold_points)
        except DriftCalibrationError as exc:
            self._fail_critical(str(exc), ctx)
            raise
        if not records:
            self._fail_critical("进入长测前必须完成 ≥1 个 hold 工作点的标定", ctx)
        representative = hold_points[0]
        power = self._confirm_power(representative, ctx)
        if not power.confirmed:
            self._fail_critical(
                f"长测开始前供电未确认（来源 {power.source}）：{power.detail or '通道未开启'}", ctx
            )
        evidence_temp = self._settle_temperature(float(self.plan.hold_c), ctx, soak=soak)
        if not evidence_temp.stable:
            self._fail_critical(f"长测温度 {self.plan.hold_c:g}°C 未稳定: {evidence_temp.detail}", ctx)
        if self._hold_start_epoch is None:
            self._hold_start_epoch = self._epoch(ctx)
            self._journal.set_hold_start(self._hold_start_epoch)
        self._next_slot = self._journal.next_slot
        reconciled = self._reconcile_partial_slot(ctx)
        self._set_state(
            "running",
            phase="holding",
            message=f"长测运行中：hold {self.plan.hold_c:g}°C / {self.plan.slot_count} 槽",
        )
        self.publish(ctx)
        return {
            "hold_started": True,
            "hold_started_at": self._iso(ctx),
            "hold_start_epoch": self._hold_start_epoch,
            "slot_count": self.plan.slot_count,
            "next_slot": self._journal.next_slot,
            "missed_slots": len(self._journal.missed),
            "reconciled_points": reconciled,
            "clock_source": self.clock_source,
            "temp": evidence_temp.to_dict(),
            "power": power.to_dict(),
            "calibration_ids": list(self._calibration_ids),
        }

    def _reconcile_partial_slot(self, ctx: Any = None) -> int:
        """Record every point missing from an interrupted multi-point slot.

        ``next_slot`` only advances when a slot is finished, so a crash after the first
        point leaves the slot open.  On resume we must not silently skip the remaining
        points: they get an explicit ``status="missed"`` row (visible in UI/CSV/HTML)
        and only then is the slot closed.
        """
        if self._journal is None or not self._journal.rows:
            return 0
        slots = [
            _as_int(row.get("slot_index"), -1)
            for row in self._journal.rows
            if _as_int(row.get("slot_index"), -1) >= 0
        ]
        if not slots:
            return 0
        partial = max(slots)
        if partial < self._journal.next_slot:
            return 0
        present = {
            str(row.get("point_id"))
            for row in self._journal.rows
            if _as_int(row.get("slot_index"), -1) == partial
        }
        missing: list[DriftWorkPoint] = []
        for _gid, points in self.plan.hold_groups().items():
            for point in points:
                if point.point_id not in present:
                    missing.append(point)
        for point in missing:
            row = self._point_row(
                point,
                None,
                None,
                partial,
                status="missed",
                error="中断恢复：该工作点未采集（不静默补采）",
                ctx=ctx,
            )
            self._journal.append_point_row(row)
        if missing:
            self._journal.event(
                f"槽 {partial} 中断恢复：补记 {len(missing)} 个未采工作点为 missed",
                level="warning",
                phase="holding",
                slot_index=partial,
            )
        self._journal.finish_slot(partial)
        return len(missing)


    def sample_slot(
        self,
        ctx: Any = None,
        *,
        slot_index: int = -1,
        wait: bool = True,
    ) -> dict[str, Any]:
        if ctx is not None:
            self._ctx = ctx
        self._ensure_runtime()
        self._drain_note_requests(ctx)
        if self._state in {"finished", "stopped", "failed"}:
            raise DriftStateError(f"当前状态 {self._state} 不能再采样")
        if self._hold_start_epoch is None:
            self.begin_hold(ctx, soak=True)
        reconciled = self._reconcile_partial_slot(ctx)
        slot_count = int(self.plan.slot_count)
        hold_start = float(self._hold_start_epoch or self._epoch(ctx))
        if int(slot_index) >= 0:
            target = int(slot_index)
            while self._journal.next_slot < target:
                self._journal.record_missed(self._journal.next_slot, "explicit_skip")
        else:
            target = self._journal.next_slot
        while target < slot_count:
            deadline = hold_start + target * float(self.plan.slot_s)
            if self._epoch(ctx) >= deadline + float(self.plan.slot_s):
                self._journal.record_missed(target, "paused_or_late")
                target += 1
                continue
            break
        if target >= slot_count:
            self._set_state("running", phase="holding", message="全部采样槽已完成")
            self.publish(ctx)
            return {
                "status": "completed",
                "slot_index": target,
                "slot_count": slot_count,
                "committed": 0,
                "missed_slots": len(self._journal.missed),
                "reconciled_points": reconciled,
                "clock_source": self.clock_source,
            }
        deadline = hold_start + target * float(self.plan.slot_s)
        if wait and self._epoch(ctx) < deadline:
            self._wait_until(deadline, ctx)
        now = self._epoch(ctx)
        if now >= deadline + float(self.plan.slot_s):
            # Paused/crashed across the whole slot: record it and move on, never backfill.
            self._journal.record_missed(target, "paused_or_late")
            return self.sample_slot(ctx, slot_index=-1, wait=wait)
        late_by_s = max(0.0, now - deadline)
        self._pause_gate(ctx)
        hold_points = self.plan.hold_points
        representative = hold_points[0]
        power = self._confirm_power(representative, ctx)
        if not power.confirmed:
            self._fail_critical(
                f"槽 {target} 供电未确认（来源 {power.source}）：{power.detail or '通道未开启'}", ctx
            )
        temperature = self._confirm_temperature(float(self.plan.hold_c), ctx)
        if not temperature.stable:
            for attempt in range(max(0, int(self.plan.max_temp_retries))):
                self.log(
                    f"槽 {target} 温度未稳定，重新控温 {attempt + 1}/{self.plan.max_temp_retries}",
                    level="warning",
                    slot_index=target,
                    ctx=ctx,
                )
                self._settle_temperature(float(self.plan.hold_c), ctx, soak=False)
                temperature = self._confirm_temperature(float(self.plan.hold_c), ctx)
                if temperature.stable:
                    break
            if not temperature.stable and self.plan.block_on_temp_unstable:
                self._fail_critical(
                    f"槽 {target} 温度未稳定（ΔT={temperature.spread_c:g}°C）：{temperature.detail}",
                    ctx,
                )
        for point in hold_points:
            self._nuc_for(point, required=True)
        groups = self.plan.hold_groups()
        committed_rows: list[dict[str, Any]] = []
        failed_points = 0
        self._set_current(representative, self.plan.group_of(representative), slot=target)
        for _gid, points in groups.items():
            self._pause_gate(ctx)
            self._set_current(points[0], self.plan.group_of(points[0]), slot=target)
            try:
                evidence = self._acquire(points[0], target, ctx)
                metrics, stats = self._analyze(evidence, points, ctx)
            except DriftBatchMismatch as exc:
                self._fail_critical(f"槽 {target} 采集出现错批，阻断后续点: {exc}", ctx)
                raise
            except (DriftStopped, CriticalFaultError):
                raise
            except Exception as exc:
                failed_points += len(points)
                for point in points:
                    row = self._point_row(
                        point,
                        None,
                        None,
                        target,
                        status="failed",
                        error=str(exc),
                        ctx=ctx,
                        late_by_s=late_by_s,
                        power_source=power.source,
                        temp_source=temperature.source,
                    )
                    self._journal.append_point_row(row)
                    committed_rows.append(row)
                self.log(f"槽 {target} 采集/分析失败: {exc}", level="error", slot_index=target, ctx=ctx)
                continue
            for point, metric in zip(points, metrics):
                row = self._point_row(
                    point,
                    metric,
                    evidence,
                    target,
                    status="committed",
                    ctx=ctx,
                    late_by_s=late_by_s,
                    power_source=power.source,
                    temp_source=temperature.source,
                )
                try:
                    self._journal.append_point_row(row)
                except DriftCommitError as exc:
                    self._fail_critical(f"槽 {target} 原子提交失败，阻断后续点: {exc}", ctx)
                    raise
                self._rows.append(row)
                committed_rows.append(row)
                if ctx is not None:
                    try:
                        ctx.mark_committed()
                    except Exception:  # pragma: no cover - duck-typed ctx
                        pass
                self.publish(ctx)
            self._last_mean_image = stats.mean_image
            self._last_rms_image = stats.time_std_image
            self.publish(ctx)
        try:
            self._journal.finish_slot(target)
        except DriftCommitError as exc:
            self._fail_critical(f"槽 {target} 结束提交失败: {exc}", ctx)
            raise
        self._next_slot = self._journal.next_slot
        if failed_points:
            self._consecutive_failures += 1
        else:
            self._consecutive_failures = 0
        if self._consecutive_failures and (
            self.plan.fail_fast
            or self._consecutive_failures >= max(1, int(self.plan.max_consecutive_failures))
        ):
            self._fail_critical(f"连续 {self._consecutive_failures} 个采样槽失败，停止长测", ctx)
        committed = sum(1 for row in committed_rows if row.get("status") == "committed")
        self._set_state(
            "running",
            phase="holding",
            message=f"槽 {target} 完成：{committed} 点已提交"
            + (f"，{failed_points} 点失败" if failed_points else ""),
        )
        self.publish(ctx)
        return {
            "status": "sampled" if not failed_points else "degraded",
            "slot_index": target,
            "slot_count": slot_count,
            "late_by_s": late_by_s,
            "committed": committed,
            "failed_points": failed_points,
            "reconciled_points": reconciled,
            "missed_slots": len(self._journal.missed),
            "rows": committed_rows,
            "batch_refs": [row.get("batch_ref") for row in committed_rows if row.get("batch_ref")],
            "power": power.to_dict(),
            "temp": temperature.to_dict(),
            "elapsed_s": self._elapsed(ctx),
            "remaining_s": max(0.0, float(self.plan.duration_s) - self._elapsed(ctx)),
            "clock_source": self.clock_source,
            "last_mean_image": self._last_mean_image if self.plan.publish_images else None,
            "last_rms_image": self._last_rms_image if self.plan.publish_images else None,
        }

    # -- row builders --------------------------------------------------------
    def _calibration_id_for(self, point: DriftWorkPoint) -> str:
        record = self.calibration_index.find(point)
        return str(record.get("calibration_id") or "") if record else ""

    def _point_row(
        self,
        point: DriftWorkPoint,
        metric: PointMetrics | None,
        evidence: BatchEvidence | None,
        slot: int,
        *,
        status: str,
        error: str = "",
        ctx: Any = None,
        late_by_s: float = 0.0,
        power_source: str = "",
        temp_source: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        epoch = self._epoch(ctx)
        row: dict[str, Any] = {
            "record_type": "point",
            "schema": POINT_SCHEMA,
            "slot_index": int(slot),
            "point_id": point.point_id,
            "point_index": self.plan.work_points.index(point),
            "group": self.plan.group_of(point),
            "temperature_c": float(point.temperature_c),
            "hold_c": float(self.plan.hold_c),
            "gpol_v": float(point.gpol_v),
            "integration_us": int(point.integration_us),
            "frames": int(point.resolved_frames(self.plan)),
            "discard": int(point.resolved_discard(self.plan)),
            "mean_dn": None,
            "rms_dn": None,
            "bn_dn": None,
            "vn_dn": None,
            "diff_noise_dn": None,
            "temporal_noise_dn": None,
            "spatial_rms_dn": None,
            "effective_pixel_ratio": None,
            "saturated_ratio": None,
            "valid_pixels": None,
            "saturated_pixels": None,
            "frame_count": None,
            "well_fill_ratio": None,
            "saturation_gap": None,
            "saturation_guard_ratio": float(self.plan.saturation_guard_ratio),
            "calibration_id": self._calibration_id_for(point),
            "nuc_applied": False,
            "batch_ref": evidence.batch_ref if evidence is not None else "",
            "batch_source": evidence.source if evidence is not None else "",
            "pixel_inverted": evidence.pixel_inverted if evidence is not None else self._pixel_inverted,
            "clock_source": self.clock_source,
            "sampled_at": _iso_from_epoch(epoch),
            "sampled_epoch": float(epoch),
            "elapsed_s": self._elapsed(ctx),
            "late_by_s": float(max(0.0, late_by_s)),
            "status": str(status),
            "error": str(error),
            "metrics_source": self._metrics_source if metric is not None else "",
            "power_source": str(power_source),
            "temp_source": str(temp_source),
            "note": str(note),
        }
        if metric is not None:
            row.update(metric.to_dict())
            row["point_id"] = point.point_id
            extras = dict(metric.extras or {})
            if extras:
                row["noise3d_org"] = extras.get("noise3d_org")
                row["noise3d_nuc"] = extras.get("noise3d_nuc")
                row["netd_mk"] = extras.get("netd_mk")
                row["blind"] = extras.get("blind")
                row["flicker_org"] = extras.get("flicker_org")
                row["flicker_nuc"] = extras.get("flicker_nuc")
                for key, value in _flatten_scalar_metrics(extras).items():
                    row[f"metrics_{key}"] = value
            saturation = float(point.saturation_dn) if float(point.saturation_dn) > 0 else 0.0
            if saturation > 0:
                fill = float(metric.mean_dn) / saturation
                guard = float(self.plan.saturation_guard_ratio)
                row["well_fill_ratio"] = fill
                row["saturation_gap"] = fill - guard if guard > 0 else None
                row["well_fill_gap"] = row["saturation_gap"]
        return row

    def _calibration_row(
        self,
        point: DriftWorkPoint,
        metric: PointMetrics,
        evidence: BatchEvidence,
        group: str,
        *,
        status: str,
        calibration_id: str = "",
        bn_passed: bool | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        epoch = self._epoch(self._ctx)
        row: dict[str, Any] = {
            "record_type": "calibration",
            "schema": CALIBRATION_SCHEMA,
            "slot_index": -1,
            "point_id": point.point_id,
            "point_index": self.plan.work_points.index(point),
            "group": str(group),
            "temperature_c": float(point.temperature_c),
            "hold_c": float(self.plan.hold_c),
            "gpol_v": float(point.gpol_v),
            "integration_us": int(point.integration_us),
            "frames": int(evidence.frames_count or point.resolved_frames(self.plan)),
            "discard": int(self.plan.discard),
            "calibration_id": str(calibration_id),
            "nuc_applied": False,
            "batch_ref": evidence.batch_ref,
            "batch_source": evidence.source,
            "pixel_inverted": evidence.pixel_inverted,
            "clock_source": self.clock_source,
            "sampled_at": _iso_from_epoch(epoch),
            "sampled_epoch": float(epoch),
            "elapsed_s": self._elapsed(self._ctx),
            "late_by_s": 0.0,
            "status": str(status),
            "error": "",
            "metrics_source": self._metrics_source,
            "power_source": "",
            "temp_source": "",
            "note": str(note),
        }
        row.update(metric.to_dict())
        row["point_id"] = point.point_id
        extras = dict(metric.extras or {})
        if extras:
            row["noise3d_org"] = extras.get("noise3d_org")
            row["noise3d_nuc"] = extras.get("noise3d_nuc")
            row["netd_mk"] = extras.get("netd_mk")
            row["blind"] = extras.get("blind")
            row["flicker_org"] = extras.get("flicker_org")
            row["flicker_nuc"] = extras.get("flicker_nuc")
            for key, value in _flatten_scalar_metrics(extras).items():
                row[f"metrics_{key}"] = value
        saturation = float(point.saturation_dn) if float(point.saturation_dn) > 0 else 0.0
        if saturation > 0:
            fill = float(metric.mean_dn) / saturation
            guard = float(self.plan.saturation_guard_ratio)
            row["well_fill_ratio"] = fill
            row["saturation_gap"] = fill - guard if guard > 0 else None
            row["well_fill_gap"] = row["saturation_gap"]
        if bn_passed is not None:
            row["bn_passed"] = bool(bn_passed)
        return row




    # -- UI aggregates -------------------------------------------------------
    def _series_from_rows(self, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        ordered = sorted(
            rows,
            key=lambda row: (
                _as_int(row.get("point_index"), 0),
                _as_float(row.get("elapsed_s"), 0.0) or 0.0,
            ),
        )
        history: dict[str, list[Mapping[str, Any]]] = {}
        series: list[dict[str, Any]] = []
        for row in ordered:
            point_id = str(row.get("point_id") or "")
            history.setdefault(point_id, []).append(row)
            current = history[point_id]
            metrics_api = _drift_metrics_api()
            if metrics_api is not None:
                slope = metrics_api.linear_drift_dn_per_min(current)
                noise = metrics_api.noise_1f_dn(current)
            else:
                slope = _linear_slope_minutes(
                    [
                        (_as_float(item.get("elapsed_s"), 0.0) or 0.0, _as_float(item.get("mean_dn"), 0.0))
                        for item in current
                        if _as_float(item.get("mean_dn"), None) is not None
                    ]
                )
                noise = _noise_1f(current)
            bn_value = _median(
                [
                    _as_float(item.get("bn_dn"), None)
                    for item in current
                    if _as_float(item.get("bn_dn"), None) is not None
                ]
            )
            flicker = (
                metrics_api.flicker_index(noise, bn_value)
                if metrics_api is not None
                else ((noise / bn_value) if (noise is not None and bn_value and bn_value > 0) else None)
            )
            drift_gap = slope - float(self.plan.drift_limit_dn_per_min) if slope is not None else None
            flicker_gap = flicker - float(self.plan.flicker_limit) if flicker is not None else None
            gaps = [value for value in (drift_gap, flicker_gap) if value is not None]
            series.append(
                {
                    "point_id": point_id,
                    "slot_index": _as_int(row.get("slot_index"), -1),
                    "elapsed_s": _as_float(row.get("elapsed_s"), 0.0),
                    "mean_dn": _as_float(row.get("mean_dn"), None),
                    "rms_dn": _as_float(row.get("rms_dn"), None),
                    "bn_dn": _as_float(row.get("bn_dn"), None),
                    "well_fill_ratio": _as_float(row.get("well_fill_ratio"), None),
                    "saturation_gap": _as_float(row.get("saturation_gap"), None),
                    "drift_dn_per_min": slope,
                    "flicker_index": flicker,
                    "gap": max(gaps) if gaps else None,
                    "committed_at": str(row.get("sampled_at") or ""),
                }
            )
        return series

    def series(self) -> dict[str, list[dict[str, Any]]]:
        if self._journal is None:
            return {"35": [], "20": [], "hold": [], "bn": []}
        calibration = self._journal.calibration_rows
        points = self._journal.rows
        hold_group = self.plan.group_of(self.plan.hold_points[0]) if self.plan.hold_points else "20"
        return {
            "35": self._series_from_rows(
                [row for row in calibration if str(row.get("group")) == "35"]
            ),
            "20": self._series_from_rows(
                [row for row in calibration if str(row.get("group")) == "20"]
            ),
            "hold": self._series_from_rows(
                [
                    row
                    for row in points
                    if str(row.get("status")) == "committed" and str(row.get("group")) == hold_group
                ]
            ),
            "bn": self._series_from_rows(
                [row for row in calibration if str(row.get("group")) == "bn"]
            ),
        }

    def ui_rows(self) -> list[dict[str, Any]]:
        if self._journal is None:
            return []
        by_point: dict[str, list[dict[str, Any]]] = {}
        for row in self._journal.rows:
            by_point.setdefault(str(row.get("point_id") or ""), []).append(row)
        calibration_by_point: dict[str, list[dict[str, Any]]] = {}
        for row in self._journal.calibration_rows:
            calibration_by_point.setdefault(str(row.get("point_id") or ""), []).append(row)
        metrics_api = _drift_metrics_api()
        if metrics_api is not None:
            self._metrics_source = "drift_metrics"
        provisional = metrics_api is None and self._metrics_source != "drift_metrics_hook"
        rows: list[dict[str, Any]] = []
        for index, point in enumerate(self.plan.work_points):
            point_rows = sorted(
                by_point.get(point.point_id, []),
                key=lambda row: (
                    _as_float(row.get("elapsed_s"), 0.0) or 0.0,
                    _as_int(row.get("slot_index"), -1),
                ),
            )
            calibrations = calibration_by_point.get(point.point_id, [])
            committed = [row for row in point_rows if str(row.get("status")) == "committed"]
            failed = [row for row in point_rows if str(row.get("status")) == "failed"]
            missed = [row for row in point_rows if str(row.get("status")) == "missed"]
            group_calibrations = [
                row for row in calibrations if str(row.get("group")) == self.plan.group_of(point)
            ]
            last_calibration = (
                group_calibrations[-1] if group_calibrations else (calibrations[-1] if calibrations else None)
            )
            last = committed[-1] if committed else last_calibration
            samples = len(committed)
            slope = _linear_slope_minutes(
                [
                    (_as_float(row.get("elapsed_s"), 0.0) or 0.0, _as_float(row.get("mean_dn"), 0.0))
                    for row in committed
                    if _as_float(row.get("mean_dn"), None) is not None
                ]
            )
            noise = _noise_1f(committed)
            bn_value = _median(
                [
                    _as_float(row.get("bn_dn"), None)
                    for row in (committed if committed else calibrations)
                    if _as_float(row.get("bn_dn"), None) is not None
                ]
            )
            flicker = (
                metrics_api.flicker_index(noise, bn_value)
                if metrics_api is not None
                else ((noise / bn_value) if (noise is not None and bn_value and bn_value > 0) else None)
            )
            drift_limit = float(self.plan.drift_limit_dn_per_min)
            flicker_limit = float(self.plan.flicker_limit)
            drift_gap = slope - drift_limit if slope is not None else None
            flicker_gap = flicker - flicker_limit if flicker is not None else None
            effective = _as_float(last.get("effective_pixel_ratio"), None) if last else None
            saturated = _as_float(last.get("saturated_ratio"), None) if last else None
            guard = float(self.plan.saturation_guard_ratio)
            well_fill = _as_float(last.get("well_fill_ratio"), None) if last else None
            if well_fill is None and last is not None:
                saturation_dn = _as_float(last.get("saturation_dn"), None)
                mean_value = _as_float(last.get("mean_dn"), None)
                if saturation_dn and mean_value is not None and saturation_dn > 0:
                    well_fill = mean_value / saturation_dn
            saturation_gap = (
                well_fill - guard if (guard > 0 and well_fill is not None) else None
            )
            metrics_eval = None
            if metrics_api is not None and committed:
                try:
                    metrics_eval = metrics_api.evaluate_drift_point(
                        committed,
                        drift_limit_dn_per_min=drift_limit,
                        flicker_limit=flicker_limit,
                        bn_dn=bn_value,
                        min_samples=max(1, int(self.plan.min_samples_for_verdict)),
                        well_fill_ratio=well_fill,
                        guard_ratio=guard,
                        saturated_ratio=saturated,
                        max_saturated_ratio=float(self.plan.max_saturated_ratio),
                    )
                    slope = metrics_eval.get("drift_dn_per_min")
                    noise = metrics_eval.get("noise_1f")
                    flicker = metrics_eval.get("flicker_index")
                    drift_gap = metrics_eval.get("drift_gap")
                    flicker_gap = metrics_eval.get("flicker_gap")
                except Exception:
                    metrics_eval = None
            notes: list[str] = []
            if last is not None and str(last.get("note") or ""):
                notes.append(str(last.get("note")))
            if not committed:
                notes.append("仅标定/无长测样本" if calibrations else "无有效样本")
            if failed:
                notes.append(f"失败 {len(failed)} 点")
            if missed:
                notes.append(f"中断补记 {len(missed)} 点")
            if provisional:
                notes.append("noise_1f/flicker_index 为临时定义，待指标黄金向量对齐")
            if effective is not None and effective < float(self.plan.min_valid_ratio):
                verdict = "fail"
                notes.append(f"有效像元 {effective:.3f} < {self.plan.min_valid_ratio:g}")
            elif saturated is not None and saturated > float(self.plan.max_saturated_ratio):
                verdict = "fail"
                notes.append(f"饱和率 {saturated:.3f} > {self.plan.max_saturated_ratio:g}")
            elif guard > 0 and well_fill is not None and well_fill > guard:
                verdict = "fail"
                notes.append(f"阱填充率 {well_fill:.3f} 超过 {guard:.0%} 饱和防线")
            elif guard > 0 and samples > 0 and well_fill is None:
                verdict = "invalid"
                notes.append("缺少阱填充率，无法判定饱和防线")
            elif samples < max(1, int(self.plan.min_samples_for_verdict)):
                verdict = "invalid"
            elif any(value is not None and value > 0 for value in (drift_gap, flicker_gap)):
                verdict = "fail"
            elif slope is None or flicker is None:
                verdict = "invalid"
            else:
                verdict = "pass"
            if metrics_eval is not None:
                verdict = str(metrics_eval.get("verdict") or verdict)
                metric_note = str(metrics_eval.get("note") or "")
                if metric_note:
                    notes.append(metric_note)
            metric_errors = sorted(
                str(value)
                for key, value in (last or {}).items()
                if key.startswith("metrics_") and key.endswith("_error") and value
            )
            if metric_errors and samples > 0:
                verdict = "invalid"
                notes.append("指标缺失/异常: " + "；".join(metric_errors[:3]))
            rows.append(
                {
                    "point_id": point.point_id,
                    "point_index": index,
                    "group": self.plan.group_of(point),
                    "temp_c": float(point.temperature_c),
                    "gpol_v": float(point.gpol_v),
                    "tint_us": int(point.integration_us),
                    "frames": int(point.resolved_frames(self.plan)),
                    "samples": samples,
                    "mean_dn": _as_float(last.get("mean_dn"), None) if last else None,
                    "rms_dn": _as_float(last.get("rms_dn"), None) if last else None,
                    "bn_dn": bn_value,
                    "vn_dn": _as_float(last.get("vn_dn"), None) if last else None,
                    "diff_noise_dn": _as_float(last.get("diff_noise_dn"), None) if last else None,
                    "noise3d_org_T": _as_float((last or {}).get("metrics_noise3d_org_sigma_t_dn"), None),
                    "noise3d_org_TI": _as_float((last or {}).get("metrics_noise3d_org_sigma_tv_dn"), None),
                    "noise3d_org_TJ": _as_float((last or {}).get("metrics_noise3d_org_sigma_th_dn"), None),
                    "noise3d_org_TIJ": _as_float((last or {}).get("metrics_noise3d_org_sigma_tvh_dn"), None),
                    "noise3d_nuc_IJ": _as_float((last or {}).get("metrics_noise3d_nuc_sigma_vh_dn"), None),
                    "noise3d_nuc_I": _as_float((last or {}).get("metrics_noise3d_nuc_sigma_v_dn"), None),
                    "noise3d_nuc_J": _as_float((last or {}).get("metrics_noise3d_nuc_sigma_h_dn"), None),
                    "netd_mk": _as_float((last or {}).get("netd_mk"), None),
                    "blind_rate": _as_float(((last or {}).get("blind") or {}).get("total_bad_rate"), None),
                    "flicker_org_pixels": _as_float(((last or {}).get("flicker_org") or {}).get("pre_spatial_flicker_count"), None),
                    "flicker_nuc_pixels": _as_float(((last or {}).get("flicker_nuc") or {}).get("post_spatial_flicker_count"), None),
                    "drift_dn_per_min": slope,
                    "flicker_index": flicker,
                    "noise_1f": noise,
                    "drift_limit": drift_limit,
                    "flicker_limit": flicker_limit,
                    "drift_gap": drift_gap,
                    "flicker_gap": flicker_gap,
                    "well_fill_ratio": well_fill,
                    "saturation_gap": saturation_gap,
                    "well_fill_gap": saturation_gap,
                    "saturation_guard_ratio": guard,
                    "verdict": verdict,
                    "run_state": self._state,
                    "committed_at": str(last.get("sampled_at") or "") if last else "",
                    "clock_source": self.clock_source,
                    "note": "；".join(dict.fromkeys(note for note in notes if note)),
                }
            )
        return rows

    # -- operator notes / safe-boundary drain -------------------------------
    def _drain_note_requests(self, ctx: Any = None) -> int:
        """Move UI notes from ``ctx.vars["drift_note_requests"]`` into the journal.

        UI never appends directly to ``drift_notes`` (publish owns that list), so operator
        remarks queued while paused are drained at the next safe boundary and survive
        CSV/HTML export.
        """
        if ctx is None or self._journal is None:
            return 0
        try:
            requests = ctx.get_var("drift_note_requests")
        except Exception:  # pragma: no cover - duck-typed ctx
            return 0
        if not requests or not isinstance(requests, (list, tuple)):
            return 0
        drained = 0
        for item in list(requests):
            if isinstance(item, Mapping):
                text = _as_text(item.get("text") or item.get("message") or item.get("note"))
                elapsed = _as_float(item.get("elapsed_s"), None)
            else:
                text = _as_text(item)
                elapsed = None
            if not text:
                continue
            when = elapsed if elapsed is not None else self._elapsed(ctx)
            self._journal.event(
                f"[操作员备注] {text} (t={float(when):.3f}s)",
                level="note",
                phase=self._phase,
            )
            drained += 1
        if drained:
            self._journal.save()
        try:
            ctx.set_var("drift_note_requests", [])
        except Exception:  # pragma: no cover
            pass
        return drained

    # -- ctx.vars publishing (zero Qt UI contract) ---------------------------
    def ui_state(self, ctx: Any = None) -> str:
        if self._state == "idle":
            return "idle"
        if self._state == "finished":
            return "finished"
        if self._state in {"failed"}:
            return "failed"
        if self._state == "stopped":
            return "stopped"
        if self._state == "stopping" or self._stop_event.is_set():
            return "stopping"
        paused = self._pause_requested or self._paused_active
        if ctx is not None:
            try:
                snapshot = ctx.pause_state()
                paused = paused or bool(snapshot.requested or snapshot.active)
            except Exception:  # pragma: no cover - duck-typed
                pass
        return "paused" if paused else "running"

    def publish(self, ctx: Any = None) -> None:
        if ctx is None:
            return
        try:
            self._drain_note_requests(ctx)
            status = self.status(ctx)
            series = self.series()
            rows = self.ui_rows()
            state_ui = self.ui_state(ctx)
            paused = state_ui == "paused"
            epoch = self._epoch(ctx)
            if paused and self._paused_since_epoch is None:
                self._paused_since_epoch = epoch
            if not paused:
                self._paused_since_epoch = None
            current_point: DriftWorkPoint | None = None
            current_id = str(self._current.get("point_id") or "")
            if current_id:
                current_point = next(
                    (point for point in self.plan.work_points if point.point_id == current_id), None
                )
            if current_point is None and self.plan.hold_points:
                current_point = self.plan.hold_points[0]
            group = str(self._current.get("group") or "")
            if not group and current_point is not None:
                group = self.plan.group_of(current_point)
            notes = list(self._journal.notes[-200:]) if self._journal is not None else []
            for warning in _as_sequence(self._preflight.get("warnings")):
                notes.append({"at": self._iso(ctx), "level": "warning", "message": str(warning)})
            last_batch = ""
            if self._journal is not None:
                for row in reversed(self._journal.rows):
                    if str(row.get("status")) == "committed" and row.get("batch_ref"):
                        last_batch = str(row.get("batch_ref"))
                        break
            payload: dict[str, Any] = {
                "drift_state": state_ui,
                "drift_message": (
                    "已暂停，将于下一安全边界继续（跨槽将记录 missed_slots）"
                    if paused
                    else self._message or status.message
                ),
                "drift_power_ok": bool(self._power_ok),
                "drift_point_id": current_point.point_id if current_point is not None else "",
                "drift_point_index": (
                    self.plan.work_points.index(current_point) if current_point is not None else -1
                ),
                "drift_point_total": len(self.plan.work_points),
                "drift_group": group,
                "drift_temp_c": (
                    float(current_point.temperature_c)
                    if current_point is not None
                    else float(self.plan.hold_c)
                ),
                "drift_gpol_v": float(current_point.gpol_v) if current_point is not None else 0.0,
                "drift_tint_us": int(current_point.integration_us) if current_point is not None else 0,
                "drift_frames": (
                    int(current_point.resolved_frames(self.plan)) if current_point is not None else 0
                ),
                "drift_slot_index": int(status.slot_index),
                "drift_elapsed_s": float(status.elapsed_s),
                "drift_budget_s": float(status.budget_s),
                "drift_remaining_s": float(status.remaining_s),
                "drift_coverage_s": float(status.coverage_s),
                "drift_sampled_until_s": float(status.sampled_until_s),
                "drift_completion_note": status.completion_note,
                "drift_stopped": self._state == "stopped",
                "drift_missed_slots": int(status.missed_slots),
                "drift_last_committed": status.last_committed,
                "drift_committed_count": int(status.committed_points),
                "drift_batch_id": last_batch or self._last_batch_ref,
                "drift_rows": rows,
                "drift_series_35": series.get("35", []),
                "drift_series_20": series.get("20", []),
                "drift_series_20_low": series.get("20", []),
                "drift_series_hold": series.get("hold", []),
                "drift_series_20_hold": series.get("hold", []),
                "drift_series_bn": series.get("bn", []),
                "drift_notes": notes,
                "drift_preflight_ok": bool(self._preflight.get("preflight_ok", False)),
                "drift_preflight_issues": list(_as_sequence(self._preflight.get("issues"))),
                "drift_preflight_warnings": list(_as_sequence(self._preflight.get("warnings"))),
                "drift_work_points": [
                    {
                        **point.to_dict(),
                        "point_index": index,
                        "group": self.plan.group_of(point),
                    }
                    for index, point in enumerate(self.plan.work_points)
                ],
                "drift_budget_summary": self.plan.budget_summary(),
                "drift_paused": bool(paused),
                "drift_paused_since_s": (
                    max(0.0, epoch - self._paused_since_epoch)
                    if paused and self._paused_since_epoch is not None
                    else 0.0
                ),
                "drift_pause_reason": (
                    str(getattr(ctx.pause_state(), "reason", "")) if paused else ""
                ),
                "drift_clock_source": self.clock_source,
                "drift_output_dir": str(self.output_dir),
            }
            if self.plan.publish_images and self._last_mean_image is not None:
                payload["drift_last_mean_image"] = _image_list(self._last_mean_image)
                payload["drift_last_rms_image"] = _image_list(self._last_rms_image)
            if not ctx.get_var("recipe_polarity"):
                if self._pixel_inverted is not None:
                    payload["recipe_polarity"] = "inverted" if self._pixel_inverted else "normal"
            payload["recipe_polarity_locked"] = bool(
                self._pixel_inverted is not None or self._state not in {"idle"}
            )
            ctx.update_vars(payload)
        except Exception as exc:  # pragma: no cover - publishing must never break a run
            if self._journal is not None:
                try:
                    self._journal.event(f"发布进度变量失败: {exc}", level="warning")
                    self._journal.save()
                except Exception:
                    pass

    # -- standalone verification / batch analysis ---------------------------
    def verify_bn(self, ctx: Any = None, *, point_id: str = "") -> dict[str, Any]:
        if ctx is not None:
            self._ctx = ctx
        self._ensure_runtime()
        if point_id:
            points = (self.plan.point_by_id(point_id),)
        else:
            points = self.plan.hold_points
        if not points:
            raise DriftConfigError("没有可验证的工作点")
        power = self._confirm_power(points[0], ctx)
        if not power.confirmed:
            self._fail_critical(f"Bₙ 验证前供电未确认：{power.detail}", ctx)
        self._settle_temperature(float(self.plan.low_c), ctx, soak=False)
        groups: "OrderedDict[str, list[DriftWorkPoint]]" = OrderedDict()
        for point in points:
            groups.setdefault(point.acquisition_key(self.plan), []).append(point)
        rows: list[dict[str, Any]] = []
        failures: list[str] = []
        for _gid, group_points in groups.items():
            record = self.calibration_index.find(group_points[0])
            if record is None:
                raise DriftCalibrationError(f"工作点 {group_points[0].point_id} 尚未标定，无法验证 Bₙ")
            reference = _as_float(record.get("bn_reference_dn"), None)
            if reference is None:
                raise DriftCalibrationError(f"工作点 {group_points[0].point_id} 标定记录缺少 Bₙ 参考值")
            candidates = list(group_points) + [
                item
                for item in self.plan.work_points
                if item.acquisition_key(self.plan) == group_points[0].acquisition_key(self.plan)
            ]
            reference_point = next(
                (
                    item
                    for item in candidates
                    if abs(float(item.temperature_c) - float(self.plan.low_c)) <= 1e-6
                ),
                group_points[0],
            )
            template = replace(
                reference_point,
                frames=int(self.plan.calib_frames),
                discard=int(self.plan.discard),
            )
            self._set_current(template, "bn")
            try:
                evidence = self._acquire(template, -4, ctx, expected_frames=int(self.plan.calib_frames))
                metrics, stats = self._analyze(evidence, group_points, ctx)
            except DriftBatchMismatch as exc:
                self._fail_critical(f"Bₙ 复验出现错批: {exc}", ctx)
                raise
            calibration_mask = self._calibration_valid_mask(group_points[0])
            combined_valid = stats.valid_mask
            if calibration_mask is not None:
                combined_valid = stats.valid_mask & calibration_mask
            check_stats = replace(
                stats, valid_mask=combined_valid, valid_pixels=int(combined_valid.sum())
            )
            bn_verify = self._independent_bn(check_stats)
            check = self._bn_check(reference, bn_verify)
            tolerance = float(check["tolerance_dn"])
            residual = float(check["residual_dn"])
            passed = bool(check["passed"])
            spatial_residual = None
            nuc_maps = self._nuc_for(group_points[0], required=False)
            if nuc_maps is not None:
                np_mod = _require_numpy()
                k_map, b_effective_map = nuc_maps
                corrected_mean = k_map * np_mod.asarray(stats.mean_image, dtype="float64") + b_effective_map
                valid = combined_valid
                if bool(valid.any()):
                    spatial_residual = float(np_mod.std(corrected_mean[valid]))
            spatial_passed = (
                spatial_residual is not None
                and spatial_residual <= float(self.plan.bn_spatial_tolerance_dn)
            )
            passed = bool(passed and spatial_passed)
            for point, metric in zip(group_points, metrics):
                current = self.calibration_index.find(point) or dict(record)
                current.update(
                    {
                        "bn_verify_dn": float(bn_verify),
                        "bn_residual_dn": float(residual),
                        "bn_rel_residual": float(residual / max(abs(reference), 1e-9)),
                        "bn_tolerance_dn": float(tolerance),
                        "verified_at": self._iso(ctx),
                        "verify_batch": evidence.batch_ref,
                        "last_verify_spatial_residual_dn": spatial_residual,
                        "last_verify_spatial_passed": spatial_passed,
                        "last_verify_at": self._iso(ctx),
                        "last_bn_passed": bool(passed),
                    }
                )
                self.calibration_index.record(current)
                row = self._calibration_row(
                    point,
                    metric,
                    evidence,
                    "bn",
                    status="calibrated" if passed else "failed",
                    calibration_id=str(current.get("calibration_id") or ""),
                    bn_passed=bool(passed),
                    note="" if passed else "独立 Bₙ 复验未通过",
                )
                row["bn_reference_dn"] = float(reference)
                row["bn_residual_dn"] = float(residual)
                row["bn_spatial_residual_dn"] = spatial_residual
                row["bn_spatial_passed"] = spatial_passed
                self._journal.append_calibration_row(row)
                rows.append(row)
                if not passed:
                    failures.append(point.point_id)
        self.publish(ctx)
        result = {
            "passed": not failures,
            "failures": failures,
            "rows": rows,
            "bn_dn": _median([_as_float(row.get("bn_dn"), None) for row in rows]),
            "clock_source": self.clock_source,
        }
        if failures:
            self._fail_critical("独立 Bₙ 复验未通过: " + ", ".join(failures), ctx)
        return result

    def analyze_batch(
        self,
        ctx: Any = None,
        *,
        batch_ref: str = "",
        point_ids: Sequence[str] | str = (),
        apply_nuc: bool = True,
    ) -> dict[str, Any]:
        self._ensure_runtime()
        if isinstance(point_ids, str):
            selected = [item.strip() for item in point_ids.split(",") if item.strip()]
        else:
            selected = [str(item) for item in point_ids]
        points = [self.plan.point_by_id(item) for item in selected] if selected else list(self.plan.hold_points)
        if not points:
            raise DriftConfigError("同一批次分析没有工作点")
        ref = str(batch_ref or getattr(self.session, "_last_batch_ref", "") or "")
        batches = getattr(self.session, "_batches", None)
        if not ref or not isinstance(batches, Mapping) or ref not in batches:
            raise DriftBatchMismatch(
                f"批次 {ref or '(空)'} 不在会话缓存中；显式旧 ref 失效时绝不重采"
            )
        frames = batches[ref]
        evidence = BatchEvidence(
            frames=frames,
            batch_ref=ref,
            source="session_cache",
            pixel_inverted=getattr(self.session, "batch_pixel_inverted", lambda _ref: None)(ref)
            if callable(getattr(self.session, "batch_pixel_inverted", None))
            else None,
        )
        if apply_nuc:
            metrics, stats = self._analyze(evidence, points, ctx)
        else:
            metrics, stats = analyze_same_batch(
                frames,
                points,
                nuc_by_point={},
                saturation_dn=float(points[0].saturation_dn),
                source="session_cache",
            )
            self._metrics_source = "independent_temporal_diff"
        return {
            "batch_ref": ref,
            "point_count": len(points),
            "rows": [metric.to_dict() for metric in metrics],
            "mean_image": _image_list(stats.mean_image),
            "rms_image": _image_list(stats.time_std_image),
            "mean_dn": _median([metric.mean_dn for metric in metrics]),
            "metrics_source": self._metrics_source,
            "saturation_dn": float(points[0].saturation_dn),
        }

    # -- run / finalize -------------------------------------------------------
    def run(
        self,
        ctx: Any = None,
        *,
        soak: bool = True,
        force_calibration: bool = False,
        export: bool = True,
    ) -> DriftRunResult:
        if not self._run_lock.acquire(blocking=False):
            raise DriftStateError("长测服务已在运行")
        try:
            if ctx is not None:
                self._ctx = ctx
            self._ensure_runtime()
            self._set_state("running", phase="preflight", message="长测启动")
            try:
                report = self.preflight(ctx)
                if not report.get("preflight_ok"):
                    issues = "；".join(str(item) for item in _as_sequence(report.get("issues")))
                    self._fail_critical(f"预检未通过: {issues}", ctx)
                missing = []
                for point in self.plan.work_points:
                    record = self.calibration_index.find(point)
                    if record is None or not _as_bool(record.get("bn_passed"), False):
                        missing.append(point)
                if force_calibration or missing:
                    self.calibrate(ctx, soak=soak)
                else:
                    self._calibration_ids = [
                        str(record.get("calibration_id"))
                        for point in self.plan.work_points
                        for record in (self.calibration_index.find(point),)
                        if record is not None
                    ]
                    self.log("复用已有标定（独立 Bₙ 已通过）", ctx=ctx)
                self.begin_hold(ctx, soak=soak)
                while self._journal.next_slot < int(self.plan.slot_count):
                    self._raise_if_stopped(ctx)
                    outcome = self.sample_slot(ctx, wait=True)
                    if str(outcome.get("status")) == "completed":
                        break
                if self._wait_budget_end(ctx):
                    raise DriftStopped("长测已取消")
                self._finalize("finished", ctx=ctx, export=export)
            except DriftStopped as exc:
                self._finalize("stopped", error=str(exc), ctx=ctx, export=export)
            except CriticalFaultError as exc:
                self._finalize("failed", error=str(exc), ctx=ctx, export=export)
            except DriftError as exc:
                self._finalize("failed", error=str(exc), ctx=ctx, export=export)
            except Exception as exc:  # unexpected station error still finalizes the journal
                self._finalize("failed", error=str(exc), ctx=ctx, export=export)
        finally:
            self._run_lock.release()
        return self.result()

    def result(self) -> DriftRunResult:
        status = self.status()
        exports = dict(self._export_paths)
        if self._journal is not None and not exports:
            exports = {str(k): str(v) for k, v in _as_dict(self._journal.data.get("exports")).items()}
        return DriftRunResult(
            state=self._state,
            phase=self._phase,
            error=self._error,
            committed_points=status.committed_points,
            missed_slots=status.missed_slots,
            slot_count=status.slot_count,
            elapsed_s=status.elapsed_s,
            coverage_s=status.coverage_s,
            sampled_until_s=status.sampled_until_s,
            completion_note=status.completion_note,
            clock_source=self.clock_source,
            calibration_ids=tuple(self._calibration_ids),
            exports=exports,
            output_dir=str(self.output_dir),
        )

    def finalize(self, ctx: Any = None) -> DriftRunResult:
        self._finalize("finished", ctx=ctx)
        return self.result()

    def _wait_budget_end(self, ctx: Any = None) -> bool:
        """Wait out the budget tail after the last slot; returns True when cancelled.

        Sampling coverage is ``(slot_count-1)*slot_s`` (last slot deadline); the budget
        end may be up to one slot later.  Waiting here makes ``elapsed_s`` truthful
        without inventing samples, and pause/cancel remain cooperative.
        """
        if self._hold_start_epoch is None:
            return False
        target = float(self._hold_start_epoch) + float(self.plan.duration_s)
        if self._epoch(ctx) >= target:
            return bool(ctx is not None and ctx.is_stopped())
        self.log(
            f"全部槽已提交，等待预算末尾 {target - self._epoch(ctx):g}s 后收尾",
            ctx=ctx,
        )
        try:
            self._wait_until(target, ctx)
        except DriftStopped:
            return True
        return bool(ctx is not None and ctx.is_stopped())

    def complete(self, ctx: Any = None) -> None:
        """Close a slot-loop run (no export): UI's final export node calls this."""
        if self._state in {"finished", "failed", "stopped"}:
            return
        stopped = bool(ctx is not None and ctx.is_stopped()) or self._state == "stopping"
        if not stopped:
            stopped = self._wait_budget_end(ctx)
        if stopped:
            self._set_state(
                "stopped",
                phase="stopped",
                message="长测已停止并收尾（已提交点保留，未完成槽未补采）",
                error="操作员停止；已提交点保留",
            )
        else:
            self._set_state("finished", phase="finished", message="长测完成并收尾")
        self.publish(ctx)

    def _finalize(self, state: str, *, error: str = "", ctx: Any = None, export: bool = True) -> None:
        if ctx is not None:
            self._ctx = ctx
        self._ensure_runtime()
        if state == "finished" and not error:
            self._message = "长测完成并收尾"
        elif state == "stopped":
            self._message = "长测已停止并收尾（已提交点保留）"
        else:
            self._message = "长测失败并收尾: " + (error or self._error)
        exports: dict[str, str] = {}
        export_error = ""
        if export:
            try:
                exports = self.export_all(ctx, state=state)
            except Exception as exc:
                export_error = str(exc)
        if export_error:
            state = "failed"
            error = (error + "；" if error else "") + f"导出失败: {export_error}"
        self._export_paths.update(exports)
        self._state = state
        self._phase = "finished" if state == "finished" else ("stopped" if state == "stopped" else "failed")
        self._error = error
        if export_error:
            self._message = "长测失败并收尾: " + error
        try:
            self._journal.data["exports"] = dict(self._export_paths)
            self._journal.set_state(state, phase=self._phase, error=error)
        except DriftCommitError as exc:  # pragma: no cover - disk-full at final write
            self._error = (self._error + "；" if self._error else "") + str(exc)
        self.publish(ctx)

    # -- export --------------------------------------------------------------
    def _export_path(self, name: str, suffix: str) -> Path:
        candidate = Path(name)
        if not candidate.is_absolute():
            candidate = self.output_dir / candidate
        if candidate.suffix.lower() != suffix:
            candidate = candidate.with_suffix(suffix)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        return _unique_path(candidate)

    def export_csv(
        self,
        path: str | Path | None = None,
        *,
        include_calibration: bool = True,
        detail: bool = False,
        state: str | None = None,
    ) -> str:
        """Export every journal sample plus the group summary and calibration rows.

        ``record_type`` values:

        * ``sample`` — one row per ``journal.rows`` entry (every slot × point, all
          statuses), so a 3-slot × 2-point run yields exactly 6 sample rows.  No
          sample is collapsed to "latest committed per point".
        * ``point`` — the UI comparison row (group summary) per work point.
        * ``calibration`` — calibration / independent-Bn records.
        * ``missed`` — journal missed-slot entries (explicit gap, no fake sample).
        * ``run_summary`` — final state, slot/point counts and error.

        The run state is taken from the explicit ``state`` argument, else the
        journal ``state``, else the service state — never inferred from a
        translated message.  Columns are :data:`UI_ROW_FIELDS`; UTF-8-SIG, atomic
        write, never overwrites a previous run.
        """

        self._ensure_runtime()
        if self._journal is None or not any(
            row.get("status") == "committed" for row in self._journal.rows
        ):
            raise DriftConfigError("没有已提交的长测采样行，拒绝导出空 CSV")

        def resolve_state() -> str:
            if state is not None and str(state):
                return str(state)
            journal_state = None
            if self._journal is not None:
                journal_state = self._journal.data.get("state")
            return str(journal_state or self._state)

        resolved_state = resolve_state()
        status = replace(self.status(), state=resolved_state)

        def nested(row: Mapping[str, Any], key: str) -> Mapping[str, Any]:
            value = row.get(key)
            return value if isinstance(value, Mapping) else {}

        def row_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
            org = nested(row, "noise3d_org")
            nuc = nested(row, "noise3d_nuc")
            blind = nested(row, "blind")
            flicker_org = nested(row, "flicker_org")
            flicker_nuc = nested(row, "flicker_nuc")
            return {
                "noise3d_org_T": row.get("noise3d_org_T", org.get("sigma_t_dn")),
                "noise3d_org_TI": row.get("noise3d_org_TI", org.get("sigma_tv_dn")),
                "noise3d_org_TJ": row.get("noise3d_org_TJ", org.get("sigma_th_dn")),
                "noise3d_org_TIJ": row.get("noise3d_org_TIJ", org.get("sigma_tvh_dn")),
                "noise3d_org_total_dn": row.get(
                    "noise3d_org_total_dn", row.get("metrics_noise3d_org_total_dn")
                ),
                "noise3d_nuc_IJ": row.get("noise3d_nuc_IJ", nuc.get("sigma_vh_dn")),
                "noise3d_nuc_I": row.get("noise3d_nuc_I", nuc.get("sigma_v_dn")),
                "noise3d_nuc_J": row.get("noise3d_nuc_J", nuc.get("sigma_h_dn")),
                "netd_mk": row.get("netd_mk"),
                "blind_rate": row.get("blind_rate", blind.get("total_bad_rate")),
                "blind_total_bad_count": blind.get("total_bad_count"),
                "blind_valid_ratio": blind.get("valid_ratio"),
                "flicker_org_pixels": flicker_org.get("pre_spatial_flicker_count"),
                "flicker_org_ratio_percent": flicker_org.get("pre_spatial_flicker_ratio"),
                "flicker_org_temporal_pixels": flicker_org.get("pre_temporal_jump_count"),
                "flicker_nuc_pixels": flicker_nuc.get("post_spatial_flicker_count"),
                "flicker_nuc_ratio_percent": flicker_nuc.get("post_spatial_flicker_ratio"),
                "flicker_nuc_temporal_pixels": flicker_nuc.get("post_temporal_jump_count"),
            }

        def base_record(row: Mapping[str, Any], record_type: str) -> dict[str, Any]:
            record = {"record_type": record_type}
            for key in UI_ROW_FIELDS:
                record[key] = row.get(key)
            record.update(row_metrics(row))
            # journal rows use the long-form keys; expose both contracts
            record["temp_c"] = row.get("temp_c", row.get("temperature_c"))
            record["hold_c"] = row.get("hold_c", self.plan.hold_c)
            record["tint_us"] = row.get("tint_us", row.get("integration_us"))
            record["sampled_at"] = row.get("sampled_at") or row.get("committed_at")
            record["committed_at"] = row.get("committed_at") or row.get("sampled_at")
            record["bn_hold_s"] = row.get("bn_hold_s", self.plan.bn_hold_s)
            record["bn_hold_interval_s"] = row.get("bn_hold_interval_s")
            record["status"] = row.get("status") or (
                "committed" if record_type == "sample" else ""
            )
            record["run_state"] = row.get("run_state") or resolved_state
            record["saturation_guard_ratio"] = row.get(
                "saturation_guard_ratio", self.plan.saturation_guard_ratio
            )
            record["well_fill_gap"] = row.get(
                "well_fill_gap", row.get("saturation_gap")
            )
            return record

        # Latest sample/calibration row per point is still needed to enrich the
        # one-row-per-point group summary, but samples below are never collapsed.
        latest_by_point: dict[str, dict[str, Any]] = {}
        for journal_row in self._journal.calibration_rows:
            latest_by_point[str(journal_row.get("point_id") or "")] = dict(journal_row)
        for journal_row in self._journal.rows:
            point_key = str(journal_row.get("point_id") or "")
            merged_row = dict(latest_by_point.get(point_key, {}))
            merged_row.update(dict(journal_row))
            latest_by_point[point_key] = merged_row

        if detail:
            fields = list(POINT_ROW_FIELDS) + ["note"]
            records = list(self._journal.rows)
            target = self._export_path(str(path or "drift_detail.csv"), ".csv")
        else:
            fields = ["record_type"] + list(UI_ROW_FIELDS)
            records: list[dict[str, Any]] = []

            # 1) every journal sample (slot × point), preserving status and time
            for journal_row in self._journal.rows:
                records.append(base_record(journal_row, "sample"))

            # 2) group summary (one comparison row per work point)
            for row in self.ui_rows():
                journal_row = latest_by_point.get(str(row.get("point_id") or ""), {})
                merged = dict(journal_row)
                merged.update({key: value for key, value in row.items() if value is not None})
                record = base_record(merged, "point")
                record["samples"] = row.get("samples")
                record["verdict"] = row.get("verdict")
                record["status"] = str(journal_row.get("status") or "committed")
                record["run_state"] = str(row.get("run_state") or resolved_state)
                record["slot_index"] = (
                    journal_row.get("slot_index") if journal_row else -1
                )
                record["elapsed_s"] = journal_row.get("elapsed_s")
                record["sampled_at"] = (
                    journal_row.get("sampled_at") or row.get("committed_at")
                )
                record["calibration_id"] = journal_row.get("calibration_id")
                records.append(record)

            # 3) calibration / independent-Bn records
            if include_calibration:
                for row in self._journal.calibration_rows:
                    record = base_record(row, "calibration")
                    record["temp_c"] = row.get("temperature_c")
                    record["tint_us"] = row.get("integration_us")
                    record["samples"] = 1
                    record["slot_index"] = row.get("slot_index")
                    record["elapsed_s"] = row.get("elapsed_s")
                    record["sampled_at"] = row.get("sampled_at")
                    record["status"] = str(row.get("status") or "calibrated")
                    record["verdict"] = (
                        "pass" if _as_bool(row.get("bn_passed"), True) else "fail"
                    )
                    record["bn_reference_dn"] = row.get("bn_reference_dn")
                    record["bn_residual_dn"] = row.get("bn_residual_dn")
                    record["note"] = row.get("note")
                    records.append(record)

            # 4) explicit missed slots (journal gap, never fabricated samples)
            for item in self._journal.missed:
                records.append(
                    {
                        "record_type": "missed",
                        "slot_index": item.get("slot_index"),
                        "status": "missed",
                        "run_state": resolved_state,
                        "sampled_at": item.get("at"),
                        "note": item.get("reason"),
                        "clock_source": status.clock_source,
                    }
                )

            # 5) run summary
            summary_note = (
                f"phase={status.phase}; coverage_s={float(status.coverage_s):.3f}; "
                f"missed_slots={int(status.missed_slots)}; "
                f"completion_note={status.completion_note or '—'}; "
                f"error={status.error or '—'}"
            )
            records.append(
                {
                    "record_type": "run_summary",
                    "point_id": "",
                    "group": "",
                    "status": status.state,
                    "run_state": status.state,
                    "samples": int(status.committed_points),
                    "frames": int(status.slot_count),
                    "elapsed_s": float(status.elapsed_s),
                    "clock_source": status.clock_source,
                    "note": summary_note,
                }
            )
            target = self._export_path(str(path or self.plan.export_csv_name), ".csv")

        buffer = io.StringIO()
        writer = csv.DictWriter(
            buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\r\n"
        )
        writer.writeheader()
        for record in records:
            writer.writerow({key: _jsonable(record.get(key)) for key in fields})
        writer_fn = self.hooks.write_text or _atomic_write_text
        try:
            writer_fn(target, "\ufeff" + buffer.getvalue())
        except OSError as exc:
            raise DriftCommitError(f"导出 CSV 失败 {target}: {exc}") from exc
        return str(target)

    def export_html(
        self,
        path: str | Path | None = None,
        *,
        notes: Sequence[Any] | None = None,
        state: str | None = None,
    ) -> str:
        """Single-file offline report with every journal sample (slot × point).

        The run state comes from the explicit ``state`` argument, else the journal
        ``state``, else the service state — never from a translated message.
        """

        self._ensure_runtime()
        if self._journal is None or not any(
            row.get("status") == "committed" for row in self._journal.rows
        ):
            raise DriftConfigError("没有已提交的长测采样行，拒绝导出空 HTML")
        target = self._export_path(str(path or self.plan.export_html_name), ".html")

        if state is not None and str(state):
            resolved_state = str(state)
        else:
            resolved_state = str(
                (self._journal.data.get("state") if self._journal is not None else "")
                or self._state
            )
        resolved_error = str(self._error)
        if not resolved_error and self._journal is not None:
            resolved_error = str(self._journal.data.get("error") or "")
        status = replace(self.status(), state=resolved_state, error=resolved_error)
        # ui_rows() refreshes the service metrics source; capture the value the
        # analysis actually produced before rendering so the report cannot claim
        # drift_metrics when the run used another estimator.
        metrics_source = str(self._metrics_source)
        series = self.series()
        rows = self.ui_rows()
        merged_notes: list[str] = []
        for item in notes or ():
            if isinstance(item, Mapping):
                merged_notes.append(str(item.get("message") or item))
            else:
                merged_notes.append(str(item))
        for item in self._journal.notes:
            message = str(item.get("message") or "")
            if message and message not in merged_notes:
                merged_notes.append(message)
        document = render_report_html(
            plan=self.plan,
            status=status,
            ui_rows=rows,
            calibration_rows=self._journal.calibration_rows,
            series=series,
            missed=self._journal.missed,
            sample_rows=self._journal.rows,
            notes=merged_notes[-300:],
            metrics_source=metrics_source,
            output_dir=str(self.output_dir),
        )
        writer_fn = self.hooks.write_text or _atomic_write_text
        try:
            writer_fn(target, document)
        except OSError as exc:
            raise DriftCommitError(f"导出 HTML 失败 {target}: {exc}") from exc
        return str(target)

    def export_all(self, ctx: Any = None, *, state: str | None = None) -> dict[str, str]:
        notes = None
        if ctx is not None:
            try:
                notes = ctx.get_var("drift_notes")
            except Exception:  # pragma: no cover
                notes = None
        csv_path = self.export_csv(state=state)
        html_path = self.export_html(notes=notes, state=state)
        self._export_paths.update({"csv": csv_path, "html": html_path})
        self._journal.set_exports(self._export_paths)
        return {"csv": csv_path, "html": html_path}


# --------------------------------------------------------------------------- HTML report


def _flatten_scalar_metrics(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}_{key}".strip("_")
        if isinstance(value, Mapping):
            out.update(_flatten_scalar_metrics(value, name))
        elif value is None or isinstance(value, (bool, int, float, str)):
            out[name] = value
    return out


def _fmt(value: Any, digits: int = 3) -> str:
    number = _as_float(value, None)
    if number is None:
        return "—"
    if abs(number) >= 1000:
        return f"{number:.0f}"
    return f"{number:.{digits}f}"


def render_series_svg(
    series: Sequence[Mapping[str, Any]],
    title: str,
    plan: DriftPlan,
    missed: Sequence[Mapping[str, Any]] = (),
    *,
    width: int = 760,
    height: int = 250,
) -> str:
    rows = [row for row in series if _as_float(row.get("mean_dn"), None) is not None]
    if not rows:
        return f'<p class="muted">暂无数据：{html.escape(title)}</p>'
    x_values = [_as_float(row.get("elapsed_s"), 0.0) or 0.0 for row in rows]
    if len({round(value, 6) for value in x_values}) < 2:
        x_values = [float(index) for index in range(len(rows))]
        x_label = "样本序号"
    else:
        x_label = "时间 (s)"
    y_values = [float(_as_float(row.get("mean_dn"), 0.0) or 0.0) for row in rows]
    x_min, x_max = min(x_values), max(x_values)
    y_min, y_max = min(y_values), max(y_values)
    if x_max - x_min <= 1e-9:
        x_max = x_min + 1.0
    if y_max - y_min <= 1e-9:
        y_max = y_min + 1.0
    pad_left, pad_right, pad_top, pad_bottom = 58, 16, 30, 38
    plot_w = max(10, width - pad_left - pad_right)
    plot_h = max(10, height - pad_top - pad_bottom)

    def sx(value: float) -> float:
        return pad_left + (value - x_min) / (x_max - x_min) * plot_w

    def sy(value: float) -> float:
        return pad_top + (y_max - value) / (y_max - y_min) * plot_h

    colors = ("#2f7ed8", "#d9534f", "#2ca02c", "#9467bd", "#e377c2", "#8c564b")
    by_point: dict[str, list[tuple[int, Mapping[str, Any], float]]] = {}
    for index, (row, x_value) in enumerate(zip(rows, x_values)):
        by_point.setdefault(str(row.get("point_id") or "point"), []).append((index, row, x_value))
    parts: list[str] = []
    for series_index, (point_id, items) in enumerate(by_point.items()):
        color = colors[series_index % len(colors)]
        segment: list[tuple[float, float]] = []
        segments: list[list[tuple[float, float]]] = []
        previous: Mapping[str, Any] | None = None
        for _index, row, x_value in items:
            y_value = float(_as_float(row.get("mean_dn"), 0.0) or 0.0)
            if previous is not None:
                prev_slot = _as_int(previous.get("slot_index"), -1)
                slot = _as_int(row.get("slot_index"), -1)
                prev_x = float(_as_float(previous.get("elapsed_s"), 0.0) or 0.0)
                gap = (
                    (prev_slot >= 0 and slot >= 0 and slot - prev_slot > 1)
                    or abs(x_value - prev_x) > max(1.5 * float(plan.slot_s), 1.0)
                )
                if gap:
                    segments.append(segment)
                    segment = []
            segment.append((sx(x_value), sy(y_value)))
            previous = row
        if segment:
            segments.append(segment)
        for segment_points in segments:
            if len(segment_points) >= 2:
                path = " ".join(f"{x:.1f},{y:.1f}" for x, y in segment_points)
                parts.append(
                    f'<polyline fill="none" stroke="{color}" stroke-width="1.8" points="{path}" />'
                )
            for x, y in (segment_points if len(segment_points) <= 60 else segment_points[:60]):
                parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.2" fill="{color}" />')
        label_x = pad_left + 8 + (series_index % 4) * 150
        label_y = pad_top + 14 + (series_index // 4) * 14
        parts.append(
            f'<rect x="{label_x - 6}" y="{label_y - 9}" width="8" height="8" fill="{color}" />'
            f'<text x="{label_x + 4}" y="{label_y}" font-size="10" fill="#333">{html.escape(point_id)}</text>'
        )
    if missed:
        hold_start_elapsed = 0.0
        for item in missed:
            slot = _as_int(item.get("slot_index"), -1)
            if slot < 0:
                continue
            x_value = slot * float(plan.slot_s) - hold_start_elapsed
            if x_min <= x_value <= x_max:
                x = sx(x_value)
                parts.append(
                    f'<line x1="{x:.1f}" y1="{pad_top}" x2="{x:.1f}" y2="{pad_top + plot_h}" '
                    'stroke="#d9534f" stroke-width="1" stroke-dasharray="3,3" opacity="0.7" />'
                )
    ticks: list[str] = []
    for index in range(4):
        value = y_min + (y_max - y_min) * index / 3.0
        y = sy(value)
        ticks.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{pad_left + plot_w}" y2="{y:.1f}" stroke="#e5e5e5" />'
            f'<text x="{pad_left - 6}" y="{y + 3:.1f}" font-size="10" text-anchor="end" fill="#555">{_fmt(value, 1)}</text>'
        )
    for index in range(4):
        value = x_min + (x_max - x_min) * index / 3.0
        x = sx(value)
        ticks.append(
            f'<text x="{x:.1f}" y="{pad_top + plot_h + 16}" font-size="10" text-anchor="middle" fill="#555">{_fmt(value, 1)}</text>'
        )
    return (
        f'<figure class="chart"><figcaption>{html.escape(title)}</figcaption>'
        f'<svg viewBox="0 0 {width} {height}" role="img">'
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#fff" />'
        + "".join(ticks)
        + f'<text x="{pad_left + plot_w / 2:.0f}" y="{height - 6}" font-size="10" text-anchor="middle" fill="#555">{html.escape(x_label)}</text>'
        + f'<text x="12" y="{pad_top + plot_h / 2:.0f}" font-size="10" text-anchor="middle" fill="#555" transform="rotate(-90 12 {pad_top + plot_h / 2:.0f})">均值 (DN)</text>'
        + "".join(parts)
        + "</svg></figure>"
    )


def render_report_html(
    *,
    plan: DriftPlan,
    status: DriftStatus,
    ui_rows: Sequence[Mapping[str, Any]],
    calibration_rows: Sequence[Mapping[str, Any]],
    series: Mapping[str, Sequence[Mapping[str, Any]]],
    missed: Sequence[Mapping[str, Any]],
    sample_rows: Sequence[Mapping[str, Any]] = (),
    notes: Sequence[str] = (),
    metrics_source: str,
    output_dir: str,
) -> str:
    """Single-file offline HTML: summary + per-point/calibration detail + charts.

    No script, no external link, no image file: charts are inline SVG and all CSS
    is embedded.  The per-point detail table uses :data:`UI_ROW_FIELDS` (the same
    machine contract as CSV) so the report carries the real ORG four / NUC three
    terms, fixed-reference NETD mK, blind-pixel counts, raw/NUC flicker (px and %),
    true Bn and the separately named differential noise.  A stopped/failed run is
    always banner-flagged with its error; it is never rendered as finished.
    """

    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    numeric = {
        "temp_c", "gpol_v", "frames", "samples", "mean_dn", "rms_dn", "bn_dn",
        "bn_reference_dn", "bn_residual_dn", "vn_dn", "diff_noise_dn",
        "noise3d_org_T", "noise3d_org_TI", "noise3d_org_TJ", "noise3d_org_TIJ",
        "noise3d_org_total_dn", "noise3d_nuc_IJ", "noise3d_nuc_I", "noise3d_nuc_J",
        "netd_mk", "blind_rate", "blind_total_bad_count", "blind_valid_ratio",
        "flicker_org_pixels", "flicker_org_ratio_percent", "flicker_org_temporal_pixels",
        "flicker_nuc_pixels", "flicker_nuc_ratio_percent", "flicker_nuc_temporal_pixels",
        "well_fill_ratio", "saturation_gap", "well_fill_gap", "saturation_guard_ratio",
        "drift_dn_per_min", "flicker_index", "noise_1f", "drift_limit", "flicker_limit",
        "drift_gap", "flicker_gap", "tint_us", "elapsed_s", "slot_index", "discard",
        "frame_count", "bn_hold_s", "bn_hold_interval_s",
    }
    labels = {
        "point_id": "工作点",
        "slot_index": "槽号",
        "group": "分组",
        "status": "采样状态",
        "run_state": "运行状态",
        "temp_c": "温度 (°C)",
        "hold_c": "hold (°C)",
        "gpol_v": "GPOL (V)",
        "tint_us": "Tint (μs)",
        "frames": "计划帧数",
        "discard": "丢弃帧",
        "frame_count": "实际帧数",
        "samples": "样本/槽数",
        "sampled_at": "采样时间",
        "elapsed_s": "已运行 (s)",
        "committed_at": "提交时间",
        "clock_source": "时钟",
        "calibration_id": "标定 ID",
        "bn_hold_s": "Bn 保持设定 (s)",
        "bn_hold_interval_s": "Bn 实际间隔 (s)",
        "metrics_source": "指标来源",
        "mean_dn": "均值 mean_dn (DN)",
        "rms_dn": "RMS (DN)",
        "bn_dn": "真实 Bn 偏置 (DN)",
        "bn_reference_dn": "Bn 参考 (DN)",
        "bn_residual_dn": "Bn 残差 (DN)",
        "vn_dn": "Vn 时域 σ (DN)",
        "diff_noise_dn": "差分噪声 (DN)",
        "noise3d_org_T": "ORG σ_t (DN)",
        "noise3d_org_TI": "ORG σ_tv (DN)",
        "noise3d_org_TJ": "ORG σ_th (DN)",
        "noise3d_org_TIJ": "ORG σ_tvh (DN)",
        "noise3d_org_total_dn": "ORG 总噪声 (DN)",
        "noise3d_nuc_IJ": "NUC σ_vh (DN)",
        "noise3d_nuc_I": "NUC σ_v (DN)",
        "noise3d_nuc_J": "NUC σ_h (DN)",
        "netd_mk": "NETD (mK, 固定参考)",
        "blind_rate": "盲元率 (%)",
        "blind_total_bad_count": "盲元数 (px)",
        "blind_valid_ratio": "有效像元比 (ratio)",
        "flicker_org_pixels": "原始闪元 (px)",
        "flicker_org_ratio_percent": "原始闪元率 (%)",
        "flicker_org_temporal_pixels": "原始时间跳变 (px)",
        "flicker_nuc_pixels": "NUC 闪元 (px)",
        "flicker_nuc_ratio_percent": "NUC 闪元率 (%)",
        "flicker_nuc_temporal_pixels": "NUC 时间跳变 (px)",
        "well_fill_ratio": "阱填充率 (ratio)",
        "saturation_gap": "饱和缺口 (ratio)",
        "well_fill_gap": "阱填充缺口 (ratio)",
        "saturation_guard_ratio": "饱和防线 (ratio)",
        "drift_dn_per_min": "漂移 (DN/min)",
        "flicker_index": "闪变指数",
        "noise_1f": "1/f 噪声 (DN)",
        "drift_limit": "漂移限值 (DN/min)",
        "flicker_limit": "闪变限值",
        "drift_gap": "漂移缺口 (DN/min)",
        "flicker_gap": "闪变缺口",
        "verdict": "判定",
        "note": "备注",
    }

    def label(key: str) -> str:
        return labels.get(key, key)

    def cell(key: str, value: Any) -> str:
        if key in numeric:
            return _fmt(value)
        if isinstance(value, bool):
            return "是" if value else "否"
        return html.escape(str(value if value is not None else "—"))

    def table(header: Sequence[str], rows: Sequence[Mapping[str, Any]], empty: str) -> str:
        return (
            "<table><thead><tr>"
            + "".join(f"<th>{html.escape(label(key))}</th>" for key in header)
            + "</tr></thead><tbody>"
            + (
                "".join(
                    "<tr" + (f' class="verdict-{html.escape(str(row.get("verdict") or ""))}"' if row.get("verdict") else "") + ">"
                    + "".join(f"<td>{cell(key, row.get(key))}</td>" for key in header)
                    + "</tr>"
                    for row in rows
                )
                or f'<tr><td colspan="{max(1, len(header))}">{html.escape(empty)}</td></tr>'
            )
            + "</tbody></table>"
        )

    compare_header = (
        "point_id", "slot_index", "group", "status", "temp_c", "gpol_v", "tint_us",
        "samples", "mean_dn", "rms_dn", "bn_dn", "vn_dn", "diff_noise_dn", "netd_mk",
        "blind_rate", "flicker_org_pixels", "flicker_nuc_pixels", "drift_dn_per_min",
        "flicker_index", "verdict", "note",
    )
    comparison = table(compare_header, ui_rows, "无已提交工作点")
    # every (slot_index, point_id) from the journal, not one collapsed row/point
    sample_detail = table(UI_ROW_FIELDS, sample_rows, "journal 中没有采样行")
    detail = table(UI_ROW_FIELDS, ui_rows, "无逐点明细")
    calibration_header = (
        "point_id", "group", "status", "sampled_at", "mean_dn", "rms_dn", "bn_dn",
        "bn_reference_dn", "bn_residual_dn", "vn_dn", "diff_noise_dn", "noise3d_org_T",
        "noise3d_org_TI", "noise3d_org_TJ", "noise3d_org_TIJ", "noise3d_nuc_IJ",
        "noise3d_nuc_I", "noise3d_nuc_J", "netd_mk", "blind_total_bad_count",
        "flicker_org_pixels", "flicker_nuc_pixels", "calibration_id",
        "bn_hold_s", "bn_hold_interval_s", "note",
    )
    calibration = table(calibration_header, calibration_rows, "无标定记录")
    charts = "".join(
        render_series_svg(series.get(key, ()), title, plan, missed)
        for key, title in (
            ("35", "35 °C 标定序列"),
            ("hold", f"hold {plan.hold_c:g} °C 长测序列"),
            ("20", "20 °C 独立 Bn 参考序列"),
            ("bn", "独立 Bn 复验序列"),
        )
    )
    note_items = "".join(f"<li>{html.escape(str(item))}</li>" for item in notes) or "<li>无</li>"
    missed_items = "".join(
        f"<li>槽 {_as_int(item.get('slot_index'), -1)}: {html.escape(str(item.get('reason') or ''))}"
        f" @ {html.escape(str(item.get('at') or ''))}</li>"
        for item in missed
    ) or "<li>无</li>"
    banners: list[str] = []
    if status.state != "finished":
        detail_text = {
            "stopped": "操作员停止/中断：已提交点保留，未采槽不补采，本报告不是完整长测归档。",
            "failed": "长测失败并收尾：已提交点保留，失败原因见下方 error，本报告不是完整长测归档。",
        }.get(status.state, f"运行状态 {status.state}：报告不完整。")
        banners.append(
            f'<p class="warn"><strong>未完成长测（{html.escape(status.state)}）</strong>：'
            f"{html.escape(detail_text)}"
            + (f" 错误：{html.escape(status.error)}" if status.error else "")
            + "</p>"
        )
    if status.clock_source == "virtual":
        banners.append(
            '<p class="warn"><strong>虚拟/离线时钟</strong>：本报告时间由 virtual 时钟推进，'
            "不得作为实机长测计时证据。</p>"
        )
    if metrics_source == "drift_metrics":
        source_note = "指标来源：drift_metrics（纯算法，已对齐 C++ 黄金向量）。"
    else:
        source_note = (
            f"指标来源：{metrics_source or '未知'}"
            "（临时/非 drift_metrics）— noise_1f / flicker_index 为临时定义，"
            "不能作为 GJB 结论。"
        )
    style = (
        "body{font-family:Segoe UI,Microsoft YaHei,sans-serif;margin:24px;color:#222;background:#fff}"
        "h1{font-size:20px}h2{font-size:15px;margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}"
        "table{border-collapse:collapse;width:100%;font-size:12px;margin-top:8px}"
        "th,td{border:1px solid #ddd;padding:4px 6px;text-align:left;white-space:nowrap}"
        "th{background:#f6f6f6}tr.verdict-pass td{background:#f2fbf2}tr.verdict-fail td{background:#fdf2f2}"
        "tr.verdict-invalid td{color:#777}.muted{color:#777}.warn{background:#fff6e5;border-left:4px solid #e0a000;padding:8px}"
        ".chart{margin:12px 0}.chart figcaption{font-size:12px;color:#444;margin-bottom:4px}"
        "svg{width:100%;height:auto;border:1px solid #eee}footer{margin-top:28px;font-size:11px;color:#777}"
    )
    summary = (
        "<table><tbody>"
        f"<tr><th>状态</th><td>{html.escape(status.state)} / {html.escape(status.phase)}</td></tr>"
        f"<tr><th>消息</th><td>{html.escape(status.message)}</td></tr>"
        f"<tr><th>错误</th><td>{html.escape(status.error or '—')}</td></tr>"
        f"<tr><th>时钟来源</th><td>{html.escape(status.clock_source)}</td></tr>"
        f"<tr><th>计划</th><td>hold {plan.hold_c:g}°C；{plan.slot_count} 槽 × {plan.slot_s:g}s；"
        f"预算 {plan.duration_s:g}s</td></tr>"
        f"<tr><th>已提交点 / 错过槽 / 总槽</th><td>{status.committed_points} / "
        f"{status.missed_slots} / {status.slot_count}</td></tr>"
        f"<tr><th>运行/覆盖/采样至 (s)</th><td>{float(status.elapsed_s):.3f} / "
        f"{float(status.coverage_s):.3f} / {float(status.sampled_until_s):.3f}</td></tr>"
        f"<tr><th>完成说明</th><td>{html.escape(status.completion_note or '—')}</td></tr>"
        f"<tr><th>标定 ID</th><td>{html.escape(', '.join(status.calibration_ids) or '—')}</td></tr>"
        "</tbody></table>"
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>FPA 长测报告 {html.escape(plan.recipe_id)}</title><style>{style}</style></head><body>"
        f"<h1>FPA 长测报告 — {html.escape(plan.recipe_id)} v{html.escape(plan.recipe_version)}</h1>"
        f'<p class="muted">生成时间 (UTC): {html.escape(generated)}；导出时间戳以本行为准；'
        f"运行目录：<code>{html.escape(output_dir)}</code></p>"
        + "".join(banners)
        + f'<p class="warn">{html.escape(source_note)}</p>'
        f"<p class=\"muted\">{html.escape(EXPORT_UNIT_LEGEND)}</p>"
        + "<h2>运行摘要</h2>"
        + summary
        + "<h2>全工作点比较（组汇总/可读）</h2>"
        + comparison
        + f"<h2>逐槽采样明细（journal 全量：{len(sample_rows)} 行，slot × point）</h2>"
        + sample_detail
        + "<h2>逐点明细（真实 Bn / Vn / 差分噪声 / ORG 四 / NUC 三 / NETD / 盲元 / 闪元）</h2>"
        + detail
        + "<h2>标定与独立 Bn 验证</h2>"
        + calibration
        + "<h2>趋势</h2>"
        + charts
        + "<h2>错过/暂停跨槽</h2><ul>"
        + missed_items
        + "</ul>"
        + "<h2>备注</h2><ul>"
        + note_items
        + "</ul>"
        + "<footer>限制：未接真实硬件时本报告为离线/仿真结果；"
        "真实 Bn 为固定参考偏置（非时域差分），时域噪声单列 Vn，差分估计单列 diff_noise_dn；"
        "供电只读确认，服务不会自动上电；温度稳定性依赖工位控温回读；"
        "HTML 单文件离线（内嵌 SVG，无脚本、无外链）。</footer></body></html>"
    )


# --------------------------------------------------------------------------- CLI


def _csv_floats(text: str, default: Sequence[float]) -> tuple[float, ...]:
    values: list[float] = []
    for item in str(text or "").split(","):
        item = item.strip()
        if not item:
            continue
        number = _as_float(item, None)
        if number is None:
            raise DriftConfigError(f"无法解析数值列表项: {item!r}")
        values.append(float(number))
    return tuple(values) if values else tuple(default)


def _build_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m ir_test_runner.drift_service",
        description="FPA 长测离线服务（零 Qt）：35→20 标定、独立 Bₙ 验证、5h 分时抽样、CSV/HTML 导出。",
    )
    parser.add_argument("--smoke", action="store_true", help="运行 3 槽虚拟 E2E 冒烟并退出")
    parser.add_argument("--plan", default="", help="配方/计划 JSON/JSONC 路径")
    parser.add_argument("--resume", default="", help="从 drift_journal.json 恢复")
    parser.add_argument("--output-dir", default="", help="输出基目录（自动创建不覆盖的 run_* 子目录）")
    parser.add_argument("--duration-s", type=float, default=18000.0, help="长测预算秒数")
    parser.add_argument("--slot-s", type=float, default=300.0, help="采样槽周期秒数")
    parser.add_argument("--high-c", type=float, default=35.0, help="标定高点温度")
    parser.add_argument("--low-c", type=float, default=20.0, help="标定低点温度")
    parser.add_argument("--hold-c", type=float, default=None, help="长测 hold 温度（默认 low_c）")
    parser.add_argument("--gpol", default="0", help="逗号分隔 GPOL 工作点")
    parser.add_argument("--tint", default="0", help="逗号分隔积分时间 (us)")
    parser.add_argument("--frames", type=int, default=100, help="每槽每点帧数")
    parser.add_argument("--calib-frames", type=int, default=100, help="标定/验证帧数")
    parser.add_argument("--discard", type=int, default=12, help="每批丢弃帧数")
    parser.add_argument("--clock", choices=("auto", "virtual", "wall"), default="auto", help="时钟来源")
    parser.add_argument("--force-calibration", action="store_true", help="即使已有标定也重新标定")
    parser.add_argument("--no-export", action="store_true", help="不导出 CSV/HTML")
    parser.add_argument("--json", action="store_true", help="以 JSON 打印结果摘要")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import sys

    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.resume:
            service = DriftService.resume_from(args.resume)
        else:
            if args.plan:
                plan = DriftPlan.from_dict(load_recipe_json(args.plan))
            else:
                plan = DriftPlan.create(
                    high_c=args.high_c,
                    low_c=args.low_c,
                    hold_c=args.hold_c,
                    duration_s=900.0 if args.smoke else args.duration_s,
                    slot_s=300.0 if args.smoke else args.slot_s,
                    gpol_values=_csv_floats(args.gpol, DEFAULT_GPOL_VALUES),
                    tint_values=tuple(int(value) for value in _csv_floats(args.tint, DEFAULT_TINT_VALUES)),
                    frames=8 if args.smoke else args.frames,
                    calib_frames=8 if args.smoke else args.calib_frames,
                    discard=1 if args.smoke else args.discard,
                    clock_source=args.clock,
                )
            output_dir = args.output_dir
            if not output_dir:
                output_dir = str(Path(tempfile.mkdtemp(prefix="ir_drift_smoke_")) if args.smoke else Path.cwd() / "output")
            service = DriftService(
                plan,
                output_dir=output_dir,
                create_run_subdir=not args.smoke,
            )
        result = service.run(force_calibration=bool(args.force_calibration), export=not args.no_export)
        summary = result.to_dict()
        summary["rows"] = service.ui_rows()
        summary["missed"] = list(service._journal.missed) if service._journal is not None else []
        if args.json or args.smoke:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"状态: {result.state}  已提交: {result.committed_points}  错过槽: {result.missed_slots}")
            print(f"时钟: {result.clock_source}  输出: {result.output_dir}")
            for key, value in result.exports.items():
                print(f"  {key}: {value}")
        return 0 if result.state == "finished" else (3 if result.state == "stopped" else 2)
    except KeyboardInterrupt:
        return 130
    except DriftError as exc:
        print(f"长测失败: {exc}", file=sys.stderr)
        return 2




# --------------------------------------------------------------------------- UI aggregates


def _median(values: Sequence[float]) -> float | None:
    clean = sorted(float(value) for value in values if value is not None and _is_finite(value))
    if not clean:
        return None
    middle = len(clean) // 2
    if len(clean) % 2:
        return clean[middle]
    return 0.5 * (clean[middle - 1] + clean[middle])


def _linear_slope_minutes(pairs: Sequence[tuple[float, float]]) -> float | None:
    """Least-squares DN/minute slope over (elapsed_s, DN) pairs (``None`` if <2)."""
    points = [(float(x), float(y)) for x, y in pairs if _is_finite(x) and _is_finite(y)]
    if len(points) < 2:
        return None
    mean_x = sum(x for x, _y in points) / len(points)
    mean_y = sum(y for _x, y in points) / len(points)
    denominator = sum((x - mean_x) ** 2 for x, _y in points)
    if denominator <= 1e-12:
        return None
    slope_per_s = sum((x - mean_x) * (y - mean_y) for x, y in points) / denominator
    return float(slope_per_s * 60.0)


def _noise_1f(rows: Sequence[Mapping[str, Any]]) -> float | None:
    """Provisional low-frequency noise: std of slot means after removing a linear trend.

    Documented provisional definition until ``drift_metrics`` golden vectors are aligned;
    never presented as a verified GJB/1/f result.
    """
    pairs = [
        (_as_float(row.get("elapsed_s"), 0.0) or 0.0, _as_float(row.get("mean_dn"), 0.0))
        for row in rows
        if _as_float(row.get("mean_dn"), None) is not None
    ]
    if len(pairs) < 3:
        return None
    mean_x = sum(x for x, _y in pairs) / len(pairs)
    mean_y = sum(y for _x, y in pairs) / len(pairs)
    denominator = sum((x - mean_x) ** 2 for x, _y in pairs)
    if denominator <= 1e-12:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / denominator
    residuals = [y - (mean_y + slope * (x - mean_x)) for x, y in pairs]
    return float(math.sqrt(sum(value * value for value in residuals) / len(residuals)))


def _image_list(value: Any) -> list[list[float]] | None:
    if value is None or np is None:
        return None
    array = np.asarray(value, dtype="float64")
    if array.ndim != 2:
        return None
    return [[float(item) for item in row] for row in array.tolist()]

if __name__ == "__main__":  # pragma: no cover - exercised through subprocess tests
    raise SystemExit(main())
