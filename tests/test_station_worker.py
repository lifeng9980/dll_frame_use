import csv
import math
from dataclasses import replace
from types import SimpleNamespace, MappingProxyType
from pathlib import Path
import threading
from time import monotonic

from PySide6 import QtCore, QtTest, QtWidgets
import pytest

from irworkbench.config import DeviceConfig, StationConfig
from irworkbench.gui.station_worker import StationController


class FakeStation:
    def __init__(self, sdk, config):
        self.connected = set()
        self.calls = []
        self.owner = threading.get_ident()
        self.fail_meter = False

    def connect(self, name):
        assert threading.get_ident() == self.owner
        self.calls.append(("connect", name))
        self.connected.add(name)

    def disconnect(self, name):
        assert threading.get_ident() == self.owner
        self.calls.append(("disconnect", name))
        self.connected.remove(name)

    def is_connected(self, name):
        return name in self.connected

    def read(self, name, channel=None):
        assert threading.get_ident() == self.owner
        assert name in self.connected
        self.calls.append(("read", name))
        if name == "meter" and self.fail_meter:
            raise TimeoutError("meter timeout")
        return {"value": 0.7, "mode": "diode", "unit": "V"} if name == "meter" else {"voltage_mv": 47.0}

    def set_dmm_mode(self, name, mode):
        assert threading.get_ident() == self.owner
        self.calls.append(("set_dmm_mode", name, mode))

    def close(self):
        for name in tuple(self.connected):
            self.disconnect(name)


def wait_for(condition):
    deadline = monotonic() + 4
    while monotonic() < deadline:
        if condition():
            return
        QtTest.QTest.qWait(10)
    assert condition()


@pytest.fixture
def controller():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    config = StationConfig("virtual", Path("unused"), {
        "meter": DeviceConfig("dmm6500", {}, dmm_mode="diode"),
        "cooler": DeviceConfig("cooler-modbus", {}),
    }, poll_interval_ms=20, stale_ms=100)
    instances, updates, done, errors, stopped = [], [], [], [], []

    def create(sdk, config):
        instances.append(FakeStation(sdk, config))
        return instances[-1]

    worker = StationController(config, sdk_loader=lambda path: None, station_factory=create)
    worker.updated.connect(lambda state, samples: updates.append((state, samples)))
    worker.completed.connect(lambda name, result: done.append((name, result)))
    worker.failed.connect(lambda name, message: errors.append((name, message)))
    worker.stopped.connect(lambda: stopped.append(True))
    try:
        yield worker, instances, updates, done, errors, stopped
    finally:
        worker.close()
        wait_for(lambda: stopped)
        app.processEvents()


def test_independent_connect_poll_record_stop_and_close(controller, tmp_path):
    worker, instances, updates, done, errors, stopped = controller
    path = tmp_path / "telemetry.csv"
    assert not instances
    worker.submit("connect", "meter")
    worker.submit("start_recording", path)
    worker.submit("start_polling")
    wait_for(lambda: updates and updates[-1][1][0].status == "fresh")
    assert updates[-1][0].connected == {"meter"}
    assert instances[0].owner != threading.get_ident()
    assert not any(call == ("read", "cooler") for call in instances[0].calls)
    worker.submit("stop_polling")
    worker.submit("stop_recording")
    wait_for(lambda: any(name == "stop_recording" for name, _ in done))
    assert updates[-1][0].connected == {"meter"}
    with path.open(encoding="utf-8-sig", newline="") as input_file:
        rows = list(csv.DictReader(input_file))
    assert any(row["device_id"] == "meter" and row["value"] == "0.7" for row in rows)
    assert not errors
    worker.close()
    wait_for(lambda: stopped)
    assert instances[0].calls[-1] == ("disconnect", "meter")


def test_failed_dmm_does_not_block_other_device_polling(controller):
    worker, instances, updates, _, errors, _ = controller
    worker.submit("connect", "meter")
    worker.submit("connect", "cooler")
    wait_for(lambda: updates and updates[-1][0].connected == {"meter", "cooler"})
    instances[0].fail_meter = True
    worker.submit("start_polling")
    wait_for(lambda: updates[-1][1][0].status == "error" and updates[-1][1][1].status == "fresh")
    meter, cooler = updates[-1][1]
    assert "meter timeout" in meter.error
    assert not meter.values
    assert cooler.values["voltage_mv"] == 47
    assert not errors


def test_other_reading_expires_on_screen_while_dmm_io_is_blocked(controller, monkeypatch):
    worker, instances, updates, done, _, _ = controller
    worker.submit("connect", "meter")
    worker.submit("connect", "cooler")
    worker.submit("read", "cooler")
    wait_for(lambda: any(name == "read" for name, _ in done))
    assert updates[-1][1][1].status == "fresh"
    station = instances[0]
    read = station.read
    entered, release = threading.Event(), threading.Event()

    def read_slowly(name, channel=None):
        if name == "meter":
            entered.set()
            if not release.wait(3):
                raise TimeoutError("blocked test read")
        return read(name, channel)

    monkeypatch.setattr(station, "read", read_slowly)
    try:
        worker.submit("start_polling")
        wait_for(entered.is_set)
        QtTest.QTest.qWait(180)
        sample = updates[-1][1][1]
        assert sample.status == "stale"
        assert sample.age_s > 0.1
        assert sample.sequence == 1
        assert not sample.values
        assert station.calls.count(("read", "cooler")) == 1
    finally:
        release.set()


