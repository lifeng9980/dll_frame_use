"""Detector profile, lifecycle and ACK regressions; never open physical devices."""
import ctypes as c
import importlib.util
import json
import os
from pathlib import Path
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from irworkbench.detector import Detector, DetectorProfile, DetectorStateError

ROOT = Path(__file__).parents[1]
SETTINGS = dict(clock_mhz=10, sample=3, phase_ns=70,
                integration_us=5000, frame_hz=50, empty_us=15000)


@pytest.fixture(scope="module")
def binding():
    prefix = Path(os.environ["IRWORKBENCH_TEST_SDK"])
    package = prefix / "bindings/python/irsdk"
    name = "_detector_test_irsdk"
    spec = importlib.util.spec_from_file_location(name, package / "__init__.py",
                                                 submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    for key in tuple(sys.modules):
        if key == name or key.startswith(name + "."):
            del sys.modules[key]


class Native:
    def __init__(self):
        self.calls = []
        self.status = 0
        self.fail_at = None
        self.zero_handle = False

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, args[:-2]))
            if name == "IR_OpenDevice":
                args[2]._obj.value = 0 if self.zero_handle else 2**40 + 7
            if self.status or len(self.calls) == self.fail_at:
                args[-2].value = b"injected failure"
                return self.status or 6
            return 0
        return call


@pytest.fixture
def rig(binding, tmp_path):
    native = Native()
    sdk = SimpleNamespace(binding=binding, libraries=SimpleNamespace(station=native))
    # Synthetic profile data stays in pytest scratch; no old App or hardware dependency.
    data = {"schema_version": 1, "detector": {"id": "TC002A"},
            "voltage_config": {"fine": [3.6, 3.3, 5.0, 3.3],
                               "normal": [1.5, 1.5, 1.5, 3.3],
                               "bias": [2.75, 1, 3.3, 3.6, 0, 0, 0, 0, 2, 1.92, 1.92]},
            "config_data": {"command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
                            "fields": [{"start_bit": 0, "bit_length": 40,
                                        "value": "".join(f"{byte:08b}"[::-1] for byte in bytes.fromhex("180080cfff"))}]}}
    path = tmp_path / "profile.jsonc"
    path.write_text("/* synthetic profile */\n" + json.dumps(data), encoding="utf-8")
    profile = DetectorProfile.from_files(path, ROOT / "config/features/tc002a.jsonc")
    gate = [True]
    detector = Detector(sdk, {"port": "COM5", "baud_rate": 115200, "timeout_ms": 1200},
                        profile, power_ready=lambda: gate[0])
    return detector, native, gate


def initialize(rig):
    detector, native, gate = rig
    detector.open()
    return detector.initialize(("voltage", "clock", "config", "timing", "sample", "phase"), SETTINGS)


def test_inert_constructor_explicit_open_and_ack_is_not_readback(rig, binding):
    detector, native, gate = rig
    assert native.calls == []
    assert detector.state == "closed"
    acknowledgements = initialize(rig)
    assert detector.state == "ready"
    assert len(acknowledgements) == 25
    assert native.calls[0][1][0] == binding.IR_DETECTOR_SERIAL
    assert native.calls[0][1][2]._obj.value == 2**40 + 7
    assert acknowledgements[-1].payload == bytes.fromhex("cd0901")
    assert all(ack.evidence == "protocol_ack" for ack in acknowledgements)
    assert detector.ack_history == acknowledgements
    detector.close()
    assert detector.state == "closed"
    assert native.calls[-1][0] == "IR_CloseDevice"


def test_profile_blob_voltage_and_parameter_encodings(rig):
    detector, native, gate = rig
    profile = detector.profile
    assert profile.commands("config", SETTINGS)[0][1] == bytes.fromhex("180080cfff") + bytes(27)
    assert profile.gpol(2.75) == ((0x21, bytes.fromhex("cc8c")),)
    initialize(rig)
    tint = detector.set_tint(6000, frame_hz=50, empty_us=14000)
    assert [(a.command, a.payload) for a in tint] == [(0x50, bytes.fromhex("701700")),
                                                    (0x51, bytes.fromhex("b03600"))]
    assert detector.set_phase(70)[0].payload == bytes.fromhex("cd0901")
    assert detector.set_gpol(2.75)[0].payload == bytes.fromhex("cc8c")


def test_selected_steps_and_prevalidation_make_no_partial_writes(rig):
    detector, native, gate = rig
    detector.open()
    for steps, settings in [(("phase", "unknown"), SETTINGS),
                            (("phase", "phase"), SETTINGS),
                            (("phase", "timing"), {**SETTINGS, "integration_us": 30000})]:
        before = len(native.calls)
        with pytest.raises(ValueError):
            detector.initialize(steps, settings)
        assert len(native.calls) == before
        assert detector.state == "open"
    acks = detector.initialize(("phase",), {"phase_ns": 70})
    assert len(acks) == 1
    assert detector.state == "ready"


@pytest.mark.parametrize("operation", [lambda d: d.set_gpol(2.75), lambda d: d.set_phase(70),
                                      lambda d: d.set_tint(5000, frame_hz=50, empty_us=15000)])
