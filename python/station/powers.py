"""Role-bound power-supply wrapper with EPICS-style observation freshness and command counters."""
from dataclasses import dataclass
from datetime import datetime, timezone
import time


def expect_rating(state, expected_v=12.0, expected_a=2.0):
    if abs(state["set_voltage"] - expected_v) > 0.05 or abs(state["set_current"] - expected_a) > 0.02:
        raise RuntimeError(
            f"请先在设备上确认设定为 {expected_v:.2f} V、{expected_a:.3f} A"
            f"（当前为 {state['set_voltage']:.2f} V、{state['set_current']:.3f} A）"
        )


@dataclass
class PowerObservation:
    role: str
    device: str
    channel: int
    stale_ms: int = 5000
    last_ok_utc: str | None = None
    last_ok_mono: float | None = None
    last_reading: dict | None = None
    last_error: str | None = None
    valid_for_decision: bool = False

    def status(self, now_mono=None):
        if not self.valid_for_decision or self.last_ok_mono is None:
            return "unknown"
        now = time.monotonic() if now_mono is None else now_mono
        if (now - self.last_ok_mono) * 1000.0 > self.stale_ms:
            return "stale"
        return "ok"

    def is_fresh(self, now_mono=None):
        return self.status(now_mono) == "ok"

    def record_success(self, reading):
        self.last_reading = dict(reading)
        self.last_ok_mono = time.monotonic()
        self.last_ok_utc = datetime.now(timezone.utc).isoformat()
        self.last_error = None
        self.valid_for_decision = True

    def record_failure(self, error):
        # Preserve historical last_reading and last_ok_utc; mark current state unknown.
        self.last_error = str(error)
        self.valid_for_decision = False

    def to_dict(self):
        age_ms = None
        if self.last_ok_mono is not None:
            age_ms = round((time.monotonic() - self.last_ok_mono) * 1000.0, 2)
        return {
            "role": self.role,
            "device": self.device,
            "channel": self.channel,
            "stale_ms": self.stale_ms,
            "status": self.status(),
            "valid_for_decision": self.valid_for_decision,
            "last_ok_utc": self.last_ok_utc,
            "age_ms": age_ms,
            "last_reading": self.last_reading,
            "last_error": self.last_error,
        }


class PowerRoleBinding:
    """Bind a logical station power role (e.g. detector_power) to a physical device + channel."""

    def __init__(self, bench_fn, role_name, role_cfg, device_cfg):
        self._bench_fn = bench_fn
        self.role_name = role_name
        self.device_id = role_cfg["device"]
        self.channel = int(role_cfg["channel"])
        self.label = role_cfg.get("label") or f"{self.device_id} CH{self.channel}"
        self.expected_v = float(role_cfg.get("expected_voltage_v", 12.0))
        self.expected_a = float(role_cfg.get("expected_current_a", 2.0))
        self.device_cfg = device_cfg
        self.power_on_commands = 0
        self.power_off_commands = 0
        self.observation = PowerObservation(
            role=role_name,
            device=self.device_id,
            channel=self.channel,
            stale_ms=int(role_cfg.get("stale_ms", 5000)),
        )

    def read(self):
        try:
            state = self._bench_fn().read_power(self.device_id, self.device_cfg, self.channel)
            state["channel"] = self.channel
            state["device"] = self.device_id
            self.observation.record_success(state)
            return state
        except Exception as error:
            self.observation.record_failure(error)
            raise

    def set_output(self, enabled):
        if enabled:
            expect_rating(self.read(), self.expected_v, self.expected_a)
            self.power_on_commands += 1
        else:
            self.power_off_commands += 1
        try:
            state = self._bench_fn().set_power_output(
                self.device_id, self.device_cfg, self.channel, enabled
            )
            state["channel"] = self.channel
            state["device"] = self.device_id
            self.observation.record_success(state)
            if enabled:
                expect_rating(state, self.expected_v, self.expected_a)
            return state
        except Exception as error:
            self.observation.record_failure(error)
            raise