def test_stopped_waits_until_worker_thread_can_be_joined(controller):
    worker, _, _, _, _, stopped = controller
    cleaning_up, release = threading.Event(), threading.Event()

    def finish_cleanup():
        cleaning_up.set()
        release.wait(3)

    worker._thread.finished.connect(finish_cleanup, QtCore.Qt.ConnectionType.DirectConnection)
    worker.close()
    try:
        wait_for(cleaning_up.is_set)
        QtTest.QTest.qWait(60)
        assert not stopped
    finally:
        release.set()
    wait_for(lambda: stopped)
    assert worker._thread.wait(0)


def test_no_configured_roles_means_no_output_write(controller):
    worker, instances, _, _, errors, _ = controller
    worker.submit("set_power_output", "meter", 1, True)
    wait_for(lambda: errors)
    assert errors[0][0] == "set_power_output"
    assert not instances


class DetectorFake:
    """Implements the delivered Detector contract, including a fresh gate per frame."""
    def __init__(self, sdk, connection, profile, *, power_ready):
        self.owner = threading.get_ident()
        self.state = "closed"
        self.is_open = False
        self.ack_history = ()
        self.gate = power_ready
        self.calls = []
        self.release = None
        self.entered = threading.Event()
        self.retain_on_close = False
        self.fail_write = False

    def check(self):
        assert threading.get_ident() == self.owner

    def open(self):
        self.check()
        self.calls.append("open")
        self.is_open, self.state, self.ack_history = True, "open", ()

    def close(self):
        self.check()
        self.calls.append("close")
        if self.retain_on_close:
            self.state = "uncertain"
            raise RuntimeError("retained detector handle")
        self.is_open, self.state = False, "closed"

    def write(self, operation, frames=1):
        self.check()
        if self.state not in ("open", "ready"):
            raise RuntimeError("detector not ready")
        try:
            result = []
            for _ in range(frames):
                assert self.gate() is True
                self.entered.set()
                if self.release is not None:
                    assert self.release.wait(3)
                if self.fail_write:
                    raise TimeoutError("ACK lost")
                self.calls.append(operation)
                ack = ("protocol_ack", operation, len(self.ack_history) + 1)
                self.ack_history += (ack,)
                result.append(ack)
            return tuple(result)
        except Exception:
            self.state = "uncertain"
            raise

    def initialize(self, steps, settings):
        assert steps == ("phase", "timing")
        result = self.write("initialize", 3)
        self.state = "ready"
        return result

    def set_tint(self, value, *, frame_hz, empty_us):
        assert self.state == "ready"
        return self.write("tint", 2)

    def set_gpol(self, value):
        assert self.state == "ready"
        return self.write("gpol")

    def set_phase(self, value):
        assert self.state == "ready"
        return self.write("phase")


class PowerStationFake(FakeStation):
    def __init__(self, sdk, config):
        super().__init__(sdk, config)
        self.reading = {channel: dict(output_enabled=True, setpoint_v=12.0, current_limit_a=2.0,
                                      measured_v=12.0, measured_a=0.1) for channel in (1, 2)}
        self.clock = None
        self.slow_channel = None

    def read(self, name, channel=None):
        assert threading.get_ident() == self.owner
        assert name in self.connected
        self.calls.append(("read", name, channel))
        if channel == self.slow_channel:
            self.clock[0] += 1
        value = self.reading[channel]
        if isinstance(value, Exception):
            raise value
        return dict(value)

    def set_power_output(self, name, channel, enabled):
        self.calls.append(("output", name, channel, enabled))
        self.reading[channel]["output_enabled"] = enabled
        if not enabled:
            self.reading[channel]["measured_a"] = 0.0
        return dict(self.reading[channel])


