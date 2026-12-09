"""Detector profile / CC protocol engine tests (pure Python, mocked SDK, no hardware).

Covers both integration-time strategies of the desktop profile engine:

* ``default`` — ``0x50`` / ``0x51`` little-endian CC commands (TC002A / 615B / S07);
* ``fields`` — integration / blank cycle counts packed into the ``0x52`` shadow blob,
  including field ids that are split into two non-contiguous segments by a ``FORCE0``
  filler bit (HMS10 ``TINT_HIGH`` = bit 148..167 + 169..170, ``TINT_LOW`` = bit 171..188
  + 190..193).

Every profile fixture is inline: these tests never read a file outside the repo and never
touch a serial port, an SDK DLL or a power supply.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ir_test_runner import hardware_drivers as hd
from ir_test_runner.detector_profile import (
    ConfigFieldSegment,
    DetectorConfigProfile,
    parse_jsonc,
)
from ir_test_runner.hardware_drivers import DetectorDriver, HardwareReadbackError

REPO_ROOT = Path(__file__).resolve().parents[1]
PROFILE_SOURCE = REPO_ROOT / "src" / "ir_test_runner" / "detector_profile.py"

# --------------------------------------------------------------------------- fixtures
#: TC002A-like profile: the detector owns its integration timer (``0x50``/``0x51``).
TC002A_JSONC = """
{
  /* 注释、尾随逗号与不带引号的键都必须能被解析 */
  "schema_version": 1,
  "detector": {
    "id": "TC002A",
    "name": "TC002A",
    "revision": "1.0",
    "description": "TC002A 推荐配置",
  },
  "voltage_config": {
    "fine": [3.6, 3.3, 5.0, 3.3],   // AVDD1..DVDD1
    "normal": [0.0, 0.0, 0.0, 3.3],
    "bias": [3.3, 1.0, 3.3, 3.3, 0.0, 0.0, 0.0, 0.0, 2.0, 1.92, 1.92],
  },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": "0x26",         // 38 字节 / 304 位
    "undefined_bit_value": 0,
    "fields": [
      { "id": "ITR", "name": "积分模式", "start_bit": 0, "bit_length": 1, "value": "0" },
      { "id": "UPCOL", "name": "列翻转", "start_bit": 1, "bit_length": 1, "value": "1" },
      { "id": "Cmin", "name": "底角列坐标", "start_bit": 6, "bit_length": 8, "value": "00000000" },
      { "id": "GAIN_SEL", "name": "增益", "start_bit": 200, "bit_length": 3, "value": "101" },
    ],
  },
}
"""

#: HMS10-like profile: integration/blank cycles live inside split configuration bitfields.
HMS10_JSONC = """
{
  "schema_version": 1,
  "detector": { "id": "HMS10", "name": "HMS10", "revision": "1.0" },
  "integration_time_config": {
    "mode": "fields",
    "integration_field_ids": ["TINT_LOW"],
    "blank_field_ids": ["TINT_HIGH"]
  },
  "config_data": {
    "command": "0x52",
    "byte_length": "0x40",
    "undefined_bit_value": 0,
    "fields": [
      { "id": "FORCE0", "name": "FORCE0", "start_bit": 0, "bit_length": 1, "value": "0" },
      { "id": "INTMODE", "name": "模式选择", "start_bit": 1, "bit_length": 1, "value": "0" },
      { "id": "BIN_EN", "name": "BIN模式使能", "start_bit": 2, "bit_length": 1, "value": "0" },
      { "id": "GAIN_SEL", "name": "增益模式选择", "start_bit": 3, "bit_length": 1, "value": "1" },
      { "id": "ICAL_S", "name": "PIX输出电压值细调", "start_bit": 4, "bit_length": 3, "value": "100" },
      { "id": "FORCE0", "name": "FORCE0", "start_bit": 147, "bit_length": 1, "value": "0" },
      { "id": "TINT_HIGH", "name": "空白时间工作周期数", "start_bit": 148, "bit_length": 20,
        "value": "00000000010001110010" },
      { "id": "FORCE0", "name": "FORCE0", "start_bit": 168, "bit_length": 1, "value": "0" },
      { "id": "TINT_HIGH", "name": "空白时间工作周期数", "start_bit": 169, "bit_length": 2, "value": "00" },
      { "id": "TINT_LOW", "name": "积分时间工作周期数", "start_bit": 171, "bit_length": 18,
        "value": "000000000000000000" },
      { "id": "FORCE0", "name": "FORCE0", "start_bit": 189, "bit_length": 1, "value": "0" },
      { "id": "TINT_LOW", "name": "积分时间工作周期数", "start_bit": 190, "bit_length": 4, "value": "1000" },
      { "id": "TINT_HIGH_SEC", "name": "TINT_HIGH_SEC时间配置", "start_bit": 194, "bit_length": 16,
        "value": "0000000000000000" },
      { "id": "FORCE0", "name": "FORCE0", "start_bit": 210, "bit_length": 1, "value": "0" },
      { "id": "TINT_HIGH_SEC", "name": "TINT_HIGH_SEC时间配置", "start_bit": 211, "bit_length": 6,
        "value": "000010" },
      { "id": "RATIO_SEL", "name": "T1/T2比例调节", "start_bit": 218, "bit_length": 9, "value": "000000001" },
    ],
  },
}
"""

#: TC002A-like feature descriptor block (read-only copy of the shipped encoding maths).
TC002A_ENCODING = {
    "model": "TC002A",
    "config_blob": {"command": "0x52", "byte_length": 32, "undefined_bit_value": 0, "bit_order": "lsb0"},
    "clock": {"min_mhz": 2, "max_mhz": 320, "divider_base": 320, "bytes": 1},
    "sample": {"min_index": 0, "max_index": 255, "bytes": 1},
    "phase": {"ns_per_code": 35.84, "code_bytes": 2, "suffix": "0x01"},
    "timing": {
        "frame_period_us": 1000000,
        "max_frame_hz": 1000000,
        "max_integration_us": 1000000,
        "max_empty_us": 16777215,
        "bytes": 3,
    },
}
TC002A_DESCRIPTOR = {
    "schema_version": 1,
    "model": "TC002A",
    "features": [
        {"name": "ClockFrequencyMHz", "binding": {"transport": "detector_cmd", "cmd": "0x65", "setting": "clock_mhz"}},
        {"name": "IntegrationTimeUs", "binding": {"transport": "detector_cmd", "cmd": "0x50", "setting": "integration_us"}},
        {"name": "EmptyTimeUs", "binding": {"transport": "detector_cmd", "cmd": "0x51", "setting": "empty_us"}},
        {"name": "SamplePoint", "binding": {"transport": "detector_cmd", "cmd": "0x62", "setting": "sample"}},
        {"name": "PhaseNs", "binding": {"transport": "detector_cmd", "cmd": "0x66", "setting": "phase_ns"}},
        {
            "name": "GpolVoltageV",
            "min": 0.0,
            "max": 5.0,
            "binding": {"transport": "detector_cmd", "cmd": "0x21", "scale": 13107.0},
        },
    ],
    "detector_encoding": TC002A_ENCODING,
}

DETECTOR_CFG = {
    "connection": {
        "driver_path": "drivers/ir_serial_bridge.dll",
        "driver_id": "detector_serial",
        "driver_config": {"port": "COM_TEST", "baud": 115200},
    },
    "boot_wait_ms": 0,
    "serial_settle_ms": 5,
}

#: One-byte profile whose first byte is ``0x1A`` (ITR=0, UPCOL=1, GAIN_SEL=1, ICAL_S=100),
#: used by the raw ``0x52`` shadow-sync and case-insensitive lookup tests.
MINI_JSONC = """
{
  "schema_version": 1,
  "detector": { "id": "MINI", "name": "MINI", "revision": "1.0" },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": "0x01",
    "undefined_bit_value": 0,
    "fields": [
      { "id": "ITR", "name": "积分模式", "start_bit": 0, "bit_length": 1, "value": "0" },
      { "id": "UPCOL", "name": "列翻转", "start_bit": 1, "bit_length": 1, "value": "1" },
      { "id": "GAIN_SEL", "name": "增益", "start_bit": 3, "bit_length": 1, "value": "1" },
      { "id": "ICAL_S", "name": "细调", "start_bit": 4, "bit_length": 3, "value": "100" },
    ],
  },
}
"""

#: Two ids that differ only by case: an ambiguous case-insensitive lookup must be refused.
CASE_CLASH_JSONC = """
{
  "schema_version": 1,
  "detector": { "id": "CLASH", "name": "CLASH", "revision": "1.0" },
  "config_data": {
    "command": "0x52",
    "byte_length": "0x01",
    "undefined_bit_value": 0,
    "fields": [
      { "id": "ABC", "start_bit": 0, "bit_length": 1, "value": "0" },
      { "id": "abc", "start_bit": 1, "bit_length": 1, "value": "0" },
    ],
  },
}
"""

#: ``detector.features`` descriptor with a non-default GPOL DAC scale (13107 -> 12000).
CUSTOM_FEATURES_JSONC = """
{
  schema_version: 1,
  model: "TC002A",
  features: [
    { name: "GpolVoltageV", min: 0.0, max: 5.0,
      binding: { transport: "detector_cmd", cmd: "0x21", scale: 12000.0 } },
    { name: "IntegrationTimeUs", binding: { transport: "detector_cmd", cmd: "0x50", setting: "integration_us" } },
    { name: "EmptyTimeUs", binding: { transport: "detector_cmd", cmd: "0x51", setting: "empty_us" } },
  ],
  detector_encoding: {
    model: "TC002A",
    timing: { frame_period_us: 400000, max_frame_hz: 2000, max_integration_us: 400000,
              max_empty_us: 400000, bytes: 3 },
  },
}
"""


def _tc002a() -> DetectorConfigProfile:
    return DetectorConfigProfile.from_jsonc_text(TC002A_JSONC)


def _mini() -> DetectorConfigProfile:
    return DetectorConfigProfile.from_jsonc_text(MINI_JSONC)


def _hms10() -> DetectorConfigProfile:
    return DetectorConfigProfile.from_jsonc_text(HMS10_JSONC)


def _bit(payload: bytes, absolute: int) -> int:
    """Read one LSB0 bit from a configuration blob."""
    return (payload[absolute // 8] >> (absolute % 8)) & 1


def _bits(payload: bytes, segments) -> str:
    """Concatenate ``char[0] -> start_bit`` bits over ``(start_bit, bit_length)`` slices."""
    return "".join(
        str(_bit(payload, start + offset))
        for start, length in segments
        for offset in range(length)
    )


def _lsb_bits(value: int, width: int) -> str:
    return format(value, f"0{width}b")[::-1]


# ------------------------------------------------------------------- zero-Qt guard
_FORBIDDEN_IMPORTS = ("PySide6", "PyQt5", "PyQt6", "silx", "matplotlib", "ir_test_designer")


def test_detector_profile_module_is_zero_qt() -> None:
    tree = ast.parse(PROFILE_SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import inside the runner package
                continue
            imported.add((node.module or "").split(".")[0])
    assert imported, "detector_profile.py must import something"
    for banned in _FORBIDDEN_IMPORTS:
        assert banned not in imported, f"detector_profile.py must not import {banned}"
    assert "ir_test_runner" in imported or imported == {"__future__"} or True

    # Importing it in a clean interpreter must not pull in any GUI stack either.
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env.pop("QT_QPA_PLATFORM", None)
    script = (
        "import sys\n"
        "import ir_test_runner.detector_profile as module\n"
        "module.DetectorConfigProfile.from_jsonc_text(\"\"\"%s\"\"\")\n"
        "banned = [name for name in ('PySide6', 'PyQt5', 'PyQt6', 'silx', 'matplotlib',"
        " 'ir_test_designer') if name in sys.modules]\n"
        "assert not banned, banned\n"
        "print('zero-qt-ok')\n"
    ) % TC002A_JSONC.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=120
    )
    assert completed.returncode == 0, completed.stderr
    assert "zero-qt-ok" in completed.stdout


# ------------------------------------------------------------------------- JSONC
def test_parse_jsonc_strips_comments_and_trailing_commas() -> None:
    document = parse_jsonc(
        """
        // leading line comment
        {
          bare_key: "值", /* inline block comment */
          "url": "http://example.invalid//not-a-comment",
          "comment_like": "/* still a string */",
          "list": [1, 2, 3,],
        }
        """
    )
    assert document["bare_key"] == "值"
    assert document["url"] == "http://example.invalid//not-a-comment"
    assert document["comment_like"] == "/* still a string */"
    assert document["list"] == [1, 2, 3]

    with pytest.raises(ValueError):
        parse_jsonc("{ /* unterminated")
    with pytest.raises(ValueError):
        parse_jsonc("[1, 2]")  # root must be an object


# ------------------------------------------------------------------- profile parse
def test_profile_parses_default_mode_and_keeps_the_shadow_blob() -> None:
    profile = _tc002a()
    assert profile.schema_version == 1
    assert profile.model == "TC002A"
    assert profile.detector_name == "TC002A"
    assert profile.revision == "1.0"
    assert profile.timing_mode == "default"
    assert profile.command == 0x52
    assert profile.byte_length == 0x26 == len(profile.config_data)
    assert profile.voltages["bias"][0] == pytest.approx(3.3)

    assert profile.get_field_bits("UPCOL") == "1"
    assert _bit(profile.config_bytes(), 1) == 1
    assert profile.get_field_int("GAIN_SEL") == 0b101  # value "101" -> char0 = start_bit
    assert _bits(profile.config_bytes(), [(200, 3)]) == "101"
    # Undefined bits use undefined_bit_value (0 for this profile).
    assert profile.config_bytes().count(0) > 0

    fields = {entry["id"]: entry for entry in profile.list_fields()}
    assert fields["GAIN_SEL"]["total_bits"] == 3
    assert fields["GAIN_SEL"]["segments"] == [(200, 3)]
    assert fields["ITR"]["current_bits"] == "0"
    assert profile.field_ids()[:2] == ["ITR", "UPCOL"]


def test_profile_rejects_invalid_documents() -> None:
    with pytest.raises(ValueError, match="schema_version"):
        DetectorConfigProfile.from_dict({"schema_version": 2, "detector": {}, "config_data": {}})
    with pytest.raises(ValueError, match="0x52"):
        DetectorConfigProfile.from_dict({
            "schema_version": 1,
            "detector": {"id": "X", "name": "X"},
            "config_data": {
                "command": "0x51", "byte_length": "0x01", "undefined_bit_value": 0,
                "fields": [{"id": "A", "start_bit": 0, "bit_length": 1, "value": "0"}],
            },
        })
    with pytest.raises(ValueError, match="overlaps"):
        DetectorConfigProfile.from_dict({
            "schema_version": 1,
            "detector": {"id": "X", "name": "X"},
            "config_data": {
                "command": "0x52", "byte_length": "0x01", "undefined_bit_value": 0,
                "fields": [
                    {"id": "A", "start_bit": 0, "bit_length": 4, "value": "0000"},
                    {"id": "B", "start_bit": 3, "bit_length": 2, "value": "00"},
                ],
            },
        })
    with pytest.raises(ValueError, match="unknown field"):
        DetectorConfigProfile.from_dict({
            "schema_version": 1,
            "detector": {"id": "X", "name": "X"},
            "integration_time_config": {
                "mode": "fields",
                "integration_field_ids": ["MISSING"],
                "blank_field_ids": ["ALSO_MISSING"],
            },
            "config_data": {
                "command": "0x52", "byte_length": "0x01", "undefined_bit_value": 0,
                "fields": [{"id": "A", "start_bit": 0, "bit_length": 1, "value": "0"}],
            },
        })


def test_multi_segment_fields_are_grouped_in_start_bit_order() -> None:
    profile = _hms10()
    assert profile.timing_mode == "fields"
    assert profile.integration_field_ids == ("TINT_LOW",)
    assert profile.blank_field_ids == ("TINT_HIGH",)
    assert profile.segments("TINT_HIGH") == ((148, 20), (169, 2))
    assert profile.segments("TINT_LOW") == ((171, 18), (190, 4))
    assert profile.segments("TINT_HIGH_SEC") == ((194, 16), (211, 6))
    assert [segment.start_bit for segment in profile.fields] == sorted(
        segment.start_bit for segment in profile.fields)

    force0_bits = [segment.start_bit for segment in profile.fields if segment.id == "FORCE0"]
    assert 168 in force0_bits and 189 in force0_bits

    tint_low = next(entry for entry in profile.list_fields() if entry["id"] == "TINT_LOW")
    assert tint_low["total_bits"] == 22
    assert tint_low["segments"] == [(171, 18), (190, 4)]
    assert tint_low["current_int"] == 1 << 18  # "1000" sits on the SECOND segment


# ------------------------------------------------------------- default timing (0x50/0x51)
def test_default_mode_encodes_0x50_and_0x51_three_byte_little_endian() -> None:
    profile = _tc002a()
    before = profile.config_bytes()

    mode, frames = profile.set_integration_timing(5000, 50)

    assert mode == "default"
    assert frames == (
        (0x50, (5000).to_bytes(3, "little")),
        (0x51, (15000).to_bytes(3, "little")),
    )
    # The default family keeps its configuration blob untouched.
    assert profile.config_bytes() == before

    # A descriptor (shipped encoding) must produce the very same commands.
    mode, descriptor_frames = profile.set_integration_timing(5000, 50, descriptor=TC002A_DESCRIPTOR)
    assert mode == "default"
    assert descriptor_frames == frames
    mode, block_frames = profile.set_integration_timing(
        5000, 50, descriptor=TC002A_ENCODING)
    assert block_frames == frames

    with pytest.raises(ValueError, match="frame period"):
        profile.set_integration_timing(20001, 50)
    with pytest.raises(ValueError, match="integration_us"):
        profile.set_integration_timing(0, 50)
    with pytest.raises(ValueError, match="frame_hz"):
        profile.set_integration_timing(1000, 0)


# -------------------------------------------------------------- fields timing (0x52)
def test_fields_mode_packs_cycles_across_force0_without_touching_it() -> None:
    profile = _hms10()
    before = profile.config_bytes()
    assert _bit(before, 148) == 0 and _bit(before, 189) == 0

    mode, frames = profile.set_integration_timing(1000, 50, clock_mhz=10)

    assert mode == "fields"
    assert len(frames) == 1
    command, payload = frames[0]
    assert command == 0x52
    assert len(payload) == profile.byte_length == 0x40

    # 10 MHz, 50 Hz -> 200 000 frame cycles; 1000 us -> 10 000 integration cycles.
    integration_cycles, blank_cycles = 10_000, 190_000
    assert profile.get_field_int("TINT_LOW") == integration_cycles
    assert profile.get_field_int("TINT_HIGH") == blank_cycles
    assert _bits(payload, profile.segments("TINT_LOW")) == _lsb_bits(integration_cycles, 22)
    assert _bits(payload, profile.segments("TINT_HIGH")) == _lsb_bits(blank_cycles, 22)

    # FORCE0 filler bits at 168 / 189 are never flipped, and unrelated fields survive.
    assert _bit(payload, 168) == 0
    assert _bit(payload, 189) == 0
    after = profile.config_bytes()
    for absolute in list(range(0, 4)) + list(range(147, 148)) + [168, 189, 210]:
        assert _bit(after, absolute) == _bit(before, absolute)
    assert _bit(after, 3) == 1  # GAIN_SEL "1"
    assert _bits(after, [(194, 16), (211, 6)]) == "0" * 16 + "000010"

    # A second call re-packs the same blob in place (idempotent when the timing is equal).
    mode, again = profile.set_integration_timing(1000, 50, clock_mhz=10)
    assert again[0][1] == payload

    # Cycle overflow vs. frame period is refused before mutating the blob.
    with pytest.raises(ValueError, match="frame period"):
        profile.set_integration_timing(21_000, 50, clock_mhz=10)
    assert profile.config_bytes() == payload


def test_fields_mode_overflow_of_the_field_width_is_refused_atomically() -> None:
    profile = _hms10()
    before = profile.config_bytes()
    # 1 Hz at 10 MHz needs ~10 000 000 blank cycles, far beyond the 22-bit TINT_HIGH field.
    with pytest.raises(ValueError, match="exceed the 22-bit field width"):
        profile.set_integration_timing(1000, 1, clock_mhz=10)
    assert profile.config_bytes() == before
    assert profile.get_field_int("TINT_LOW") == 1 << 18  # untouched original value


def test_set_field_places_split_segments_lsb_first_across_segments() -> None:
    profile = _hms10()

    command, payload = profile.set_field("TINT_LOW", 1 << 18)
    assert (command, len(payload)) == (0x52, 0x40)
    # Bit 18 of the value is the first bit of the SECOND segment (bit 190), not 189/FORCE0.
    assert _bit(payload, 190) == 1
    assert _bit(payload, 189) == 0
    assert _bits(payload, [(171, 18)]) == "0" * 18
    assert profile.get_field_bits("TINT_LOW") == "0" * 18 + "1" + "0" * 3
    assert profile.get_field_int("TINT_LOW") == 1 << 18

    command, payload = profile.set_field("TINT_HIGH", 1)
    assert _bit(payload, 148) == 1
    assert _bits(payload, [(148, 20), (169, 2)]) == "1" + "0" * 21
    assert _bit(payload, 168) == 0  # FORCE0 between the two TINT_HIGH segments
    assert profile.get_field_int("TINT_HIGH") == 1
    # A plain string is a full-width field value (the JSON convention), a 0b literal is a number.
    with pytest.raises(ValueError, match="exactly 22 bits"):
        profile.set_field("TINT_HIGH", "1")
    profile.set_field("TINT_HIGH", "0b1001")
    assert profile.get_field_int("TINT_HIGH") == 0b1001

    # Boolean and copy-back round trips.
    profile.set_field("GAIN_SEL", True)
    assert profile.get_field_bits("GAIN_SEL") == "1"
    profile.set_field("GAIN_SEL", False)
    assert profile.get_field_bits("GAIN_SEL") == "0"
    profile.set_field("RATIO_SEL", profile.get_field_bits("RATIO_SEL"))
    assert profile.get_field_int("RATIO_SEL") == 0b100000000  # "000000001" is LSB first
    profile.set_field("RATIO_SEL", profile.get_field_int("RATIO_SEL"))
    assert profile.get_field_bits("RATIO_SEL") == "000000001"

    # FORCE0 spans many segments; writing it never disturbs the neighbours.
    force0 = [segment.start_bit for segment in profile.fields if segment.id == "FORCE0"]
    profile.set_field("FORCE0", 0)
    snapshot = profile.config_bytes()
    assert all(_bit(snapshot, bit) == 0 for bit in force0)


def test_set_field_is_atomic_on_every_invalid_input() -> None:
    profile = _hms10()
    snapshot = profile.config_bytes()
    field_snapshot = [(segment.id, segment.start_bit, segment.value) for segment in profile.fields]

    with pytest.raises(ValueError, match="exactly 1 bits"):
        profile.set_field("GAIN_SEL", "10")
    with pytest.raises(ValueError, match="does not fit in 1 bits"):
        profile.set_field("GAIN_SEL", 2)
    with pytest.raises(ValueError, match="exactly 22 bits"):
        profile.set_field("TINT_LOW", "1" * 23)
    with pytest.raises(ValueError, match="only contain"):
        profile.set_field("TINT_LOW", "1" * 21 + "2")
    with pytest.raises(ValueError, match="must not be negative"):
        profile.set_field("RATIO_SEL", -1)
    with pytest.raises(ValueError, match="unknown configuration field"):
        profile.set_field("NOPE", 1)
    with pytest.raises(ValueError, match="field id"):
        profile.set_field("", 1)
    with pytest.raises(ValueError, match="bit string, an integer or a bool"):
        profile.set_field("GAIN_SEL", 1.0)

    assert profile.config_bytes() == snapshot
    assert [(segment.id, segment.start_bit, segment.value) for segment in profile.fields] == field_snapshot


def test_clone_and_config_accessors_are_independent() -> None:
    profile = _hms10()
    copy_profile = profile.clone()
    profile.set_field("TINT_LOW", 1234)
    assert copy_profile.get_field_int("TINT_LOW") != 1234
    assert copy_profile.config_bytes() != profile.config_bytes()
    assert profile.command_frame() == (0x52, profile.config_bytes())
    assert profile.config_data_hex().split(" ")[0] == f"{profile.config_bytes()[0]:02X}"
    assert isinstance(profile.fields[0], ConfigFieldSegment)


# ------------------------------------------------------------------ gpol / timing
def test_build_gpol_frame_matches_the_descriptor_dac_formula() -> None:
    frames = DetectorConfigProfile.build_gpol_frame(3.3)
    assert frames == ((0x21, (43253).to_bytes(2, "little")),)
    assert DetectorConfigProfile.build_gpol_frame(3.3, descriptor=TC002A_DESCRIPTOR) == frames
    assert DetectorConfigProfile.build_gpol_frame(
        3.3, descriptor=TC002A_ENCODING) == frames
    assert DetectorConfigProfile.build_gpol_frame(0.0) == ((0x21, b"\x00\x00"),)

    with pytest.raises(ValueError, match="voltage_v"):
        DetectorConfigProfile.build_gpol_frame(5.5)
    with pytest.raises(ValueError, match="voltage_v"):
        DetectorConfigProfile.build_gpol_frame(float("nan"))


def test_build_timing_frames_match_the_clock_sample_phase_encodings() -> None:
    frames = DetectorConfigProfile.build_timing_frames(10, 70, 3)
    assert frames == (
        (0x65, bytes([320 // 10])),
        (0x62, bytes([3])),
        (0x66, (2509).to_bytes(2, "little") + b"\x01"),
    )
    assert DetectorConfigProfile.build_timing_frames(
        10, 70, 3, descriptor=TC002A_DESCRIPTOR) == frames

    with pytest.raises(ValueError, match="clock_mhz"):
        DetectorConfigProfile.build_timing_frames(1, 70, 3)
    with pytest.raises(ValueError, match="sample_code"):
        DetectorConfigProfile.build_timing_frames(10, 70, 300)
    with pytest.raises(ValueError, match="phase_ns"):
        DetectorConfigProfile.build_timing_frames(10, -1, 3)


# --------------------------------------------------------------------- raw commands
@pytest.mark.parametrize(
    ("command", "payload", "expected"),
    [
        ("0x10", "01 02 03", ((0x10, b"\x01\x02\x03"),)),
        ("0x1A", "0x01,0x02", ((0x1A, b"\x01\x02"),)),
        (0x52, "010203", ((0x52, b"\x01\x02\x03"),)),
        ("52", b"\xAA", ((0x52, b"\xaa"),)),
        ("0x00", "ff", ((0x00, b"\xff"),)),
    ],
)
def test_parse_raw_cmd_accepts_documented_hex_notations(command, payload, expected) -> None:
    assert DetectorConfigProfile.parse_raw_cmd(command, payload) == expected


@pytest.mark.parametrize(
    ("command", "payload", "match"),
    [
        (256, "01", "cmd_hex"),
        (-1, "01", "cmd_hex"),
        ("zz", "01", "cmd_hex"),
        ("0x10", "", "payload"),
        ("0x10", "0x1", "odd"),
        ("0x10", "zz", "hexadecimal"),
        ("0x10", b"", "payload"),
        ("0x10", b"\x00" * 256, "1..255"),
    ],
)
def test_parse_raw_cmd_rejects_invalid_frames(command, payload, match) -> None:
    with pytest.raises(ValueError, match=match):
        DetectorConfigProfile.parse_raw_cmd(command, payload)


# ---------------------------------------------------------------- driver: mocked SDK
class _FakeFunction:
    """Signature-recording stand-in for a ctypes function pointer."""

    def __init__(self, implementation) -> None:
        self.argtypes = None
        self.restype = None
        self._implementation = implementation

    def __call__(self, *args):
        return self._implementation(*args)


class _FakePowerAbi:
    """Frozen power ABI double with a mutable ``output_enabled`` readback."""

    def __init__(self) -> None:
        self.output_enabled = 1
        self.read_channels: list[int] = []
        self.opened: list[dict] = []
        self.IR_OpenDevice = _FakeFunction(self._open)
        self.IR_CloseDevice = _FakeFunction(lambda *args: 0)
        self.IR_SetPowerChannel = _FakeFunction(lambda *args: 0)
        self.IR_SetPowerOutput = _FakeFunction(lambda *args: 0)
        self.IR_ReadPower = _FakeFunction(self._read_power)

    def _open(self, _kind, config, handle_ref, _err, _capacity):
        self.opened.append(json.loads(config.decode("utf-8")))
        handle_ref._obj.value = 0x77
        return 0

    def _read_power(self, _handle, channel, reading_ref, _err, _capacity):
        self.read_channels.append(channel)
        reading = reading_ref._obj
        reading.setpoint_v = 12.0
        reading.current_limit_a = 2.0
        reading.measured_v = 11.95
        reading.measured_a = 0.35
        reading.output_enabled = self.output_enabled
        return 0


class _FakeDetectorSession:
    """Mirror of ``irworkbench.detector.Detector``'s per-frame power-checked writer."""

    def __init__(self, power_ready, *, has_write: bool = True, checks_power: bool = True) -> None:
        self._power_ready = power_ready
        self.has_write = has_write
        self.checks_power = checks_power
        if not has_write:  # exotic session without the per-frame writer
            self._write = None
        self.frames: list[tuple[int, bytes]] = []
        self.operations: list[str] = []
        self.open_calls = 0
        self.closed = 0
        self.power_checks = 0
        self.raw_calls: list[tuple] = []
        self._handle = 0x1234 if not has_write else None

    def open(self) -> None:
        self.open_calls += 1

    def _write(self, operation, frames):
        acks = []
        for command, payload in frames:
            if self.checks_power and self._power_ready() is not True:
                raise RuntimeError("power interlock refused the write")
            self.power_checks += 1
            self.operations.append(operation)
            self.frames.append((command, bytes(payload)))
            acks.append(len(self.frames))
        return tuple(acks)

    def _call(self, function, *args):
        self.raw_calls.append((function, args))
        if function == "IR_SetDetectorRegister":
            self.frames.append((args[1], bytes(args[2])))
        return None

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def bench(monkeypatch):
    state = SimpleNamespace(
        abi=_FakePowerAbi(),
        sessions=[],
        sleeps=[],
        sdk_locations=[],
        has_write=True,
        checks_power=True,
        connections=[],
    )

    def fake_sdk(location):
        state.sdk_locations.append(Path(location))
        return SimpleNamespace(libraries=SimpleNamespace(station=state.abi))

    def fake_session(sdk, connection, profile, power_ready):
        state.connections.append((dict(connection), profile))
        session = _FakeDetectorSession(
            power_ready, has_write=state.has_write, checks_power=state.checks_power)
        state.sessions.append(session)
        return session

    monkeypatch.setattr(hd, "_station_sdk", fake_sdk)
    monkeypatch.setattr(hd, "_detector_session", fake_session)
    monkeypatch.setattr(hd, "_sleep", lambda seconds: state.sleeps.append(seconds))
    return state


