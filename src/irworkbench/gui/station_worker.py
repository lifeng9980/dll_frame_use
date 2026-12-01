"""Qt thread boundary for synchronous instrument operations and telemetry."""

from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import math
from pathlib import Path
import threading
from types import MappingProxyType
from time import monotonic

from PySide6 import QtCore

from irworkbench.detector import Detector, DetectorProfile, DetectorStateError
from irworkbench.power import PowerEvidence, PowerInterlock, healthy_readback
from irworkbench.sdk import load_installed_sdk
from irworkbench.station import Station
from irworkbench.station_ownership import StationOwnership, uncertain_close, signed_open_failure
from irworkbench.telemetry import Telemetry, TelemetryCsv


@dataclass(frozen=True)
class StationState:
    connected: frozenset[str]
    polling: bool
    recording: bool
    recording_path: str | None = None
    detector_state: str = "closed"
    detector_acks: tuple = ()
    # These are ACKed requests, never hardware readback.
    detector_settings: Mapping = field(default_factory=lambda: MappingProxyType({}))
    detector_power_ready: bool = False
    detector_boot_remaining_ms: int | None = None
    detector_busy: bool = False
    detector_power_expires_at: float | None = None
    cooler_status: str = ""


def _cooler_status_text(status):
    phase = status["phase"]
    title = {"unverified": "未接纳/未验证", "off": "已关闭", "startup": "启动验证中",
             "stabilizing": "稳定采样中", "stable": "电流已稳定", "stale": "读回已过期"}.get(
                 phase, "状态未知")
    age = status["sample_age_s"]
    age_text = "暂无" if age is None else f"{age:.3f} s"
    text = (f"制冷机：{title}\n"
            f"启动 {status['startup_samples']}/{status['startup_required_samples']}"
            f"（>{status['startup_min_a']:g} A）；"
            f"稳定 {status['stable_samples']}/{status['stable_required_samples']}"
            f"（<{status['stable_max_a']:g} A，波动≤{status['stable_variation_a']:g} A）\n"
            f"采样间隔 ≥{status['sample_interval_ms']} ms；"
            f"读回有效期 {status['sample_max_age_ms']} ms；样本年龄 {age_text}")
    if phase == "stale":
        text += "\n请重新读取并确认两路供电。"
    if phase in ("unverified", "off", "stale") or status["explicit_acceptance_required"]:
        text += "\n确认探测器 OFF 后，选择制冷机并点“制冷机上电／接管”。"
    return text


class _CommandGuard:
    """Shared across GUI/worker threads; no lock is held during IO.

    Preview/session permits detector edits; the formal batch forbids them.
    Reservations cover the entire queue lifetime, not just running commands.
    """
    SESSION_BLOCKED = frozenset(("close", "disconnect", "stop_polling", "stop_recording"))
    PROTECTED = SESSION_BLOCKED | {"connect", "set_power_output"}

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = Counter()
        self._session = self._batch = self._protect_power = False

    @staticmethod
    def detector(operation):
        return operation.startswith("detector_")

    def _blocked(self, operation):
        return (((self._session or self._batch) and operation in self.SESSION_BLOCKED)
                or (self._batch and self.detector(operation))
                or (operation == "set_power_output" and (self._batch or self._session and self._protect_power)))

    def reserve(self, operation):
        with self._lock:
            if self._blocked(operation):
                return False
            if (self.detector(operation) and self._pending or
                    operation in self.PROTECTED and any(self.detector(op) for op in self._pending)):
                return False
            if self.detector(operation) or operation in self.PROTECTED:
                self._pending[operation] += 1
            return True

    def release(self, operation):
        with self._lock:
            if self._pending[operation] > 1:
                self._pending[operation] -= 1
            else:
                self._pending.pop(operation, None)

    def check(self, operation):
        with self._lock:
            if self._blocked(operation):
                raise RuntimeError("Capture guard rejects this station command")

    def session(self, protect_power):
        with self._lock:
            if self._pending or self._session or self._batch:
                return False
            self._session, self._protect_power = True, protect_power
            return True

    def batch(self, active):
        with self._lock:
            if active and (self._pending or self._batch):
                return False
            self._batch = active
            return True

    def unlock(self):
        with self._lock:
            if self._batch:
                return False
            self._session = self._protect_power = False
            return True


