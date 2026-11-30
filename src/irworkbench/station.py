"""Synchronous access to explicitly configured instruments through the official SDK.

Construct and use Station on one worker thread. Construction is inert: connections,
reads and writes occur only through explicit calls. Power policy belongs to the caller.
"""
from __future__ import annotations

import ctypes as c
import json
import math
from numbers import Real
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sdk import InstalledSdk


_POWER = frozenset(("dp100", "udp6730", "it6332a"))
_BLACKBODY = frozenset(("pcn7-lt", "dcn1000"))
_KINDS = {
    "dp100": "IR_EXTERNAL_POWER", "udp6730": "IR_UDP6730", "it6332a": "IR_IT6332A",
    "dmm6500": "IR_DMM6500", "pcn7-lt": "IR_PCN7LT", "dcn1000": "IR_DCN1000",
    "cooler-modbus": "IR_COOLER_MODBUS",
}
_DMM = {"any": "IR_DMM_MODE_ANY", "dcv": "IR_DMM_MODE_DCV", "dci": "IR_DMM_MODE_DCI",
        "res": "IR_DMM_MODE_RES", "diode": "IR_DMM_MODE_DIODE"}
_UNITS = {"dcv": "V", "dci": "A", "res": "Ohm", "diode": "V"}


class StationReadbackError(RuntimeError):
    """A successful SDK call produced invalid or mismatching data."""


def _number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{name} must be a finite number") from error
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _finite(value: float, name: str) -> float:
    if not math.isfinite(value):
        raise StationReadbackError(f"SDK returned non-finite {name}")
    return value


def _flag(value: int, name: str) -> bool:
    if value not in (0, 1):
        raise StationReadbackError(f"SDK returned invalid {name}: {value}")
    return bool(value)