@pytest.fixture
def detector_controller(monkeypatch):
    from irworkbench.config import DetectorConfig, PowerChannel, PowerConfig
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    now = [100.0]
    monkeypatch.setattr("irworkbench.gui.station_worker.monotonic", lambda: now[0])
    role = PowerChannel("supply", 1, 12, 2, .15, .1, 1.9, .01)
    power = PowerConfig(role, replace(role, channel=2), 0, 200, 10, .3, 1, .3, 1, .02)
    config = StationConfig("virtual", Path("unused"), {
        "supply": DeviceConfig("it6332a", {}, channels=(1, 2))},
        poll_interval_ms=10000, stale_ms=200, power=power,
        detector=DetectorConfig({}, Path("profile"), Path("features"), ("phase", "timing"),
                                MappingProxyType(dict(phase_ns=70, integration_us=5000, frame_hz=50, empty_us=15000)),
                                boot_wait_ms=0))
    stations, detectors, done, errors, updates, stopped = [], [], [], [], [], []
    def station_factory(sdk, config):
        stations.append(PowerStationFake(sdk, config))
        stations[-1].clock = now
        return stations[-1]
    def detector_factory(*args, **kwargs):
        detectors.append(DetectorFake(*args, **kwargs))
        return detectors[-1]
    worker = StationController(config, sdk_loader=lambda path: None, station_factory=station_factory,
                               detector_factory=detector_factory, profile_loader=lambda *args: object())
    worker.updated.connect(lambda state, samples: updates.append((state, samples)))
    worker.completed.connect(lambda name, value: done.append((name, value)))
    worker.failed.connect(lambda name, value: errors.append((name, value)))
    worker.stopped.connect(lambda: stopped.append(True))
    try:
        yield SimpleNamespace(worker=worker, config=config, stations=stations, detectors=detectors,
                              done=done, errors=errors, updates=updates, now=now)
    finally:
        if detectors:
            detectors[0].retain_on_close = False
            if detectors[0].release is not None:
                detectors[0].release.set()
        worker.set_capture_active(False)
        worker.close()
        wait_for(lambda: stopped)
        app.processEvents()


def submit_and_wait(rig, command, *args, success=True):
    previous = len(rig.done) + len(rig.errors)
    accepted = rig.worker.submit(command, *args)
    if accepted:
        wait_for(lambda: len(rig.done) + len(rig.errors) > previous)
    if success:
        assert accepted
        assert rig.done[-1][0] == command, rig.errors
    else:
        assert rig.errors[-1][0] == command
    return accepted


def detector_ready(rig):
    submit_and_wait(rig, "connect", "supply")
    submit_and_wait(rig, "detector_open")
    submit_and_wait(rig, "detector_initialize")


def test_manual_detector_owner_ack_settings_and_recording_path(detector_controller, tmp_path):
    rig = detector_controller
    assert not rig.stations and not rig.detectors
    detector_ready(rig)
    detector = rig.detectors[0]
    assert detector.owner == rig.stations[0].owner != threading.get_ident()
    state = rig.updates[-1][0]
    assert state.detector_state == "ready" and state.detector_power_ready
    assert state.detector_acks == detector.ack_history
    assert state.detector_settings == rig.config.detector.settings
    with pytest.raises(TypeError):
        state.detector_settings["phase_ns"] = 1
    station = rig.stations[0]
    # open fresh pair + three initialization frames, each with two NEW reads.
    assert len([call for call in station.calls if call[0] == "read"]) == 8
    submit_and_wait(rig, "detector_set_tint", 6000, 50, 14000)
    assert rig.updates[-1][0].detector_settings["integration_us"] == 6000
    assert len([call for call in station.calls if call[0] == "read"]) == 12
    submit_and_wait(rig, "detector_set_gpol", 2.5)
    assert rig.updates[-1][0].detector_settings["gpol_v"] == 2.5
    submit_and_wait(rig, "detector_set_phase", 71)
    assert rig.updates[-1][0].detector_settings["phase_ns"] == 71
    submit_and_wait(rig, "start_recording", tmp_path / "telemetry.csv")
    assert rig.updates[-1][0].recording_path == str((tmp_path / "telemetry.csv").resolve())
    submit_and_wait(rig, "detector_close")
    assert rig.updates[-1][0].detector_state == "closed"
    assert not rig.updates[-1][0].detector_settings
    assert not [call for call in station.calls if call[0] == "output"]


def test_missing_boot_or_disconnected_supply_never_opens(detector_controller):
    rig = detector_controller
    submit_and_wait(rig, "detector_open", success=False)
    assert not rig.detectors
    submit_and_wait(rig, "connect", "supply")
    rig.worker._worker._config = replace(rig.config, detector=replace(rig.config.detector, boot_wait_ms=None))
    submit_and_wait(rig, "detector_open", success=False)
    assert "boot_wait_ms" in rig.errors[-1][1]
    assert not rig.detectors


def test_boot_requires_continuous_new_observation_and_expiry_revokes(detector_controller):
    rig = detector_controller
    rig.worker._worker._config = replace(rig.config, detector=replace(rig.config.detector, boot_wait_ms=300))
    submit_and_wait(rig, "connect", "supply")
    submit_and_wait(rig, "detector_open")
    assert not rig.updates[-1][0].detector_power_ready
    rig.now[0] += .15
    submit_and_wait(rig, "read", "supply", 1)
    submit_and_wait(rig, "read", "supply", 2)
    rig.now[0] += .151
    submit_and_wait(rig, "read", "supply", 1)
    submit_and_wait(rig, "read", "supply", 2)
    assert rig.updates[-1][0].detector_power_ready
    submit_and_wait(rig, "detector_initialize")
    rig.now[0] += .201
    rig.worker._publish_latest()
    assert not rig.updates[-1][0].detector_power_ready
    assert not rig.updates[-1][0].detector_settings
    assert rig.updates[-1][0].detector_state == "uncertain"
    submit_and_wait(rig, "detector_set_phase", 72, success=False)
    assert "phase" not in rig.detectors[0].calls
    submit_and_wait(rig, "detector_close")
    submit_and_wait(rig, "detector_open")
    assert not rig.updates[-1][0].detector_acks
    assert not rig.updates[-1][0].detector_power_ready


