"""Supply interlocks driven by verified readbacks in the station worker."""

from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from math import isfinite
from threading import Event, RLock, Thread, current_thread
from time import monotonic as monotonic_time, sleep

from .config import PowerChannel, PowerConfig


class PowerInterlockError(RuntimeError):
    pass


def _address(channel: PowerChannel):
    return channel.device_id, channel.channel


def _matches_setting(role, reading):
    return (abs(reading["setpoint_v"] - role.voltage_v) <= role.voltage_tolerance_v
            and abs(reading["current_limit_a"] - role.current_limit_a) <= role.current_limit_tolerance_a)


def _off(role, reading):
    return (reading is not None and reading["output_enabled"] is False
            and abs(reading["measured_a"]) <= role.off_max_a)


def _healthy_on(role, reading):
    return (reading is not None and reading["output_enabled"] is True and _matches_setting(role, reading)
            and abs(reading["measured_v"] - role.voltage_v) <= role.voltage_tolerance_v
            and abs(reading["measured_a"]) <= role.max_current_a)


def healthy_readback(role, reading):
    """Use the configured supply limits, rejecting missing/nonfinite numeric fields."""
    try:
        fields = ("setpoint_v", "current_limit_a", "measured_v", "measured_a")
        return (reading is not None and all(type(reading.get(key)) in (int, float)
                and isfinite(reading[key]) for key in fields) and _healthy_on(role, reading))
    except (TypeError, ValueError, KeyError, OverflowError):
        return False


class MeasurementPowerError(PowerInterlockError):
    pass


class PowerEvidence:
    """Station-owned observations; consumers neither read devices nor renew evidence.

    A short shared lock orders observation changes and final record publication.
    Round faults survive subsequent healthy readbacks. All ages use one host clock.
    """

    def __init__(self, config, *, clock=monotonic_time, utc=None):
        self.config = config
        self.clock = clock
        self.utc = utc or (lambda: datetime.now(timezone.utc).isoformat())
        self._lock = RLock()
        self._samples = {}
        self._initialized = False
        self._reason = "Detector has not been initialized"
        self._rounds = set()

    def _snapshot(self):
        now = self.clock()
        channels = {}
        reason = None
        for name in ("detector", "cooler"):
            role = getattr(self.config, name, None)
            sample = self._samples.get(name)
            channels[name] = {"configuration": None if role is None else asdict(role),
                              "observation": deepcopy(sample)}
            if role is None or sample is None:
                reason = reason or f"Missing {name} supply evidence"
            elif sample["error"]:
                reason = reason or f"{name}: {sample['error']}"
            elif now > sample["valid_until"]:
                reason = reason or f"{name} supply evidence expired"
        if not self._initialized:
            reason = reason or self._reason
        return {"observed_at": now, "observed_utc": self.utc(), "units": {"voltage": "V", "current": "A"},
                "initialized": self._initialized, "channels": channels, "reason": reason}

    def peek(self):
        with self._lock:
            return self._snapshot()

    def _check_rounds(self):
        for token in tuple(self._rounds):
            token._check()
            token._wake.set()

    def observe(self, device_id, channel, reading, *, error=None):
        with self._lock:
            # Check the OLD deadline before replacing evidence, including timer stalls.
            self._check_rounds()
            if self.config is None:
                return
            for name in ("detector", "cooler"):
                role = getattr(self.config, name)
                if (role.device_id, role.channel) != (device_id, channel):
                    continue
                previous = self._samples.get(name, {})
                now = self.clock()
                values = None if reading is None else {
                    key: reading.get(key) for key in ("output_enabled", "setpoint_v", "current_limit_a", "measured_v", "measured_a")}
                # JSON diagnostic records must also remain writable for invalid numbers.
                if values is not None:
                    values = {key: value if isinstance(value, (str, bool, type(None))) or
                              (type(value) in (int, float) and isfinite(value)) else repr(value)
                              for key, value in values.items()}
                self._samples[name] = {
                    "sequence": previous.get("sequence", 0) + 1, "values": values,
                    "observed_at": now, "observed_utc": self.utc(),
                    "valid_until": now + self.config.sample_max_age_ms / 1000,
                    "error": error or (None if healthy_readback(role, reading) else "Supply readback outside configured limits"),
                }
            self._check_rounds()

    def set_initialized(self, initialized, reason="Detector is not ready"):
        with self._lock:
            self._check_rounds()
            self._initialized = initialized
            self._reason = reason
            self._check_rounds()

    def begin(self):
        with self._lock:
            token = _PowerRound(self)
            self._rounds.add(token)
            token._check()
            return token


