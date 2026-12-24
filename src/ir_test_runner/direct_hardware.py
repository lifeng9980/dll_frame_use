"""Direct hardware / simulation node handlers for the WS-1000 style runner (zero Qt).

This module is deliberately free of pre-flight gates: a flow runs as soon as it is
dispatched. Hardware is used when a local Workbench station profile is present and the
device drivers from :mod:`ir_test_runner.hardware_drivers` (power / detector / FX3 live
capture / VISA DMM) or the frozen ``IR_station.dll`` blackbody bridge can be loaded.
**Real mode never degrades to simulation**: a station-backed, non-simulation session
raises an explicit Chinese diagnostic when a required driver/binary is unavailable.
Only a stand-alone simulation session (``DirectHardwareSession(None)`` or
``simulation=True``) executes simulated nodes. Station paths are always resolved
relative to the station profile folder.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import copy
import ctypes
import importlib
import inspect
import json
import math
from dataclasses import replace
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from ir_test_designer.core.modules import (
    ModuleRegistry,
    ModuleSpec,
    OutputPortDef,
    ParamDef,
    create_default_registry,
)
from ir_test_runner.context import CriticalFaultError, NodeHandler, RunContext

from ir_test_runner.station_paths import (
    MAX_STATION_SEARCH_PARENTS as MAX_DISCOVERY_PARENT_LEVELS,
    discover_station_config,
)

try:  # numpy is a declared dependency; stay importable without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


STATION_FILE_NAME = "station.local.json"
SDK_DLL_NAME = "IR_station.dll"
SDK_DLL_ENV_VAR = "IR_STATION_DLL"
DRIVERS_MODULE_NAME = "ir_test_runner.hardware_drivers"
_WORKBENCH_SECTIONS = ("devices", "power", "blackbody", "detector", "capture", "dmm")
#: Station fields that hold paths relative to the ``station.local.json`` folder.
_POWER_PATH_KEYS = ("dll_path", "driver_path", "config_path", "library", "profile")
_DETECTOR_PATH_KEYS = ("profile", "features", "dll_path", "driver_path", "config_path", "library")
_CAPTURE_PATH_KEYS = (
    "dll_path",
    "driver_path",
    "profile",
    "features",
    "firmware",
    "config_path",
    "library",
    "bin_dir",
)
#: Logical power resources / roles -> ``power`` subsection name.
_POWER_ROLE_ALIASES = {
    "res_det_pwr": "detector",
    "res_detector_pwr": "detector",
    "res_detector_power": "detector",
    "detector_power": "detector",
    "detector_pwr": "detector",
    "det_pwr": "detector",
    "det_power": "detector",
    "detector": "detector",
    "res_cooler_pwr": "cooler",
    "res_cooler_power": "cooler",
    "cooler_power": "cooler",
    "cooler_pwr": "cooler",
    "tec_power": "cooler",
    "cooler": "cooler",
}
_DMM_MODE_UNITS = {
    "any": ("dcv", "V"),
    "dcv": ("dcv", "V"),
    "dci": ("dci", "A"),
    "res": ("res", "ohm"),
    "diode": ("diode", "V"),
}

# Frozen IR_station device kinds (see docs/ws1000-runner-spec.md R-02).
_SDK_DEVICE_KINDS = {
    "pcn7-lt": 2,
    "dcn1000": 3,
    "it6332a": 4,
    "dmm6500": 6,
    "udp6730": 9,
    "external-power": 10,
}
_POWER_KINDS = frozenset({"it6332a", "udp6730", "external-power", "dp100"})
_POWER_CHANNELS = {"it6332a": (1, 2, 3), "udp6730": (1,), "dp100": (1,), "external-power": (1,)}
#: Power kinds that only toggle their output; the driver rejects setpoint writes for them.
_OUTPUT_ONLY_POWER_KINDS = frozenset({"dp100", "external-power", "udp6730"})
#: Power kinds that explicitly accept a V/I setpoint. Anything else (including an
#: unreadable/missing ``device_kind``) is switched without writing setpoints.
_SETPOINT_POWER_KINDS = frozenset({"it6332a"})
_BLACKBODY_KINDS = frozenset({"pcn7-lt", "dcn1000"})
_PYTHON_BLACKBODY_KINDS = frozenset({"sr800n", "arui200", "dcn1000"})
_DMM_KINDS = frozenset({"dmm6500"})
_ERROR_BYTES = 2048
_IR_BUSY = 9

#: Default (session-scoped) detector shadow state; reset on every project switch.
_DETECTOR_STATE_DEFAULTS: dict[str, Any] = {
    "integration_us": 5000,
    "frame_hz": 50,
    "gpol_v": 3.3,
    "clock_mhz": 10,
    "phase_ns": 0,
    "sample_code": 0,
    "last_cc_cmd": "",
}


def _default_detector_state() -> dict[str, Any]:
    """Fresh detector shadow state (the ``config_fields`` dict is never shared)."""
    state = dict(_DETECTOR_STATE_DEFAULTS)
    state["config_fields"] = {}
    return state


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return default
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return default


def _as_channel(value: Any, default: int = 1) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        channel = int(value)
    except (TypeError, ValueError):
        return default
    return channel if channel >= 1 else default


def _optional_float(value: Any) -> float | None:
    """Return a finite float for an explicitly configured value, else ``None`` (never invent)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def _strict_power_channel(value: Any, label: str = "电源通道") -> int:
    """Parse a declared power channel strictly (no silent fallback to channel 1)."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label}不能为空或布尔值")
    if isinstance(value, int):
        channel = value
    elif isinstance(value, str) and value.strip().isdigit():
        channel = int(value.strip())
    else:
        raise ValueError(f"{label}必须是整数：{value!r}")
    if channel < 1:
        raise ValueError(f"{label}必须是正整数：{value!r}")
    return channel


def _power_channel_for_kind(kind: str, channel: int, label: str = "电源通道") -> int:
    allowed = _POWER_CHANNELS.get(kind)
    if allowed is None:
        raise ValueError(f"电源型号不支持或未知：{kind or '空'}")
    if channel not in allowed:
        raise ValueError(f"{label}越界：{kind} 只允许 {list(allowed)}，收到 {channel}")
    return channel


def _as_bool(value: Any, default: bool) -> bool:
    """Coerce a station/JSON flag (``bool``, ``0/1``, ``true/false`` text) to ``bool``."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().casefold()
    if not text:
        return default
    if text in ("1", "true", "yes", "on", "invert", "inverted"):
        return True
    if text in ("0", "false", "no", "off", "raw", "normal"):
        return False
    return default


def _station_pixels_inverted(station: dict[str, Any]) -> bool:
    """Station-wide pixel polarity: ``image.pixels_inverted`` then ``capture.pixels_inverted``.

    When neither is declared the TC002A convention wins: its RAW stream is inverted
    relative to the physical DN, so the canonical orientation is ``65535 - raw``.
    """
    image = _as_dict(station.get("image"))
    if "pixels_inverted" in image:
        return _as_bool(image.get("pixels_inverted"), True)
    capture = _as_dict(station.get("capture"))
    if "pixels_inverted" in capture:
        return _as_bool(capture.get("pixels_inverted"), True)
    return True


def _as_int(value: Any, default: int) -> int:
    """Coerce a node parameter (possibly ``"${var}"``-resolved text) to ``int``."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text, 0) if text.lower().startswith(("0x", "0o", "0b")) else int(float(text))
        except ValueError:
            return default
    number = _as_float(value, float(default))
    return int(number)


def _field_value_text(value: Any, label: str = "字段值") -> str:
    """Canonical text for a ``0x52`` field value (decimal / ``0x`` hex / ``0b`` bits)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    lowered = text.lower()
    base = 16 if lowered.startswith("0x") else (2 if lowered.startswith("0b") else 10)
    try:
        int(text if base == 10 else text[2:], base)
    except ValueError as exc:
        raise ValueError(f"{label}不是合法的数字/十六进制: {value!r}") from exc
    return text


def _normalize_role(value: Any) -> str:
    """Map a resource id / role label onto a ``power`` subsection name (``detector``/``cooler``)."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    alias = _POWER_ROLE_ALIASES.get(text)
    if alias:
        return alias
    # Check detector before cooler: the word "detector" itself contains "tec".
    if "det" in text:
        return "detector"
    if "cool" in text or "tec" in text:
        return "cooler"
    return text


# --------------------------------------------------------------------------- driver plumbing


def _driver_module() -> Any | None:
    """Import the optional real-hardware driver module (``None`` when it is not installed)."""
    module = sys.modules.get(DRIVERS_MODULE_NAME)
    if module is not None:
        return module
    try:
        return importlib.import_module(DRIVERS_MODULE_NAME)
    except Exception:  # pragma: no cover - depends on the installed driver package
        return None


def _driver_class(module: Any | None, name: str) -> Any | None:
    factory = getattr(module, name, None) if module is not None else None
    return factory if callable(factory) else None


def _detector_profile_class() -> Any | None:
    """Lazily resolve ``DetectorConfigProfile``; ``None`` while it is not installed."""
    module = sys.modules.get("ir_test_runner.detector_profile")
    if module is None:
        try:
            module = importlib.import_module("ir_test_runner.detector_profile")
        except Exception:  # profile model not shipped on this branch/install
            return None
    factory = getattr(module, "DetectorConfigProfile", None)
    return factory if factory is not None else None


def _field_specs_from(raw: Any) -> list[dict[str, Any]]:
    """Normalize a profile's ``0x52`` field table into plain ``{"field_id": ...}`` dicts."""
    items: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                item = {"field_id": str(key)}
                item.update({str(k): v for k, v in value.items()})
            else:
                item = {"field_id": str(key), "value": value}
            items.append(item)
        return items
    if isinstance(raw, (list, tuple, set, frozenset)):
        for entry in raw:
            if isinstance(entry, dict):
                item = {str(k): v for k, v in entry.items()}
                if not item.get("field_id"):
                    for key in ("id", "name", "key", "field"):
                        if entry.get(key):
                            item["field_id"] = str(entry[key])
                            break
                if item.get("field_id"):
                    items.append(item)
            elif isinstance(entry, str) and entry.strip():
                items.append({"field_id": entry.strip()})
            elif hasattr(entry, "__dict__"):
                item = {str(k): v for k, v in vars(entry).items()}
                if not item.get("field_id"):
                    for key in ("id", "name", "key", "field"):
                        if item.get(key):
                            item["field_id"] = str(item[key])
                            break
                if item.get("field_id"):
                    items.append(item)
        return items
    return items


def _profile_field_specs(profile: Any) -> list[dict[str, Any]]:
    """Duck-typed read of a detector profile's ``0x52`` field table."""
    if profile is None:
        return []
    for name in ("list_fields", "list_config_fields", "field_specs", "describe_fields"):
        reader = getattr(profile, name, None)
        if not callable(reader):
            continue
        try:
            specs = _field_specs_from(reader())
        except Exception:
            continue
        if specs:
            return specs
    for attribute in ("config_fields", "fields", "field_defs", "schema_fields"):
        raw = getattr(profile, attribute, None)
        if callable(raw):
            try:
                raw = raw()
            except Exception:
                continue
        specs = _field_specs_from(raw)
        if specs:
            return specs
    return []


def _profile_apply(profile: Any, values: dict[str, Any]) -> None:
    """Best-effort shadow write of resolved CC values into a loaded profile."""
    if profile is None:
        return
    for key, value in values.items():
        setter = getattr(profile, f"set_{key}", None)
        applied = False
        if callable(setter):
            for call_args, call_kwargs in (((value,), {}), ((), {key: value})):
                try:
                    setter(*call_args, **call_kwargs)
                    applied = True
                    break
                except Exception:
                    continue
        if applied:
            continue
        if hasattr(profile, key):
            try:
                setattr(profile, key, value)
                continue
            except Exception:
                pass
        try:
            profile[key] = value  # type: ignore[index]
        except Exception:
            pass


def _profile_field_values(profile: Any) -> dict[str, Any]:
    """Current ``0x52`` field values held by a loaded profile (best effort)."""
    if profile is None:
        return {}
    for attribute in ("config_fields", "field_values", "values"):
        raw = getattr(profile, attribute, None)
        if callable(raw):
            try:
                raw = raw()
            except Exception:
                continue
        if isinstance(raw, dict):
            return {str(key): value for key, value in raw.items()}
    reader = getattr(profile, "list_fields", None)
    if callable(reader):
        try:
            entries = reader()
        except Exception:
            entries = None
        if isinstance(entries, (list, tuple)):
            values: dict[str, Any] = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                field_id = str(entry.get("field_id") or entry.get("id") or "").strip()
                if not field_id:
                    continue
                for key in ("current_int", "current_bits", "value"):
                    if entry.get(key) not in (None, ""):
                        values[field_id] = entry[key]
                        break
            if values:
                return values
    for name in ("get_fields", "as_dict", "to_dict"):
        reader = getattr(profile, name, None)
        if not callable(reader):
            continue
        try:
            document = reader()
        except Exception:
            continue
        if isinstance(document, dict):
            nested = document.get("config_fields") or document.get("fields")
            if isinstance(nested, dict):
                return {str(key): value for key, value in nested.items()}
    return {}


def _profile_command(profile: Any) -> int:
    """Command byte of the profile's configuration blob (``0x52``), or ``-1``."""
    command = getattr(profile, "command", None) if profile is not None else None
    if callable(command):
        try:
            command = command()
        except Exception:
            return -1
    try:
        return int(command)
    except (TypeError, ValueError):
        return -1


def _profile_byte_length(profile: Any) -> int:
    """Expected payload length of the profile's configuration blob (``0`` when unknown)."""
    length = getattr(profile, "byte_length", None) if profile is not None else None
    if callable(length):
        try:
            length = length()
        except Exception:
            return 0
    try:
        return max(0, int(length))
    except (TypeError, ValueError):
        return 0


def _sim_set_config_field(profile: Any, field_id: str, value: str) -> None:
    """Simulation: apply and validate the field on the shadow profile (errors propagate)."""
    if profile is None:
        return
    setter = getattr(profile, "set_field", None)
    if callable(setter):
        # Unknown fields / out-of-range values must raise instead of faking an ACK.
        setter(field_id, value)
        return
    _profile_set_field(profile, field_id, value)


def _sim_set_integration_timing(
    profile: Any, integration_us: int, frame_hz: int, clock_mhz: int
) -> None:
    """Simulation: pack the timing into the shadow profile's ``0x52`` bitfields."""
    if profile is None:
        return
    setter = getattr(profile, "set_integration_timing", None)
    if callable(setter):
        # Overflow / invalid timing must raise here, exactly like the hardware path.
        setter(integration_us, frame_hz, clock_mhz=clock_mhz)
        return
    _profile_apply(profile, {"integration_us": integration_us, "frame_hz": frame_hz})


def _profile_set_field(profile: Any, field_id: str, value: str) -> bool:
    """Shadow-write one ``0x52`` field; returns ``True`` when the profile took it."""
    if profile is None:
        return False
    for name in ("set_field", "set_config_field", "set"):
        setter = getattr(profile, name, None)
        if not callable(setter):
            continue
        for call_args, call_kwargs in (
            ((field_id, value), {}),
            ((), {"field_id": field_id, "value": value}),
        ):
            try:
                setter(*call_args, **call_kwargs)
                return True
            except Exception:
                continue
    mapping = getattr(profile, "config_fields", None)
    if isinstance(mapping, dict):
        mapping[field_id] = value
        return True
    return False


