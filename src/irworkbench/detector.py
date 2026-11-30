"""Profile-driven detector writes through the frozen SDK; synchronous, one owner thread.

ACK evidence records protocol acceptance, never register readback or physical readiness.
There are no register defaults. The caller chooses profile, descriptor, settings and steps.
The power_ready callback must freshly enforce the site's power/interlock policy before
EACH frame (return exactly True or raise); it is deliberately not a cached boolean.
Closing a session neither changes nor proves the state of the detector power supply.
"""
from __future__ import annotations

import ctypes as c
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import threading


class DetectorStateError(RuntimeError):
    """The session or caller-supplied physical power evidence does not permit a write."""


def _integer(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def _number(value, label, minimum, maximum):
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and minimum <= value <= maximum
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{label} must be finite and in [{minimum}, {maximum}]")
    return value


def _code(value):
    return _integer(int(value, 0) if isinstance(value, str) else value, "register code", 0, 255)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate field: {key}")
        result[key] = value
    return result


def _read_jsonc(path):
    # The descriptor subset uses comments, unquoted identifier keys and trailing commas.
    # Tokenize quoted strings first so comment markers inside paths remain untouched.
    token = re.compile(r'"(?:\\.|[^"\\])*"|/\*[\s\S]*?\*/|//[^\r\n]*|[A-Za-z_$][\w$]*(?=\s*:)|,\s*(?=[}\]])')
    def replace(match):
        text = match.group()
        if text.startswith('"'):
            return text
        if text.startswith(("//", "/*", ",")):
            return " "
        return json.dumps(text)
    return json.loads(token.sub(replace, Path(path).read_text(encoding="utf-8-sig")),
                      object_pairs_hook=_unique,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"Nonfinite {value}")))


def _frames(frames):
    result = []
    for command, payload in frames:
        command = _code(command)
        if not isinstance(payload, bytes) or not 1 <= len(payload) <= 255:
            raise ValueError("Register payload must be 1..255 immutable bytes")
        result.append((command, payload))
    if not result:
        raise ValueError("A detector operation must contain at least one frame")
    return tuple(result)