class _PowerRound:
    def __init__(self, evidence):
        self.evidence = evidence
        self.stage = "pre-read"
        self.fault = None
        self.published = False
        self._done = Event()
        self._wake = Event()
        self._watcher = None

    def _check(self):
        if not self.published and self.fault is None:
            snapshot = self.evidence._snapshot()
            if snapshot["reason"]:
                self.fault = {"stage": self.stage, **snapshot}
        return self.fault

    def check(self, stage=None):
        with self.evidence._lock:
            if stage is not None:
                self.stage = stage
            if self._check() is not None:
                raise MeasurementPowerError(self.fault["reason"])

    def watch(self, on_fault):
        def supervise():
            while not self._done.is_set():
                try:
                    self.check()
                except MeasurementPowerError:
                    on_fault()
                    return
                self._wake.wait(.02)
                self._wake.clear()
        self._watcher = Thread(target=supervise, name="measurement-power-deadline", daemon=True)
        self._watcher.start()

    def report(self):
        with self.evidence._lock:
            self._check()
            return {**self.evidence._snapshot(), "fault": deepcopy(self.fault)}

    @contextmanager
    def publication(self):
        # Long writes happen before this boundary, with round rollback still armed.
        with self.evidence._lock:
            self.check("publishing")
            # This is the publication decision. Later power events govern the next
            # round; never expose completed and then relabel it because time passed.
            self.published = True
            try:
                yield
            except BaseException:
                self.published = False
                raise

    def close(self):
        self._done.set()
        self._wake.set()
        if self._watcher is not None and self._watcher is not current_thread():
            self._watcher.join()
        with self.evidence._lock:
            self.evidence._rounds.discard(self)