def test_not_ready_and_power_gate(rig, operation):
    detector, native, gate = rig
    with pytest.raises(DetectorStateError):
        operation(detector)
    initialize(rig)
    gate[0] = False
    before = len(native.calls)
    with pytest.raises(DetectorStateError, match="power"):
        operation(detector)
    assert len(native.calls) == before
    assert detector.state == "uncertain"


def test_missing_gate_blocks_initialization(rig):
    detector, native, gate = rig
    detector._power_ready = None
    detector.open()
    with pytest.raises(DetectorStateError, match="power"):
        detector.initialize(("phase",), SETTINGS)
    assert len(native.calls) == 1


def test_mid_batch_gate_loss_retains_ack_and_blocks_followup(rig):
    detector, native, gate = rig
    detector.open()
    calls = iter((True, False))
    detector._power_ready = lambda: next(calls)
    with pytest.raises(DetectorStateError):
        detector.initialize(("timing",), SETTINGS)
    assert len(detector.ack_history) == 1
    assert len(native.calls) == 2
    assert detector.state == "uncertain"
    with pytest.raises(DetectorStateError):
        detector.initialize(("phase",), SETTINGS)


def test_ack_loss_does_not_retry_or_claim_ready(rig):
    detector, native, gate = rig
    detector.open()
    native.fail_at = 3
    with pytest.raises(detector.sdk.binding.SdkCallError):
        detector.initialize(("timing",), SETTINGS)
    assert len(detector.ack_history) == 1
    assert len(native.calls) == 3
    assert detector.state == "uncertain"
    with pytest.raises(DetectorStateError):
        detector.set_phase(70)
    detector.close()
    detector.open()
    assert detector.ack_history == ()
    assert detector.state == "open"


@pytest.mark.parametrize("status,retained", [(0, False), (2, True), (9, True), (4, True), (5, False), (6, False)])
def test_official_close_consumption(rig, status, retained):
    detector, native, gate = rig
    detector.open()
    native.status = status
    if status:
        with pytest.raises(detector.sdk.binding.SdkCallError):
            detector.close()
    else:
        detector.close()
    assert detector.is_open is retained
    before = len(native.calls)
    if retained:
        assert detector.state == "uncertain"
        native.status = 0
        detector.close()
        assert len(native.calls) == before + 1
    else:
        detector.close()
        assert len(native.calls) == before


@pytest.mark.parametrize("value", [-1, 1829, True, float("nan"), 1.5])
def test_bad_phase_no_io(rig, value):
    detector, native, gate = rig
    initialize(rig)
    before = len(native.calls)
    with pytest.raises(ValueError):
        detector.set_phase(value)
    assert len(native.calls) == before
    assert detector.state == "ready"


@pytest.mark.parametrize("value", [-0.01, 5.01, True, float("inf")])
def test_bad_gpol_no_io(rig, value):
    detector, native, gate = rig
    initialize(rig)
    before = len(native.calls)
    with pytest.raises(ValueError):
        detector.set_gpol(value)
    assert len(native.calls) == before


def test_same_thread_and_null_handle(rig):
    detector, native, gate = rig
    with ThreadPoolExecutor() as pool:
        with pytest.raises(RuntimeError, match="thread"):
            pool.submit(detector.open).result()
    assert not native.calls
    native.zero_handle = True
    with pytest.raises(DetectorStateError):
        detector.open()
    assert detector.state == "closed"


def test_descriptor_commit_binding_must_agree_before_use(rig):
    detector, native, gate = rig
    import copy
    descriptor = copy.deepcopy(detector.profile._descriptor)
    node = next(node for node in descriptor["features"] if node["name"] == "CommitConfigBits")
    node["binding"]["cmd"] = "0x53"
    with pytest.raises(ValueError, match="blob"):
        DetectorProfile(detector.profile._profile, descriptor)


@pytest.mark.parametrize("values", [(0, 50, 15000), (20001, 50, 0), (5000, 0, 0),
                                    (5000, True, 0), (5000, 50, -1), (True, 50, 0)])
def test_bad_timing_never_emits_a_partial_pair(rig, values):
    detector, native, gate = rig
    initialize(rig)
    before = len(native.calls)
    integration, hz, empty = values
    with pytest.raises(ValueError):
        detector.set_tint(integration, frame_hz=hz, empty_us=empty)
    assert len(native.calls) == before
    assert detector.state == "ready"


def test_profile_model_mismatch_and_bad_fields_no_io(rig):
    detector, native, gate = rig
    import copy
    profile = copy.deepcopy(detector.profile._profile)
    profile["detector"]["id"] = "other"
    with pytest.raises(ValueError, match="model"):
        DetectorProfile(profile, detector.profile._descriptor)
    profile = copy.deepcopy(detector.profile._profile)
    profile["config_data"]["fields"].append(dict(profile["config_data"]["fields"][0]))
    bad = DetectorProfile(profile, detector.profile._descriptor)
    detector.profile = bad
    detector.open()
    with pytest.raises(ValueError, match="overlapping"):
        detector.initialize(("phase", "config"), SETTINGS)
    assert len(native.calls) == 1