def _adapt_kwargs(function: Any, candidates: dict[str, Any]) -> dict[str, Any]:
    """Keep only the candidate keywords the driver method actually accepts.

    ``DetectorDriver``'s CC methods are shared with a parallel change, so the call site
    passes the canonical parameter names plus legacy aliases and lets the signature pick:
    a driver that renames ``integration_us`` to ``integration`` still receives the value.
    """
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):  # builtins / C callables: pass everything
        return dict(candidates)
    parameters = signature.parameters
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return dict(candidates)
    accepted = {
        name
        for name, param in parameters.items()
        if param.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {key: value for key, value in candidates.items() if key in accepted}


def _hex_int(value: Any, label: str) -> int:
    """Parse ``0x52`` / ``52`` / ``82`` as one byte, rejecting anything else."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label}必须为十六进制字节")
    if isinstance(value, int):
        number = value
    else:
        text = str(value).strip().replace("_", "")
        if text.lower().startswith("0x"):
            text = text[2:]
        if not text:
            raise ValueError(f"{label}不能为空")
        try:
            number = int(text, 16)
        except ValueError as exc:
            raise ValueError(f"{label}不是合法的十六进制: {value!r}") from exc
    if not 0 <= number <= 0xFF:
        raise ValueError(f"{label}超出单字节范围 (0x00-0xFF): {value!r}")
    return number


def _hex_bytes(value: Any, label: str) -> bytes:
    """Parse an even-length hex byte string (``"00FF"`` / ``"0x00 0xFF"`` / ``""``)."""
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    text = str(value).strip().replace("_", "").replace("0x", "").replace("0X", "")
    text = "".join(text.split()).replace(",", "")
    if not text:
        return b""
    if len(text) % 2:
        raise ValueError(f"{label}必须是偶数字节: {value!r}")
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise ValueError(f"{label}不是合法的十六进制: {value!r}") from exc


def _writes_from_detail(detail: dict[str, Any], fallback: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a driver reply into an auditable list of written fields."""
    raw = detail.get("writes")
    if isinstance(raw, (list, tuple)):
        writes: list[dict[str, Any]] = []
        for entry in raw:
            if isinstance(entry, dict):
                writes.append({str(k): v for k, v in entry.items()})
            else:
                writes.append({"value": entry})
        return writes
    if isinstance(raw, int) and raw >= 0:
        # A driver reporting a write *count* still gets the resolved plan as evidence.
        return [{"field": name, "value": value} for name, value in fallback.items()]
    return [{"field": name, "value": value} for name, value in fallback.items()]


def _resolve_path_string(value: Any, base: Path | None) -> str:
    """Resolve a station-relative path against the station folder; keep unknown text as-is."""
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return ""
    path = Path(text)
    if path.is_absolute():
        return str(path)
    if base is not None:
        candidate = base / path
        try:
            if candidate.exists():
                return str(candidate.resolve())
        except OSError:
            pass
    try:
        if path.exists():
            return str(path.resolve())
    except OSError:
        pass
    return text


def _resolved_section(
    section: dict[str, Any], base: Path | None, keys: tuple[str, ...]
) -> dict[str, Any]:
    """Copy ``section`` with the given path-valued fields resolved against ``base``."""
    resolved = dict(section)
    for key in keys:
        text = _resolve_path_string(resolved.get(key), base)
        if text:
            resolved[key] = text
    return resolved


def _resolved_power_device(device: dict[str, Any], base: Path | None) -> dict[str, Any]:
    """Resolve power device paths, including nested ``connection.driver_config``."""
    resolved = _resolved_section(device, base, _POWER_PATH_KEYS)
    connection = _as_dict(resolved.get("connection"))
    if connection:
        connection = _resolved_section(
            connection, base, ("driver_path", "dll_path", "config_path", "path")
        )
        details = _as_dict(connection.get("driver_config"))
        if details:
            connection["driver_config"] = _resolved_section(
                details, base, ("dll_path", "config_path", "path")
            )
        resolved["connection"] = connection
    return resolved


def _reading_dict(result: Any) -> dict[str, Any]:
    """Best-effort mapping view of a driver reply (dict / dataclass / plain object)."""
    if isinstance(result, dict):
        return dict(result)
    data = getattr(result, "__dict__", None)
    if isinstance(data, dict):
        return {key: value for key, value in data.items() if not key.startswith("_")}
    return {}


def _reading_value(result: Any, names: tuple[str, ...], default: Any) -> Any:
    if result is None:
        return default
    if isinstance(result, dict):
        for name in names:
            if result.get(name) is not None:
                return result[name]
    for name in names:
        value = getattr(result, name, None)
        if value is not None:
            return value
    return default


def _power_outputs(
    result: Any,
    *,
    enabled: bool,
    voltage: float,
    limit: float,
    channel: int,
    fallback_current: float,
) -> dict[str, Any]:
    """Normalise a ``PowerDriver`` reply (dict / dataclass / tuple / ``None``) into node outputs."""
    measured_v: Any = None
    measured_a: Any = None
    reported: Any = None
    if isinstance(result, (tuple, list)):
        if len(result) >= 2:
            measured_v, measured_a = result[0], result[1]
        if len(result) >= 3:
            reported = result[2]
    if measured_v is None:
        measured_v = _reading_value(result, ("voltage_v", "measured_v", "voltage", "v"), None)
    if measured_a is None:
        measured_a = _reading_value(result, ("current_a", "measured_a", "current", "i"), None)
    if reported is None:
        reported = _reading_value(result, ("output_enabled", "enabled", "output", "on"), None)
    detail = _reading_dict(result)
    default_v = voltage if enabled and voltage is not None else (0.0 if enabled else 0.0)
    v_val = _as_float(measured_v, default_v)
    a_val = _as_float(measured_a, fallback_current)
    v_power = v_val if isinstance(v_val, (int, float)) and not isinstance(v_val, bool) else 0.0
    a_power = a_val if isinstance(a_val, (int, float)) and not isinstance(a_val, bool) else 0.0
    setpoint_default = voltage
    limit_default = limit
    outputs: dict[str, Any] = {
        "output_enabled": bool(reported) if reported is not None else enabled,
        "voltage_v": v_val,
        "current_a": a_val,
        "power_w": round(float(v_power) * float(a_power), 4),
        "setpoint_v": (
            _optional_float(detail.get("setpoint_v", detail.get("setpoint")))
            if detail.get("setpoint_v", detail.get("setpoint")) is not None
            else setpoint_default
        ),
        "current_limit_a": (
            _optional_float(detail.get("current_limit_a", detail.get("current_limit")))
            if detail.get("current_limit_a", detail.get("current_limit")) is not None
            else limit_default
        ),
        "channel": channel,
    }
    for key, value in detail.items():
        if isinstance(key, str) and key not in outputs:
            outputs[key] = value
    return outputs


def _dmm_outputs(result: Any, mode: str, resource: str) -> dict[str, Any]:
    """Normalise a ``VisaDmmDriver.read`` reply into ``dmm.read`` node outputs."""
    normalized, unit = _DMM_MODE_UNITS.get(mode, _DMM_MODE_UNITS["dcv"])
    detail = _reading_dict(result)
    value: Any = None
    unit_override = ""
    if isinstance(result, (int, float)) and not isinstance(result, bool):
        value = result
    elif isinstance(result, str):
        value = result
    elif isinstance(result, (tuple, list)) and result:
        value = result[0]
        if len(result) > 1 and isinstance(result[1], str):
            unit_override = result[1]
    if value is None:
        value = _reading_value(result, ("value", "reading", "measurement", normalized), None)
    number = _as_float(value, 0.0)
    outputs: dict[str, Any] = {
        "value": number,
        "mode": str(detail.get("mode") or normalized),
        "unit": str(detail.get("unit") or unit_override or unit),
        "valid": bool(_reading_value(result, ("valid", "ok"), True)),
        "resource": resource,
    }
    if outputs["unit"] == "V":
        outputs["voltage_v"] = number
    elif outputs["unit"] == "A":
        outputs["current_a"] = number
    else:
        outputs["resistance_ohm"] = number
    for key, extra in detail.items():
        if isinstance(key, str) and key not in outputs:
            outputs[key] = extra
    return outputs


def _frames_ndarray(value: Any) -> Any | None:
    """Coerce an FX3 reply (ndarray / frame list / dict) into a ``(N, H, W)`` array."""
    if np is None:
        return None
    if isinstance(value, dict):
        value = value.get("frames", value.get("data", value.get("array")))
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and value and not isinstance(value[0], (int, float, bool)):
        try:
            value = np.stack([np.asarray(frame) for frame in value])
        except Exception:
            value = np.asarray(value)
    array = np.asarray(value)
    if array.ndim == 2:
        array = array[None, ...]
    return array if array.size else None


def _batch_frames(batch: Any) -> Any:
    """Read the frame array out of a stored batch (ndarray or ``{"frames": ...}``)."""
    if isinstance(batch, dict):
        return batch.get("frames", batch.get("data", batch))
    frames = getattr(batch, "frames", None)
    return frames if frames is not None else batch


def _release_driver(driver: Any) -> None:
    """Stop/close a driver, preferring ``stop`` (FX3 streaming) and ignoring release errors."""
    if driver is None:
        return
    stop = getattr(driver, "stop", None)
    if callable(stop):
        try:
            stop()
        except Exception:
            pass
        return
    close = getattr(driver, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


# --------------------------------------------------------------------------- station discovery


#: Dialog override key -> the station value it edits (documented for the runner dialog).
STATION_OVERRIDE_KEYS: tuple[str, ...] = (
    "detector_port",
    "detector_profile",
    "cooler_power_port",
    "detector_power_port",
    "power_devices",
    "power_roles",
    "manual_power_confirmed",
    "dmm_resource",
    "dmm_model",
    "dmm_transport",
    "dmm_baud_rate",
    "blackbody_baud_rate",
    "blackbody_transport",
    "fx3_device",
    "blackbody_driver",
    "blackbody_host",
    "blackbody_port",
)


def is_valid_station_document(document: Any) -> bool:
    """Return True when a JSON document looks like a Workbench station profile."""
    if not isinstance(document, dict):
        return False
    return any(isinstance(document.get(key), dict) and document.get(key) for key in _WORKBENCH_SECTIONS)


def is_valid_station_file(path: Path | str) -> bool:
    """Return True when ``path`` is a readable, structurally valid station JSON file."""
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        return is_valid_station_document(json.loads(raw))
    except (OSError, ValueError, TypeError):
        return False


def load_station_document(path: Path | str) -> dict[str, Any]:
    """Read and validate a Workbench station profile, raising a Chinese diagnostic on failure."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError(f"无法读取工位配置 {target}: {exc}") from exc
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"工位配置 {target.name} 不是有效 JSON: {exc}") from exc
    if not is_valid_station_document(document):
        raise ValueError(f"工位配置 {target.name} 缺少 devices / power / detector / capture 等字段")
    return document


def discover_local_station(
    start: Path | str | None = None,
    *,
    max_parents: int = MAX_DISCOVERY_PARENT_LEVELS,
) -> Path | None:
    """Use the same local profile priority as Designer."""
    candidate = discover_station_config(start, max_parents=max_parents)
    return candidate if candidate and is_valid_station_file(candidate) else None


def _override_text(value: Any) -> str:
    """Trimmed text of one dialog/station value (``None`` becomes ``""`` = *clear*)."""
    return "" if value is None else str(value).strip()


def _set_or_drop(mapping: dict[str, Any], key: str, value: str) -> None:
    """Write ``value``, or drop ``key`` when the operator cleared the field."""
    if value:
        mapping[key] = value
    else:
        mapping.pop(key, None)


def _section_of(document: dict[str, Any], name: str) -> dict[str, Any]:
    """Mutable copy of one station section, published back into ``document``."""
    section = dict(_as_dict(document.get(name)))
    document[name] = section
    return section


def _sync_detector_device_location(document: dict[str, Any]) -> None:
    """Mirror ``detector.location`` into the matching ``devices`` entry (same port)."""
    detector = _as_dict(document.get("detector"))
    location = _override_text(detector.get("location"))
    device_id = _override_text(detector.get("device_id") or detector.get("device"))
    devices = _as_dict(document.get("devices"))
    if not devices and not device_id:
        return
    updated: dict[str, Any] = {}
    for key, value in devices.items():
        if not isinstance(value, dict):
            updated[key] = value
            continue
        item = dict(value)
        role = _override_text(item.get("role")).lower()
        kind = _override_text(item.get("kind") or item.get("device")).lower()
        if key == device_id or role == "detector" or (kind == "detector" and not role):
            if location:
                item["location"] = location
            else:
                item.pop("location", None)
        updated[key] = item
    document["devices"] = updated


def _sync_power_role_port(document: dict[str, Any], role: str, port: str) -> None:
    """Point one power rail at ``port`` (``connection.port`` + its ``devices`` bundle).

    A DP100-style rail that already declares ``connection.driver_config.serial`` is
    serial-addressed: the same text updates that key too, so entering the instrument serial
    number works exactly like entering a COM port. No voltage/current key is ever written.
    """
    power = _as_dict(document.get("power"))
    role_cfg = _as_dict(power.get(role))
    if not role_cfg and not port:
        # Never invent an empty rail section for a station that has neither.
        return
    power = _section_of(document, "power")
    role_cfg = dict(_as_dict(power.get(role)))
    power[role] = role_cfg
    connection = dict(_as_dict(role_cfg.get("connection")))
    _set_or_drop(connection, "port", port)
    driver_config = _as_dict(connection.get("driver_config"))
    if "serial" in driver_config:
        serial_config = dict(driver_config)
        _set_or_drop(serial_config, "serial", port)
        connection["driver_config"] = serial_config
    if connection:
        role_cfg["connection"] = connection
    else:
        role_cfg.pop("connection", None)

    device_id = _override_text(role_cfg.get("device_id") or role_cfg.get("device"))
    devices = _as_dict(document.get("devices"))
    if not devices or not device_id:
        return
    updated = dict(devices)
    bundle = updated.get(device_id)
    if isinstance(bundle, dict):
        item = dict(bundle)
        item_connection = dict(_as_dict(item.get("connection")))
        _set_or_drop(item_connection, "port", port)
        item_driver_config = _as_dict(item_connection.get("driver_config"))
        if "serial" in item_driver_config:
            serial_config = dict(item_driver_config)
            _set_or_drop(serial_config, "serial", port)
            item_connection["driver_config"] = serial_config
        if item_connection:
            item["connection"] = item_connection
        else:
            item.pop("connection", None)
        updated[device_id] = item
        document["devices"] = updated


def merge_station_overrides(
    station: Mapping[str, Any] | None, overrides: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Merge station-dialog overrides into a station document (pure, zero Qt).

    Accepted keys are :data:`STATION_OVERRIDE_KEYS`; an empty string clears the value, an
    absent key leaves it untouched. **No power setpoint is ever written** (only routing:
    ``connection.port`` / ``driver_config.serial``), and the manual-supply acknowledgement is
    stored as a top-level ``manual_power_confirmed`` flag so the CC interlock can audit it.
    """
    document = copy.deepcopy(dict(station or {}))
    data = dict(overrides or {})

    if "detector_port" in data:
        detector = _section_of(document, "detector")
        if "location" in detector or not isinstance(detector.get("connection"), dict):
            _set_or_drop(detector, "location", _override_text(data.get("detector_port")))
        if isinstance(detector.get("connection"), dict):
            _set_or_drop(detector["connection"], "port", _override_text(data.get("detector_port")))
        _sync_detector_device_location(document)
    if "detector_profile" in data:
        detector = _section_of(document, "detector")
        _set_or_drop(detector, "profile", _override_text(data.get("detector_profile")))

    if "cooler_power_port" in data:
        _sync_power_role_port(document, "cooler", _override_text(data.get("cooler_power_port")))
    if "detector_power_port" in data:
        _sync_power_role_port(document, "detector", _override_text(data.get("detector_power_port")))

    if "power_devices" in data or "power_roles" in data:
        station_devices, station_roles = _station_power_snapshot(document)
        devices = data.get("power_devices", station_devices)
        roles = data.get("power_roles", station_roles)
        devices = _validate_power_devices(devices)
        roles = _validate_power_roles(roles, devices)
        preserved_devices = {
            key: value
            for key, value in _as_dict(document.get("devices")).items()
            if str(_as_dict(value).get("kind") or _as_dict(value).get("driver") or "").strip().lower()
            not in _POWER_KINDS
        }
        # A dialog round-trip must not remap an energized station merely because
        # its file spells the same model "driver" instead of "kind".
        for key, config in devices.items():
            original = _as_dict(_as_dict(document.get("devices")).get(key))
            if "driver" in original and "kind" not in original:
                normalized = dict(original)
                normalized["kind"] = normalized.pop("driver")
                if normalized == config:
                    devices[key] = original
        document["devices"] = {**preserved_devices, **devices}
        power = _section_of(document, "power")
        for role in ("detector", "cooler"):
            old = dict(_as_dict(power.get(role)))
            binding = roles.get(role) or {}
            device_id = str(binding.get("device_id") or "")
            if not device_id:
                power.pop(role, None)
                continue
            old.update(roles[role])
            for key in ("kind", "driver", "device", "connection", "device_cfg"):
                old.pop(key, None)
            power[role] = old
        detector = _section_of(document, "detector")
        detector_power = dict(_as_dict(detector.get("power")))
        detector_binding = roles.get("detector")
        if detector_binding:
            detector_power.update(detector_binding)
            for key in ("kind", "driver", "device", "connection", "device_cfg"):
                detector_power.pop(key, None)
            if "power" in detector or detector_binding != station_roles.get("detector"):
                detector["power"] = detector_power
        else:
            detector.pop("power", None)
        _validate_detector_power_binding(document)

    if "manual_power_confirmed" in data:
        # Explicit, auditable acknowledgement: only ``True`` relaxes the CC interlock.
        document["manual_power_confirmed"] = bool(data.get("manual_power_confirmed"))

    if data.get("dmm_model") == "none":
        document["dmm"] = {"enabled": False}
    elif "dmm_resource" in data:
        dmm_resource = _override_text(data.get("dmm_resource"))
        if data.get("dmm_model") and not dmm_resource:
            raise ValueError("请选择万用表地址，或将万用表设为未接入")
        if dmm_resource or _as_dict(document.get("dmm")):
            dmm = _section_of(document, "dmm")
            if "dmm_model" in data:
                model = data["dmm_model"]
                if model not in ("dmm6500", "scpi"):
                    raise ValueError("不支持的万用表类型")
                if model == "scpi" and data.get("dmm_transport") != "visa":
                    raise ValueError("通用 SCPI 万用表仅支持 VISA")
                dmm.pop("enabled", None)
                dmm.pop("driver", None)
                dmm["kind"] = model
            if data.get("dmm_transport") == "serial":
                if not dmm_resource:
                    raise ValueError("DMM6500 串口未选择")
                dmm["transport"] = "serial"
                dmm["connection"] = {"port": dmm_resource, "baud_rate": int(data.get("dmm_baud_rate", 115200))}
                for key in ("visa_resource", "address", "resource"):
                    dmm.pop(key, None)
            else:
                if "dmm_transport" in data:
                    dmm.pop("connection", None)
                    dmm.pop("transport", None)
                _set_or_drop(dmm, "visa_resource", dmm_resource)

    if "fx3_device" in data:
        fx3_device = _override_text(data.get("fx3_device"))
        if fx3_device or _as_dict(document.get("capture")):
            capture = _section_of(document, "capture")
            if "name" in capture or (fx3_device and not fx3_device.isdecimal()):
                _set_or_drop(capture, "name", fx3_device)
                capture.pop("device", None)
            else:
                _set_or_drop(capture, "device", fx3_device)

    if data.get("blackbody_driver") == "":
        document["blackbody"] = {"enabled": False}
    elif "blackbody_driver" in data or "blackbody_host" in data or "blackbody_port" in data:
        driver_text = _override_text(data.get("blackbody_driver")).lower()
        host_text = _override_text(data.get("blackbody_host"))
        port_text = _override_text(data.get("blackbody_port"))
        if driver_text or host_text or port_text or _as_dict(document.get("blackbody")):
            blackbody = _section_of(document, "blackbody")
            blackbody.pop("enabled", None)
            previous = str(blackbody.get("driver") or blackbody.get("kind") or "").lower()
            kind = driver_text if "blackbody_driver" in data else previous
            if "blackbody_driver" in data:
                _set_or_drop(blackbody, "driver", driver_text)
                if driver_text and "kind" in blackbody:
                    blackbody["kind"] = driver_text
            connection = dict(_as_dict(blackbody.get("connection"))) if kind == previous else {}
            if kind == "sr800n" and data.get("blackbody_transport") == "udp":
                if not host_text or not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
                    raise ValueError("SR800N 请填写 UDP 主机与有效端口")
                for key in ("port", "baud_rate", "baudrate", "tcp_port"):
                    connection.pop(key, None)
                connection.update(host=host_text, udp_port=int(port_text))
            elif kind == "sr800n":
                if not host_text:
                    raise ValueError("SR800N 请选择串口")
                connection.pop("host", None)
                connection.pop("udp_port", None)
                connection.pop("tcp_port", None)
                _set_or_drop(connection, "port", host_text)
                connection["baud_rate"] = int(data.get("blackbody_baud_rate", connection.get("baud_rate", 115200)))
            else:
                if kind in {"pcn7-lt", "dcn1000", "arui200"} and "blackbody_driver" in data and not host_text:
                    raise ValueError("请填写黑体 TCP 主机或取消选择黑体")
                if "blackbody_host" in data:
                    _set_or_drop(connection, "host", host_text)
                if "blackbody_port" in data:
                    connection.pop("tcp_port", None)
                    connection.pop("port", None)
                    if port_text:
                        if not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
                            raise ValueError("黑体 TCP 端口无效")
                        connection["tcp_port" if kind == "pcn7-lt" else "port"] = int(port_text)
            if connection:
                blackbody["connection"] = connection
            else:
                blackbody.pop("connection", None)
    if any(k in data for k in ("dmm_transport", "blackbody_driver", "power_devices", "detector_port")):
        _check_station_ports(document)
    return document


def _check_station_ports(document: Mapping[str, Any]) -> None:
    ports = {}
    for key, section in {**_as_dict(document.get("devices")), **{
            k: document.get(k) for k in ("detector", "blackbody", "dmm")}}.items():
        section = _as_dict(section)
        if key not in {"detector", "blackbody", "dmm"} and (section.get("driver") or section.get("kind")) not in {"it6332a", "udp6730"}:
            continue
        conn = _as_dict(section.get("connection"))
        port = conn.get("port") or (section.get("location") if key == "detector" else "")
        if conn.get("host") or not isinstance(port, str) or not port.strip():
            continue
        name = port.strip().casefold()
        if name in ports:
            raise ValueError(f"{key} 与 {ports[name]} 不能共用串口 {port}")
        ports[name] = key


def _validate_detector_power_binding(document: Mapping[str, Any]) -> None:
    """Reject a dangling detector interlock binding; legacy inline config is kept."""
    detector_power = _as_dict(_as_dict(document.get("detector")).get("power"))
    if not detector_power:
        return
    device_id = str(detector_power.get("device_id") or "").strip()
    devices = _as_dict(document.get("devices"))
    inline_kind = next(
        (
            str(detector_power.get(key) or "").strip().lower()
            for key in ("kind", "driver", "device")
            if str(detector_power.get(key) or "").strip().lower() in _POWER_KINDS
        ),
        "",
    )
    if device_id and device_id not in devices:
        if not inline_kind:
            raise ValueError(f"detector.power 引用了不存在的电源设备：{device_id}")
        bundle: dict[str, Any] = {}
    else:
        bundle = _as_dict(devices.get(device_id)) if device_id else {}
    kind = inline_kind or next(
        (
            str(bundle.get(key) or "").strip().lower()
            for key in ("kind", "driver")
            if str(bundle.get(key) or "").strip().lower() in _POWER_KINDS
        ),
        "",
    )
    if kind not in _POWER_KINDS:
        raise ValueError(f"detector.power 电源型号不支持或未知：{kind or '空'}")
    raw_channel = detector_power.get("channel", 1)
    channel = _strict_power_channel(raw_channel, "detector.power 通道")
    _power_channel_for_kind(kind, channel, "detector.power 通道")
    for key in ("detector",):
        power_binding = _as_dict(_as_dict(document.get("power")).get(key))
        if not power_binding:
            continue
        binding_device = str(power_binding.get("device_id") or "").strip()
        if binding_device and device_id and binding_device != device_id:
            raise ValueError(
                f"detector.power 设备 {device_id} 与 power.detector 设备 {binding_device} 冲突"
            )
        if power_binding.get("channel") is not None:
            other = _strict_power_channel(power_binding.get("channel"), "power.detector 通道")
            if other != channel:
                raise ValueError(
                    f"detector.power 通道 {channel} 与 power.detector 通道 {other} 冲突"
                )


def _station_power_snapshot(
    station: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return editable power devices and role bindings, promoting legacy inline roles."""
    devices = _as_dict(station.get("devices"))
    power = _as_dict(station.get("power"))
    result_devices: dict[str, dict[str, Any]] = {}
    result_roles: dict[str, dict[str, Any]] = {}
    for device_id, item in devices.items():
        config = _as_dict(item)
        candidates = [config.get(key) for key in ("kind", "driver", "device")]
        kind = next(
            (
                str(candidate).strip().lower()
                for candidate in candidates
                if str(candidate or "").strip().lower() in _POWER_KINDS
            ),
            "",
        )
        if kind in _POWER_KINDS:
            result_devices[str(device_id)] = copy.deepcopy(config)
    for role in ("detector", "cooler"):
        role_config = _as_dict(power.get(role))
        if role == "detector" and not role_config:
            role_config = _as_dict(_as_dict(station.get("detector")).get("power"))
        role_candidates = [role_config.get(key) for key in ("kind", "driver", "device")]
        kind = next(
            (
                str(candidate).strip().lower()
                for candidate in role_candidates
                if str(candidate or "").strip().lower() in _POWER_KINDS
            ),
            "",
        )
        device_id = str(role_config.get("device_id") or "").strip()
        if device_id and device_id not in result_devices:
            result_devices[device_id] = copy.deepcopy(_as_dict(devices.get(device_id)))
        existing_config = _as_dict(result_devices.get(device_id)) if device_id else {}
        existing_kind = next(
            (
                str(existing_config.get(key)).strip().lower()
                for key in ("kind", "driver", "device")
                if str(existing_config.get(key) or "").strip().lower() in _POWER_KINDS
            ),
            "",
        )
        if kind in _POWER_KINDS and (not device_id or not existing_kind):
            if not device_id:
                base_id = f"legacy_{role}"
                device_id = base_id
                suffix = 2
                while device_id in result_devices or device_id in devices:
                    device_id = f"{base_id}_{suffix}"
                    suffix += 1
            legacy_config = {
                key: copy.deepcopy(value)
                for key, value in role_config.items()
                if key not in {"device_id", "channel", "role"}
            }
            result_devices[device_id] = {**existing_config, **legacy_config}
            result_devices[device_id].setdefault("kind", kind)
        channel = _as_channel(role_config.get("channel"))
        if device_id and device_id in result_devices:
            result_roles[role] = {"device_id": device_id, "channel": channel}
    return result_devices, result_roles


def _power_link(kind: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Station-supported transports, normalized for IR_OpenDevice."""
    conn = dict(raw)
    if kind == "it6332a" and any(key in conn for key in ("visa_resource", "visa", "address", "resource")):
        if "port" in conn or "baud_rate" in conn:
            raise ValueError("串口和 VISA 不能同时配置")
        visa = next((conn.pop(k) for k in ("visa_resource", "visa", "address", "resource") if k in conn), "")
        if not isinstance(visa, str) or not visa.strip():
            raise ValueError("请填写 VISA 地址")
        conn["visa_resource"] = visa.strip()
        allowed = {"visa_resource", "timeout_ms"}
    else:
        port = conn.get("port")
        if not isinstance(port, str) or not port.strip() or port.strip().isdigit():
            raise ValueError("请填写电源串口" if kind == "udp6730" else "请选择串口或填写 VISA 地址")
        conn["port"] = port.strip()
        baud = conn.get("baud_rate", 9600 if kind == "udp6730" else 115200)
        if type(baud) is not int or not 1200 <= baud <= 921600:
            raise ValueError("波特率必须为 1200–921600")
        allowed = {"port", "baud_rate", "data_bits", "parity", "stop_bits", "timeout_ms"}
    if set(conn) - allowed:
        raise ValueError("连接参数不匹配：" + ", ".join(sorted(set(conn) - allowed)))
    return conn


def _validate_power_devices(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, Mapping):
        raise ValueError("电源设备必须是设备 ID 到设备配置的映射")
    devices: dict[str, dict[str, Any]] = {}
    seen_connections: dict[str, str] = {}
    for raw_id, raw_config in value.items():
        device_id = str(raw_id).strip()
        if not device_id or device_id in devices:
            raise ValueError("电源设备 ID 不能为空或重复")
        if not isinstance(raw_config, Mapping):
            raise ValueError(f"电源设备 {device_id} 配置必须是对象")
        config = copy.deepcopy(dict(raw_config))
        candidates = [config.get("kind"), config.get("driver")]
        kind = next(
            (
                str(candidate).strip().lower()
                for candidate in candidates
                if str(candidate or "").strip().lower() in _POWER_KINDS
            ),
            "",
        )
        if kind not in _POWER_KINDS:
            raise ValueError(f"电源设备 {device_id} 型号不支持：{kind or '空'}")
        connection = config.get("connection", {})
        if not isinstance(connection, Mapping):
            raise ValueError(f"电源设备 {device_id} connection 必须是对象")
        connection = copy.deepcopy(dict(connection))
        if kind in {"udp6730", "it6332a"}:
            try:
                connection = _power_link(kind, connection)
            except ValueError as exc:
                raise ValueError(f"电源设备 {device_id} ({kind.upper()}) {exc}") from exc
        if kind in {"dp100", "external-power"}:
            expected = {"driver_path", "driver_id", "driver_config"}
            details = connection.get("driver_config")
            if (
                set(connection) != expected
                or not isinstance(details, Mapping)
                or set(details) != {"dll_path", "serial", "timeout_ms"}
            ):
                raise ValueError(f"电源设备 {device_id} 的 DP100 connection 字段不完整或多余")
            if not all(
                isinstance(connection.get(key), str) and str(connection[key]).strip()
                for key in ("driver_path", "driver_id")
            ):
                raise ValueError(f"电源设备 {device_id} 的 DP100 driver_path / driver_id 必须填写")
            if not isinstance(details.get("dll_path"), str) or not details["dll_path"].strip():
                raise ValueError(f"电源设备 {device_id} 的 DP100 dll_path 必须填写")
            serial = details.get("serial")
            if not isinstance(serial, str) or not serial.strip() or any(not 32 <= ord(char) <= 126 for char in serial):
                raise ValueError(f"电源设备 {device_id} 的 DP100 serial 必须是可打印 ASCII")
            if type(details.get("timeout_ms")) is not int or details["timeout_ms"] < 1:
                raise ValueError(f"电源设备 {device_id} 的 DP100 timeout_ms 必须是正整数")
        if not connection:
            raise ValueError(f"电源设备 {device_id} connection 不能为空")
        config["kind"] = kind
        config.pop("driver", None)
        config["connection"] = connection
        try:
            json.dumps(config, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"电源设备 {device_id} 配置不是有效 JSON：{exc}") from exc
        fingerprint = json.dumps(
            {"kind": kind, "connection": connection},
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        )
        if fingerprint in seen_connections:
            raise ValueError(
                f"电源设备标识重复：{device_id} 与 {seen_connections[fingerprint]} 指向同一连接"
            )
        seen_connections[fingerprint] = device_id
        devices[device_id] = config
    return devices


def _validate_power_roles(value: Any, devices: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(value, Mapping):
        raise ValueError("电源用途映射必须是对象")
    result: dict[str, dict[str, Any]] = {}
    allowed_channels = _POWER_CHANNELS
    used_outputs: dict[tuple[str, int], str] = {}
    for role in ("detector", "cooler"):
        raw = value.get(role)
        if raw in (None, ""):
            continue
        if not isinstance(raw, Mapping):
            raise ValueError(f"{role} 用途映射必须是对象")
        device_id = str(raw.get("device_id") or "").strip()
        if not device_id:
            continue
        if device_id not in devices:
            raise ValueError(f"{role} 用途引用了不存在的电源设备：{device_id}")
        kind = str(_as_dict(devices[device_id]).get("kind") or "").strip().lower()
        if kind not in allowed_channels:
            raise ValueError(f"{role} 用途的电源型号不支持或未知：{kind or '空'}")
        channel = raw.get("channel", 1)
        if type(channel) is not int or channel not in allowed_channels[kind]:
            raise ValueError(f"{role} 用途的 {kind} 通道必须是 {list(allowed_channels[kind])}")
        output_key = (device_id, channel)
        if output_key in used_outputs:
            raise ValueError(
                f"{used_outputs[output_key]} 与 {role} 不能共用同一电源输出 "
                f"{device_id} 通道 {channel}"
            )
        used_outputs[output_key] = role
        result[role] = {"device_id": device_id, "channel": channel}
    return result


def station_snapshot(station: dict[str, Any], path: Path | str | None = None) -> dict[str, Any]:
    """Build the shared editor fields without starting a device session."""
    station_path = str(path or "")
    detector = _as_dict(station.get("detector"))
    power = _as_dict(station.get("power"))
    cooler = _as_dict(power.get("cooler"))
    detector_power = _as_dict(power.get("detector"))
    dmm = _as_dict(station.get("dmm"))
    capture = _as_dict(station.get("capture"))
    blackbody = _as_dict(station.get("blackbody"))
    blackbody_connection = _as_dict(blackbody.get("connection"))
    power_devices, power_roles = _station_power_snapshot(station)
    dmm_conn = _as_dict(dmm.get("connection"))
    dmm_serial = dmm.get("transport") == "serial" or (isinstance(dmm_conn.get("port"), str) and not dmm_conn.get("host"))
    bb_kind = _override_text(blackbody.get("driver") or blackbody.get("kind")).lower()

    def _port_of(section: dict[str, Any]) -> str:
        connection = _as_dict(section.get("connection"))
        value = _override_text(connection.get("port"))
        if value:
            return value
        return _override_text(_as_dict(connection.get("driver_config")).get("serial"))

    return {
        "station_path": station_path,
        "detector_port": _override_text(_as_dict(detector.get("connection")).get("port") or detector.get("location")),
        "detector_profile": _override_text(detector.get("profile")),
        "cooler_power_port": _port_of(cooler),
        "detector_power_port": _port_of(detector_power),
        "power_devices": power_devices,
        "power_roles": power_roles,
        "manual_power_confirmed": bool(
            _as_bool(station.get("manual_power_confirmed"), False)
        ),
        "dmm_model": ("none" if not dmm or dmm.get("enabled") is False else
                      "dmm6500" if dmm_serial or str(dmm.get("kind") or dmm.get("driver") or "").lower() == "dmm6500" else "scpi"),
        "dmm_transport": "serial" if dmm_serial else "visa",
        "dmm_baud_rate": dmm_conn.get("baud_rate", 115200),
        "dmm_resource": _override_text(dmm_conn.get("port")) if dmm_serial else _override_text(
            dmm.get("visa_resource") or dmm_conn.get("visa_resource") or dmm.get("address") or dmm.get("resource")
        ),
        "fx3_device": _override_text(capture.get("name") or capture.get("device")),
        "blackbody_driver": bb_kind,
        "blackbody_transport": "udp" if "udp_port" in blackbody_connection else "serial" if bb_kind == "sr800n" else "tcp",
        "blackbody_baud_rate": blackbody_connection.get("baud_rate", 115200),
        "blackbody_host": _override_text(
            blackbody_connection.get("port") if bb_kind == "sr800n" and "udp_port" not in blackbody_connection else blackbody_connection.get("host")
        ),
        "blackbody_port": _override_text(
            blackbody_connection.get("udp_port", "")
            if bb_kind == "sr800n"
            else blackbody_connection.get("tcp_port") or blackbody_connection.get("port")
        ),
    }


def resolve_station_path(candidate: Path | str | None = None) -> Path | None:
    """Resolve an explicit station path or auto-discover one near the working directory."""
    if candidate is None:
        return discover_local_station()
    path = Path(candidate)
    return path if path.is_file() and is_valid_station_file(path) else None


def resolve_sdk_dll(station: dict[str, Any], station_path: Path | None = None) -> Path | None:
    """Locate the station SDK/driver binary from the profile, environment, or nearby folders.

    ``sdk_prefix`` / ``sdk_dll`` / ``dll_path`` / ``driver_path`` may name a DLL, a folder or
    a bare prefix; relative values are always resolved against the station profile folder so
    no machine path has to be written into the profile.
    """
    base = station_path.parent if station_path is not None else None
    raw_values: list[Path] = []

    def add(raw: Any) -> None:
        if isinstance(raw, str) and raw.strip():
            raw_values.append(Path(raw.strip()))

    for section_name in ("", "power", "detector", "capture", "dmm", "blackbody"):
        section = station if not section_name else _as_dict(station.get(section_name))
        for key in ("sdk_dll", "sdk_prefix", "dll_path", "driver_path", "sdk_dir", "bin_dir", "library"):
            add(section.get(key))
    add(os_environ(SDK_DLL_ENV_VAR))

    paths: list[Path] = []
    for raw in raw_values:
        paths.append(raw)
        if raw.suffix.lower() != ".dll":
            paths.append(raw / SDK_DLL_NAME)
            paths.append(raw / "bin" / SDK_DLL_NAME)
            paths.append(raw / "lib" / SDK_DLL_NAME)
            paths.append(raw.with_name(SDK_DLL_NAME))
    if base is not None:
        for folder in (base, base / "bin", base / "sdk", base / "drivers", base / "lib"):
            paths.append(folder / SDK_DLL_NAME)
    paths.append(Path.cwd() / SDK_DLL_NAME)

    for path in paths:
        candidates = [path] if path.is_absolute() else ([base / path, path] if base is not None else [path])
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate.resolve()
            except OSError:
                continue
    return None


def os_environ(key: str) -> str:
    """Small indirection so tests can patch the environment without importing ``os`` everywhere."""
    import os

    return os.environ.get(key, "")


def node_output_to_vars(node: Any) -> dict[str, str]:
    """Read ``output_to_vars`` from a node attribute or its ``_output_to_vars`` parameter."""
    mapping: dict[str, str] = {}
    params = getattr(node, "params", None)
    if isinstance(params, dict):
        raw = params.get("_output_to_vars")
        if isinstance(raw, dict):
            mapping.update({str(k): str(v) for k, v in raw.items() if str(v)})
    attribute = getattr(node, "output_to_vars", None)
    if isinstance(attribute, dict):
        mapping.update({str(k): str(v) for k, v in attribute.items() if str(v)})
    return mapping


def create_runner_registry() -> ModuleRegistry:
    """Default WS-1000 module catalog plus the direct-hardware node kinds."""
    registry = create_default_registry()
    extras = (
        ModuleSpec(
            module_id="power.read",
            name="电源读取",
            category="电源",
            description="读取电源通道的实际电压、电流与输出状态",
            required_resource_kind="power_supply",
            params=(ParamDef("resource_id", "str", "", description="电源资源 ID"),),
            outputs=(
                OutputPortDef("voltage_v", "float", unit="V"),
                OutputPortDef("current_a", "float", unit="A"),
                OutputPortDef("output_enabled", "bool"),
            ),
        ),
        ModuleSpec(
            module_id="power.wait_stable",
            name="电源达稳等待",
            category="电源",
            description="等待电源输出电压与电流稳定",
            required_resource_kind="power_supply",
            params=(
                ParamDef("resource_id", "str", "", description="电源资源 ID"),
                ParamDef("expected_voltage_v", "float", 12.0, "V", description="目标电压"),
                ParamDef("timeout_ms", "int", 60000, "ms", description="超时"),
            ),
            outputs=(
                OutputPortDef("voltage_v", "float", unit="V"),
                OutputPortDef("current_a", "float", unit="A"),
                OutputPortDef("stable", "bool"),
            ),
        ),
        ModuleSpec(
            module_id="dmm.read",
            name="万用表读取",
            category="测量",
            description="读取万用表电压/电流/电阻（pyvisa 或仿真）",
            required_resource_kind="dmm",
            params=(
                ParamDef("resource_id", "str", "", description="万用表资源 ID"),
                ParamDef("mode", "str", "dcv", description="档位 dcv/dci/res/diode/any"),
                ParamDef("visa_resource", "str", "", description="VISA 资源地址"),
            ),
            outputs=(
                OutputPortDef("value", "float"),
                OutputPortDef("unit", "str"),
            ),
        ),
        ModuleSpec(
            module_id="capture.open",
            name="打开采集",
            category="采集",
            description="打开采集设备并准备接收 RAW 帧",
            required_resource_kind="camera",
            params=(ParamDef("resource_id", "str", "", description="采集资源 ID"),),
            outputs=(OutputPortDef("opened", "bool"),),
        ),
        ModuleSpec(
            module_id="capture.acquire_batch",
            name="采集一批 RAW",
            category="采集",
            description="采集指定帧数并保存为可分析的批次",
            required_resource_kind="camera",
            params=(
                ParamDef("frames", "int", 100, "frames", description="采集帧数"),
                ParamDef("discard", "int", 12, "frames", description="过渡弃帧数"),
            ),
            outputs=(
                OutputPortDef("batch_ref", "artifact"),
                OutputPortDef("mean_dn", "float", unit="DN"),
                OutputPortDef("preview_curve", "array"),
            ),
        ),
        ModuleSpec(
            module_id="capture.stop",
            name="停止采集",
            category="采集",
            description="停止采集并释放采集设备",
            required_resource_kind="camera",
            params=(ParamDef("resource_id", "str", "", description="采集资源 ID"),),
            outputs=(OutputPortDef("stopped", "bool"),),
        ),
    )
    for spec in extras:
        if not registry.has(spec.module_id):
            registry.register(spec)
    from ir_test_runner.instrument_modules import register_ws1000_instrument_modules
    from ir_test_runner.fpa_algorithms import register_fpa_algorithm_modules

    register_ws1000_instrument_modules(registry)
    register_fpa_algorithm_modules(registry)
    from ir_test_runner.drift_modules import register_drift_modules

    register_drift_modules(registry)
    return registry


# --------------------------------------------------------------------------- frozen SDK bridge


class _IRPowerReading(ctypes.Structure):
    _fields_ = [
        ("setpoint_v", ctypes.c_double),
        ("current_limit_a", ctypes.c_double),
        ("measured_v", ctypes.c_double),
        ("measured_a", ctypes.c_double),
        ("output_enabled", ctypes.c_int32),
        ("reserved", ctypes.c_int32),
    ]


class _IRBlackbodyReading(ctypes.Structure):
    _fields_ = [
        ("actual_c", ctypes.c_double),
        ("setpoint_c", ctypes.c_double),
        ("stable", ctypes.c_int32),
        ("reserved", ctypes.c_int32),
    ]


class _IRDmmReading(ctypes.Structure):
    _fields_ = [
        ("value", ctypes.c_double),
        ("mode", ctypes.c_int32),
        ("valid", ctypes.c_int32),
    ]


_DMM_MODES = {"any": 0, "dcv": 1, "dci": 2, "res": 3, "diode": 4}
_DMM_UNITS = {1: ("dcv", "V"), 2: ("dci", "A"), 3: ("res", "ohm"), 4: ("diode", "V")}


def _configure_abi(abi: Any) -> None:
    char_buffer = ctypes.POINTER(ctypes.c_char)
    handle_pointer = ctypes.POINTER(ctypes.c_uint64)
    power_pointer = ctypes.POINTER(_IRPowerReading)
    blackbody_pointer = ctypes.POINTER(_IRBlackbodyReading)
    specifications = {
        "IR_OpenDevice": [ctypes.c_int32, ctypes.c_char_p, handle_pointer, char_buffer, ctypes.c_int32],
        "IR_CloseDevice": [ctypes.c_uint64, char_buffer, ctypes.c_int32],
        "IR_SetPowerChannel": [
            ctypes.c_uint64,
            ctypes.c_int32,
            ctypes.c_double,
            ctypes.c_double,
            power_pointer,
            char_buffer,
            ctypes.c_int32,
        ],
        "IR_SetPowerOutput": [
            ctypes.c_uint64,
            ctypes.c_int32,
            ctypes.c_int32,
            power_pointer,
            char_buffer,
            ctypes.c_int32,
        ],
        "IR_SetBlackbody": [
            ctypes.c_uint64,
            ctypes.c_double,
            ctypes.POINTER(ctypes.c_double),
            char_buffer,
            ctypes.c_int32,
        ],
        "IR_WaitBlackbodyStable": [
            ctypes.c_uint64,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            blackbody_pointer,
            char_buffer,
            ctypes.c_int32,
        ],
        "IR_SetDmmMode": [ctypes.c_uint64, ctypes.c_int32, char_buffer, ctypes.c_int32],
        "IR_ReadDmm": [ctypes.c_uint64, ctypes.c_int32, ctypes.POINTER(_IRDmmReading), char_buffer, ctypes.c_int32],
    }
    for name, argtypes in specifications.items():
        function = getattr(abi, name)
        function.argtypes = argtypes
        function.restype = ctypes.c_int32


class _IrStationSdk:
    """Minimal ctypes bridge over the frozen ``IR_station.dll`` ABI (one handle per operation)."""

    def __init__(self, dll_path: Path, station: dict[str, Any]) -> None:
        self.dll_path = Path(dll_path)
        self.station = station
        self.abi = ctypes.CDLL(str(self.dll_path))
        _configure_abi(self.abi)
        self._enabled: dict[tuple[str, int], int] = {}

    # -- device sections ---------------------------------------------------
    def _section(self, name: str) -> dict[str, Any]:
        return _as_dict(self.station.get(name))

    def _kind_and_connection(self, section: str, default_kind: str) -> tuple[str, dict[str, Any]]:
        data = self._section(section)
        if section in {"blackbody", "dmm"} and data.get("enabled") is False:
            raise RuntimeError(f"{section} 未接入")
        raw_kind = str(data.get("device") or data.get("model") or default_kind).strip().lower()
        model = str(data.get("sdk_kind") or data.get("kind") or "").strip().lower()
        kind = model if model in _SDK_DEVICE_KINDS else raw_kind
        if section == "blackbody" and data.get("driver"):
            kind = str(data["driver"]).strip().lower()
        if kind not in _SDK_DEVICE_KINDS:
            raise RuntimeError(f"工位 {section} 设备型号 {raw_kind or '未配置'} 不受冻结 SDK 支持")
        conn = dict(_as_dict(data.get("connection")))
        if kind == "pcn7-lt" and "host" in conn and "port" in conn:
            conn["tcp_port"] = conn.pop("port")
        return kind, conn

    # -- low level ---------------------------------------------------------
    def _check(self, operation: str, status: int, err: Any) -> None:
        if status != 0:
            detail = err.value.decode("utf-8", errors="replace") or "SDK 未返回诊断文本"
            raise RuntimeError(f"{operation} 失败 (status={status}): {detail}")

    def _open(self, kind: str, connection: dict[str, Any]) -> int:
        payload = json.dumps(connection, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        handle = ctypes.c_uint64()
        err = ctypes.create_string_buffer(_ERROR_BYTES)
        status = self.abi.IR_OpenDevice(_SDK_DEVICE_KINDS[kind], payload, ctypes.byref(handle), err, len(err))
        self._check("IR_OpenDevice", status, err)
        return int(handle.value)

    def _close(self, handle: int) -> None:
        while True:
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self.abi.IR_CloseDevice(handle, err, len(err))
            if status == _IR_BUSY:
                time.sleep(0.01)
                continue
            self._check("IR_CloseDevice", status, err)
            return

    def _run_opened(self, section: str, default_kind: str, action):
        kind, connection = self._kind_and_connection(section, default_kind)
        handle = self._open(kind, connection)
        action_error: BaseException | None = None
        result = None
        try:
            result = action(handle)
        except BaseException as exc:  # keep the close error visible but prefer the action error
            action_error = exc
        finally:
            try:
                self._close(handle)
            except BaseException as exc:
                if action_error is None:
                    raise
                action_error.add_note(f"关闭设备也失败: {exc}")
        if action_error is not None:
            raise action_error
        return result

    # -- operations --------------------------------------------------------
    def _power_action(
        self,
        channel: int,
        enabled: bool,
        setpoint: tuple[float, float] | None,
        kind: str,
    ):
        """One readback-producing output action.

        ``setpoint`` is only written for kinds that actually accept V/I; DP100 /
        UDP6730 (``_OUTPUT_ONLY_POWER_KINDS``) are switch-only bridges, so the legacy
        frozen bridge must never send ``IR_SetPowerChannel`` for them.
        """

        def action(handle: int) -> dict[str, Any]:
            if enabled and setpoint is not None and kind not in _OUTPUT_ONLY_POWER_KINDS:
                configured = _IRPowerReading()
                err = ctypes.create_string_buffer(_ERROR_BYTES)
                status = self.abi.IR_SetPowerChannel(
                    handle, channel, setpoint[0], setpoint[1], ctypes.byref(configured), err, len(err)
                )
                self._check("IR_SetPowerChannel", status, err)
            reading = _IRPowerReading()
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self.abi.IR_SetPowerOutput(
                handle, channel, int(enabled), ctypes.byref(reading), err, len(err)
            )
            self._check("IR_SetPowerOutput", status, err)
            return {
                "output_enabled": bool(reading.output_enabled),
                "voltage_v": reading.measured_v,
                "current_a": reading.measured_a,
                "setpoint_v": reading.setpoint_v,
                "current_limit_a": reading.current_limit_a,
                "channel": channel,
            }

        return action

    def power_set_output(
        self,
        channel: int,
        enabled: bool,
        voltage: float | None,
        current_limit: float | None,
    ) -> dict[str, Any]:
        kind, _connection = self._kind_and_connection("power", "it6332a")
        if kind not in _POWER_KINDS:
            raise ValueError(f"电源设备型号不支持或未知：{kind or '空'}")
        channel = _power_channel_for_kind(kind, _strict_power_channel(channel), "电源通道")
        setpoint: tuple[float, float] | None = None
        if enabled and kind in _SETPOINT_POWER_KINDS:
            if (voltage is None) != (current_limit is None):
                raise ValueError("it6332a requires voltage_v and current_limit_a together")
            if voltage is not None and current_limit is not None:
                setpoint = (
                    _as_float(voltage, 0.0),
                    _as_float(current_limit, 0.0),
                )
        result = self._run_opened(
            "power", "it6332a", self._power_action(channel, bool(enabled), setpoint, kind)
        )
        self._enabled[("power", channel)] = int(enabled)
        return result

    def power_read(self, channel: int) -> dict[str, Any]:
        """Read one channel's readback **without writing a setpoint**.

        The frozen bridge has no stand-alone read function: it toggles the output with the
        current state and returns a readback. That switch call is intentional, but a read
        must never re-send V/I (a zero setpoint would silently clamp a live channel).
        """
        kind, _connection = self._kind_and_connection("power", "it6332a")
        channel = _power_channel_for_kind(kind, _strict_power_channel(channel), "电源通道")
        enabled = self._enabled.get(("power", channel), 0)
        return self._run_opened(
            "power", "it6332a", self._power_action(channel, bool(enabled), None, kind)
        )

    def blackbody_wait_stable(
        self, target_c: float, tolerance_c: float, window_ms: int, timeout_ms: int
    ) -> dict[str, Any]:
        def action(handle: int) -> dict[str, Any]:
            readback = ctypes.c_double()
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self.abi.IR_SetBlackbody(handle, target_c, ctypes.byref(readback), err, len(err))
            self._check("IR_SetBlackbody", status, err)
            reading = _IRBlackbodyReading()
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self.abi.IR_WaitBlackbodyStable(
                handle,
                target_c,
                tolerance_c,
                window_ms,
                timeout_ms,
                1,
                ctypes.byref(reading),
                err,
                len(err),
            )
            self._check("IR_WaitBlackbodyStable", status, err)
            return {
                "target_readback_c": readback.value,
                "actual_c": reading.actual_c,
                "setpoint_c": reading.setpoint_c,
                "stable": bool(reading.stable),
            }

        return self._run_opened("blackbody", "pcn7-lt", action)

    def dmm_read(self, mode: str) -> dict[str, Any]:
        expected = _DMM_MODES.get(mode, 0)

        def action(handle: int) -> dict[str, Any]:
            if expected:
                err = ctypes.create_string_buffer(_ERROR_BYTES)
                status = self.abi.IR_SetDmmMode(handle, expected, err, len(err))
                self._check("IR_SetDmmMode", status, err)
            reading = _IRDmmReading()
            err = ctypes.create_string_buffer(_ERROR_BYTES)
            status = self.abi.IR_ReadDmm(handle, expected, ctypes.byref(reading), err, len(err))
            self._check("IR_ReadDmm", status, err)
            if reading.valid != 1 or not math.isfinite(reading.value):
                raise RuntimeError("万用表返回无效读数")
            actual_mode, unit = _DMM_UNITS.get(reading.mode, ("any", ""))
            return {
                "value": reading.value,
                "voltage_v": reading.value,
                "mode": actual_mode,
                "unit": unit,
                "valid": True,
            }

        return self._run_opened("dmm", "dmm6500", action)

    def ping(self, section: str, default_kind: str) -> None:
        """Open and immediately close a device to confirm the ABI path is alive."""
        self._run_opened(section, default_kind, lambda _handle: None)


# --------------------------------------------------------------------------- session


class DirectHardwareSession:
    """Station-aware node handlers used directly by ``RunnerEngine`` (no pre-flight gates).

    ``station_path`` may be ``None`` (simulation), a Workbench station JSON, or an invalid
    file (recorded in ``load_error`` and simulated instead of refused). Real hardware nodes
    go through ``ir_test_runner.hardware_drivers`` (``PowerDriver``, ``DetectorDriver``,
    ``Fx3LiveCapture``, ``VisaDmmDriver``) created lazily on first use; blackbody control and
    the power compatibility path use the frozen ``IR_station.dll`` bridge. When no driver
    binary can be resolved the session degrades to simulation and keeps a Chinese
    diagnostic in ``load_error`` instead of refusing to run.
    """

    def __init__(
        self,
        station_path: Path | str | None = None,
        *,
        simulation: bool | None = None,
        sdk_dll: Path | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.requested_simulation = simulation is True
        #: Explicit station path + not simulation => real intent (decoupled from ``mode``).
        #: A broken/invalid station profile aborts instead of becoming a simulation run.
        self._real_intent = station_path is not None and not self.requested_simulation
        #: Injectable monotonic clock: ``"virtual"`` when a clock callable was supplied,
        #: otherwise ``"wall"`` (``time.monotonic``). Long tests can inject a virtual clock.
        self._clock: Callable[[], float] = clock or time.monotonic
        self._clock_injected = clock is not None
        self.station_path: Path | None = None
        self.station: dict[str, Any] = {}
        self.load_error = ""
        self.mode = "simulation"
        self.runtime_vars: dict[str, Any] = {}
        self.resource_channels: dict[str, int] = {}
        self._lock = threading.RLock()
        self._station_version = 0
        #: ``(station_version, device_id, channel) -> cached power shadow state``.
        self._power: dict[tuple[int, str, int], dict[str, Any]] = {}
        self._power_active_ops = 0
        self._power_remap_fences = 0
        self._power_cond = threading.Condition(self._lock)
        self._blackbody: dict[str, Any] = {"target_c": 25.0, "actual_c": 25.0, "stable": True}
        self._capture: dict[str, Any] = {"opened": False, "name": "", "frames": 0}
        self._capture_info: dict[str, Any] = {}
        self._batches: dict[str, Any] = {}
        self._batch_order: list[str] = []
        self._last_batch_ref = ""
        self._dmm_last: dict[str, Any] | None = None
        self._sdk: _IrStationSdk | None = None
        self._sdk_checked = False
        self._sdk_error = ""
        self._sdk_dll = Path(sdk_dll) if sdk_dll is not None else None
        self._dll_path: Path | None = None
        self._dll_checked = False
        self._drivers_module: Any | None = None
        self._power_driver: Any | None = None
        self._power_driver_checked = False
        self._power_legacy = False
        self._power_io_lock = threading.Lock()
        self._detector_driver: Any | None = None
        self._detector_checked = False
        #: Session-level reader-writer gate for detector power-off: new ops are rejected
        #: once ``_detector_power_off_fences > 0``, and power-off drains ``_detector_active_ops``
        #: to 0 before closing handles and cutting power.
        self._detector_fence_cond = threading.Condition(self._lock)
        self._detector_power_off_fences = 0
        self._detector_active_ops = 0
        # Project-scoped detector shadow state (CC protocol writes + 0x52 fields).
        self._detector_profile: Any | None = None
        self._detector_profile_checked = False
        self._detector_state: dict[str, Any] = _default_detector_state()
        self._fx3: Any | None = None
        self._frame_callback: Callable[[], None] | None = None
        #: Station-owned pixel polarity (single source of truth, optmeas-usb
        #: ``station.image.pixels_inverted``): ``True`` means the RAW stream is inverted, so
        #: ``65535 - raw`` is the physical DN for BOTH the live display and every batch the
        #: statistics modules consume.  ``pixel_inverted`` / ``pixels_inverted`` are mirrored
        #: into ``runtime_vars`` so scripts and widgets can read the same flag.
        self._pixels_inverted = True
        #: ``batch_ref -> polarity`` of the frames stored by ``capture_acquire_batch``.
        self._batch_polarity: dict[str, bool] = {}
        self._dmm_driver: Any | None = None
        self._dmm_key: tuple[str, int] | None = None
        self._blackbody_driver: Any | None = None
        self._blackbody_key: tuple[Any, ...] | None = None
        self.resource_meta: dict[str, dict[str, Any]] = {}
        self.resource_roles: dict[str, str] = {}
        if station_path is not None:
            self._load_station(Path(station_path))
        self._pixels_inverted = _station_pixels_inverted(self.station)
        self._sync_pixel_inversion_vars()

    # -- station lifecycle -------------------------------------------------
    @property
    def clock_source(self) -> str:
        """``"virtual"`` when a clock callable was injected, else ``"wall"``."""
        return "virtual" if self._clock_injected else "wall"

    def monotonic(self) -> float:
        """Current monotonic time from the session clock."""
        return self._clock()

    def now(self) -> float:
        """Alias of :meth:`monotonic` (duck-typed clock contract for drift nodes)."""
        return self._clock()

    @property
    def strict_hardware(self) -> bool:
        """``True`` when the caller asked for real hardware (simulation is forbidden).

        This is decoupled from the mutable ``mode``: an explicit station path with
        ``simulation=False`` keeps real intent even before the station document is read,
        so a broken profile can never be mistaken for a working simulation.
        """
        return bool(self._real_intent)

    def _require_real_hardware(self, component: str) -> None:
        """Raise in a real run instead of silently simulating a missing component."""
        if not self.strict_hardware:
            return
        detail = self.load_error or f"{component}驱动不可用"
        raise RuntimeError(f"真实模式禁止仿真降级：{component}不可用（{detail}）")

    def _load_station(self, path: Path) -> None:
        try:
            document = load_station_document(path)
        except Exception as exc:
            self.load_error = str(exc)
            if self._real_intent:
                # An explicit station path is a real-hardware intent: a broken/invalid
                # profile must abort loudly instead of becoming a simulation session.
                self.mode = "hardware"
                raise RuntimeError(
                    f"真实模式禁止仿真降级：工位配置无效 {path}: {exc}"
                ) from exc
            self.mode = "simulation"
            return
        self.station = document
        self.station_path = path.resolve()
        with self._lock:
            self._station_version += 1
        if self.requested_simulation:
            self.load_error = "已按请求使用仿真模式"
            self.mode = "simulation"
            return
        self.mode = "hardware"

    def _ensure_sdk(self) -> _IrStationSdk | None:
        """Lazily load the frozen SDK DLL; real mode raises later instead of simulating."""
        if self._sdk is not None:
            return self._sdk
        if self._sdk_checked:
            if self._sdk_error:
                raise RuntimeError(self._sdk_error)
            return None
        self._sdk_checked = True
        dll = self._hardware_dll()
        if dll is None:
            if self.strict_hardware:
                self.load_error = f"真实模式禁止仿真降级：未找到 {SDK_DLL_NAME}"
                self._sdk_error = self.load_error
                raise RuntimeError(self.load_error)
            self.load_error = f"未找到 {SDK_DLL_NAME}，已回退仿真模式"
            self.mode = "simulation"
            return None
        try:
            self._sdk = _IrStationSdk(dll, self.station)
        except Exception as exc:
            if self.strict_hardware:
                self.load_error = f"真实模式禁止仿真降级：载入 {dll.name} 失败: {exc}"
                self._sdk_error = self.load_error
                raise RuntimeError(self.load_error) from exc
            self.load_error = f"载入 {dll.name} 失败: {exc}，已回退仿真模式"
            self.mode = "simulation"
            return None
        return self._sdk

    def map_project_resources(self, project: Any) -> None:
        """Bind project resource roles/addresses to station channels (for ``resource_id`` params).

        The mapping is rebuilt from scratch on every call so a project switch (A -> B)
        can never leave Project A's channels behind: opening B standalone and switching
        A -> B then resolve exactly the same power channel (e.g. CH1 vs CH2).
        """
        with self._lock:
            # Drop every prior project's mapping before binding the new project.
            self.resource_roles.clear()
            self.resource_meta.clear()
            self.resource_channels.clear()
        roles = _as_dict(self.station.get("roles"))
        for res in getattr(project, "resources", None) or []:
            res_id = str(getattr(res, "id", "") or "")
            role = str(getattr(res, "role", "") or "")
            kind = str(getattr(res, "kind", "") or "")
            res_params = _as_dict(getattr(res, "params", None))
            binding = _as_dict(roles.get(role) or roles.get(res_id))
            merged = {**_as_dict(binding.get("params")), **res_params}
            if not res_id:
                continue
            self.resource_roles[res_id] = role
            self.resource_meta[res_id] = {
                "id": res_id,
                "role": role,
                "kind": kind,
                "device_id": str(binding.get("device_id") or ""),
                "params": merged,
            }
            channel = merged.get("channel")
            if channel is not None:
                self.resource_channels[res_id] = _as_channel(channel)

    def describe(self) -> str:
        """Short Chinese indicator text for the runner title bar."""
        if self.station_path is None:
            return "工位：未配置（仿真）"
        name = str(
            self.station.get("station_id")
            or self.station.get("name")
            or self.station_path.parent.name
            or self.station_path.stem
        )
        return f"工位：{name}（{'硬件' if self.mode == 'hardware' else '仿真'}）"

    @property
    def is_simulation(self) -> bool:
        return self.mode != "hardware"

    @property
    def has_hardware(self) -> bool:
        """True when the session drives real devices (station loaded, not simulating)."""
        return self.mode == "hardware"

    @property
    def pixels_inverted(self) -> bool:
        """Whether RAW pixels are inverted relative to the physical DN (station truth)."""
        return bool(self._pixels_inverted)

    @pixels_inverted.setter
    def pixels_inverted(self, enabled: bool) -> None:
        self.set_pixels_inverted(enabled)

    def _sync_pixel_inversion_vars(self) -> None:
        """Mirror the *station-scoped* polarity into ``runtime_vars`` (both spellings).

        Only a session that actually loaded a Workbench station profile has station-owned
        polarity to publish: a pure simulation session (``DirectHardwareSession(None)``) has
        no station document, so its ``runtime_vars`` stays empty until a node produces a
        value — which is exactly what a project switch expects.  The effective polarity is
        always readable through :attr:`pixels_inverted`, and every
        ``capture.acquire_batch`` additionally publishes it into the run context.
        """
        if not self.station:
            return
        with self._lock:
            self.runtime_vars["pixel_inverted"] = bool(self._pixels_inverted)
            self.runtime_vars["pixels_inverted"] = bool(self._pixels_inverted)

    def set_pixels_inverted(self, enabled: bool) -> bool:
        """Set the single-source pixel polarity; returns the value actually applied.

        The flag governs **all three** consumers at once — the live display buffer, the
        batch frames stored for statistics, and the ``runtime_vars`` mirror — so the live
        image and the KPI/scan curves can never disagree.  The open capture is told about
        the new polarity and its cached frames of the old polarity are dropped, which is
        what prevents a stale inverted frame from being painted after a toggle.
        """
        value = bool(enabled)
        with self._lock:
            changed = value != bool(self._pixels_inverted)
            self._pixels_inverted = value
            self.runtime_vars["pixel_inverted"] = value
            self.runtime_vars["pixels_inverted"] = value
            capture = self._fx3
        setter = getattr(capture, "set_pixels_inverted", None) if capture is not None else None
        if callable(setter):
            try:
                setter(value)
            except Exception:
                pass
        elif capture is not None:
            self._apply_capture_polarity(capture)
        if changed and capture is not None:
            # Drop frames produced with the previous polarity so the UI never paints a
            # stale inverted image right after the switch.
            for method_name in ("pop_latest_frame", "pop_latest_display_frame"):
                drain = getattr(capture, method_name, None)
                if callable(drain):
                    try:
                        drain()
                    except Exception:
                        pass
        return value

    def reset_runtime_state(self) -> None:
        """Forget project-scoped runtime measurements and live-capture caches.

        Called when the runner switches to another project: Project A's outputs
        (``mean_dn`` / thresholds / curves), batch cache and last DMM reading must
        never show up as Project B's values. Station bindings and driver handles stay
        open so the live session is preserved.
        """
        with self._lock:
            self.runtime_vars.clear()
            self._batches.clear()
            self._batch_order.clear()
            self._batch_polarity.clear()
            self._last_batch_ref = ""
            self._dmm_last = None
            self._capture_info = {}
            # Detector shadow state (CC writes + 0x52 fields) is project-scoped too:
            # a project switch must never inherit Project A's integration/Gpol/fields.
            self._detector_profile = None
            self._detector_profile_checked = False
            self._detector_state = _default_detector_state()
            has_capture = self._fx3 is not None
        # The station polarity survives a project switch (it is station-, not project-scoped):
        # re-publish it so scripts/widgets keep one readable source of truth.
        self._sync_pixel_inversion_vars()
        if has_capture:
            # Drop the frame cached by the previous project's stream so an already
            # queued ``_live_frame_ready`` can never paint Project A's image into B.
            try:
                self.pop_latest_display_frame()
            except Exception:
                pass

    def close(self) -> None:
        """Release every driver (FX3 streaming, DMM, detector, power); safe to call twice."""
        with self._lock:
            drivers = (
                self._fx3,
                self._dmm_driver,
                self._blackbody_driver,
                self._detector_driver,
                self._power_driver,
            )
            self._fx3 = None
            self._dmm_driver = None
            self._dmm_key = None
            self._blackbody_driver = None
            self._blackbody_key = None
            self._detector_driver = None
            self._detector_checked = False
            self._power_driver = None
            self._power_driver_checked = False
            self._power_legacy = False
            self._sdk = None
            self._sdk_checked = False
            self._sdk_error = ""
            self._capture_info = {}
            self._capture.update({"opened": False})
        for driver in drivers:
            _release_driver(driver)

    # -- driver access -----------------------------------------------------
    def _drivers(self) -> Any | None:
        if self._drivers_module is None:
            self._drivers_module = _driver_module()
        return self._drivers_module

    def _hardware_dll(self) -> Path | None:
        """Resolve the station SDK/driver DLL once, relative to the station profile."""
        if self._sdk_dll is not None:
            return self._sdk_dll
        if not self._dll_checked:
            self._dll_checked = True
            self._dll_path = resolve_sdk_dll(self.station, self.station_path)
        return self._dll_path

    def _station_dir(self) -> Path | None:
        return self.station_path.parent if self.station_path is not None else None

    def _power_role(self, params: dict[str, Any]) -> str:
        """Logical power role (``detector`` / ``cooler``) for a node or resource."""
        for key in ("role", "power_role", "resource_role"):
            role = _normalize_role(params.get(key))
            if role:
                return role
        resource_id = str(params.get("resource_id") or "")
        if resource_id:
            role = _normalize_role(self.resource_roles.get(resource_id, ""))
            if role:
                return role
            role = _normalize_role(resource_id)
            if role:
                return role
        return ""

    def _is_detector_power_role(self, params: dict[str, Any]) -> bool:
        """``True`` when powering this channel off also powers the detector serial port.

        An explicit ``detector`` role matches; a channel with **no** declared role is
        treated as the detector channel too, because that is the only role whose MCU
        owns the USB-CDC control port. ``cooler`` (TE cooler) never matches.
        """
        role = self._power_role(params)
        return role == "detector" or not role

    def _role_station_binding(self, role: str) -> dict[str, Any]:
        if not role:
            return {}
        roles = _as_dict(self.station.get("roles"))
        direct = _as_dict(roles.get(role))
        if direct:
            return direct
        for key, value in roles.items():
            if _normalize_role(key) == role:
                return _as_dict(value)
        return {}

    def _resolve_power_target(
        self, params: dict[str, Any], *, channel_override: int | None = None
    ) -> dict[str, Any]:
        """Resolve one station power purpose to a unique device, channel, kind and connection."""
        params = dict(params or {})
        role = self._power_role(params)
        resource_id = str(params.get("resource_id") or "")
        power = self._power_section()
        devices = _as_dict(self.station.get("devices"))
        meta = self.resource_meta.get(resource_id) or {}
        meta_params = _as_dict(meta.get("params"))
        meta_device = str(meta.get("device_id") or "").strip()
        station_binding = self._role_station_binding(role)
        station_params = _as_dict(station_binding.get("params"))
        role_cfg = _as_dict(power.get(role)) if role else {}
        if role == "detector" and not role_cfg:
            role_cfg = _as_dict(_as_dict(self.station.get("detector")).get("power"))

        explicit = params.get("device_cfg")
        if not isinstance(explicit, dict):
            explicit = params.get("power") if isinstance(params.get("power"), dict) else None
        device_id = ""
        if isinstance(explicit, dict):
            device = dict(explicit)
            role_cfg = dict(role_cfg)
        else:
            explicit_device_raw = params.get("device_id") or params.get("device")
            explicit_device = (
                explicit_device_raw.strip()
                if isinstance(explicit_device_raw, str) and explicit_device_raw.strip()
                else ""
            )
            role_device_raw = role_cfg.get("device_id") or role_cfg.get("device")
            role_device = (
                role_device_raw.strip()
                if isinstance(role_device_raw, str) and role_device_raw.strip()
                else ""
            )
            binding_device_raw = station_binding.get("device_id")
            binding_device = (
                binding_device_raw.strip()
                if isinstance(binding_device_raw, str) and binding_device_raw.strip()
                else ""
            )
            purpose_device = role_device or meta_device or binding_device
            if explicit_device and purpose_device and explicit_device != purpose_device:
                raise ValueError(
                    f"电源设备冲突：显式 {explicit_device} 与工位用途 {purpose_device} 不一致"
                )
            device_id = explicit_device or purpose_device
            bundle: dict[str, Any] = {}
            if device_id:
                if device_id in devices:
                    bundle = _as_dict(devices.get(device_id))
                else:
                    inline_kind = any(
                        str(role_cfg.get(key) or "").strip().lower() in _POWER_KINDS
                        for key in ("kind", "driver")
                    )
                    if not inline_kind:
                        raise ValueError(f"电源设备引用不存在：{device_id}")
            inline_cfg = {
                key: copy.deepcopy(value)
                for key, value in role_cfg.items()
                if key != "device_id"
            }
            device = {**bundle, **inline_cfg}
            if not role_cfg:
                flat = {
                    key: value
                    for key, value in power.items()
                    if not (
                        isinstance(value, dict)
                        and key in ("detector", "cooler", "channels")
                    )
                }
                device = {**flat, **device}
            if device_id:
                device["device_id"] = device_id

        candidates = [
            device.get("kind"),
            device.get("driver"),
            device.get("sdk_kind"),
            device.get("model"),
            device.get("device"),
            role_cfg.get("kind"),
            role_cfg.get("driver"),
            role_cfg.get("device"),
            power.get("kind"),
        ]
        kind = next(
            (
                str(candidate).strip().lower().replace("_", "-")
                for candidate in candidates
                if str(candidate or "").strip().lower().replace("_", "-") in _POWER_KINDS
            ),
            "",
        )
        if not kind:
            raw_kind = next(
                (
                    str(candidate).strip()
                    for candidate in candidates
                    if isinstance(candidate, str) and candidate.strip()
                    and str(candidate).strip().lower() != "power_supply"
                ),
                "",
            )
            if raw_kind:
                raise ValueError(f"电源设备型号不支持或未知：{raw_kind}")
            if self.mode == "hardware":
                raise ValueError("电源设备型号未知，拒绝操作")

        channel_candidates: list[int] = []
        if role:
            raw_values = [
                role_cfg.get("channel") if "channel" in role_cfg else None,
                station_params.get("channel") if "channel" in station_params else None,
                meta_params.get("channel") if "channel" in meta_params else None,
                self.resource_channels.get(resource_id) if resource_id in self.resource_channels else None,
            ]
            for raw in raw_values:
                if raw is None:
                    continue
                parsed = _strict_power_channel(raw, "电源通道")
                if parsed not in channel_candidates:
                    channel_candidates.append(parsed)
        else:
            raw = device.get("channel", power.get("channel"))
            if raw is not None:
                channel_candidates.append(_strict_power_channel(raw, "电源通道"))
        if len(channel_candidates) > 1:
            raise ValueError(f"电源用途通道冲突：{channel_candidates}")
        purpose_channel = channel_candidates[0] if channel_candidates else None
        explicit_channel_raw = (
            channel_override if channel_override is not None else params.get("channel")
        )
        explicit_channel = (
            _strict_power_channel(explicit_channel_raw, "电源通道")
            if explicit_channel_raw is not None
            else None
        )
        if explicit_channel is not None:
            if purpose_channel is not None and explicit_channel != purpose_channel:
                raise ValueError(
                    f"电源通道冲突：显式 {explicit_channel} 与工位用途 {purpose_channel} 不一致"
                )
            channel = explicit_channel
        elif purpose_channel is not None:
            channel = purpose_channel
        elif role and power.get("channel") is not None:
            channel = _strict_power_channel(power.get("channel"), "电源通道")
        else:
            channel = 1
        if kind:
            if self.mode == "hardware":
                _power_channel_for_kind(kind, channel, "电源通道")
            device["kind"] = kind
        elif device.get("kind") not in (None, ""):
            device["kind"] = kind
        base = self._station_dir()
        device = _resolved_power_device(device, base)
        dll = self._hardware_dll()
        device.setdefault("station_dir", str(base) if base is not None else "")
        device.setdefault("sdk_dll", str(dll) if dll is not None else "")
        if role:
            device["role"] = role
        device["channel"] = channel
        return {"device_id": device_id, "channel": channel, "kind": kind, "config": device}

    def _power_device_cfg(self, params: dict[str, Any], channel: int) -> dict[str, Any]:
        """Build the ``device_cfg`` handed to ``PowerDriver`` from the station profile."""
        return self._resolve_power_target(params, channel_override=channel)["config"]

    @staticmethod
    def _power_kind(driver: Any, config: dict[str, Any]) -> str:
        """Ask the driver which power kind it sees (reject unreadable/unknown models)."""
        detect = getattr(type(driver), "device_kind", None) or getattr(driver, "device_kind", None)
        if callable(detect):
            try:
                kind = str(detect(config) or "").strip().lower().replace("_", "-")
            except Exception as exc:
                raise ValueError("无法识别电源型号，拒绝操作") from exc
        else:
            kind = (
                str(config.get("kind") or config.get("model") or "").strip().lower().replace("_", "-")
            )
        if kind not in _POWER_KINDS:
            raise ValueError(f"电源设备型号不支持或未知：{kind or '空'}")
        return kind

    def _ensure_power_driver(self) -> Any | None:
        """Lazily create ``PowerDriver`` (or the legacy frozen SDK bridge); ``None`` = simulate."""
        with self._lock:
            if self._power_driver is not None or self._power_driver_checked:
                return self._power_driver
            self._power_driver_checked = True
        dll = self._hardware_dll()
        factory = _driver_class(self._drivers(), "PowerDriver")
        if factory is not None and dll is not None:
            try:
                try:
                    self._power_driver = factory(str(dll), persistent=True)
                except TypeError:
                    self._power_driver = factory(str(dll))
            except Exception as exc:
                self._power_driver = None
                self.load_error = f"载入电源驱动 {dll.name} 失败: {exc}"
        if self._power_driver is None:
            self._power_driver = self._ensure_sdk()
            self._power_legacy = self._power_driver is not None
        return self._power_driver

    def _ensure_detector_driver(self) -> Any | None:
        with self._lock:
            if self._detector_driver is not None or self._detector_checked:
                return self._detector_driver
            self._detector_checked = True
        factory = _driver_class(self._drivers(), "DetectorDriver")
        if factory is None:
            return None
        try:
            try:
                # Persistent driver: one SDK serial session reused by every CC write.
                self._detector_driver = factory(persistent=True)
            except TypeError:
                # Older/foreign driver without the keyword keeps the stateless behaviour.
                self._detector_driver = factory()
        except Exception as exc:
            self._detector_driver = None
            self.load_error = f"探测器驱动初始化失败: {exc}"
        return self._detector_driver

    def _release_detector_session(self) -> None:
        """Release the cached detector serial handle without dropping the driver object.

        ``DetectorDriver(persistent=True)`` keeps the ``IR_OpenDevice(IR_DETECTOR_SERIAL)``
        handle open so live CC writes are one-shot. Cutting detector power makes that
        USB-CDC port disappear, so the handle must be closed *while the supply is still on*
        (``Q2 Option A``). The driver object itself stays cached, so the next CC call
        transparently reopens a fresh session.
        """
        with self._lock:
            driver = self._detector_driver
        if driver is None:
            return
        for name in ("close", "invalidate"):
            closer = getattr(driver, name, None)
            if not callable(closer):
                continue
            try:
                closer()
                return
            except Exception:
                # Never let handle release mask the power transition itself.
                continue

    def _sdk_prefix(self) -> str:
        section = self._section("capture")
        raw = self.station.get("sdk_prefix") or section.get("sdk_prefix") or ""
        return _resolve_path_string(raw, self._station_dir())

    # -- detector serial port (runner title-bar COM selection) -------------
    def detector_port(self) -> str:
        """Current station detector port (``detector.location``); ``""`` when unset."""
        with self._lock:
            section = dict(self._section("detector"))
        return str(_as_dict(section.get("connection")).get("port") or section.get("location") or "").strip()

    def close_detector_serial(self) -> bool:
        """Release the cached detector serial session; ``False`` when none was open.

        Drains any in-flight detector serial op via ``_detector_fence_cond`` before
        closing, and fails closed (raises ``RuntimeError``) if every available close hook
        raises — so ``set_detector_port`` never re-points ``detector.location`` while the
        old COM handle is still open.
        """
        with self._detector_fence_cond:
            self._detector_power_off_fences += 1
            try:
                while self._detector_active_ops > 0:
                    self._detector_fence_cond.wait(timeout=0.05)
                with self._lock:
                    driver = self._detector_driver
                if driver is None:
                    return False
                last_error: Exception | None = None
                tried = False
                for name in ("close", "invalidate"):
                    closer = getattr(driver, name, None)
                    if not callable(closer):
                        continue
                    tried = True
                    try:
                        closer()
                    except Exception as exc:
                        last_error = exc
                        continue
                    return True
                if tried and last_error is not None:
                    raise RuntimeError(f"关闭探测器串口失败: {last_error}") from last_error
                return False
            finally:
                self._detector_power_off_fences = max(0, self._detector_power_off_fences - 1)
                self._detector_fence_cond.notify_all()

    def set_detector_port(self, port: str) -> str:
        """Point the in-memory station detector at ``port`` (old handle released first).

        Nothing is written to disk: the station profile on disk keeps its own value, so a
        restart returns to the audited configuration. Only the live session (``station``
        ``detector.location`` plus the matching ``devices`` entry) is re-pointed so the
        next ``DetectorDriver`` call opens the newly selected COM port.
        """
        name = _override_text(port)
        # Release the previous port *before* the new name is published: an open handle on
        # the old COM port would otherwise make IR_OpenDevice fail with IR_BUSY.
        with self._detector_fence_cond:
            if self._detector_power_off_fences or self._power_active_ops:
                raise RuntimeError("断电联锁或电源操作正在执行，不能切换串口")
            self.close_detector_serial()
            self.station = merge_station_overrides(self.station, {"detector_port": name})
            return self.detector_port()

    # -- station resource configuration (runner 工位配置… dialog) -----------
    def station_config_snapshot(self) -> dict[str, Any]:
        """Every port / resource / profile the station dialog must pre-fill.

        Read-only view of the *live* station (session overrides included); the dialog merges
        the operator's edits back through :meth:`apply_station_overrides`.
        """
        with self._lock:
            station = copy.deepcopy(self.station)
            station_path = str(self.station_path) if self.station_path is not None else ""
        return station_snapshot(station, station_path)

    @contextmanager
    def _power_operation(self, reason: str = "电源操作") -> Any:
        """Admit one power driver operation unless a station remap is in flight."""
        with self._lock:
            if self._power_remap_fences > 0:
                raise RuntimeError(f"工位配置正在重映射，拒绝{reason}")
            self._power_active_ops += 1
        try:
            yield
        finally:
            with self._lock:
                self._power_active_ops = max(0, self._power_active_ops - 1)
                if self._power_active_ops == 0:
                    self._power_cond.notify_all()

    def _power_remap_state_check(self, station: Mapping[str, Any]) -> None:
        """Refuse a hardware power remap when any bound output state is unknown or enabled."""
        if self.mode != "hardware":
            return
        with self._lock:
            version = self._station_version
        devices = _as_dict(station.get("devices"))
        power = _as_dict(station.get("power"))
        detector_power = _as_dict(_as_dict(station.get("detector")).get("power"))
        targets: list[tuple[str, int]] = []
        for role in ("detector", "cooler"):
            role_cfg = _as_dict(power.get(role))
            if role == "detector" and not role_cfg:
                role_cfg = detector_power
            if not role_cfg:
                continue
            device_id = str(role_cfg.get("device_id") or role_cfg.get("device") or "").strip()
            if not device_id and not any(
                str(role_cfg.get(key) or "").strip().lower() in _POWER_KINDS
                for key in ("kind", "driver")
            ):
                continue
            if device_id and device_id not in devices:
                continue  # a broken legacy inline mapping is not a live output
            raw_channel = role_cfg.get("channel", 1)
            try:
                channel = _strict_power_channel(raw_channel, f"{role} 通道")
            except ValueError:
                continue
            targets.append((device_id, channel))
        for device_id, channel in targets:
            with self._lock:
                state = self._power.get((version, device_id, channel))
            if not state or not state.get("confirmed"):
                raise RuntimeError(
                    f"电源 {device_id or '未标识'} 通道 {channel} 状态未知，拒绝重映射工位配置"
                )
            if bool(state.get("enabled")):
                raise RuntimeError(
                    f"电源 {device_id or '未标识'} 通道 {channel} 仍处于使能状态，拒绝重映射工位配置"
                )

    @contextmanager
    def station_change_guard(self):
        """Exclude detector and supply operations through the complete binding change."""
        with self._detector_fence_cond:
            if self._detector_power_off_fences or self._detector_active_ops:
                raise RuntimeError("探测器操作或断电联锁正在执行，暂不能修改工位配置")
            if self._power_active_ops > 0:
                raise RuntimeError("电源操作正在执行，暂不能重映射工位配置")
            self._detector_power_off_fences += 1
            self._power_remap_fences += 1
            previous_station = copy.deepcopy(self.station)
        try:
            yield previous_station
        finally:
            with self._detector_fence_cond:
                self._detector_power_off_fences = max(0, self._detector_power_off_fences - 1)
                self._power_remap_fences = max(0, self._power_remap_fences - 1)
                self._power_cond.notify_all()
                self._detector_fence_cond.notify_all()

    def check_power_mapping_change(self, previous_station, updated_station) -> bool:
        """Enforce the same output-state checks for file reload and live edits."""
        old_detector_power = _as_dict(_as_dict(previous_station.get("detector")).get("power"))
        new_detector_power = _as_dict(_as_dict(updated_station.get("detector")).get("power"))
        power_config_changed = any(
            previous_station.get(key) != updated_station.get(key)
            for key in ("devices", "power")
        ) or old_detector_power != new_detector_power
        if power_config_changed:
            self._power_remap_state_check(previous_station)
        return power_config_changed

    def apply_station_overrides(self, overrides: Mapping[str, Any] | None) -> None:
        """Apply dialog overrides to the live station (memory only, zero Qt).

        Cached detector / DMM / FX3 handles are released before reopening their resources.
        A changed power map closes the old driver's cached communication handles and clears the
        powered-on shadow cache without writing any output/setpoint. In hardware mode a remap
        is refused while the supply state is unknown/energized or another power op is active.
        """
        data = {str(key): value for key, value in dict(overrides or {}).items()}
        if not data:
            return
        with self.station_change_guard() as previous_station:
            updated_station = merge_station_overrides(previous_station, data)
            power_config_changed = self.check_power_mapping_change(previous_station, updated_station)
            stale_power_driver = None
            with self._power_io_lock:
                with self._lock:
                    if power_config_changed:
                        stale_power_driver = self._power_driver
                        self._power_driver = None
                        self._power_driver_checked = False
                        self._power_legacy = False
                        # Legacy bridge keeps its own station/enabled cache; never reuse it.
                        self._sdk = None
                        self._sdk_checked = False
                        self._sdk_error = ""
                        self._power.clear()
                        self._station_version += 1
                    self.station = updated_station
                # Modern PowerDriver.close() releases cached handles without changing outputs.
                # Keep it under the IO lock so no concurrent power operation can reuse the old map.
                if stale_power_driver is not None:
                    _release_driver(stale_power_driver)
            self._release_io_handles()
            with self._lock:
                if "detector_profile" in data:
                    # A new profile must be re-parsed (the shadow state belongs to the old one).
                    self._detector_profile = None
                    self._detector_profile_checked = False
                if "detector_port" in data:
                    self.runtime_vars["detector_port"] = _override_text(data.get("detector_port"))

    def _release_io_handles(self) -> None:
        """Release cached detector / DMM / FX3 handles without touching any power driver."""
        self.close_detector_serial()
        with self._lock:
            dmm = self._dmm_driver
            self._dmm_driver = None
            self._dmm_key = None
            blackbody = self._blackbody_driver
            self._blackbody_driver = None
            self._blackbody_key = None
            capture = self._fx3
            self._fx3 = None
            self._capture_info = {}
            self._capture.update({"opened": False})
        _release_driver(dmm)
        _release_driver(blackbody)
        _release_driver(capture)

    def _manual_power_confirmed(self) -> bool:
        """True only when the operator explicitly acknowledged a manual (no-PC-supply) setup."""
        with self._lock:
            if _as_bool(self.station.get("manual_power_confirmed"), False):
                return True
            detector = _as_dict(self.station.get("detector"))
        return _as_bool(detector.get("manual_power_confirmed"), False)

    # -- detector shadow profile (station ``detector.profile``) -------------
    def get_detector_profile(self) -> Any | None:
        """Lazily load the station detector profile shadow; ``None`` when unavailable.

        The profile object is session-scoped: the CC nodes pass it into
        ``DetectorDriver`` so a ``0x52`` field written by one node is still visible to the
        next one. ``reset_runtime_state()`` drops it on a project switch, and a missing
        profile model (older install) degrades to ``None`` instead of failing the run.
        """
        with self._lock:
            if self._detector_profile is not None:
                return self._detector_profile
            if self._detector_profile_checked:
                return None
            self._detector_profile_checked = True
        profile = self._load_detector_profile()
        with self._lock:
            if profile is not None:
                self._detector_profile = profile
            return profile

    def _load_detector_profile(self) -> Any | None:
        """Parse ``detector.profile`` through ``DetectorConfigProfile`` (never raises)."""
        section = self._section("detector")
        if not section:
            return None
        config = _resolved_section(section, self._station_dir(), _DETECTOR_PATH_KEYS)
        raw = str(config.get("profile") or "").strip()
        if not raw:
            return None
        factory = _detector_profile_class()
        if factory is None:
            return None
        path = Path(raw)
        last_error: Exception | None = None
        for name in ("from_jsonc_file", "from_jsonc", "load"):
            loader = getattr(factory, name, None)
            if not callable(loader):
                continue
            try:
                profile = loader(path)
            except Exception as exc:  # missing file / bad JSONC: keep the session running
                last_error = exc
                continue
            if profile is not None:
                return profile
        with self._lock:
            self.load_error = f"载入探测器配置失败: {last_error}"
        return None

    def list_detector_fields(self) -> list[dict[str, Any]]:
        """Describe the ``0x52`` configuration fields plus their session shadow values."""
        profile = self.get_detector_profile()
        specs = _profile_field_specs(profile)
        profile_values = _profile_field_values(profile)
        with self._lock:
            current = dict(self._detector_state.get("config_fields") or {})
        fields: list[dict[str, Any]] = []
        seen: set[str] = set()
        for spec in specs:
            field_id = str(spec.get("field_id") or "").strip()
            if not field_id or field_id in seen:
                continue
            seen.add(field_id)
            item = {"field_id": field_id}
            item.update({key: value for key, value in spec.items() if key != "field_id"})
            # Session shadow wins, then the profile's own current value, then the spec default.
            fallback = profile_values.get(field_id, item.get("value", item.get("default", "")))
            item["value"] = current.get(field_id, fallback)
            fields.append(item)
        for field_id, value in sorted(current.items()):
            if field_id not in seen:
                fields.append({"field_id": field_id, "value": value})
        return fields

    def detector_shadow_state(self) -> dict[str, Any]:
        """Defensive copy of the session detector shadow state (CC writes + ``0x52``)."""
        with self._lock:
            state = dict(self._detector_state)
            state["config_fields"] = dict(self._detector_state.get("config_fields") or {})
        return state

    def _capture_backend(self, params: dict[str, Any]) -> str:
        section = self._section("capture")
        return str(params.get("backend") or section.get("backend") or "").strip()

    def set_frame_callback(self, callback: Callable[[], None] | None) -> None:
        """Forward a coalesced frame-ready callback to the active/future FX3 capture."""
        with self._lock:
            self._frame_callback = callback
            fx3 = self._fx3
        setter = getattr(fx3, "set_frame_callback", None) if fx3 is not None else None
        if callable(setter):
            setter(callback)

    def _ensure_fx3(self, params: dict[str, Any]) -> Any | None:
        """Open (once) and return the live FX3 capture; ``None`` when the session simulates."""
        stale_fx3 = None
        with self._lock:
            existing = self._fx3
            if existing is not None:
                thread = getattr(existing, "_thread", None)
                dead = (
                    bool(getattr(existing, "_stopped", False))
                    or getattr(existing, "_fatal", None) is not None
                    or (thread is not None and not thread.is_alive())
                )
                if not dead:
                    return existing
                stale_fx3 = existing
                self._fx3 = None
                self._capture_info = {}
        if stale_fx3 is not None:
            _release_driver(stale_fx3)
        section = self._section("capture")
        replay_dir = str(
            params.get("replay_dir")
            or section.get("replay_dir")
            or os_environ("IR_RAW_REPLAY_DIR")
            or ""
        ).strip()
        if replay_dir:
            replay_factory = _driver_class(self._drivers(), "RawReplayLiveCapture")
            if replay_factory is not None:
                try:
                    capture = replay_factory(
                        _resolve_path_string(replay_dir, self._station_dir()),
                        width=_as_channel(section.get("width"), 640),
                        height=_as_channel(section.get("height"), 512),
                        fps=_as_float(params.get("fps", section.get("replay_fps")), 50.0),
                    )
                    with self._lock:
                        callback = self._frame_callback
                    setter = getattr(capture, "set_frame_callback", None)
                    if callable(setter) and callback is not None:
                        setter(callback)
                    info = _reading_dict(capture.open())
                except Exception as exc:
                    self._fx3 = None
                    raise RuntimeError(f"打开原始帧回放失败: {exc}") from exc
                self._apply_capture_polarity(capture)
                with self._lock:
                    self._fx3 = capture
                    self._capture_info = info
                return capture
        factory = _driver_class(self._drivers(), "Fx3LiveCapture")
        if factory is None:
            return None
        section = self._section("capture")
        config = _resolved_section(section, self._station_dir(), _CAPTURE_PATH_KEYS)
        backend = self._capture_backend(params)
        def _open_capture(cfg: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
            if backend:
                cap = factory(cfg, self._sdk_prefix(), backend=backend)
            else:
                cap = factory(cfg, self._sdk_prefix())
            with self._lock:
                callback = self._frame_callback
            setter = getattr(cap, "set_frame_callback", None)
            if callable(setter) and callback is not None:
                setter(callback)
            opener = getattr(cap, "open", None)
            return cap, (_reading_dict(opener()) if callable(opener) else {})

        try:
            capture, info = _open_capture(config)
        except Exception as exc:
            # If the station's pinned USB device path changed (e.g. different USB port or
            # PID_00F9 <-> PID_00F8 after FX3 firmware re-flash), retry once with the friendly name.
            pinned = str(config.get("name") or "")
            fallback_name = str(params.get("name") or "FX3").strip() or "FX3"
            if (
                "DirectShow camera not found" in str(exc)
                and pinned.startswith("\\\\?\\")
                and fallback_name != pinned
            ):
                try:
                    capture, info = _open_capture({**config, "name": fallback_name})
                except Exception as retry_exc:
                    self._fx3 = None
                    raise RuntimeError(f"打开采集设备失败: {retry_exc}") from retry_exc
            else:
                self._fx3 = None
                raise RuntimeError(f"打开采集设备失败: {exc}") from exc
        self._apply_capture_polarity(capture)
        with self._lock:
            self._fx3 = capture
            self._capture_info = info
        return capture

    def _apply_capture_polarity(self, capture: Any) -> None:
        """Push the session's pixel polarity into a freshly opened capture.

        The session owns ``pixels_inverted``; the capture only pre-inverts its display pool
        accordingly, so no frame is ever inverted twice or left in the wrong orientation.
        """
        setter = getattr(capture, "set_pixels_inverted", None)
        if callable(setter):
            try:
                setter(bool(self._pixels_inverted))
            except Exception:
                pass
            return
        descriptor = getattr(type(capture), "pixels_inverted", None)
        if isinstance(descriptor, property) and descriptor.fset is not None:
            try:
                capture.pixels_inverted = bool(self._pixels_inverted)  # type: ignore[attr-defined]
            except Exception:
                pass

    def _resolve_visa_resource(self, params: dict[str, Any]) -> str:
        """Explicit param -> project resource address -> station dmm section -> auto-discover."""
        explicit = str(params.get("visa_resource") or "").strip()
        if explicit:
            return explicit
        meta = self.resource_meta.get(str(params.get("resource_id") or "")) or {}
        merged = _as_dict(meta.get("params"))
        for key in ("address", "visa_resource", "visa"):
            value = str(merged.get(key) or params.get(key) or "").strip()
            if value:
                return value
        section = self._section("dmm")
        for key in ("visa_resource", "address", "resource"):
            value = str(section.get(key) or "").strip()
            if value:
                return value
        return ""

    def _ensure_dmm(self, params: dict[str, Any]) -> Any | None:
        """Return the cached ``VisaDmmDriver`` (auto-discovering ``USB*::INSTR``)."""
        section = self._section("dmm")
        if section.get("enabled") is False:
            raise RuntimeError("万用表未接入")
        factory = _driver_class(self._drivers(), "VisaDmmDriver")
        if factory is None:
            return None
        visa = self._resolve_visa_resource(params)
        if section.get("kind") == "scpi" and not visa:
            raise RuntimeError("通用 SCPI 万用表需要指定 VISA 地址")
        timeout_ms = int(_as_float(params.get("timeout_ms", section.get("timeout_ms")), 3000))
        key = (visa, timeout_ms)
        with self._lock:
            if self._dmm_driver is not None and self._dmm_key == key:
                return self._dmm_driver
            previous = self._dmm_driver
            self._dmm_driver = None
            self._dmm_key = None
        _release_driver(previous)
        driver = factory(visa_resource=visa, timeout_ms=timeout_ms)
        with self._lock:
            self._dmm_driver = driver
            self._dmm_key = key
        return driver

    # -- helpers -----------------------------------------------------------
    def _section(self, name: str) -> dict[str, Any]:
        return _as_dict(self.station.get(name))

    def _power_section(self) -> dict[str, Any]:
        return self._section("power")

    def _channel(self, params: dict[str, Any]) -> int:
        return int(self._resolve_power_target(params)["channel"])

    def _power_state(
        self, channel: int, params: dict[str, Any] | None = None, *, device_id: str = ""
    ) -> dict[str, Any]:
        key = (self._station_version, device_id, channel)
        state = self._power.get(key)
        if state is None:
            defaults = self._power_section()
            if params is not None:
                role_cfg = _as_dict(defaults.get(self._power_role(params)))
                if role_cfg:
                    defaults = {**defaults, **role_cfg}
            state = {
                "setpoint_v": _optional_float(defaults.get("voltage_v")),
                "current_limit_a": _optional_float(defaults.get("current_limit_a")),
                "enabled": False,
                "voltage_v": 0.0,
                "current_a": 0.0,
            }
            self._power[key] = state
        return state

    def _load_current(self, params: dict[str, Any]) -> float:
        return _as_float(
            params.get("load_current_a", self._power_section().get("load_current_a")), 0.35
        )

    # -- power -------------------------------------------------------------
    def power_set_output(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Switch a power channel on/off through ``PowerDriver`` (keeping explicit setpoints)."""
        with self._power_operation("电源输出操作"):
            return self._power_set_output(ctx, params)

    def _power_set_output(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_power_target(params)
        channel = int(target["channel"])
        device_id = str(target["device_id"])
        enabled = bool(params.get("enabled", True))
        voltage_raw = params.get("voltage_v", None)
        limit_raw = params.get("current_limit_a", None)
        with self._lock:
            state = self._power_state(channel, params, device_id=device_id)
            state["confirmed"] = False
            voltage = (
                state["setpoint_v"]
                if voltage_raw is None
                else _optional_float(voltage_raw)
            )
            limit = (
                state["current_limit_a"]
                if limit_raw is None
                else _optional_float(limit_raw)
            )
        fenced_detector_off = not enabled and self._is_detector_power_role(params)
        fence_cm: Any = nullcontext()
        try:
            if fenced_detector_off:
                # Q2 Option A: atomically block new detector serial ops AND drain any already-
                # admitted op (including lazy first driver creation / detector.init) to 0
                # BEFORE reading _detector_driver, closing handles, and cutting power.
                with self._detector_fence_cond:
                    self._detector_power_off_fences += 1
                    while self._detector_active_ops > 0:
                        self._detector_fence_cond.wait()
                    det_driver = self._detector_driver
                fence_factory = getattr(det_driver, "power_off_fence", None) if det_driver is not None else None
                if callable(fence_factory):
                    fence_cm = fence_factory()
                else:
                    self._release_detector_session()
            with fence_cm:
                driver = self._ensure_power_driver() if self.mode == "hardware" else None
                if driver is not None and not self._power_legacy:
                    config = target["config"]
                    kind = self._power_kind(driver, config)
                    command: dict[str, Any] = {"enabled": enabled}
                    # Only IT6332A accepts V/I, and only with an explicit complete pair.
                    if enabled and kind in _SETPOINT_POWER_KINDS:
                        has_voltage = voltage is not None
                        has_limit = limit is not None
                        if has_voltage != has_limit:
                            raise ValueError(
                                "it6332a requires voltage_v and current_limit_a together"
                            )
                        if has_voltage:
                            command["voltage_v"] = voltage
                            command["current_limit_a"] = limit
                    try:
                        with self._power_io_lock:
                            result = driver.set_output(config, channel, **command)
                    except Exception as exc:
                        raise RuntimeError(f"电源输出控制失败 (通道 {channel}): {exc}") from exc
                    if enabled and limit is not None:
                        fallback_a = min(limit, self._load_current(params))
                    elif enabled and kind in _OUTPUT_ONLY_POWER_KINDS:
                        fallback_a = self._load_current(params)
                    else:
                        fallback_a = 0.0
                    outputs = _power_outputs(
                        result,
                        enabled=enabled,
                        voltage=voltage,
                        limit=limit,
                        channel=channel,
                        fallback_current=fallback_a,
                    )
                elif driver is not None:
                    kind = str(target["kind"] or "")
                    if not kind:
                        kind = self._power_kind(driver, target["config"])
                    if kind not in _POWER_KINDS:
                        raise ValueError(f"电源设备型号不支持或未知：{kind or '空'}")
                    legacy_voltage = voltage
                    legacy_limit = limit
                    if enabled and kind in _SETPOINT_POWER_KINDS:
                        if (voltage is None) != (limit is None):
                            raise ValueError(
                                "it6332a requires voltage_v and current_limit_a together"
                            )
                    elif kind in _OUTPUT_ONLY_POWER_KINDS:
                        legacy_voltage = None
                        legacy_limit = None
                    try:
                        # Legacy frozen bridge decides the kind itself and never writes
                        # V/I for DP100/UDP6730 (switch-only bridges).
                        outputs = driver.power_set_output(
                            channel, enabled, legacy_voltage, legacy_limit
                        )
                    except Exception as exc:
                        raise RuntimeError(f"电源输出控制失败 (通道 {channel}): {exc}") from exc
                else:
                    # A station-backed real run must never fake a power transition.
                    self._require_real_hardware("电源")
                    if enabled and limit is not None:
                        measured_a = min(limit, self._load_current(params))
                    else:
                        measured_a = 0.0
                    outputs = {
                        "output_enabled": enabled,
                        "voltage_v": voltage if enabled and voltage is not None else 0.0,
                        "current_a": measured_a,
                        "setpoint_v": voltage,
                        "current_limit_a": limit,
                        "channel": channel,
                    }
                if outputs.get("output_enabled") != enabled:
                    raise RuntimeError(f"电源通道 {channel} 输出状态与命令不符")
        except CriticalFaultError:
            raise
        except RuntimeError as exc:
            if fenced_detector_off:
                # Safety-critical: the detector supply could not be cut.
                raise CriticalFaultError(f"探测器断电失败，已中止后续流程: {exc}") from exc
            raise
        except Exception as exc:
            if fenced_detector_off:
                raise CriticalFaultError(f"探测器断电失败，已中止后续流程: {exc}") from exc
            raise RuntimeError(f"电源输出控制失败 (通道 {channel}): {exc}") from exc
        finally:
            if fenced_detector_off:
                with self._detector_fence_cond:
                    self._detector_power_off_fences = max(0, self._detector_power_off_fences - 1)
                    self._detector_fence_cond.notify_all()
        with self._lock:
            state = self._power_state(channel, params, device_id=device_id)
            state.update(
                {
                    "setpoint_v": voltage,
                    "current_limit_a": limit,
                    "enabled": enabled,
                    "confirmed": True,
                    "voltage_v": outputs["voltage_v"],
                    "current_a": outputs["current_a"],
                }
            )
            self._power[(self._station_version, device_id, channel)] = state
            stale_fx3 = None
            if not enabled and self._power_role(params) == "detector" and self._fx3 is not None:
                # Detector power was cut: release the FX3 DirectShow handle so it cannot stay
                # wedged on a dead USB/video stream when the detector powers back on.
                stale_fx3 = self._fx3
                self._fx3 = None
                self._capture_info = {}
                self._capture.update({"opened": False})
        if stale_fx3 is not None:
            _release_driver(stale_fx3)
        return outputs

    def power_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Read the actual voltage/current/output state of one power channel."""
        with self._power_operation("电源读数操作"):
            return self._power_read(ctx, params)

    def _power_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_power_target(params)
        channel = int(target["channel"])
        device_id = str(target["device_id"])
        driver = self._ensure_power_driver() if self.mode == "hardware" else None
        if driver is not None and not self._power_legacy:
            config = target["config"]
            try:
                with self._power_io_lock:
                    result = driver.read(config, channel)
            except Exception as exc:
                raise RuntimeError(f"电源读数失败 (通道 {channel}): {exc}") from exc
            with self._lock:
                state = self._power_state(channel, params, device_id=device_id)
            outputs = _power_outputs(
                result,
                enabled=bool(state.get("enabled")),
                voltage=state["setpoint_v"],
                limit=state["current_limit_a"],
                channel=channel,
                fallback_current=state["current_a"],
            )
            with self._lock:
                state.update(
                    {
                        "confirmed": _reading_value(result, ("output_enabled", "enabled", "output", "on"), None) is not None,
                        "enabled": bool(outputs.get("output_enabled", state.get("enabled"))),
                        "voltage_v": outputs["voltage_v"],
                        "current_a": outputs["current_a"],
                    }
                )
            return outputs
        if driver is not None:
            try:
                return driver.power_read(channel)
            except Exception as exc:
                raise RuntimeError(f"电源读数失败 (通道 {channel}): {exc}") from exc
        # Real mode: no simulated readback after a missing driver.
        self._require_real_hardware("电源")
        with self._lock:
            state = self._power_state(channel, params, device_id=device_id)
            enabled = bool(state.get("enabled"))
            v_val = state["setpoint_v"] if enabled and state["setpoint_v"] is not None else 0.0
            a_val = state["current_a"] if enabled else 0.0
            return {
                "output_enabled": enabled,
                "voltage_v": v_val,
                "current_a": a_val,
                "power_w": round(v_val * a_val, 4),
                "setpoint_v": state["setpoint_v"],
                "current_limit_a": state["current_limit_a"],
                "channel": channel,
            }

    def power_status(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Read-only power confirmation for long tests; **never** powers anything on.

        Uses ``PowerDriver.read`` (a pure readback) when available. The legacy frozen
        bridge has no stand-alone read call, so it is never touched here: its cached
        state is reported with ``source="cache"`` instead of issuing an output switch.
        Returns ``{output_enabled, enabled, voltage_v, current_a, setpoint_v,
        current_limit_a, channel, source}``.
        """
        params = dict(params or {})
        with self._power_operation("电源只读确认"):
            return self._power_status(params)

    def _power_status(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        target = self._resolve_power_target(params)
        channel = int(target["channel"])
        device_id = str(target["device_id"])
        driver = self._ensure_power_driver() if self.mode == "hardware" else None
        if driver is not None and not self._power_legacy:
            config = target["config"]
            try:
                with self._power_io_lock:
                    result = driver.read(config, channel)
            except Exception as exc:
                raise RuntimeError(f"电源只读确认失败 (通道 {channel}): {exc}") from exc
            with self._lock:
                state = self._power_state(channel, params, device_id=device_id)
            outputs = _power_outputs(
                result,
                enabled=bool(state.get("enabled")),
                voltage=state["setpoint_v"],
                limit=state["current_limit_a"],
                channel=channel,
                fallback_current=state["current_a"],
            )
            with self._lock:
                state.update(
                    {
                        "confirmed": _reading_value(result, ("output_enabled", "enabled", "output", "on"), None) is not None,
                        "enabled": bool(outputs.get("output_enabled", state.get("enabled"))),
                        "voltage_v": outputs["voltage_v"],
                        "current_a": outputs["current_a"],
                    }
                )
            return {
                **outputs,
                "output_enabled": bool(outputs.get("output_enabled", state.get("enabled"))),
                "enabled": bool(outputs.get("output_enabled", state.get("enabled"))),
                "source": "driver",
            }
        # No read-only path exists on the legacy bridge: report the cached state instead of
        # issuing ``IR_SetPowerOutput`` (and never power the channel on).
        with self._lock:
            state = self._power_state(channel, params, device_id=device_id)
            enabled = bool(state.get("enabled"))
            return {
                "output_enabled": enabled,
                "enabled": enabled,
                "voltage_v": state["voltage_v"] if enabled else 0.0,
                "current_a": state["current_a"] if enabled else 0.0,
                "setpoint_v": state["setpoint_v"],
                "current_limit_a": state["current_limit_a"],
                "channel": channel,
                "source": "cache",
            }
    # -- blackbody / dmm ---------------------------------------------------
    def _ensure_python_blackbody(self, params: dict[str, Any]) -> Any | None:
        """Create a Python blackbody driver for a supported station endpoint."""
        section = dict(self._section("blackbody"))
        if section.get("enabled") is False:
            raise RuntimeError("黑体未接入，请在工位配置中选择黑体")
        kind = str(params.get("driver") or section.get("driver") or section.get("kind") or "").strip().lower()
        if kind not in _PYTHON_BLACKBODY_KINDS:
            return None
        connection = dict(_as_dict(section.get("connection")))
        timeout_s = max(0.2, _as_float(params.get("timeout_s") or connection.get("timeout_s"), 2.0))
        if kind == "sr800n":
            udp = "udp_port" in connection
            host = str(connection.get("host") or "").strip() if udp else ""
            if udp and (not host or connection.get("port")):
                raise ValueError("SR800N UDP 配置无效")
            port = "" if udp else str(params.get("port") or connection.get("port") or section.get("location") or "").strip()
            udp_port = int(connection.get("udp_port", 5200))
            head = int(_as_float(params.get("head") if "head" in params else connection.get("head"), -1))
            baud_rate = int(_as_float(connection.get("baud_rate") or connection.get("baudrate"), 115200))
            key: tuple[Any, ...] = ("sr800n", port, head, baud_rate, host, udp_port, timeout_s)
            with self._lock:
                if self._blackbody_driver is not None and self._blackbody_key == key:
                    return self._blackbody_driver
                previous = self._blackbody_driver
                self._blackbody_driver = None
                self._blackbody_key = None
            _release_driver(previous)
            from ir_test_runner.blackbody_drivers import Sr800nBlackbodyDriver

            driver = Sr800nBlackbodyDriver(
                port, udp_host=host, udp_port=udp_port,
                head=head,
                baud_rate=baud_rate,
                timeout_s=timeout_s,
            )
        else:
            host = str(params.get("host") or connection.get("host") or "").strip()
            raw_port = params.get("tcp_port") or params.get("port") or connection.get("tcp_port") or connection.get("port") or 2101
            tcp_port = int(_as_float(raw_port, 2101))
            key = (kind, host, tcp_port)
            if kind == "dcn1000":
                key += (timeout_s, json.dumps(connection, sort_keys=True))
            with self._lock:
                if self._blackbody_driver is not None and self._blackbody_key == key:
                    return self._blackbody_driver
                previous = self._blackbody_driver
                self._blackbody_driver = None
                self._blackbody_key = None
            _release_driver(previous)
            from ir_test_runner.blackbody_drivers import Arui200BlackbodyDriver, Dcn1000TcpDriver

            if kind == "dcn1000":
                driver = Dcn1000TcpDriver(
                    host, port=tcp_port, timeout_s=timeout_s, head=int(connection.get("head", 0)),
                    expected_head_serial=connection.get("expected_head_serial", ""),
                    min_temp_c=float(connection.get("min_setpoint_c", -5)),
                    max_temp_c=float(connection.get("max_setpoint_c", 100)),
                )
            else:
                driver = Arui200BlackbodyDriver(host, port=tcp_port, timeout_s=timeout_s)
        with self._lock:
            self._blackbody_driver = driver
            self._blackbody_key = key
        return driver

    def blackbody_wait_stable(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Set the blackbody target temperature and wait for a stable window."""
        with self._lock:
            target = _as_float(params.get("target_c"), self._blackbody["target_c"])
            tolerance = _as_float(params.get("tolerance_c"), 0.1)
            window = int(_as_float(params.get("stable_window_ms"), 3000))
            timeout = int(_as_float(params.get("timeout_ms"), 60000))
        cancel_ev = None
        if ctx is not None:
            getter = getattr(ctx, "cancel_event", None)
            if callable(getter):
                cancel_ev = getter()
        py_driver = self._ensure_python_blackbody(params) if self.mode == "hardware" else None
        if py_driver is not None:
            try:
                outputs = py_driver.wait_stable(
                    target,
                    tolerance,
                    window,
                    timeout,
                    cancel_event=cancel_ev,
                )
            except Exception as exc:
                raise RuntimeError(f"黑体控温失败 (目标 {target:g}℃): {exc}") from exc
        else:
            sdk = self._ensure_sdk() if self.mode == "hardware" else None
            if sdk is not None:
                try:
                    outputs = sdk.blackbody_wait_stable(target, tolerance, window, timeout)
                except Exception as exc:
                    raise RuntimeError(f"黑体控温失败 (目标 {target:g}℃): {exc}") from exc
            else:
                self._require_real_hardware("黑体")
                outputs = {
                    "actual_c": target,
                    "setpoint_c": target,
                    "target_readback_c": target,
                    "stable": True,
                }
        with self._lock:
            self._blackbody.update(
                {"target_c": target, "actual_c": outputs["actual_c"], "stable": bool(outputs["stable"])}
            )
        return outputs

    def chamber_command(self, params: dict[str, Any]) -> dict[str, Any]:
        """Bridge hook used by ``instrument_modules`` for chamber operations.

        This session has no real chamber controller. In a real run it must refuse instead
        of silently mutating the simulated ``_ws_chamber`` cache; simulation returns an
        empty reply so the in-memory chamber state keeps working.
        """
        self._require_real_hardware("温箱")
        return {}

    def dmm_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Read DMM6500 through the selected serial SDK or VISA transport."""
        mode = str(params.get("mode") or "dcv")
        dmm_section = self._section("dmm")
        if self.mode == "hardware":
            if dmm_section.get("enabled") is False:
                raise RuntimeError("万用表未接入，请在工位配置中选择万用表")
            conn = _as_dict(dmm_section.get("connection"))
            if dmm_section.get("transport") == "serial" or (isinstance(conn.get("port"), str) and not conn.get("host")):
                if not conn.get("port") or conn.get("host"):
                    raise RuntimeError("DMM6500 串口配置无效")
                sdk = self._ensure_sdk()
                if sdk is None:
                    raise RuntimeError("DMM6500 串口需要工位 SDK")
                outputs = _dmm_outputs(sdk.dmm_read(mode), mode, str(conn["port"]))
                with self._lock:
                    self._dmm_last = dict(outputs)
                return outputs
            driver = self._ensure_dmm(params)
            if driver is not None:
                visa = self._resolve_visa_resource(params)
                try:
                    result = driver.read(mode=mode)
                except Exception as exc:
                    target = visa or "自动发现 USB*::INSTR"
                    raise RuntimeError(f"万用表读数失败 ({target}): {exc}") from exc
                outputs = _dmm_outputs(result, mode, visa)
            else:
                if dmm_section.get("kind") == "scpi":
                    raise RuntimeError("通用 SCPI 万用表需要 VISA 驱动")
                outputs = self._dmm_legacy_read(params, mode, dmm_section)
        else:
            outputs = self._simulated_dmm(params)
        with self._lock:
            self._dmm_last = dict(outputs)
        return outputs

    def _dmm_legacy_read(
        self, params: dict[str, Any], mode: str, dmm_section: dict[str, Any]
    ) -> dict[str, Any]:
        """Legacy frozen-SDK / pyvisa path used when ``hardware_drivers`` is unavailable."""
        try:
            sdk = self._ensure_sdk()
        except RuntimeError:
            # A missing SDK is fatal for SDK-only devices but a VISA DMM is still a real
            # (non-simulated) measurement path.
            sdk = None
        if sdk is not None and dmm_section:
            try:
                return sdk.dmm_read(mode)
            except Exception as exc:
                raise RuntimeError(f"万用表读数失败: {exc}") from exc
        visa = self._resolve_visa_resource(params)
        if visa:
            value = self._visa_read(visa, mode, params)
            normalized, unit = _DMM_MODE_UNITS.get(mode, _DMM_MODE_UNITS["dcv"])
            return {
                "value": value,
                "voltage_v": value,
                "mode": normalized,
                "unit": unit,
                "valid": True,
                "resource": visa,
            }
        raise RuntimeError(
            "万用表读数失败：工位未配置 VISA 资源，且硬件模式下不做仿真回退"
        )

    def _simulated_dmm(self, params: dict[str, Any]) -> dict[str, Any]:
        dmm_section = self._section("dmm")
        source = _as_dict(dmm_section.get("source"))
        channel = _as_channel(source.get("channel", dmm_section.get("source_channel")), 1)
        scale = _as_float(dmm_section.get("scale"), 1.0)
        offset = _as_float(dmm_section.get("offset"), 0.0)
        with self._lock:
            state = None
            for (_version, _device_id, key_channel), cached in self._power.items():
                if key_channel == channel:
                    state = cached
                    break
            enabled = bool(state is not None and state.get("enabled"))
            if source:
                raw = float(state["voltage_v"]) if enabled and state is not None else 0.0
            elif state is not None and enabled:
                raw = float(state["voltage_v"])
            else:
                raw = 3.3012
        value = raw * scale + offset
        return {"value": value, "voltage_v": value, "mode": "dcv", "unit": "V", "valid": True}

    def _visa_read(self, visa: str, mode: str, params: dict[str, Any]) -> float:
        try:
            import pyvisa
        except Exception as exc:  # pragma: no cover - pyvisa is optional
            raise RuntimeError(f"未安装 pyvisa，无法读取万用表 {visa}: {exc}") from exc
        commands = {
            "dcv": "MEASure:VOLTage:DC?",
            "dci": "MEASure:CURRent:DC?",
            "res": "MEASure:RESistance?",
            "diode": "MEASure:DIODe?",
            "any": "MEASure:VOLTage:DC?",
        }
        command = commands.get(mode, commands["dcv"])
        timeout_ms = int(_as_float(params.get("timeout_ms"), 5000))
        try:  # pragma: no cover - requires physical VISA hardware
            manager = pyvisa.ResourceManager()
            instrument = manager.open_resource(visa)
            try:
                instrument.timeout = timeout_ms
                return float(str(instrument.query(command)).strip())
            finally:
                instrument.close()
                close = getattr(manager, "close", None)
                if callable(close):
                    close()
        except Exception as exc:
            raise RuntimeError(f"万用表读数失败 ({visa}): {exc}") from exc

    # -- detector / capture ------------------------------------------------
    @contextmanager
    def _admit_detector_op(self, message: str) -> Any:
        """Atomically admit one detector serial op unless power-off is active."""
        with self._detector_fence_cond:
            if self._detector_power_off_fences > 0:
                raise RuntimeError(message)
            self._detector_active_ops += 1
        try:
            yield
        finally:
            with self._detector_fence_cond:
                self._detector_active_ops = max(0, self._detector_active_ops - 1)
                if self._detector_active_ops == 0:
                    self._detector_fence_cond.notify_all()

    def _shared_power_gate(self, config: dict[str, Any]) -> Callable[[], bool] | None:
        """Reuse telemetry's device handle for each detector register interlock."""
        with self._lock:
            driver = self._power_driver
        power = _as_dict(config.get("power"))
        if driver is None or self._power_legacy or not power.get("connection"):
            return None
        channel = _as_channel(power.get("channel"), 1)

        def ready() -> bool:
            with self._power_io_lock:
                reading = _reading_dict(driver.read(power, channel))
            if not reading.get("output_enabled", False):
                raise RuntimeError(
                    "detector supply output is not enabled; refusing to write detector registers"
                )
            return True

        return ready

    def detector_init(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Initialise the detector through ``DetectorDriver`` (no inline power gate)."""
        section = self._section("detector")
        integration_us = int(_as_float(params.get("integration_us"), 5000))
        frame_hz = int(_as_float(params.get("frame_hz"), 50))
        outputs: dict[str, Any] = {
            "ack_ok": True,
            "connected": True,
            "integration_us": integration_us,
            "frame_hz": frame_hz,
            "boot_wait_ms": int(_as_float(section.get("boot_wait_ms"), 0)),
            "mode": self.mode,
        }
        if self.mode == "hardware":
            with self._admit_detector_op("探测器正在断电，拒绝执行探测器初始化"):
                driver = self._ensure_detector_driver()
                if driver is not None:
                    base = self._station_dir()
                    config = self._resolved_detector_cfg(runtime=False)
                    sdk_dll = self._hardware_dll()
                    if sdk_dll is None:
                        config.setdefault("sdk_prefix", self._sdk_prefix())
                    kwargs: dict[str, Any] = {
                        "integration_us": integration_us,
                        "frame_hz": frame_hz,
                    }
                    if sdk_dll is not None:
                        kwargs["sdk_dll_path"] = str(sdk_dll)
                    try:
                        gate = self._shared_power_gate(config)
                        if gate is not None:
                            kwargs.update(_adapt_kwargs(driver.init_detector, {"power_ready": gate}))
                        result = driver.init_detector(config, str(base) if base else "", **kwargs)
                    except Exception as exc:
                        raise RuntimeError(f"探测器初始化失败: {exc}") from exc
                    for key, value in _reading_dict(result).items():
                        if isinstance(key, str) and key != "mode":
                            outputs[key] = value
                    outputs["mode"] = self.mode
                else:
                    sdk = self._ensure_sdk()
                    kind = str(
                        section.get("sdk_kind") or section.get("kind") or ""
                    ).strip().lower()
                    if sdk is not None and section and kind in _SDK_DEVICE_KINDS:
                        try:
                            sdk.ping("detector", kind)
                        except Exception as exc:
                            raise RuntimeError(f"探测器初始化失败: {exc}") from exc
                    else:
                        # Real mode: never report `ack_ok=True` without a real init path.
                        self._require_real_hardware("探测器")
        return outputs

    # -- detector CC protocol (0x52) ---------------------------------------
    def _detector_cc_target(self) -> Any | None:
        """Driver that owns the CC writes; ``None`` selects the simulation shadow path."""
        if not self.has_hardware or not self._section("detector"):
            return None
        driver = self._ensure_detector_driver()
        if driver is None:
            # Real mode: never fake a register ACK through the shadow profile.
            self._require_real_hardware("探测器驱动")
        return driver

    def _resolved_detector_cfg(self, *, runtime: bool = True) -> dict[str, Any]:
        """Station ``detector`` block with its supply interlock binding attached.

        Workbench ``station.local.json`` (and the Stage 5 ``station.json`` layout) keeps the
        detector supply at **root** ``power.detector``, not inside ``detector.power``. A
        detector block without an explicit ``power`` key therefore inherits that resolved
        section: handing the driver a ``detector_cfg`` with ``power = None`` would let it
        fall back to the ACK-only gate and write registers with the supply switched off.
        An explicit ``detector.power`` always wins (station-specific override).
        """
        base = self._station_dir()
        config = _resolved_section(self._section("detector"), base, _DETECTOR_PATH_KEYS)
        if not _as_dict(config.get("power")):
            detector_power = _as_dict(self._section("power").get("detector"))
            if detector_power:
                channel = _as_channel(detector_power.get("channel"), 1)
                resolved_power = self._power_device_cfg({"role": "detector"}, channel)
                config["power"] = resolved_power or _resolved_section(
                    detector_power, base, _POWER_PATH_KEYS
                )
        if self._hardware_dll() is None:
            config.setdefault("sdk_prefix", self._sdk_prefix())
        if not runtime:
            return config
        # Runtime CC writes target an already-booted detector; cold-boot delays
        # (e.g. station ``boot_wait_ms=4000`` + default ``serial_settle_ms=1000``)
        # belong to ``detector.init`` only, not live ``set_integration_time`` clicks.
        config["boot_wait_ms"] = 0
        config["serial_settle_ms"] = _as_int(config.get("cc_settle_ms"), 0)
        return config

    def _detector_cc_send(
        self,
        action: str,
        kwargs: dict[str, Any],
        fallback: dict[str, Any] | None = None,
        on_sim: Callable[[Any], None] | None = None,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        """Run one CC write and return ``(mode, writes, driver_detail)``.

        Hardware: the resolved parameters are handed to ``DetectorDriver.<action>`` together
        with the merged station detector block (supply interlock included) and the session's
        shadow ``profile`` so a ``0x52`` update persists across nodes. A run whose detector
        supply binding cannot be resolved is refused **before** the driver is touched.
        Simulation: nothing is sent; ``on_sim`` may validate/mutate the shadow profile, and
        the resolved parameter list is reported as the write plan.
        """
        report = dict(fallback if fallback is not None else kwargs)
        with self._admit_detector_op("探测器正在断电，拒绝下发探测器寄存器指令"):
            driver = self._detector_cc_target()
            if driver is None:
                if on_sim is not None:
                    on_sim(self.get_detector_profile())
                return "sim", [{"field": name, "value": value} for name, value in report.items()], {}
            method = getattr(driver, action, None)
            if not callable(method):
                raise RuntimeError(f"探测器驱动不支持 {action}，请升级硬件驱动包")
            detector_cfg = self._resolved_detector_cfg()
            manual_power = False
            if not _as_dict(detector_cfg.get("power")):
                # No detector supply binding: the driver would ACK without any readback gate.
                # The single documented exception is an explicit operator acknowledgement of a
                # purely manual DC supply (no programmable rail at all). It is auditable on the
                # station (``manual_power_confirmed``) and reported as ``manual_confirmed``.
                if not self._manual_power_confirmed():
                    raise RuntimeError("未配置探测器供电联锁，拒绝下发探测器寄存器指令")
                manual_power = True
            base = self._station_dir()
            sdk_dll = self._hardware_dll()
            candidates: dict[str, Any] = {
                "detector_cfg": detector_cfg,
                "station_dir": str(base) if base else "",
                **kwargs,
                # The session profile is reused so the driver's shadow ``0x52`` blob persists.
                "profile": self.get_detector_profile(),
                # Forward-compatible hardening: a driver that understands it must never fall
                # back to the "no supply bound" ACK-only gate — unless the operator explicitly
                # confirmed the manual supply, in which case the injected gate below is used.
                "require_power_interlock": not manual_power,
            }
            if manual_power:
                # Authority is the operator's acknowledgement, not a synthesized reading.
                candidates["power_ready"] = lambda: True
            if sdk_dll is not None:
                candidates["sdk_dll_path"] = str(sdk_dll)
            gate = self._shared_power_gate(detector_cfg)
            if gate is not None:
                candidates["power_ready"] = gate
            call_kwargs = _adapt_kwargs(method, candidates)
            try:
                detail = _reading_dict(method(**call_kwargs))
            except Exception as exc:
                raise RuntimeError(f"探测器 CC 指令 {action} 失败: {exc}") from exc
            if manual_power:
                # Explicit, auditable metadata: this write had no programmable supply gate.
                detail = {**detail, "power_interlock": "manual_confirmed"}
            return "hardware", _writes_from_detail(detail, report), detail

    def _remember_detector(
        self,
        updates: dict[str, Any],
        *,
        fields: dict[str, str] | None = None,
        profile_values: dict[str, Any] | None = None,
        apply_profile: bool = True,
    ) -> None:
        """Merge one CC write into the shadow profile, session state and runtime vars.

        ``apply_profile`` is ``False`` on the hardware path: there the driver received the
        profile object and owns the shadow mutation, so re-applying it here would duplicate
        the write. Simulation has no driver, so the session keeps the shadow itself.
        """
        if apply_profile:
            _profile_apply(self.get_detector_profile(), dict(profile_values or updates))
        with self._lock:
            self._detector_state.update(updates)
            if fields:
                merged = dict(self._detector_state.get("config_fields") or {})
                merged.update(fields)
                self._detector_state["config_fields"] = merged
            self.runtime_vars.update(updates)

    @staticmethod
    def _interlock_metadata(detail: Mapping[str, Any]) -> dict[str, Any]:
        """``power_interlock`` marker when the manual-supply exemption allowed this write."""
        value = _override_text(_as_dict(detail).get("power_interlock"))
        return {"power_interlock": value} if value else {}

    @staticmethod
    def _require_ack(action: str, mode: str, detail: dict[str, Any]) -> None:
        """Refuse to advance the shadow state when the detector did not acknowledge."""
        if mode != "hardware":
            return
        if not detail.get("ack_ok", False):
            raise RuntimeError(
                f"探测器 CC 指令 {action} 未收到 ACK（ack_ok=False），影子配置未更新"
            )

    def _refresh_detector_fields_from_profile(self, profile: Any) -> None:
        """Mirror the profile's current ``0x52`` field values into the session shadow state."""
        reader = getattr(profile, "list_fields", None) if profile is not None else None
        if not callable(reader):
            return
        try:
            entries = reader()
        except Exception:
            return
        if not isinstance(entries, (list, tuple)):
            return
        values: dict[str, str] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            field_id = str(entry.get("field_id") or entry.get("id") or "").strip()
            if not field_id:
                continue
            for key in ("current_int", "current_bits", "value"):
                if entry.get(key) not in (None, ""):
                    values[field_id] = str(entry[key])
                    break
        if not values:
            return
        # Canonical profile keys replace any stale case-variant aliases (e.g. ``ITR`` vs ``itr``).
        canonical_ci = {key.casefold(): key for key in values}
        with self._lock:
            existing = dict(self._detector_state.get("config_fields") or {})
            cleaned = {
                k: v for k, v in existing.items() if k.casefold() not in canonical_ci
            }
            cleaned.update(values)
            self._detector_state["config_fields"] = cleaned

    def _adopt_detector_config_bytes(self, profile: Any, payload: bytes) -> None:
        """Make the shadow profile match a raw ``0x52`` blob that was just accepted.

        A raw command bypasses the field encoder, so the shadow ``0x52`` bitmap must take
        the payload as-is — otherwise the next ``set_config_field`` would silently roll the
        bits it does not own back to the profile's old defaults.
        """
        if profile is None or not payload:
            return
        current = getattr(profile, "config_bytes", None)
        try:
            already = bytes(current()) if callable(current) else None
        except Exception:
            already = None
        if already == bytes(payload):
            # Even when the driver already synced the shadow blob, refresh the session
            # field cache so ``list_detector_fields()`` reflects the new raw ``0x52`` bits.
            self._refresh_detector_fields_from_profile(profile)
            return
        adopter = getattr(profile, "adopt_bytes", None)
        if callable(adopter):
            adopter(payload)
            self._refresh_detector_fields_from_profile(profile)
            return
        segments = getattr(profile, "fields", None)
        commit = getattr(profile, "_commit", None)
        if callable(commit) and isinstance(segments, list):
            updated = []
            for segment in segments:
                bits = "".join(
                    "1"
                    if payload[(segment.start_bit + offset) // 8]
                    & (1 << ((segment.start_bit + offset) % 8))
                    else "0"
                    for offset in range(segment.bit_length)
                )
                updated.append(replace(segment, value=bits))
            commit(bytearray(payload), updated)
            self._refresh_detector_fields_from_profile(profile)
            return
        data = getattr(profile, "config_data", None)
        if isinstance(data, bytearray) and len(data) == len(payload):
            data[:] = payload
            self._refresh_detector_fields_from_profile(profile)

    def detector_set_integration_time(
        self, ctx: RunContext, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Set integration time / frame rate / master clock over the CC protocol."""
        integration_us = _as_int(params.get("integration_us"), 5000)
        frame_hz = _as_int(params.get("frame_hz"), 50)
        clock_mhz = _as_int(params.get("clock_mhz"), 10)
        if frame_hz <= 0:
            raise ValueError(f"帧频必须为正整数: {frame_hz}")
        if integration_us <= 0:
            raise ValueError(f"积分时间必须为正整数: {integration_us}")
        period_us = 1_000_000 // frame_hz
        if period_us <= 0:
            raise ValueError(f"帧频过高: {frame_hz}Hz")
        if integration_us > period_us:
            raise ValueError(
                f"积分时间 {integration_us}us 超过帧周期 {period_us}us（帧频 {frame_hz}Hz）"
            )
        if clock_mhz <= 0:
            raise ValueError(f"主时钟必须为正整数: {clock_mhz}MHz")
        values = {
            "integration_us": integration_us,
            "frame_hz": frame_hz,
            "clock_mhz": clock_mhz,
        }
        mode, writes, detail = self._detector_cc_send(
            "set_integration_time",
            {
                **values,
                "integration": integration_us,
                "frame_rate_hz": frame_hz,
                "clock": clock_mhz,
            },
            fallback=values,
            on_sim=lambda profile: _sim_set_integration_timing(
                profile, integration_us, frame_hz, clock_mhz
            ),
        )
        self._require_ack("set_integration_time", mode, detail)
        self._remember_detector(values, apply_profile=mode == "sim")
        return {
            "ack_ok": True,
            "mode": mode,
            **values,
            "writes": writes,
            **self._interlock_metadata(detail),
        }

    def detector_set_gpol(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Set the Gpol bias voltage over the CC protocol."""
        voltage = _as_float(params.get("voltage_v"), 3.3)
        if not math.isfinite(voltage):
            raise ValueError(f"Gpol 偏压必须为有限数值: {params.get('voltage_v')!r}")
        values = {"gpol_v": voltage}
        mode, writes, detail = self._detector_cc_send(
            "set_gpol",
            {"voltage_v": voltage, "voltage": voltage, "gpol_v": voltage},
            fallback={"voltage_v": voltage},
        )
        self._require_ack("set_gpol", mode, detail)
        self._remember_detector(values, profile_values={"gpol_v": voltage}, apply_profile=mode == "sim")
        return {
            "ack_ok": True,
            "mode": mode,
            "voltage_v": voltage,
            "writes": writes,
            **self._interlock_metadata(detail),
        }

    def detector_set_timing(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Set master clock / sampling phase / sample code over the CC protocol."""
        clock_mhz = _as_int(params.get("clock_mhz"), 10)
        phase_ns = _as_int(params.get("phase_ns"), 0)
        sample_code = _as_int(params.get("sample_code"), 0)
        if clock_mhz <= 0:
            raise ValueError(f"主时钟必须为正整数: {clock_mhz}MHz")
        if phase_ns < 0:
            raise ValueError(f"采样相位不能为负: {phase_ns}ns")
        if sample_code < 0:
            raise ValueError(f"采样码不能为负: {sample_code}")
        values = {"clock_mhz": clock_mhz, "phase_ns": phase_ns, "sample_code": sample_code}
        mode, writes, detail = self._detector_cc_send(
            "set_timing",
            {**values, "clock": clock_mhz, "phase": phase_ns, "sample": sample_code},
            fallback=values,
        )
        self._require_ack("set_timing", mode, detail)
        self._remember_detector(values, apply_profile=mode == "sim")
        return {
            "ack_ok": True,
            "mode": mode,
            **values,
            "writes": writes,
            **self._interlock_metadata(detail),
        }

    def detector_set_config_field(
        self, ctx: RunContext, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Patch one ``0x52`` configuration field, keeping the shadow value per session."""
        field_id = str(params.get("field_id") if params.get("field_id") is not None else "ITR").strip()
        if not field_id:
            raise ValueError("0x52 字段名不能为空")
        value = _field_value_text(params.get("value"), f"字段 {field_id} 的值")
        mode, writes, detail = self._detector_cc_send(
            "set_config_field",
            {
                "field_id": field_id,
                "value": value,
                "name": field_id,
                "field": field_id,
            },
            fallback={"field_id": field_id, "value": value},
            on_sim=lambda profile: _sim_set_config_field(profile, field_id, value),
        )
        self._require_ack("set_config_field", mode, detail)
        # Canonicalize the field id against the loaded profile so case aliases (``ITR``/``itr``)
        # never create duplicate entries in ``_detector_state["config_fields"]``.
        canonical_id = field_id
        profile = self.get_detector_profile()
        if profile is not None:
            resolver = getattr(profile, "_resolve_field_id", None)
            if callable(resolver):
                try:
                    canonical_id = str(resolver(field_id))
                except Exception:
                    pass
        self._remember_detector(
            {"last_config_field": canonical_id},
            fields={canonical_id: value},
            apply_profile=False,
        )
        return {
            "ack_ok": True,
            "mode": mode,
            "field_id": field_id,
            "value": value,
            "writes": writes,
            **self._interlock_metadata(detail),
        }

    def detector_send_raw_cmd(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Send one raw CC command byte plus payload (validated hex, ACK awaited).

        A raw ``0x52`` payload *is* the configuration blob: its length is checked against the
        profile, and after the ACK the shadow profile adopts those bytes so later
        ``set_config_field`` writes keep the raw bits they do not own.
        """
        command = _hex_int(params.get("cmd_hex"), "CC 命令码")
        payload = _hex_bytes(params.get("payload_hex"), "CC 负载")
        command_text = f"0x{command:02X}"
        payload_text = payload.hex().upper()
        profile = self.get_detector_profile()
        config_blob = bool(profile is not None and command == _profile_command(profile))
        if config_blob:
            expected = _profile_byte_length(profile)
            if expected and len(payload) != expected:
                raise ValueError(
                    f"0x52 配置负载必须为 {expected} 字节（当前 {len(payload)} 字节）: {payload_text}"
                )
        mode, writes, detail = self._detector_cc_send(
            "send_raw_cmd",
            {
                "cmd_hex": command_text,
                "payload_hex": payload_text,
                "cmd": command,
                "payload": payload,
                "cmd_byte": command,
            },
            fallback={"cmd_hex": command_text, "payload_hex": payload_text},
        )
        self._require_ack("send_raw_cmd", mode, detail)
        if config_blob:
            # Hardware: the driver may not adopt raw bytes; simulation: nothing was sent.
            self._adopt_detector_config_bytes(profile, payload)
        last_cmd = f"{command_text} {payload_text}".strip()
        self._remember_detector({"last_cc_cmd": last_cmd}, apply_profile=False)
        return {
            "ack_ok": True,
            "mode": mode,
            "cmd_hex": command_text,
            "payload_hex": payload_text,
            "writes": writes,
            **self._interlock_metadata(detail),
        }

    def capture_open(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Open the FX3 live capture (kept streaming until ``capture.stop`` / ``close``)."""
        section = self._section("capture")
        name = str(params.get("name") or section.get("name") or "FX3")
        capture = None
        if self.mode == "hardware":
            capture = self._ensure_fx3(params)
            if capture is None:
                # Station-backed real run: no synthetic "opened" camera.
                self._require_real_hardware("采集")
                prefix = str(section.get("prefix") or section.get("backend") or "").strip().lower()
                if prefix not in ("fx3", "ir_station.acquisition", "acquisition", "simulation"):
                    raise RuntimeError("采集设备未接入：工位 capture 配置缺少受支持的采集接口")
        with self._lock:
            self._capture.update(
                {
                    "opened": True,
                    "name": name,
                    "frames": 0,
                    "backend": "fx3" if capture is not None else "simulation",
                }
            )
        opened: dict[str, Any] = {
            "opened": True,
            "name": name,
            "backend": "fx3" if capture is not None else ("sdk" if self.mode == "hardware" else "simulation"),
            "sdk_prefix": self._sdk_prefix(),
            "mode": self.mode,
            # Publish the station polarity with the stream so widgets/scripts reading the
            # open result see the same flag the frames were normalized to.
            "pixel_inverted": bool(self._pixels_inverted),
        }
        height = _as_channel(section.get("height"), 512)
        width = _as_channel(section.get("width"), 640)
        opened["shape"] = [height, width]
        with self._lock:
            info = dict(self._capture_info)
        for key, value in info.items():
            if isinstance(key, str) and key not in opened:
                opened[key] = value
        return opened

    def pop_latest_frame(self) -> Any | None:
        """Return the newest raw 2D ``uint16`` frame, or ``None`` when no frame is available.

        While an FX3 live capture is open every call drains the driver's latest slot; in
        simulation mode an opened capture yields a deterministic synthetic frame so the plot
        widgets keep updating without hardware.
        """
        with self._lock:
            capture = self._fx3
            opened = bool(self._capture.get("opened"))
            section = self._section("capture")
        if capture is not None:
            try:
                raw = capture.pop_latest_frame()
            except Exception as exc:
                raise RuntimeError(f"FX3 取帧失败: {exc}") from exc
            array = _frames_ndarray(raw)
            if array is None:
                return None
            frame = array[0] if array.ndim >= 3 else array
            return frame.astype("uint16", copy=False) if np is not None else frame
        if not opened or not self.is_simulation:
            return None
        return self._simulated_frame(section)

    def pop_latest_display_frame(self) -> Any | None:
        """Return the newest display frame in the station's canonical polarity.

        The polarity comes from :attr:`pixels_inverted` — the single source of truth shared
        with :meth:`capture_acquire_batch` — so the live image can never disagree with the
        statistics/scan curves:

        * ``pixels_inverted=True`` → the capture's pre-inverted display slot is used
          (zero-copy on the UI thread); a capture without one gets exactly **one**
          ``65535 - raw`` conversion here;
        * ``pixels_inverted=False`` → the raw latest frame is returned untouched (a capture's
          pre-inverted slot is deliberately bypassed so the image is never double-inverted).
        """
        with self._lock:
            capture = self._fx3
            inverted = bool(self._pixels_inverted)
        if capture is not None and inverted:
            pop_display = getattr(capture, "pop_latest_display_frame", None)
            if callable(pop_display):
                try:
                    return pop_display()
                except Exception as exc:
                    raise RuntimeError(f"FX3 显示取帧失败: {exc}") from exc
        raw = self.pop_latest_frame()
        if raw is None or np is None:
            return raw
        arr = np.asarray(raw)
        if not inverted:
            return arr.astype("uint16", copy=False) if arr.dtype == np.uint16 else arr
        if arr.dtype == np.uint16:
            return np.subtract(np.uint16(65535), arr, dtype=np.uint16)
        # Float (simulation / replay) frames: full-scale inversion, clipped to the DN range.
        return np.clip(
            65535.0 - np.asarray(arr, dtype="float64"), 0.0, 65535.0
        ).astype(np.float32, copy=False)

    def _simulated_frame(self, section: dict[str, Any]) -> Any | None:
        """Deterministic synthetic raw frame for simulation-mode live plots."""
        if np is None:  # pragma: no cover - numpy is a declared dependency
            return None
        height = _as_channel(section.get("height"), 48)
        width = _as_channel(section.get("width"), 64)
        mean_dn = _as_float(section.get("mean_dn"), 3200.0)
        sigma = _as_float(section.get("noise_sigma_dn"), 12.0)
        with self._lock:
            self._capture["frames"] = int(self._capture.get("frames") or 0) + 1
            index = int(self._capture["frames"])
        rng = np.random.default_rng(0x5EED + index)
        frame = rng.normal(loc=mean_dn, scale=sigma, size=(height, width))
        return frame.astype("uint16")

    def capture_acquire_batch(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Acquire a RAW batch (FX3 live capture when in hardware mode) and compute NumPy stats."""
        section = self._section("capture")
        frames_raw = params.get("frames", params.get("count", 100))
        frames = max(1, int(_as_float(frames_raw, 100)))
        discard = max(0, int(_as_float(params.get("discard"), 12)))
        height = _as_channel(params.get("height", section.get("height")), 48)
        width = _as_channel(params.get("width", section.get("width")), 64)
        seed = int(_as_float(params.get("seed", section.get("seed")), 20261208)) & 0xFFFFFFFF
        mean_dn = _as_float(params.get("mean_dn", section.get("mean_dn")), 3200.0)
        sigma = _as_float(params.get("noise_sigma_dn", section.get("noise_sigma_dn")), 12.0)
        batch_ref = f"batch_{uuid4().hex[:8]}"
        capture = None
        if self.mode == "hardware":
            capture = self._ensure_fx3(params)
            if capture is None:
                # Real mode: never fabricate a RAW batch in place of a dead camera.
                self._require_real_hardware("采集")
        if capture is not None:
            timeout_ms = int(
                _as_float(params.get("timeout_ms", section.get("timeout_ms")), 10000)
            )
            try:
                result = capture.acquire_batch(frames, discard, timeout_ms)
            except Exception as exc:
                raise RuntimeError(f"采集 RAW 批次失败: {exc}") from exc
            data = _frames_ndarray(result)
            if data is None:
                raise RuntimeError("采集 RAW 批次失败：采集设备未返回任何帧")
            if np is None:  # pragma: no cover - numpy is a declared dependency
                self._store_batch(batch_ref, data, pixel_inverted=False)
                return {
                    "batch_ref": batch_ref,
                    "frames": int(data.shape[0]),
                    "discarded": discard,
                    "shape": [int(v) for v in data.shape],
                    "dtype": "uint16",
                    "mean_dn": 0.0,
                    "preview_curve": [],
                    "source": "fx3",
                    "pixel_inverted": False,
                }
            # One conversion, right here: every downstream consumer (frame_stats, noise3d,
            # scans, the live display) then sees the same canonical DN orientation.
            data = self._apply_pixel_polarity(data)
            applied = bool(self._pixels_inverted)
            preview = data[0].astype("float64").mean(axis=0).tolist()
            stats = {
                "mean_dn": float(data.astype("float64").mean()),
                "shape": [int(v) for v in data.shape],
                "dtype": str(data.dtype),
            }
            self._store_batch(batch_ref, data, pixel_inverted=applied)
            with self._lock:
                self._capture.update({"opened": True, "frames": int(data.shape[0])})
            return {
                "batch_ref": batch_ref,
                "frames": int(data.shape[0]),
                "discarded": discard,
                "shape": stats["shape"],
                "dtype": stats["dtype"],
                "mean_dn": stats["mean_dn"],
                "preview_curve": [float(v) for v in preview],
                "source": "fx3",
                "pixel_inverted": applied,
            }
        if np is not None:
            rng = np.random.default_rng(seed)
            data = rng.normal(loc=mean_dn, scale=sigma, size=(frames + discard, height, width)).astype("float32")
            data = data[discard:]
            data = self._apply_pixel_polarity(data)
            applied = bool(self._pixels_inverted)
            preview = data[0].mean(axis=0).tolist()
            stats = {"mean_dn": float(data.mean()), "shape": [int(v) for v in data.shape]}
            self._store_batch(batch_ref, data, pixel_inverted=applied)
        else:  # pragma: no cover - numpy is a declared dependency
            data = self._fallback_frames(frames + discard, height, width, seed, mean_dn, sigma)
            data = data[discard:]
            preview = [sum(row) / len(row) for row in zip(*data[0])]
            stats = {"mean_dn": sum(sum(sum(f) for f in frame) for frame in data) / (frames * height * width)}
            stats["shape"] = [frames, height, width]
            applied = False
            self._store_batch(batch_ref, data, pixel_inverted=applied)
        with self._lock:
            self._capture.update({"opened": True, "frames": frames})
        return {
            "batch_ref": batch_ref,
            "frames": frames,
            "discarded": discard,
            "shape": stats["shape"],
            "dtype": "float32",
            "mean_dn": stats["mean_dn"],
            "preview_curve": [float(v) for v in preview],
            "pixel_inverted": applied,
        }

    def _apply_pixel_polarity(self, frames: Any) -> Any:
        """Convert one RAW batch into the station's canonical DN orientation (once).

        ``pixels_inverted=True`` means the RAW stream is inverted relative to the physical
        DN, so ``65535 - raw`` is the value every statistic must see.  ``uint16`` batches use
        exact unsigned subtraction; float (simulation / replay) batches invert at full scale
        and are clipped back into ``[0, 65535]``.  ``False`` returns the input untouched —
        this is the only place the batch polarity is ever applied.
        """
        if np is None or not self._pixels_inverted:  # pragma: no cover - numpy is required
            return frames
        array = np.asarray(frames)
        if array.dtype == np.uint16:
            return np.subtract(np.uint16(65535), array, dtype=np.uint16)
        values = np.clip(65535.0 - array.astype("float64"), 0.0, 65535.0)
        dtype = array.dtype if array.dtype.kind == "f" else np.dtype("float32")
        return values.astype(dtype, copy=False)

    @staticmethod
    def _fallback_frames(
        frames: int, height: int, width: int, seed: int, mean_dn: float, sigma: float
    ) -> list[list[list[float]]]:
        import random

        rng = random.Random(seed)
        data: list[list[list[float]]] = []
        for f in range(frames):
            frame = [[mean_dn + rng.gauss(0.0, sigma) for _x in range(width)] for _y in range(height)]
            data.append(frame)
        return data

    def _store_batch(self, batch_ref: str, data: Any, *, pixel_inverted: bool | None = None) -> None:
        """Cache one canonical batch plus the polarity it was normalized to."""
        with self._lock:
            self._batches[batch_ref] = data
            self._batch_polarity[batch_ref] = (
                bool(self._pixels_inverted) if pixel_inverted is None else bool(pixel_inverted)
            )
            self._batch_order.append(batch_ref)
            while len(self._batch_order) > 8:
                stale = self._batch_order.pop(0)
                self._batches.pop(stale, None)
                self._batch_polarity.pop(stale, None)
            self._last_batch_ref = batch_ref

    def batch_pixel_inverted(self, batch_ref: str = "") -> bool | None:
        """Polarity one stored batch was normalized to (``None`` for an unknown ref).

        ``analysis.frame_stats`` reads this (or the ``ctx.vars`` mirror) to *report* the
        polarity it consumed without ever applying a second inversion.
        """
        with self._lock:
            ref = str(batch_ref or self._last_batch_ref)
            return self._batch_polarity.get(ref)

    def capture_stop(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Stop acquisition, release the FX3 streaming handle, and report a safe result."""
        with self._lock:
            capture = self._fx3
            self._fx3 = None
            self._capture_info = {}
            name = str(self._capture.get("name", ""))
            self._capture.update({"opened": False})
        error = ""
        stop = getattr(capture, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception as exc:  # releasing must stay idempotent for the operator
                error = str(exc)
        outputs: dict[str, Any] = {"stopped": True, "opened": False, "name": name}
        if error:
            outputs["stop_error"] = error
        return outputs

    def analysis_noise3d(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Compute mean and 3D noise over an **already acquired** RAW batch.

        An explicit ``batch_ref`` that is no longer cached is rejected instead of silently
        triggering a fresh acquisition: a stale reference must never be re-collected under
        the old name (the operator would compare two different measurements). Empty
        ``batch_ref`` falls back to the latest batch only.
        """
        ref = str(params.get("batch_ref") or "")
        explicit_ref = bool(ref)
        with self._lock:
            if not ref:
                ref = self._last_batch_ref
            batch = self._batches.get(ref) if ref else None
        if batch is None:
            if explicit_ref:
                raise RuntimeError(
                    f"RAW 批次引用 {ref} 已失效，禁止重新采集替代（旧批引用不重采）"
                )
            raise RuntimeError("尚未采集 RAW 批次，无法计算 Noise3D（旧批引用不重采）")
        frames_data = _batch_frames(batch)
        if np is not None:
            array = np.asarray(frames_data, dtype="float64")
            if array.ndim == 2:
                array = array[None, ...]
            mean_dn = float(array.mean())
            noise3d = float(array.std())
            temporal = float(array.std(axis=0).mean()) if array.ndim == 3 else noise3d
            spatial = float(array.std(axis=1).mean()) if array.ndim == 3 else noise3d
            frames = int(array.shape[0])
            preview = array[0].mean(axis=0).tolist()
        else:  # pragma: no cover
            flat = [v for frame in frames_data for row in frame for v in row]
            mean_dn = sum(flat) / len(flat)
            noise3d = math.sqrt(sum((v - mean_dn) ** 2 for v in flat) / len(flat))
            temporal = spatial = noise3d
            frames = len(frames_data)
            preview = [sum(col) / len(col) for col in zip(*frames_data[0])]
        return {
            "batch_ref": ref,
            "frames": frames,
            "mean_dn": mean_dn,
            "noise3d_total": noise3d,
            "temporal_noise": temporal,
            "spatial_noise": spatial,
            "preview_curve": [float(v) for v in preview],
        }

    # -- misc --------------------------------------------------------------
    def flow_countdown(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Wait until a monotonic deadline; pause parks and resumes with the same deadline.

        * The historical 60 s cap is gone: a long test may count down for hours.
        * Pausing an idle countdown **parks** the node at this safe boundary; the monotonic
          clock keeps running, so resuming re-checks the original deadline instead of
          restarting/freezing the duration.
        * Cancellation always wins and releases both the wait and the pause immediately.
        * ``waited_ms`` is the configured duration only for a completed countdown; a
          cancelled countdown reports the actual elapsed time instead of a fake value.
        """
        duration_ms = max(0, int(_as_float(params.get("duration_ms"), 0)))
        started = ctx.now()
        deadline = started + duration_ms / 1000.0
        cancelled = False
        paused = False
        while True:
            if ctx.is_stopped():
                cancelled = True
                break
            if ctx.is_pause_requested:
                paused = True
                if not ctx.wait_while_paused():
                    cancelled = True
                    break
                continue
            remaining = deadline - ctx.now()
            if remaining <= 0.0:
                break
            if not ctx.wait_ms(remaining * 1000.0, pause_interrupt=True):
                cancelled = True
                break
        elapsed_ms = max(0, int(round((ctx.now() - started) * 1000.0)))
        waited_ms = min(duration_ms, elapsed_ms) if cancelled else duration_ms
        return {
            "waited_ms": waited_ms,
            "requested_ms": duration_ms,
            "elapsed_ms": elapsed_ms,
            "cancelled": bool(cancelled),
            "paused": bool(paused),
            # Kept for older probes/dashboards: a pause was observed before completion.
            "interrupted_by_pause": bool(paused),
        }

    # -- handler plumbing --------------------------------------------------
    def _publish(self, ctx: RunContext, module_id: str, params: dict[str, Any], outputs: dict[str, Any]) -> None:
        mapping = params.get("_output_to_vars")
        with self._lock:
            self.runtime_vars.update(outputs)
            self.runtime_vars[module_id] = dict(outputs)
            if isinstance(mapping, dict):
                for key, variable in mapping.items():
                    var_name = str(variable or "").strip()
                    if var_name and key in outputs:
                        self.runtime_vars[var_name] = outputs[key]
                        ctx.vars[var_name] = outputs[key]
            self.runtime_vars["last_module"] = module_id

    def _wrap(self, module_id: str, function: NodeHandler) -> NodeHandler:
        def handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
            outputs = dict(function(ctx, params) or {})
            self._publish(ctx, module_id, params, outputs)
            return outputs

        handler.__name__ = f"direct_{module_id.replace('.', '_')}"
        return handler

    def power_wait_stable(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        reading = self.power_read(ctx, params)
        return {
            "voltage_v": float(reading.get("voltage_v", 0.0)),
            "current_a": float(reading.get("current_a", 0.0)),
            "stable": True,
        }

    def handlers(self) -> dict[str, NodeHandler]:
        """Return the complete node handler table for ``RunnerEngine``."""
        table: dict[str, NodeHandler] = {
            "power.set_output": self.power_set_output,
            "power.read": self.power_read,
            "power.wait_stable": self.power_wait_stable,
            "blackbody.wait_stable": self.blackbody_wait_stable,
            "dmm.read": self.dmm_read,
            "detector.init": self.detector_init,
            "detector.set_integration_time": self.detector_set_integration_time,
            "detector.set_gpol": self.detector_set_gpol,
            "detector.set_timing": self.detector_set_timing,
            "detector.set_config_field": self.detector_set_config_field,
            "detector.send_raw_cmd": self.detector_send_raw_cmd,
            "capture.open": self.capture_open,
            "capture.acquire_batch": self.capture_acquire_batch,
            "capture.stop": self.capture_stop,
            "analysis.noise3d": self.analysis_noise3d,
            "flow.countdown": self.flow_countdown,
        }
        from ir_test_runner.instrument_modules import build_ws1000_instrument_handlers
        from ir_test_runner.fpa_algorithms import build_fpa_algorithm_handlers
        from ir_test_runner.drift_modules import build_drift_handlers

        table.update(build_ws1000_instrument_handlers(self))
        table.update(build_fpa_algorithm_handlers(self))
        table.update(build_drift_handlers(self))
        return {module_id: self._wrap(module_id, fn) for module_id, fn in table.items()}
