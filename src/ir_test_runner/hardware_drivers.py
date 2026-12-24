"""Zero-Qt hardware drivers: power, detector serial init, FX3 live capture, VISA DMM.

Public API (stable, self-contained, no designer/runner imports):

    resolve_station_relative(station_dir, raw_path) -> Path
    PowerDriver(sdk_dll_path, *, abi=None).read(device_cfg, channel=1)
    PowerDriver.set_output(device_cfg, channel=1, *, enabled, voltage_v=None, current_limit_a=None)
    DetectorDriver.init_detector(detector_cfg, station_dir, *, sdk_dll_path=None,
                                 integration_us=None, frame_hz=None)
    DetectorDriver.execute_frames(detector_cfg, station_dir, frames, *, sdk_dll_path=None)
    DetectorDriver.set_integration_time(...)   # 0x50/0x51 or packed 0x52 bitfields
    DetectorDriver.set_gpol(...) / set_timing(...) / set_config_field(...) / send_raw_cmd(...)
    Fx3LiveCapture(capture_cfg, sdk_prefix, *, backend=None)
    VisaDmmDriver(visa_resource="", *, timeout_ms=3000, resource_manager=None)

Device config contract (mirrors the station profile, relative paths resolved with
resolve_station_relative)::

    power:   {"driver": "dp100" | "udp6730" | "it6332a", "connection": {...}}
    detector:{"connection": {...}, "profile": "...jsonc", "features": "...jsonc",
              "steps": [...6 steps...], "settings": {...}, "boot_wait_ms": 4000,
              "serial_settle_ms": 1000,
              "power": {"driver": "dp100", "channel": 1, "connection": {...}}}  # optional
    capture: {"backend": "fx3", "name": "\\\\?\\usb#...", "valid_bits": 16}

Safety rules kept from the hardware-verified adapter:

* DP100 (`IR_EXTERNAL_POWER`) and UDP6730 are output-only bridges: this module never
  writes a voltage/current setpoint to them, it only toggles the output switch and
  reads back. Setpoint arguments passed for those kinds are ignored, not applied.
* `IR_CloseDevice` is retried on `IR_BUSY` and always runs in a `finally`.
* Detector ACKs are protocol acceptance only; they are not register readback and not
  physical readiness. Detector power interlocks are re-read before every register write
  when, and only when, `detector_cfg["power"]` is configured; `execute_frames` (and the
  CC helpers built on it) additionally accept a caller-supplied `power_ready` callable
  that is evaluated afresh before each frame.
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys
from queue import Empty, Queue
import threading
import time
from typing import Any, Callable, Iterable, Mapping

import numpy as np

from ir_test_runner.detector_profile import DetectorConfigProfile, parse_jsonc

_ERROR_BYTES = 2048
_IR_OK = 0
_IR_INVALID_HANDLE = 5
_IR_IO_ERROR = 6
_IR_BUSY = 9
#: Serial statuses that mean "the handle went away" and are worth one reconnect retry.
_TRANSIENT_DETECTOR_STATUSES = (3, 6, 7, _IR_BUSY)
#: Name of the single thread that owns every persistent detector serial handle.
_DETECTOR_OWNER_THREAD_NAME = "ir-detector-serial"
_DETECTOR_OWNER_JOIN_SECONDS = 5.0
_CLOSE_BUSY_MAX_ATTEMPTS = 3
_CLOSE_BUSY_RETRY_SECONDS = 0.01
_DETECTOR_SERIAL_OPEN_TIMEOUT_SECONDS = 30.0
_DETECTOR_SERIAL_RETRY_SECONDS = 2.0
_DETECTOR_STEPS = ("voltage", "clock", "config", "timing", "sample", "phase")
_DEFAULT_INTEGRATION_US = 5000
_DEFAULT_FRAME_HZ = 50
# Display ping-pong pool: one pre-allocated slot per owner (producer / ready / consumer).
_DISPLAY_BUFFER_COUNT = 3

# Frozen IR_device.h device kinds for the power family only.
_POWER_DEVICE_KINDS = {
    "dp100": 10,
    "external-power": 10,
    "udp6730": 9,
    "it6332a": 4,
}
# Only these kinds accept a voltage/current setpoint write; every other power bridge
# is output-only, so a setpoint argument is ignored rather than sent to the device.
_SETPOINT_POWER_KINDS = frozenset({"it6332a"})
_POWER_CHANNELS = {"dp100": (1,), "external-power": (1,), "udp6730": (1,), "it6332a": (1, 2, 3)}
_DP100_CONNECTION_KEYS = frozenset({"driver_path", "driver_id", "driver_config"})
_DP100_DRIVER_CONFIG_KEYS = frozenset({"dll_path", "serial", "timeout_ms"})

_DMM_COMMANDS = {
    "any": "READ?",
    "dcv": "MEAS:VOLT:DC?",
    "dci": "MEAS:CURR:DC?",
    "res": "MEAS:RES?",
    "diode": "MEAS:DIOD?",
}
_DMM_UNITS = {"any": "?", "dcv": "V", "dci": "A", "res": "Ohm", "diode": "V"}

_sleep = time.sleep


class HardwareDriverError(RuntimeError):
    """One non-zero SDK/VISA status with its diagnostic text."""

    def __init__(self, operation: str, status: int, diagnostic: str = "") -> None:
        self.operation = operation
        self.status = int(status)
        self.diagnostic = diagnostic
        detail = diagnostic or "device returned no diagnostic text"
        super().__init__(f"{operation} failed (status={self.status}): {detail}")


class HardwareReadbackError(RuntimeError):
    """A successful call produced invalid or non-finite readback data."""


class _IRPowerReading(ctypes.Structure):
    _fields_ = [
        ("setpoint_v", ctypes.c_double),
        ("current_limit_a", ctypes.c_double),
        ("measured_v", ctypes.c_double),
        ("measured_a", ctypes.c_double),
        ("output_enabled", ctypes.c_int32),
        ("reserved", ctypes.c_int32),
    ]


def _configure_power_abi(abi: Any) -> None:
    """Pin the exact frozen C ABI signatures on the given binding object."""
    char_buffer = ctypes.POINTER(ctypes.c_char)
    handle_pointer = ctypes.POINTER(ctypes.c_uint64)
    power_pointer = ctypes.POINTER(_IRPowerReading)
    specifications = {
        "IR_OpenDevice": [ctypes.c_int32, ctypes.c_char_p, handle_pointer, char_buffer, ctypes.c_int32],
        "IR_CloseDevice": [ctypes.c_uint64, char_buffer, ctypes.c_int32],
        "IR_SetPowerChannel": [
            ctypes.c_uint64, ctypes.c_int32, ctypes.c_double, ctypes.c_double,
            power_pointer, char_buffer, ctypes.c_int32,
        ],
        "IR_SetPowerOutput": [
            ctypes.c_uint64, ctypes.c_int32, ctypes.c_int32,
            power_pointer, char_buffer, ctypes.c_int32,
        ],
        "IR_ReadPower": [
            ctypes.c_uint64, ctypes.c_int32, power_pointer, char_buffer, ctypes.c_int32,
        ],
    }
    for name, argtypes in specifications.items():
        function = getattr(abi, name)
        function.argtypes = argtypes
        function.restype = ctypes.c_int32


def _diagnostic(buffer: Any) -> str:
    return buffer.value.decode("utf-8", errors="replace")


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    return value


def _finite_number(value: Any, label: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number) or (minimum is not None and number < minimum):
        raise ValueError(f"{label} must be a finite number" + (f" >= {minimum}" if minimum is not None else ""))
    return number


def _integer(value: Any, label: str, *, minimum: int = 0, maximum: int = 2**31 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def resolve_station_relative(station_dir: Path, raw_path: str) -> Path:
    """Resolve a profile-relative path such as ``dist/stage5/...`` against the station."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise ValueError("raw_path must be a non-empty string without NUL")
    base = Path(station_dir).expanduser().resolve()
    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    resolved = (base / candidate).resolve()
    try:
        resolved.relative_to(base)
    except ValueError:
        raise ValueError(f"relative path escapes the station directory: {raw_path}") from None
    return resolved


