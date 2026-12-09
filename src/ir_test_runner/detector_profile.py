"""Zero-Qt detector profile & CC protocol engine (``schema_version == 1``).

This module is the pure-Python port of the desktop ``optmeas-usb`` detector profile
engine (``detector_config/DetectorProfile.cpp``) plus the CC command encodings used by
``irworkbench/detector.py``.  It imports no Qt, opens no port and calls no SDK: it only
turns a JSONC profile into validated ``(command, payload)`` register frames.

Two integration-time strategies are supported, exactly like the desktop tool:

``integration_time_config.mode == "default"``
    The detector keeps its firmware integration timer; the host sends the dedicated
    ``0x50`` (integration) and ``0x51`` (blank/empty) commands with a little-endian
    payload (3 bytes for the TC002A / 615B / S07 family).

``integration_time_config.mode == "fields"``
    The detector has no timing command: the integration and blank periods are packed
    into configuration bitfields of the ``0x52`` shadow blob (HMS10 / SWS102 / SW6152).
    A field may be split into **several non-contiguous segments** by ``FORCE0`` filler
    bits (HMS10 ``TINT_HIGH`` = bit 148..167 + 169..170 with ``FORCE0`` at 168,
    ``TINT_LOW`` = bit 171..188 + 190..193 with ``FORCE0`` at 189).  Segments of one id
    are concatenated **LSB first in increasing ``start_bit`` order**, which is what
    ``DetectorProfile::writeUnsignedFields`` does; the filler bits are never touched.

Bit conventions (identical to the profile JSON format):

* ``config_data.fields[].value`` and ``set_field(..., "101")`` are written from
  ``start_bit`` upwards: the **first character is ``start_bit``**, i.e. the least
  significant bit of :meth:`DetectorConfigProfile.get_field_int`.
* The shadow blob is ``bytearray`` with LSB0 bit numbering
  (``byte[abs_bit // 8]``, ``mask = 1 << (abs_bit % 8)``).

Everything that mutates the shadow blob is atomic: the new bytes are built aside and
committed only after the whole field/cycle write validated, so a rejected value never
leaves a half-written profile behind.
"""
from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, replace
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "ConfigFieldSegment",
    "DEFAULT_ENCODING",
    "DetectorConfigProfile",
    "parse_jsonc",
]

#: The only configuration blob command accepted by the current protocol generation.
CONFIG_COMMAND = 0x52

#: Standard CC encodings (TC002A / 615B / S07 family), see ``config/features/tc002a.jsonc``.
DEFAULT_ENCODING: dict[str, Any] = {
    "clock": {"command": 0x65, "min_mhz": 2, "max_mhz": 320, "divider_base": 320, "bytes": 1},
    "sample": {"command": 0x62, "min_index": 0, "max_index": 255, "bytes": 1},
    "phase": {"command": 0x66, "ns_per_code": 35.84, "code_bytes": 2, "suffix": b"\x01"},
    "timing": {
        "integration_command": 0x50,
        "empty_command": 0x51,
        "frame_period_us": 1_000_000,
        "max_frame_hz": 1_000_000,
        "max_integration_us": 1_000_000,
        "max_empty_us": 16_777_215,
        "bytes": 3,
    },
    "gpol": {"command": 0x21, "scale": 13107.0, "min_volts": 0.0, "max_volts": 5.0},
}

_VOLTAGE_GROUP_LENGTHS = {"fine": 4, "normal": 4, "bias": 11}
_MODE_DEFAULT = "default"
_MODE_FIELDS = "fields"
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
_NUMBER = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?")


# --------------------------------------------------------------------------- JSONC
def parse_jsonc(text: str) -> dict[str, Any]:
    """Parse JSONC (``//`` / ``/* */`` comments, trailing commas, bare keys).

    Quoted strings are scanned first so comment markers and commas inside string
    values (paths, ``"0x52"``, messages) are preserved verbatim.
    """
    collapsed = _strip_jsonc(text)
    try:
        document = json.loads(collapsed)
    except json.JSONDecodeError as error:  # pragma: no cover - message shaping only
        raise ValueError(
            f"JSONC 语法错误（偏移 {error.pos}）：{error.msg}") from error
    if not isinstance(document, dict):
        raise ValueError("JSONC root must be an object")
    return document