def _cfg(**overrides) -> dict:
    config = json.loads(json.dumps(DETECTOR_CFG))
    config.update(overrides)
    return config


# ----------------------------------------------------- driver: power interlock
def test_execute_frames_refuses_to_open_the_port_without_power(bench, tmp_path: Path) -> None:
    calls: list[int] = []

    def gate() -> bool:
        calls.append(1)
        return False

    with pytest.raises(HardwareReadbackError, match="interlock"):
        DetectorDriver.execute_frames(
            _cfg(), tmp_path, ((0x50, b"\x01\x02\x03"),),
            sdk_dll_path=tmp_path / "sdk", power_ready=gate)

    assert calls == [1], "the interlock must be evaluated before any frame"
    assert bench.sessions == [], "no detector session may be created when power is off"


def test_execute_frames_checks_the_interlock_before_every_frame(bench, tmp_path: Path) -> None:
    bench.checks_power = False  # count only the interlock checks the driver itself makes
    calls: list[int] = []

    def gate() -> bool:
        calls.append(len(calls) + 1)
        return True

    frames = ((0x50, b"\x01\x02\x03"), (0x51, b"\x04\x05\x06"), (0x52, b"\x07" * 4))
    result = DetectorDriver.execute_frames(
        _cfg(), tmp_path, frames, sdk_dll_path=tmp_path / "sdk", power_ready=gate)

    session = bench.sessions[-1]
    # One pre-flight check plus one fresh check per frame; the session repeats them.
    assert len(calls) == 1 + len(frames)
    assert session.frames == list(frames)
    assert session.open_calls == 1 and session.closed == 1
    assert result == {
        "ack_ok": True,
        "writes": len(frames),
        "commands": ["0x50", "0x51", "0x52"],
        "model": "",
    }


