"""Explicit, exclusive instrument configuration for the V5 application."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
import json
import math
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any


_POWER_CHANNELS = {"dp100": (1,), "udp6730": (1,), "it6332a": (1, 2, 3)}
_ENDPOINTS = {
    "udp6730": ("port", "host"),
    "it6332a": ("port", "host", "visa_resource"),
    "dmm6500": ("port", "host", "visa_resource"),
    "pcn7-lt": ("host",),
    "dcn1000": ("port",),
    "cooler-modbus": ("port", "host"),
}
_TCP_PORTS = {"udp6730": 5026, "it6332a": 5026, "dmm6500": 5025,
              "pcn7-lt": 2101, "cooler-modbus": 5020}
_DMM_MODES = ("any", "dcv", "dci", "res", "diode")


@dataclass(frozen=True)
class DeviceConfig:
    driver: str
    connection: Mapping[str, Any]
    channels: tuple[int, ...] = ()
    dmm_mode: str = "any"


@dataclass(frozen=True)
class PowerChannel:
    device_id: str
    channel: int
    voltage_v: float
    current_limit_a: float
    voltage_tolerance_v: float
    current_limit_tolerance_a: float
    max_current_a: float
    off_max_a: float
    output_settle_ms: int = 0


@dataclass(frozen=True)
class PowerConfig:
    detector: PowerChannel
    cooler: PowerChannel
    off_delay_ms: int
    sample_max_age_ms: int
    sample_interval_ms: int
    startup_min_a: float
    startup_samples: int
    stable_max_a: float
    stable_samples: int
    stable_variation_a: float


@dataclass(frozen=True)
class CaptureConfig:
    backend: str
    name: str
    valid_bits: int
    frames: int
    timeout_ms: int
    discard_frames: int


@dataclass(frozen=True)
class DetectorConfig:
    connection: Mapping[str, Any]
    profile: Path
    features: Path
    steps: tuple[str, ...]
    settings: Mapping[str, Any]
    boot_wait_ms: int | None = None


@dataclass(frozen=True)
class StationConfig:
    station_id: str
    sdk_prefix: Path
    devices: Mapping[str, DeviceConfig]
    poll_interval_ms: int = 1000
    stale_ms: int = 3000
    power: PowerConfig | None = None
    capture: CaptureConfig | None = None
    detector: DetectorConfig | None = None


def _object(value, label, allowed=()):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    if allowed and (extra := value.keys() - set(allowed)):
        raise ValueError(f"{label} has unknown fields: {', '.join(sorted(extra))}")
    return value


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate configuration field: {key}")
        result[key] = value
    return result


def _string(value, label):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or "\x00" in value:
        raise ValueError(f"{label} must be a non-empty string without surrounding whitespace")
    return value


def _integer(value, label, minimum=1, maximum=2**31 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def _number(value, label, *, allow_zero=False):
    try:
        number = float(value) if type(value) in (int, float) else math.nan
    except OverflowError:
        number = math.nan
    if not math.isfinite(number) or number < 0 or (number == 0 and not allow_zero):
        raise ValueError(f"{label} must be a finite {'non-negative' if allow_zero else 'positive'} number")
    return number


def _connection(driver, value, directory):
    connection = dict(_object(value, "connection"))
    if driver == "dp100":
        _object(connection, "dp100.connection", ("driver_path", "driver_id", "driver_config"))
        connection["driver_path"] = str((directory / _string(connection.get("driver_path"), "driver_path")).resolve())
        details = dict(_object(connection.get("driver_config"), "driver_config",
                               ("dll_path", "serial", "timeout_ms")))
        details["dll_path"] = str((directory / _string(details.get("dll_path"), "dll_path")).resolve())
        serial = _string(details.get("serial"), "DP100 serial")
        if any(not 32 <= ord(character) <= 126 for character in serial):
            raise ValueError("DP100 serial must use printable ASCII")
        _integer(details.get("timeout_ms"), "DP100 timeout_ms")
        connection["driver_config"] = details
        return connection, ("dp100", serial.casefold())

    if driver == "detector-serial":
        _object(connection, "detector.connection", ("port", "host", "tcp_port", "timeout_ms", "baud_rate", "inter_command_ms"))
    else:
        _object(connection, "connection", ("port", "host", "tcp_port", "visa_resource", "timeout_ms", "baud_rate",
                                           "data_bits", "parity", "stop_bits", "head", "expected_head_serial",
                                           "min_setpoint_c", "max_setpoint_c", "slave_address", "register_address"))
    present = connection.keys() & {"port", "host", "visa_resource"}
    supported = ("port", "host") if driver == "detector-serial" else _ENDPOINTS[driver]
    if len(present) != 1 or not present <= set(supported):
        raise ValueError(f"{driver} requires exactly one supported endpoint: {', '.join(supported)}")
    endpoint = present.pop()
    address = _string(connection[endpoint], endpoint)
    _integer(connection.get("timeout_ms"), "timeout_ms")
    if "tcp_port" in connection and endpoint != "host":
        raise ValueError("tcp_port requires a host endpoint")
    if endpoint == "host":
        default_port = 2102 if driver == "detector-serial" else _TCP_PORTS[driver]
        port = _integer(connection.get("tcp_port", default_port), "tcp_port", maximum=65535)
        identity = (endpoint, address.rstrip(".").casefold(), port)
    else:
        normalized = address.casefold().removeprefix("\\\\.\\")
        if endpoint == "visa_resource":
            serial = re.fullmatch(r"asrl([1-9][0-9]*)(?:::instr)?", normalized)
            if serial:
                normalized = f"com{serial[1]}"
            if re.fullmatch(r"com[1-9][0-9]*", normalized):
                endpoint = "port"
        identity = (endpoint, normalized)
    if driver in ("pcn7-lt", "dcn1000"):
        _string(connection.get("expected_head_serial"), "expected_head_serial")
        if driver == "pcn7-lt":
            _integer(connection.get("head"), "head", minimum=0, maximum=1)
    return connection, identity


def _devices(value, directory):
    devices = {}
    used = set()
    for device_id, options in _object(value, "devices").items():
        _string(device_id, "device ID")
        options = _object(options, device_id, ("driver", "connection", "channels", "dmm_mode"))
        driver = _string(options.get("driver"), f"{device_id}.driver")
        if driver not in _ENDPOINTS and driver != "dp100":
            raise ValueError(f"Unknown driver for {device_id}: {driver}")
        connection, identity = _connection(driver, options.get("connection"), directory)
        if identity in used:
            raise ValueError(f"{device_id} has a duplicate endpoint")
        used.add(identity)
        allowed = _POWER_CHANNELS.get(driver, ())
        channels = options.get("channels", list(allowed) if len(allowed) == 1 else [])
        if (not isinstance(channels, list) or any(type(channel) is not int or channel not in allowed for channel in channels)
                or len(set(channels)) != len(channels) or bool(channels) != bool(allowed)):
            raise ValueError(f"{device_id}.channels must identify distinct channels from {allowed}")
        dmm_mode = options.get("dmm_mode", "any")
        if dmm_mode not in _DMM_MODES or ("dmm_mode" in options and driver != "dmm6500"):
            raise ValueError(f"Invalid dmm_mode for {device_id}")
        devices[device_id] = DeviceConfig(driver, MappingProxyType(connection), tuple(channels), dmm_mode)
    if not devices:
        raise ValueError("Configure at least one device")
    return MappingProxyType(devices)


def _power_channel(value, role, devices):
    value = _object(value, role, (field.name for field in fields(PowerChannel)))
    device_id = _string(value.get("device_id"), f"{role}.device_id")
    channel = _integer(value.get("channel"), f"{role}.channel")
    if device_id not in devices or channel not in devices[device_id].channels:
        raise ValueError(f"{role} must reference a configured power channel")
    numbers = {field.name: _number(value.get(field.name), f"{role}.{field.name}",
                                   allow_zero=field.name.endswith("tolerance_v") or
                                   field.name in ("current_limit_tolerance_a", "off_max_a"))
               for field in fields(PowerChannel)[2:] if field.name != "output_settle_ms"}
    if numbers["off_max_a"] >= numbers["max_current_a"]:
        raise ValueError(f"{role}.off_max_a must be below max_current_a")
    settle = _integer(value.get("output_settle_ms", 0), f"{role}.output_settle_ms", 0, 10000)
    return PowerChannel(device_id, channel, **numbers, output_settle_ms=settle)


def _power(value, devices):
    if value is None:
        return None
    value = _object(value, "power", (field.name for field in fields(PowerConfig)))
    detector = _power_channel(value.get("detector"), "detector", devices)
    cooler = _power_channel(value.get("cooler"), "cooler", devices)
    if (detector.device_id, detector.channel) == (cooler.device_id, cooler.channel):
        raise ValueError("Cooler and detector must use different channels")
    result = PowerConfig(
        detector, cooler,
        *(_integer(value.get(name), name) for name in ("off_delay_ms", "sample_max_age_ms", "sample_interval_ms")),
        _number(value.get("startup_min_a"), "startup_min_a"),
        _integer(value.get("startup_samples"), "startup_samples"),
        _number(value.get("stable_max_a"), "stable_max_a"),
        _integer(value.get("stable_samples"), "stable_samples"),
        _number(value.get("stable_variation_a"), "stable_variation_a", allow_zero=True),
    )
    if max(result.startup_min_a, result.stable_max_a) >= cooler.max_current_a:
        raise ValueError("Cooler startup and stable thresholds must be below its max_current_a")
    if result.sample_interval_ms >= result.sample_max_age_ms:
        raise ValueError("sample_interval_ms must be shorter than sample_max_age_ms")
    return result


def _capture(value, directory):
    if value is None:
        return None
    value = _object(value, "capture", (field.name for field in fields(CaptureConfig)))
    backend = value.get("backend")
    if backend not in ("raw_replay", "fx3"):
        raise ValueError("capture.backend must be raw_replay or fx3")
    name = _string(value.get("name"), "capture.name")
    if backend == "raw_replay":
        name = str((directory / name).resolve())
    return CaptureConfig(
        backend, name, _integer(value.get("valid_bits", 0), "capture.valid_bits", 0, 16 if backend == "fx3" else 32),
        _integer(value.get("frames", 100), "capture.frames"),
        _integer(value.get("timeout_ms", 5000), "capture.timeout_ms"),
        _integer(value.get("discard_frames", 0), "capture.discard_frames", minimum=0),
    )


def _detector(value, directory, devices):
    if value is None:
        return None
    value = _object(value, "detector", (field.name for field in fields(DetectorConfig)))
    connection, identity = _connection("detector-serial", value.get("connection"), directory)
    if any(identity == _connection(device.driver, dict(device.connection), directory)[1]
           for device in devices.values()):
        raise ValueError("detector has a duplicate endpoint")
    if "baud_rate" in connection:
        _integer(connection["baud_rate"], "detector.baud_rate")
    if "inter_command_ms" in connection:
        _integer(connection["inter_command_ms"], "detector.inter_command_ms", minimum=0)
    steps = value.get("steps")
    allowed = ("voltage", "clock", "config", "timing", "sample", "phase")
    if (not isinstance(steps, list) or not steps or
            any(not isinstance(step, str) or step not in allowed for step in steps) or len(set(steps)) != len(steps)):
        raise ValueError("detector.steps must select distinct explicit initialization steps")
    settings = dict(_object(value.get("settings"), "detector.settings"))
    for key, setting in settings.items():
        _number(setting, f"detector.settings.{key}", allow_zero=True)
    boot_wait = _integer(value["boot_wait_ms"], "detector.boot_wait_ms", 0, 600000) if "boot_wait_ms" in value else None
    return DetectorConfig(
        MappingProxyType(connection),
        (directory / _string(value.get("profile"), "detector.profile")).resolve(),
        (directory / _string(value.get("features"), "detector.features")).resolve(),
        tuple(steps), MappingProxyType(settings), boot_wait,
    )


def load_station_config(path: str | Path) -> StationConfig:
    path = Path(path).resolve()
    data = _object(json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_pairs),
                   "station", ("station_id", "access", "sdk_prefix", "devices", "poll_interval_ms", "stale_ms",
                               "power", "capture", "detector"))
    if data.get("access") != "exclusive_direct":
        raise ValueError("Station access must be declared as exclusive_direct")
    devices = _devices(data.get("devices"), path.parent)
    prefix = (path.parent / _string(data.get("sdk_prefix"), "sdk_prefix")).resolve()
    return StationConfig(
        _string(data.get("station_id"), "station_id"), prefix, devices,
        _integer(data.get("poll_interval_ms", 1000), "poll_interval_ms"),
        _integer(data.get("stale_ms", 3000), "stale_ms"), _power(data.get("power"), devices),
        _capture(data.get("capture"), path.parent), _detector(data.get("detector"), path.parent, devices),
    )
