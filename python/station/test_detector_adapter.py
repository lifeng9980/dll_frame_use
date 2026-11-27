"""Offline tests for the L2 feature-descriptor driven detector encoder and slope-aware scans.

No hardware and no repository ``.raw`` artefacts: the integration-time search runs against an
in-memory fake context, and every descriptor is read from ``config/features/``.
"""
import math
from pathlib import Path
import sys
import unittest

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

import bench  # noqa: E402
import detector_adapter  # noqa: E402
from purposes import common  # noqa: E402

FEATURE_DIR = STATION_DIR.parents[1] / "config" / "features"

PROFILE_TC002A = {
    "schema_version": 1,
    "voltage_config": {
        "fine": [3.6, 3.3, 5.0, 3.3],
        "normal": [1.5, 1.5, 1.5, 3.3],
        "bias": [2.75, 1.0, 3.3, 3.6, 0, 0, 0, 0, 2.0, 1.92, 1.92],
    },
    "config_data": {
        "command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
        "fields": [
            {"id": "size", "start_bit": 3, "bit_length": 2, "value": "11"},
            {"id": "row_min", "start_bit": 23, "bit_length": 8, "value": "11111001"},
            {"id": "row_max", "start_bit": 31, "bit_length": 9, "value": "111111111"},
        ],
    },
}

SETTINGS = {"clock_mhz": 10, "sample": 3, "phase_ns": 70,
            "integration_us": 5000, "frame_hz": 50, "empty_us": 15000}

PROFILE_S07 = {
    "schema_version": 1,
    "voltage_config": {
        "fine": [1.2, 2.4],
        "normal": [1.0, 2.0, 3.0, 4.0],
        "bias": [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0],
    },
    "config_data": {
        "command": "0x53", "byte_length": "0x10", "undefined_bit_value": 1,
        "fields": [{"id": "size", "start_bit": 8, "bit_length": 2, "value": "10"}],
    },
}


# --------------------------------------------------------------------------- legacy reference


LEGACY_VOLTAGES = (
    ("fine", (0x11, 0x12, 0x13, 0x17), lambda v: (v - 1.41) * 204.8),
    ("normal", (0x14, 0x15, 0x16, 0x18), lambda v: (v - 1.488) * 1e6 / 3906),
    ("bias", (0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x29, 0x31, 0x32),
     lambda v: v * 65535 / 5),
)


