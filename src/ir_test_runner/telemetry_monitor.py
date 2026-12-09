"""Zero-Qt background station telemetry (power monitor + independent DMM trend channel).

Two daemon threads, two independent stop events:

* the **power poll** periodically calls ``session.power_read`` and keeps a stale-aware
  snapshot of the detector supply (on/off, voltage, current, last-good monotonic stamp);
* the **DMM trend** periodically calls ``session.dmm_read`` and appends finite readings to
  a bounded ring buffer so a curve keeps recording while a flow powers the station on or
  off. The trend thread never touches flow execution state and is never stopped by it.

Every public method is thread-safe. Callbacks (``on_update`` / ``on_sample``) are always
invoked *outside* the monitor lock so they may call :meth:`snapshot` or stop a poll without
deadlocking. Transient hardware errors are recorded in ``power_error`` / ``dmm_error`` and
never escape a monitor thread.

This module must stay importable without Qt (no Qt binding, no GUI package); it is used
by the headless runner.
"""
from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import Any, Callable

from ir_test_runner.context import RunContext

__all__ = ["StationTelemetryMonitor"]

#: Bounded join budget for one monitor thread (seconds).
_JOIN_TIMEOUT_S = 2.0
#: Thread name prefix used by the tests to detect leaks.
_THREAD_PREFIX = "ir-telemetry"
_MIN_INTERVAL_S = 0.001