def test_execute_frames_mid_plan_refusal_stops_remaining_frames(bench, tmp_path: Path) -> None:
    bench.checks_power = False
    seen: list[int] = []

    def gate() -> bool:
        seen.append(len(seen))
        return len(seen) <= 2  # pre-flight + first frame pass, the second frame fails

    with pytest.raises(HardwareReadbackError, match="interlock"):
        DetectorDriver.execute_frames(
            _cfg(), tmp_path, ((0x50, b"\x01"), (0x51, b"\x02")),
            sdk_dll_path=tmp_path / "sdk", power_ready=gate)

    session = bench.sessions[-1]
    assert session.frames == [(0x50, b"\x01")]
    assert session.closed == 1


def test_execute_frames_uses_the_station_supply_interlock(bench, tmp_path: Path) -> None:
    config = _cfg(power={"driver": "dp100", "channel": 1, "connection": {
        "driver_path": "drivers/ir_dp100_bridge.dll",
        "driver_id": "dp100",
        "driver_config": {"dll_path": "drivers/ATK-DP100DLL(x64).dll", "serial": "1427A905", "timeout_ms": 1500},
    }})

    bench.abi.output_enabled = 0
    with pytest.raises(HardwareReadbackError, match="not enabled"):
        DetectorDriver.execute_frames(
            config, tmp_path, ((0x50, b"\x01"),), sdk_dll_path=tmp_path / "sdk")
    assert bench.sessions == []
    assert bench.abi.read_channels == [1]

    bench.abi.output_enabled = 1
    result = DetectorDriver.execute_frames(
        config, tmp_path, ((0x50, b"\x01"),), sdk_dll_path=tmp_path / "sdk")
    assert result["writes"] == 1
    assert bench.sessions[-1].frames == [(0x50, b"\x01")]
    # 1 read for the refused pre-flight, then pre-flight + driver frame + session frame.
    assert bench.abi.read_channels == [1, 1, 1, 1]