class PowerInterlock:
    def __init__(self, station, config: PowerConfig, *, monotonic=monotonic_time, read=None, write=None,
                 before_write=None):
        self._station = station
        self._readback = station.read if read is None else read
        self._write_output = write
        self._before_write = before_write
        self._config = config
        self._clock = monotonic
        self._max_age = config.sample_max_age_ms / 1000
        self._interval = config.sample_interval_ms / 1000
        self._delay = config.off_delay_ms / 1000
        self._detector_off_since = None
        self._detector_off_sample = None
        self._stable = deque(maxlen=config.stable_samples)
        self._cooler_accept_required = False
        self._reset_cooler("Cooler ON has not been verified")

    def _reset_cooler(self, reason="Cooler evidence lost; verify again"):
        self._cooler_armed = False
        self._cooler_sample = None
        self._cooler_off_sample = None
        self._counted_sample = None
        self._startup_samples = 0
        self._stable.clear()
        self._cooler_reason = reason

    @property
    def cooler_status(self):
        """Detached read-only view; reading status never renews device evidence."""
        last = self._cooler_sample if self._cooler_sample is not None else self._cooler_off_sample
        age = None if last is None else max(0, self._clock() - last)
        stale = age is not None and age > self._max_age
        armed = self._cooler_armed and not stale
        startup = self._startup_samples if armed else 0
        stable = len(self._stable) if armed else 0
        if stale:
            phase, reason = "stale", "Cooler sample expired; verify again"
        elif not armed:
            phase = "off" if self._cooler_off_sample is not None else "unverified"
            reason = self._cooler_reason
        elif startup < self._config.startup_samples:
            phase, reason = "startup", "Collecting startup current samples"
        elif stable < self._config.stable_samples:
            phase, reason = "stabilizing", "Collecting stable current samples"
        else:
            phase, reason = "stable", None
        return {"phase": phase, "armed": armed, "reason": reason,
                "startup_samples": startup, "startup_required_samples": self._config.startup_samples,
                "stable_samples": stable, "stable_required_samples": self._config.stable_samples,
                "startup_min_a": self._config.startup_min_a, "stable_max_a": self._config.stable_max_a,
                "stable_variation_a": self._config.stable_variation_a,
                "sample_interval_ms": self._config.sample_interval_ms,
                "sample_max_age_ms": self._config.sample_max_age_ms, "sample_age_s": age,
                "explicit_acceptance_required": self._cooler_accept_required}

    def _detector_off_fresh(self, now):
        return (self._detector_off_sample is not None
                and now - self._detector_off_sample <= self._max_age)

    def observe(self, device_id, channel, reading):
        current = (device_id, channel)
        if current == _address(self._config.detector):
            now = self._clock()
            if not _off(self._config.detector, reading):
                self._detector_off_since = self._detector_off_sample = None
            else:
                if self._detector_off_sample is None or now - self._detector_off_sample > self._max_age:
                    self._detector_off_since = now
                self._detector_off_sample = now
        elif current == _address(self._config.cooler):
            self._observe_cooler(reading)

    def _observe_cooler(self, reading):
        now = self._clock()
        if not healthy_readback(self._config.cooler, reading) or reading["measured_a"] < 0:
            self._reset_cooler()
            if _off(self._config.cooler, reading) and _matches_setting(self._config.cooler, reading):
                self._cooler_off_sample = now
                self._cooler_reason = "Cooler output is OFF"
            return
        if self._cooler_sample is not None and now - self._cooler_sample > self._max_age:
            self._reset_cooler("Cooler sample expired; verify again")
        if not self._cooler_armed:
            # Only a fresh, observed OFF -> healthy ON transition is automatic.
            # An uncertain command cannot be reclassified as a manual start by polling.
            manual_start = (not self._cooler_accept_required and self._cooler_off_sample is not None
                            and now - self._cooler_off_sample <= self._max_age
                            and self._detector_off_fresh(now))
            self._cooler_off_sample = None
            self._cooler_sample = now
            if not manual_start:
                return
            self._cooler_armed = True
        self._cooler_sample = now
        self._cooler_off_sample = None
        amps = reading["measured_a"]
        spacing_ok = self._counted_sample is None or now - self._counted_sample >= self._interval
        if self._startup_samples < self._config.startup_samples:
            if amps <= self._config.startup_min_a:
                self._startup_samples = 0
            elif spacing_ok:
                self._startup_samples += 1
                self._counted_sample = now
            return
        if amps >= self._config.stable_max_a:
            self._stable.clear()
        elif self._stable and max(*self._stable, amps) - min(*self._stable, amps) > self._config.stable_variation_a:
            self._stable.clear()
        if amps < self._config.stable_max_a and spacing_ok:
            self._stable.append(amps)
            self._counted_sample = now

    def _read(self, role):
        address = _address(role)
        try:
            reading = self._readback(*address)
        except Exception:
            self.observe(*address, None)
            raise
        self.observe(*address, reading)
        return reading

    def _write(self, role, enabled):
        address = _address(role)
        self.observe(*address, None)
        if self._before_write is not None:
            self._before_write()
        if role is self._config.cooler:
            self._cooler_accept_required = True
            self._cooler_reason = "Output write unconfirmed; explicitly accept healthy cooler ON"
        write = self._station.set_power_output if self._write_output is None else self._write_output
        reading = write(*address, enabled)
        verified = _healthy_on if enabled else _off
        deadline = self._clock() + role.output_settle_ms / 1000
        while reading["output_enabled"] is enabled and not verified(role, reading):
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            if enabled and (not _matches_setting(role, reading)
                            or not 0 <= reading["measured_v"] < role.voltage_v - role.voltage_tolerance_v
                            or abs(reading["measured_a"]) > role.max_current_a):
                break
            sleep(min(remaining, 0.2))
            if self._clock() >= deadline:
                break
            reading = self._readback(*address)
            if self._clock() > deadline:
                raise PowerInterlockError("Supply readback arrived after the output confirmation window")
        if reading["output_enabled"] is not enabled:
            raise PowerInterlockError("Supply readback disagrees with the requested output")
        if enabled and not _healthy_on(role, reading):
            raise PowerInterlockError(
                f"Supply ON readback is outside configured limits "
                f"(measured {reading['measured_v']:g} V, {reading['measured_a']:g} A; "
                f"set {reading['setpoint_v']:g} V, {reading['current_limit_a']:g} A). "
                "Output reports enabled."
            )
        if enabled and role is self._config.cooler:
            self._cooler_accept_required = False
            self._cooler_armed = True
        self.observe(*address, reading)
        if not enabled and not _off(role, reading):
            raise PowerInterlockError("Supply OFF residual current exceeds the configured limit")
        if not enabled and role is self._config.cooler:
            self._cooler_accept_required = False
        return reading

    def set_output(self, device_id, channel, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        request = (device_id, channel)
        detector, cooler = self._config.detector, self._config.cooler
        if request not in (_address(detector), _address(cooler)):
            raise PowerInterlockError("Configure a supply role for this channel before changing output")
        detector_requested = request == _address(detector)
        if detector_requested and not enabled:
            return self._write(detector, False)

        detector_current = self._read(detector)
        detector_read_at = self._clock()
        if detector_requested and not _matches_setting(detector, detector_current):
            raise PowerInterlockError("Detector supply settings do not match the DUT configuration")
        if not detector_requested and not _off(detector, detector_current):
            raise PowerInterlockError("Verified detector OFF with acceptable residual current is required")
        if not enabled:
            if self._clock() - self._detector_off_since < self._delay:
                raise PowerInterlockError("Detector OFF protection delay has not elapsed")
            return self._write(cooler, False)

        cooler_current = self._read(cooler)
        if self._clock() - detector_read_at > self._max_age:
            raise PowerInterlockError("Detector supply readback expired while reading the cooler; read both supplies again")
        if detector_requested:
            if healthy_readback(detector, detector_current) and healthy_readback(cooler, cooler_current):
                return detector_current
            if len(self._stable) < self._config.stable_samples:
                status = self.cooler_status
                raise PowerInterlockError(
                    "Cooler startup and stable current evidence is required "
                    f"(startup {status['startup_samples']}/{status['startup_required_samples']}, "
                    f"stable {status['stable_samples']}/{status['stable_required_samples']}; "
                    f"startup >{status['startup_min_a']:g} A, stable <{status['stable_max_a']:g} A, "
                    f"variation <={status['stable_variation_a']:g} A; {status['reason']})"
                )
            if detector_current["output_enabled"] is True:
                raise PowerInterlockError("Detector ON readback is outside configured limits")
            if not _off(detector, detector_current):
                raise PowerInterlockError("Detector output is neither verified OFF nor within its operating limits")
            return self._write(detector, True)

        if not _matches_setting(cooler, cooler_current):
            raise PowerInterlockError("Cooler supply settings do not match the DUT configuration")
        if healthy_readback(cooler, cooler_current) and cooler_current["measured_a"] >= 0:
            if not self._cooler_armed:
                # Explicit acceptance starts from this actual sample, never past history.
                self._reset_cooler()
                self._cooler_accept_required = False
                self._cooler_armed = True
                self.observe(*_address(cooler), cooler_current)
            return cooler_current
        if not _off(cooler, cooler_current):
            raise PowerInterlockError("Cooler output is neither verified OFF nor within its operating limits")
        return self._write(cooler, True)