def _coerce_interval(value: Any, default: float) -> float:
    """Positive finite poll interval, falling back to ``default`` for junk input."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or number <= 0.0:
        return default
    return max(number, _MIN_INTERVAL_S)


def _finite_float(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` for junk / NaN / inf."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except (TypeError, ValueError):
            return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    return None


def _first_value(result: Any, names: tuple[str, ...], default: Any = None) -> Any:
    """First non-``None`` field of a driver reply (dict / dataclass / plain object)."""
    if result is None:
        return default
    if isinstance(result, dict):
        for name in names:
            if result.get(name) is not None:
                return result[name]
        return default
    for name in names:
        value = getattr(result, name, None)
        if value is not None:
            return value
    return default


def _dmm_value(result: Any) -> float | None:
    """Pull a finite measurement out of a ``dmm_read`` reply."""
    if isinstance(result, (int, float)) and not isinstance(result, bool):
        return _finite_float(result)
    if isinstance(result, str):
        return _finite_float(result)
    if isinstance(result, (tuple, list)) and result:
        return _finite_float(result[0])
    raw = _first_value(
        result,
        ("value", "reading", "measurement", "voltage_v", "voltage", "resistance_ohm", "current_a"),
        None,
    )
    return _finite_float(raw)


class StationTelemetryMonitor:
    """Background power monitor plus an independent DMM continuous trend channel.

    ``session`` only needs the ``DirectHardwareSession`` read API::

        session.power_read(RunContext(), {"resource_id": ...}) -> dict
        session.dmm_read(RunContext(), {"resource_id": ..., "mode": ...}) -> dict

    Both polls run on their own daemon thread with a private ``threading.Event`` so a stop
    request interrupts the wait immediately; the DMM trend is independent of flow
    execution, so power-on / power-off / init nodes never interrupt curve recording.
    """

    def __init__(
        self,
        session: Any,
        *,
        power_resource_id: str = "res_detector_power",
        dmm_resource_id: str = "res_dmm",
        stale_ms: int = 3000,
        dmm_maxlen: int = 1200,
    ) -> None:
        self.session = session
        self.power_resource_id = str(power_resource_id)
        self.dmm_resource_id = str(dmm_resource_id)
        self.stale_ms = max(0, int(stale_ms))
        try:
            maxlen = int(dmm_maxlen)
        except (TypeError, ValueError):
            maxlen = 1200
        self.dmm_maxlen = max(1, maxlen)

        self._lock = threading.Lock()
        self._closed = False

        # -- power telemetry ------------------------------------------------
        self.detector_on = False
        self.detector_voltage = 0.0
        self.detector_current = 0.0
        self.power_updated_at = 0.0
        self.power_error = ""

        # -- dmm telemetry --------------------------------------------------
        self.dmm_history: deque[float] = deque(maxlen=self.dmm_maxlen)
        self.dmm_voltage = 0.0
        self.dmm_unit = ""
        self.dmm_mode = ""
        self.dmm_sample_count = 0
        self.dmm_error = ""

        # -- thread handles -------------------------------------------------
        self._power_thread: threading.Thread | None = None
        self._power_stop: threading.Event | None = None
        self._power_interval = 1.0
        self._power_on_update: Callable[[dict[str, Any]], None] | None = None

        self._dmm_thread: threading.Thread | None = None
        self._dmm_stop: threading.Event | None = None
        self._dmm_interval = 0.2
        self._dmm_on_sample: Callable[[dict[str, Any]], None] | None = None

    # ------------------------------------------------------------------ power
    def start_power_poll(
        self,
        interval_s: float = 1.0,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Start (or keep) the daemon power poll; the first read happens immediately."""
        interval = _coerce_interval(interval_s, 1.0)
        with self._lock:
            if self._power_thread is not None and self._power_thread.is_alive():
                return
            stop_event = threading.Event()
            self._power_stop = stop_event
            self._power_interval = interval
            self._power_on_update = on_update
            # Last-good stamp resets so ``power_stale`` is True until the first reply.
            self.power_updated_at = 0.0
            self.power_error = ""
            thread = threading.Thread(
                target=self._power_loop,
                args=(stop_event, interval, on_update),
                name=f"{_THREAD_PREFIX}-power",
                daemon=True,
            )
            self._power_thread = thread
        thread.start()

    def stop_power_poll(self) -> None:
        """Stop the power poll promptly and join it with a bounded timeout."""
        self._stop_thread("_power_stop", "_power_thread")

    def is_power_polling(self) -> bool:
        """True while a power poll thread is alive."""
        with self._lock:
            thread = self._power_thread
        return thread is not None and thread.is_alive()

    @property
    def power_stale(self) -> bool:
        """True when no successful power read happened within ``stale_ms``."""
        with self._lock:
            return self._power_stale_unlocked(time.monotonic())

    def _power_stale_unlocked(self, now: float) -> bool:
        if self.power_updated_at <= 0.0:
            return True
        return (now - self.power_updated_at) * 1000.0 > self.stale_ms

    def _power_loop(
        self,
        stop_event: threading.Event,
        interval: float,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        params = {"resource_id": self.power_resource_id}
        while not stop_event.is_set():
            try:
                result = self.session.power_read(RunContext(), dict(params))
                enabled_raw = _first_value(result, ("output_enabled", "enabled", "output", "on"))
                voltage = _finite_float(
                    _first_value(result, ("voltage_v", "measured_v", "voltage", "v"))
                )
                current = _finite_float(
                    _first_value(result, ("current_a", "measured_a", "current", "i"))
                )
                with self._lock:
                    previous_enabled = self.detector_on
                    previous_voltage = self.detector_voltage
                    previous_current = self.detector_current
                    self.detector_on = (
                        bool(enabled_raw) if enabled_raw is not None else previous_enabled
                    )
                    self.detector_voltage = (
                        voltage if voltage is not None else previous_voltage
                    )
                    self.detector_current = (
                        current if current is not None else previous_current
                    )
                    self.power_updated_at = time.monotonic()
                    self.power_error = ""
            except Exception as exc:  # transient hardware fault: record, never crash
                with self._lock:
                    self.power_error = f"{type(exc).__name__}: {exc}"
            # A stop() that timed out while this read was blocked must win: the late
            # reply is dropped before the old project callback can touch the session.
            if stop_event.is_set():
                break
            if on_update is not None:
                self._invoke(on_update, self.snapshot())
            stop_event.wait(interval)

    # -------------------------------------------------------------- dmm trend
    def start_dmm_trend(
        self,
        mode: str = "diode",
        interval_s: float = 0.2,
        on_sample: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Start (or keep) the independent daemon DMM trend channel."""
        interval = _coerce_interval(interval_s, 0.2)
        requested_mode = str(mode or "").strip() or "dcv"
        with self._lock:
            if self._dmm_thread is not None and self._dmm_thread.is_alive():
                return
            stop_event = threading.Event()
            self._dmm_stop = stop_event
            self._dmm_interval = interval
            self._dmm_on_sample = on_sample
            self.dmm_mode = requested_mode
            self.dmm_error = ""
            thread = threading.Thread(
                target=self._dmm_loop,
                args=(stop_event, requested_mode, interval, on_sample),
                name=f"{_THREAD_PREFIX}-dmm",
                daemon=True,
            )
            self._dmm_thread = thread
        thread.start()

    def stop_dmm_trend(self) -> None:
        """Stop the DMM trend promptly and join it with a bounded timeout."""
        self._stop_thread("_dmm_stop", "_dmm_thread")

    def is_dmm_running(self) -> bool:
        """True while the DMM trend thread is alive."""
        with self._lock:
            thread = self._dmm_thread
        return thread is not None and thread.is_alive()

    def clear_dmm_history(self) -> None:
        """Drop the recorded curve and reset its sample counter (latest value kept)."""
        with self._lock:
            self.dmm_history.clear()
            self.dmm_sample_count = 0

    def _dmm_loop(
        self,
        stop_event: threading.Event,
        mode: str,
        interval: float,
        on_sample: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        params = {"resource_id": self.dmm_resource_id, "mode": mode}
        while not stop_event.is_set():
            sample: dict[str, Any] | None = None
            try:
                result = self.session.dmm_read(RunContext(), dict(params))
                value = _dmm_value(result)
                if value is None:
                    # Non-finite / unparsable reading: skip it without inventing a sample.
                    with self._lock:
                        self.dmm_error = f"万用表返回非有限读数: {result!r}"
                else:
                    unit = str(_first_value(result, ("unit",), "") or "")
                    actual_mode = str(_first_value(result, ("mode",), mode) or mode)
                    with self._lock:
                        self.dmm_history.append(value)
                        self.dmm_sample_count += 1
                        self.dmm_voltage = value
                        if unit:
                            self.dmm_unit = unit
                        self.dmm_mode = actual_mode
                        self.dmm_error = ""
                        index = self.dmm_sample_count
                        stored_unit = self.dmm_unit
                        stored_mode = self.dmm_mode
                    sample = {
                        "value": value,
                        "voltage": value,
                        "unit": stored_unit,
                        "mode": stored_mode,
                        "index": index,
                        "timestamp": time.monotonic(),
                    }
            except Exception as exc:  # transient hardware fault: record, keep trending
                with self._lock:
                    self.dmm_error = f"{type(exc).__name__}: {exc}"
            # Same rule as the power loop: a late reply after stop() is never delivered.
            if stop_event.is_set():
                break
            if sample is not None and on_sample is not None:
                self._invoke(on_sample, sample)
            stop_event.wait(interval)

    # ------------------------------------------------------- snapshot / close
    def snapshot(self) -> dict[str, Any]:
        """Thread-safe copy of every telemetry field (``dmm_history`` as a plain list)."""
        now = time.monotonic()
        with self._lock:
            power_thread = self._power_thread
            dmm_thread = self._dmm_thread
            return {
                "detector_on": self.detector_on,
                "detector_voltage": self.detector_voltage,
                "detector_current": self.detector_current,
                "power_updated_at": self.power_updated_at,
                "power_error": self.power_error,
                "power_stale": self._power_stale_unlocked(now),
                "power_polling": power_thread is not None and power_thread.is_alive(),
                "power_interval_s": self._power_interval,
                "dmm_voltage": self.dmm_voltage,
                "dmm_unit": self.dmm_unit,
                "dmm_mode": self.dmm_mode,
                "dmm_sample_count": self.dmm_sample_count,
                "dmm_error": self.dmm_error,
                "dmm_running": dmm_thread is not None and dmm_thread.is_alive(),
                "dmm_interval_s": self._dmm_interval,
                "dmm_history": list(self.dmm_history),
            }

    def close(self) -> None:
        """Stop both threads; idempotent and safe to call twice (bounded joins)."""
        with self._lock:
            already_closed = self._closed
            self._closed = True
        if already_closed:
            # Still make sure a thread that appeared later cannot outlive ``close``.
            self.stop_power_poll()
            self.stop_dmm_trend()
            return
        self.stop_power_poll()
        self.stop_dmm_trend()

    def stop(self) -> None:
        """Stop every poll and permanently disable callback delivery (alias of close)."""
        self.close()

    # ---------------------------------------------------------------- helpers
    def _stop_thread(self, event_attr: str, thread_attr: str) -> None:
        """Set the private stop event, drop callbacks/handle, and join with a bounded timeout."""
        with self._lock:
            event = getattr(self, event_attr)
            thread = getattr(self, thread_attr)
            setattr(self, event_attr, None)
            setattr(self, thread_attr, None)
            # Detach the callback immediately: even a read that wakes up after the join
            # timeout below can no longer deliver into the next project's session.
            if event_attr == "_power_stop":
                self._power_on_update = None
            elif event_attr == "_dmm_stop":
                self._dmm_on_sample = None
        if event is not None:
            event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(_JOIN_TIMEOUT_S)

    @staticmethod
    def _invoke(callback: Callable[[dict[str, Any]], None], payload: dict[str, Any]) -> None:
        """Run a user callback; a broken callback must never kill the monitor thread."""
        try:
            callback(payload)
        except Exception:
            pass
