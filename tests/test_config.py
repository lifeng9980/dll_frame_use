import json

import pytest

from irworkbench.config import load_station_config


def write_config(tmp_path, **changes):
    data = {
        "station_id": "offline",
        "access": "exclusive_direct",
        "sdk_prefix": "sdk",
        "devices": {
            "meter": {"driver": "dmm6500", "connection": {"port": "COM9", "timeout_ms": 100},
                      "dmm_mode": "diode"},
        },
    }
    data.update(changes)
    path = tmp_path / "station.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_only_dmm_is_a_complete_reading_station(tmp_path):
    config = load_station_config(write_config(tmp_path))
    assert config.sdk_prefix == tmp_path / "sdk"
    assert tuple(config.devices) == ("meter",)
    assert config.devices["meter"].dmm_mode == "diode"
    assert config.power is None
    assert config.poll_interval_ms == 1000


@pytest.mark.parametrize("access", ["shared", "hub", None])
def test_exclusive_access_is_explicit(tmp_path, access):
    with pytest.raises(ValueError, match="exclusive_direct"):
        load_station_config(write_config(tmp_path, access=access))


def test_conflicting_physical_endpoints_are_rejected(tmp_path):
    devices = {
        "dmm": {"driver": "dmm6500", "connection": {"port": "COM9", "timeout_ms": 200}},
        "power": {"driver": "udp6730", "connection": {"port": "com9", "timeout_ms": 200}},
    }
    with pytest.raises(ValueError, match="duplicate endpoint"):
        load_station_config(write_config(tmp_path, devices=devices))


@pytest.mark.parametrize("alias", ["ASRL9::INSTR", "asrl9", "com9"])
def test_visa_serial_alias_conflicts_with_the_same_direct_port(tmp_path, alias):
    devices = {
        "dmm": {"driver": "dmm6500", "connection": {"visa_resource": alias, "timeout_ms": 200}},
        "power": {"driver": "udp6730", "connection": {"port": r"\\.\COM9", "timeout_ms": 200}},
    }
    with pytest.raises(ValueError, match="duplicate endpoint"):
        load_station_config(write_config(tmp_path, devices=devices))


def test_distinct_serial_endpoint_does_not_change_the_visa_resource(tmp_path):
    devices = {
        "dmm": {"driver": "dmm6500", "connection": {"visa_resource": "ASRL8::INSTR", "timeout_ms": 200}},
        "power": {"driver": "udp6730", "connection": {"port": "COM9", "timeout_ms": 200}},
    }
    config = load_station_config(write_config(tmp_path, devices=devices))
    assert config.devices["dmm"].connection["visa_resource"] == "ASRL8::INSTR"


@pytest.mark.parametrize("connection", [{"port": "COM8", "host": "localhost", "timeout_ms": 1},
                                         {"port": "COM8"},
                                         {"port": "COM8", "timeout_ms": True}])
def test_connection_must_be_unambiguous_and_bounded(tmp_path, connection):
    devices = {"dmm": {"driver": "dmm6500", "connection": connection}}
    with pytest.raises(ValueError):
        load_station_config(write_config(tmp_path, devices=devices))


def test_power_roles_require_distinct_configured_channels(tmp_path):
    devices = {"ps": {"driver": "it6332a", "connection": {"port": "COM8", "timeout_ms": 100},
                       "channels": [1, 2]}}
    limits = {"device_id": "ps", "channel": 1, "voltage_v": 12, "current_limit_a": 2,
              "voltage_tolerance_v": 0.2, "current_limit_tolerance_a": 0.1,
              "max_current_a": 1.9, "off_max_a": 0.01}
    power = {"detector": limits, "cooler": {**limits, "channel": 2}, "off_delay_ms": 5000,
             "sample_max_age_ms": 2500, "sample_interval_ms": 200, "startup_min_a": 0.3, "startup_samples": 3,
             "stable_max_a": 0.3, "stable_samples": 5, "stable_variation_a": 0.02}
    parsed = load_station_config(write_config(tmp_path, devices=devices, power=power)).power
    assert parsed.detector.channel == 1
    assert parsed.cooler.channel == 2
    assert parsed.detector.output_settle_ms == 0
    for settle in (0, 10000):
        changed = {**power, "detector": {**limits, "output_settle_ms": settle}}
        assert load_station_config(write_config(tmp_path, devices=devices, power=changed)).power.detector.output_settle_ms == settle
    for settle in (-1, 10001, True, 1.5, "100", None):
        changed = {**power, "detector": {**limits, "output_settle_ms": settle}}
        with pytest.raises(ValueError, match="output_settle_ms"):
            load_station_config(write_config(tmp_path, devices=devices, power=changed))
    for update in ({"cooler": limits}, {"off_delay_ms": 0}, {"startup_min_a": float("nan")}):
        with pytest.raises(ValueError):
            load_station_config(write_config(tmp_path, devices=devices, power={**power, **update}))


@pytest.mark.parametrize("bits", [17, 32, True, -1])
def test_fx3_valid_bits_do_not_exceed_u16(tmp_path, bits):
    with pytest.raises(ValueError, match="valid_bits"):
        load_station_config(write_config(tmp_path, capture={"backend": "fx3", "name": "FX3", "valid_bits": bits}))


@pytest.mark.parametrize("backend,bits", [("fx3", 0), ("fx3", 16), ("raw_replay", 32)])
def test_capture_valid_bits_preserve_supported_width(tmp_path, backend, bits):
    config = load_station_config(write_config(tmp_path, capture={"backend": backend, "name": "source", "valid_bits": bits}))
    assert config.capture.valid_bits == bits


def test_detector_profile_is_explicit_and_paths_are_station_relative(tmp_path):
    spec = {"connection": {"port": "COM5", "baud_rate": 115200, "timeout_ms": 1200},
            "profile": "profiles/dut.jsonc", "features": "features/dut.jsonc",
            "steps": ["phase"], "settings": {"phase_ns": 70}}
    config = load_station_config(write_config(tmp_path, detector=spec))
    assert config.detector.profile == tmp_path / "profiles/dut.jsonc"
    assert config.detector.features == tmp_path / "features/dut.jsonc"
    assert config.detector.steps == ("phase",)
    assert config.detector.settings == {"phase_ns": 70}
    assert config.detector.connection["port"] == "COM5"
    assert config.detector.boot_wait_ms is None  # Legacy JSON loads; manual open must require a choice.
    for wait in (0, 600000):
        parsed = load_station_config(write_config(tmp_path, detector={**spec, "boot_wait_ms": wait}))
        assert parsed.detector.boot_wait_ms == wait
    for wait in (-1, 600001, True, 1.5, "4000", None):
        with pytest.raises(ValueError, match="boot_wait_ms"):
            load_station_config(write_config(tmp_path, detector={**spec, "boot_wait_ms": wait}))
    for change in ({"steps": []}, {"steps": ["phase", "phase"]},
                   {"steps": ["auto"]}, {"profile": ""},
                   {"connection": {"port": "COM9", "timeout_ms": 100}}):
        with pytest.raises(ValueError):
            load_station_config(write_config(tmp_path, detector={**spec, **change}))
