from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import math
import threading
import time
from typing import Any

import numpy as np

from .contracts import DataSample

_SERIES_MAXLEN = 5000


class DataStore:
    """Thread-safe in-memory store for runtime scalars, images, series, and states."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scalars: dict[str, DataSample] = {}
        self._images: dict[str, tuple[int, np.ndarray]] = {}
        self._series: dict[tuple[str, str], deque[tuple[float, float]]] = {}
        self._states: dict[str, Any] = {}
        self._run_id: str = ""
        self._seq: int = 0

    def publish_scalar(
        self,
        source_id: str,
        value: Any,
        *,
        unit: str = "",
        quality: str = "valid",
        run_id: str | None = None,
    ) -> DataSample:
        with self._lock:
            if run_id is not None and self._run_id and run_id != self._run_id:
                return DataSample(
                    source_id=source_id,
                    value=value,
                    unit=unit,
                    timestamp_ns=time.time_ns(),
                    run_id=run_id,
                    sequence=self._seq,
                    quality="stale",
                )
            eff_quality = quality
            if (
                eff_quality == "valid"
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and not math.isfinite(float(value))
            ):
                eff_quality = "invalid"
            self._seq += 1
            sample = DataSample(
                source_id=source_id,
                value=value,
                unit=unit,
                timestamp_ns=time.time_ns(),
                run_id=self._run_id if run_id is None else run_id,
                sequence=self._seq,
                quality=eff_quality,
            )
            self._scalars[source_id] = sample
            return sample

    def get_sample(self, source_id: str) -> DataSample | None:
        with self._lock:
            return self._scalars.get(source_id)

    def get_scalar(self, source_id: str, default: Any = None) -> Any:
        with self._lock:
            sample = self._scalars.get(source_id)
            if sample is None or sample.quality != "valid":
                return default
            return sample.value

    def snapshot_scalars(self) -> dict[str, Any]:
        with self._lock:
            return {k: s.value for k, s in self._scalars.items() if s.quality == "valid"}

    def publish_image(self, source_id: str, image: np.ndarray) -> int:
        arr = np.array(image, copy=True)
        with self._lock:
            prev_rev = self._images[source_id][0] if source_id in self._images else 0
            rev = prev_rev + 1
            self._images[source_id] = (rev, arr)
            return rev

    def get_image(self, source_id: str) -> tuple[int, np.ndarray | None]:
        with self._lock:
            entry = self._images.get(source_id)
            if entry is None:
                return (0, None)
            return entry

    def append_event(
        self, x_key: str, x_val: float, y_map: Mapping[str, float]
    ) -> None:
        x_float = float(x_val)
        with self._lock:
            for y_key, y_val in y_map.items():
                key = (x_key, y_key)
                dq = self._series.get(key)
                if dq is None:
                    dq = deque(maxlen=_SERIES_MAXLEN)
                    self._series[key] = dq
                dq.append((x_float, float(y_val)))

    def get_series(self, x_key: str, y_key: str) -> tuple[list[float], list[float]]:
        with self._lock:
            dq = self._series.get((x_key, y_key))
            if not dq:
                return ([], [])
            xs = [pt[0] for pt in dq]
            ys = [pt[1] for pt in dq]
            return (xs, ys)

    def clear_series(self) -> None:
        with self._lock:
            self._series.clear()

    def clear_run_data(self, run_id: str = "") -> None:
        with self._lock:
            self._run_id = run_id
            self._scalars.clear()
            self._series.clear()
            for k in [key for key in self._images if key.startswith("analysis.")]:
                del self._images[k]

    def publish_state(self, state_id: str, value: Any) -> None:
        with self._lock:
            self._states[state_id] = value

    def get_state(self, state_id: str, default: Any = None) -> Any:
        with self._lock:
            return self._states.get(state_id, default)
