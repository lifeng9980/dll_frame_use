"""Hardware-free tests for the zero-Qt hardware driver module.

Every SDK/FX3/VISA dependency is replaced by an in-memory double: these tests never
open a device, a serial port, a DirectShow source or a VISA session.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import types

import numpy as np
import pytest
from pyvisa.errors import VisaIOError

from ir_test_runner import hardware_drivers as hd
from ir_test_runner.hardware_drivers import (
    DetectorDriver,
    Fx3LiveCapture,
    HardwareDriverError,
    HardwareReadbackError,
    PowerDriver,
    VisaDmmDriver,
    resolve_station_relative,
)

DP100_CFG = {
    "driver": "dp100",
    "connection": {
        "driver_path": "drivers/ir_dp100_bridge.dll",
        "driver_id": "dp100",
        "driver_config": {
            "dll_path": "drivers/ATK-DP100DLL(x64).dll",
            "serial": "1427A905",
            "timeout_ms": 1500,
        },
    },
}
UDP6730_CFG = {
    "driver": "udp6730",
    "connection": {"port": "COM6", "baud_rate": 9600, "timeout_ms": 1500},
}
IT6332A_CFG = {
    "kind": "it6332a",
    "connection": {"port": "COM3", "baud_rate": 9600, "timeout_ms": 1500},
}
DETECTOR_CFG = {
    "connection": {"port": "COM5", "baud_rate": 115200, "timeout_ms": 1200},
    "profile": "detector-profile.jsonc",
    "features": "detector-features.jsonc",
    "steps": ["voltage", "clock", "config", "timing", "sample", "phase"],
    "settings": {
        "clock_mhz": 10,
        "sample": 3,
        "phase_ns": 70,
        "integration_us": 5000,
        "frame_hz": 50,
        "empty_us": 15000,
    },
    "boot_wait_ms": 4000,
    "serial_settle_ms": 1000,
}
CAPTURE_CFG = {
    "backend": "fx3",
    "name": "\\\\?\\usb#vid_04b4&pid_00f9&mi_00#7&2285fa1&0&0000#{65e8773d-8f56-11d0-a3b9-00a0c9223196}\\global",
    "valid_bits": 16,
}


class _FakeFunction:
    """Signature-recording stand-in for a ctypes function pointer."""

    def __init__(self, implementation) -> None:
        self.argtypes = None
        self.restype = None
        self.calls: list[tuple] = []
        self._implementation = implementation

    def __call__(self, *args):
        self.calls.append(args)
        return self._implementation(*args)


def _write_text(buffer, text: str) -> None:
    data = text.encode("utf-8")
    buffer[: len(data)] = data


class FakePowerAbi:
    """Frozen power ABI double with scripted statuses and mutable readback."""

    def __init__(self) -> None:
        self.reading = {
            "setpoint_v": 12.0,
            "current_limit_a": 2.0,
            "measured_v": 11.95,
            "measured_a": 0.35,
            "output_enabled": 1,
        }
        self.open_status = 0
        self.open_handle = 0x51
        self.read_status = 0
        self.set_channel_status = 0
        self.set_output_status = 0
        self.close_statuses = [0]
        self.opened: list[tuple[int, dict]] = []
        self.closed: list[int] = []
        self.read_channels: list[int] = []
        self.setpoint_calls: list[tuple] = []
        self.output_calls: list[tuple] = []
        self.IR_OpenDevice = _FakeFunction(self._open)
        self.IR_CloseDevice = _FakeFunction(self._close)
        self.IR_SetPowerChannel = _FakeFunction(self._set_channel)
        self.IR_SetPowerOutput = _FakeFunction(self._set_output)
        self.IR_ReadPower = _FakeFunction(self._read_power)

    @staticmethod
    def _status(err, status: int) -> int:
        if status:
            _write_text(err, f"fake sdk status {status}")
        return status

    def _open(self, kind, config, handle_ref, err, capacity):
        self.opened.append((kind, json.loads(config.decode("utf-8"))))
        if self.open_status:
            return self._status(err, self.open_status)
        handle_ref._obj.value = self.open_handle
        return 0

    def _close(self, handle, err, capacity):
        self.closed.append(handle)
        status = self.close_statuses.pop(0) if len(self.close_statuses) > 1 else self.close_statuses[0]
        return self._status(err, status)

    def _fill(self, reading_ref) -> None:
        for key, value in self.reading.items():
            setattr(reading_ref._obj, key, value)

    def _read_power(self, handle, channel, reading_ref, err, capacity):
        self.read_channels.append(channel)
        if self.read_status:
            return self._status(err, self.read_status)
        self._fill(reading_ref)
        return 0

    def _set_channel(self, handle, channel, voltage_v, current_a, reading_ref, err, capacity):
        self.setpoint_calls.append((channel, voltage_v, current_a))
        if self.set_channel_status:
            return self._status(err, self.set_channel_status)
        self.reading["setpoint_v"] = voltage_v
        self.reading["current_limit_a"] = current_a
        self._fill(reading_ref)
        return 0

    def _set_output(self, handle, channel, enabled, reading_ref, err, capacity):
        self.output_calls.append((channel, enabled))
        if self.set_output_status:
            return self._status(err, self.set_output_status)
        self.reading["output_enabled"] = enabled
        self._fill(reading_ref)
        return 0


# --------------------------------------------------------------------------- paths


def test_resolve_station_relative_joins_and_normalizes(tmp_path: Path) -> None:
    station = tmp_path / "dist" / "stage5" / "bench"
    station.mkdir(parents=True)
    assert resolve_station_relative(station, "drivers/bridge.dll") == (
        station / "drivers" / "bridge.dll").resolve()
    assert resolve_station_relative(station, "./sdk") == (station / "sdk").resolve()


def test_resolve_station_relative_keeps_absolute_paths(tmp_path: Path) -> None:
    target = tmp_path / "sdk" / "bin" / "IR_station.dll"
    assert resolve_station_relative(tmp_path, str(target)) == target.resolve()


def test_resolve_station_relative_rejects_escape_and_bad_input(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        resolve_station_relative(tmp_path, "../outside/driver.dll")
    with pytest.raises(ValueError):
        resolve_station_relative(tmp_path, " ")
    with pytest.raises(ValueError):
        resolve_station_relative(tmp_path, "bad\x00path")


# --------------------------------------------------------------------------- power


def test_power_read_dp100_passes_bridge_json_and_returns_readback() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    reading = driver.read(DP100_CFG)

    assert reading == {
        "output_enabled": True,
        "voltage_v": 11.95,
        "current_a": 0.35,
        "setpoint_v": 12.0,
        "current_limit_a": 2.0,
    }
    assert abi.opened == [(10, DP100_CFG["connection"])]
    assert abi.read_channels == [1]
    assert abi.closed == [abi.open_handle]
    assert abi.IR_OpenDevice.argtypes is not None
    assert abi.IR_ReadPower.restype is not None


def test_power_read_passes_udp6730_kind_and_it6332a_channels() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    driver.read(UDP6730_CFG)
    driver.read(IT6332A_CFG, channel=3)
    assert [kind for kind, _connection in abi.opened] == [9, 4]
    assert abi.read_channels == [1, 3]


def test_power_read_rejects_nonfinite_and_invalid_flag() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    abi.reading["measured_a"] = float("nan")
    with pytest.raises(HardwareReadbackError):
        driver.read(DP100_CFG)

    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    abi.reading["output_enabled"] = 2
    with pytest.raises(HardwareReadbackError):
        driver.read(DP100_CFG)


def test_power_set_output_dp100_only_toggles_the_switch() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    result = driver.set_output(DP100_CFG, enabled=True)

    assert abi.setpoint_calls == []
    assert abi.output_calls == [(1, 1)]
    assert result["output_enabled"] is True
    assert result["setpoint_v"] == 12.0
    assert abi.closed == [abi.open_handle]
    assert abi.IR_SetPowerChannel.calls == []


def test_power_set_output_dp100_ignores_caller_setpoints() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    result = driver.set_output(
        DP100_CFG, enabled=True, voltage_v=15.0, current_limit_a=3.0)

    # The bridge is output-only: the caller's setpoints are never written.
    assert abi.setpoint_calls == []
    assert abi.IR_SetPowerChannel.calls == []
    assert abi.output_calls == [(1, 1)]
    assert result["setpoint_v"] == 12.0
    assert result["current_limit_a"] == 2.0


def test_power_set_output_udp6730_disable_is_toggle_only() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    result = driver.set_output(UDP6730_CFG, enabled=False)

    assert abi.setpoint_calls == []
    assert abi.output_calls == [(1, 0)]
    assert result["output_enabled"] is False
    # Setpoints supplied while disabling are ignored, never written.
    driver.set_output(UDP6730_CFG, enabled=False, voltage_v=12.0, current_limit_a=2.0)
    driver.set_output(UDP6730_CFG, enabled=True, voltage_v=12.0, current_limit_a=2.0)
    assert abi.setpoint_calls == []
    assert abi.output_calls == [(1, 0), (1, 0), (1, 1)]


def test_power_set_output_it6332a_writes_both_setpoints() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    result = driver.set_output(
        IT6332A_CFG, channel=2, enabled=True, voltage_v=5.0, current_limit_a=0.8)

    assert abi.setpoint_calls == [(2, 5.0, 0.8)]
    assert abi.output_calls == [(2, 1)]
    assert result["setpoint_v"] == 5.0
    assert result["current_limit_a"] == 0.8


def test_power_set_output_it6332a_requires_both_setpoints() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    with pytest.raises(ValueError, match="together"):
        driver.set_output(IT6332A_CFG, enabled=True, voltage_v=5.0)
    with pytest.raises(ValueError, match="together"):
        driver.set_output(IT6332A_CFG, enabled=True, current_limit_a=0.8)
    with pytest.raises(ValueError):
        driver.set_output(IT6332A_CFG, enabled=True, voltage_v=-1.0, current_limit_a=0.8)
    assert abi.opened == []


def test_power_close_retries_busy_then_succeeds(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(hd, "_sleep", lambda seconds: sleeps.append(seconds))
    abi = FakePowerAbi()
    abi.close_statuses = [9, 9, 0]
    driver = PowerDriver(None, abi=abi)

    reading = driver.read(DP100_CFG)

    assert reading["output_enabled"] is True
    assert abi.closed == [abi.open_handle] * 3
    assert sleeps == [hd._CLOSE_BUSY_RETRY_SECONDS] * 2


def test_power_close_reports_exhausted_busy(monkeypatch) -> None:
    monkeypatch.setattr(hd, "_sleep", lambda _seconds: None)
    abi = FakePowerAbi()
    abi.close_statuses = [9]
    driver = PowerDriver(None, abi=abi)

    with pytest.raises(HardwareDriverError) as info:
        driver.read(DP100_CFG)

    assert info.value.status == 9
    assert info.value.operation == "IR_CloseDevice"
    assert len(abi.closed) == hd._CLOSE_BUSY_MAX_ATTEMPTS


def test_power_close_failure_keeps_the_primary_error(monkeypatch) -> None:
    monkeypatch.setattr(hd, "_sleep", lambda _seconds: None)
    abi = FakePowerAbi()
    abi.read_status = 7
    abi.close_statuses = [7]
    driver = PowerDriver(None, abi=abi)

    with pytest.raises(HardwareDriverError) as info:
        driver.read(DP100_CFG)

    assert info.value.operation == "IR_ReadPower"
    assert info.value.status == 7
    assert any("IR_CloseDevice" in note for note in info.value.__notes__)
    assert abi.closed == [abi.open_handle]


def test_power_open_failure_skips_close() -> None:
    abi = FakePowerAbi()
    abi.open_status = 6
    driver = PowerDriver(None, abi=abi)

    with pytest.raises(HardwareDriverError) as info:
        driver.read(DP100_CFG)

    assert info.value.operation == "IR_OpenDevice"
    assert abi.closed == []


def test_power_read_failure_still_closes_the_handle() -> None:
    abi = FakePowerAbi()
    abi.read_status = 6
    driver = PowerDriver(None, abi=abi)

    with pytest.raises(HardwareDriverError):
        driver.read(DP100_CFG)

    assert abi.closed == [abi.open_handle]


def test_power_rejects_unknown_kind_channel_and_bridge_config() -> None:
    abi = FakePowerAbi()
    driver = PowerDriver(None, abi=abi)
    with pytest.raises(ValueError, match="unsupported power device kind"):
        driver.read({"driver": "dmm6500", "connection": {}})
    with pytest.raises(ValueError, match="channel"):
        driver.read(UDP6730_CFG, channel=2)
    with pytest.raises(ValueError, match="channel"):
        driver.read(IT6332A_CFG, channel=4)
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        driver.set_output(DP100_CFG, enabled=1)
    assert abi.opened == []


def test_power_rejects_incomplete_dp100_bridge_config() -> None:
    driver = PowerDriver(None, abi=FakePowerAbi())
    with pytest.raises(ValueError, match="dp100"):
        driver.read({"driver": "dp100", "connection": {"driver_path": "x.dll"}})
    with pytest.raises(ValueError, match="serial"):
        driver.read({
            "driver": "dp100",
            "connection": {
                "driver_path": "bridge.dll",
                "driver_id": "dp100",
                "driver_config": {"dll_path": "x.dll", "serial": "  ", "timeout_ms": 1500},
            },
        })


# ------------------------------------------------------------------------ detector


class _FakeDetectorError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"fake sdk status {status}")
        self.status = status


class _FakeProfile:
    model = "TC002A"

    def __init__(self) -> None:
        self.plan: list[tuple[str, dict]] = []

    def commands(self, step, settings):
        self.plan.append((step, dict(settings)))
        return ((0x20 + len(self.plan), bytes([len(self.plan)])),)


class _FakeDetectorSession:
    def __init__(self, open_errors=(), ack_count=2, power_ready=None) -> None:
        self.open_errors = list(open_errors)
        self.ack_count = ack_count
        self.open_calls = 0
        self.closed = 0
        self.initialized: list[tuple] = []
        self.power_checks = 0
        self.initialize_error: BaseException | None = None
        self._power_ready = power_ready

    def open(self) -> None:
        self.open_calls += 1
        if self.open_errors:
            raise self.open_errors.pop(0)

    def initialize(self, steps, settings):
        if self._power_ready is not None:
            assert self._power_ready() is True
            self.power_checks += 1
        if self.initialize_error is not None:
            raise self.initialize_error
        self.initialized.append((tuple(steps), dict(settings)))
        return tuple(range(self.ack_count))

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def detector_env(monkeypatch):
    state = types.SimpleNamespace(
        profile=_FakeProfile(),
        session=None,
        sdk=None,
        open_errors=[],
        initialize_error=None,
        disable_power=False,
        paths={},
        sleeps=[],
        connections={},
    )

    def fake_sdk(location):
        state.paths["sdk"] = Path(location)
        state.sdk = types.SimpleNamespace(libraries=types.SimpleNamespace(station=FakePowerAbi()))
        return state.sdk

    def fake_profile(profile_path, features_path):
        state.paths["profile"] = Path(profile_path)
        state.paths["features"] = Path(features_path)
        return state.profile

    def fake_session(sdk, connection, profile, power_ready):
        if state.disable_power:
            sdk.libraries.station.reading["output_enabled"] = 0
        session = _FakeDetectorSession(
            open_errors=state.open_errors, power_ready=power_ready)
        session.initialize_error = state.initialize_error
        state.connections["connection"] = dict(connection)
        state.connections["profile"] = profile
        state.session = session
        return session

    monkeypatch.setattr(hd, "_load_installed_sdk", fake_sdk)
    monkeypatch.setattr(hd, "_detector_profile", fake_profile)
    monkeypatch.setattr(hd, "_detector_session", fake_session)
    monkeypatch.setattr(hd, "_sleep", lambda seconds: state.sleeps.append(seconds))
    return state


def test_detector_init_resolves_relative_paths_and_overrides(detector_env, tmp_path: Path) -> None:
    station = tmp_path / "bench"
    station.mkdir()
    sdk_dll = station / "sdk" / "bin" / "IR_station.dll"

    result = DetectorDriver.init_detector(
        DETECTOR_CFG, station, sdk_dll_path=sdk_dll, integration_us=8000, frame_hz=60)

    assert detector_env.paths["sdk"] == station / "sdk"
    assert detector_env.paths["profile"] == (station / "detector-profile.jsonc").resolve()
    assert detector_env.paths["features"] == (station / "detector-features.jsonc").resolve()
    assert detector_env.connections["connection"] == DETECTOR_CFG["connection"]
    assert [step for step, _settings in detector_env.profile.plan] == DETECTOR_CFG["steps"]
    steps, settings = detector_env.session.initialized[0]
    assert steps == tuple(DETECTOR_CFG["steps"])
    assert settings["integration_us"] == 8000
    assert settings["frame_hz"] == 60
    assert settings["empty_us"] == 15000
    assert result["ack_ok"] is True
    assert result["steps"] == DETECTOR_CFG["steps"]
    assert result["writes"] == 2
    assert result["model"] == "TC002A"
    assert detector_env.sleeps == [4.0, 1.0]
    assert detector_env.session.closed == 1


def test_detector_init_accepts_relative_sdk_prefix(detector_env, tmp_path: Path) -> None:
    config = dict(DETECTOR_CFG, sdk_prefix="sdk")
    DetectorDriver.init_detector(config, tmp_path)
    assert detector_env.paths["sdk"] == (tmp_path / "sdk").resolve()


def test_detector_init_needs_no_inline_power_node(detector_env, tmp_path: Path) -> None:
    assert "power" not in DETECTOR_CFG
    result = DetectorDriver.init_detector(DETECTOR_CFG, tmp_path, sdk_dll_path=tmp_path / "sdk")
    # No supply binding: the session still gets a callable, and no power device is opened.
    assert detector_env.session.power_checks == 1
    assert detector_env.sdk.libraries.station.opened == []
    assert result["ack_ok"] is True


def test_detector_init_retries_while_serial_enumerates(detector_env, tmp_path: Path) -> None:
    detector_env.open_errors = [_FakeDetectorError(6), _FakeDetectorError(6)]

    result = DetectorDriver.init_detector(DETECTOR_CFG, tmp_path, sdk_dll_path=tmp_path / "sdk")

    assert result["ack_ok"] is True
    assert detector_env.session.open_calls == 3
    assert detector_env.session.closed == 1
    assert detector_env.sleeps.count(hd._DETECTOR_SERIAL_RETRY_SECONDS) == 2


def test_detector_init_bounds_the_serial_open_retry(detector_env, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(hd, "_DETECTOR_SERIAL_OPEN_TIMEOUT_SECONDS", 0.0)
    detector_env.open_errors = [_FakeDetectorError(6)]

    with pytest.raises(HardwareDriverError) as info:
        DetectorDriver.init_detector(DETECTOR_CFG, tmp_path, sdk_dll_path=tmp_path / "sdk")

    assert info.value.status == 6
    assert detector_env.session.open_calls == 1
    assert detector_env.session.closed == 0


def test_detector_init_never_retries_other_open_statuses(detector_env, tmp_path: Path) -> None:
    detector_env.open_errors = [_FakeDetectorError(5)]

    with pytest.raises(_FakeDetectorError):
        DetectorDriver.init_detector(DETECTOR_CFG, tmp_path, sdk_dll_path=tmp_path / "sdk")

    assert detector_env.session.open_calls == 1


def test_detector_init_closes_and_keeps_write_error(detector_env, tmp_path: Path) -> None:
    detector_env.initialize_error = RuntimeError("register write rejected")

    with pytest.raises(RuntimeError, match="register write rejected"):
        DetectorDriver.init_detector(DETECTOR_CFG, tmp_path, sdk_dll_path=tmp_path / "sdk")

    assert detector_env.session.closed == 1


def test_detector_init_power_interlock_reads_dp100_before_writes(detector_env, tmp_path: Path) -> None:
    config = dict(DETECTOR_CFG, power={
        "driver": "dp100",
        "channel": 1,
        "connection": DP100_CFG["connection"],
    })

    DetectorDriver.init_detector(config, tmp_path, sdk_dll_path=tmp_path / "sdk")

    abi = detector_env.sdk.libraries.station
    assert abi.opened == [(10, DP100_CFG["connection"])]
    assert abi.read_channels == [1]
    assert abi.output_calls == []
    assert abi.setpoint_calls == []


def test_detector_init_power_interlock_refuses_disabled_supply(detector_env, tmp_path: Path) -> None:
    config = dict(DETECTOR_CFG, power={
        "driver": "dp100",
        "channel": 1,
        "connection": DP100_CFG["connection"],
    })
    detector_env.disable_power = True

    with pytest.raises(HardwareReadbackError, match="not enabled"):
        DetectorDriver.init_detector(config, tmp_path, sdk_dll_path=tmp_path / "sdk")

    assert detector_env.session.closed == 1
    assert detector_env.session.initialized == []


def test_detector_init_validates_config(detector_env, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="steps"):
        DetectorDriver.init_detector(
            dict(DETECTOR_CFG, steps=[]), tmp_path, sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="steps"):
        DetectorDriver.init_detector(
            dict(DETECTOR_CFG, steps=["voltage", "voltage"]), tmp_path, sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="profile"):
        DetectorDriver.init_detector(
            {k: v for k, v in DETECTOR_CFG.items() if k != "profile"},
            tmp_path, sdk_dll_path=tmp_path / "sdk")
    with pytest.raises(ValueError, match="sdk_dll_path"):
        DetectorDriver.init_detector(DETECTOR_CFG, tmp_path)
    with pytest.raises(ValueError, match="boot_wait_ms"):
        DetectorDriver.init_detector(
            dict(DETECTOR_CFG, boot_wait_ms=-1), tmp_path, sdk_dll_path=tmp_path / "sdk")
    assert detector_env.paths == {}


def test_detector_driver_is_zero_qt() -> None:
    import ir_test_runner.hardware_drivers as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "PySide6" not in source
    assert "ir_test_designer" not in source


# ---------------------------------------------------------------------------- fx3


def _capture_batch(pixels):
    return types.SimpleNamespace(pixels=pixels, stamps=(), valid_bits=16)


class FakeFx3Backend:
    """CaptureSession double: scripted previews, deterministic batch pixels."""

    def __init__(self, *, preview_frames=None, batch_frame=None, batch_delay_s=0.0,
                 open_error=None, preview_repeat=False,
                 preview_shape=(4, 5)) -> None:
        self.opened = 0
        self.started = 0
        self.stop_requests = 0
        self.stopped = 0
        self.closed = 0
        self.batch_calls: list[tuple] = []
        self.previewed = 0
        self._preview_frames = list(preview_frames) if preview_frames is not None else [
            np.full((1, 4, 5), 7, dtype=np.uint16)]
        self._batch_frame = batch_frame
        self._batch_delay_s = batch_delay_s
        self._open_error = open_error
        self._preview_repeat = preview_repeat
        self._preview_shape = preview_shape
        self._lock = threading.Lock()

    def push_preview(self, pixels) -> None:
        """Queue one extra ``(1, H, W)`` uint16 preview frame."""
        with self._lock:
            self._preview_frames.append(pixels)

    def open(self):
        self.opened += 1
        if self._open_error is not None:
            raise self._open_error
        return self

    def start(self) -> None:
        self.started += 1

    def preview(self):
        with self._lock:
            self.previewed += 1
            if self._preview_repeat:
                # Varying content so an overwritten consumer buffer is detectable.
                return _capture_batch(np.full(
                    (1, *self._preview_shape), self.previewed % 60000, dtype=np.uint16))
            if not self._preview_frames:
                return None
            pixels = self._preview_frames.pop(0)
        return _capture_batch(pixels)

    def read_batch(self, *, frames, timeout_ms, discard_frames):
        self.batch_calls.append((frames, discard_frames, timeout_ms))
        if self._batch_delay_s:
            time.sleep(self._batch_delay_s)
        if self._batch_frame is not None:
            return _capture_batch(self._batch_frame)
        data = np.arange(frames * 4 * 5, dtype=np.uint16).reshape(frames, 4, 5)
        return _capture_batch(data)

    def request_stop(self) -> None:
        self.stop_requests += 1

    def stop(self) -> None:
        self.stopped += 1

    def close(self) -> None:
        self.closed += 1


def _wait_for_frame(capture, timeout_s: float = 3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        frame = capture.pop_latest_frame()
        if frame is not None:
            return frame
        time.sleep(0.005)
    raise AssertionError("FX3 live capture published no frame")


def test_fx3_open_publishes_a_single_latest_frame() -> None:
    backend = FakeFx3Backend()
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.preview_interval_s = 0.005

    info = capture.open()

    assert info == {"backend": "fx3", "name": CAPTURE_CFG["name"], "valid_bits": 16}
    assert backend.opened == 1
    assert backend.started == 1
    frame = _wait_for_frame(capture)
    assert frame.dtype == np.dtype("uint16")
    assert frame.shape == (4, 5)
    assert int(frame[0, 0]) == 7
    # The slot is drained by pop; the backend has no further preview frames.
    assert capture.pop_latest_frame() is None

    result = capture.stop()
    assert result["closed"] is True
    assert result["error"] is None
    assert backend.stopped == 1
    assert backend.closed == 1
    assert backend.stop_requests == 1


def test_fx3_latest_slot_keeps_only_the_newest_pending_frame() -> None:
    frames = [np.full((1, 4, 5), value, dtype=np.uint16) for value in (11, 12, 13)]
    backend = FakeFx3Backend(preview_frames=frames)
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.preview_interval_s = 0.005
    capture.open()
    try:
        seen: list[int] = []
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            frame = capture.pop_latest_frame()
            if frame is not None:
                seen.append(int(frame[0, 0]))
                if seen[-1] == 13:
                    break
            time.sleep(0.005)
        assert seen and seen[-1] == 13
        assert capture.pop_latest_frame() is None
    finally:
        capture.stop()


def test_fx3_acquire_batch_returns_raw_caller_owned_frames() -> None:
    source = np.arange(3 * 4 * 5, dtype=np.uint16).reshape(3, 4, 5)
    backend = FakeFx3Backend(batch_frame=source)
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.open()
    try:
        batch = capture.acquire_batch(frame_count=3, discard_count=12, timeout_ms=2000)
        assert batch.dtype == np.dtype("uint16")
        assert batch.shape == (3, 4, 5)
        assert int(batch[2, 0, 0]) == 40
        assert backend.batch_calls == [(3, 12, 2000)]

        batch[0, 0, 0] = 4242  # returned pixels are a caller-owned copy
        assert int(source[0, 0, 0]) == 0

        again = capture.acquire_batch(frame_count=3, discard_count=0, timeout_ms=2000)
        assert again.shape == (3, 4, 5)
        assert int(again[0, 0, 0]) == 0
        assert backend.batch_calls == [(3, 12, 2000), (3, 0, 2000)]
    finally:
        capture.stop()


def test_fx3_acquire_batch_rejects_invalid_batch_shape() -> None:
    backend = FakeFx3Backend(batch_frame=np.zeros((2, 4, 5), dtype=np.uint16))
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.open()
    try:
        with pytest.raises(HardwareReadbackError, match="3, H, W"):
            capture.acquire_batch(frame_count=3, timeout_ms=2000)
    finally:
        capture.stop()


def test_fx3_acquire_batch_times_out_then_stops_cleanly() -> None:
    backend = FakeFx3Backend(batch_delay_s=0.2)
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.close_timeout_s = 5.0
    capture.open()

    with pytest.raises(TimeoutError, match="within 50 ms"):
        capture.acquire_batch(frame_count=2, timeout_ms=50)

    result = capture.stop()
    assert result["closed"] is True
    assert backend.stopped == 1
    assert backend.closed == 1


def test_fx3_stop_is_idempotent_and_blocks_reuse() -> None:
    backend = FakeFx3Backend()
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.open()

    first = capture.stop()
    second = capture.stop()

    assert first == second
    assert first["stopped"] is True
    assert first["closed"] is True
    assert backend.stop_requests == 1
    assert backend.stopped == 1
    assert backend.closed == 1
    with pytest.raises(RuntimeError, match="stopped"):
        capture.open()
    with pytest.raises(RuntimeError, match="stopped"):
        capture.acquire_batch()


def test_fx3_stop_before_open_is_a_noop() -> None:
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=FakeFx3Backend())
    assert capture.stop() == {"stopped": True, "closed": True, "frames": 0, "error": None}


def test_fx3_startup_failure_surfaces_and_releases_the_source() -> None:
    backend = FakeFx3Backend(open_error=RuntimeError("no DirectShow source"))
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)

    with pytest.raises(RuntimeError, match="startup failed"):
        capture.open()

    assert backend.stopped == 1
    assert backend.closed == 1
    result = capture.stop()
    assert result["closed"] is True
    assert "no DirectShow source" in result["error"]


def test_fx3_non_uint16_preview_is_fatal_and_reported() -> None:
    backend = FakeFx3Backend(preview_frames=[np.zeros((1, 4, 5), dtype=np.float32)])
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.preview_interval_s = 0.005
    capture.open()

    failure = ""
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            capture.acquire_batch(frame_count=1, timeout_ms=1000)
        except RuntimeError as error:
            failure = str(error)
            break
        except TimeoutError:
            continue
        time.sleep(0.01)

    assert "uint16" in failure
    result = capture.stop()
    assert result["closed"] is True
    assert "uint16" in result["error"]


def test_fx3_accepts_a_backend_name() -> None:
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend="fx3")
    assert capture.pop_latest_frame() is None
    assert capture.stop()["closed"] is True


def test_fx3_construction_validation() -> None:
    with pytest.raises(ValueError, match="fx3 backend"):
        Fx3LiveCapture({"backend": "raw_replay", "name": "replay"}, "sdk-prefix")
    with pytest.raises(ValueError, match="fx3 backend"):
        Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend="raw_replay")
    with pytest.raises(ValueError, match="name"):
        Fx3LiveCapture({"name": ""}, "sdk-prefix")
    with pytest.raises(ValueError, match="valid_bits"):
        Fx3LiveCapture({"name": "fx3", "valid_bits": 17}, "sdk-prefix")
    with pytest.raises(ValueError, match="sdk_prefix"):
        Fx3LiveCapture({"name": "fx3"}, "")


# --------------------------------------------------- fx3 display double buffer

DISPLAY_SHAPE = (120, 160)  # (H, W) of the deterministic display-pool frames


def _drive_previews(capture, backend, values) -> None:
    """Run the owner-thread preview path in this thread, one frame per value.

    The capture thread is never started: ``_session`` is injected because these
    tests pin the buffer-swap protocol, not the threading (covered separately).
    """
    capture._session = backend
    for value in values:
        backend.push_preview(np.full((1, *DISPLAY_SHAPE), value, dtype=np.uint16))
        assert capture._preview() == (True, True)


def _inverted(value: int) -> int:
    return 65535 - value


def _wait_for_display_frame(capture, timeout_s: float = 3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        frame = capture.pop_latest_display_frame()
        if frame is not None:
            return frame
        time.sleep(0.002)
    raise AssertionError("FX3 live capture published no display frame")


def test_fx3_display_pool_reuses_three_buffers_without_mutating_raw() -> None:
    raw = np.full((1, *DISPLAY_SHAPE), 1000, dtype=np.uint16)
    backend = FakeFx3Backend(preview_frames=[])
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)

    # Nothing is allocated before the first frame arrives.
    assert capture._display_bufs is None
    assert capture.pop_latest_display_frame() is None

    capture._session = backend
    returned: list[int] = []
    for _ in range(18):
        backend.push_preview(raw)
        assert capture._preview() == (True, True)
        frame = capture.pop_latest_display_frame()
        assert frame is not None
        assert frame.dtype == np.dtype("uint16")
        assert frame.shape == DISPLAY_SHAPE
        assert frame.flags.c_contiguous
        assert np.array_equal(frame, np.subtract(np.uint16(65535), raw[0]))
        returned.append(frame.ctypes.data)

    buffers = capture._display_bufs
    assert buffers is not None and len(buffers) == 3
    addresses = {buffer.ctypes.data for buffer in buffers}
    assert len(addresses) == 3
    # 18 frames later the pool is still the exact same three allocations.
    assert {buffer.ctypes.data for buffer in buffers} == addresses
    assert set(returned) == addresses  # the three slots rotate round-robin

    # Inversion is a display copy only: the raw frames stay untouched and the
    # backward-compatible raw slot still publishes them.
    assert int(raw[0, 0, 0]) == 1000
    raw_frame = capture.pop_latest_frame()
    assert raw_frame is not None and raw_frame.shape == DISPLAY_SHAPE
    assert int(raw_frame[0, 0]) == 1000
    assert capture.pop_latest_display_frame() is None  # already popped per frame


def test_fx3_display_pool_never_overwrites_the_consumer_buffer() -> None:
    backend = FakeFx3Backend(preview_frames=[])
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)

    _drive_previews(capture, backend, (10, 11))
    held = capture.pop_latest_display_frame()
    assert held is not None
    assert int(held[0, 0]) == _inverted(11)
    held_address = held.ctypes.data
    snapshot = held.copy()

    # The producer keeps publishing while the consumer still holds this buffer.
    for value in (12, 13, 14, 15, 16):
        _drive_previews(capture, backend, (value,))
        assert held.ctypes.data == held_address
        assert np.array_equal(held, snapshot)

    newest = capture.pop_latest_display_frame()
    assert newest is not None
    assert int(newest[0, 0]) == _inverted(16)
    assert newest.ctypes.data != held_address
    # The slot the consumer had is handed back to the producer only by that pop.
    buffers = capture._display_bufs
    assert buffers is not None and len(buffers) == 3
    free_addresses = {buffers[index].ctypes.data for index in capture._display_free}
    assert held_address in free_addresses
    assert capture.pop_latest_display_frame() is None


def test_fx3_display_pool_survives_a_faster_producer() -> None:
    backend = FakeFx3Backend(preview_frames=[], preview_repeat=True,
                             preview_shape=DISPLAY_SHAPE)
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture.preview_interval_s = 0.001
    callbacks: list[int] = []
    capture.set_frame_callback(lambda: callbacks.append(1))
    capture.open()
    try:
        held = _wait_for_display_frame(capture)
        held_address = held.ctypes.data
        snapshot = held.copy()
        seen = backend.previewed
        assert seen >= 1

        # Let the producer publish many frames while the consumer uploads ``held``.
        deadline = time.monotonic() + 3.0
        while backend.previewed < seen + 15 and time.monotonic() < deadline:
            time.sleep(0.002)
        assert backend.previewed >= seen + 15, "the producer published too few frames"
        assert held.ctypes.data == held_address
        assert np.array_equal(held, snapshot)

        newest = _wait_for_display_frame(capture)
        assert newest is not None and newest.ctypes.data != held_address
        assert np.array_equal(held, snapshot)
        assert callbacks, "the coalesced frame callback must still fire"
        assert capture.preview_interval_s == 0.001
    finally:
        assert capture.stop()["closed"] is True


def test_fx3_display_pool_reallocates_on_shape_change() -> None:
    backend = FakeFx3Backend(preview_frames=[])
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    capture._session = backend

    backend.push_preview(np.full((1, 512, 640), 100, dtype=np.uint16))
    assert capture._preview() == (True, True)
    small = capture.pop_latest_display_frame()
    assert small is not None and small.shape == (512, 640)
    assert int(small[0, 0]) == _inverted(100)
    small_addresses = {buffer.ctypes.data for buffer in capture._display_bufs}
    small_snapshot = small.copy()

    backend.push_preview(np.full((1, 1080, 1920), 200, dtype=np.uint16))
    assert capture._preview() == (True, True)
    large = capture.pop_latest_display_frame()
    assert large is not None
    assert large.shape == (1080, 1920)
    assert large.dtype == np.dtype("uint16")
    assert large.flags.c_contiguous
    assert int(large[0, 0]) == _inverted(200) and int(large[-1, -1]) == _inverted(200)

    buffers = capture._display_bufs
    assert buffers is not None and len(buffers) == 3
    assert {buffer.shape for buffer in buffers} == {(1080, 1920)}
    assert not small_addresses & {buffer.ctypes.data for buffer in buffers}
    # The stale consumer buffer is detached, never written again, still intact.
    assert small.ctypes.data not in {buffer.ctypes.data for buffer in buffers}
    assert np.array_equal(small, small_snapshot)


def test_fx3_display_pool_is_none_until_a_new_frame_arrives() -> None:
    backend = FakeFx3Backend(preview_frames=[])
    capture = Fx3LiveCapture(CAPTURE_CFG, "sdk-prefix", backend=backend)
    assert capture.pop_latest_display_frame() is None

    _drive_previews(capture, backend, (7,))
    frame = capture.pop_latest_display_frame()
    assert frame is not None and int(frame[0, 0]) == _inverted(7)
    assert capture.pop_latest_display_frame() is None
    assert capture.pop_latest_display_frame() is None

    # A preview pass with no pending frame publishes no display update.
    assert capture._preview() == (True, False)
    assert capture.pop_latest_display_frame() is None


# --------------------------------------------------------------------------- visa


class FakeVisaResource:
    def __init__(self, readings=("12.0001",), *, write_errors=(), read_errors=()) -> None:
        self.timeout = None
        self.written: list[str] = []
        self.closed = 0
        self._readings = list(readings)
        self._write_errors = list(write_errors)
        self._read_errors = list(read_errors)

    def write(self, command: str) -> None:
        self.written.append(command)
        if self._write_errors:
            raise self._write_errors.pop(0)

    def read(self) -> str:
        if self._read_errors:
            raise self._read_errors.pop(0)
        return self._readings.pop(0)

    def close(self) -> None:
        self.closed += 1


class FakeResourceManager:
    def __init__(self, names, factory=None) -> None:
        self.names = list(names)
        self.created: list[FakeVisaResource] = []
        self.opened: list[str] = []
        self.open_errors: list[BaseException] = []
        self._factory = factory

    def list_resources(self):
        return tuple(self.names)

    def open_resource(self, name: str):
        self.opened.append(name)
        if self.open_errors:
            raise self.open_errors.pop(0)
        resource = self._factory(name) if self._factory is not None else FakeVisaResource()
        self.created.append(resource)
        return resource


def test_visa_auto_discovers_the_first_usb_instrument() -> None:
    manager = FakeResourceManager(
        ["ASRL3::INSTR", "TCPIP0::10.0.0.2::inst0::INSTR", "USB0::0x05E6::0x6500::0456::INSTR"],
        lambda _name: FakeVisaResource(("5.0",)),
    )
    dmm = VisaDmmDriver(resource_manager=manager)

    reading = dmm.read("dcv")

    assert manager.opened == ["USB0::0x05E6::0x6500::0456::INSTR"]
    assert reading == {"value": 5.0, "unit": "V", "mode": "dcv", "valid": True}
    assert dmm.address == "USB0::0x05E6::0x6500::0456::INSTR"
    assert manager.created[0].timeout == 3000


def test_visa_keeps_one_persistent_session_across_modes() -> None:
    resource = FakeVisaResource(("12.0001", "0.512"))
    manager = FakeResourceManager(["USB0::0x1234::INSTR"], lambda _name: resource)
    dmm = VisaDmmDriver("USB0::0x1234::INSTR", timeout_ms=2500, resource_manager=manager)

    assert dmm.read("dcv")["value"] == pytest.approx(12.0001)
    assert dmm.read("diode") == {
        "value": 0.512, "unit": "V", "mode": "diode", "valid": True}

    assert manager.opened == ["USB0::0x1234::INSTR"]
    assert resource.written == ["MEAS:VOLT:DC?", "MEAS:DIOD?"]
    assert resource.timeout == 2500


def test_visa_reconnects_once_after_a_transient_error() -> None:
    first = FakeVisaResource(write_errors=(VisaIOError(-1073807339),))
    second = FakeVisaResource(("3.3", "3.4"))
    created = [first, second]
    manager = FakeResourceManager(["USB0::0x1234::INSTR"], lambda _name: created.pop(0))
    dmm = VisaDmmDriver(resource_manager=manager)

    assert dmm.read("dcv")["value"] == 3.3
    assert manager.opened == ["USB0::0x1234::INSTR", "USB0::0x1234::INSTR"]
    assert first.closed == 1
    assert dmm.read("dcv")["value"] == 3.4
    assert len(manager.opened) == 2


def test_visa_reconnect_after_a_transient_read_error() -> None:
    first = FakeVisaResource(read_errors=(VisaIOError(-1073807339),))
    second = FakeVisaResource(("7.5",))
    created = [first, second]
    manager = FakeResourceManager(["USB0::0x1234::INSTR"], lambda _name: created.pop(0))
    dmm = VisaDmmDriver("USB0::0x1234::INSTR", resource_manager=manager)

    assert dmm.read("dcv")["value"] == 7.5
    assert len(manager.opened) == 2


def test_visa_does_not_retry_more_than_once() -> None:
    first = FakeVisaResource(write_errors=(VisaIOError(-1073807339),))
    second = FakeVisaResource(write_errors=(VisaIOError(-1073807339),))
    created = [first, second]
    manager = FakeResourceManager(["USB0::0x1234::INSTR"], lambda _name: created.pop(0))
    dmm = VisaDmmDriver(resource_manager=manager)

    with pytest.raises(VisaIOError):
        dmm.read("dcv")

    assert len(manager.opened) == 2
    assert first.closed == 1


@pytest.mark.parametrize(
    ("mode", "command", "unit"),
    [
        ("any", "READ?", "?"),
        ("dcv", "MEAS:VOLT:DC?", "V"),
        ("dci", "MEAS:CURR:DC?", "A"),
        ("res", "MEAS:RES?", "Ohm"),
        ("diode", "MEAS:DIOD?", "V"),
    ],
)
def test_visa_mode_commands(mode: str, command: str, unit: str) -> None:
    resource = FakeVisaResource(("1.25",))
    manager = FakeResourceManager(["USB0::0x1::INSTR"], lambda _name: resource)
    dmm = VisaDmmDriver(resource_manager=manager)

    reading = dmm.read(mode)

    assert resource.written == [command]
    assert reading == {"value": 1.25, "unit": unit, "mode": mode, "valid": True}


def test_visa_close_is_idempotent() -> None:
    resource = FakeVisaResource(("1.0",))
    manager = FakeResourceManager(["USB0::0x1::INSTR"], lambda _name: resource)
    dmm = VisaDmmDriver(resource_manager=manager)
    dmm.close()  # never opened
    dmm.read("dcv")

    dmm.close()
    dmm.close()

    assert resource.closed == 1
    assert manager.opened == ["USB0::0x1::INSTR"]


def test_visa_uses_the_configured_resource_and_validates_input() -> None:
    resource = FakeVisaResource(("2.0",))
    manager = FakeResourceManager(["USB0::0x1::INSTR"], lambda _name: resource)
    dmm = VisaDmmDriver("USB0::0xFFFF::INSTR", resource_manager=manager)
    assert dmm.read("dcv")["value"] == 2.0
    assert manager.opened == ["USB0::0xFFFF::INSTR"]

    with pytest.raises(ValueError, match="mode"):
        dmm.read("acv")
    with pytest.raises(ValueError, match="timeout_ms"):
        VisaDmmDriver("USB0::0x1::INSTR", timeout_ms=0, resource_manager=manager)


def test_visa_rejects_missing_usb_and_bad_readings() -> None:
    manager = FakeResourceManager(["ASRL1::INSTR"], lambda _name: FakeVisaResource())
    dmm = VisaDmmDriver(resource_manager=manager)
    with pytest.raises(RuntimeError, match="USB"):
        dmm.read("dcv")

    manager = FakeResourceManager(["USB0::0x1::INSTR"], lambda _name: FakeVisaResource(("not-a-number",)))
    dmm = VisaDmmDriver(resource_manager=manager)
    with pytest.raises(HardwareReadbackError, match="non-numeric"):
        dmm.read("dcv")
