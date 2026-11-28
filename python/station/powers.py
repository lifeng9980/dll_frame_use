"""Role-bound power-supply wrapper with EPICS-style observation freshness, severity, and command counters."""
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import time


VALID_SEVERITIES = ("NO_ALARM", "MINOR", "MAJOR", "INVALID")

# Single station-wide definition of "the output is really off".
DEFAULT_POWER_OFF_MAX_CURRENT_A = 0.01


def validate_power_off_limit(value, name="off_current_max_a"):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限非负数，当前为 {value!r}")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{name} 必须为有限非负数，当前为 {value!r}")
    return num


def check_power_off_reading(reading, max_current_a=DEFAULT_POWER_OFF_MAX_CURRENT_A):
    """Strict "output is off" predicate: explicit ``enabled is False`` + finite residual current.

    Returns ``(passed, reason, current_a)`` where ``reason`` is ``None`` on success, one of
    ``enabled_output`` / ``missing_or_enabled_output`` / ``invalid_current`` /
    ``residual_current_exceeded`` otherwise.  A missing measurement is never coerced to ``0.0``.
    """
    limit = validate_power_off_limit(max_current_a, "off_current_max_a")
    if not isinstance(reading, dict):
        return False, "missing_or_enabled_output", None
    enabled = reading.get("enabled")
    if enabled is not False:
        return False, ("enabled_output" if enabled is True else "missing_or_enabled_output"), None
    raw_cur = reading.get("current")
    if raw_cur is None or isinstance(raw_cur, bool) or isinstance(raw_cur, (str, bytes)):
        return False, "invalid_current", None
    try:
        value = float(raw_cur)
    except (TypeError, ValueError):
        return False, "invalid_current", None
    if not math.isfinite(value):
        return False, "invalid_current", None
    if abs(value) <= limit:
        return True, None, value
    return False, "residual_current_exceeded", value


def _finite_positive(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) <= 0:
        raise ValueError(f"{name} 必须为有限正数，当前为 {value!r}")
    return float(value)


def _finite_nonneg(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) < 0:
        raise ValueError(f"{name} 必须为有限非负数，当前为 {value!r}")
    return float(value)


def expect_rating(state, expected_v=12.0, expected_a=2.0):
    exp_v = _finite_positive(expected_v, "expected_voltage_v")
    exp_a = _finite_positive(expected_a, "expected_current_a")
    set_v = _finite_nonneg(state.get("set_voltage"), "state.set_voltage")
    set_a = _finite_nonneg(state.get("set_current"), "state.set_current")
    if abs(set_v - exp_v) > 0.05 or abs(set_a - exp_a) > 0.02:
        raise RuntimeError(
            f"请先在设备上确认设定为 {exp_v:.2f} V、{exp_a:.3f} A"
            f"（当前为 {set_v:.2f} V、{set_a:.3f} A）"
        )


@dataclass
class PowerObservation:
    role: str
    device: str | None
    channel: int
    stale_ms: int = 5000
    last_ok_utc: str | None = None
    last_ok_mono: float | None = None
    last_reading: dict | None = None
    last_error: str | None = None
    valid_for_decision: bool = False
    severity: str = "INVALID"
    alarm_status: str = "UDF"
    source: str = "direct"

    def status(self, now_mono=None):
        if not self.valid_for_decision or self.last_ok_mono is None:
            return "unknown"
        now = time.monotonic() if now_mono is None else now_mono
        if (now - self.last_ok_mono) * 1000.0 > self.stale_ms:
            return "stale"
        return "ok"

    def effective_severity(self, now_mono=None):
        st = self.status(now_mono)
        if st == "stale":
            return "INVALID", "STALE"
        if st == "unknown":
            return "INVALID", (self.alarm_status if self.alarm_status != "OK" else "UDF")
        return self.severity, self.alarm_status

    def is_fresh(self, now_mono=None):
        return self.status(now_mono) == "ok"

    def record_success(self, reading, source=None):
        self.last_reading = dict(reading)
        self.last_ok_mono = time.monotonic()
        self.last_ok_utc = datetime.now(timezone.utc).isoformat()
        self.last_error = None
        self.valid_for_decision = True
        if source is not None:
            self.source = source
        self.severity = "NO_ALARM"
        self.alarm_status = "OK"

    def record_failure(self, error):
        # Preserve historical last_reading and last_ok_utc; mark current state unknown/INVALID.
        self.last_error = str(error)
        self.valid_for_decision = False
        self.severity = "INVALID"
        self.alarm_status = "COMM"

    def record_manual(self, reading, operator):
        self.last_reading = {**dict(reading), "operator": operator}
        self.last_ok_mono = time.monotonic()
        self.last_ok_utc = datetime.now(timezone.utc).isoformat()
        self.last_error = None
        self.valid_for_decision = True
        self.source = "manual"
        self.severity = "MINOR"
        self.alarm_status = "MANUAL_OVERRIDE"

    def to_dict(self, now_mono=None):
        now = time.monotonic() if now_mono is None else now_mono
        age_ms = None
        if self.last_ok_mono is not None:
            age_ms = round((now - self.last_ok_mono) * 1000.0, 2)
        sev, alarm = self.effective_severity(now)
        return {
            "role": self.role,
            "device": self.device,
            "channel": self.channel,
            "stale_ms": self.stale_ms,
            "status": self.status(now),
            "valid_for_decision": self.valid_for_decision,
            "severity": sev,
            "alarm_status": alarm,
            "source": self.source,
            "last_ok_utc": self.last_ok_utc,
            "age_ms": age_ms,
            "last_reading": self.last_reading,
            "last_error": self.last_error,
        }

    def snapshot(self, now_mono=None):
        return copy.deepcopy(self.to_dict(now_mono))