def legacy_commands(step, settings, profile):
    """Verbatim copy of the pre-refactor ``bench.commands`` for byte-level equivalence checks."""
    if step == "voltage":
        result = []
        for group, codes, convert in LEGACY_VOLTAGES:
            values = profile["voltage_config"][group]
            if len(values) != len(codes) or any(
                type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 5
                for v in values
            ):
                raise ValueError(f"{group} 需要 {len(codes)} 路 0–5 V 有限电压")
            result.extend((code, min(65535, max(0, math.floor(convert(v) + 0.5))).to_bytes(2, "little"))
                          for code, v in zip(codes, values))
        return result
    if step == "config":
        spec = profile["config_data"]
        size = bench.config_number(spec["byte_length"])
        fill = spec["undefined_bit_value"]
        if bench.config_number(spec["command"]) != 0x52 or not 1 <= size <= 255 or fill not in (0, 1):
            raise ValueError("配置位命令、字节长度或填充值无效")
        payload = bytearray([255 * fill] * size)
        used = set()
        for field in spec["fields"]:
            start, length, value = field["start_bit"], field["bit_length"], field["value"]
            positions = range(start, start + length)
            if (start < 0 or length < 1 or start + length > size * 8 or
                    len(value) != length or set(value) - {"0", "1"} or used.intersection(positions)):
                raise ValueError(f"配置位字段无效或重叠：{field['id']}")
            used.update(positions)
            for bit, digit in zip(positions, value):
                mask = 1 << (bit % 8)
                payload[bit // 8] = (payload[bit // 8] & ~mask) | (int(digit) * mask)
        return [(0x52, bytes(payload))]
    if step == "clock":
        frequency = settings["clock_mhz"]
        if not 2 <= frequency <= 320:
            raise ValueError("时钟频率须介于 2–320 MHz")
        return [(0x65, bytes([320 // frequency]))]
    if step == "sample":
        return [(0x62, bytes([settings["sample"]]))]
    if step == "phase":
        code = math.floor(settings["phase_ns"] * 35.84 + 0.5)
        return [(0x66, code.to_bytes(2, "little") + b"\x01")]
    if step == "timing":
        integration, hz, empty = (settings[k] for k in ("integration_us", "frame_hz", "empty_us"))
        if not 1 <= hz <= 1000000 or not 1 <= integration <= 1000000 // hz or not 0 <= empty <= 0xFFFFFF:
            raise ValueError("积分时间、帧频或空白时间超出 SDK 范围")
        return [(0x50, integration.to_bytes(3, "little")), (0x51, empty.to_bytes(3, "little"))]
    raise ValueError(f"未知操作 {step}")


# --------------------------------------------------------------------------- fakes


class FakeCapture:
    def __init__(self, integration_us, mean_dn, noise=1.0):
        self.integration_us = int(integration_us)
        self.mean_dn = float(mean_dn)
        self.temporal_noise_dn = float(noise)

    def to_summary(self):
        return {"integration_us": self.integration_us, "mean_dn": self.mean_dn,
                "temporal_noise_dn": self.temporal_noise_dn}


class FakeScanContext:
    """Linear response model: ``mean_dn = intercept + slope * integration_us``."""

    def __init__(self, slope_dn_per_us, intercept_dn):
        self.slope = float(slope_dn_per_us)
        self.intercept = float(intercept_dn)
        self.calls = []

    def capture(self, *, integration_us, frame_hz, gpol_v, frames=None, discard=None):
        self.calls.append(int(integration_us))
        return FakeCapture(integration_us, self.intercept + self.slope * int(integration_us))


# --------------------------------------------------------------------------- encoder equivalence


class LegacyByteEquivalence(unittest.TestCase):
    def setUp(self):
        self.adapter = detector_adapter.load_adapter("tc002a")

    def test_descriptor_reports_the_tc002a_polarity(self):
        self.assertEqual(self.adapter.model, "TC002A")
        self.assertEqual(self.adapter.response_slope_sign, -1)
        self.assertEqual(self.adapter.valid_bits, 16)
        self.assertEqual(self.adapter.byte_length, 32)
        self.assertEqual(self.adapter.code("clock_mhz"), 0x65)
        self.assertEqual(self.adapter.code("integration_us"), 0x50)
        self.assertEqual(self.adapter.code("empty_us"), 0x51)

    def test_bench_commands_match_the_legacy_encoder_step_by_step(self):
        legacy_voltage = legacy_commands("voltage", {}, PROFILE_TC002A)
        self.assertEqual(legacy_voltage, bench.commands("voltage", {}, PROFILE_TC002A))
        self.assertEqual(legacy_voltage[0], (0x11, bytes.fromhex("c101")))
        self.assertEqual(legacy_voltage[8], (0x21, bytes.fromhex("cc8c")))
        for step in ("config", "clock", "sample", "phase", "timing"):
            with self.subTest(step=step):
                self.assertEqual(legacy_commands(step, SETTINGS, PROFILE_TC002A),
                                 bench.commands(step, SETTINGS, PROFILE_TC002A))
                self.assertEqual(legacy_commands(step, SETTINGS, PROFILE_TC002A),
                                 self.adapter.commands(step, SETTINGS, PROFILE_TC002A))

    def test_voltage_conversion_is_float_identical_over_a_dense_sweep(self):
        self.assertEqual(len(bench.VOLTAGES), len(detector_adapter.voltage_table()))
        values = [index / 1000.0 for index in range(0, 5001)]
        values += [index / 1000 for index in range(0, 5001)]
        values += [0, 1, 2, 3, 4, 5]
        for (group, codes, convert), (_lgroup, lcodes, lconvert) in zip(bench.VOLTAGES, LEGACY_VOLTAGES):
            self.assertEqual(codes, lcodes)
            for value in values:
                with self.subTest(group=group, value=value):
                    self.assertEqual(convert(value), lconvert(value))

    def test_legacy_validation_messages_survive(self):
        with self.assertRaisesRegex(ValueError, "需要 4 路 0–5 V 有限电压"):
            bench.commands("voltage", {}, {"voltage_config": {**PROFILE_TC002A["voltage_config"],
                                                              "fine": [1.0, 2.0, 3.0]}})
        with self.assertRaisesRegex(ValueError, "配置位命令"):
            broken = {**PROFILE_TC002A, "config_data": {**PROFILE_TC002A["config_data"], "command": "0x51"}}
            bench.commands("config", {}, broken)
        with self.assertRaisesRegex(ValueError, "时钟频率须介于 2–320 MHz"):
            bench.commands("clock", {**SETTINGS, "clock_mhz": 1}, PROFILE_TC002A)
        with self.assertRaisesRegex(ValueError, "采样点须介于 0–255"):
            bench.commands("sample", {**SETTINGS, "sample": 256}, PROFILE_TC002A)
        with self.assertRaisesRegex(ValueError, "积分时间、帧频或空白时间超出 SDK 范围"):
            bench.commands("timing", {**SETTINGS, "integration_us": 30000}, PROFILE_TC002A)
        with self.assertRaisesRegex(ValueError, "未知操作"):
            bench.commands("unknown", SETTINGS, PROFILE_TC002A)


class SecondFocalPlaneArray(unittest.TestCase):
    def setUp(self):
        self.adapter = detector_adapter.load_adapter("s07_h1a")

    def test_descriptor_is_feature_driven_and_differentiated(self):
        self.assertEqual(self.adapter.model, "S07-H1A")
        self.assertEqual(self.adapter.response_slope_sign, +1)
        self.assertEqual(self.adapter.byte_length, 16)
        self.assertEqual([group.group for group in self.adapter.voltage_groups], ["fine", "normal", "bias"])
        self.assertEqual([len(group.codes) for group in self.adapter.voltage_groups], [2, 4, 8])
        self.assertEqual(self.adapter.code("clock_mhz"), 0x60)
        self.assertEqual(self.adapter.code("sample"), 0x63)
        self.assertEqual(self.adapter.code("phase_ns"), 0x67)
        self.assertEqual(self.adapter.code("integration_us"), 0x54)
        self.assertEqual(self.adapter.code("empty_us"), 0x55)

    def test_wire_encoding_uses_the_s07_layout(self):
        self.assertEqual(self.adapter.commands("clock", {"clock_mhz": 10}, PROFILE_S07), [(0x60, b"\x18")])
        self.assertEqual(self.adapter.commands("sample", {"sample": 2}, PROFILE_S07), [(0x63, b"\x02")])
        self.assertEqual(self.adapter.commands("phase", {"phase_ns": 60}, PROFILE_S07), [(0x67, b"\xb0\x04")])
        self.assertEqual(
            self.adapter.commands("timing", {"integration_us": 4000, "frame_hz": 50, "empty_us": 16000},
                                  PROFILE_S07),
            [(0x54, (4000).to_bytes(4, "little")), (0x55, (16000).to_bytes(4, "little"))])
        config = self.adapter.commands("config", {}, PROFILE_S07)
        self.assertEqual(len(config), 1)
        self.assertEqual(config[0][0], 0x53)
        self.assertEqual(len(config[0][1]), 16)
        self.assertEqual(config[0][1], bytes.fromhex("fffd" + "ff" * 14))  # undefined_bit_value = 1
        voltage = self.adapter.commands("voltage", {}, PROFILE_S07)
        self.assertEqual([code for code, _payload in voltage], [0x31, 0x32, 0x33, 0x34, 0x35, 0x36,
                                                               0x41, 0x42, 0x43, 0x44, 0x45, 0x46,
                                                               0x47, 0x48])
        self.assertEqual(voltage[0][1], (0).to_bytes(2, "little"))  # (1.2 - 1.2) * 128

    def test_wire_encoding_differs_from_tc002a(self):
        tc002a = detector_adapter.load_adapter("tc002a")
        for step, settings in (("clock", {"clock_mhz": 10}), ("sample", {"sample": 2}),
                               ("phase", {"phase_ns": 60})):
            with self.subTest(step=step):
                self.assertNotEqual(self.adapter.commands(step, settings, PROFILE_S07)[0][0],
                                    tc002a.commands(step, settings, PROFILE_TC002A)[0][0])

    def test_sample_range_comes_from_the_descriptor(self):
        with self.assertRaisesRegex(ValueError, "采样点须介于 0–63"):
            self.adapter.commands("sample", {"sample": 64}, PROFILE_S07)


class DescriptorValidation(unittest.TestCase):
    def _write(self, directory, name, payload):
        import json
        path = Path(directory) / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_unknown_encoding_field_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "未知字段"):
            detector_adapter.parse_detector_encoding({"polarity": 1})

    def test_slope_sign_must_be_plus_or_minus_one(self):
        with self.assertRaisesRegex(ValueError, "response_slope_sign"):
            detector_adapter.parse_detector_encoding({"response_slope_sign": 0})

    def test_unknown_keys_and_bit_order_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "未知字段"):
            detector_adapter.parse_detector_encoding({"response_slope_sign": 1, "dac": {}})
        with self.assertRaisesRegex(ValueError, "bit_order"):
            detector_adapter.parse_detector_encoding(
                {"response_slope_sign": 1, "config_blob": {"bit_order": "msb0"}})

    def test_missing_voltage_groups_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "voltage_groups"):
            detector_adapter.parse_detector_encoding({"response_slope_sign": 1})

    def test_encoding_must_agree_with_feature_bindings(self):
        with self.assertRaisesRegex(ValueError, "commit 命令"):
            detector_adapter.DetectorAdapter.from_feature_table(
                _Table(model="X", features=_features_with_config(0x52), encoding={
                    "response_slope_sign": 1,
                    "config_blob": {"command": "0x99", "byte_length": 32},
                    "voltage_groups": [{"group": "fine", "codes": ["0x11"]}],
                }))

    def test_missing_register_binding_names_the_setting(self):
        with self.assertRaisesRegex(ValueError, "sample"):
            detector_adapter.DetectorAdapter.from_feature_table(
                _Table(model="X", features=_features_with_config(0x52, drop="sample"), encoding={
                    "response_slope_sign": 1,
                    "config_blob": {"command": "0x52", "byte_length": 32},
                    "voltage_groups": [{"group": "fine", "codes": ["0x11"]}],
                }))

    def test_feature_path_resolution(self):
        self.assertEqual(detector_adapter.feature_path_for("TC002A").name, "tc002a.jsonc")
        self.assertEqual(detector_adapter.feature_path_for("S07-H1A").name, "s07_h1a.jsonc")
        with self.assertRaises(FileNotFoundError):
            detector_adapter.feature_path_for("no_such_fpa")

    def test_repo_descriptors_load_through_the_shared_loader(self):
        from config_loader import load_feature_table
        for name, model in (("tc002a", "TC002A"), ("s07_h1a", "S07-H1A")):
            with self.subTest(name=name):
                table = load_feature_table(FEATURE_DIR / f"{name}.jsonc")
                self.assertEqual(table.model, model)
                self.assertIn("response_slope_sign", table.detector_encoding)
                self.assertTrue(table.detector_encoding["voltage_groups"])

    def test_describe_is_json_safe(self):
        import json
        payload = json.dumps(detector_adapter.load_adapter("s07_h1a").describe())
        self.assertIn("S07-H1A", payload)


class _Feature:
    def __init__(self, name, ftype, binding):
        self.name = name
        self.type = ftype
        self.binding = binding


class _Table:
    def __init__(self, *, model, features, encoding):
        self.model = model
        self.features = tuple(features)
        self.detector_encoding = encoding


def _features_with_config(config_code, drop=None):
    settings = {"clock_mhz": 0x60, "sample": 0x63, "phase_ns": 0x67, "integration_us": 0x54,
                "empty_us": 0x55, "frame_hz": 0x54}
    features = []
    for setting, code in settings.items():
        if setting == drop:
            continue
        features.append(_Feature(setting, "int", {"transport": "detector_cmd", "cmd": hex(code),
                                                  "setting": setting}))
    features.append(_Feature("CommitConfigBits", "command",
                             {"transport": "detector_cmd", "cmd": hex(config_code), "byte_length": 32}))
    return features


# --------------------------------------------------------------------------- slope-aware search


class IntegrationSearch(unittest.TestCase):
    def test_positive_slope_auto_converges(self):
        ctx = FakeScanContext(slope_dn_per_us=1.5, intercept_dn=0.0)
        found = common.find_integration_for_target(ctx, 3000.0, 5.0, gpol_v=1.0, frame_hz=50,
                                                   lo_us=100, hi_us=5000)
        self.assertTrue(found["reached"], found)
        self.assertEqual(found["slope_sign"], 1)
        self.assertEqual(found["slope_sign_source"], "auto")
        self.assertLessEqual(abs(found["integration_us"] - 2000), 3)

    def test_negative_slope_real_polarity_converges(self):
        # TC002A real bench: mean DN falls as integration time grows (response_slope_sign = -1).
        ctx = FakeScanContext(slope_dn_per_us=-1.2, intercept_dn=5000.0)
        found = common.find_integration_for_target(ctx, 2000.0, 5.0, gpol_v=2.75, frame_hz=50,
                                                   lo_us=100, hi_us=5000)
        self.assertTrue(found["reached"], found)
        self.assertEqual(found["slope_sign"], -1)
        self.assertEqual(found["slope_sign_source"], "auto")
        self.assertLessEqual(abs(found["integration_us"] - 2500), 3)

    def test_explicit_slope_sign_skips_the_probe_captures(self):
        ctx = FakeScanContext(slope_dn_per_us=-1.2, intercept_dn=5000.0)
        found = common.find_integration_for_target(ctx, 2000.0, 5.0, gpol_v=2.75, frame_hz=50,
                                                   lo_us=100, hi_us=5000, slope_sign=-1)
        self.assertTrue(found["reached"], found)
        self.assertEqual(found["slope_sign_source"], "explicit")
        self.assertEqual(found["slope_probes"], [])

    def test_wrong_explicit_sign_does_not_converge(self):
        ctx = FakeScanContext(slope_dn_per_us=-1.2, intercept_dn=5000.0)
        found = common.find_integration_for_target(ctx, 2000.0, 5.0, gpol_v=2.75, frame_hz=50,
                                                   lo_us=100, hi_us=5000, slope_sign=+1)
        self.assertFalse(found["reached"], found)

    def test_flat_response_falls_back_explicitly(self):
        ctx = FakeScanContext(slope_dn_per_us=0.0, intercept_dn=1000.0)
        found = common.find_integration_for_target(ctx, 1000.0, 5.0, gpol_v=1.0, frame_hz=50,
                                                   lo_us=100, hi_us=5000)
        self.assertTrue(found["reached"], found)
        self.assertEqual(found["slope_sign"], 1)
        self.assertEqual(found["slope_sign_source"], "auto_fallback")

    def test_invalid_arguments_are_rejected(self):
        ctx = FakeScanContext(1.0, 0.0)
        with self.assertRaisesRegex(ValueError, "slope_sign"):
            common.find_integration_for_target(ctx, 10.0, 1.0, gpol_v=1.0, frame_hz=50,
                                               lo_us=10, hi_us=20, slope_sign=0)
        with self.assertRaisesRegex(ValueError, "lo_us"):
            common.find_integration_for_target(ctx, 10.0, 1.0, gpol_v=1.0, frame_hz=50,
                                               lo_us=20, hi_us=10)

    def test_adapter_slope_helpers_agree(self):
        self.assertEqual(detector_adapter.slope_sign_for("tc002a"), -1)
        self.assertEqual(detector_adapter.slope_sign_for("s07_h1a"), +1)
        self.assertEqual(detector_adapter.slope_sign_for(detector_adapter.load_adapter("s07_h1a")), +1)


if __name__ == "__main__":
    unittest.main()