class _StationWorker(QtCore.QObject):
    updated = QtCore.Signal(object, object, float)
    completed = QtCore.Signal(str, object)
    failed = QtCore.Signal(str, str)
    closed = QtCore.Signal()

    def __init__(self, config, sdk_loader, station_factory, *, detector_factory=Detector,
                 profile_loader=DetectorProfile.from_files, guard=None, ownership=None, power_evidence=None):
        super().__init__()
        self._config = config
        self._sdk_loader = sdk_loader
        self._station_factory = station_factory
        self._guard = guard or _CommandGuard()
        self.power_evidence = power_evidence or PowerEvidence(config.power, clock=lambda: monotonic())
        self.ownership = ownership if ownership is not None else StationOwnership()
        self._instrument_leases = {}
        self._detector_lease = None
        self._sdk_loaded = False
        self._sdk = None
        self._detector_factory, self._profile_loader = detector_factory, profile_loader
        self._detector = None
        self._detector_busy = self._detector_fault = False
        self._detector_settings = {}
        self._power_observations = {}
        self._station = None
        self._power = None
        self._sources = [(device_id, channel) for device_id, device in config.devices.items()
                         for channel in (device.channels or (None,))]
        self._telemetry = Telemetry(self._sources, config.stale_ms)
        self._recorder = None
        self._recording_path = None
        self._last_recorded_at = None
        self._polling = False
        self._closing = False
        self._pending = deque()
        self._cycle_due = 0.0
        self._poll_timer = QtCore.QTimer(self)
        self._poll_timer.setSingleShot(True)
        self._poll_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._poll_timer.timeout.connect(self._poll_step)
        self._snapshot_timer = QtCore.QTimer(self)
        self._snapshot_timer.setInterval(config.poll_interval_ms)
        self._snapshot_timer.timeout.connect(self._refresh)
        self._commands = {
            "connect": self._connect,
            "disconnect": self._disconnect,
            "read": self._read,
            "set_dmm_mode": self._set_dmm_mode,
            "set_blackbody": self._set_blackbody,
            "set_power_output": self._set_power_output,
            "start_polling": self._start_polling,
            "stop_polling": self._stop_polling,
            "start_recording": self._start_recording,
            "stop_recording": self._stop_recording,
            "close": self._close,
        }

    @QtCore.Slot()
    def start(self):
        self._snapshot_timer.start()
        self._publish()

    @QtCore.Slot(str, object)
    def dispatch(self, operation, args):
        if self._closing:
            return
        try:
            self._guard.check(operation)
            if self._guard.detector(operation):
                self._detector_busy = True
                self._publish()
                result = self._detector_command(operation, *args)
            else:
                result = self._commands[operation](*args)
        except Exception as error:
            if self._detector is not None and self._detector.state == "uncertain":
                self._detector_settings.clear()
            outcome = False, str(error)
        else:
            outcome = True, result
        finally:
            self._detector_busy = False
            self._guard.release(operation)
        self._publish()
        if outcome[0]:
            self.completed.emit(operation, outcome[1])
        else:
            self.failed.emit(operation, outcome[1])

    def _connected(self):
        if self._station is None:
            return frozenset()
        return frozenset(key for key in self._config.devices if self._station.is_connected(key))

    def _publish(self):
        power_ready, remaining, expires = self._detector_power_status()
        detector_state = "closed" if self._detector is None else self._detector.state
        if self._detector_fault and detector_state != "closed":
            detector_state = "uncertain"
        self.power_evidence.set_initialized(detector_state == "ready" and power_ready,
                                            "Detector initialization or continuous supply evidence is not ready")
        state = StationState(self._connected(), self._polling, self._recorder is not None,
                             self._recording_path, detector_state,
                             () if self._detector is None else self._detector.ack_history,
                             MappingProxyType(dict(self._detector_settings)), power_ready, remaining,
                             self._detector_busy, expires,
                             _cooler_status_text(self._power.cooler_status) if self._power is not None else "")
        observed_at = monotonic()
        self.updated.emit(state, self._telemetry.snapshot(), observed_at)

    def _load_sdk(self):
        if not self._sdk_loaded:
            self._sdk = self._sdk_loader(self._config.sdk_prefix)
            self._sdk_loaded = True
        return self._sdk

    def _connect(self, device_id):
        if device_id not in self._config.devices:
            raise ValueError(f"Unknown device: {device_id}")
        if self._station is None:
            self._station = self._station_factory(self._load_sdk(), self._config)
            if self._config.power is not None:
                self._power = PowerInterlock(self._station, self._config.power, read=self._sample,
                                             write=self._write_supply, before_write=self._invalidate_detector_power)
        if self._station.is_connected(device_id):
            return
        reservation = self.ownership.reserve(f"instrument:{device_id}")
        try:
            self._station.connect(device_id)
        except BaseException as error:
            if signed_open_failure(error, self._sdk):
                reservation.failed()
            else:
                reservation.unknown(f"Instrument open was not confirmed: {error}")
            raise
        reservation.opened()
        self._instrument_leases[device_id] = reservation

    def _settle_instruments(self, error=None):
        for device_id, reservation in tuple(self._instrument_leases.items()):
            if not self._station.is_connected(device_id):
                if error is not None and uncertain_close(error, self._sdk):
                    reservation.unknown(f"Instrument release unconfirmed: {error}")
                else:
                    reservation.released()
                del self._instrument_leases[device_id]

    def _clear_device(self, device_id):
        if self._config.power is not None and device_id in {self._config.power.detector.device_id,
                                                           self._config.power.cooler.device_id}:
            self._invalidate_detector_power()
        for source, channel in self._sources:
            if source == device_id:
                self._telemetry.disconnect(device_id, channel)
                if self._power is not None:
                    self._power.observe(device_id, channel, None)

    def _disconnect(self, device_id):
        if self._detector is not None and self._detector.is_open:
            raise RuntimeError("Close the detector control handle before disconnecting station monitoring")
        if device_id not in self._connected():
            raise RuntimeError(f"Device is disconnected: {device_id}")
        error = None
        try:
            self._station.disconnect(device_id)
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._settle_instruments(error)
            self._clear_device(device_id)

    def _sample(self, device_id, channel):
        if device_id not in self._connected():
            raise RuntimeError(f"Device is disconnected: {device_id}")
        return self._device_readback(self._station.read, device_id, channel)

    def _write_supply(self, device_id, channel, enabled):
        return self._device_readback(self._station.set_power_output, device_id, channel, enabled)

    def _device_readback(self, operation, device_id, channel, *args):
        try:
            values = operation(device_id, channel, *args)
            self._telemetry.success(device_id, channel, values)
        except Exception as error:
            self._telemetry.failure(device_id, channel, str(error))
            self.power_evidence.observe(device_id, channel, None, error=str(error))
            self._observe_detector_power(device_id, channel, None)
            raise
        self.power_evidence.observe(device_id, channel, values)
        self._observe_detector_power(device_id, channel, values)
        return values

    def _read(self, device_id, channel=None):
        if (device_id, channel) not in self._sources:
            channels = self._config.devices[device_id].channels
            if channel is None and len(channels) == 1:
                channel = channels[0]
            else:
                raise ValueError(f"Select a configured channel for {device_id}")
        try:
            values = self._sample(device_id, channel)
        except Exception:
            self._observe_detector_power(device_id, channel, None)
            if self._power is not None:
                self._power.observe(device_id, channel, None)
            raise
        if self._power is not None:
            self._power.observe(device_id, channel, values)
        return values

    def _set_dmm_mode(self, device_id, mode):
        if device_id not in self._connected():
            raise RuntimeError(f"Device is disconnected: {device_id}")
        try:
            self._station.set_dmm_mode(device_id, mode)
        except Exception as error:
            self._telemetry.failure(device_id, None, str(error))
            raise
        return self._read(device_id)

    def _set_blackbody(self, device_id, target_c):
        if device_id not in self._connected():
            raise RuntimeError(f"Device is disconnected: {device_id}")
        connection = self._config.devices[device_id].connection
        minimum, maximum = connection.get("min_setpoint_c"), connection.get("max_setpoint_c")
        if minimum is None or maximum is None or not minimum <= target_c <= maximum:
            raise ValueError("Blackbody target requires an explicit configured temperature range")
        try:
            readback = self._station.set_blackbody(device_id, target_c)
        except Exception as error:
            self._telemetry.failure(device_id, None, str(error))
            raise
        self._read(device_id)
        return readback

    def _set_power_output(self, device_id, channel, enabled):
        if self._config.power is None:
            raise RuntimeError("Supply output requires configured cooler and detector roles")
        connected = self._connected()
        missing = {role.device_id for role in (self._config.power.detector, self._config.power.cooler)} - connected
        if missing:
            raise RuntimeError("请先连接制冷机和探测器两路电源，再操作输出。未连接：" + ", ".join(sorted(missing)))
        if device_id not in connected:
            raise RuntimeError(f"Device is disconnected: {device_id}")
        if enabled is False and self._detector is not None and self._detector.is_open:
            raise RuntimeError("Close the detector control handle before switching off a supply")
        return self._power.set_output(device_id, channel, enabled)

    def _invalidate_detector_power(self):
        self.power_evidence.set_initialized(False, "Detector supply evidence lost or control closed")
        self._power_observations.clear()
        self._detector_settings.clear()
        if self._detector is not None and self._detector.state == "ready":
            self._detector_fault = True

    def _expire_detector_power(self):
        if self._config.power is not None:
            max_age = self._config.power.sample_max_age_ms / 1000
            if any(monotonic() - last > max_age for _, last in self._power_observations.values()):
                self._invalidate_detector_power()

    def _observe_detector_power(self, device_id, channel, reading):
        power = self._config.power
        if power is None:
            return
        role = next((role for role in (power.detector, power.cooler)
                     if (role.device_id, role.channel) == (device_id, channel)), None)
        if role is None:
            return
        self._expire_detector_power()
        if not healthy_readback(role, reading):
            self._invalidate_detector_power()
            return
        now = monotonic()
        address = device_id, channel
        since = self._power_observations.get(address, (now, now))[0]
        self._power_observations[address] = since, now

    def _detector_power_status(self):
        self._expire_detector_power()
        cfg, power = self._config.detector, self._config.power
        if cfg is None or cfg.boot_wait_ms is None or power is None:
            return False, None, None
        addresses = [(role.device_id, role.channel) for role in (power.detector, power.cooler)]
        if not all(address in self._power_observations and address[0] in self._connected() for address in addresses):
            return False, None, None
        now = monotonic()
        since = max(self._power_observations[address][0] for address in addresses)
        expires = min(self._power_observations[address][1] for address in addresses) + power.sample_max_age_ms / 1000
        remaining = max(0, math.ceil(cfg.boot_wait_ms - (now - since) * 1000))
        return remaining == 0 and not self._detector_fault, remaining, expires

    def _check_detector_power(self, *, require_boot=True):
        cfg, power = self._config.detector, self._config.power
        if cfg is None or type(cfg.boot_wait_ms) is not int:
            raise DetectorStateError("Configure explicit detector.boot_wait_ms before opening the detector")
        if power is None:
            raise DetectorStateError("Detector writes require configured detector and cooler supply roles")
        try:
            for role in (power.detector, power.cooler):
                self._read(role.device_id, role.channel)
            ready, remaining, expires = self._detector_power_status()
            if expires is None or self._detector_fault:
                raise DetectorStateError("Fresh healthy readbacks from both connected supplies are required")
            if require_boot and not ready:
                raise DetectorStateError(f"Detector continuous power boot wait has {remaining} ms remaining")
        except Exception:
            # Retain the actual failed/partial pair even when the normal cadence is not due.
            self._record_snapshot()
            raise
        else:
            # initialize blocks this thread's timers. Save observations already made by
            # its gate; this performs no extra device IO and publishes no GUI updates.
            self._record_snapshot(when_due=True)
        return True

    def _detector_command(self, operation, *args):
        cfg = self._config.detector
        if operation == "detector_close":
            if self._detector is not None:
                error = None
                try:
                    self._detector.close()
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    self._invalidate_detector_power()
                    if not self._detector.is_open:
                        if self._detector_lease is not None:
                            if error is not None and uncertain_close(error, self._sdk):
                                self._detector_lease.unknown(f"Detector release unconfirmed: {error}")
                            else:
                                self._detector_lease.released()
                            self._detector_lease = None
                        self._detector_fault = False
            return None
        if cfg is None:
            raise DetectorStateError("No detector profile is configured")
        if operation == "detector_open":
            self._check_detector_power(require_boot=False)
            if self._detector is None:
                profile = self._profile_loader(cfg.profile, cfg.features)
                self._detector = self._detector_factory(self._load_sdk(), cfg.connection, profile,
                                                       power_ready=self._check_detector_power)
            if self._detector.is_open:
                return None
            reservation = self.ownership.reserve("detector")
            try:
                self._detector.open()
            except BaseException as error:
                if signed_open_failure(error, self._sdk):
                    reservation.failed()
                else:
                    reservation.unknown(f"Detector open was not confirmed: {error}")
                raise
            reservation.opened()
            self._detector_lease = reservation
            return None
        if self._detector is None or not self._detector.is_open:
            raise DetectorStateError("Explicitly open the detector before initializing or setting parameters")
        self._expire_detector_power()
        if self._detector_fault:
            raise DetectorStateError("Detector power evidence was lost; close, reopen and initialize explicitly")
        if operation == "detector_initialize":
            result = self._detector.initialize(cfg.steps, cfg.settings)
            keys = {"clock": ("clock_mhz",), "sample": ("sample",), "phase": ("phase_ns",),
                    "timing": ("integration_us", "frame_hz", "empty_us")}
            self._detector_settings.update({key: cfg.settings[key] for step in cfg.steps for key in keys.get(step, ())})
            return result
        if self._detector.state != "ready":
            raise DetectorStateError("Initialize the detector explicitly before setting parameters")
        if operation == "detector_set_tint":
            integration, hz, empty = args
            result = self._detector.set_tint(integration, frame_hz=hz, empty_us=empty)
            self._detector_settings.update(integration_us=integration, frame_hz=hz, empty_us=empty)
        elif operation == "detector_set_gpol":
            result = self._detector.set_gpol(*args)
            self._detector_settings["gpol_v"] = args[0]
        elif operation == "detector_set_phase":
            result = self._detector.set_phase(*args)
            self._detector_settings["phase_ns"] = args[0]
        else:
            raise ValueError(f"Unknown detector operation: {operation}")
        return result

    def _start_polling(self):
        if not self._polling:
            self._polling = True
            self._poll_timer.start(0)

    def _stop_polling(self):
        self._polling = False
        self._poll_timer.stop()
        self._pending.clear()

    @QtCore.Slot()
    def _poll_step(self):
        if not self._polling:
            return
        if not self._pending:
            self._cycle_due = monotonic() + self._config.poll_interval_ms / 1000
            connected = self._connected()
            self._pending.extend(address for address in self._sources if address[0] in connected)
        if self._pending:
            device_id, channel = self._pending.popleft()
            if device_id in self._connected():
                try:
                    self._read(device_id, channel)
                except Exception:
                    pass  # The failed source carries its own error in the next snapshot.
                self._publish()
        remaining_ms = max(0, math.ceil((self._cycle_due - monotonic()) * 1000))
        self._poll_timer.start(0 if self._pending else remaining_ms)

    def _start_recording(self, path):
        if self._recorder is not None:
            raise RuntimeError("Stop the current CSV recording before starting another")
        resolved_path = str(Path(path).expanduser().resolve())
        recorder = TelemetryCsv(resolved_path)
        try:
            recorder.write(self._telemetry.snapshot())
        except Exception:
            recorder.close()
            raise
        self._recorder = recorder
        self._recording_path = resolved_path
        self._last_recorded_at = monotonic()
        return resolved_path

    def _stop_recording(self):
        recorder, self._recorder = self._recorder, None
        self._recording_path = None
        if recorder is not None:
            try:
                recorder.write(self._telemetry.snapshot())
            finally:
                recorder.close()

    def _record_snapshot(self, *, when_due=False):
        """Persist observed telemetry, never promise a real-time sampling deadline.

        Gate checks can take longer than the cadence. Save after they finish, with
        each source's own age/attempt history; do not refresh unrelated sources.
        Recording failures retire only the recorder and cannot replace a gate result.
        """
        if self._recorder is None:
            return
        now = monotonic()
        if (when_due and self._last_recorded_at is not None
                and now - self._last_recorded_at < self._config.poll_interval_ms / 1000):
            return
        try:
            self._recorder.write(self._telemetry.snapshot())
        except Exception as error:
            recorder, self._recorder = self._recorder, None
            self._recording_path = None
            try:
                recorder.close()
            except Exception as close_error:
                self.failed.emit("recording", f"{error}. CSV close: {close_error}")
            else:
                self.failed.emit("recording", str(error))
        else:
            self._last_recorded_at = monotonic()

    @QtCore.Slot()
    def _refresh(self):
        self._record_snapshot()
        self._publish()

    def _close(self):
        if self._detector is not None:
            try:
                self._detector_command("detector_close")
            except Exception as error:
                if self._detector.is_open:
                    raise
                self.failed.emit("detector_close", str(error))
        self._stop_polling()
        self._snapshot_timer.stop()
        try:
            self._stop_recording()
        except Exception as error:
            self.failed.emit("recording", str(error))
        if self._station is not None:
            connected = self._connected()
            close_error = None
            try:
                self._station.close()
            except Exception as error:
                close_error = error
                if self._connected():
                    self._snapshot_timer.start()
                    raise
                self.failed.emit("disconnect", str(error))
            finally:
                self._settle_instruments(close_error)
                for device_id in connected:
                    self._clear_device(device_id)
        self._closing = True
        self.ownership.finish()
        self.closed.emit()