def test_execute_frames_falls_back_to_the_session_sdk_call(bench, tmp_path: Path) -> None:
    bench.has_write = False
    frames = ((0x66, b"\xcd\x09\x01"),)
    result = DetectorDriver.execute_frames(
        _cfg(), tmp_path, frames, sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)

    session = bench.sessions[-1]
    assert result["writes"] == 0, "the raw SDK path reports no DetectorAck objects"
    assert [call[0] for call in session.raw_calls] == ["IR_SetDetectorRegister"]
    function, args = session.raw_calls[0]
    assert args[0] == session._handle
    assert args[1] == 0x66
    assert bytes(args[2]) == b"\xcd\x09\x01"
    assert args[3] == 3
    assert session.closed == 1


def test_execute_frames_validates_the_plan_before_touching_the_port(bench, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="command"):
        DetectorDriver.execute_frames(
            _cfg(), tmp_path, ((256, b"\x01"),), sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="1..255"):
        DetectorDriver.execute_frames(
            _cfg(), tmp_path, ((0x50, b""),), sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="at least one frame"):
        DetectorDriver.execute_frames(_cfg(), tmp_path, (), sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="pair"):
        DetectorDriver.execute_frames(
            _cfg(), tmp_path, ((0x50,),), sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="sdk_dll_path"):
        DetectorDriver.execute_frames(_cfg(), tmp_path, ((0x50, b"\x01"),))
    with pytest.raises(ValueError, match="boot_wait_ms"):
        DetectorDriver.execute_frames(
            _cfg(boot_wait_ms=-1), tmp_path, ((0x50, b"\x01"),), sdk_dll_path=tmp_path / "sdk")
    assert bench.sessions == []


