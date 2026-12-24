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

The power thread always schedules one *mode*:

* single channel (``start_power_poll``) — the legacy detector-supply snapshot;
* multi channel (``start_multi_power_poll``) — several supplies polled **sequentially** on
  the same thread, each one isolated so a transient fault on one channel never kills the
  others; the payload stays flat (``<prefix>_output_enabled`` / ``<prefix>_voltage_v`` /
  ``<prefix>_current_a`` / ``<prefix>_power_w``) and keeps the legacy ``detector_on`` /
  ``detector_voltage`` keys whenever the prefix is ``det`` / ``detector``.

Both modes share the same stop event, so ``stop_power_poll()`` / ``stop()`` / ``close()``
disable callback delivery immediately, even for a read that is still blocked in hardware.

This module must stay importable without a GUI toolkit (no Qt binding, no GUI package); it
is used by the headless runner.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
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
#: Short-lived daemon thread that reaps already-detached monitor threads. It deliberately
#: avoids the ``ir-telemetry`` prefix so leak detectors keep counting real poll threads.
_REAPER_THREAD_NAME = "telemetry-reaper"
_MIN_INTERVAL_S = 0.001

#: Channel prefixes that also feed the legacy single-detector snapshot keys.
_DETECTOR_PREFIXES = frozenset({"det", "detector"})


class _RunningFlag(int):
    """Bool-valued poll status that remains callable for the legacy method syntax.

    ``monitor.is_power_running`` and ``monitor.is_dmm_running`` used to be plain methods
    (``monitor.is_dmm_running()``). Exposing them as boolean properties would have broken
    every existing caller, so they resolve to this int flag instead: truth testing
    (``if monitor.is_power_running``), equality (``== True``) and the old call form
    (``monitor.is_dmm_running() is True``) all keep working.
    """

    __slots__ = ()

    def __new__(cls, value: Any) -> "_RunningFlag":
        return super().__new__(cls, 1 if value else 0)

    def __call__(self) -> bool:
        return bool(int(self))

    def __bool__(self) -> bool:
        return bool(int(self))

    def __repr__(self) -> str:
        return repr(bool(self))


