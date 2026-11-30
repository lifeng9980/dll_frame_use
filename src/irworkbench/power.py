"""Supply interlocks driven by verified readbacks in the station worker."""

from collections import deque
from math import isfinite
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


class PowerInterlock:
    def __init__(self, station, config: PowerConfig, *, monotonic=monotonic_time, read=None):
        self._station = station
        self._readback = station.read if read is None else read
        self._config = config
        self._clock = monotonic
        self._max_age = config.sample_max_age_ms / 1000
        self._interval = config.sample_interval_ms / 1000
        self._delay = config.off_delay_ms / 1000
        self._detector_off_since = None
        self._detector_off_sample = None
        self._stable = deque(maxlen=config.stable_samples)
        self._reset_cooler()

    def _reset_cooler(self):
        self._cooler_armed = False
        self._cooler_sample = None
        self._counted_sample = None
        self._startup_samples = 0
        self._stable.clear()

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
        if not self._cooler_armed:
            return
        now = self._clock()
        if (not _healthy_on(self._config.cooler, reading)
                or (self._cooler_sample is not None and now - self._cooler_sample > self._max_age)):
            self._reset_cooler()
            return
        self._cooler_sample = now
        amps = reading["measured_a"]
        if not isfinite(amps) or amps < 0:
            self._reset_cooler()
            return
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
        reading = self._station.set_power_output(*address, enabled)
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
            self._cooler_armed = True
        self.observe(*address, reading)
        if not enabled and not _off(role, reading):
            raise PowerInterlockError("Supply OFF residual current exceeds the configured limit")
        return reading

    def set_output(self, device_id, channel, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        request = (device_id, channel)
        detector, cooler = self._config.detector, self._config.cooler
        if request not in (_address(detector), _address(cooler)):
            raise PowerInterlockError("Configure a supply role for this channel before changing output")
        if request == _address(detector):
            if not enabled:
                return self._write(detector, False)
            current = self._read(detector)
            if not _matches_setting(detector, current):
                raise PowerInterlockError("Detector supply settings do not match the DUT configuration")
            self._read(cooler)
            if len(self._stable) < self._config.stable_samples:
                raise PowerInterlockError("Cooler startup and stable current evidence is required")
            if _healthy_on(detector, current):
                return current
            if not _off(detector, current):
                raise PowerInterlockError("Detector output is neither verified OFF nor within its operating limits")
            return self._write(detector, True)

        if not _off(detector, self._read(detector)):
            raise PowerInterlockError("Verified detector OFF with acceptable residual current is required")
        if not enabled:
            if self._clock() - self._detector_off_since < self._delay:
                raise PowerInterlockError("Detector OFF protection delay has not elapsed")
            return self._write(cooler, False)
        current = self._read(cooler)
        if not _matches_setting(cooler, current):
            raise PowerInterlockError("Cooler supply settings do not match the DUT configuration")
        if _healthy_on(cooler, current):
            return current
        if not _off(cooler, current):
            raise PowerInterlockError("Cooler output is neither verified OFF nor within its operating limits")
        return self._write(cooler, True)
