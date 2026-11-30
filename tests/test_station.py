"""Stage 2 instrument contract tests: official ctypes ABI, fake native exports only."""
import importlib.util
import json
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType, SimpleNamespace
import sys

import pytest

from irworkbench.station import Station, StationReadbackError


@pytest.fixture(scope="module")
def binding():
    # Import the installed declarations without loading either SDK DLL or opening devices.
    prefix = Path(os.environ.get("IRWORKBENCH_TEST_SDK", Path(__file__).parents[1] /
                                 "dist/phase1/sdk-24dc33a-release"))
    name = "_station_test_irsdk"
    package = prefix / "bindings/python/irsdk"
    spec = importlib.util.spec_from_file_location(name, package / "__init__.py",
                                                 submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        for key in tuple(sys.modules):
            if key == name or key.startswith(name + "."):
                del sys.modules[key]


def device(driver, *, channels=(), dmm_mode="any", connection=None):
    return SimpleNamespace(driver=driver, channels=channels, dmm_mode=dmm_mode,
                           connection=MappingProxyType(connection or {"host": "127.0.0.1"}))


class FakeNative:
    def __init__(self, ir):
        self.ir = ir
        self.calls = []
        self.statuses = {}
        self.handles = set()
        self.next_handle = 2**40
        self.power = dict(setpoint_v=12.0, current_limit_a=2.0, measured_v=11.99,
                          measured_a=0.15, output_enabled=0)
        self.dmm = dict(value=1.25, mode=ir.IR_DMM_MODE_DCV, valid=1)
        self.blackbody = dict(actual_c=24.5, setpoint_c=25.0, stable=1)
        self.cooler = dict(raw_value=123456, valid=1, voltage_mv=1234.56)
        self.blackbody_readback = None
        self.follow_writes = True
        self.zero_handle = False

    def __getattr__(self, name):
        if not name.startswith("IR_"):
            raise AttributeError(name)

        def invoke(*args):
            values, err, size = args[:-2], args[-2], args[-1]
            self.calls.append((name, values))
            handle = values[0] if name != "IR_OpenDevice" else None
            status = self.statuses.get((name, handle), self.statuses.get(name, 0))
            if name == "IR_CloseDevice" and status in (0, self.ir.IR_IO_ERROR, self.ir.IR_INVALID_HANDLE):
                self.handles.discard(handle)
            if status:
                err.value = b"fake native diagnostic"
                return status
            if name == "IR_OpenDevice":
                self.next_handle += 1
                values[2]._obj.value = 0 if self.zero_handle else self.next_handle
                self.handles.add(values[2]._obj.value)
            elif name in ("IR_ReadPower", "IR_SetPowerOutput", "IR_SetPowerChannel"):
                if self.follow_writes and name == "IR_SetPowerOutput":
                    self.power["output_enabled"] = values[2]
                if self.follow_writes and name == "IR_SetPowerChannel":
                    self.power.update(setpoint_v=values[2], current_limit_a=values[3])
                self.fill(values[-1]._obj, self.power)
            elif name == "IR_ReadDmm":
                self.fill(values[-1]._obj, self.dmm)
            elif name == "IR_SetDmmMode" and self.follow_writes:
                self.dmm["mode"] = values[1]
            elif name == "IR_ReadBlackbody":
                self.fill(values[-1]._obj, self.blackbody)
            elif name == "IR_SetBlackbody":
                values[-1]._obj.value = values[1] if self.blackbody_readback is None else self.blackbody_readback
            elif name == "IR_ReadCooler":
                self.fill(values[-1]._obj, self.cooler)
            return 0
        return invoke

    @staticmethod
    def fill(reading, fields):
        for key, value in fields.items():
            setattr(reading, key, value)


@pytest.fixture
def rig(binding):
    native = FakeNative(binding)
    sdk = SimpleNamespace(binding=binding, libraries=SimpleNamespace(station=native))
    configs = {
        "dp": device("dp100", channels=(1,), connection={"driver_path": "桥.dll", "driver_id": "dp100",
                    "driver_config": {"dll_path": "vendor.dll", "serial": "ABC123"}}),
        "udp": device("udp6730", channels=(1,)),
        "it": device("it6332a", channels=(1, 2, 3)),
        "dmm": device("dmm6500"), "pcn": device("pcn7-lt"),
        "dcn": device("dcn1000"), "cooler": device("cooler-modbus"),
    }
    return Station(sdk, SimpleNamespace(devices=MappingProxyType(configs))), native, binding, configs


def test_construct_is_inert_and_connect_uses_official_kind_json_and_64_bit_handle(rig):
    station, native, ir, configs = rig
    assert native.calls == []
    expected = {"dp": ir.IR_EXTERNAL_POWER, "udp": ir.IR_UDP6730, "it": ir.IR_IT6332A,
                "dmm": ir.IR_DMM6500, "pcn": ir.IR_PCN7LT, "dcn": ir.IR_DCN1000,
                "cooler": ir.IR_COOLER_MODBUS}
    for name, kind in expected.items():
        assert not station.is_connected(name)
        station.connect(name)
        assert station.is_connected(name)
        function, args = native.calls[-1]
        assert function == "IR_OpenDevice" and args[0] == kind
        assert json.loads(args[1]) == dict(configs[name].connection)
        assert isinstance(args[2]._obj, ir.HANDLE) and args[2]._obj.value > 2**32
    calls = list(native.calls)
    station.connect("dp")
    assert native.calls == calls
    station.close()
    assert native.handles == set()
    assert all(call[0] in ("IR_OpenDevice", "IR_CloseDevice") for call in native.calls)


def test_connect_failure_retains_native_status_and_does_not_publish_handle(rig):
    station, native, ir, _ = rig
    native.statuses["IR_OpenDevice"] = ir.IR_TIMEOUT
    with pytest.raises(ir.SdkCallError) as error:
        station.connect("dp")
    assert error.value.status == ir.IR_TIMEOUT
    assert error.value.text == "fake native diagnostic"
    assert not station.is_connected("dp")
    native.statuses.clear()
    station.connect("dp")
    assert station.is_connected("dp")


def test_success_with_null_handle_is_not_connected(rig):
    station, native, _, _ = rig
    native.zero_handle = True
    with pytest.raises(StationReadbackError):
        station.connect("dp")
    assert not station.is_connected("dp")


@pytest.mark.parametrize("code,consumed", [(0, True), (6, True), (5, True), (9, False), (2, False)])
def test_disconnect_obeys_close_status_consumption_without_error_text_parsing(rig, code, consumed):
    station, native, ir, _ = rig
    station.connect("dp")
    handle = native.next_handle
    native.statuses["IR_CloseDevice"] = code
    if code:
        with pytest.raises(ir.SdkCallError) as error:
            station.disconnect("dp")
        assert error.value.status == code
    else:
        station.disconnect("dp")
    assert station.is_connected("dp") is not consumed
    native.statuses.clear()
    station.disconnect("dp")
    closes = [args[0] for name, args in native.calls if name == "IR_CloseDevice"]
    assert closes == ([handle] if consumed else [handle, handle])


def test_close_attempts_every_connection_aggregates_errors_and_only_retries_live_handles(rig):
    station, native, ir, _ = rig
    for name in ("dp", "udp", "it"):
        station.connect(name)
    handles = sorted(native.handles)
    native.statuses[("IR_CloseDevice", handles[0])] = ir.IR_BUSY
    native.statuses[("IR_CloseDevice", handles[1])] = ir.IR_IO_ERROR
    with pytest.raises(ExceptionGroup) as error:
        station.close()
    assert [e.status for e in error.value.exceptions] == [ir.IR_BUSY, ir.IR_IO_ERROR]
    assert [args[0] for name, args in native.calls if name == "IR_CloseDevice"] == handles
    assert station.is_connected("dp") and not station.is_connected("udp") and not station.is_connected("it")
    native.statuses.clear()
    station.close()
    assert native.calls[-1][1][0] == handles[0]


@pytest.mark.parametrize("name", ["dp", "udp", "it"])
def test_power_reads_return_actual_values_and_boolean_output(rig, name):
    station, native, _, _ = rig
    station.connect(name)
    actual = station.read(name, channel=1)
    assert actual == {**native.power, "output_enabled": False}
    assert type(actual["output_enabled"]) is bool
    native.power.update(measured_v=12.1, output_enabled=1)
    assert station.read(name, channel=1)["measured_v"] == 12.1
    assert station.read(name, channel=1)["output_enabled"] is True


@pytest.mark.parametrize("field,bad", [("setpoint_v", float("nan")), ("current_limit_a", float("inf")),
                                      ("measured_v", -float("inf")), ("measured_a", float("nan")),
                                      ("output_enabled", 2)])
def test_invalid_power_readback_is_never_valid(rig, field, bad):
    station, native, _, _ = rig
    station.connect("dp")
    native.power[field] = bad
    with pytest.raises(StationReadbackError):
        station.read("dp")


def test_channel_selection_is_explicit_and_configuration_bounded(rig):
    station, native, _, _ = rig
    station.connect("it")
    station.connect("dp")
    before = len(native.calls)
    for channel in (None, 0, 4, True, 1.5):
        with pytest.raises(ValueError):
            station.read("it", channel)
    for channel in (0, 2, True, 1.0):
        with pytest.raises(ValueError):
            station.read("dp", channel)
    assert len(native.calls) == before
    assert station.read("dp")["setpoint_v"] == 12.0


@pytest.mark.parametrize("mode,code,unit", [("dcv", 1, "V"), ("dci", 2, "A"),
                                           ("res", 3, "Ohm"), ("diode", 4, "V")])
def test_dmm_modes_use_official_enum_and_verify_real_readback(rig, mode, code, unit):
    station, native, ir, configs = rig
    station.connect("dmm")
    station.set_dmm_mode("dmm", mode)
    assert [name for name, _ in native.calls[-2:]] == ["IR_SetDmmMode", "IR_ReadDmm"]
    assert native.calls[-2][1][1] == code and native.calls[-1][1][1] == code
    assert station.read("dmm") == {"value": 1.25, "mode": mode, "unit": unit}
    assert configs["dmm"].dmm_mode == "any"
    assert ir.IR_DMM_MODE_ANY == 0


@pytest.mark.parametrize("updates", [dict(valid=0), dict(valid=2), dict(mode=0), dict(mode=99),
                                      dict(value=float("nan")), dict(value=float("inf"))])
def test_invalid_dmm_readback_is_rejected(rig, updates):
    station, native, _, _ = rig
    station.connect("dmm")
    native.dmm.update(updates)
    with pytest.raises(StationReadbackError):
        station.read("dmm")


def test_dmm_configured_expectation_and_mode_write_readback_mismatch(rig):
    station, native, _, configs = rig
    configs["dmm"].dmm_mode = "dci"
    station.connect("dmm")
    with pytest.raises(StationReadbackError):
        station.read("dmm")
    native.follow_writes = False
    with pytest.raises(StationReadbackError):
        station.set_dmm_mode("dmm", "res")


@pytest.mark.parametrize("name", ["pcn", "dcn"])
def test_blackbody_actual_setpoint_and_stability_are_returned_from_sdk(rig, name):
    station, native, _, _ = rig
    station.connect(name)
    assert station.read(name) == dict(actual_c=24.5, setpoint_c=25.0, stable=True)
    assert type(station.read(name)["stable"]) is bool
    assert station.set_blackbody(name, 30.0) == 30.0
    native.blackbody_readback = 30.001
    assert station.set_blackbody(name, 30.0) == 30.001
    native.blackbody_readback = 29.0
    with pytest.raises(StationReadbackError):
        station.set_blackbody(name, 30.0)


@pytest.mark.parametrize("field,bad", [("actual_c", float("nan")), ("setpoint_c", float("inf")),
                                      ("stable", 2)])
def test_invalid_blackbody_reading_is_rejected(rig, field, bad):
    station, native, _, _ = rig
    station.connect("pcn")
    native.blackbody[field] = bad
    with pytest.raises(StationReadbackError):
        station.read("pcn")


def test_cooler_values_and_validity(rig):
    station, native, _, _ = rig
    station.connect("cooler")
    assert station.read("cooler") == {"voltage_mv": 1234.56, "raw_value": 123456}
    for change in (dict(valid=0), dict(valid=2), dict(voltage_mv=float("nan"))):
        native.cooler = dict(raw_value=123456, valid=1, voltage_mv=1234.56)
        native.cooler.update(change)
        with pytest.raises(StationReadbackError):
            station.read("cooler")


@pytest.mark.parametrize("name", ["dp", "udp", "it"])
def test_power_output_returns_real_state_and_rejects_mismatch(rig, name):
    station, native, _, _ = rig
    station.connect(name)
    assert station.set_power_output(name, 1, True)["output_enabled"] is True
    native.follow_writes = False
    with pytest.raises(StationReadbackError):
        station.set_power_output(name, 1, False)


def test_it_setpoints_use_readback_with_sdk_tolerance(rig):
    station, native, _, _ = rig
    station.connect("it")
    assert station.set_power_channel("it", 2, 5.0, 0.5)["setpoint_v"] == 5.0
    native.follow_writes = False
    native.power.update(setpoint_v=5.01, current_limit_a=0.501)
    assert station.set_power_channel("it", 2, 5.0, 0.5)["current_limit_a"] == 0.501
    native.power["setpoint_v"] = 4.0
    with pytest.raises(StationReadbackError):
        station.set_power_channel("it", 2, 5.0, 0.5)


@pytest.mark.parametrize("name", ["dp", "udp"])
def test_unsupported_power_set_is_rejected_before_native_call(rig, name):
    station, native, _, _ = rig
    station.connect(name)
    before = len(native.calls)
    with pytest.raises(ValueError, match="support"):
        station.set_power_channel(name, 1, 12.0, 2.0)
    assert len(native.calls) == before


@pytest.mark.parametrize("operation", [
    lambda s: s.set_power_output("it", 1, 1),
    lambda s: s.set_power_output("it", True, True),
    lambda s: s.set_power_channel("it", 1, float("nan"), 1.0),
    lambda s: s.set_power_channel("it", 1, 1.0, float("inf")),
    lambda s: s.set_power_channel("it", 1, -1.0, 1.0),
    lambda s: s.set_power_channel("it", 1, 1.0, -1.0),
    lambda s: s.set_power_channel("it", 1, True, 1.0),
    lambda s: s.set_blackbody("pcn", float("nan")),
    lambda s: s.set_blackbody("pcn", "30"),
    lambda s: s.set_dmm_mode("dmm", "any"),
    lambda s: s.set_dmm_mode("dmm", "unknown"),
    lambda s: s.set_dmm_mode("it", "dcv"),
    lambda s: s.set_blackbody("dp", 20),
    lambda s: s.read("dmm", 1),
])
def test_invalid_operations_fail_before_any_native_call(rig, operation):
    station, native, _, _ = rig
    for name in ("it", "pcn", "dmm", "dp"):
        station.connect(name)
    before = len(native.calls)
    with pytest.raises(ValueError):
        operation(station)
    assert len(native.calls) == before


def test_not_connected_unknown_device_and_native_read_error(rig):
    station, native, ir, _ = rig
    with pytest.raises(KeyError):
        station.connect("missing")
    with pytest.raises(RuntimeError, match="connect"):
        station.read("dp")
    station.connect("dp")
    native.statuses["IR_ReadPower"] = ir.IR_TIMEOUT
    with pytest.raises(ir.SdkCallError) as error:
        station.read("dp")
    assert error.value.status == ir.IR_TIMEOUT


@pytest.mark.parametrize("operation", [lambda s: s.connect("dp"), lambda s: s.disconnect("dp"),
    lambda s: s.is_connected("dp"), lambda s: s.close(), lambda s: s.read("dp"),
    lambda s: s.set_power_output("dp", 1, True), lambda s: s.set_power_channel("it", 1, 1, 1),
    lambda s: s.set_blackbody("pcn", 25), lambda s: s.set_dmm_mode("dmm", "dcv")])
def test_all_public_operations_enforce_construction_thread_before_native_calls(rig, operation):
    station, native, _, _ = rig
    with ThreadPoolExecutor(1) as pool:
        with pytest.raises(RuntimeError, match="thread"):
            pool.submit(operation, station).result(timeout=2)
    assert native.calls == []


@pytest.mark.parametrize("name,function,operation", [
    ("it", "IR_SetPowerOutput", lambda s: s.set_power_output("it", 1, True)),
    ("it", "IR_SetPowerChannel", lambda s: s.set_power_channel("it", 1, 5, 1)),
    ("pcn", "IR_SetBlackbody", lambda s: s.set_blackbody("pcn", 30)),
    ("dmm", "IR_SetDmmMode", lambda s: s.set_dmm_mode("dmm", "dcv")),
])
def test_write_failure_keeps_native_diagnostic_and_does_not_retry(rig, name, function, operation):
    station, native, ir, _ = rig
    station.connect(name)
    native.statuses[function] = ir.IR_TIMEOUT
    before = len(native.calls)
    with pytest.raises(ir.SdkCallError) as error:
        operation(station)
    assert error.value.status == ir.IR_TIMEOUT and error.value.function == function
    assert error.value.text == "fake native diagnostic"
    assert len(native.calls) == before + 1
    assert station.is_connected(name)


@pytest.mark.parametrize("name,target", [("pcn", -61), ("pcn", 101), ("dcn", -6), ("dcn", 101)])
def test_blackbody_default_software_windows_reject_before_write(rig, name, target):
    station, native, _, _ = rig
    station.connect(name)
    before = len(native.calls)
    with pytest.raises(ValueError, match="window"):
        station.set_blackbody(name, target)
    assert len(native.calls) == before


def test_blackbody_configured_window_and_invalid_set_readback(rig):
    station, native, _, configs = rig
    configs["pcn"].connection = MappingProxyType({"min_setpoint_c": 20, "max_setpoint_c": 40})
    station.connect("pcn")
    with pytest.raises(ValueError):
        station.set_blackbody("pcn", 19)
    native.blackbody_readback = float("nan")
    with pytest.raises(StationReadbackError):
        station.set_blackbody("pcn", 25)


@pytest.mark.parametrize("operation", [lambda s: s.set_power_channel("it", 1, 1, 0),
                                      lambda s: s.set_power_output("it", 1, "ON")])
def test_write_domain_validation_rejects_zero_limit_and_truthy_strings(rig, operation):
    station, native, _, _ = rig
    station.connect("it")
    before = len(native.calls)
    with pytest.raises(ValueError):
        operation(station)
    assert len(native.calls) == before


@pytest.mark.parametrize("operation", [lambda s: s.set_power_output("it", 1, True),
                                      lambda s: s.set_power_channel("it", 1, 5, 1)])
def test_successful_write_with_invalid_measurement_does_not_return_readback(rig, operation):
    station, native, _, _ = rig
    station.connect("it")
    native.power["measured_a"] = float("nan")
    with pytest.raises(StationReadbackError):
        operation(station)


def test_configured_channel_subset_and_cooler_consistency(rig):
    station, native, _, configs = rig
    configs["it"].channels = (2,)
    station.connect("it")
    with pytest.raises(ValueError):
        station.set_power_output("it", 1, True)
    assert station.read("it")["setpoint_v"] == 12
    assert native.calls[-1][1][1] == 2
    station.connect("cooler")
    native.cooler["voltage_mv"] = 999
    with pytest.raises(StationReadbackError):
        station.read("cooler")
