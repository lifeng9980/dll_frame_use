from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import threading
from typing import Any

import numpy as np


_SERIES_MAXLEN = 5000


class DataStore:
    """Thread-safe in-memory store for runtime scalars, images, series, and states."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scalars: dict[str, Any] = {}
        self._scalar_units: dict[str, str] = {}
        self._images: dict[str, tuple[int, np.ndarray]] = {}
        self._series: dict[tuple[str, str], deque[tuple[float, float]]] = {}
        self._states: dict[str, Any] = {}

    def publish_scalar(self, source_id: str, value: Any, *, unit: str = "") -> None:
        with self._lock:
            self._scalars[source_id] = value
            if unit:
                self._scalar_units[source_id] = unit

    def get_scalar(self, source_id: str, default: Any = None) -> Any:
        with self._lock:
            return self._scalars.get(source_id, default)

    def snapshot_scalars(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._scalars)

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

    def publish_state(self, state_id: str, value: Any) -> None:
        with self._lock:
            self._states[state_id] = value

    def get_state(self, state_id: str, default: Any = None) -> Any:
        with self._lock:
            return self._states.get(state_id, default)
