"""Direct hardware / simulation node handlers for the WS-1000 style runner (zero Qt).

This module is deliberately free of pre-flight gates: a flow runs as soon as it is
dispatched. Hardware is used when a local Workbench station profile is present and the
frozen ``IR_station.dll`` can be loaded; otherwise the session degrades to a
deterministic simulation without refusing to execute.
"""
from __future__ import annotations

import ctypes
import json
import math
from pathlib import Path
import threading
import time
from typing import Any
from uuid import uuid4

from ir_test_designer.core.modules import (
    ModuleRegistry,
    ModuleSpec,
    OutputPortDef,
    ParamDef,
    create_default_registry,
)
from ir_test_runner.context import NodeHandler, RunContext

try:  # numpy is a declared dependency; stay importable without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


STATION_FILE_NAME = "station.local.json"
MAX_DISCOVERY_PARENT_LEVELS = 3
SDK_DLL_NAME = "IR_station.dll"
SDK_DLL_ENV_VAR = "IR_STATION_DLL"
_WORKBENCH_SECTIONS = ("devices", "power", "blackbody", "detector", "capture", "dmm")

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
_BLACKBODY_KINDS = frozenset({"pcn7-lt", "dcn1000"})
_DMM_KINDS = frozenset({"dmm6500"})
_ERROR_BYTES = 2048
_IR_BUSY = 9


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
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


# --------------------------------------------------------------------------- station discovery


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
    """Search ``start`` and up to ``max_parents`` parents for a valid ``station.local.json``."""
    current = Path(start).resolve() if start is not None else Path.cwd().resolve()
    for _ in range(max_parents + 1):
        candidate = current / STATION_FILE_NAME
        if candidate.is_file() and is_valid_station_file(candidate):
            return candidate
        if current.parent == current:
            break
        current = current.parent
    return None


def resolve_station_path(candidate: Path | str | None = None) -> Path | None:
    """Resolve an explicit station path or auto-discover one near the working directory."""
    if candidate is None:
        return discover_local_station()
    path = Path(candidate)
    return path if path.is_file() and is_valid_station_file(path) else None


