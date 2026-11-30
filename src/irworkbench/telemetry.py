"""Immutable per-source telemetry and CSV recording, without SDK or Qt access.

Only read attempts advance sequence/sample time. Disconnect invalidates the source
without inventing a read attempt. Age is measured since the last successful read.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import csv
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import threading
import time
from types import MappingProxyType


Scalar = str | int | float | bool | None
Source = tuple[str, int | None]
_EMPTY_VALUES: Mapping[str, Scalar] = MappingProxyType({})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_text(clock: Callable[[], datetime]) -> str:
    value = clock()
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("utc_now must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat()


def _source_key(device_id: str, channel: int | None) -> Source:
    if not isinstance(device_id, str) or not device_id.strip():
        raise ValueError("device_id must be a nonempty string")
    if channel is not None and (isinstance(channel, bool) or not isinstance(channel, int)):
        raise ValueError("channel must be an integer or None")
    return device_id, channel


def _freeze_values(values: dict[str, Scalar]) -> Mapping[str, Scalar]:
    if not isinstance(values, dict) or not values:
        raise ValueError("Successful telemetry requires a nonempty dictionary")
    copied = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key:
            raise ValueError("Telemetry value names must be nonempty strings")
        if type(value) not in (str, int, float, bool, type(None)):
            raise ValueError(f"Telemetry value {key!r} must be a Python scalar")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"Telemetry value {key!r} must be finite")
        copied[key] = value
    return MappingProxyType(copied)


@dataclass(frozen=True)
class TelemetrySample:
    device_id: str
    channel: int | None
    sequence: int
    sampled_at_utc: str | None
    last_success_utc: str | None
    age_s: float | None
    status: str
    error: str | None
    values: Mapping[str, Scalar]

    def at_age(self, age_s: float | None, stale_s: float) -> TelemetrySample:
        status = self.status
        if status == "fresh" and age_s is not None and age_s > stale_s:
            status = "stale"
        return replace(self, age_s=age_s, status=status,
                       values=self.values if status == "fresh" else _EMPTY_VALUES)


@dataclass
class _SourceState:
    sample: TelemetrySample
    last_success_mono: float | None = None


class Telemetry:
    """One registry with independent source histories and injectable clocks.

    Failed reads stay error until another attempt or disconnect. Only fresh success
    snapshots expose values; stale/error/disconnected snapshots retain success history.
    The short registry lock also permits status reads while a worker publishes samples.
    """

    def __init__(self, sources: Iterable[Source], stale_ms: int, *,
                 monotonic: Callable[[], float] = time.monotonic,
                 utc_now: Callable[[], datetime] = _utc_now):
        if isinstance(stale_ms, bool) or not isinstance(stale_ms, int) or stale_ms <= 0:
            raise ValueError("stale_ms must be a positive integer")
        self._stale_s = stale_ms / 1000.0
        self._monotonic = monotonic
        self._utc_now = utc_now
        self._lock = threading.RLock()
        self._states: dict[Source, _SourceState] = {}
        for device_id, channel in sources:
            key = _source_key(device_id, channel)
            if key in self._states:
                raise ValueError(f"Duplicate telemetry source: {key!r}")
            self._states[key] = _SourceState(TelemetrySample(
                device_id, channel, 0, None, None, None, "disconnected", None, _EMPTY_VALUES))

    def success(self, device_id: str, channel: int | None, values: dict[str, Scalar]) -> None:
        frozen = _freeze_values(values)
        with self._lock:
            state = self._states[_source_key(device_id, channel)]
            now = self._monotonic()
            stamp = _utc_text(self._utc_now)
            state.sample = replace(state.sample, sequence=state.sample.sequence + 1,
                                   sampled_at_utc=stamp, last_success_utc=stamp,
                                   age_s=0.0, status="fresh", error=None, values=frozen)
            state.last_success_mono = now

    def failure(self, device_id: str, channel: int | None, error: object) -> None:
        with self._lock:
            state = self._states[_source_key(device_id, channel)]
            state.sample = replace(state.sample, sequence=state.sample.sequence + 1,
                                   sampled_at_utc=_utc_text(self._utc_now), status="error",
                                   error=str(error), values=_EMPTY_VALUES)

    def disconnect(self, device_id: str, channel: int | None) -> None:
        with self._lock:
            state = self._states[_source_key(device_id, channel)]
            state.sample = replace(state.sample, status="disconnected", error=None,
                                   values=_EMPTY_VALUES)

    def snapshot(self) -> tuple[TelemetrySample, ...]:
        with self._lock:
            now = self._monotonic()
            result = []
            for state in self._states.values():
                sample = state.sample
                age = (max(0.0, now - state.last_success_mono)
                       if state.last_success_mono is not None else None)
                result.append(sample.at_age(age, self._stale_s))
            return tuple(result)


_SDK_FIELDS = (
    "output_enabled", "setpoint_v", "current_limit_a", "measured_v", "measured_a",
    "value", "mode", "unit", "actual_c", "setpoint_c", "stable", "voltage_mv", "raw_value",
)
_CSV_FIELDS = (
    "snapshot_time", "device_id", "channel", "sequence", "sampled_at_utc",
    "last_success_utc", "age_s", "status", "error", *_SDK_FIELDS, "values_json",
)


class TelemetryCsv:
    """Single-writer UTF-8 log; create exclusively, flush every write, propagate I/O errors.

    snapshot_time is the UTC log-write time shared by all rows in this write call;
    sampled_at_utc remains the individual source's latest read attempt time. Known SDK
    values have separate columns; values_json also preserves additional scalar fields.
    Closing this object only closes its file.
    """

    def __init__(self, path: Path | str, *, utc_now: Callable[[], datetime] = _utc_now):
        self._utc_now = utc_now
        self._closed = False
        self._stream = Path(path).open("x", encoding="utf-8", newline="")
        try:
            csv.DictWriter(self._stream, fieldnames=_CSV_FIELDS).writeheader()
            self._stream.flush()
        except BaseException:
            self._stream.close()
            raise

    def write(self, samples: Iterable[TelemetrySample]) -> None:
        if self._closed:
            raise ValueError("Telemetry CSV is closed")
        snapshot_time = _utc_text(self._utc_now)
        rows = []
        for sample in samples:
            # Never serialize historical values as current, even for caller-built samples.
            values = sample.values if sample.status == "fresh" else _EMPTY_VALUES
            row = {
                "snapshot_time": snapshot_time, "device_id": sample.device_id,
                "channel": sample.channel, "sequence": sample.sequence,
                "sampled_at_utc": sample.sampled_at_utc,
                "last_success_utc": sample.last_success_utc, "age_s": sample.age_s,
                "status": sample.status, "error": sample.error,
                **{key: values.get(key) for key in _SDK_FIELDS},
                "values_json": json.dumps(dict(values), ensure_ascii=False, allow_nan=False),
            }
            rows.append(row)
        csv.DictWriter(self._stream, fieldnames=_CSV_FIELDS).writerows(rows)
        self._stream.flush()

    def close(self) -> None:
        if not self._closed:
            try:
                self._stream.close()
            finally:
                self._closed = True