class StationController(QtCore.QObject):
    """GUI entry point. Connect commands lazily load the SDK on its owner thread."""

    updated = QtCore.Signal(object, object)
    completed = QtCore.Signal(str, object)
    failed = QtCore.Signal(str, str)
    stopped = QtCore.Signal()
    _request = QtCore.Signal(str, object)

    def __init__(self, config, parent=None, *, sdk_loader=load_installed_sdk, station_factory=Station,
                 detector_factory=Detector, profile_loader=DetectorProfile.from_files, ownership=None):
        super().__init__(parent)
        self._closing = False
        self._stopped = False
        self._guard = _CommandGuard()
        self.power_evidence = PowerEvidence(config.power, clock=lambda: monotonic())
        self.ownership = ownership if ownership is not None else StationOwnership()
        self._stale_s = config.stale_ms / 1000
        self._snapshot = None
        self._expiry_timer = QtCore.QTimer(self)
        self._expiry_timer.setSingleShot(True)
        self._expiry_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._expiry_timer.timeout.connect(self._publish_latest)
        self._thread = QtCore.QThread(self)
        self._worker = _StationWorker(config, sdk_loader, station_factory, detector_factory=detector_factory,
                                      profile_loader=profile_loader, guard=self._guard,
                                      ownership=self.ownership, power_evidence=self.power_evidence)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.start)
        self._request.connect(self._worker.dispatch, QtCore.Qt.ConnectionType.QueuedConnection)
        self._worker.updated.connect(self._receive_snapshot)
        self._worker.completed.connect(self.completed)
        self._worker.failed.connect(self._failed)
        self._worker.closed.connect(self._thread.quit, QtCore.Qt.ConnectionType.DirectConnection)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._finished)
        self._thread.start()

    def submit(self, operation, *args):
        """Return False synchronously on backpressure; accepted commands finish via signals."""
        if self._closing or self._stopped or not self._guard.reserve(operation):
            self.failed.emit(operation, "Station command rejected: closing, busy detector or capture guard")
            return False
        if operation == "close":
            self._closing = True
        self._request.emit(operation, args)
        return True

    def lock_for_capture(self, *, protect_power=False):
        """Reserve a preview/session; detector edits remain allowed outside formal batches."""
        return not self._closing and not self._stopped and self._guard.session(protect_power)

    def lock_power_for_capture(self):
        return self.lock_for_capture(protect_power=True)

    def set_capture_active(self, active):
        """Only toggle the formal batch guard; False does not release the session guard."""
        if type(active) is not bool or active and (self._closing or self._stopped):
            return False
        return self._guard.batch(active)

    def unlock_power_after_capture(self):
        return self._guard.unlock()

    def close(self):
        if self._closing or self._stopped:
            return False
        return self.submit("close")

    @QtCore.Slot(object, object, float)
    def _receive_snapshot(self, state, samples, observed_at):
        self._snapshot = state, samples, observed_at
        self._publish_latest()

    @QtCore.Slot()
    def _publish_latest(self):
        if self._snapshot is None:
            return
        state, samples, observed_at = self._snapshot
        now = monotonic()
        elapsed = now - observed_at
        expires = state.detector_power_expires_at
        if expires is not None and now > expires:
            state = replace(state, detector_power_ready=False, detector_boot_remaining_ms=None,
                            detector_settings=MappingProxyType({}),
                            detector_state="uncertain" if state.detector_state == "ready" else state.detector_state)
        aged = tuple(sample.at_age(None if sample.age_s is None else sample.age_s + elapsed, self._stale_s)
                     for sample in samples)
        fresh_ages = [sample.age_s for sample in aged if sample.status == "fresh"]
        self._expiry_timer.stop()
        delays = [(self._stale_s - max(fresh_ages)) * 1000] if fresh_ages else []
        if expires is not None and now <= expires:
            delays.append((expires - now) * 1000)
        if delays:
            self._expiry_timer.start(max(1, math.ceil(min(delays))))
        self.updated.emit(state, aged)

    @QtCore.Slot(str, str)
    def _failed(self, operation, message):
        if operation == "close":
            self._closing = False
        self.failed.emit(operation, message)

    @QtCore.Slot()
    def _finished(self):
        self._expiry_timer.stop()
        if not self._thread.wait(0):
            QtCore.QTimer.singleShot(10, self, self._finished)
            return
        self._stopped = True
        self.stopped.emit()