class DetectorProfile:
    """Independent adapter for the documented feature/profile encoding, no SDK or IO writes.

    Additional detector models can supply another adapter implementing commands(step,
    settings) and gpol(value). Do not substitute SDK convenience commands with implicit
    TC002A encodings for a different profile.
    """
    STEPS = ("voltage", "clock", "config", "timing", "sample", "phase")

    def __init__(self, profile, descriptor):
        self._profile = json.loads(json.dumps(profile, allow_nan=False))
        self._descriptor = json.loads(json.dumps(descriptor, allow_nan=False))
        if self._profile["schema_version"] != 1 or self._descriptor["schema_version"] != 1:
            raise ValueError("Profile and descriptor schema_version must be 1")
        model = self._profile["detector"]["id"]
        if not isinstance(model, str) or model.casefold() != self._descriptor["model"].casefold():
            raise ValueError("Profile and feature descriptor detector models differ")
        self.model = model
        self._encoding = self._descriptor["detector_encoding"]
        if self._encoding["model"].casefold() != model.casefold():
            raise ValueError("Detector encoding model differs")
        self._settings = {}
        self._features = {}
        for node in self._descriptor["features"]:
            binding = node.get("binding", {})
            if binding.get("transport") == "detector_cmd":
                if "setting" in binding:
                    if binding["setting"] in self._settings:
                        raise ValueError("Duplicate detector setting binding")
                    self._settings[binding["setting"]] = node
                self._features[node["name"]] = node
        blob = self._encoding["config_blob"]
        commit = self._features["CommitConfigBits"]["binding"]
        if (_code(commit["cmd"]) != _code(blob["command"]) or
                commit["byte_length"] != blob["byte_length"]):
            raise ValueError("Configuration blob and feature commit binding differ")

    @classmethod
    def from_files(cls, profile_path, feature_path):
        return cls(_read_jsonc(profile_path), _read_jsonc(feature_path))

    def _setting(self, key, value):
        node = self._settings[key]
        check = _integer if node["type"] == "int" else _number
        result = check(value, key, node["min"], node["max"])
        increment = node.get("inc", 1)
        _number(increment, "feature increment", 1e-15, float("inf"))
        steps = (result - node["min"]) / increment
        if not math.isclose(steps, round(steps), rel_tol=0, abs_tol=1e-8):
            raise ValueError(f"{key} must respect the feature increment")
        return result

    def _command(self, key):
        return _code(self._settings[key]["binding"]["cmd"])

    def commands(self, step, settings):
        enc = self._encoding
        if step == "voltage":
            frames = []
            for group in enc["voltage_groups"]:
                values = self._profile["voltage_config"][group["group"]]
                if len(values) != len(group["codes"]):
                    raise ValueError("Voltage group length does not match descriptor")
                dac = group["dac"]
                offset, gain, divisor = dac.get("offset_v", 0), dac.get("gain", 1), dac.get("divisor", 1)
                _number(offset, "DAC offset", -1e12, 1e12)
                _number(gain, "DAC gain", 1e-15, 1e12)
                _number(divisor, "DAC divisor", 1e-15, 1e12)
                for command, value in zip(group["codes"], values):
                    _number(value, "voltage", 0, 5)
                    code = min(65535, max(0, math.floor((value - offset) * gain / divisor + 0.5)))
                    frames.append((_code(command), code.to_bytes(2, "little")))
            return _frames(frames)
        if step == "config":
            config, blob = self._profile["config_data"], enc["config_blob"]
            size = _code(config["byte_length"])
            if not size or size != blob["byte_length"] or blob["bit_order"] != "lsb0":
                raise ValueError("Configuration blob shape differs from feature descriptor")
            if _code(config["command"]) != _code(blob["command"]):
                raise ValueError("Configuration command differs from descriptor")
            fill = _integer(config["undefined_bit_value"], "undefined bit", 0, 1)
            payload = bytearray([255 * fill] * size)
            used = set()
            for field in config["fields"]:
                start = _integer(field["start_bit"], "start_bit", 0, size * 8 - 1)
                length = _integer(field["bit_length"], "bit_length", 1, size * 8 - start)
                value = field["value"]
                positions = range(start, start + length)
                if not isinstance(value, str) or len(value) != length or set(value) - {"0", "1"} or used.intersection(positions):
                    raise ValueError("Invalid or overlapping configuration bits")
                used.update(positions)
                for bit, digit in zip(positions, value):
                    mask = 1 << (bit % 8)
                    payload[bit // 8] = (payload[bit // 8] & ~mask) | (int(digit) * mask)
            return _frames([(_code(blob["command"]), bytes(payload))])
        if step in ("clock", "sample", "phase"):
            key = {"clock": "clock_mhz", "sample": "sample", "phase": "phase_ns"}[step]
            value = self._setting(key, settings[key])
            spec = enc[step]
            if step == "clock":
                _integer(value, key, spec["min_mhz"], spec["max_mhz"])
                code, width, suffix = spec["divider_base"] // value, spec["bytes"], b""
            elif step == "sample":
                code = _integer(value, key, spec["min_index"], spec["max_index"])
                width, suffix = spec["bytes"], b""
            else:
                scale = _number(spec["ns_per_code"], "phase scale", 1e-15, 1e12)
                code = math.floor(value * scale + 0.5)
                width = spec["code_bytes"]
                suffix = bytes.fromhex(spec["suffix"].removeprefix("0x"))
            width = _integer(width, "encoding width", 1, 4)
            _integer(code, "encoded value", 0, (1 << (8 * width)) - 1)
            return _frames([(self._command(key), code.to_bytes(width, "little") + suffix)])
        if step == "timing":
            integration, hz, empty = (self._setting(key, settings[key]) for key in
                                      ("integration_us", "frame_hz", "empty_us"))
            spec = enc["timing"]
            _integer(hz, "frame_hz", 1, spec["max_frame_hz"])
            _integer(integration, "integration_us", 1, min(spec["max_integration_us"], spec["frame_period_us"] // hz))
            _integer(empty, "empty_us", 0, spec["max_empty_us"])
            width = _integer(spec["bytes"], "timing width", 1, 4)
            return _frames([(self._command(key), _integer(value, key, 0, (1 << (8 * width)) - 1).to_bytes(width, "little"))
                            for key, value in (("integration_us", integration), ("empty_us", empty))])
        raise ValueError(f"Unknown detector step: {step}")

    def gpol(self, value):
        node = self._features["GpolVoltageV"]
        _number(value, "GPOL voltage", node["min"], node["max"])
        scale = _number(node["binding"]["scale"], "GPOL scale", 1e-15, 1e12)
        code = _integer(math.floor(value * scale + 0.5), "GPOL code", 0, 65535)
        return _frames([(_code(node["binding"]["cmd"]), code.to_bytes(2, "little"))])


@dataclass(frozen=True)
class DetectorAck:
    sequence: int
    operation: str
    command: int
    payload: bytes
    acknowledged_at_utc: str
    evidence: str = "protocol_ack"


class Detector:
    """Explicit detector session. State: closed/open/ready/uncertain.

    initialize(steps, settings) means only the explicitly selected steps were ACKed;
    ready does not claim all possible profile steps, physical power or register readback.
    After uncertain writes, close and reopen before an explicit reinitialization.
    power_ready is a caller-owned fresh interlock check, invoked before every frame.
    """
    def __init__(self, sdk, connection, profile, *, power_ready=None):
        self.sdk, self.profile = sdk, profile
        self._connection = json.dumps(dict(connection), ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._owner = threading.get_ident()
        self._handle = None
        self._state = "closed"
        self._acks = []
        self._power_ready = power_ready

    def _check_owner(self):
        if threading.get_ident() != self._owner:
            raise RuntimeError("Detector must be used on its construction thread")

    @property
    def state(self):
        self._check_owner()
        return self._state

    @property
    def is_open(self):
        self._check_owner()
        return self._handle is not None

    @property
    def ack_history(self):
        self._check_owner()
        return tuple(self._acks)

    def _call(self, function, *args):
        return self.sdk.binding.call_sdk(self.sdk.libraries.station, function, *args)

    def open(self):
        self._check_owner()
        if self._handle is not None:
            return
        ir = self.sdk.binding
        handle = ir.HANDLE()
        self._call("IR_OpenDevice", ir.IR_DETECTOR_SERIAL, self._connection, c.byref(handle))
        if not handle.value:
            raise DetectorStateError("SDK succeeded with a null detector handle")
        self._handle, self._state = handle.value, "open"
        self._acks.clear()

    def close(self):
        self._check_owner()
        if self._handle is None:
            return
        # Even a retained handle must not retain prior configuration readiness.
        self._state = "uncertain"
        ir = self.sdk.binding
        try:
            self._call("IR_CloseDevice", self._handle)
        except ir.SdkCallError as error:
            if error.status in (ir.IR_IO_ERROR, ir.IR_INVALID_HANDLE):
                self._handle, self._state = None, "closed"
            raise
        else:
            self._handle, self._state = None, "closed"

    def _require(self, ready=False):
        self._check_owner()
        if self._state not in (("ready",) if ready else ("open", "ready")):
            raise DetectorStateError(f"Detector is {self._state}; explicit open/initialization required")

    def _write(self, operation, frames):
        frames = _frames(frames)
        completed = []
        try:
            for command, payload in frames:
                if self._power_ready is None or self._power_ready() is not True:
                    raise DetectorStateError("Fresh caller power evidence is required before each detector write")
                data = (c.c_uint8 * len(payload)).from_buffer_copy(payload)
                self._call("IR_SetDetectorRegister", self._handle, command, data, len(payload))
                ack = DetectorAck(len(self._acks) + 1, operation, command, payload,
                                  datetime.now(timezone.utc).isoformat())
                self._acks.append(ack)
                completed.append(ack)
        except BaseException:
            self._state = "uncertain"
            raise
        return tuple(completed)

    def initialize(self, steps, settings):
        self._require()
        if isinstance(steps, str):
            raise ValueError("Select an explicit nonempty sequence of distinct steps")
        steps = tuple(steps)
        if not steps or any(not isinstance(step, str) for step in steps) or len(set(steps)) != len(steps):
            raise ValueError("Select an explicit nonempty sequence of distinct steps")
        # Encode and validate the entire plan before the first write.
        frames = _frames(frame for step in steps for frame in self.profile.commands(step, settings))
        result = self._write("initialize:" + ",".join(steps), frames)
        self._state = "ready"
        return result

    def set_tint(self, integration_us, *, frame_hz, empty_us):
        self._require(ready=True)
        return self._write("tint", self.profile.commands("timing", dict(
            integration_us=integration_us, frame_hz=frame_hz, empty_us=empty_us)))

    def set_phase(self, phase_ns):
        self._require(ready=True)
        return self._write("phase", self.profile.commands("phase", {"phase_ns": phase_ns}))

    def set_gpol(self, voltage_v):
        self._require(ready=True)
        return self._write("gpol", self.profile.gpol(voltage_v))