def _coerce_channels(channels: Any) -> tuple[tuple[str, str], ...]:
    """Normalize ``[(prefix, resource_id), ...]`` into a de-duplicated ordered tuple."""
    normalized: list[tuple[str, str]] = []
    seen: set[str] = set()
    if channels is None:
        return ()
    if isinstance(channels, (str, bytes)):
        return ()
    if isinstance(channels, Sequence) or hasattr(channels, "__iter__"):
        for item in channels:
            if isinstance(item, (str, bytes)):
                continue
            try:
                prefix, resource_id = item
            except (TypeError, ValueError):
                continue
            text_prefix = str(prefix or "").strip()
            text_resource = str(resource_id or "").strip()
            if not text_prefix or not text_resource or text_prefix in seen:
                continue
            seen.add(text_prefix)
            normalized.append((text_prefix, text_resource))
    return tuple(normalized)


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

        # -- multi-channel power telemetry ----------------------------------
        self._multi_mode = False
        self._channels: tuple[tuple[str, str], ...] = ()
        self._channel_state: dict[str, dict[str, Any]] = {}
        self._channel_errors: dict[str, str] = {}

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
            self._multi_mode = False
            # Last-good stamp resets so ``power_stale`` is True until the first reply.
            self.power_updated_at = 0.0
            self.power_error = ""
            thread = threading.Thread(
                target=self._power_loop,
                args=(stop_event, interval),
                name=f"{_THREAD_PREFIX}-power",
                daemon=True,
            )
            self._power_thread = thread
        thread.start()

    def start_multi_power_poll(
        self,
        channels: Sequence[tuple[str, str]],
        interval_s: float = 0.5,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Start (or keep) the power poll in multi-channel mode.

        ``channels`` is an ordered list of ``(prefix, resource_id)`` pairs, e.g.
        ``[("cooler", "res_cooler_pwr"), ("det", "res_det_pwr")]``. Every channel is read
        sequentially on the single power thread with the ``stop_event`` checked between
        channels and before ``on_update`` runs; a transient error on one channel is
        recorded in ``power_error`` / ``<prefix>_error`` and never stops the loop.
        """
        normalized = _coerce_channels(channels)
        interval = _coerce_interval(interval_s, 0.5)
        if not normalized:
            # Nothing to poll: behave like a stop request instead of spinning.
            self.stop_power_poll()
            return
        with self._lock:
            thread = self._power_thread
            already_running = thread is not None and thread.is_alive()
            if (
                already_running
                and self._multi_mode
                and self._channels == normalized
                and self._power_interval == interval
            ):
                # Same plan: keep the live thread, just point it at the newest callback.
                if on_update is not None:
                    self._power_on_update = on_update
                return
        if already_running:
            self.stop_power_poll()
        with self._lock:
            stop_event = threading.Event()
            self._power_stop = stop_event
            self._power_interval = interval
            self._power_on_update = on_update
            self._multi_mode = True
            self._channels = normalized
            keep = {prefix for prefix, _resource in normalized}
            self._channel_state = {
                prefix: state for prefix, state in self._channel_state.items() if prefix in keep
            }
            self._channel_errors = {
                prefix: error for prefix, error in self._channel_errors.items() if prefix in keep
            }
            self.power_updated_at = 0.0
            self.power_error = ""
            thread = threading.Thread(
                target=self._power_loop,
                args=(stop_event, interval),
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
    def is_power_running(self) -> _RunningFlag:
        """Boolean (and still callable) status of the background power poll."""
        return _RunningFlag(self.is_power_polling())

    @property
    def has_multi_power_channels(self) -> bool:
        """True while the power thread is scheduled in multi-channel mode."""
        with self._lock:
            return self._multi_mode

    @property
    def power_stale(self) -> bool:
        """True when no successful power read happened within ``stale_ms``."""
        with self._lock:
            return self._power_stale_unlocked(time.monotonic())

    def _power_stale_unlocked(self, now: float) -> bool:
        if self.power_updated_at <= 0.0:
            return True
        return (now - self.power_updated_at) * 1000.0 > self.stale_ms

    def _power_loop(self, stop_event: threading.Event, interval: float) -> None:
        consecutive_errors = 0
        while not stop_event.is_set():
            with self._lock:
                multi = self._multi_mode
            if multi:
                payload = self._poll_channels_once(stop_event)
            else:
                payload = self._poll_single_channel_once()
            # A stop() that timed out while this read was blocked must win: the late
            # reply is dropped before the old project callback can touch the session.
            if stop_event.is_set():
                break
            if payload is not None:
                self._deliver_power(payload)
            with self._lock:
                has_error = bool(self.power_error)
            if has_error and not multi and interval >= 0.5:
                consecutive_errors = min(consecutive_errors + 1, 4)
                wait_s = min(interval * (2 ** consecutive_errors), 15.0)
            else:
                consecutive_errors = 0
                wait_s = interval
            stop_event.wait(wait_s)

    def _read_supply(self, params: dict[str, Any]) -> Any:
        status = getattr(self.session, "power_status", None)
        if callable(status) and getattr(self.session, "mode", None) == "hardware":
            result = status(params)
            if result.get("source") != "driver" or _finite_float(result.get("current_a")) is None:
                raise RuntimeError("电源无实时电流回读")
            return result
        return self.session.power_read(RunContext(), params)

    def _poll_single_channel_once(self) -> dict[str, Any]:
        """One legacy detector-supply read; always returns the snapshot to deliver."""
        params = {"resource_id": self.power_resource_id}
        try:
            result = self._read_supply(params)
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
                self.detector_voltage = voltage if voltage is not None else previous_voltage
                self.detector_current = current if current is not None else previous_current
                self.power_updated_at = time.monotonic()
                self.power_error = ""
        except Exception as exc:  # transient hardware fault: record, never crash
            with self._lock:
                self.power_error = f"{type(exc).__name__}: {exc}"
        return self.snapshot()

    def _poll_channels_once(self, stop_event: threading.Event) -> dict[str, Any] | None:
        """Read every multi-channel supply sequentially, isolating per-channel faults."""
        with self._lock:
            channels = self._channels
        for prefix, resource_id in channels:
            if stop_event.is_set() or self._is_closed():
                return None
            try:
                result = self._read_supply({"resource_id": resource_id})
            except Exception as exc:  # one dead channel must never kill the others
                with self._lock:
                    self._channel_errors[prefix] = f"{type(exc).__name__}: {exc}"
                    self._refresh_power_error_unlocked()
                continue
            self._store_channel_reading(prefix, result)
        if stop_event.is_set():
            return None
        with self._lock:
            return self._multi_payload_unlocked()

    def _store_channel_reading(self, prefix: str, result: Any) -> None:
        """Merge one ``power_read`` reply into the per-channel state cache."""
        enabled_raw = _first_value(result, ("output_enabled", "enabled", "output", "on"))
        voltage = _finite_float(
            _first_value(result, ("voltage_v", "measured_v", "voltage", "v"))
        )
        current = _finite_float(
            _first_value(result, ("current_a", "measured_a", "current", "i"))
        )
        power = _finite_float(_first_value(result, ("power_w", "power", "w")))
        with self._lock:
            state = dict(self._channel_state.get(prefix) or {})
            if enabled_raw is not None:
                state["output_enabled"] = bool(enabled_raw)
            else:
                state.setdefault("output_enabled", False)
            if voltage is not None:
                state["voltage_v"] = voltage
            else:
                state.setdefault("voltage_v", 0.0)
            if current is not None:
                state["current_a"] = current
            else:
                state.setdefault("current_a", 0.0)
            if power is not None:
                # A driver that already reports power_w wins over the derived value.
                state["power_w"] = power
            else:
                state["power_w"] = round(
                    float(state["voltage_v"]) * float(state["current_a"]), 4
                )
            self._channel_state[prefix] = state
            self._channel_errors.pop(prefix, None)
            self.power_updated_at = time.monotonic()
            if prefix in _DETECTOR_PREFIXES:
                # Legacy single-detector view keeps tracking the ``det`` / ``detector`` channel.
                self.detector_on = bool(state["output_enabled"])
                self.detector_voltage = float(state["voltage_v"])
                self.detector_current = float(state["current_a"])
            self._refresh_power_error_unlocked()

    def _refresh_power_error_unlocked(self) -> None:
        if self._channel_errors:
            self.power_error = "; ".join(
                f"{prefix}: {error}" for prefix, error in sorted(self._channel_errors.items())
            )
        else:
            self.power_error = ""

    def _multi_payload_unlocked(self) -> dict[str, Any]:
        """Flat per-channel payload (+ legacy detector keys) built from the state cache."""
        payload: dict[str, Any] = {}
        for prefix, _resource_id in self._channels:
            state = self._channel_state.get(prefix) or {}
            enabled = bool(state.get("output_enabled", False))
            voltage = _finite_float(state.get("voltage_v"))
            current = _finite_float(state.get("current_a"))
            voltage = 0.0 if voltage is None else voltage
            current = 0.0 if current is None else current
            power = _finite_float(state.get("power_w"))
            if power is None:
                power = round(voltage * current, 4)
            payload[f"{prefix}_output_enabled"] = enabled
            payload[f"{prefix}_voltage_v"] = voltage
            payload[f"{prefix}_current_a"] = current
            payload[f"{prefix}_power_w"] = power
            error = self._channel_errors.get(prefix)
            if error:
                payload[f"{prefix}_error"] = error
            if prefix in _DETECTOR_PREFIXES:
                payload["detector_on"] = enabled
                payload["detector_voltage"] = voltage
                payload["detector_current"] = current
        payload["power_stale"] = self._power_stale_unlocked(time.monotonic())
        payload["power_error"] = self.power_error
        return payload

    def _deliver_power(self, payload: dict[str, Any]) -> None:
        """Hand a payload to the *current* callback; ``None`` means delivery is disabled."""
        with self._lock:
            callback = self._power_on_update
        if callback is not None:
            self._invoke(callback, payload)

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed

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
                args=(stop_event, requested_mode, interval),
                name=f"{_THREAD_PREFIX}-dmm",
                daemon=True,
            )
            self._dmm_thread = thread
        thread.start()

    def stop_dmm_trend(self) -> None:
        """Stop the DMM trend promptly and join it with a bounded timeout."""
        self._stop_thread("_dmm_stop", "_dmm_thread")

    def start_dmm_poll(
        self,
        interval_s: float = 0.5,
        mode: str = "diode",
        on_sample: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Start (or keep) the background DMM poll (alias of :meth:`start_dmm_trend`)."""
        self.start_dmm_trend(mode=mode, interval_s=interval_s, on_sample=on_sample)

    def stop_dmm_poll(self) -> None:
        """Stop the background DMM poll (alias of :meth:`stop_dmm_trend`)."""
        self.stop_dmm_trend()

    @property
    def is_dmm_running(self) -> _RunningFlag:
        """Boolean (and still callable) status of the background DMM poll."""
        with self._lock:
            thread = self._dmm_thread
        return _RunningFlag(thread is not None and thread.is_alive())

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
                        "dmm_voltage": value,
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
            if sample is not None:
                self._deliver_dmm(sample)
            stop_event.wait(interval)

    def _deliver_dmm(self, sample: dict[str, Any]) -> None:
        """Hand a sample to the *current* callback; ``None`` disables delivery after stop."""
        with self._lock:
            callback = self._dmm_on_sample
        if callback is not None:
            self._invoke(callback, sample)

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
                "power_multi": self._multi_mode,
                "power_channels": {
                    prefix: dict(state) for prefix, state in self._channel_state.items()
                },
                "channel_errors": dict(self._channel_errors),
            }

    def latest_power(self) -> dict[str, Any]:
        """Thread-safe copy of the newest power telemetry payload (single or multi mode)."""
        with self._lock:
            if self._multi_mode:
                return self._multi_payload_unlocked()
            return {
                "detector_on": self.detector_on,
                "detector_voltage": self.detector_voltage,
                "detector_current": self.detector_current,
                "power_updated_at": self.power_updated_at,
                "power_error": self.power_error,
                "power_stale": self._power_stale_unlocked(time.monotonic()),
            }

    def latest_dmm(self) -> dict[str, Any]:
        """Thread-safe copy of the newest DMM sample in the callback payload shape."""
        with self._lock:
            return {
                "dmm_voltage": self.dmm_voltage,
                "value": self.dmm_voltage,
                "mode": self.dmm_mode,
                "unit": self.dmm_unit,
                "dmm_sample_count": self.dmm_sample_count,
                "dmm_error": self.dmm_error,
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

    def close_async(self) -> None:
        """Disable delivery *now* and reap both threads off the caller's thread.

        The GUI thread must never block on a hardware read: a ``power_read`` that is
        still stuck inside the driver can hold a monitor thread for seconds, so the slow
        ``thread.join`` moves onto a short-lived daemon reaper. This call returns in a
        few microseconds after:

        * ``_closed`` is set (no poll may schedule new work),
        * both private stop events are set (a blocked read wakes up and drops its reply),
        * both callbacks are cleared (a late reply can never reach the next project),
        * both thread handles are detached (``is_power_polling`` / ``snapshot`` are honest
          immediately and :meth:`close` stays a safe no-op afterwards).

        :meth:`close` keeps its proven synchronous bounded-join semantics for callers that
        must be certain no monitor thread is left behind (process shutdown, tests).
        """
        with self._lock:
            self._closed = True
            events = [event for event in (self._power_stop, self._dmm_stop) if event is not None]
            threads = tuple(
                thread
                for thread in (self._power_thread, self._dmm_thread)
                if thread is not None and thread is not threading.current_thread()
            )
            self._power_stop = None
            self._dmm_stop = None
            self._power_thread = None
            self._dmm_thread = None
            # Detach the callbacks first: delivery is impossible from this point on.
            self._power_on_update = None
            self._dmm_on_sample = None
        for event in events:
            event.set()
        if not threads:
            return
        threading.Thread(
            target=self._reap_threads,
            args=(threads,),
            name=_REAPER_THREAD_NAME,
            daemon=True,
        ).start()

    @staticmethod
    def _reap_threads(threads: tuple[threading.Thread, ...]) -> None:
        """Join already-detached monitor threads on the async reaper (never raises)."""
        for thread in threads:
            try:
                thread.join(_JOIN_TIMEOUT_S)
            except Exception:  # pragma: no cover - join on a dead thread never raises
                pass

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