class PowerRoleBinding:
    """Bind a logical station power role (e.g. detector_power) to a physical device + channel + mode."""

    def __init__(self, port_fn, role_name, role_cfg, device_cfg, *, mode=None, depends_on=None):
        self._port_fn = port_fn
        self.role_name = role_name
        self.mode = mode or role_cfg.get("mode", "managed")
        self.device_id = role_cfg.get("device")
        self.channel = int(role_cfg["channel"]) if role_cfg.get("channel") is not None else 0
        self.depends_on = dict(depends_on) if depends_on is not None else None
        self.label = role_cfg.get("label") or (
            f"{self.device_id} CH{self.channel}" if self.device_id else f"{role_name} (人工)"
        )
        self.expected_v = _finite_positive(role_cfg.get("expected_voltage_v", 12.0), f"{role_name}.expected_voltage_v")
        self.expected_a = _finite_positive(role_cfg.get("expected_current_a", 2.0), f"{role_name}.expected_current_a")
        self.device_cfg = device_cfg or {}
        self.power_on_commands = 0
        self.power_off_commands = 0
        stale_ms = role_cfg.get("stale_ms", 5000)
        if isinstance(stale_ms, bool) or not isinstance(stale_ms, int) or stale_ms <= 0:
            raise ValueError(f"{role_name}.stale_ms 必须为正整数，当前为 {stale_ms!r}")
        default_src = "manual" if self.mode == "manual" else (
            "attach" if self.mode == "attach" else ("hub" if self.device_cfg.get("shared") else "direct")
        )
        self.observation = PowerObservation(
            role=role_name,
            device=self.device_id,
            channel=self.channel,
            stale_ms=stale_ms,
            source=default_src,
        )

    def read(self, source=None):
        if self.device_id is None:
            raise RuntimeError(f"{self.role_name} 未绑定物理电源设备 (mode={self.mode})")
        src = source or ("attach" if self.mode == "attach" else ("hub" if self.device_cfg.get("shared") else "direct"))
        try:
            state = self._port_fn().read_power(self.device_id, self.device_cfg, self.channel)
            state["channel"] = self.channel
            state["device"] = self.device_id
            self.observation.record_success(state, source=src)
            return state
        except Exception as error:
            self.observation.record_failure(error)
            raise

    def record_manual_attestation(self, reading, operator):
        self.observation.record_manual(reading, operator)
        return dict(self.observation.last_reading)

    def set_output(self, enabled):
        if self.mode != "managed":
            raise PermissionError(f"角色 {self.role_name} 当前处于 {self.mode} 模式，禁止写入电源输出")
        if self.device_id is None:
            raise RuntimeError(f"{self.role_name} 未绑定物理电源设备")
        if enabled:
            expect_rating(self.read(), self.expected_v, self.expected_a)
            self.power_on_commands += 1
        else:
            self.power_off_commands += 1
        src = "hub" if self.device_cfg.get("shared") else "direct"
        try:
            state = self._port_fn().set_power_output(
                self.device_id, self.device_cfg, self.channel, enabled,
                depends_on=self.depends_on,
            )
            state["channel"] = self.channel
            state["device"] = self.device_id
            self.observation.record_success(state, source=src)
            if enabled:
                expect_rating(state, self.expected_v, self.expected_a)
            return state
        except Exception as error:
            self.observation.record_failure(error)
            raise