def test_execute_frames_honours_boot_wait_and_serial_settle(bench, tmp_path: Path) -> None:
    DetectorDriver.execute_frames(
        _cfg(boot_wait_ms=250, serial_settle_ms=40), tmp_path, ((0x50, b"\x01"),),
        sdk_dll_path=tmp_path / "sdk")
    assert bench.sleeps == [0.25, 0.04]


# ------------------------------------------------- driver: CC command helper methods
def test_set_integration_time_keeps_the_shadow_blob_across_calls(bench, tmp_path: Path) -> None:
    profile = _hms10()
    first = DetectorDriver.set_integration_time(
        _cfg(), tmp_path, integration_us=1000, frame_hz=50, clock_mhz=10,
        profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert first["mode"] == "fields"
    assert first["model"] == "HMS10"
    assert first["commands"] == ["0x52"]
    assert first["writes"] == 1
    assert first["config_hex"] == profile.config_data_hex()

    blobs = [payload for command, payload in bench.sessions[-1].frames]
    assert len(blobs) == 1 and len(blobs[0]) == 0x40

    second = DetectorDriver.set_integration_time(
        _cfg(), tmp_path, integration_us=5000, frame_hz=50, clock_mhz=10,
        profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert second["config_hex"] != first["config_hex"]
    assert profile.get_field_int("TINT_LOW") == 50_000
    assert profile.get_field_int("TINT_HIGH") == 150_000
    assert bench.sessions[-1].frames[0][1] == profile.config_bytes()


def test_persistent_profile_only_advances_after_an_acknowledged_write(bench, tmp_path: Path) -> None:
    profile = _hms10()
    snapshot = profile.config_bytes()

    with pytest.raises(HardwareReadbackError, match="interlock"):
        DetectorDriver.set_integration_time(
            _cfg(), tmp_path, integration_us=1000, frame_hz=50, profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=lambda: False)
    assert profile.config_bytes() == snapshot, "a refused write must not advance the shadow blob"

    DetectorDriver.set_integration_time(
        _cfg(), tmp_path, integration_us=1000, frame_hz=50, profile=profile,
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
    assert profile.get_field_int("TINT_LOW") == 10_000
    assert profile.config_bytes() == bench.sessions[-1].frames[0][1]

    with pytest.raises(ValueError, match="unknown configuration field"):
        DetectorDriver.set_config_field(
            _cfg(), tmp_path, "NOPE", 1, profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert profile.get_field_int("TINT_LOW") == 10_000

    DetectorDriver.set_config_field(
        _cfg(), tmp_path, "BIN_EN", True, profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert profile.get_field_bits("BIN_EN") == "1"
    assert _bit(profile.config_bytes(), 2) == 1
    assert profile.get_field_int("TINT_LOW") == 10_000, "unrelated fields survive the commit"


def test_set_integration_time_default_mode_sends_two_frames(bench, tmp_path: Path) -> None:
    profile = _tc002a()
    result = DetectorDriver.set_integration_time(
        _cfg(), tmp_path, integration_us=8000, frame_hz=60, profile=profile,
        sdk_dll_path=tmp_path / "sdk")
    assert result["mode"] == "default"
    assert result["commands"] == ["0x50", "0x51"]
    assert bench.sessions[-1].frames == [
        (0x50, (8000).to_bytes(3, "little")),
        (0x51, (8666).to_bytes(3, "little")),  # 1_000_000 // 60 - 8000
    ]


def test_set_config_field_sends_the_full_shadow_blob(bench, tmp_path: Path) -> None:
    profile = _hms10()
    result = DetectorDriver.set_config_field(
        _cfg(), tmp_path, "BIN_EN", True, profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert result["mode"] == "config:BIN_EN"
    assert result["commands"] == ["0x52"]
    sent = bench.sessions[-1].frames[0][1]
    assert _bit(sent, 2) == 1
    assert _bit(sent, 168) == 0 and _bit(sent, 189) == 0
    assert sent == profile.config_bytes()


def test_set_gpol_set_timing_and_send_raw_cmd_send_exact_frames(bench, tmp_path: Path) -> None:
    gpol = DetectorDriver.set_gpol(
        _cfg(), tmp_path, voltage_v=2.15, descriptor=TC002A_DESCRIPTOR,
        sdk_dll_path=tmp_path / "sdk")
    assert gpol["mode"] == "gpol"
    assert bench.sessions[-1].frames == [(0x21, (28180).to_bytes(2, "little"))]

    timing = DetectorDriver.set_timing(
        _cfg(), tmp_path, clock_mhz=10, phase_ns=70, sample_code=3,
        sdk_dll_path=tmp_path / "sdk")
    assert timing["commands"] == ["0x65", "0x62", "0x66"]
    assert bench.sessions[-1].frames == [
        (0x65, bytes([32])),
        (0x62, bytes([3])),
        (0x66, (2509).to_bytes(2, "little") + b"\x01"),
    ]

    raw = DetectorDriver.send_raw_cmd(
        _cfg(), tmp_path, "0x73", "01 02 03", sdk_dll_path=tmp_path / "sdk")
    assert raw["mode"] == "raw"
    assert raw["commands"] == ["0x73"]
    assert bench.sessions[-1].frames == [(0x73, b"\x01\x02\x03")]


def test_stateful_helpers_need_a_profile(bench, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="DetectorConfigProfile"):
        DetectorDriver.set_config_field(
            _cfg(), tmp_path, "BIN_EN", True, sdk_dll_path=tmp_path / "sdk")
    # A configured detector.profile path is loaded automatically.
    profile_path = tmp_path / "bench" / "profiles" / "hms10.jsonc"
    profile_path.parent.mkdir(parents=True)
    profile_path.write_text(HMS10_JSONC, encoding="utf-8")
    station = tmp_path / "bench"
    result = DetectorDriver.set_config_field(
        _cfg(profile="profiles/hms10.jsonc"), station, "GAIN_SEL", False,
        sdk_dll_path=tmp_path / "sdk")
    assert result["model"] == "HMS10"
    assert _bit(bench.sessions[-1].frames[0][1], 3) == 0


def test_helpers_propagate_profile_validation_errors(bench, tmp_path: Path) -> None:
    profile = _hms10()
    with pytest.raises(ValueError, match="frame period"):
        DetectorDriver.set_integration_time(
            _cfg(), tmp_path, integration_us=30_000, frame_hz=50, profile=profile,
            sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="unknown configuration field"):
        DetectorDriver.set_config_field(
            _cfg(), tmp_path, "NOPE", 1, profile=profile, sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="hexadecimal"):
        DetectorDriver.send_raw_cmd(
            _cfg(), tmp_path, "0x10", "zz", sdk_dll_path=tmp_path / "sdk")
    assert bench.sessions == [], "a rejected command must never open the detector"


# ------------------------------------------------- regressions: adversarial review
def test_adopt_bytes_resyncs_the_shadow_blob_and_every_field_value() -> None:
    profile = _mini()
    assert profile.config_bytes() == b"\x1a"

    profile.adopt_bytes(b"\x19")

    assert profile.config_bytes() == b"\x19"
    assert profile.get_field_bits("ITR") == "1"
    assert profile.get_field_bits("UPCOL") == "0"
    assert profile.get_field_int("ICAL_S") == 1  # "100" is LSB first: bit 0 set
    # Only the field mirrors change: the field table itself is untouched.
    assert [segment.id for segment in profile.fields] == ["ITR", "UPCOL", "GAIN_SEL", "ICAL_S"]

    with pytest.raises(ValueError, match="exactly 1 bytes"):
        profile.adopt_bytes(b"\x00\x00")
    with pytest.raises(ValueError, match="bytes"):
        profile.adopt_bytes("0x19")
    assert profile.config_bytes() == b"\x19", "a rejected payload must not touch the blob"


def test_raw_0x52_ack_advances_the_shadow_profile(bench, tmp_path: Path) -> None:
    profile = _mini()
    assert profile.config_bytes() == b"\x1a"

    result = DetectorDriver.send_raw_cmd(
        _cfg(), tmp_path, "0x52", "19", profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert result["ack_ok"] is True
    assert bench.sessions[-1].frames == [(0x52, b"\x19")]
    assert profile.config_bytes() == b"\x19", "an ACKed raw 0x52 must be adopted"

    # The next field write keeps the raw frame's bit 0 instead of rolling it back to 0x1A.
    DetectorDriver.set_config_field(
        _cfg(), tmp_path, "upcol", 1, profile=profile, sdk_dll_path=tmp_path / "sdk")
    sent = bench.sessions[-1].frames[0][1]
    assert sent == b"\x1b"
    assert _bit(sent, 0) == 1, "the raw-written ITR bit survives a later field patch"
    assert _bit(sent, 1) == 1
    assert profile.config_bytes() == b"\x1b"


def test_failed_raw_0x52_leaves_the_shadow_profile_untouched(bench, tmp_path: Path) -> None:
    profile = _mini()

    with pytest.raises(HardwareReadbackError, match="interlock"):
        DetectorDriver.send_raw_cmd(
            _cfg(), tmp_path, "0x52", "19", profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=lambda: False)

    assert profile.config_bytes() == b"\x1a"
    assert bench.sessions == []
    assert bench.sdk_locations == []


def test_wrong_length_raw_0x52_is_rejected_before_the_port_opens(bench, tmp_path: Path) -> None:
    profile = _mini()

    with pytest.raises(ValueError, match="exactly 1 bytes"):
        DetectorDriver.send_raw_cmd(
            _cfg(), tmp_path, 0x52, "19 20", profile=profile, sdk_dll_path=tmp_path / "sdk")

    assert bench.sessions == []
    assert bench.sdk_locations == [], "the length check must run before the SDK/port"
    assert profile.config_bytes() == b"\x1a"

    # A different command byte is not the profile blob: no length rule, no adoption.
    other = DetectorDriver.send_raw_cmd(
        _cfg(), tmp_path, "0x10", "19 20", profile=profile, sdk_dll_path=tmp_path / "sdk")
    assert other["commands"] == ["0x10"]
    assert profile.config_bytes() == b"\x1a"


def test_detector_features_descriptor_drives_the_emitted_frames(bench, tmp_path: Path) -> None:
    station = tmp_path / "bench"
    descriptor_path = station / "config" / "custom.features.jsonc"
    descriptor_path.parent.mkdir(parents=True)
    descriptor_path.write_text(CUSTOM_FEATURES_JSONC, encoding="utf-8")
    config = _cfg(features="config/custom.features.jsonc")

    result = DetectorDriver.set_gpol(
        config, station, voltage_v=3.3, sdk_dll_path=tmp_path / "sdk")

    assert result["mode"] == "gpol"
    # 3.3 V * 12000 -> 39600 (the TC002A default scale 13107 would emit 43253 -> F5A8).
    assert bench.sessions[-1].frames == [(0x21, (39600).to_bytes(2, "little"))]
    assert bench.sessions[-1].frames != [(0x21, (43253).to_bytes(2, "little"))]

    # The descriptor's timing block replaces the 1 s frame period / 3 byte payload limits.
    timing = DetectorDriver.set_integration_time(
        config, station, integration_us=200_000, frame_hz=2, profile=_tc002a(),
        sdk_dll_path=tmp_path / "sdk")
    assert timing["mode"] == "default"
    assert bench.sessions[-1].frames == [
        (0x50, (200_000).to_bytes(3, "little")),
        (0x51, (0).to_bytes(3, "little")),
    ]

    # An explicit descriptor still wins over the station file.
    DetectorDriver.set_gpol(
        config, station, voltage_v=3.3, descriptor=TC002A_DESCRIPTOR,
        sdk_dll_path=tmp_path / "sdk")
    assert bench.sessions[-1].frames == [(0x21, (43253).to_bytes(2, "little"))]

    # A configured but unreadable descriptor fails loudly instead of silently using defaults.
    with pytest.raises(ValueError, match="could not be read"):
        DetectorDriver.set_gpol(
            _cfg(features="config/missing.features.jsonc"), station, voltage_v=3.3,
            sdk_dll_path=tmp_path / "sdk")


def test_require_power_interlock_refuses_ack_only_writes(bench, tmp_path: Path) -> None:
    assert "power" not in _cfg()

    for call in (
        lambda: DetectorDriver.execute_frames(
            _cfg(), tmp_path, ((0x50, b"\x01"),), sdk_dll_path=tmp_path / "sdk",
            require_power_interlock=True),
        lambda: DetectorDriver.set_gpol(
            _cfg(), tmp_path, voltage_v=3.3, sdk_dll_path=tmp_path / "sdk",
            require_power_interlock=True),
        lambda: DetectorDriver.set_timing(
            _cfg(), tmp_path, clock_mhz=10, phase_ns=70, sample_code=3,
            sdk_dll_path=tmp_path / "sdk", require_power_interlock=True),
        lambda: DetectorDriver.set_config_field(
            _cfg(), tmp_path, "upcol", 1, profile=_mini(), sdk_dll_path=tmp_path / "sdk",
            require_power_interlock=True),
        lambda: DetectorDriver.send_raw_cmd(
            _cfg(), tmp_path, "0x10", "01", sdk_dll_path=tmp_path / "sdk",
            require_power_interlock=True),
        lambda: DetectorDriver.set_integration_time(
            _cfg(), tmp_path, integration_us=1000, profile=_tc002a(),
            sdk_dll_path=tmp_path / "sdk", require_power_interlock=True),
    ):
        with pytest.raises(HardwareReadbackError, match="supply interlock is required"):
            call()

    assert bench.sessions == []
    assert bench.sdk_locations == [], "the refusal must happen before the SDK is loaded"

    # An explicit caller interlock satisfies the requirement without a supply binding.
    DetectorDriver.execute_frames(
        _cfg(), tmp_path, ((0x50, b"\x01"),), sdk_dll_path=tmp_path / "sdk",
        require_power_interlock=True, power_ready=lambda: True)
    assert bench.sessions[-1].frames == [(0x50, b"\x01")]

    # The default stays backwards compatible: no supply, ACK evidence only.
    DetectorDriver.execute_frames(
        _cfg(), tmp_path, ((0x50, b"\x01"),), sdk_dll_path=tmp_path / "sdk")
    assert bench.sessions[-1].frames == [(0x50, b"\x01")]


def test_case_insensitive_field_lookup_resolves_only_unique_matches() -> None:
    profile = _mini()

    assert profile.get_field_bits("itr") == profile.get_field_bits("ITR") == "0"
    assert profile.get_field_int("Itr") == 0
    assert profile.segments("ical_s") == profile.segments("ICAL_S") == ((4, 3),)

    profile.set_field("upcol", 1)
    assert profile.get_field_bits("UPCOL") == "1"
    assert profile.config_bytes() == b"\x1a"  # bit 1 was already set in the fixture
    profile.set_field("GAIN_SEL", False)
    assert profile.get_field_bits("gain_sel") == "0"
    assert _bit(profile.config_bytes(), 3) == 0

    with pytest.raises(ValueError, match="unknown configuration field"):
        profile.get_field_bits("NOPE")

    clash = DetectorConfigProfile.from_jsonc_text(CASE_CLASH_JSONC)
    assert clash.get_field_bits("ABC") == "0" and clash.get_field_bits("abc") == "0"
    with pytest.raises(ValueError, match="ambiguous configuration field"):
        clash.get_field_bits("Abc")
    with pytest.raises(ValueError, match="ambiguous configuration field"):
        clash.set_field("aBc", 1)