@pytest.mark.parametrize("bad", [dict(output_enabled=False), dict(measured_v=3), dict(measured_a=5),
                                  dict(setpoint_v=9), dict(current_limit_a=4), dict(measured_a=math.nan)])
def test_new_bad_role_read_never_writes_and_requires_reinitialize(detector_controller, bad):
    rig = detector_controller
    detector_ready(rig)
    rig.stations[0].reading[2].update(bad)
    before = list(rig.detectors[0].calls)
    submit_and_wait(rig, "detector_set_phase", 72, success=False)
    assert rig.detectors[0].calls == before
    state = rig.updates[-1][0]
    assert state.detector_state == "uncertain"
    assert not state.detector_settings and not state.detector_power_ready


def test_pair_must_still_be_fresh_after_slow_second_read(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    rig.stations[0].slow_channel = 2
    before = list(rig.detectors[0].calls)
    submit_and_wait(rig, "detector_set_phase", 72, success=False)
    assert rig.detectors[0].calls == before
    assert not rig.updates[-1][0].detector_power_ready


@pytest.mark.parametrize("channel,enabled", [(2, True), (3, True), (1, "yes")])
def test_rejected_power_request_preserves_ready_and_settings(detector_controller, channel, enabled):
    rig = detector_controller
    detector_ready(rig)
    before = rig.updates[-1][0]
    submit_and_wait(rig, "set_power_output", "supply", channel, enabled, success=False)
    after = rig.updates[-1][0]
    assert after.detector_state == "ready"
    assert after.detector_power_ready
    assert after.detector_settings == before.detector_settings
    assert rig.worker.power_evidence.peek()["initialized"]
    assert not [call for call in rig.stations[0].calls if call[0] == "output"]


def test_healthy_repeated_detector_on_preserves_initialized_state(detector_controller, monkeypatch):
    rig = detector_controller
    detector_ready(rig)
    before = rig.updates[-1][0]
    station = rig.stations[0]
    evidence = rig.worker.power_evidence
    previous_seq = evidence.peek()["channels"]["detector"]["observation"]["sequence"]
    detector_read_at = rig.now[0]
    read = station.read

    def read_with_delay(name, channel):
        if channel == 2:
            rig.now[0] += .05
        return read(name, channel)

    monkeypatch.setattr(station, "read", read_with_delay)
    call_count = len(station.calls)
    submit_and_wait(rig, "set_power_output", "supply", 1, True)
    assert {call[2] for call in station.calls[call_count:] if call[0] == "read"} == {1, 2}
    after = rig.updates[-1][0]
    assert after.detector_state == "ready" and after.detector_power_ready
    assert after.detector_settings == before.detector_settings
    assert rig.worker.power_evidence.peek()["initialized"]
    assert not [call for call in rig.stations[0].calls if call[0] == "output"]
    detector_sample = evidence.peek()["channels"]["detector"]["observation"]
    assert detector_sample["sequence"] == previous_seq + 1
    assert detector_sample["observed_at"] == detector_read_at


@pytest.mark.parametrize("channel", [1, 2])
@pytest.mark.parametrize("bad", [dict(measured_v=3.0), dict(measured_a=math.nan),
                                 TimeoutError("guard read failed")],
                         ids=["unhealthy", "nonfinite", "failed"])
def test_power_guard_read_invalidates_initialized_state(detector_controller, channel, bad):
    rig = detector_controller
    detector_ready(rig)
    if isinstance(bad, Exception):
        rig.stations[0].reading[channel] = bad
    else:
        rig.stations[0].reading[channel].update(bad)
    submit_and_wait(rig, "set_power_output", "supply", 1, True, success=False)
    after = rig.updates[-1][0]
    assert after.detector_state == "uncertain"
    assert not after.detector_power_ready and not after.detector_settings
    assert not rig.worker.power_evidence.peek()["initialized"]
    assert not [call for call in rig.stations[0].calls if call[0] == "output"]


@pytest.mark.parametrize("write_fails", [False, True], ids=["confirmed", "unknown"])
def test_actual_power_write_invalidates_before_driver_call(detector_controller, monkeypatch, write_fails):
    rig = detector_controller
    detector_ready(rig)
    submit_and_wait(rig, "detector_close")
    worker, station = rig.worker._worker, rig.stations[0]
    # Retain healthy supply observations, including the detector pair, before the write.
    submit_and_wait(rig, "read", "supply", 1)
    submit_and_wait(rig, "read", "supply", 2)
    assert worker._power_observations
    original = station.set_power_output
    entered = []

    def write(*args):
        assert not worker._power_observations
        assert not worker._detector_settings
        assert not worker.power_evidence.peek()["initialized"]
        entered.append(args)
        result = original(*args)
        if write_fails:
            raise TimeoutError("output changed but reply lost")
        return result

    monkeypatch.setattr(station, "set_power_output", write)
    submit_and_wait(rig, "set_power_output", "supply", 1, False, success=not write_fails)
    assert entered == [("supply", 1, False)]
    assert not rig.updates[-1][0].detector_power_ready
    assert not rig.worker.power_evidence.peek()["initialized"]
    if write_fails:
        assert not worker._power_observations
        assert "reply lost" in rig.errors[-1][1]


def test_supply_output_requires_both_configured_devices_connected(detector_controller):
    rig = detector_controller
    submit_and_wait(rig, "connect", "supply")
    worker = rig.worker._worker
    other = DeviceConfig("udp6730", {}, channels=(1,))
    worker._config = replace(rig.config,
        devices={**rig.config.devices, "cooler": other},
        power=replace(rig.config.power, cooler=replace(rig.config.power.cooler, device_id="cooler", channel=1)))
    before = list(rig.stations[0].calls)
    submit_and_wait(rig, "set_power_output", "supply", 1, True, success=False)
    assert "两路" in rig.errors[-1][1] and "cooler" in rig.errors[-1][1]
    assert rig.stations[0].calls == before


def test_cooler_status_is_published_to_station_state(detector_controller):
    rig = detector_controller
    submit_and_wait(rig, "connect", "supply")
    status = rig.updates[-1][0].cooler_status
    assert isinstance(status, str)
    assert "未接纳" in status and "制冷机上电／接管" in status
    assert "启动 0/1" in status and "稳定 0/1" in status
    assert "0.3 A" in status and "0.02 A" in status
    assert "phase" not in status and "{" not in status


def test_real_cooler_phases_are_formatted_and_expire_without_new_reads(detector_controller):
    rig = detector_controller
    submit_and_wait(rig, "connect", "supply")
    worker, station = rig.worker._worker, rig.stations[0]
    # Observe actual domain transitions with the same controlled clock as the worker.
    from irworkbench.power import PowerInterlock
    worker._power = PowerInterlock(station,
        replace(rig.config.power, startup_samples=2, stable_samples=2),
        monotonic=lambda: rig.now[0], read=worker._sample, before_write=worker._invalidate_detector_power)
    station.reading[1].update(output_enabled=False, measured_v=0.0, measured_a=0.0)
    station.reading[2]["measured_a"] = .5
    submit_and_wait(rig, "set_power_output", "supply", 2, True)
    assert "启动验证中" in rig.updates[-1][0].cooler_status
    assert "启动 1/2" in rig.updates[-1][0].cooler_status
    rig.now[0] += .02
    submit_and_wait(rig, "read", "supply", 2)
    assert "稳定采样中" in rig.updates[-1][0].cooler_status
    assert "启动 2/2" in rig.updates[-1][0].cooler_status
    station.reading[2]["measured_a"] = .2
    for count in (1, 2):
        rig.now[0] += .02
        submit_and_wait(rig, "read", "supply", 2)
        assert f"稳定 {count}/2" in rig.updates[-1][0].cooler_status
    assert "电流已稳定" in rig.updates[-1][0].cooler_status
    before = list(station.calls)
    rig.now[0] += .201
    submit_and_wait(rig, "stop_polling")  # Publish current status without taking a new sample.
    stale = rig.updates[-1][0].cooler_status
    assert "过期" in stale and "重新读取" in stale
    assert "电流已稳定" not in stale and "稳定 0/2" in stale
    assert "200 ms" in stale and "0.201 s" in stale
    assert station.calls == before
    station.reading[2].update(output_enabled=False, measured_v=0.0, measured_a=0.0)
    submit_and_wait(rig, "read", "supply", 2)
    assert "已关闭" in rig.updates[-1][0].cooler_status


def test_com_handle_blocks_off_disconnect_and_retained_close(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    station = rig.stations[0]
    for channel in (1, 2):
        submit_and_wait(rig, "set_power_output", "supply", channel, False, success=False)
    submit_and_wait(rig, "disconnect", "supply", success=False)
    assert not [call for call in station.calls if call[0] in ("output", "disconnect")]
    rig.detectors[0].retain_on_close = True
    submit_and_wait(rig, "detector_close", success=False)
    submit_and_wait(rig, "set_power_output", "supply", 1, False, success=False)
    rig.detectors[0].retain_on_close = False
    submit_and_wait(rig, "detector_close")
    submit_and_wait(rig, "set_power_output", "supply", 1, False)
    assert station.calls[-1] == ("output", "supply", 1, False)


def test_capture_guard_and_sync_backpressure_while_detector_write_blocks(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    detector = rig.detectors[0]
    detector.entered.clear()
    detector.release = threading.Event()
    assert rig.worker.submit("detector_set_phase", 71)
    try:
        wait_for(detector.entered.is_set)
        assert not rig.worker.set_capture_active(True)
        assert not rig.worker.submit("detector_set_gpol", 2.5)
        assert not rig.worker.submit("set_power_output", "supply", 1, False)
        assert not rig.worker.submit("disconnect", "supply")
    finally:
        detector.release.set()
    wait_for(lambda: any(name == "detector_set_phase" for name, _ in rig.done))
    assert rig.worker.set_capture_active(True)
    for operation, args in [("detector_open", ()), ("detector_initialize", ()), ("detector_close", ()),
                            ("detector_set_phase", (72,)), ("set_power_output", ("supply", 1, False)),
                            ("disconnect", ("supply",)), ("close", ())]:
        assert not rig.worker.submit(operation, *args)
    assert rig.worker.set_capture_active(False)
    submit_and_wait(rig, "detector_set_phase", 72)


def test_guard_rechecks_bypassed_queue_and_cleanup_order(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    before = list(rig.detectors[0].calls)
    assert rig.worker.set_capture_active(True)
    rig.worker._request.emit("detector_set_phase", (72,))
    wait_for(lambda: rig.errors)
    assert rig.detectors[0].calls == before
    assert rig.worker.set_capture_active(False)
    detector = rig.detectors[0]
    detector.retain_on_close = True
    submit_and_wait(rig, "close", success=False)
    assert not [call for call in rig.stations[0].calls if call[0] == "disconnect"]
    detector.retain_on_close = False
    submit_and_wait(rig, "detector_close")


def test_preview_session_allows_detector_writes_but_batch_unlock_keeps_session(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    assert rig.worker.lock_for_capture(protect_power=True)
    submit_and_wait(rig, "detector_set_phase", 72)
    assert not rig.worker.submit("disconnect", "supply")
    assert not rig.worker.submit("set_power_output", "supply", 1, True)
    assert rig.worker.set_capture_active(True)
    assert not rig.worker.submit("detector_set_phase", 73)
    assert not rig.worker.unlock_power_after_capture()
    assert rig.worker.set_capture_active(False)
    submit_and_wait(rig, "detector_set_phase", 73)
    assert not rig.worker.submit("disconnect", "supply")
    assert not rig.worker.submit("stop_polling")
    assert not rig.worker.submit("stop_recording")
    assert rig.worker.unlock_power_after_capture()
    submit_and_wait(rig, "detector_close")
    submit_and_wait(rig, "disconnect", "supply")


def test_ack_loss_retains_diagnostic_acks_but_never_commits_requested_settings(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    detector = rig.detectors[0]
    before = detector.ack_history
    detector.fail_write = True
    submit_and_wait(rig, "detector_set_phase", 100, success=False)
    state = rig.updates[-1][0]
    assert state.detector_state == "uncertain"
    assert not state.detector_settings
    assert state.detector_acks == before
    detector.fail_write = False
    submit_and_wait(rig, "detector_close")
    submit_and_wait(rig, "detector_open")
    assert not rig.updates[-1][0].detector_acks
    submit_and_wait(rig, "detector_set_phase", 100, success=False)
    submit_and_wait(rig, "detector_initialize")
    assert rig.updates[-1][0].detector_settings["phase_ns"] == 70


def test_read_failure_revokes_power_readiness_before_next_detector_command(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    rig.stations[0].reading[1] = TimeoutError("lost supply evidence")
    submit_and_wait(rig, "read", "supply", 1, success=False)
    assert not rig.updates[-1][0].detector_power_ready
    assert rig.updates[-1][0].detector_state == "uncertain"
    assert not rig.updates[-1][0].detector_settings
    rig.stations[0].reading[1] = dict(rig.stations[0].reading[2])
    submit_and_wait(rig, "read", "supply", 1)
    submit_and_wait(rig, "read", "supply", 2)
    submit_and_wait(rig, "detector_initialize", success=False)
    submit_and_wait(rig, "detector_close")
    submit_and_wait(rig, "detector_open")
    submit_and_wait(rig, "detector_initialize")
    assert rig.updates[-1][0].detector_state == "ready"


def test_second_tint_frame_gate_failure_does_not_commit_tint_or_retry(detector_controller, monkeypatch):
    rig = detector_controller
    detector_ready(rig)
    station, detector = rig.stations[0], rig.detectors[0]
    read = station.read
    count = 0
    def loss_on_second_frame(name, channel):
        nonlocal count
        count += 1
        if count == 3:
            raise TimeoutError("supply lost before second timing frame")
        return read(name, channel)
    monkeypatch.setattr(station, "read", loss_on_second_frame)
    before = len(detector.ack_history)
    submit_and_wait(rig, "detector_set_tint", 6000, 50, 14000, success=False)
    assert len(detector.ack_history) == before + 1
    assert detector.calls.count("tint") == 1
    assert rig.updates[-1][0].detector_state == "uncertain"
    assert not rig.updates[-1][0].detector_settings
    assert not [call for call in station.calls if call[0] == "output"]


def test_queued_detector_reservation_blocks_capture_before_io_starts(detector_controller, monkeypatch):
    rig = detector_controller
    detector_ready(rig)
    station = rig.stations[0]
    read = station.read
    entered, release = threading.Event(), threading.Event()
    def blocked_read(name, channel):
        entered.set()
        assert release.wait(3)
        return read(name, channel)
    monkeypatch.setattr(station, "read", blocked_read)
    assert rig.worker.submit("read", "supply", 1)
    try:
        wait_for(entered.is_set)
        assert rig.worker.submit("detector_set_phase", 72)
        assert not rig.worker.set_capture_active(True)
        assert not rig.worker.lock_for_capture(protect_power=True)
        assert not rig.worker.submit("detector_set_gpol", 2.5)
    finally:
        release.set()
    wait_for(lambda: any(name == "detector_set_phase" for name, _ in rig.done))
    assert rig.worker.lock_for_capture(protect_power=True)
    assert rig.worker.unlock_power_after_capture()


def test_synchronous_initialize_records_observed_power_without_timer_or_extra_reads(detector_controller, tmp_path, monkeypatch):
    """Inspect flushed CSV from inside initialize: the worker event loop cannot run."""
    from irworkbench.telemetry import Telemetry
    rig = detector_controller
    submit_and_wait(rig, "connect", "supply")
    submit_and_wait(rig, "detector_open")
    worker = rig.worker._worker
    worker._config = replace(worker._config, poll_interval_ms=100)
    worker._sources.append(("meter", None))
    worker._telemetry = Telemetry(worker._sources, 200, monotonic=lambda: rig.now[0])
    worker._telemetry.success("meter", None, {"value": .7, "unit": "V"})
    path = tmp_path / "blocked-initialize.csv"
    submit_and_wait(rig, "start_recording", path)
    station, detector = rig.stations[0], rig.detectors[0]
    before_reads = len(station.calls)
    observed = []
    def initialize(steps, settings):
        detector.check()
        for index in range(3):
            rig.now[0] += .11
            station.reading[1]["measured_a"] = .10 + index * .01
            assert detector.gate() is True
            with path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            power = [row for row in rows if row["device_id"] == "supply" and row["channel"] == "1"]
            assert len(power) == index + 2  # initial recording row + each due gate
            assert float(power[-1]["measured_a"]) == pytest.approx(.10 + index * .01)
            assert power[-1]["sequence"] == str(index + 1)
            meter = [row for row in rows if row["device_id"] == "meter"][-1]
            assert meter["sequence"] == "1"
            if index == 2:
                assert meter["status"] == "stale" and not meter["value"]
            observed.append(len(power))
        detector.state = "ready"
        return ()
    monkeypatch.setattr(detector, "initialize", initialize)
    worker_updates = []
    worker.updated.connect(lambda *args: worker_updates.append(True), QtCore.Qt.ConnectionType.DirectConnection)
    submit_and_wait(rig, "detector_initialize")
    assert observed == [2, 3, 4]
    assert len(station.calls) - before_reads == 6  # existing pair per frame, no new IO
    assert not [call for call in station.calls if call[0] == "output"]
    assert len(worker_updates) == 2  # busy + completion; GUI expiry may publish independently


def test_gate_recording_is_throttled_but_read_failure_forces_failure_snapshot(detector_controller, tmp_path, monkeypatch):
    rig = detector_controller
    detector_ready(rig)
    worker = rig.worker._worker
    worker._config = replace(worker._config, poll_interval_ms=100)
    path = tmp_path / "failed-gate.csv"
    submit_and_wait(rig, "start_recording", path)
    detector = rig.detectors[0]
    def initialize(steps, settings):
        for _ in range(3):
            assert detector.gate() is True
        with path.open(encoding="utf-8", newline="") as stream:
            assert len(list(csv.DictReader(stream))) == 2  # same clock: not due
        rig.stations[0].reading[2] = TimeoutError("gate supply timeout")
        try:
            detector.gate()
        except TimeoutError:
            with path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            assert len(rows) == 4  # force a failure snapshot despite throttle
            failed = next(row for row in rows[-2:] if row["channel"] == "2")
            assert failed["status"] == "error" and "gate supply timeout" in failed["error"]
            assert not failed["measured_a"]
            detector.state = "uncertain"
            raise
    monkeypatch.setattr(detector, "initialize", initialize)
    submit_and_wait(rig, "detector_initialize", success=False)
    assert "gate supply timeout" in rig.errors[-1][1]
    assert not rig.updates[-1][0].detector_power_ready


@pytest.mark.parametrize("read_fails", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
def test_gate_csv_failure_uses_recording_channel_and_does_not_replace_power_decision(detector_controller, monkeypatch, read_fails, close_fails):
    rig = detector_controller
    detector_ready(rig)
    worker = rig.worker._worker
    writes, closes = [], []
    class BrokenRecorder:
        def write(self, samples):
            writes.append(samples)
            raise OSError("disk full")
        def close(self):
            closes.append(True)
            if close_fails:
                raise OSError("close failure")
    worker._recorder = BrokenRecorder()
    worker._recording_path = "broken.csv"
    worker._last_recorded_at = rig.now[0] - 11
    if read_fails:
        rig.stations[0].reading[1] = TimeoutError("power read failure")
    previous = len(rig.done)
    assert rig.worker.submit("detector_set_phase", 72)
    wait_for(lambda: any(name == "detector_set_phase" for name, _ in rig.errors) or len(rig.done) > previous)
    assert len(writes) == len(closes) == 1
    recording_errors = [message for name, message in rig.errors if name == "recording"]
    assert len(recording_errors) == 1 and "disk full" in recording_errors[0]
    assert ("close failure" in recording_errors[0]) is close_fails
    assert not rig.updates[-1][0].recording and rig.updates[-1][0].recording_path is None
    if read_fails:
        assert "power read failure" in rig.errors[-1][1]
        assert not rig.updates[-1][0].detector_power_ready
        assert "phase" not in rig.detectors[0].calls
    else:
        assert rig.done[-1][0] == "detector_set_phase"
        assert rig.updates[-1][0].detector_power_ready
        assert rig.detectors[0].calls[-1] == "phase"
    assert not [call for call in rig.stations[0].calls if call[0] == "output"]


def test_unhealthy_successful_read_is_saved_immediately_as_observed_values(detector_controller, tmp_path):
    rig = detector_controller
    detector_ready(rig)
    path = tmp_path / "unhealthy.csv"
    submit_and_wait(rig, "start_recording", path)
    rig.stations[0].reading[2]["measured_a"] = 5.0
    submit_and_wait(rig, "detector_set_phase", 72, success=False)
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 4  # immediate evidence even without advancing the cadence
    bad = next(row for row in rows[-2:] if row["channel"] == "2")
    assert bad["status"] == "fresh"  # SDK read succeeded; power gate rejects the observed 5 A.
    assert float(bad["measured_a"]) == 5.0
    assert not rig.updates[-1][0].detector_power_ready
    assert rig.updates[-1][0].detector_state == "uncertain"


def test_slow_gate_records_after_observation_without_inventing_intermediate_samples(detector_controller, tmp_path, monkeypatch):
    from irworkbench.telemetry import Telemetry
    rig = detector_controller
    detector_ready(rig)
    worker = rig.worker._worker
    worker._config = replace(worker._config, poll_interval_ms=100)
    worker._telemetry = Telemetry(worker._sources, 200, monotonic=lambda: rig.now[0])
    path = tmp_path / "slow-pair.csv"
    submit_and_wait(rig, "start_recording", path)
    station = rig.stations[0]
    read = station.read
    def slow_pair(name, channel):
        if channel == 2:
            rig.now[0] += .15  # exceeds CSV cadence, stays within existing gate freshness window
        return read(name, channel)
    monkeypatch.setattr(station, "read", slow_pair)
    submit_and_wait(rig, "detector_set_phase", 72)
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 4
    first, second = rows[-2:]
    assert float(first["age_s"]) == pytest.approx(.15)
    assert float(second["age_s"]) == 0
    assert first["sequence"] == second["sequence"] == "1"
    assert rig.updates[-1][0].detector_power_ready


def test_shared_measurement_evidence_uses_owner_reads_and_requires_reinitialize(detector_controller):
    rig = detector_controller
    detector_ready(rig)
    evidence = rig.worker.power_evidence
    assert evidence is rig.worker._worker.power_evidence
    before = len(rig.stations[0].calls)
    snapshot = evidence.peek()
    assert snapshot['initialized'] and snapshot['reason'] is None
    for role in ('detector', 'cooler'):
        sample = snapshot['channels'][role]['observation']
        assert sample['values']['measured_v'] == 12.
        assert sample['values']['measured_a'] == .1
        assert sample['valid_until'] == pytest.approx(rig.now[0] + .2)
    evidence.peek()
    assert len(rig.stations[0].calls) == before
    token = evidence.begin()
    try:
        rig.stations[0].reading[2]['measured_a'] = 5.
        submit_and_wait(rig, 'read', 'supply', 2)
        fault = token.report()['fault']
        assert fault['channels']['cooler']['observation']['values']['measured_a'] == 5.
        assert fault['reason']
        rig.stations[0].reading[2]['measured_a'] = .1
        submit_and_wait(rig, 'read', 'supply', 2)
        assert token.report()['fault'] == fault
        assert not evidence.peek()['initialized']
        submit_and_wait(rig, 'detector_close')
        submit_and_wait(rig, 'detector_open')
        submit_and_wait(rig, 'detector_initialize')
        assert evidence.peek()['reason'] is None
        assert token.report()['fault'] == fault
    finally:
        token.close()