def _strip_jsonc(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError("JSONC source must be a string")
    source = text.lstrip("\ufeff")
    out: list[str] = []
    index, size = 0, len(source)
    while index < size:
        char = source[index]
        if char == '"':
            end = _scan_string(source, index)
            out.append(source[index:end])
            index = end
            continue
        if char == "/" and index + 1 < size:
            following = source[index + 1]
            if following == "/":
                end = source.find("\n", index + 2)
                index = size if end < 0 else end
                out.append(" ")
                continue
            if following == "*":
                end = source.find("*/", index + 2)
                if end < 0:
                    raise ValueError("unterminated /* */ comment in JSONC source")
                out.append(" " + "\n" * source.count("\n", index, end))
                index = end + 2
                continue
        if char != ",":
            out.append(char)
            index += 1
            continue
        # A comma: drop it when only whitespace separates it from '}' or ']'.
        lookahead = index + 1
        while lookahead < size and source[lookahead] in " \t\r\n":
            lookahead += 1
        out.append(" " if lookahead < size and source[lookahead] in "}]" else ",")
        index += 1
    return _quote_bare_keys("".join(out))


def _scan_string(source: str, start: int) -> int:
    """Return the index right after the closing quote of the string at ``start``."""
    index, size = start + 1, len(source)
    while index < size:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return index + 1
        index += 1
    raise ValueError("unterminated string in JSONC source")


def _quote_bare_keys(text: str) -> str:
    """Quote unquoted identifier keys (``model:`` -> ``"model":``), strings untouched."""
    out: list[str] = []
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if char == '"':
            end = _scan_string(text, index)
            out.append(text[index:end])
            index = end
            continue
        if char.isalpha() or char in "_$":
            match = _IDENTIFIER.match(text, index)
            if match is not None:
                word = match.group()
                after = match.end()
                lookahead = after
                while lookahead < size and text[lookahead] in " \t\r\n":
                    lookahead += 1
                out.append(f'"{word}"' if lookahead < size and text[lookahead] == ":" else word)
                index = after
                continue
        out.append(char)
        index += 1
    return "".join(out)


# ----------------------------------------------------------------------- validation
def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _optional_text(value: Any, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    return value.strip()


def _require_int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def _require_number(value: Any, label: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number in [{minimum}, {maximum}]")
    number = float(value)
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{label} must be a finite number in [{minimum}, {maximum}]")
    return number


def _flash_number(value: Any, label: str, minimum: float, maximum: float) -> float:
    """Read a descriptor number, tolerating a numeric string (``"13107.0"``)."""
    if isinstance(value, str) and _NUMBER.fullmatch(value.strip()):
        value = float(value.strip())
    return _require_number(value, label, minimum, maximum)


def _parse_int_literal(value: Any, label: str, minimum: int, maximum: int) -> int:
    """Accept ``82``, ``"0x52"`` or a bare hex literal such as ``"4C"``."""
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer or a 0x-prefixed hex string")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{label} must not be empty")
        try:
            if text[:2].lower() == "0x":
                number = int(text, 16)
            elif re.fullmatch(r"[0-9a-fA-F]+", text) and re.search(r"[a-fA-F]", text):
                number = int(text, 16)
            else:
                number = int(text, 10)
        except ValueError:
            raise ValueError(f"{label} is not a valid integer or hex literal: {value!r}") from None
    else:
        raise ValueError(f"{label} must be an integer or a 0x-prefixed hex string")
    if not minimum <= number <= maximum:
        raise ValueError(f"{label} must be in [{minimum}, {maximum}]")
    return number


def _parse_cmd_literal(value: Any, label: str) -> int:
    """Parse a raw CC command byte: ``82``, ``"0x52"`` or the bare hex ``"52"``."""
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer or a hexadecimal command byte")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if text[:2].lower() == "0x":
            text = text[2:]
        if not re.fullmatch(r"[0-9a-fA-F]{1,2}", text):
            raise ValueError(f"{label} must be a hexadecimal command byte, got {value!r}")
        number = int(text, 16)
    else:
        raise ValueError(f"{label} must be an integer or a hexadecimal command byte")
    if not 0 <= number <= 255:
        raise ValueError(f"{label} must be in [0, 255]")
    return number


def _parse_bit_string(value: Any, width: int, label: str) -> str:
    """Validate a ``char[0] -> start_bit`` bit string of exactly ``width`` digits."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a bit string of {width} characters")
    text = value.strip().replace(" ", "").replace("_", "")
    if len(text) != width:
        raise ValueError(f"{label} must contain exactly {width} bits, got {len(text)}")
    if set(text) - {"0", "1"}:
        raise ValueError(f"{label} may only contain '0' and '1'")
    return text


def _bits_from_value(value: Any, width: int, label: str) -> str:
    """Normalize ``str`` / ``int`` / ``bool`` into a ``char[0] -> start_bit`` bit string.

    A plain string is a field value exactly like ``config_data.fields[].value`` and must
    therefore be ``width`` characters long.  A ``0b``-prefixed literal and an ``int`` are
    numbers and only need to fit the field.
    """
    if isinstance(value, bool):
        return _bits_from_value(int(value), width, label)
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{label} must not be negative")
        if value.bit_length() > width:
            raise ValueError(f"{label} value {value} does not fit in {width} bits")
        return format(value, f"0{width}b")[::-1]
    if isinstance(value, str):
        text = value.strip().replace(" ", "").replace("_", "")
        if text[:2].lower() == "0b":
            digits = text[2:]
            if not digits or set(digits) - {"0", "1"}:
                raise ValueError(f"{label} is not a valid 0b binary literal: {value!r}")
            return _bits_from_value(int(digits, 2), width, label)
        return _parse_bit_string(text, width, label)
    raise ValueError(f"{label} must be a bit string, an integer or a bool")


def _text_list(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
        raise ValueError(f"{label} must be a non-empty array of field ids")
    result: list[str] = []
    for item in value:
        text = _require_text(item, f"{label}[]")
        if text in result:
            raise ValueError(f"{label} contains a duplicate field id: {text}")
        result.append(text)
    return tuple(result)


def _llround(value: float) -> int:
    """C ``llround`` for non-negative values (round half away from zero)."""
    if value < 0:
        return -math.floor(-value + 0.5)
    return math.floor(value + 0.5)


# -------------------------------------------------------------------------- fields
@dataclass(frozen=True)
class ConfigFieldSegment:
    """One contiguous ``(start_bit, bit_length)`` slice of a logical configuration field."""

    id: str
    name: str
    start_bit: int
    bit_length: int
    value: str
    description: str = ""

    @property
    def end_bit(self) -> int:
        return self.start_bit + self.bit_length - 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "start_bit": self.start_bit,
            "bit_length": self.bit_length,
            "value": self.value,
        }


# ------------------------------------------------------------------------- profile
class DetectorConfigProfile:
    """Validated ``schema_version == 1`` detector profile with a mutable shadow blob."""

    MODE_DEFAULT = _MODE_DEFAULT
    MODE_FIELDS = _MODE_FIELDS

    def __init__(
        self,
        *,
        schema_version: int,
        detector_id: str,
        detector_name: str,
        revision: str,
        description: str,
        voltages: Mapping[str, tuple[float, ...]] | None,
        integration_time_mode: str,
        integration_field_ids: tuple[str, ...],
        blank_field_ids: tuple[str, ...],
        command: int,
        byte_length: int,
        undefined_bit_value: int,
        fields: Sequence[ConfigFieldSegment],
        config_data: bytearray,
    ) -> None:
        self.schema_version = schema_version
        self.detector_id = detector_id
        self.detector_name = detector_name
        self.revision = revision
        self.description = description
        self.voltages = dict(voltages) if voltages is not None else None
        self.integration_time_mode = integration_time_mode
        self.integration_field_ids = tuple(integration_field_ids)
        self.blank_field_ids = tuple(blank_field_ids)
        self.command = command
        self.byte_length = byte_length
        self.undefined_bit_value = undefined_bit_value
        self.fields: list[ConfigFieldSegment] = list(fields)
        self._config_data = bytearray(config_data)
        self._field_groups: dict[str, list[ConfigFieldSegment]] = {}
        self._field_groups_ci: dict[str, list[str]] = {}
        self._reindex()

    # -- constructors -------------------------------------------------------
    @classmethod
    def from_jsonc_file(cls, path: Path | str) -> "DetectorConfigProfile":
        source = Path(path).expanduser().read_text(encoding="utf-8-sig")
        return cls.from_jsonc_text(source)

    @classmethod
    def from_jsonc_text(cls, text: str) -> "DetectorConfigProfile":
        return cls.from_dict(parse_jsonc(text))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DetectorConfigProfile":
        document = _require_mapping(data, "profile root")
        schema_version = _require_int(document.get("schema_version"), "schema_version", 1, 1)

        detector = _require_mapping(document.get("detector"), "detector")
        detector_id = _require_text(detector.get("id"), "detector.id")
        detector_name = _require_text(detector.get("name"), "detector.name")
        revision = _optional_text(detector.get("revision"), "detector.revision")
        description = _optional_text(detector.get("description"), "detector.description")

        voltages = _parse_voltages(document.get("voltage_config"))
        mode, integration_ids, blank_ids = _parse_integration_config(
            document.get("integration_time_config"))

        config = _require_mapping(document.get("config_data"), "config_data")
        command = _parse_int_literal(config.get("command"), "config_data.command", 0, 255)
        if command != CONFIG_COMMAND:
            raise ValueError(
                f"config_data.command must be 0x{CONFIG_COMMAND:02X} "
                f"(the only configuration blob command), got 0x{command:02X}")
        byte_length = _parse_int_literal(config.get("byte_length"), "config_data.byte_length", 1, 4096)
        undefined = _require_int(
            config.get("undefined_bit_value", 0), "config_data.undefined_bit_value", 0, 1)

        raw_fields = config.get("fields")
        if (not isinstance(raw_fields, Sequence) or isinstance(raw_fields, (str, bytes))
                or not raw_fields):
            raise ValueError("config_data.fields must be a non-empty array")

        total_bits = byte_length * 8
        occupied = bytearray(total_bits)
        config_data = bytearray([0xFF if undefined else 0x00] * byte_length)
        segments: list[ConfigFieldSegment] = []
        for index, raw in enumerate(raw_fields):
            label = f"config_data.fields[{index}]"
            entry = _require_mapping(raw, label)
            field_id = _require_text(entry.get("id"), f"{label}.id")
            name = _optional_text(entry.get("name"), f"{label}.name") or field_id
            start = _require_int(entry.get("start_bit"), f"{label}.start_bit", 0, total_bits - 1)
            length = _require_int(entry.get("bit_length"), f"{label}.bit_length", 1, total_bits - start)
            bits = _parse_bit_string(entry.get("value"), length, f"{label}.value")
            for offset, digit in enumerate(bits):
                absolute = start + offset
                if occupied[absolute]:
                    raise ValueError(f"field {field_id} overlaps another field at bit {absolute}")
                occupied[absolute] = 1
                mask = 1 << (absolute % 8)
                if digit == "1":
                    config_data[absolute // 8] |= mask
                else:
                    config_data[absolute // 8] &= ~mask
            segments.append(ConfigFieldSegment(
                id=field_id,
                name=name,
                start_bit=start,
                bit_length=length,
                value=bits,
                description=_optional_text(entry.get("description"), f"{label}.description"),
            ))
        # ``DetectorProfile::writeUnsignedFields`` walks the fields in start_bit order.
        segments.sort(key=lambda segment: segment.start_bit)

        if mode == _MODE_FIELDS:
            known = {segment.id for segment in segments}
            for field_id in integration_ids + blank_ids:
                if field_id not in known:
                    raise ValueError(
                        f"integration_time_config references an unknown field: {field_id}")

        return cls(
            schema_version=schema_version,
            detector_id=detector_id,
            detector_name=detector_name,
            revision=revision,
            description=description,
            voltages=voltages,
            integration_time_mode=mode,
            integration_field_ids=integration_ids,
            blank_field_ids=blank_ids,
            command=command,
            byte_length=byte_length,
            undefined_bit_value=undefined,
            fields=segments,
            config_data=config_data,
        )

    # -- introspection -------------------------------------------------------
    @property
    def model(self) -> str:
        """Detector model id (``detector.id``)."""
        return self.detector_id

    @property
    def timing_mode(self) -> str:
        return self.integration_time_mode

    @property
    def total_bits(self) -> int:
        return self.byte_length * 8

    def field_ids(self) -> list[str]:
        """Unique field ids in first-seen (``start_bit``) order."""
        return [entry["id"] for entry in self.list_fields()]

    def segments(self, field_id: str) -> tuple[tuple[int, int], ...]:
        """``(start_bit, bit_length)`` slices of ``field_id`` in ascending bit order."""
        return tuple((segment.start_bit, segment.bit_length)
                     for segment in self._segments_of(field_id))

    def list_fields(self) -> list[dict[str, Any]]:
        """Grouped field description (``total_bits`` / ``segments`` / current value)."""
        grouped: dict[str, dict[str, Any]] = {}
        for segment in self.fields:
            entry = grouped.get(segment.id)
            if entry is None:
                entry = grouped[segment.id] = {
                    "id": segment.id,
                    "name": segment.name,
                    "total_bits": 0,
                    "segments": [],
                    "bits": [],
                    "description": segment.description,
                }
            entry["total_bits"] += segment.bit_length
            entry["segments"].append((segment.start_bit, segment.bit_length))
            entry["bits"].append(segment.value)
        result: list[dict[str, Any]] = []
        for entry in grouped.values():
            bits = "".join(entry.pop("bits"))
            entry["current_bits"] = bits
            entry["current_int"] = int(bits[::-1], 2) if bits else 0
            result.append(entry)
        return result

    def get_field_bits(self, field_id: str) -> str:
        """Concatenated ``char[0] -> start_bit`` bits, segments in ascending bit order."""
        return "".join(segment.value for segment in self._segments_of(field_id))

    def get_field_int(self, field_id: str) -> int:
        """Integer value of the field (bit *k* of the result is ``get_field_bits()[k]``)."""
        bits = self.get_field_bits(field_id)
        return int(bits[::-1], 2) if bits else 0

    @property
    def config_data(self) -> bytearray:
        """Live shadow ``0x52`` blob (LSB0 bit order); mutate through the profile methods."""
        return self._config_data

    def config_bytes(self) -> bytes:
        return bytes(self._config_data)

    def config_data_hex(self) -> str:
        return " ".join(f"{byte:02X}" for byte in self._config_data)

    def command_frame(self) -> tuple[int, bytes]:
        """The commit frame for the current shadow blob: ``(0x52, config_bytes)``."""
        return self.command, bytes(self._config_data)

    def clone(self) -> "DetectorConfigProfile":
        clone = copy.deepcopy(self)
        clone._reindex()
        return clone

    def adopt_bytes(self, payload: bytes | bytearray) -> None:
        """Adopt a raw ``0x52`` payload as the shadow blob and resync every field value.

        Needed after an R&D escape-hatch raw ``0x52`` write: without it the profile would
        keep the pre-write blob and the next ``set_field`` would silently roll the bits it
        does not own back to stale values.
        """
        if not isinstance(payload, (bytes, bytearray)):
            raise ValueError("payload must be bytes or a bytearray")
        if len(payload) != self.byte_length:
            raise ValueError(
                f"payload must be exactly {self.byte_length} bytes, got {len(payload)}")
        self._config_data = bytearray(payload)
        self.fields = [replace(segment, value=_segment_bits(self._config_data, segment))
                       for segment in self.fields]
        self._reindex()

    def adopt(self, other: "DetectorConfigProfile") -> None:
        """Copy another compatible profile's shadow state into this one (commit/rollback).

        Used by the driver helpers so a caller's persistent profile only ever advances to
        a configuration that was actually acknowledged by the detector.
        """
        if not isinstance(other, DetectorConfigProfile):
            raise ValueError("adopt expects a DetectorConfigProfile")
        if other.byte_length != self.byte_length or other.command != self.command:
            raise ValueError("cannot adopt a profile with a different configuration blob shape")
        self._commit(other.config_bytes(), other.fields)

    # -- mutation ------------------------------------------------------------
    def set_field(self, field_id: str, value: str | int | bool) -> tuple[int, bytes]:
        """Write one field (all of its segments) into the shadow blob.

        ``value`` is a ``char[0] -> start_bit`` bit string exactly as long as the field
        (the ``config_data.fields[].value`` convention), a ``0b`` binary literal, an
        integer (LSB first) or a bool.  ``FORCE0`` filler bits between the segments are
        never modified.  Returns ``(command_byte, config_bytes)``; on any validation
        error nothing changes.
        """
        resolved_id = self._resolve_field_id(field_id)
        segments = self._field_groups[resolved_id]
        width = sum(segment.bit_length for segment in segments)
        bits = _bits_from_value(value, width, f"field {resolved_id}")
        candidate = bytearray(self._config_data)
        updated = list(self.fields)
        cursor = 0
        for position, segment in enumerate(updated):
            if segment.id != resolved_id:
                continue
            slice_bits = []
            for offset in range(segment.bit_length):
                absolute = segment.start_bit + offset
                mask = 1 << (absolute % 8)
                digit = bits[cursor]
                cursor += 1
                slice_bits.append(digit)
                if digit == "1":
                    candidate[absolute // 8] |= mask
                else:
                    candidate[absolute // 8] &= ~mask
            updated[position] = replace(segment, value="".join(slice_bits))
        self._commit(candidate, updated)
        return self.command, bytes(self._config_data)

    def set_integration_timing(
        self,
        integration_us: int,
        frame_hz: int = 50,
        *,
        clock_mhz: int = 10,
        descriptor: Mapping[str, Any] | None = None,
    ) -> tuple[str, tuple[tuple[int, bytes], ...]]:
        """Encode the requested integration time for this profile's timing mode.

        Returns ``("default", frames)`` for the ``0x50``/``0x51`` family or
        ``("fields", ((0x52, shadow_blob),))`` after packing the cycle counts into the
        profile bitfields.  The frame period is validated **before** any mutation.
        """
        integration_us = _require_int(integration_us, "integration_us", 1, 1_000_000_000)
        frame_hz = _require_int(frame_hz, "frame_hz", 1, 1_000_000_000)
        clock_mhz = _require_int(clock_mhz, "clock_mhz", 1, 100_000)
        encoding = _resolve_encoding(descriptor)
        timing = encoding["timing"]
        if frame_hz > int(timing["max_frame_hz"]):
            raise ValueError(
                f"frame_hz {frame_hz} exceeds the profile maximum {timing['max_frame_hz']}")
        period_us = int(timing["frame_period_us"])
        frame_budget_us = period_us // frame_hz
        if integration_us > frame_budget_us:
            raise ValueError(
                f"integration_us {integration_us} exceeds the {frame_budget_us} us frame period "
                f"(frame_hz {frame_hz})")
        blank_us = frame_budget_us - integration_us

        if self.integration_time_mode != _MODE_FIELDS:
            return _MODE_DEFAULT, _timing_frames(encoding, integration_us, blank_us)

        clock_hz = clock_mhz * 1_000_000
        frame_cycles = _llround(clock_hz / frame_hz)
        integration_cycles = _llround(integration_us * clock_hz / 1_000_000)
        if integration_cycles > frame_cycles:
            raise ValueError(
                f"integration time {integration_us} us exceeds the frame period in clock cycles "
                f"({integration_cycles} > {frame_cycles})")
        blank_cycles = frame_cycles - integration_cycles
        integration_ids = tuple(self._resolve_field_id(item) for item in self.integration_field_ids)
        blank_ids = tuple(self._resolve_field_id(item) for item in self.blank_field_ids)
        candidate = bytearray(self._config_data)
        updated = list(self.fields)
        _write_unsigned(candidate, updated, integration_ids, integration_cycles, "integration")
        _write_unsigned(candidate, updated, blank_ids, blank_cycles, "blank")
        self._commit(candidate, updated)
        return _MODE_FIELDS, ((self.command, bytes(self._config_data)),)

    # -- pure frame builders -------------------------------------------------
    @staticmethod
    def build_gpol_frame(
        voltage_v: float,
        *,
        descriptor: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[int, bytes], ...]:
        """Encode the GPOL bias voltage with the descriptor DAC formula when supplied."""
        encoding = _resolve_encoding(descriptor)
        gpol = encoding["gpol"]
        voltage = _require_number(
            voltage_v, "voltage_v", float(gpol["min_volts"]), float(gpol["max_volts"]))
        code = math.floor(voltage * float(gpol["scale"]) + 0.5)
        if not 0 <= code <= 0xFFFF:
            raise ValueError(f"GPOL code {code} does not fit in 16 bits")
        return ((int(gpol["command"]), code.to_bytes(2, "little")),)

    @staticmethod
    def build_timing_frames(
        clock_mhz: int,
        phase_ns: int,
        sample_code: int,
        *,
        descriptor: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[int, bytes], ...]:
        """Encode the clock divider, sample point and phase (``0x65``/``0x62``/``0x66``)."""
        clock_mhz = _require_int(clock_mhz, "clock_mhz", 1, 100_000)
        phase_ns = _require_int(phase_ns, "phase_ns", 0, 1_000_000)
        sample_code = _require_int(sample_code, "sample_code", 0, 1_000_000)
        encoding = _resolve_encoding(descriptor)

        clock = encoding["clock"]
        _require_int(clock_mhz, "clock_mhz", int(clock["min_mhz"]), int(clock["max_mhz"]))
        divider_base = int(clock["divider_base"])
        divider = divider_base // clock_mhz
        clock_bytes = int(clock["bytes"])
        if not 1 <= divider <= (1 << (8 * clock_bytes)) - 1:
            raise ValueError(f"clock divider {divider} does not fit in {clock_bytes} bytes")

        sample = encoding["sample"]
        sample_code = _require_int(
            sample_code, "sample_code", int(sample["min_index"]), int(sample["max_index"]))
        sample_bytes = int(sample["bytes"])

        phase = encoding["phase"]
        phase_code = math.floor(phase_ns * float(phase["ns_per_code"]) + 0.5)
        code_bytes = int(phase["code_bytes"])
        if not 0 <= phase_code <= (1 << (8 * code_bytes)) - 1:
            raise ValueError(f"phase code {phase_code} does not fit in {code_bytes} bytes")

        return (
            (int(clock["command"]), divider.to_bytes(clock_bytes, "little")),
            (int(sample["command"]), sample_code.to_bytes(sample_bytes, "little")),
            (int(phase["command"]), phase_code.to_bytes(code_bytes, "little") + bytes(phase["suffix"])),
        )

    @staticmethod
    def parse_raw_cmd(
        cmd_hex: str | int,
        payload_hex: str | bytes | bytearray,
    ) -> tuple[tuple[int, bytes], ...]:
        """Validate a raw R&D escape-hatch frame (command ``0..255``, payload ``1..255``)."""
        command = _parse_cmd_literal(cmd_hex, "cmd_hex")
        payload = parse_hex_payload(payload_hex)
        return ((command, payload),)

    # -- internals -----------------------------------------------------------
    def _reindex(self) -> None:
        """Rebuild the exact / case-insensitive ``field id -> segments`` indexes."""
        groups: dict[str, list[ConfigFieldSegment]] = {}
        for segment in self.fields:
            groups.setdefault(segment.id, []).append(segment)
        folded: dict[str, list[str]] = {}
        for field_id in groups:
            folded.setdefault(field_id.casefold(), []).append(field_id)
        self._field_groups = groups
        self._field_groups_ci = folded

    def _resolve_field_id(self, field_id: str) -> str:
        """Exact id first, then a **unique** case-insensitive match (``"itr"`` -> ``"ITR"``)."""
        if not isinstance(field_id, str) or not field_id.strip():
            raise ValueError("field id must be a non-empty string")
        wanted = field_id.strip()
        if wanted in self._field_groups:
            return wanted
        candidates = self._field_groups_ci.get(wanted.casefold(), [])
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise ValueError(
                f"ambiguous configuration field {wanted!r}: matches {sorted(candidates)}")
        raise ValueError(f"unknown configuration field: {wanted}")

    def _segments_of(self, field_id: str) -> list[ConfigFieldSegment]:
        return self._field_groups[self._resolve_field_id(field_id)]

    def _commit(self, config_data: bytearray, fields: Sequence[ConfigFieldSegment]) -> None:
        if len(config_data) != self.byte_length:
            raise ValueError("configuration blob length changed")
        self._config_data[:] = config_data
        self.fields = list(fields)
        self._reindex()

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return (f"DetectorConfigProfile(model={self.detector_id!r}, "
                f"mode={self.integration_time_mode!r}, fields={len(self.fields)}, "
                f"bytes={self.byte_length})")


# ------------------------------------------------------------------- hex payloads
def parse_hex_payload(payload_hex: str | bytes | bytearray) -> bytes:
    """Parse ``"01 02 03"`` / ``"0x01,0x02"`` / ``"010203"`` / raw bytes into 1..255 bytes."""
    if isinstance(payload_hex, (bytes, bytearray)):
        payload = bytes(payload_hex)
    elif isinstance(payload_hex, str):
        tokens = [token for token in re.split(r"[\s,;:|\-]+", payload_hex.strip()) if token]
        if not tokens:
            raise ValueError("payload_hex must contain at least one byte")
        digits: list[str] = []
        for token in tokens:
            text = token[2:] if token[:2].lower() == "0x" else token
            if not re.fullmatch(r"[0-9a-fA-F]+", text):
                raise ValueError(f"payload_hex byte is not hexadecimal: {token!r}")
            if len(text) % 2:
                raise ValueError(f"payload_hex byte group has an odd length: {token!r}")
            digits.extend(text[index:index + 2] for index in range(0, len(text), 2))
        payload = bytes(int(digit, 16) for digit in digits)
    else:
        raise ValueError("payload_hex must be a hex string or bytes")
    if not 1 <= len(payload) <= 255:
        raise ValueError(f"payload must be 1..255 bytes, got {len(payload)}")
    return payload


# --------------------------------------------------------------------- encodings
def _resolve_encoding(descriptor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge the standard CC encoding with a descriptor's ``detector_encoding`` block."""
    encoding = copy.deepcopy(DEFAULT_ENCODING)
    if descriptor is None:
        return encoding
    document = _require_mapping(descriptor, "descriptor")
    block: Any = document.get("detector_encoding", document)
    block = _require_mapping(block, "descriptor.detector_encoding")

    for name in ("clock", "sample", "phase", "timing"):
        node = block.get(name)
        if node is None:
            continue
        node = _require_mapping(node, f"detector_encoding.{name}")
        merged = encoding[name]
        for key, value in node.items():
            if key == "suffix":
                merged["suffix"] = _parse_suffix(value)
            elif key in merged:
                merged[key] = value
    _apply_feature_bindings(document, encoding)
    _validate_encoding(encoding)
    return encoding


def _parse_suffix(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        text = value.strip()
        if text[:2].lower() == "0x":
            text = text[2:]
        if len(text) % 2 or not re.fullmatch(r"[0-9a-fA-F]*", text):
            raise ValueError(f"phase suffix is not a valid hex byte string: {value!r}")
        return bytes.fromhex(text)
    raise ValueError("phase suffix must be a hex string or bytes")


def _apply_feature_bindings(document: Mapping[str, Any], encoding: dict[str, Any]) -> None:
    """Take commands / GPOL scale from ``features[].binding`` when a descriptor provides them."""
    features = document.get("features")
    if not isinstance(features, Sequence) or isinstance(features, (str, bytes)):
        return
    for node in features:
        if not isinstance(node, Mapping):
            continue
        binding = node.get("binding")
        if not isinstance(binding, Mapping):
            continue
        if binding.get("transport") != "detector_cmd":
            continue
        setting = binding.get("setting")
        if setting == "clock_mhz" and "cmd" in binding:
            encoding["clock"]["command"] = _parse_int_literal(binding["cmd"], "clock cmd", 0, 255)
        elif setting == "sample" and "cmd" in binding:
            encoding["sample"]["command"] = _parse_int_literal(binding["cmd"], "sample cmd", 0, 255)
        elif setting == "phase_ns" and "cmd" in binding:
            encoding["phase"]["command"] = _parse_int_literal(binding["cmd"], "phase cmd", 0, 255)
        elif setting == "integration_us" and "cmd" in binding:
            encoding["timing"]["integration_command"] = _parse_int_literal(
                binding["cmd"], "integration cmd", 0, 255)
        elif setting == "empty_us" and "cmd" in binding:
            encoding["timing"]["empty_command"] = _parse_int_literal(
                binding["cmd"], "empty cmd", 0, 255)
        if node.get("name") == "GpolVoltageV":
            if "cmd" in binding:
                encoding["gpol"]["command"] = _parse_int_literal(binding["cmd"], "GPOL cmd", 0, 255)
            if "scale" in binding:
                encoding["gpol"]["scale"] = _flash_number(binding["scale"], "GPOL scale", 1e-9, 1e12)
            if "min" in node:
                encoding["gpol"]["min_volts"] = _flash_number(node["min"], "GPOL min", -1e6, 1e6)
            if "max" in node:
                encoding["gpol"]["max_volts"] = _flash_number(node["max"], "GPOL max", -1e6, 1e6)


def _validate_encoding(encoding: dict[str, Any]) -> None:
    """Reject nonsense that would otherwise silently encode the wrong frame."""
    clock, sample, phase, timing = (encoding[key] for key in ("clock", "sample", "phase", "timing"))
    clock["command"] = _parse_int_literal(clock["command"], "clock command", 0, 255)
    clock["min_mhz"] = _require_int(clock["min_mhz"], "clock.min_mhz", 1, 1_000_000)
    clock["max_mhz"] = _require_int(clock["max_mhz"], "clock.max_mhz", clock["min_mhz"], 1_000_000)
    clock["divider_base"] = _require_int(clock["divider_base"], "clock.divider_base", 1, 1 << 32)
    clock["bytes"] = _require_int(clock["bytes"], "clock.bytes", 1, 4)
    sample["command"] = _parse_int_literal(sample["command"], "sample command", 0, 255)
    sample["min_index"] = _require_int(sample["min_index"], "sample.min_index", 0, 1 << 16)
    sample["max_index"] = _require_int(sample["max_index"], "sample.max_index", sample["min_index"], 1 << 16)
    sample["bytes"] = _require_int(sample["bytes"], "sample.bytes", 1, 4)
    phase["command"] = _parse_int_literal(phase["command"], "phase command", 0, 255)
    phase["ns_per_code"] = _flash_number(phase["ns_per_code"], "phase.ns_per_code", 1e-9, 1e9)
    phase["code_bytes"] = _require_int(phase["code_bytes"], "phase.code_bytes", 1, 4)
    phase["suffix"] = _parse_suffix(phase["suffix"])
    timing["integration_command"] = _parse_int_literal(
        timing["integration_command"], "timing.integration_command", 0, 255)
    timing["empty_command"] = _parse_int_literal(timing["empty_command"], "timing.empty_command", 0, 255)
    timing["frame_period_us"] = _require_int(timing["frame_period_us"], "timing.frame_period_us", 1, 1 << 32)
    timing["bytes"] = _require_int(timing["bytes"], "timing.bytes", 1, 4)
    timing["max_frame_hz"] = _require_int(
        timing.get("max_frame_hz", 1_000_000), "timing.max_frame_hz", 1, 1 << 32)
    timing["max_integration_us"] = _require_int(
        timing.get("max_integration_us", 1_000_000), "timing.max_integration_us", 0, 1 << 32)
    timing["max_empty_us"] = _require_int(timing["max_empty_us"], "timing.max_empty_us", 0, 1 << 32)
    gpol = encoding["gpol"]
    gpol["command"] = _parse_int_literal(gpol["command"], "GPOL command", 0, 255)
    gpol["scale"] = _flash_number(gpol["scale"], "GPOL scale", 1e-9, 1e12)
    gpol["min_volts"] = _flash_number(gpol["min_volts"], "GPOL min", -1e6, 1e6)
    gpol["max_volts"] = _flash_number(gpol["max_volts"], "GPOL max", gpol["min_volts"], 1e6)


def _timing_frames(encoding: Mapping[str, Any], integration_us: int, blank_us: int) -> tuple[tuple[int, bytes], ...]:
    """``0x50``/``0x51`` little-endian frames for the ``default`` integration mode."""
    timing = encoding["timing"]
    width = int(timing["bytes"])
    limit = (1 << (8 * width)) - 1
    max_integration = min(int(timing["max_integration_us"]), limit)
    max_empty = min(int(timing["max_empty_us"]), limit)
    if integration_us > max_integration:
        raise ValueError(f"integration_us {integration_us} exceeds the encoded maximum {max_integration}")
    if blank_us > max_empty:
        raise ValueError(f"blank time {blank_us} us exceeds the encoded maximum {max_empty}")
    return (
        (int(timing["integration_command"]), integration_us.to_bytes(width, "little")),
        (int(timing["empty_command"]), blank_us.to_bytes(width, "little")),
    )


def _segment_bits(config_data: bytearray, segment: ConfigFieldSegment) -> str:
    """Read one segment's ``char[0] -> start_bit`` bits back out of a shadow blob."""
    return "".join(
        "1" if config_data[(segment.start_bit + offset) // 8]
        & (1 << ((segment.start_bit + offset) % 8)) else "0"
        for offset in range(segment.bit_length)
    )


def _write_unsigned(
    config_data: bytearray,
    fields: list[ConfigFieldSegment],
    field_ids: Iterable[str],
    value: int,
    label: str,
) -> None:
    """Pack ``value`` LSB-first across the segments of ``field_ids`` (C++ parity)."""
    ids = tuple(field_ids)
    width = sum(segment.bit_length for segment in fields if segment.id in ids)
    if width <= 0 or width > 64:
        raise ValueError(f"{label} fields must span 1..64 bits, got {width}")
    if width < 64 and value >= (1 << width):
        raise ValueError(f"{label} cycles {value} exceed the {width}-bit field width")
    if value < 0:
        raise ValueError(f"{label} cycles must not be negative")
    value_bit = 0
    for field_id in ids:
        for position in range(len(fields)):
            segment = fields[position]
            if segment.id != field_id:
                continue
            digits: list[str] = []
            for offset in range(segment.bit_length):
                absolute = segment.start_bit + offset
                mask = 1 << (absolute % 8)
                bit = (value >> value_bit) & 1
                value_bit += 1
                digits.append("1" if bit else "0")
                if bit:
                    config_data[absolute // 8] |= mask
                else:
                    config_data[absolute // 8] &= ~mask
            fields[position] = replace(segment, value="".join(digits))


def _parse_voltages(raw: Any) -> dict[str, tuple[float, ...]] | None:
    if raw is None:
        return None
    node = _require_mapping(raw, "voltage_config")
    voltages: dict[str, tuple[float, ...]] = {}
    for group, length in _VOLTAGE_GROUP_LENGTHS.items():
        values = node.get(group)
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            raise ValueError(f"voltage_config.{group} must be an array of {length} voltages")
        if len(values) != length:
            raise ValueError(
                f"voltage_config.{group} must contain {length} voltages, got {len(values)}")
        voltages[group] = tuple(
            _require_number(value, f"voltage_config.{group}[{index}]", 0.0, 99.99)
            for index, value in enumerate(values))
    return voltages


def _parse_integration_config(raw: Any) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    if raw is None:
        return _MODE_DEFAULT, (), ()
    node = _require_mapping(raw, "integration_time_config")
    mode = _require_text(node.get("mode"), "integration_time_config.mode").lower()
    if mode == _MODE_DEFAULT:
        return _MODE_DEFAULT, (), ()
    if mode != _MODE_FIELDS:
        raise ValueError("integration_time_config.mode must be 'default' or 'fields'")
    integration_ids = _text_list(
        node.get("integration_field_ids"), "integration_time_config.integration_field_ids")
    blank_ids = _text_list(
        node.get("blank_field_ids"), "integration_time_config.blank_field_ids")
    overlap = set(integration_ids) & set(blank_ids)
    if overlap:
        raise ValueError(
            "integration and blank field ids must differ: " + ", ".join(sorted(overlap)))
    return _MODE_FIELDS, integration_ids, blank_ids