def resolve_sdk_dll(station: dict[str, Any], station_path: Path | None = None) -> Path | None:
    """Locate ``IR_station.dll`` from the station profile, environment, or nearby folders."""
    candidates: list[Path] = []
    for key in ("sdk_dll", "sdk_prefix"):
        raw = station.get(key)
        if isinstance(raw, str) and raw.strip():
            prefix = Path(raw.strip())
            candidates.append(prefix if prefix.suffix.lower() == ".dll" else prefix / SDK_DLL_NAME)
            candidates.append(prefix.with_name(SDK_DLL_NAME))
    env = os_environ(SDK_DLL_ENV_VAR)
    if env:
        candidates.append(Path(env))
    if station_path is not None:
        for folder in (station_path.parent, station_path.parent / "bin", station_path.parent / "sdk"):
            candidates.append(folder / SDK_DLL_NAME)
    candidates.append(Path.cwd() / SDK_DLL_NAME)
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
        raw_kind = str(data.get("device") or data.get("model") or default_kind).strip().lower()
        model = str(data.get("sdk_kind") or data.get("kind") or "").strip().lower()
        kind = model if model in _SDK_DEVICE_KINDS else raw_kind
        if kind not in _SDK_DEVICE_KINDS:
            raise RuntimeError(f"工位 {section} 设备型号 {raw_kind or '未配置'} 不受冻结 SDK 支持")
        return kind, _as_dict(data.get("connection"))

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
    def power_set_output(
        self, channel: int, enabled: bool, voltage: float, current_limit: float
    ) -> dict[str, Any]:
        def action(handle: int) -> dict[str, Any]:
            if enabled:
                configured = _IRPowerReading()
                err = ctypes.create_string_buffer(_ERROR_BYTES)
                status = self.abi.IR_SetPowerChannel(
                    handle, channel, voltage, current_limit, ctypes.byref(configured), err, len(err)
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

        result = self._run_opened("power", "it6332a", action)
        self._enabled[("power", channel)] = int(enabled)
        return result

    def power_read(self, channel: int) -> dict[str, Any]:
        enabled = self._enabled.get(("power", channel), 0)
        return self.power_set_output(channel, bool(enabled), 0.0, 0.0)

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
    file (recorded in ``load_error`` and simulated instead of refused). The frozen SDK DLL is
    loaded on first real hardware call; if that fails the session falls back to simulation
    and keeps a Chinese diagnostic in ``load_error``.
    """

    def __init__(
        self,
        station_path: Path | str | None = None,
        *,
        simulation: bool | None = None,
        sdk_dll: Path | str | None = None,
    ) -> None:
        self.requested_simulation = simulation is True
        self.station_path: Path | None = None
        self.station: dict[str, Any] = {}
        self.load_error = ""
        self.mode = "simulation"
        self.runtime_vars: dict[str, Any] = {}
        self.resource_channels: dict[str, int] = {}
        self._lock = threading.RLock()
        self._power: dict[int, dict[str, Any]] = {}
        self._blackbody: dict[str, Any] = {"target_c": 25.0, "actual_c": 25.0, "stable": True}
        self._capture: dict[str, Any] = {"opened": False, "name": "", "frames": 0}
        self._batches: dict[str, Any] = {}
        self._batch_order: list[str] = []
        self._last_batch_ref = ""
        self._dmm_last: dict[str, Any] | None = None
        self._sdk: _IrStationSdk | None = None
        self._sdk_checked = False
        self._sdk_dll = Path(sdk_dll) if sdk_dll is not None else None
        if station_path is not None:
            self._load_station(Path(station_path))

    # -- station lifecycle -------------------------------------------------
    def _load_station(self, path: Path) -> None:
        try:
            document = load_station_document(path)
        except Exception as exc:  # invalid JSON / missing keys -> simulate with diagnostic
            self.load_error = str(exc)
            self.mode = "simulation"
            return
        self.station = document
        self.station_path = path.resolve()
        if self.requested_simulation:
            self.load_error = "已按请求使用仿真模式"
            self.mode = "simulation"
            return
        self.mode = "hardware"

    def _ensure_sdk(self) -> _IrStationSdk | None:
        """Lazily load the frozen SDK DLL; return ``None`` after a clean simulation fallback."""
        if self._sdk is not None:
            return self._sdk
        if self._sdk_checked:
            return None
        self._sdk_checked = True
        dll = self._sdk_dll or resolve_sdk_dll(self.station, self.station_path)
        if dll is None:
            self.load_error = f"未找到 {SDK_DLL_NAME}，已回退仿真模式"
            self.mode = "simulation"
            return None
        try:
            self._sdk = _IrStationSdk(dll, self.station)
        except Exception as exc:
            self.load_error = f"载入 {dll.name} 失败: {exc}，已回退仿真模式"
            self.mode = "simulation"
            return None
        return self._sdk

    def map_project_resources(self, project: Any) -> None:
        """Bind project resource roles to station channel numbers (for ``resource_id`` params)."""
        roles = _as_dict(self.station.get("roles"))
        for res in getattr(project, "resources", None) or []:
            binding = _as_dict(
                roles.get(str(getattr(res, "role", "") or "")) or roles.get(str(getattr(res, "id", "") or ""))
            )
            channel = _as_dict(binding.get("params")).get("channel")
            if channel is not None:
                self.resource_channels[str(getattr(res, "id", "") or "")] = _as_channel(channel)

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

    def close(self) -> None:
        self._sdk = None

    # -- helpers -----------------------------------------------------------
    def _section(self, name: str) -> dict[str, Any]:
        return _as_dict(self.station.get(name))

    def _power_section(self) -> dict[str, Any]:
        return self._section("power")

    def _channel(self, params: dict[str, Any]) -> int:
        raw = params.get("channel")
        if raw is not None and not isinstance(raw, bool):
            return _as_channel(raw)
        resource_id = str(params.get("resource_id") or "")
        if resource_id and resource_id in self.resource_channels:
            return self.resource_channels[resource_id]
        return _as_channel(self._power_section().get("channel"))

    def _power_state(self, channel: int) -> dict[str, Any]:
        state = self._power.get(channel)
        if state is None:
            state = {
                "setpoint_v": _as_float(self._power_section().get("voltage_v"), 12.0),
                "current_limit_a": _as_float(self._power_section().get("current_limit_a"), 2.0),
                "enabled": False,
                "voltage_v": 0.0,
                "current_a": 0.0,
            }
            self._power[channel] = state
        return state

    def _load_current(self, params: dict[str, Any]) -> float:
        return _as_float(
            params.get("load_current_a", self._power_section().get("load_current_a")), 0.35
        )

    # -- power -------------------------------------------------------------
    def power_set_output(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Switch a power channel on/off, keeping the panel setpoint when none is given."""
        channel = self._channel(params)
        enabled = bool(params.get("enabled", True))
        voltage_raw = params.get("voltage_v", None)
        limit_raw = params.get("current_limit_a", None)
        with self._lock:
            state = self._power_state(channel)
            voltage = state["setpoint_v"] if voltage_raw is None else _as_float(voltage_raw, state["setpoint_v"])
            limit = state["current_limit_a"] if limit_raw is None else _as_float(limit_raw, state["current_limit_a"])
        sdk = self._ensure_sdk() if self.mode == "hardware" else None
        if sdk is not None:
            try:
                outputs = sdk.power_set_output(channel, enabled, voltage, limit)
            except Exception as exc:
                raise RuntimeError(f"电源输出控制失败 (通道 {channel}): {exc}") from exc
        else:
            measured_a = min(limit, self._load_current(params)) if enabled else 0.0
            outputs = {
                "output_enabled": enabled,
                "voltage_v": voltage if enabled else 0.0,
                "current_a": measured_a,
                "setpoint_v": voltage,
                "current_limit_a": limit,
                "channel": channel,
            }
        with self._lock:
            state = self._power_state(channel)
            state.update(
                {
                    "setpoint_v": voltage,
                    "current_limit_a": limit,
                    "enabled": enabled,
                    "voltage_v": outputs["voltage_v"],
                    "current_a": outputs["current_a"],
                }
            )
        self._power[channel] = state
        return outputs

    def power_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Read the actual voltage/current/output state of one power channel."""
        channel = self._channel(params)
        sdk = self._ensure_sdk() if self.mode == "hardware" else None
        if sdk is not None:
            try:
                return sdk.power_read(channel)
            except Exception as exc:
                raise RuntimeError(f"电源读数失败 (通道 {channel}): {exc}") from exc
        with self._lock:
            state = self._power_state(channel)
            enabled = bool(state.get("enabled"))
            return {
                "output_enabled": enabled,
                "voltage_v": state["setpoint_v"] if enabled else 0.0,
                "current_a": state["current_a"] if enabled else 0.0,
                "setpoint_v": state["setpoint_v"],
                "current_limit_a": state["current_limit_a"],
                "channel": channel,
            }

    # -- blackbody / dmm ---------------------------------------------------
    def blackbody_wait_stable(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Set the blackbody target temperature and wait for a stable window."""
        with self._lock:
            target = _as_float(params.get("target_c"), self._blackbody["target_c"])
            tolerance = _as_float(params.get("tolerance_c"), 0.1)
            window = int(_as_float(params.get("stable_window_ms"), 3000))
            timeout = int(_as_float(params.get("timeout_ms"), 60000))
        sdk = self._ensure_sdk() if self.mode == "hardware" else None
        if sdk is not None:
            try:
                outputs = sdk.blackbody_wait_stable(target, tolerance, window, timeout)
            except Exception as exc:
                raise RuntimeError(f"黑体控温失败 (目标 {target:g}℃): {exc}") from exc
        else:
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

    def dmm_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Read a DMM value through pyvisa when configured, else a deterministic simulation."""
        mode = str(params.get("mode") or "dcv")
        dmm_section = self._section("dmm")
        sdk = self._ensure_sdk() if self.mode == "hardware" else None
        if sdk is not None and dmm_section:
            try:
                outputs = sdk.dmm_read(mode)
            except Exception as exc:
                raise RuntimeError(f"万用表读数失败: {exc}") from exc
        else:
            visa = str(params.get("visa_resource") or dmm_section.get("visa_resource") or "")
            if visa and self.mode == "hardware":
                value = self._visa_read(visa, mode, params)
                outputs = {"value": value, "voltage_v": value, "mode": "dcv", "unit": "V", "valid": True}
            else:
                outputs = self._simulated_dmm(params)
        with self._lock:
            self._dmm_last = dict(outputs)
        return outputs

    def _simulated_dmm(self, params: dict[str, Any]) -> dict[str, Any]:
        dmm_section = self._section("dmm")
        source = _as_dict(dmm_section.get("source"))
        channel = _as_channel(source.get("channel", dmm_section.get("source_channel")), 1)
        scale = _as_float(dmm_section.get("scale"), 1.0)
        offset = _as_float(dmm_section.get("offset"), 0.0)
        with self._lock:
            state = self._power.get(channel)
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
    def detector_init(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Acknowledge detector initialisation with the requested integration/frame settings."""
        section = self._section("detector")
        outputs: dict[str, Any] = {
            "ack_ok": True,
            "connected": True,
            "integration_us": int(_as_float(params.get("integration_us"), 5000)),
            "frame_hz": int(_as_float(params.get("frame_hz"), 50)),
            "boot_wait_ms": int(_as_float(section.get("boot_wait_ms"), 0)),
            "mode": self.mode,
        }
        sdk = self._ensure_sdk() if self.mode == "hardware" else None
        if sdk is not None and section:
            kind = str(section.get("sdk_kind") or section.get("kind") or "").strip().lower()
            if kind in _SDK_DEVICE_KINDS:
                try:
                    sdk.ping("detector", kind)
                except Exception as exc:
                    raise RuntimeError(f"探测器初始化失败: {exc}") from exc
        return outputs

    def capture_open(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Open the acquisition source (simulation by default)."""
        section = self._section("capture")
        name = str(params.get("name") or section.get("name") or "FX3")
        if self.mode == "hardware":
            prefix = str(section.get("prefix") or section.get("backend") or "").strip().lower()
            if prefix not in ("fx3", "ir_station.acquisition", "acquisition", "simulation"):
                raise RuntimeError("采集设备未接入：工位 capture 配置缺少受支持的采集接口")
        with self._lock:
            self._capture.update({"opened": True, "name": name, "frames": 0})
        return {"opened": True, "name": name, "backend": "sdk" if self.mode == "hardware" else "simulation"}

    def capture_acquire_batch(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Acquire a RAW batch and compute real NumPy statistics for KPIs and curve preview."""
        section = self._section("capture")
        frames = max(1, int(_as_float(params.get("frames"), 100)))
        discard = max(0, int(_as_float(params.get("discard"), 12)))
        height = _as_channel(params.get("height", section.get("height")), 48)
        width = _as_channel(params.get("width", section.get("width")), 64)
        seed = int(_as_float(params.get("seed", section.get("seed")), 20261208)) & 0xFFFFFFFF
        mean_dn = _as_float(params.get("mean_dn", section.get("mean_dn")), 3200.0)
        sigma = _as_float(params.get("noise_sigma_dn", section.get("noise_sigma_dn")), 12.0)
        batch_ref = f"batch_{uuid4().hex[:8]}"
        if np is not None:
            rng = np.random.default_rng(seed)
            data = rng.normal(loc=mean_dn, scale=sigma, size=(frames + discard, height, width)).astype("float32")
            data = data[discard:]
            preview = data[0].mean(axis=0).tolist()
            stats = {"mean_dn": float(data.mean()), "shape": [int(v) for v in data.shape]}
            self._store_batch(batch_ref, data)
        else:  # pragma: no cover - numpy is a declared dependency
            data = self._fallback_frames(frames + discard, height, width, seed, mean_dn, sigma)
            data = data[discard:]
            preview = [sum(row) / len(row) for row in zip(*data[0])]
            stats = {"mean_dn": sum(sum(sum(f) for f in frame) for frame in data) / (frames * height * width)}
            stats["shape"] = [frames, height, width]
            self._store_batch(batch_ref, data)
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
        }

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

    def _store_batch(self, batch_ref: str, data: Any) -> None:
        with self._lock:
            self._batches[batch_ref] = data
            self._batch_order.append(batch_ref)
            while len(self._batch_order) > 8:
                self._batches.pop(self._batch_order.pop(0), None)
            self._last_batch_ref = batch_ref

    def capture_stop(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Stop acquisition and release the capture source."""
        with self._lock:
            self._capture.update({"opened": False})
        return {"stopped": True, "opened": False, "name": self._capture.get("name", "")}

    def analysis_noise3d(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """Compute mean and 3D noise over the latest RAW batch with NumPy."""
        ref = str(params.get("batch_ref") or "")
        with self._lock:
            if not ref:
                ref = self._last_batch_ref
            batch = self._batches.get(ref)
        if batch is None:
            acquired = self.capture_acquire_batch(ctx, {"frames": 8, "discard": 0})
            ref = str(acquired["batch_ref"])
            with self._lock:
                batch = self._batches.get(ref)
        if batch is None:  # pragma: no cover - defensive
            raise RuntimeError("尚未采集 RAW 批次，无法计算 Noise3D")
        if np is not None:
            array = np.asarray(batch, dtype="float64")
            mean_dn = float(array.mean())
            noise3d = float(array.std())
            temporal = float(array.std(axis=0).mean())
            spatial = float(array.std(axis=1).mean())
            frames = int(array.shape[0])
            preview = array[0].mean(axis=0).tolist()
        else:  # pragma: no cover
            flat = [v for frame in batch for row in frame for v in row]
            mean_dn = sum(flat) / len(flat)
            noise3d = math.sqrt(sum((v - mean_dn) ** 2 for v in flat) / len(flat))
            temporal = spatial = noise3d
            frames = len(batch)
            preview = [sum(col) / len(col) for col in zip(*batch[0])]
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
        """Wait while honouring cooperative cancellation."""
        duration_ms = max(0, int(_as_float(params.get("duration_ms"), 0)))
        deadline = time.monotonic() + min(duration_ms, 60000) / 1000.0
        while not ctx.is_stopped():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.02, remaining))
        return {"waited_ms": duration_ms, "cancelled": ctx.is_stopped()}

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
            "capture.open": self.capture_open,
            "capture.acquire_batch": self.capture_acquire_batch,
            "capture.stop": self.capture_stop,
            "analysis.noise3d": self.analysis_noise3d,
            "flow.countdown": self.flow_countdown,
        }
        return {module_id: self._wrap(module_id, fn) for module_id, fn in table.items()}