class Station:
    """Explicit instrument sessions; config.devices supplies validated DeviceConfig objects.

    Native failures propagate as the official SdkCallError, including numeric status.
    A connection is not a power state; disconnect/close never request power changes.
    """
    def __init__(self, sdk: InstalledSdk, config):
        self.sdk = sdk
        self._devices = config.devices
        self._owner = threading.get_ident()
        self._handles: dict[str, int] = {}
        self._dmm_expected: dict[str, str] = {}

    def _check_owner(self):
        if threading.get_ident() != self._owner:
            raise RuntimeError("Station must be used on its construction thread")

    def _device(self, id):
        self._check_owner()
        return self._devices[id]

    def _call(self, function, *args):
        return self.sdk.binding.call_sdk(self.sdk.libraries.station, function, *args)

    def _handle(self, id):
        if id not in self._handles:
            raise RuntimeError(f"Device {id!r} is not connected")
        return self._handles[id]

    def connect(self, id: str) -> None:
        device = self._device(id)
        if id in self._handles:
            return
        if device.driver not in _KINDS:
            raise ValueError(f"Unsupported instrument driver: {device.driver}")
        ir = self.sdk.binding
        if device.driver == "dmm6500":
            self._mode(device.dmm_mode, allow_any=True)
        config_json = json.dumps(dict(device.connection), ensure_ascii=False, allow_nan=False).encode("utf-8")
        handle = ir.HANDLE()
        self._call("IR_OpenDevice", getattr(ir, _KINDS[device.driver]), config_json, c.byref(handle))
        if handle.value == 0:
            raise StationReadbackError("SDK OpenDevice succeeded with a null handle")
        self._handles[id] = handle.value
        if device.driver == "dmm6500":
            self._dmm_expected[id] = device.dmm_mode

    def is_connected(self, id: str) -> bool:
        self._device(id)
        return id in self._handles

    def disconnect(self, id: str) -> None:
        self._device(id)
        if id not in self._handles:
            return
        ir = self.sdk.binding
        try:
            self._call("IR_CloseDevice", self._handles[id])
        except ir.SdkCallError as error:
            # IR_device.h: IO_ERROR consumes; INVALID_HANDLE is no longer usable.
            # BUSY/BAD_ARGUMENT retain ownership. Do not parse driver error text.
            if error.status in (ir.IR_IO_ERROR, ir.IR_INVALID_HANDLE):
                del self._handles[id]
                self._dmm_expected.pop(id, None)
            raise
        else:
            del self._handles[id]
            self._dmm_expected.pop(id, None)

    def close(self) -> None:
        """Attempt every live handle; retain only handles whose close was not consumed."""
        self._check_owner()
        errors = []
        for id in tuple(self._handles):
            try:
                self.disconnect(id)
            except Exception as error:
                error.add_note(f"While disconnecting instrument {id!r}")
                errors.append(error)
        if errors:
            raise ExceptionGroup("Instrument disconnect failures", errors)

    @staticmethod
    def _channel(device, channel):
        if device.driver not in _POWER:
            raise ValueError("This operation requires a power supply")
        if channel is None and len(device.channels) == 1:
            channel = device.channels[0]
        if type(channel) is not int or channel not in device.channels:
            raise ValueError("Specify a power channel enabled by the device configuration")
        return channel

    def _mode(self, mode, *, allow_any=False):
        if not isinstance(mode, str) or mode not in _DMM or (mode == "any" and not allow_any):
            raise ValueError("DMM mode must be dcv, dci, res or diode (any is read-only)")
        return getattr(self.sdk.binding, _DMM[mode])

    @staticmethod
    def _power_readback(reading):
        return {
            "output_enabled": _flag(reading.output_enabled, "output_enabled"),
            **{name: _finite(getattr(reading, name), name)
               for name in ("setpoint_v", "current_limit_a", "measured_v", "measured_a")},
        }

    def _read_dmm(self, id, mode):
        ir = self.sdk.binding
        reading = ir.IRDmmReading()
        expected = self._mode(mode, allow_any=True)
        self._call("IR_ReadDmm", self._handle(id), expected, c.byref(reading))
        if reading.valid != 1:
            raise StationReadbackError("SDK returned an invalid DMM reading")
        actual = next((name for name in _UNITS if self._mode(name) == reading.mode), None)
        if actual is None or (mode != "any" and actual != mode):
            raise StationReadbackError("SDK DMM mode readback does not match the expected mode")
        return {"value": _finite(reading.value, "DMM value"), "mode": actual, "unit": _UNITS[actual]}

    def read(self, id: str, channel: int | None = None) -> dict[str, bool | int | float | str]:
        device = self._device(id)
        handle = self._handle(id)
        ir = self.sdk.binding
        if device.driver in _POWER:
            selected = self._channel(device, channel)
            reading = ir.IRPowerReading()
            self._call("IR_ReadPower", handle, selected, c.byref(reading))
            return self._power_readback(reading)
        if channel is not None:
            raise ValueError("A channel is only valid for a power supply")
        if device.driver == "dmm6500":
            return self._read_dmm(id, self._dmm_expected[id])
        if device.driver in _BLACKBODY:
            reading = ir.IRBlackbodyReading()
            self._call("IR_ReadBlackbody", handle, c.byref(reading))
            return {"actual_c": _finite(reading.actual_c, "actual_c"),
                    "setpoint_c": _finite(reading.setpoint_c, "setpoint_c"),
                    "stable": _flag(reading.stable, "stable")}
        if device.driver == "cooler-modbus":
            reading = ir.IRCoolerReading()
            self._call("IR_ReadCooler", handle, c.byref(reading))
            if reading.valid != 1:
                raise StationReadbackError("SDK returned an invalid cooler reading")
            voltage = _finite(reading.voltage_mv, "voltage_mv")
            if not math.isclose(voltage, reading.raw_value / 100.0, rel_tol=0, abs_tol=1e-9):
                raise StationReadbackError("SDK cooler voltage does not match its raw value")
            return {"voltage_mv": voltage, "raw_value": reading.raw_value}
        raise ValueError(f"Unsupported instrument driver: {device.driver}")

    def set_dmm_mode(self, id: str, mode: str) -> None:
        device = self._device(id)
        if device.driver != "dmm6500":
            raise ValueError("This operation requires a DMM6500")
        code = self._mode(mode)
        self._call("IR_SetDmmMode", self._handle(id), code)
        # If subsequent reading fails, future reads still demand the requested mode.
        self._dmm_expected[id] = mode
        self._read_dmm(id, mode)

    def set_blackbody(self, id: str, target_c: float) -> float:
        device = self._device(id)
        if device.driver not in _BLACKBODY:
            raise ValueError("This operation requires a blackbody")
        target = _number(target_c, "target_c")
        default_minimum = -60.0 if device.driver == "pcn7-lt" else -5.0
        minimum = device.connection.get("min_setpoint_c", default_minimum)
        maximum = device.connection.get("max_setpoint_c", 100.0)
        if not minimum <= target <= maximum:
            raise ValueError("Blackbody target is outside the configured SDK setpoint window")
        readback = c.c_double()
        self._call("IR_SetBlackbody", self._handle(id), target, c.byref(readback))
        value = _finite(readback.value, "blackbody setpoint readback")
        if abs(value - target) > 0.01:
            raise StationReadbackError("SDK blackbody setpoint readback does not match the target")
        return value

    def set_power_output(self, id: str, channel: int, enabled: bool) -> dict[str, bool | float]:
        device = self._device(id)
        selected = self._channel(device, channel)
        if type(enabled) is not bool:
            raise ValueError("enabled must be a bool")
        reading = self.sdk.binding.IRPowerReading()
        self._call("IR_SetPowerOutput", self._handle(id), selected, int(enabled), c.byref(reading))
        result = self._power_readback(reading)
        if result["output_enabled"] != enabled:
            raise StationReadbackError("SDK power output readback does not match the request")
        return result

    def set_power_channel(self, id: str, channel: int, voltage_v: float,
                          current_limit_a: float) -> dict[str, bool | float]:
        device = self._device(id)
        selected = self._channel(device, channel)
        if device.driver != "it6332a":
            raise ValueError(f"{device.driver} does not support setting power voltage/current")
        voltage = _number(voltage_v, "voltage_v")
        current = _number(current_limit_a, "current_limit_a")
        if voltage < 0 or current <= 0:
            raise ValueError("Voltage must be nonnegative and current limit must be positive")
        reading = self.sdk.binding.IRPowerReading()
        self._call("IR_SetPowerChannel", self._handle(id), selected, voltage, current, c.byref(reading))
        result = self._power_readback(reading)
        # Same tolerances as the frozen IT6332A driver's physical setpoint readback.
        if abs(result["setpoint_v"] - voltage) > 0.05 or abs(result["current_limit_a"] - current) > 0.02:
            raise StationReadbackError("SDK power setpoint readback does not match the request")
        return result