class PowerDriver:
    """Output/read driver for the frozen power ABI (DP100, UDP6730, IT6332A).

    Construction is inert: the DLL loads and signatures are pinned, no device opens.
    DP100 and UDP6730 are output-only; setpoints for them are never written.
    """

    def __init__(
        self,
        sdk_dll_path: Path | str | None,
        *,
        abi: Any = None,
        persistent: bool = False,
    ) -> None:
        if abi is None:
            if sdk_dll_path is None:
                raise ValueError("either sdk_dll_path or an injected abi is required")
            abi = ctypes.CDLL(str(sdk_dll_path))
        self._abi = abi
        self.sdk_dll_path = Path(sdk_dll_path).resolve() if sdk_dll_path is not None else None
        self._persistent = bool(persistent)
        self._handles: dict[tuple[str, bytes], int] = {}
        self._handle_lock = threading.RLock()
        _configure_power_abi(self._abi)

    def close(self) -> None:
        """Close every cached persistent power handle; safe to call repeatedly."""
        with self._handle_lock:
            handles = list(self._handles.values())
            self._handles.clear()
        for handle in handles:
            try:
                self._close(handle)
            except Exception:
                pass

    @staticmethod
    def device_kind(device_cfg: Mapping[str, Any]) -> str:
        config = _mapping(device_cfg, "device_cfg")
        kind = None
        for key in ("kind", "driver", "sdk_kind", "model"):
            value = config.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError(f"device_cfg[{key!r}] must be a string")
            kind = value.strip().casefold().replace("_", "-")
            break
        if kind not in _POWER_DEVICE_KINDS:
            raise ValueError(f"unsupported power device kind: {kind!r}")
        return kind

    @staticmethod
    def _connection(device_cfg: Mapping[str, Any], kind: str) -> dict[str, Any]:
        config = _mapping(device_cfg, "device_cfg")
        connection = _mapping(config.get("connection"), f"{kind}.connection")
        if kind in ("dp100", "external-power"):
            unknown = set(connection) - _DP100_CONNECTION_KEYS
            missing = _DP100_CONNECTION_KEYS - set(connection)
            if unknown or missing:
                raise ValueError(
                    "dp100 connection must be exactly "
                    f"{sorted(_DP100_CONNECTION_KEYS)}; missing={sorted(missing)} unknown={sorted(unknown)}")
            for key in ("driver_path", "driver_id"):
                if not isinstance(connection[key], str) or not connection[key].strip():
                    raise ValueError(f"dp100.{key} must be a non-empty string")
            details = _mapping(connection["driver_config"], "dp100.driver_config")
            unknown = set(details) - _DP100_DRIVER_CONFIG_KEYS
            missing = _DP100_DRIVER_CONFIG_KEYS - set(details)
            if unknown or missing:
                raise ValueError(
                    "dp100.driver_config must be exactly "
                    f"{sorted(_DP100_DRIVER_CONFIG_KEYS)}; "
                    f"missing={sorted(missing)} unknown={sorted(unknown)}")
            if not isinstance(details["dll_path"], str) or not details["dll_path"].strip():
                raise ValueError("dp100.driver_config.dll_path must be a non-empty string")
            if not isinstance(details["serial"], str) or not details["serial"].strip():
                raise ValueError("dp100.driver_config.serial must be a non-empty string")
            if any(not 32 <= ord(character) <= 126 for character in details["serial"]):
                raise ValueError("dp100.driver_config.serial must use printable ASCII")
            _integer(details["timeout_ms"], "dp100.driver_config.timeout_ms", minimum=1)
            return dict(connection)
        return dict(connection)

    @staticmethod
    def _channel(kind: str, channel: Any) -> int:
        allowed = _POWER_CHANNELS[kind]
        if type(channel) is not int or channel not in allowed:
            raise ValueError(f"{kind} channel must be one of {list(allowed)}")
        return channel

    def _open_payload(self, kind: str, payload: bytes) -> int:
        handle = ctypes.c_uint64()
        err = ctypes.create_string_buffer(_ERROR_BYTES)
        status = self._abi.IR_OpenDevice(
            _POWER_DEVICE_KINDS[kind], payload, ctypes.byref(handle), err, len(err))
        self._check("IR_OpenDevice", status, err)
        if handle.value == 0:
            raise HardwareReadbackError("IR_OpenDevice reported success with a null handle")
        return handle.value

    def _open(self, device_cfg: Mapping[str, Any], kind: str) -> int:
        connection = self._connection(device_cfg, kind)
        payload = json.dumps(connection, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
        return self._open_payload(kind, payload)

    @staticmethod
    def _check(operation: str, status: int, err: Any) -> None:
        if status != _IR_OK:
            raise HardwareDriverError(operation, status, _diagnostic(err))

    def _close(self, handle: int) -> None:
        """Close with IR_BUSY retry; statuses that already consumed the handle are final."""
        busy_attempts = 0
        while True:
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self._abi.IR_CloseDevice(handle, err, len(err))
            if status == _IR_BUSY:
                busy_attempts += 1
                if busy_attempts >= _CLOSE_BUSY_MAX_ATTEMPTS:
                    raise HardwareDriverError("IR_CloseDevice", status, _diagnostic(err))
                _sleep(_CLOSE_BUSY_RETRY_SECONDS)
                continue
            if status in (_IR_OK, _IR_INVALID_HANDLE, _IR_IO_ERROR):
                return
            raise HardwareDriverError("IR_CloseDevice", status, _diagnostic(err))

    def _run_opened(self, device_cfg: Mapping[str, Any], action: Callable[[int, str], dict[str, Any]]) -> dict[str, Any]:
        kind = self.device_kind(device_cfg)
        if not self._persistent:
            handle = self._open(device_cfg, kind)
            primary_error: BaseException | None = None
            try:
                return action(handle, kind)
            except BaseException as error:
                primary_error = error
                raise
            finally:
                try:
                    self._close(handle)
                except BaseException as close_error:
                    if primary_error is None:
                        raise
                    primary_error.add_note(f"IR_CloseDevice also failed: {close_error}")

        connection = self._connection(device_cfg, kind)
        payload = json.dumps(connection, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
        key = (kind, payload)
        with self._handle_lock:
            for attempt in range(2):
                handle = self._handles.get(key)
                if handle is None:
                    try:
                        handle = self._open_payload(kind, payload)
                    except HardwareDriverError as exc:
                        if attempt == 0 and exc.status in (6, 7, _IR_BUSY):
                            _sleep(0.08)
                            continue
                        raise
                    self._handles[key] = handle
                try:
                    return action(handle, kind)
                except HardwareDriverError as exc:
                    stale = self._handles.pop(key, None)
                    if stale is not None:
                        try:
                            self._close(stale)
                        except Exception:
                            pass
                    if attempt == 0 and exc.status in (3, 6, 7, _IR_BUSY):
                        _sleep(0.08)
                        continue
                    raise
            raise HardwareReadbackError("persistent power driver exhausted retries")

    @staticmethod
    def _readback(reading: _IRPowerReading, operation: str) -> dict[str, Any]:
        values = (reading.setpoint_v, reading.current_limit_a, reading.measured_v, reading.measured_a)
        if any(not math.isfinite(float(value)) for value in values):
            raise HardwareReadbackError(f"{operation} returned non-finite power readback")
        if reading.output_enabled not in (0, 1):
            raise HardwareReadbackError(
                f"{operation} returned invalid output_enabled={reading.output_enabled}")
        return {
            "output_enabled": bool(reading.output_enabled),
            "voltage_v": reading.measured_v,
            "current_a": reading.measured_a,
            "setpoint_v": reading.setpoint_v,
            "current_limit_a": reading.current_limit_a,
        }

    def read(self, device_cfg: Mapping[str, Any], channel: int = 1) -> dict[str, Any]:
        """Read one power channel; opens and closes a device session per call."""
        kind = self.device_kind(device_cfg)
        channel = self._channel(kind, channel)

        def action(handle: int, _kind: str) -> dict[str, Any]:
            reading = _IRPowerReading()
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self._abi.IR_ReadPower(
                handle, channel, ctypes.byref(reading), err, len(err))
            self._check("IR_ReadPower", status, err)
            return self._readback(reading, "IR_ReadPower")

        return self._run_opened(device_cfg, action)

    def set_output(
        self,
        device_cfg: Mapping[str, Any],
        channel: int = 1,
        *,
        enabled: bool,
        voltage_v: float | None = None,
        current_limit_a: float | None = None,
    ) -> dict[str, Any]:
        """Toggle one power channel and return the readback of the same call.

        For DP100/UDP6730 the setpoint arguments are ignored and never written: those
        bridges only expose the output switch and a readback.
        For IT6332A both setpoints must be supplied together when enabling.
        """
        kind = self.device_kind(device_cfg)
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        channel = self._channel(kind, channel)
        has_voltage = voltage_v is not None
        has_current_limit = current_limit_a is not None
        if enabled and kind in _SETPOINT_POWER_KINDS and has_voltage != has_current_limit:
            raise ValueError("it6332a requires voltage_v and current_limit_a together")
        setpoint: tuple[float, float] | None = None
        if enabled and kind in _SETPOINT_POWER_KINDS and has_voltage:
            setpoint = (
                _finite_number(voltage_v, "voltage_v", minimum=0.0),
                _finite_number(current_limit_a, "current_limit_a", minimum=0.0),
            )

        def action(handle: int, _kind: str) -> dict[str, Any]:
            if setpoint is not None:
                configured = _IRPowerReading()
                err = ctypes.create_string_buffer(_ERROR_BYTES)
                status = self._abi.IR_SetPowerChannel(
                    handle, channel, setpoint[0], setpoint[1],
                    ctypes.byref(configured), err, len(err))
                self._check("IR_SetPowerChannel", status, err)
            reading = _IRPowerReading()
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self._abi.IR_SetPowerOutput(
                handle, channel, int(enabled), ctypes.byref(reading), err, len(err))
            self._check("IR_SetPowerOutput", status, err)
            return self._readback(reading, "IR_SetPowerOutput")

        return self._run_opened(device_cfg, action)


def _load_installed_sdk(prefix: Path | str) -> Any:
    """Seam: load the frozen installed SDK pair (lazy, no import at module import)."""
    from irworkbench.sdk import load_installed_sdk

    return load_installed_sdk(prefix)


def list_directshow_sources(sdk_path: Path) -> dict[str, str]:
    """List DirectShow monikers only. Never construct a capture or power session."""
    import json

    abi = ctypes.CDLL(str(sdk_path))
    query = abi.IR_ListCaptureDevices
    query.argtypes = [ctypes.c_int32, ctypes.c_char_p, ctypes.c_int32,
                      ctypes.POINTER(ctypes.c_int32), ctypes.c_char_p, ctypes.c_int32]
    query.restype = ctypes.c_int32
    data = ctypes.create_string_buffer(1024 * 1024)
    err = ctypes.create_string_buffer(2048)
    required = ctypes.c_int32()
    if query(1, data, len(data), ctypes.byref(required), err, len(err)) != 0:
        raise RuntimeError(err.value.decode("utf-8", "replace") or "DirectShow enumeration failed")
    sources = {}
    for row in json.loads(data.value):
        name = str(row.get("name") or "").strip()
        path = str(row.get("device_path") or name).strip()
        if path:
            sources[path] = name or path
    return sources


def _station_sdk(location: Path | str) -> Any:
    path = Path(location).expanduser()
    prefix = path.parent.parent if path.name.casefold() == "ir_station.dll" else path
    return _load_installed_sdk(prefix)


def _detector_profile(profile_path: Path, features_path: Path) -> Any:
    """Seam: the production profile/feature encoder, no SDK and no IO."""
    from irworkbench.detector import DetectorProfile

    return DetectorProfile.from_files(profile_path, features_path)


def _detector_session(sdk: Any, connection: Mapping[str, Any], profile: Any,
                      power_ready: Callable[[], bool]) -> Any:
    """Seam: one detector serial session owned by the calling thread."""
    from irworkbench.detector import Detector

    return Detector(sdk, dict(connection), profile, power_ready=power_ready)


class _hybrid_driver_method:
    """Bind a ``DetectorDriver`` method to the class *or* to a live driver instance.

    Existing callers and tests use the class as a namespace
    (``DetectorDriver.execute_frames(...)`` and friends) and must keep the stateless
    open -> write -> close behaviour.  ``DirectHardwareSession`` holds a
    ``DetectorDriver(persistent=True)`` instance and needs those same calls to reach its
    cached serial session.  Both get one implementation; the first parameter is the
    instance when the attribute was read off an object and the class otherwise.
    """

    __slots__ = ("_function", "__name__")

    def __init__(self, function: Callable[..., Any]) -> None:
        self._function = function
        self.__name__ = getattr(function, "__name__", "")

    @property
    def __doc__(self) -> str | None:  # keep the wrapped function's docstring discoverable
        return getattr(self._function, "__doc__", None)

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        target = owner if instance is None else instance
        return self._function.__get__(target, owner if owner is not None else type(target))


class DetectorDriver:
    """Detector serial I/O from explicit profiles, without a flow power node.

    The caller supplies the station directory and the detector block of the station
    config; profile paths are resolved relative to it. No caller flow is inspected and
    no node is injected. When ``detector_cfg["power"]`` names a power device the supply
    output is re-read before every register write; otherwise only profile steps and
    protocol ACKs are reported.

    ``init_detector`` keeps the historical multi-step profile initialization. The CC
    helpers (``execute_frames`` and friends) send already-encoded frames from
    :class:`ir_test_runner.detector_profile.DetectorConfigProfile`, which covers detector
    families whose integration time lives in ``0x50``/``0x51`` commands as well as the
    ones that pack it into the ``0x52`` shadow configuration blob.

    ``DetectorDriver(persistent=True)`` additionally caches the SDK detector session
    (``IR_OpenDevice(IR_DETECTOR_SERIAL)`` handle) per ``(sdk, connection)`` pair and
    reuses it across CC writes.  ``irworkbench.detector.Detector`` is strictly single
    owner-thread affine (``Detector._check_owner``), while the runner starts every flow in
    a fresh ``QThread``, so all persistent ``open``/``write``/``close`` work runs on one
    dedicated daemon thread (``ir-detector-serial``) and callers are handed the result
    synchronously. ``close()`` therefore also guarantees the handle is really released on
    that thread before it returns — powering detector off can never race a live COM port.
    The handle is opened/closed exclusively through the frozen SDK (no C ABI change) and
    is released on ``close()``, on a cold-boot ``init_detector`` and whenever detector
    power is switched off (see ``DirectHardwareSession.power_set_output``).
    """

    def __init__(self, *, persistent: bool = False) -> None:
        self._persistent = bool(persistent)
        #: Guards the owner-thread bookkeeping and the cached-session map. It is never
        #: held while waiting on the owner thread, so ``close()`` cannot deadlock a write.
        self._session_lock = threading.RLock()
        #: ``(str(sdk location), canonical connection json) -> open detector session``
        self._sessions: dict[tuple[str, str], Any] = {}
        self._owner_thread: threading.Thread | None = None
        self._owner_queue: Queue[Any] | None = None
        self._owner_ident: int | None = None
        #: Reader-writer gate for detector power-off: ``_power_off_fences > 0`` rejects
        #: new ops, and ``power_off_fence()`` drains ``_active_ops`` to 0 before closing.
        self._fence_cond = threading.Condition(self._session_lock)
        self._power_off_fences: int = 0
        self._active_ops: int = 0

    # -- persistent serial handles -----------------------------------------
    def close(self) -> None:
        """Close every cached detector serial session on its owner thread (idempotent).

        Blocks until the owner thread has actually released the handles, so the caller may
        cut detector power immediately afterwards without racing a live COM port.
        """
        if not self._persistent:
            self._close_cached_sessions()
            return
        with self._session_lock:
            thread = self._owner_thread
            busy = bool(self._sessions) or (thread is not None and thread.is_alive())
        if not busy:
            self._close_cached_sessions()
            return
        try:
            self._run_on_owner_thread(self._close_cached_sessions, allow_during_fence=True)
        finally:
            self._stop_owner_thread()

    def invalidate(self) -> None:
        """Alias of :meth:`close` for callers that talk about invalidation."""
        self.close()

    def __del__(self) -> None:  # pragma: no cover - GC / interpreter shutdown best effort
        try:
            self._stop_owner_thread()
        except Exception:
            pass

    def cached_session_count(self) -> int:
        """Number of serial handles currently held open (tests / diagnostics)."""
        with self._session_lock:
            return len(self._sessions)

    def _close_cached_sessions(self, *, strict: bool = False) -> None:
        """Owner-thread body of :meth:`close`: drop and release every cached handle.

        When ``strict=True`` (used by :meth:`power_off_fence`), a close error is **not**
        swallowed and any handle that remains open is placed back in ``_sessions`` so the
        caller aborts power-off instead of cutting power under a live COM handle.
        """
        with self._session_lock:
            entries = list(self._sessions.items())
            self._sessions.clear()
        still_open: dict[tuple[str, str], Any] = {}
        first_error: BaseException | None = None
        for key, session in entries:
            if not strict:
                self._close_quietly(session)
                continue
            closer = getattr(session, "close", None)
            if not callable(closer):
                continue
            try:
                closer()
            except Exception as error:
                if first_error is None:
                    first_error = error
                if self._session_usable(session):
                    still_open[key] = session
        if still_open:
            with self._session_lock:
                for key, session in still_open.items():
                    self._sessions.setdefault(key, session)
        if first_error is not None:
            raise first_error

    @contextmanager
    def _admit_op(self, reason: str = "detector serial operation") -> Any:
        """Atomically admit one detector serial op unless a power-off fence is active."""
        with self._fence_cond:
            if self._power_off_fences > 0:
                raise HardwareReadbackError(
                    f"detector power-off in progress; refusing {reason}")
            self._active_ops += 1
        try:
            yield
        finally:
            with self._fence_cond:
                self._active_ops = max(0, self._active_ops - 1)
                if self._active_ops == 0:
                    self._fence_cond.notify_all()

    @contextmanager
    def power_off_fence(self) -> Any:
        """Block new detector serial ops, drain active ops, and strictly close all handles.

        While inside the ``with`` block, concurrent CC writes and ``init_detector`` calls
        immediately fail instead of opening a fresh COM handle behind the caller's back.
        Any op admitted before the fence started finishes before handles are closed.
        If closing an existing handle fails, the exception propagates so the caller aborts
        power-off cleanly.
        """
        with self._fence_cond:
            self._power_off_fences += 1
            while self._active_ops > 0:
                self._fence_cond.wait()
        try:
            if not self._persistent:
                self._close_cached_sessions(strict=True)
            else:
                with self._session_lock:
                    thread = self._owner_thread
                    busy = bool(self._sessions) or (thread is not None and thread.is_alive())
                if not busy:
                    self._close_cached_sessions(strict=True)
                else:
                    self._run_on_owner_thread(
                        lambda: self._close_cached_sessions(strict=True),
                        allow_during_fence=True,
                    )
                    self._stop_owner_thread()
            yield
        finally:
            with self._fence_cond:
                self._power_off_fences = max(0, self._power_off_fences - 1)
                self._fence_cond.notify_all()

    # -- single owner thread (``Detector`` is thread affine) ----------------
    def _owner_loop(self, queue_ref: "Queue[Any]") -> None:
        """Run submitted callables one at a time; this thread owns every session."""
        self._owner_ident = threading.get_ident()
        while True:
            item = queue_ref.get()
            if item is None:  # shutdown sentinel
                return
            function, future = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(function())
            except BaseException as error:  # re-raised on the submitting thread
                future.set_exception(error)

    def _ensure_owner_thread_locked(self) -> "Queue[Any]":
        """Start the owner thread if needed; caller must hold ``_session_lock``."""
        thread = self._owner_thread
        if thread is not None and thread.is_alive() and self._owner_queue is not None:
            return self._owner_queue
        queue_ref: Queue[Any] = Queue()
        self._owner_queue = queue_ref
        self._owner_ident = None
        self._owner_thread = threading.Thread(
            target=self._owner_loop,
            args=(queue_ref,),
            name=_DETECTOR_OWNER_THREAD_NAME,
            daemon=True,
        )
        self._owner_thread.start()
        return queue_ref

    def _on_owner_thread(self) -> bool:
        """``True`` when the current thread is the live serial-owner thread."""
        thread = self._owner_thread
        return (self._owner_ident is not None
                and threading.get_ident() == self._owner_ident
                and thread is not None
                and thread.is_alive())

    def _run_on_owner_thread(
        self,
        function: Callable[[], Any],
        *,
        allow_during_fence: bool = False,
    ) -> Any:
        """Run ``function`` on the session-owner thread and return/re-raise its outcome."""
        op_cm: Any = nullcontext() if allow_during_fence else self._admit_op()
        with op_cm:
            if not self._persistent:
                return function()
            if self._on_owner_thread():
                return function()  # already serialised: never re-submit (deadlock)
            with self._session_lock:
                queue_ref = self._ensure_owner_thread_locked()
                if self._on_owner_thread():
                    return function()
                future: Future = Future()
                queue_ref.put((function, future))
            return future.result()

    def _stop_owner_thread(self) -> None:
        """Drain, stop and join the owner thread (safe to call repeatedly)."""
        with self._session_lock:
            thread, queue_ref = self._owner_thread, self._owner_queue
            self._owner_thread = None
            self._owner_queue = None
            self._owner_ident = None
        if queue_ref is not None:
            queue_ref.put(None)  # sentinel behind any already-queued work
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_DETECTOR_OWNER_JOIN_SECONDS)

    @staticmethod
    def _session_key(location: Any, connection: Mapping[str, Any]) -> tuple[str, str]:
        """Stable cache key: one handle per SDK location and canonical connection."""
        try:
            canonical = json.dumps(dict(connection), ensure_ascii=False, allow_nan=False,
                                   sort_keys=True, separators=(",", ":"), default=str)
        except (TypeError, ValueError):  # pragma: no cover - exotic station values
            canonical = repr(sorted(dict(connection).items(), key=lambda item: str(item[0])))
        return str(location), canonical

    @staticmethod
    def _close_quietly(session: Any) -> None:
        """Release a session without masking the caller's own outcome."""
        closer = getattr(session, "close", None)
        if not callable(closer):
            return
        try:
            closer()
        except Exception:
            # An already-closed / vanished USB-CDC handle must not break release paths.
            pass

    @staticmethod
    def _session_usable(session: Any) -> bool:
        """``False`` when a cached session is closed or owned by another thread."""
        try:
            state = getattr(session, "is_open", True)
            if callable(state):
                state = state()
            return state is not False
        except Exception:
            # ``Detector.is_open`` raises when called off its construction thread.
            return False

    @staticmethod
    def _is_transient_detector_error(error: BaseException) -> bool:
        """Only lost serial handles are worth one reconnect; interlocks never are."""
        if isinstance(error, HardwareReadbackError):
            return False
        if isinstance(error, OSError):
            return True
        status = getattr(error, "status", None)
        return isinstance(status, int) and status in _TRANSIENT_DETECTOR_STATUSES

    def _cached_session(self, key: tuple[str, str]) -> Any | None:
        """Return the cached, still-open session for ``key`` (evicting a stale one)."""
        with self._session_lock:
            session = self._sessions.get(key)
        if session is None:
            return None
        if not self._session_usable(session):
            self._evict_session(key, session)
            return None
        return session

    def _evict_session_on_owner(self, key: tuple[str, str]) -> Any | None:
        """Evict ``key`` on the serial-owner thread (no thread is started when idle)."""
        with self._session_lock:
            pending = key in self._sessions
            thread = self._owner_thread
            alive = thread is not None and thread.is_alive()
        if self._persistent and (pending or alive):
            return self._run_on_owner_thread(
                lambda: self._evict_session(key),
                allow_during_fence=True,
            )
        return self._evict_session(key)

    def _evict_session(self, key: tuple[str, str], session: Any | None = None) -> Any | None:
        """Drop (and close) the cached session for ``key``; returns what was dropped."""
        with self._session_lock:
            current = self._sessions.pop(key, None)
        target = current if current is not None else session
        if target is not None:
            self._close_quietly(target)
        return target

    @staticmethod
    def _refresh_session_gate(session: Any, gate: Callable[[], bool]) -> None:
        """Point a reused session's own per-frame check at the current interlock."""
        try:
            session._power_ready = gate
        except Exception:  # pragma: no cover - slotted / foreign sessions
            pass

    def _open_cached(
        self,
        key: tuple[str, str],
        session: Any,
        *,
        boot_wait_ms: int,
        serial_settle_ms: int,
    ) -> None:
        """Open a fresh session and publish it as the cached handle for ``key``."""
        with self._session_lock:
            if self._power_off_fences > 0:
                raise HardwareReadbackError(
                    "detector power-off in progress; refusing to open detector serial")
        self._open_detector_serial(
            session, boot_wait_ms=boot_wait_ms, serial_settle_ms=serial_settle_ms)
        with self._session_lock:
            previous = self._sessions.get(key)
            self._sessions[key] = session
        if previous is not None and previous is not session:
            self._close_quietly(previous)

    def _persistent_write(
        self,
        key: tuple[str, str],
        *,
        sdk: Any,
        connection: Mapping[str, Any],
        profile: Any,
        gate: Callable[[], bool],
        boot_wait_ms: int,
        serial_settle_ms: int,
        body_for: Callable[[Any, list[int]], list[Any]],
        frame_total: int = 0,
    ) -> list[Any]:
        """Reuse the cached handle, with at most one reconnect while nothing was ACKed.

        Must run on the session-owner thread. ``body_for(session, sent)`` records the
        number of ACKed frames in ``sent`` so an already-applied frame is **never**
        replayed: a reconnect retry is only allowed while ``sent[0] == 0``.
        """
        attempt = 0
        while True:
            sent: list[int] = [0]
            session = self._cached_session(key)
            if session is not None:
                self._refresh_session_gate(session, gate)
                try:
                    return body_for(session, sent)
                except BaseException as error:
                    # A failed write may have left the handle half-dead: never keep it.
                    self._evict_session(key, session)
                    if not self._retry_allowed(error, sent, frame_total, attempt):
                        raise
                    self._require_gate(gate)
                    attempt += 1
                    continue

            session = _detector_session(sdk, connection, profile, gate)
            try:
                self._open_cached(
                    key, session,
                    boot_wait_ms=boot_wait_ms, serial_settle_ms=serial_settle_ms)
            except BaseException as error:
                # A half-open handle must be released exactly once before any retry.
                self._evict_session(key, session)
                if not self._retry_allowed(error, sent, frame_total, attempt):
                    raise
                self._require_gate(gate)
                attempt += 1
                continue
            try:
                return body_for(session, sent)
            except BaseException as error:
                self._evict_session(key, session)
                if not self._retry_allowed(error, sent, frame_total, attempt):
                    raise
                self._require_gate(gate)
                attempt += 1
                continue

    @classmethod
    def _retry_allowed(
        cls,
        error: BaseException,
        sent: list[int],
        frame_total: int,
        attempt: int,
    ) -> bool:
        """``True`` only when nothing was ACKed yet and one transparent retry is left."""
        acknowledged = sent[0] if sent else 0
        if acknowledged > 0:
            # Never replay an applied frame: report exactly where the plan stopped.
            try:
                error.add_note(
                    f"detector write aborted after {acknowledged} of {frame_total} "
                    "acknowledged frame(s); already-ACKed frames are never replayed")
            except Exception:  # pragma: no cover - exotic BaseException subclass
                pass
            return False
        return attempt == 0 and cls._is_transient_detector_error(error)

    @staticmethod
    def _require_gate(gate: Callable[[], bool]) -> None:
        """Fresh interlock evidence before a reconnect retry."""
        if gate() is not True:
            raise HardwareReadbackError(
                "detector power interlock is not satisfied; refusing to reopen the detector")

    @staticmethod
    def _cfg_path(config: Mapping[str, Any], station_dir: Path, label: str, *keys: str) -> Path:
        for key in keys:
            value = config.get(key)
            if isinstance(value, str) and value.strip():
                return resolve_station_relative(station_dir, value)
            if value is not None:
                raise ValueError(f"detector.{key} must be a non-empty string")
        raise ValueError(f"detector_cfg is missing {label} ({' or '.join(keys)})")

    # -- shared session plumbing (init_detector and the CC command helpers) ----
    @staticmethod
    def _supply_interlock(power_cfg: Any, sdk: Any) -> Callable[[], bool]:
        """Fresh supply readback gate invoked before every detector register write."""
        power_device = dict(_mapping(power_cfg, "detector.power"))
        power_channel = power_device.get("channel", 1)
        power_driver = PowerDriver(None, abi=sdk.libraries.station)

        def power_ready() -> bool:
            reading = power_driver.read(power_device, power_channel)
            if not reading["output_enabled"]:
                raise HardwareReadbackError(
                    "detector supply output is not enabled; refusing to initialize")
            return True

        return power_ready

    @staticmethod
    def _open_detector_serial(
        session: Any,
        *,
        boot_wait_ms: int,
        serial_settle_ms: int,
    ) -> None:
        """Boot wait + bounded serial open + settle delay (no close, no body)."""
        if boot_wait_ms:
            _sleep(boot_wait_ms / 1000.0)

        deadline = time.monotonic() + _DETECTOR_SERIAL_OPEN_TIMEOUT_SECONDS
        while True:
            try:
                session.open()
                break
            except Exception as error:
                # Only a still-enumerating port is retried; every other status is final.
                if getattr(error, "status", None) != _IR_IO_ERROR:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HardwareDriverError(
                        "IR_OpenDevice", _IR_IO_ERROR,
                        "detector control serial port did not open before the retry deadline",
                    ) from error
                _sleep(min(_DETECTOR_SERIAL_RETRY_SECONDS, remaining))
        if serial_settle_ms:
            _sleep(serial_settle_ms / 1000.0)

    @classmethod
    def _with_session(
        cls,
        session: Any,
        *,
        boot_wait_ms: int,
        serial_settle_ms: int,
        body: Callable[[], Any],
    ) -> Any:
        """Boot wait, bounded serial open, settle delay and a guaranteed close."""
        cls._open_detector_serial(
            session, boot_wait_ms=boot_wait_ms, serial_settle_ms=serial_settle_ms)

        primary_error: BaseException | None = None
        try:
            return body()
        except BaseException as error:
            primary_error = error
            raise
        finally:
            try:
                session.close()
            except BaseException as close_error:
                if primary_error is None:
                    raise
                primary_error.add_note(f"detector close also failed: {close_error}")

    @staticmethod
    def _validate_frames(frames: Any) -> tuple[tuple[int, bytes], ...]:
        """Validate a ``(command, payload)`` plan before any device or port is opened."""
        if isinstance(frames, (str, bytes, bytearray)) or not isinstance(frames, Iterable):
            raise ValueError("frames must be an iterable of (command, payload) pairs")
        planned: list[tuple[int, bytes]] = []
        for index, frame in enumerate(frames):
            if not isinstance(frame, (tuple, list)) or len(frame) != 2:
                raise ValueError(f"frames[{index}] must be a (command, payload) pair")
            command, payload = frame
            command = _integer(command, f"frames[{index}] command", minimum=0, maximum=255)
            if not isinstance(payload, (bytes, bytearray)):
                raise ValueError(f"frames[{index}] payload must be immutable bytes")
            if not 1 <= len(payload) <= 255:
                raise ValueError(f"frames[{index}] payload must be 1..255 bytes")
            planned.append((command, bytes(payload)))
        if not planned:
            raise ValueError("a detector write plan must contain at least one frame")
        return tuple(planned)

    @staticmethod
    def _write_one_frame(session: Any, operation: str, command: int, payload: bytes) -> Any:
        """Send exactly one frame through the session's per-frame power-checked writer."""
        writer = getattr(session, "_write", None)
        if callable(writer):
            return writer(operation, ((command, payload),))
        # Older/foreign sessions: fall back to the same SDK call ``Detector._write`` uses.
        call = getattr(session, "_call", None)
        handle = getattr(session, "_handle", None)
        if not callable(call) or handle is None:
            raise HardwareDriverError(
                "IR_SetDetectorRegister", _IR_IO_ERROR,
                "detector session exposes neither _write nor an open _handle")
        data = (ctypes.c_uint8 * len(payload)).from_buffer_copy(payload)
        call("IR_SetDetectorRegister", handle, command, data, len(payload))
        return ()

    @staticmethod
    def _profile_from_config(
        config: Mapping[str, Any],
        station_dir: Path,
        profile: Any = None,
    ) -> Any:
        """Return the caller's profile, or load ``detector_cfg['profile']`` as one."""
        if profile is not None:
            return profile
        try:
            path = DetectorDriver._cfg_path(config, station_dir, "profile", "profile", "profile_path")
            return DetectorConfigProfile.from_jsonc_file(path)
        except (ValueError, OSError) as error:
            raise ValueError(
                "this detector command needs a DetectorConfigProfile: pass profile=... or "
                f"configure detector.profile with a schema_version 1 JSONC profile ({error})"
            ) from error

    @staticmethod
    def _interlock_gate(
        config: Mapping[str, Any],
        sdk: Any,
        power_ready: Callable[[], bool] | None,
        require_power_interlock: bool,
    ) -> Callable[[], bool]:
        """Resolve the fresh-readback gate, refusing ACK-only writes when asked to."""
        if power_ready is not None:
            if not callable(power_ready):
                raise ValueError("power_ready must be a callable returning True")
            return power_ready
        power_cfg = config.get("power")
        if power_cfg is not None:
            return DetectorDriver._supply_interlock(power_cfg, sdk)
        if require_power_interlock:
            # A CC write with no supply evidence may never fall back to the ACK-only gate.
            raise HardwareReadbackError(
                "detector supply interlock is required before register writes")

        def gate() -> bool:
            # No supply binding: ACK evidence only, never physical readiness.
            return True

        return gate

    @staticmethod
    def _features_descriptor(
        config: Mapping[str, Any],
        station_dir: Path,
    ) -> dict[str, Any] | None:
        """Lazily load ``detector_cfg['features']``/``features_path`` as a parsed descriptor.

        Without it the CC encoders would silently fall back to the TC002A defaults, which
        is wrong for any detector family with a different DAC scale / command map.
        """
        for key in ("features", "features_path"):
            value = config.get(key)
            if value is None:
                continue
            if not isinstance(value, (str, Path)) or not str(value).strip():
                raise ValueError(f"detector.{key} must be a non-empty string")
            path = resolve_station_relative(station_dir, str(value))
            try:
                return parse_jsonc(path.read_text(encoding="utf-8-sig"))
            except OSError as error:
                raise ValueError(
                    f"detector.{key} descriptor could not be read ({path}): {error}") from error
            except ValueError as error:
                raise ValueError(
                    f"detector.{key} descriptor is not valid JSONC ({path}): {error}") from error
        return None

    @_hybrid_driver_method
    def execute_frames(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        frames: Any,
        *,
        sdk_dll_path: Path | str | None = None,
        power_ready: Callable[[], bool] | None = None,
        require_power_interlock: bool = False,
        profile: Any = None,
        mode: str = "",
    ) -> dict[str, Any]:
        """Send pre-encoded ``(command, payload)`` frames with a per-frame power interlock.

        The whole plan is validated before the serial port opens, and ``power_ready()``
        is evaluated again immediately before **every** frame (config-derived supply
        readback unless the caller injects its own interlock).  With
        ``require_power_interlock=True`` a detector block that names no supply and passes
        no ``power_ready`` callable is refused before the port is touched.  No ACK is ever
        reported as register readback or physical readiness.

        Called on ``DetectorDriver(persistent=True)`` the call reuses the cached serial
        handle for ``(sdk, connection)`` under a re-entrant lock; a lost handle is retried
        exactly once.  Called on the class it opens -> writes -> closes as it always has.
        """
        driver = owner if isinstance(owner, DetectorDriver) else None
        config = _mapping(detector_cfg, "detector_cfg")
        station_dir = Path(station_dir)
        planned = owner._validate_frames(frames)
        if (require_power_interlock and power_ready is None
                and config.get("power") is None):
            # Refuse before the SDK is loaded or the serial port is opened.
            raise HardwareReadbackError(
                "detector supply interlock is required before register writes")
        injected = power_ready is not None
        if injected:
            if not callable(power_ready):
                raise ValueError("power_ready must be a callable returning True")
            # A caller-owned interlock is authoritative and needs no SDK: honour it first.
            if power_ready() is not True:  # type: ignore[misc]
                raise HardwareReadbackError(
                    "detector power interlock is not satisfied; refusing to open the detector")
        connection = dict(_mapping(config.get("connection"), "detector.connection"))
        boot_wait_ms = _integer(config.get("boot_wait_ms", 0), "detector.boot_wait_ms", maximum=600000)
        serial_settle_ms = _integer(
            config.get("serial_settle_ms", 1000), "detector.serial_settle_ms", maximum=60000)

        location = sdk_dll_path if sdk_dll_path is not None else config.get("sdk_prefix")
        if location is None:
            raise ValueError("real detector writes require sdk_dll_path or detector_cfg['sdk_prefix']")
        if not isinstance(location, (str, Path)):
            raise ValueError("sdk dll path/prefix must be a string or Path")
        if sdk_dll_path is None:
            location = resolve_station_relative(station_dir, str(location))
        sdk = _station_sdk(location)

        gate = owner._interlock_gate(config, sdk, power_ready, bool(require_power_interlock))

        # Pre-flight: never touch the serial port when the interlock already refuses.
        if not injected and gate() is not True:
            raise HardwareReadbackError(
                "detector power interlock is not satisfied; refusing to open the detector")

        def body_for(session: Any, sent: list[int]) -> list[Any]:
            acks: list[Any] = []
            for command, payload in planned:
                # Fresh interlock evidence before EVERY frame, never a cached boolean.
                if gate() is not True:
                    raise HardwareReadbackError(
                        "detector power interlock is not satisfied; refusing to write frames")
                acks.extend(owner._write_one_frame(
                    session, f"execute:0x{command:02X}", command, payload))
                sent[0] += 1
            return acks

        if driver is not None and driver._persistent:
            # ``Detector`` is single owner-thread affine: every cached-session touch runs
            # on the driver's dedicated serial thread, never on the calling flow thread.
            acks = driver._run_on_owner_thread(
                lambda: driver._persistent_write(
                    driver._session_key(location, connection),
                    sdk=sdk,
                    connection=connection,
                    profile=profile,
                    gate=gate,
                    boot_wait_ms=boot_wait_ms,
                    serial_settle_ms=serial_settle_ms,
                    body_for=body_for,
                    frame_total=len(planned),
                )
            )
        else:
            session = _detector_session(sdk, connection, profile, gate)
            acks = owner._with_session(
                session,
                boot_wait_ms=boot_wait_ms,
                serial_settle_ms=serial_settle_ms,
                body=lambda: body_for(session, [0]),
            )

        result: dict[str, Any] = {
            "ack_ok": True,
            "writes": len(acks),
            "commands": [f"0x{command:02X}" for command, _payload in planned],
            "model": str(getattr(profile, "model", "") or config.get("model", "") or ""),
        }
        if mode:
            result["mode"] = mode
        if profile is not None and hasattr(profile, "config_data_hex"):
            result["config_hex"] = profile.config_data_hex()
        return result

    # -- CC command helpers (optional persistent ``DetectorConfigProfile``) -----
    @_hybrid_driver_method
    def set_integration_time(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        *,
        integration_us: int,
        frame_hz: int = _DEFAULT_FRAME_HZ,
        clock_mhz: int = 10,
        profile: Any = None,
        descriptor: Mapping[str, Any] | None = None,
        sdk_dll_path: Path | str | None = None,
        power_ready: Callable[[], bool] | None = None,
        require_power_interlock: bool = False,
    ) -> dict[str, Any]:
        """Set the integration time (``0x50``/``0x51`` or packed ``0x52`` bitfields).

        Pass the same ``profile`` object across calls: the shadow ``0x52`` blob is updated
        in place *after* the frames are acknowledged, so a packed-timing detector only ever
        publishes complete configurations and never advances past a refused write.  The
        ``detector.features`` descriptor is loaded automatically when ``descriptor`` is
        not supplied, so a family DAC/command map is never silently replaced by TC002A
        defaults.
        """
        base = Path(station_dir)
        packed = descriptor if descriptor is not None else owner._features_descriptor(
            _mapping(detector_cfg, "detector_cfg"), base)
        resolved = owner._profile_from_config(detector_cfg, base, profile)
        # Build on a clone and only adopt it once the detector acknowledged every frame.
        candidate = resolved.clone()
        mode, frames = candidate.set_integration_timing(
            integration_us, frame_hz, clock_mhz=clock_mhz, descriptor=packed)
        result = owner.execute_frames(
            detector_cfg, station_dir, frames,
            sdk_dll_path=sdk_dll_path, power_ready=power_ready,
            require_power_interlock=require_power_interlock, profile=candidate, mode=mode)
        resolved.adopt(candidate)
        return result

    @_hybrid_driver_method
    def set_gpol(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        *,
        voltage_v: float,
        profile: Any = None,
        descriptor: Mapping[str, Any] | None = None,
        sdk_dll_path: Path | str | None = None,
        power_ready: Callable[[], bool] | None = None,
        require_power_interlock: bool = False,
    ) -> dict[str, Any]:
        """Set the GPOL bias voltage through the descriptor DAC formula.

        The ``detector.features`` descriptor (``GpolVoltageV`` ``cmd``/``scale``) is used
        when ``descriptor`` is not supplied.
        """
        packed = descriptor if descriptor is not None else owner._features_descriptor(
            _mapping(detector_cfg, "detector_cfg"), Path(station_dir))
        frames = DetectorConfigProfile.build_gpol_frame(voltage_v, descriptor=packed)
        return owner.execute_frames(
            detector_cfg, station_dir, frames,
            sdk_dll_path=sdk_dll_path, power_ready=power_ready,
            require_power_interlock=require_power_interlock, profile=profile, mode="gpol")

    @_hybrid_driver_method
    def set_timing(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        *,
        clock_mhz: int,
        phase_ns: int,
        sample_code: int,
        profile: Any = None,
        descriptor: Mapping[str, Any] | None = None,
        sdk_dll_path: Path | str | None = None,
        power_ready: Callable[[], bool] | None = None,
        require_power_interlock: bool = False,
    ) -> dict[str, Any]:
        """Set the clock divider, sample point and phase in one write plan.

        The ``detector.features`` descriptor is used when ``descriptor`` is not supplied.
        """
        packed = descriptor if descriptor is not None else owner._features_descriptor(
            _mapping(detector_cfg, "detector_cfg"), Path(station_dir))
        frames = DetectorConfigProfile.build_timing_frames(
            clock_mhz, phase_ns, sample_code, descriptor=packed)
        return owner.execute_frames(
            detector_cfg, station_dir, frames,
            sdk_dll_path=sdk_dll_path, power_ready=power_ready,
            require_power_interlock=require_power_interlock, profile=profile, mode="timing")

    @_hybrid_driver_method
    def set_config_field(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        field_id: str,
        value: Any,
        *,
        profile: Any = None,
        sdk_dll_path: Path | str | None = None,
        power_ready: Callable[[], bool] | None = None,
        require_power_interlock: bool = False,
    ) -> dict[str, Any]:
        """Mutate one ``0x52`` configuration field and commit the whole shadow blob.

        The caller's ``profile`` advances only when the write was acknowledged.  ``field_id``
        resolves case-insensitively when it is unambiguous (``"upcol"`` -> ``"UPCOL"``).
        """
        resolved = owner._profile_from_config(detector_cfg, Path(station_dir), profile)
        # Build on a clone and only adopt it once the detector acknowledged the blob.
        candidate = resolved.clone()
        command, payload = candidate.set_field(field_id, value)
        result = owner.execute_frames(
            detector_cfg, station_dir, ((command, payload),),
            sdk_dll_path=sdk_dll_path, power_ready=power_ready,
            require_power_interlock=require_power_interlock, profile=candidate,
            mode=f"config:{field_id}")
        resolved.adopt(candidate)
        return result

    @_hybrid_driver_method
    def send_raw_cmd(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        cmd_hex: str | int,
        payload_hex: str | bytes,
        *,
        profile: Any = None,
        sdk_dll_path: Path | str | None = None,
        power_ready: Callable[[], bool] | None = None,
        require_power_interlock: bool = False,
    ) -> dict[str, Any]:
        """R&D escape hatch: send one validated raw CC frame.

        A raw ``0x52`` write of the profile's own blob length is adopted back into the
        ``profile`` **after** the ACK, so the next ``set_config_field`` preserves the bits
        the raw frame wrote instead of rolling them back to the stale shadow values.  A
        payload of the wrong length is rejected before the serial port is opened.
        """
        frames = DetectorConfigProfile.parse_raw_cmd(cmd_hex, payload_hex)
        command, payload = frames[0]
        adopts = (
            profile is not None
            and getattr(profile, "command", None) == command
        )
        if adopts:
            expected = getattr(profile, "byte_length", None)
            if isinstance(expected, int) and len(payload) != expected:
                raise ValueError(
                    f"raw 0x{command:02X} payload must be exactly {expected} bytes to keep the "
                    f"shadow profile in sync, got {len(payload)}")
        result = owner.execute_frames(
            detector_cfg, station_dir, frames,
            sdk_dll_path=sdk_dll_path, power_ready=power_ready,
            require_power_interlock=require_power_interlock, profile=profile, mode="raw")
        if adopts and result.get("ack_ok") is True:
            adopter = getattr(profile, "adopt_bytes", None)
            if callable(adopter):
                adopter(payload)
        return result

    @_hybrid_driver_method
    def init_detector(
        owner,
        detector_cfg: Mapping[str, Any],
        station_dir: Path | str,
        *,
        sdk_dll_path: Path | str | None = None,
        integration_us: int | None = None,
        frame_hz: int | None = None,
        power_ready: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Run the proven multi-step detector serial init and return ACK evidence."""
        config = _mapping(detector_cfg, "detector_cfg")
        station_dir = Path(station_dir)
        connection = dict(_mapping(config.get("connection"), "detector.connection"))
        profile_path = owner._cfg_path(config, station_dir, "profile", "profile", "profile_path")
        features_path = owner._cfg_path(config, station_dir, "features", "features", "features_path")

        steps = config.get("steps", _DETECTOR_STEPS)
        if (not isinstance(steps, (list, tuple)) or not steps
                or any(not isinstance(step, str) or not step for step in steps)
                or len(set(steps)) != len(steps)):
            raise ValueError("detector.steps must be a non-empty sequence of distinct step names")
        steps = tuple(steps)

        settings = dict(_mapping(config.get("settings", {}), "detector.settings"))
        for name, value, default in (
            ("integration_us", integration_us, _DEFAULT_INTEGRATION_US),
            ("frame_hz", frame_hz, _DEFAULT_FRAME_HZ),
        ):
            settings[name] = _integer(value, name, minimum=1) if value is not None else _integer(
                settings.get(name, default), f"detector.settings.{name}", minimum=1)

        boot_wait_ms = _integer(config.get("boot_wait_ms", 0), "detector.boot_wait_ms", maximum=600000)
        serial_settle_ms = _integer(
            config.get("serial_settle_ms", 1000), "detector.serial_settle_ms", maximum=60000)

        location = sdk_dll_path if sdk_dll_path is not None else config.get("sdk_prefix")
        if location is None:
            raise ValueError("real detector init requires sdk_dll_path or detector_cfg['sdk_prefix']")
        if not isinstance(location, (str, Path)):
            raise ValueError("sdk dll path/prefix must be a string or Path")
        if sdk_dll_path is None:
            location = resolve_station_relative(station_dir, str(location))

        # A cold-boot init must start from a clean handle: a cached persistent session for
        # the same port would make IR_OpenDevice fail with IR_BUSY against the stale handle.
        # The eviction (and its close) must happen on the serial-owner thread.
        driver = owner if isinstance(owner, DetectorDriver) else None
        op_cm: Any = driver._admit_op("detector initialization") if driver is not None else nullcontext()
        with op_cm:
            if driver is not None:
                driver._evict_session_on_owner(driver._session_key(location, connection))

            sdk = _station_sdk(location)

            # Validate the complete write plan before opening any device or serial port.
            profile = _detector_profile(profile_path, features_path)
            try:
                planned = tuple(frame for step in steps for frame in profile.commands(step, settings))
            except KeyError as error:
                raise ValueError(f"detector settings are missing {error} for the selected steps") from error
            if not planned:
                raise ValueError("detector init plan contains no register writes")

            gate = owner._interlock_gate(config, sdk, power_ready, False)
            session = _detector_session(sdk, connection, profile, gate)
            acks = owner._with_session(
                session,
                boot_wait_ms=boot_wait_ms,
                serial_settle_ms=serial_settle_ms,
                body=lambda: session.initialize(steps, settings),
            )

        return {
            "ack_ok": True,
            "steps": list(steps),
            "writes": len(acks),
            "model": getattr(profile, "model", ""),
            "boot_wait_ms": boot_wait_ms,
            "serial_settle_ms": serial_settle_ms,
        }


@dataclass(frozen=True)
class _CaptureCommand:
    kind: str
    future: Future
    frames: int = 0
    discard_frames: int = 0
    timeout_ms: int = 0


def _preview_frame(pixels: Any) -> np.ndarray:
    array = np.asarray(pixels)
    if array.dtype != np.dtype("uint16") or array.ndim != 3 or array.shape[0] != 1:
        raise HardwareReadbackError("FX3 preview must be one (H, W) uint16 frame")
    if array.shape[1] <= 0 or array.shape[2] <= 0:
        raise HardwareReadbackError("FX3 preview frame has an empty shape")
    return np.array(array[0], dtype=np.uint16, copy=True)


def _batch_pixels(pixels: Any, frames: int) -> np.ndarray:
    array = np.asarray(pixels)
    if array.dtype != np.dtype("uint16") or array.ndim != 3 or array.shape[0] != frames:
        raise HardwareReadbackError(f"FX3 batch must be ({frames}, H, W) uint16")
    if array.shape[1] <= 0 or array.shape[2] <= 0:
        raise HardwareReadbackError("FX3 batch frame has an empty shape")
    return np.array(array, dtype=np.uint16, copy=True)


class Fx3LiveCapture:
    """One DirectShow/FX3 source owned by a background thread with a latest-only slot.

    All SDK calls (open, start, preview, batch read, stop, close) run on the owner
    thread. The only cross-thread native call is ``request_stop``. ``open()`` returns
    once the source is started, never waiting for a frame; raw frames coalesce into a
    single-slot buffer so a slow consumer cannot apply backpressure, and the inverted
    display frame is rendered in place into a pre-allocated triple buffer so the UI
    thread neither allocates nor copies per frame.
    """

    def __init__(self, capture_cfg: Mapping[str, Any], sdk_prefix: Path | str,
                 *, backend: Any = None, pixels_inverted: bool = True) -> None:
        config = _mapping(capture_cfg, "capture_cfg")
        backend_name = config.get("backend", "fx3")
        if (not isinstance(backend_name, str)
                or backend_name.strip().casefold() != "fx3"):
            raise ValueError(
                f"live capture supports the fx3 backend only, got {backend_name!r}")
        name = config.get("name")
        if not isinstance(name, str) or not name or "\x00" in name:
            raise ValueError("capture_cfg.name must be a non-empty DirectShow device name")
        valid_bits = config.get("valid_bits", 16)
        if type(valid_bits) is not int or not 0 <= valid_bits <= 16:
            raise ValueError("capture_cfg.valid_bits must be an integer in 0..16")
        if not isinstance(sdk_prefix, (str, Path)) or not str(sdk_prefix):
            raise ValueError("sdk_prefix must be the frozen SDK install prefix")
        if isinstance(backend, str):
            # The station's capture backend field may be passed through by name.
            if backend.strip().casefold() != "fx3":
                raise ValueError(f"live capture supports the fx3 backend only, got {backend!r}")
            backend = None
        self._name = name
        self._valid_bits = valid_bits
        self._sdk_prefix = sdk_prefix
        self._backend = backend
        # Station-owned pixel polarity: ``True`` means the RAW stream is inverted
        # (``65535 - raw`` is the physical DN), so the display pool is pre-inverted.  The
        # session pushes its single-source-of-truth flag in via ``set_pixels_inverted``.
        self._pixels_inverted = bool(pixels_inverted)
        self.preview_interval_s = 0.001
        self.close_timeout_s = 15.0
        self._latest: np.ndarray | None = None
        self._latest_lock = threading.Lock()
        self._frame_notified = False
        # Triple-buffer display pool guarded by ``_latest_lock``. Slot ownership is
        # exactly {producer, ready, consumer} plus ``_display_free``, so the producer
        # can never write the buffer the consumer is currently uploading.
        self._display_bufs: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        self._display_shape: tuple[int, int] | None = None
        self._display_free: list[int] = []
        self._display_write_idx: int | None = None
        self._display_ready_idx: int | None = None
        self._display_read_idx: int | None = None
        self._display_ready = False
        self._on_frame: Callable[[], None] | None = None
        self._published = 0
        self._commands: Queue[_CaptureCommand] = Queue()
        self._ready = threading.Event()
        self._state_lock = threading.Lock()
        self._batch_lock = threading.Lock()
        self._pending: Future | None = None
        self._thread: threading.Thread | None = None
        self._session: Any = None
        self._info: dict[str, Any] = {}
        self._fatal: BaseException | None = None
        self._released = False
        self._stopped = False
        self._stop_result: dict[str, Any] | None = None

    def open(self) -> dict[str, Any]:
        """Start the owner thread; return source facts once the source is running."""
        with self._state_lock:
            if self._stopped:
                raise RuntimeError("FX3 live capture is stopped; create a new instance to reopen")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="ir-fx3-live-capture", daemon=True)
                self._thread.start()
        if not self._ready.wait(self.close_timeout_s):
            raise TimeoutError("FX3 live capture startup timed out")
        if self._fatal is not None:
            raise RuntimeError(f"FX3 live capture startup failed: {self._fatal}") from self._fatal
        return dict(self._info)

    def set_frame_callback(self, callback: Callable[[], None] | None) -> None:
        """Register a coalesced callback invoked when a new preview frame arrives."""
        with self._latest_lock:
            self._on_frame = callback
            self._frame_notified = False

    def pop_latest_frame(self) -> np.ndarray | None:
        """Return the newest unpublished (H, W) uint16 frame, or None if none is pending."""
        with self._latest_lock:
            frame, self._latest = self._latest, None
            self._frame_notified = False
        return frame

    @property
    def pixels_inverted(self) -> bool:
        """Whether the RAW stream is inverted (``65535 - raw`` is the physical DN)."""
        return bool(self._pixels_inverted)

    @pixels_inverted.setter
    def pixels_inverted(self, enabled: bool) -> None:
        self.set_pixels_inverted(enabled)

    def set_pixels_inverted(self, enabled: bool) -> bool:
        """Choose whether the producer pre-inverts the display pool (never both ways).

        Dropping the display pool also drops any buffer prepared with the previous
        polarity, so the consumer can never paint one stale inverted frame after a toggle.
        """
        value = bool(enabled)
        with self._latest_lock:
            self._pixels_inverted = value
            self._display_bufs = None
            self._display_shape = None
            self._display_free = []
            self._display_write_idx = None
            self._display_ready_idx = None
            self._display_read_idx = None
            self._display_ready = False
        return value

    def pop_latest_display_frame(self, invert: bool | None = None) -> np.ndarray | None:
        """Return the pre-allocated display buffer, or None if no new frame.

        Zero allocation and zero copy on the caller thread: the returned ``(H, W)
        uint16`` array is one of the capture's three display slots and holds the frame in
        the capture's configured polarity (``65535 - raw`` when ``pixels_inverted``). It
        stays valid, and is never written again, until the next call to this method,
        because a slot is only recycled once the consumer has swapped past it.

        ``invert`` lets the caller *request* a polarity explicitly.  When it matches the
        producer's polarity the zero-copy slot is returned unchanged; when it differs the
        raw latest frame is converted on the spot (one inversion, never doubled).
        """
        wanted = self._pixels_inverted if invert is None else bool(invert)
        if wanted != self._pixels_inverted:
            raw = self.pop_latest_frame()
            if raw is None:
                return None
            if wanted:
                return np.subtract(np.uint16(65535), raw, dtype=np.uint16)
            return np.asarray(raw, dtype=np.uint16)
        with self._latest_lock:
            ready = self._display_ready_idx
            if not self._display_ready or ready is None or self._display_bufs is None:
                self._display_ready = False
                self._frame_notified = False
                return None
            if self._display_read_idx is not None:
                # Hand the previously returned slot back to the producer only now.
                self._display_free.append(self._display_read_idx)
            self._display_read_idx = ready
            self._display_ready_idx = None
            self._display_ready = False
            self._frame_notified = False
            return self._display_bufs[self._display_read_idx]

    def acquire_batch(self, frame_count: int = 10, discard_count: int = 12,
                      timeout_ms: int = 5000) -> np.ndarray:
        """Flush ``discard_count`` frames then return raw (frame_count, H, W) uint16."""
        frames = _integer(frame_count, "frame_count", minimum=1)
        discard = _integer(discard_count, "discard_count", minimum=0)
        timeout = _integer(timeout_ms, "timeout_ms", minimum=1)
        self._require_live()
        with self._batch_lock:
            if self._pending is not None and not self._pending.done():
                raise RuntimeError("FX3 live capture already has a batch request in flight")
            future: Future = Future()
            self._pending = future
            self._commands.put(
                _CaptureCommand("batch", future, frames, discard, timeout))
        try:
            return future.result(timeout=timeout / 1000.0)
        except FutureTimeout:
            raise TimeoutError(
                f"FX3 live capture did not return {frames} frames within {timeout} ms") from None

    def stop(self) -> dict[str, Any]:
        """Stop the owner thread and close the DirectShow source; idempotent."""
        with self._state_lock:
            if self._stop_result is not None:
                return dict(self._stop_result)
            self._stopped = True
            thread = self._thread
        if thread is None:
            result: dict[str, Any] = {
                "stopped": True, "closed": True, "frames": self._published, "error": None}
            with self._state_lock:
                self._stop_result = dict(result)
            return dict(result)

        session = self._session
        if session is not None:
            try:
                session.request_stop()
            except Exception:
                pass  # best-effort interruption only; the owner thread still closes

        release_error: BaseException | None = None
        if thread.is_alive():
            future: Future = Future()
            self._commands.put(_CaptureCommand("close", future))
            deadline = time.monotonic() + self.close_timeout_s
            while not future.done() and thread.is_alive() and time.monotonic() < deadline:
                _sleep(0.01)
            if future.done():
                try:
                    release_error = future.result()
                except BaseException as error:  # pragma: no cover - defensive
                    release_error = error
        thread.join(self.close_timeout_s)

        errors = [str(error) for error in (self._fatal, release_error) if error is not None]
        closed = not thread.is_alive()
        if not closed:
            errors.append("FX3 live capture thread did not exit after stop")
        with self._latest_lock:
            frames = self._published
        result = {
            "stopped": True,
            "closed": closed,
            "frames": frames,
            "error": "; ".join(errors) or None,
        }
        with self._state_lock:
            self._stop_result = dict(result)
        return dict(result)

    def _require_live(self) -> Any:
        if self._stopped:
            raise RuntimeError("FX3 live capture is stopped")
        thread = self._thread
        if thread is None:
            raise RuntimeError("open() the FX3 live capture before use")
        if not thread.is_alive():
            raise RuntimeError(f"FX3 live capture thread is not running: {self._fatal}")
        if self._fatal is not None:
            raise RuntimeError(f"FX3 live capture failed: {self._fatal}") from self._fatal
        return self._session

    def _create_backend(self) -> Any:
        from irworkbench.capture import CaptureSession, CaptureSource

        sdk = _load_installed_sdk(self._sdk_prefix)
        return CaptureSession(sdk, CaptureSource.fx3(self._name, self._valid_bits))

    def _run(self) -> None:
        session = None
        winmm = None
        if sys.platform == "win32":
            try:
                winmm = ctypes.WinDLL("winmm")
                winmm.timeBeginPeriod(1)
            except Exception:
                winmm = None
        try:
            try:
                session = self._backend if self._backend is not None else self._create_backend()
                session.open()
                self._session = session
                session.start()
                self._info = {
                    "backend": "fx3", "name": self._name, "valid_bits": self._valid_bits}
            except BaseException as error:
                self._fatal = error
                return
            finally:
                self._ready.set()

            had_frame = False
            while True:
                try:
                    if had_frame:
                        command = self._commands.get_nowait()
                    else:
                        command = self._commands.get(timeout=self.preview_interval_s)
                except Empty:
                    ok, had_frame = self._preview()
                    if not ok:
                        return
                    continue
                if command.kind == "close":
                    command.future.set_result(self._release(session))
                    return
                self._run_batch(session, command)
                had_frame = False
        finally:
            self._release(session)
            self._session = None
            self._ready.set()
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass

    def _reserve_display_write(self, shape: tuple[int, int]) -> np.ndarray:
        """Pin the producer write slot, allocating the pool lazily or on shape change."""
        with self._latest_lock:
            if self._display_bufs is None or self._display_shape != shape:
                # A fresh pool drops the old indices only: a buffer already handed to
                # the consumer keeps its own reference and is never written again.
                self._display_bufs = tuple(
                    np.empty(shape, dtype=np.uint16)
                    for _ in range(_DISPLAY_BUFFER_COUNT))  # type: ignore[assignment]
                self._display_shape = shape
                self._display_free = list(range(_DISPLAY_BUFFER_COUNT))
                self._display_write_idx = None
                self._display_ready_idx = None
                self._display_read_idx = None
                self._display_ready = False
            if self._display_write_idx is None:
                # Three slots, and at most ``ready`` + ``read`` can be held here.
                if not self._display_free:  # pragma: no cover - invariant above
                    raise RuntimeError("FX3 display buffer pool is exhausted")
                # FIFO so the three slots rotate round-robin instead of ping-ponging
                # between two of them (the pool holds at most three entries).
                self._display_write_idx = self._display_free.pop(0)
            return self._display_bufs[self._display_write_idx]

    def _publish_display_frame(self) -> None:
        """Lock held: promote the written slot to ``ready``, recycling the stale one."""
        write = self._display_write_idx
        self._display_write_idx = None
        if write is None:  # pragma: no cover - reserve always pins one slot
            return
        if self._display_ready_idx is not None:
            self._display_free.append(self._display_ready_idx)
        self._display_ready_idx = write
        self._display_ready = True

    def _preview(self) -> tuple[bool, bool]:
        session = self._session
        if session is None:
            return False, False
        try:
            batch = session.preview()
            if batch is None:
                return True, False
            frame = _preview_frame(getattr(batch, "pixels", None))
        except BaseException as error:
            self._fatal = error
            return False, False
        # Invert in place outside the lock: the write slot belongs to this thread only
        # until it is published below, so no consumer can observe a torn frame. A pool
        # failure is reported as fatal instead of silently ending the owner thread.
        try:
            write = self._reserve_display_write(frame.shape)
            if self._pixels_inverted:
                np.subtract(np.uint16(65535), frame, out=write)
            else:
                np.copyto(write, frame)
        except BaseException as error:  # pragma: no cover - reserve allocates exactly this
            self._fatal = error
            return False, False
        callback: Callable[[], None] | None = None
        with self._latest_lock:
            self._latest = frame
            self._publish_display_frame()
            self._published += 1
            if not self._frame_notified and self._on_frame is not None:
                self._frame_notified = True
                callback = self._on_frame
        if callback is not None:
            try:
                callback()
            except Exception:
                pass
        return True, True

    def _run_batch(self, session: Any, command: _CaptureCommand) -> None:
        try:
            batch = session.read_batch(
                frames=command.frames,
                timeout_ms=command.timeout_ms,
                discard_frames=command.discard_frames,
            )
            result = _batch_pixels(getattr(batch, "pixels", None), command.frames)
        except BaseException as error:
            command.future.set_exception(error)
            return
        command.future.set_result(result)

    def _release(self, session: Any) -> BaseException | None:
        if session is None or self._released:
            return None
        self._released = True
        errors: list[BaseException] = []
        for name in ("stop", "close"):
            action = getattr(session, name, None)
            if action is None:
                continue
            try:
                action()
            except BaseException as error:
                errors.append(error)
        return errors[0] if errors else None


class RawReplayLiveCapture:
    """Real-RAW16 replay capture with the exact same live/triple-buffer API as ``Fx3LiveCapture``.

    Used when FX3 DirectShow is temporarily unavailable (e.g. plugged into a USB 2.0 port)
    while all other station hardware (DP100, UDP6730, COM5 detector, VISA DMM) remains live.
    Supports either a single ``frames.raw`` file or a run folder containing ``run_manifest.json``
    and ``burst_*/frames.raw`` (selecting the largest burst automatically via ``np.memmap``).
    """

    def __init__(
        self,
        replay_path: Path | str,
        *,
        width: int = 640,
        height: int = 512,
        fps: float = 50.0,
        invert_display: bool = False,
    ) -> None:
        self._replay_path = Path(replay_path)
        self._width = int(width)
        self._height = int(height)
        self._fps = max(1.0, float(fps))
        # Station-owned pixel polarity (echoed by ``pixels_inverted``); replay frames are
        # RAW, so the session pushes its flag in via ``set_pixels_inverted``.
        self._invert_display = bool(invert_display)
        self._mmap: np.ndarray | None = None
        self._frame_count = 0
        self._cursor = 0
        self._raw_file: Path | None = None
        self._latest: np.ndarray | None = None
        self._latest_lock = threading.Lock()
        self._frame_notified = False
        self._on_frame: Callable[[], None] | None = None
        self._published = 0
        self._display_pool: list[np.ndarray] = []
        self._display_shape: tuple[int, int] | None = None
        self._display_write: int | None = None
        self._display_ready_idx: int | None = None
        self._display_read: int | None = None
        self._display_free: list[int] = []
        self._display_ready = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._fatal: BaseException | None = None

    @staticmethod
    def _resolve_raw_source(path: Path, default_w: int, default_h: int) -> tuple[Path, int, int]:
        w, h = default_w, default_h
        if path.is_file():
            return path, w, h
        if not path.is_dir():
            raise FileNotFoundError(f"未找到原始帧回放路径: {path}")
        manifest = path / "run_manifest.json"
        if manifest.is_file():
            try:
                meta = json.loads(manifest.read_text(encoding="utf-8"))
                w = int(meta.get("width") or w)
                h = int(meta.get("height") or h)
            except Exception:
                pass
        candidates = sorted(path.rglob("frames.raw"), key=lambda p: p.stat().st_size, reverse=True)
        if not candidates:
            candidates = sorted(path.rglob("*.raw"), key=lambda p: p.stat().st_size, reverse=True)
        if not candidates:
            raise FileNotFoundError(f"目录下未找到 .raw 原始帧文件: {path}")
        return candidates[0], w, h

    def open(self) -> dict[str, Any]:
        raw_file, w, h = self._resolve_raw_source(self._replay_path, self._width, self._height)
        frame_bytes = w * h * 2
        total_bytes = raw_file.stat().st_size
        n_frames = total_bytes // frame_bytes
        if n_frames < 1:
            raise ValueError(f"原始帧文件长度不足一帧 ({total_bytes} bytes < {frame_bytes}): {raw_file}")
        self._raw_file = raw_file
        self._width = w
        self._height = h
        self._frame_count = n_frames
        self._mmap = np.memmap(raw_file, dtype="<u2", mode="r", shape=(n_frames, h, w))
        self._stop_event.clear()
        self._stopped = False
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="ir-raw-replay-capture", daemon=True)
            self._thread.start()
        return {
            "backend": "raw_replay",
            "name": raw_file.parent.name,
            "raw_file": str(raw_file),
            "frames": n_frames,
            "shape": [h, w],
            "valid_bits": 16,
        }

    def set_frame_callback(self, callback: Callable[[], None] | None) -> None:
        with self._latest_lock:
            self._on_frame = callback
            self._frame_notified = False

    def pop_latest_frame(self) -> np.ndarray | None:
        with self._latest_lock:
            frame, self._latest = self._latest, None
            self._frame_notified = False
        return frame

    @property
    def pixels_inverted(self) -> bool:
        """Whether replay frames are pre-inverted for display (``65535 - raw``)."""
        return bool(self._invert_display)

    @pixels_inverted.setter
    def pixels_inverted(self, enabled: bool) -> None:
        self.set_pixels_inverted(enabled)

    def set_pixels_inverted(self, enabled: bool) -> bool:
        """Set the display polarity and drop any pool prepared with the old one."""
        value = bool(enabled)
        with self._latest_lock:
            self._invert_display = value
            self._display_pool = []
            self._display_shape = None
            self._display_write = None
            self._display_ready_idx = None
            self._display_read = None
            self._display_free = []
            self._display_ready = False
        return value

    def pop_latest_display_frame(self, invert: bool | None = None) -> np.ndarray | None:
        """Return the display slot (zero copy), converting polarity only when it differs."""
        wanted = self._invert_display if invert is None else bool(invert)
        if wanted != self._invert_display:
            raw = self.pop_latest_frame()
            if raw is None:
                return None
            if wanted:
                return np.subtract(np.uint16(65535), raw, dtype=np.uint16)
            return np.asarray(raw, dtype=np.uint16)
        with self._latest_lock:
            if not self._display_ready or self._display_ready_idx is None:
                return None
            if self._display_read is not None:
                self._display_free.append(self._display_read)
            self._display_read = self._display_ready_idx
            self._display_ready_idx = None
            self._display_ready = False
            self._frame_notified = False
            return self._display_pool[self._display_read]

    def acquire_batch(self, frame_count: int = 10, discard_count: int = 12, timeout_ms: int = 5000) -> np.ndarray:
        if self._mmap is None or self._frame_count < 1:
            raise RuntimeError("RAW 回放采集尚未打开")
        count = max(1, int(frame_count))
        with self._latest_lock:
            start = (self._cursor + max(0, int(discard_count))) % self._frame_count
            self._cursor = (start + count) % self._frame_count
        indices = [(start + i) % self._frame_count for i in range(count)]
        return np.array(self._mmap[indices], dtype=np.uint16, copy=True)

    def stop(self) -> dict[str, Any]:
        self._stopped = True
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(2.0)
        self._thread = None
        self._mmap = None
        return {"stopped": True, "closed": True, "frames": self._published, "error": None}

    def _reserve_display_write(self, shape: tuple[int, int]) -> np.ndarray:
        with self._latest_lock:
            if self._display_shape != shape:
                self._display_pool = [np.empty(shape, dtype=np.uint16) for _ in range(_DISPLAY_BUFFER_COUNT)]
                self._display_shape = shape
                self._display_write = 0
                self._display_ready_idx = None
                self._display_read = None
                self._display_free = list(range(1, _DISPLAY_BUFFER_COUNT))
                self._display_ready = False
            elif self._display_write is None:
                self._display_write = self._display_free.pop(0) if self._display_free else 0
            return self._display_pool[self._display_write]

    def _run(self) -> None:
        winmm = None
        if sys.platform == "win32":
            try:
                winmm = ctypes.WinDLL("winmm")
                winmm.timeBeginPeriod(1)
            except Exception:
                winmm = None
        period = 1.0 / self._fps
        next_tick = time.perf_counter()
        try:
            while not self._stop_event.is_set():
                mm = self._mmap
                if mm is None or self._frame_count < 1:
                    break
                with self._latest_lock:
                    idx = self._cursor % self._frame_count
                    self._cursor = (idx + 1) % self._frame_count
                frame = np.array(mm[idx], dtype=np.uint16, copy=True)
                write = self._reserve_display_write((self._height, self._width))
                if self._invert_display:
                    np.subtract(np.uint16(65535), frame, out=write)
                else:
                    np.copyto(write, frame)
                callback: Callable[[], None] | None = None
                with self._latest_lock:
                    self._latest = frame
                    if self._display_ready_idx is not None:
                        self._display_free.append(self._display_ready_idx)
                    self._display_ready_idx = self._display_write
                    self._display_write = None
                    self._display_ready = True
                    self._published += 1
                    if not self._frame_notified and self._on_frame is not None:
                        self._frame_notified = True
                        callback = self._on_frame
                if callback is not None:
                    try:
                        callback()
                    except Exception:
                        pass
                next_tick += period
                wait = next_tick - time.perf_counter()
                if wait > 0:
                    self._stop_event.wait(wait)
                else:
                    next_tick = time.perf_counter()
        finally:
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass


def _visa_io_error() -> tuple[type[BaseException], ...]:
    try:
        from pyvisa.errors import VisaIOError
    except Exception:  # pragma: no cover - pyvisa is an optional dependency
        return ()
    return (VisaIOError,)


class VisaDmmDriver:
    """Persistent VISA DMM session with one reconnect on transient I/O errors.

    An empty ``visa_resource`` auto-selects the first ``USB*::INSTR`` instrument; the
    resolved address is reused for reconnects so a reconnect cannot silently switch
    instruments. Readback values are whatever the instrument reports, unmodified.
    """

    def __init__(self, visa_resource: str = "", *, timeout_ms: int = 3000,
                 resource_manager: Any = None) -> None:
        if not isinstance(visa_resource, str) or "\x00" in visa_resource:
            raise ValueError("visa_resource must be a string without NUL")
        self.visa_resource = visa_resource.strip()
        self.timeout_ms = _integer(timeout_ms, "timeout_ms", minimum=1)
        self._resource_manager = resource_manager
        self._resource: Any = None
        self._address = ""
        self._lock = threading.RLock()

    @property
    def address(self) -> str:
        """The VISA address in use, empty until the first read or discovery."""
        with self._lock:
            return self._address

    def _manager(self) -> Any:
        if self._resource_manager is None:
            import pyvisa

            self._resource_manager = pyvisa.ResourceManager()
        return self._resource_manager

    def _discover(self) -> str:
        resources = [str(name) for name in self._manager().list_resources()]
        for name in resources:
            folded = name.upper()
            if folded.startswith("USB") and folded.endswith("::INSTR"):
                return name
        raise RuntimeError(f"no USB*::INSTR VISA resource found; available: {resources}")

    def _session(self) -> Any:
        if self._resource is not None:
            return self._resource
        address = self.visa_resource or self._address or self._discover()
        resource = self._manager().open_resource(address)
        resource.timeout = self.timeout_ms
        self._resource, self._address = resource, address
        return resource

    def read(self, mode: str = "dcv") -> dict[str, Any]:
        """Query one mode on the persistent session, reconnecting once if it drops."""
        if mode not in _DMM_COMMANDS:
            raise ValueError(f"unsupported DMM mode {mode!r}; expected one of {sorted(_DMM_COMMANDS)}")
        with self._lock:
            try:
                return self._query(mode)
            except _visa_io_error() as error:
                self._drop()
                try:
                    return self._query(mode)
                except _visa_io_error() as retry_error:
                    retry_error.add_note(f"VISA reconnect after: {error}")
                    raise

    def _query(self, mode: str) -> dict[str, Any]:
        resource = self._session()
        resource.write(_DMM_COMMANDS[mode])
        raw = resource.read()
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError) as error:
            raise HardwareReadbackError(f"DMM returned a non-numeric reading: {raw!r}") from error
        return {"value": value, "unit": _DMM_UNITS[mode], "mode": mode, "valid": True}

    def close(self) -> None:
        """Close the persistent session; repeated calls are no-ops."""
        with self._lock:
            self._drop()

    def _drop(self) -> None:
        resource, self._resource = self._resource, None
        if resource is None:
            return
        try:
            resource.close()
        except _visa_io_error() + (OSError,):
            pass  # an already-dead instrument session is not actionable here
