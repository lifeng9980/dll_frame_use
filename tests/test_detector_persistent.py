"""Persistent detector serial session tests (mocked SDK, no hardware, no Qt).

``DetectorDriver(persistent=True)`` caches the ``IR_OpenDevice(IR_DETECTOR_SERIAL)``
session per ``(sdk, connection)`` and reuses it across CC writes, while every existing
class-level call (``DetectorDriver.execute_frames(...)`` …) keeps the stateless
open -> write -> close behaviour.  The handle must still disappear when detector power is
cut (``Q2 Option A``), on a cold-boot ``init_detector`` and on session close.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ir_test_runner import direct_hardware
from ir_test_runner import hardware_drivers as hd
from ir_test_runner.detector_profile import DetectorConfigProfile
from ir_test_runner.direct_hardware import DirectHardwareSession
from ir_test_runner.hardware_drivers import DetectorDriver, HardwareReadbackError

REPO_ROOT = Path(__file__).resolve().parents[1]
DRIVER_SOURCES = (
    REPO_ROOT / "src" / "ir_test_runner" / "hardware_drivers.py",
    REPO_ROOT / "src" / "ir_test_runner" / "direct_hardware.py",
)

#: Minimal one-byte ``0x52`` profile (ITR at bit 0, GAIN at bit 3) for the CC writes.
PROFILE_JSONC = """
{
  "schema_version": 1,
  "detector": { "id": "TC002A", "name": "TC002A", "revision": "1.0" },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": "0x02",
    "undefined_bit_value": 0,
    "fields": [
      { "id": "ITR", "name": "积分模式", "start_bit": 0, "bit_length": 1, "value": "0" },
      { "id": "GAIN_SEL", "name": "增益", "start_bit": 3, "bit_length": 1, "value": "1" },
    ],
  },
}
"""

DETECTOR_CFG = {
    "connection": {
        "driver_path": "drivers/ir_serial_bridge.dll",
        "driver_id": "detector_serial",
        "driver_config": {"port": "COM_TEST", "baud": 115200},
    },
    "boot_wait_ms": 0,
    "serial_settle_ms": 5,
}


def _profile() -> DetectorConfigProfile:
    return DetectorConfigProfile.from_jsonc_text(PROFILE_JSONC)


def _cfg(**overrides: Any) -> dict[str, Any]:
    config = json.loads(json.dumps(DETECTOR_CFG))
    config.update(overrides)
    return config


# ------------------------------------------------------------------ zero-Qt guard
_FORBIDDEN = ("PySide6", "PyQt5", "PyQt6", "silx", "matplotlib")


def test_hardware_driver_modules_are_zero_qt() -> None:
    for source in DRIVER_SOURCES:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                imported.add((node.module or "").split(".")[0])
        assert imported, f"{source.name} must import something"
        for banned in _FORBIDDEN:
            assert banned not in imported, f"{source.name} must not import {banned}"

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env.pop("QT_QPA_PLATFORM", None)
    script = (
        "import sys\n"
        "import ir_test_runner.hardware_drivers\n"
        "import ir_test_runner.direct_hardware\n"
        "banned = [name for name in ('PySide6', 'PyQt5', 'PyQt6', 'silx', 'matplotlib')"
        " if name in sys.modules]\n"
        "assert not banned, banned\n"
        "print('zero-qt-ok')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=180
    )
    assert completed.returncode == 0, completed.stderr
    assert "zero-qt-ok" in completed.stdout


# --------------------------------------------------------------------- SDK doubles
class _FakeDetectorSession:
    """``irworkbench.detector.Detector`` stand-in with open/close + scripted failures."""

    def __init__(
        self,
        power_ready,
        *,
        open_errors: list[BaseException] | None = None,
        write_errors: list[BaseException] | None = None,
        checks_power: bool = True,
    ) -> None:
        self._power_ready = power_ready
        self._checks_power = checks_power
        self._open = False
        self._open_errors = list(open_errors or [])
        self._write_errors = list(write_errors or [])
        self.open_calls = 0
        self.close_calls = 0
        self.write_calls = 0
        self.frames: list[tuple[int, bytes]] = []
        self.initialized: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        self.open_calls += 1
        if self._open_errors:
            raise self._open_errors.pop(0)
        self._open = True

    def close(self) -> None:
        self.close_calls += 1
        self._open = False

    def _write(self, operation: str, frames: Any) -> tuple[Any, ...]:
        if self._write_errors:
            self._open = False  # a vanished USB-CDC handle is no longer usable
            raise self._write_errors.pop(0)
        acks = []
        for command, payload in frames:
            if (self._checks_power and self._power_ready is not None
                    and self._power_ready() is not True):
                raise RuntimeError("power interlock refused the write")
            self.write_calls += 1
            self.frames.append((command, bytes(payload)))
            acks.append(object())
        return tuple(acks)

    def initialize(self, steps: Any, settings: Any) -> tuple[Any, ...]:
        self.initialized.append((tuple(steps), dict(settings)))
        return (object(),)


class _FakeEncoder:
    """``irworkbench.detector.DetectorProfile`` stand-in for ``init_detector``."""

    model = "TC002A"

    def __init__(self) -> None:
        self.plan: list[str] = []

    def commands(self, step: str, _settings: Any) -> tuple[tuple[int, bytes], ...]:
        self.plan.append(step)
        return ((0x20 + len(self.plan), bytes([len(self.plan)])),)


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub SDK, session factory and sleep so nothing touches a port or the clock."""
    state = SimpleNamespace(
        sessions=[],
        sdk_calls=[],
        sleeps=[],
        open_scripts=[],
        write_scripts=[],
        session_checks_power=True,
        encoder=_FakeEncoder(),
    )

    def fake_sdk(location: Any) -> SimpleNamespace:
        state.sdk_calls.append(str(location))
        return SimpleNamespace(libraries=SimpleNamespace(station=object()))

    def fake_session(sdk: Any, connection: Any, profile: Any, power_ready: Any) -> Any:
        session = _FakeDetectorSession(
            power_ready,
            open_errors=state.open_scripts.pop(0) if state.open_scripts else [],
            write_errors=state.write_scripts.pop(0) if state.write_scripts else [],
            checks_power=state.session_checks_power,
        )
        state.sessions.append(session)
        return session

    monkeypatch.setattr(hd, "_station_sdk", fake_sdk)
    monkeypatch.setattr(hd, "_detector_session", fake_session)
    monkeypatch.setattr(hd, "_detector_profile", lambda *_args: state.encoder)
    monkeypatch.setattr(hd, "_sleep", lambda seconds: state.sleeps.append(seconds))
    monkeypatch.setattr(
        hd, "_DETECTOR_SERIAL_OPEN_TIMEOUT_SECONDS", hd._DETECTOR_SERIAL_OPEN_TIMEOUT_SECONDS)
    return state


def _open_and_write(driver: Any, tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    return driver.set_config_field(
        _cfg(**overrides), tmp_path, "ITR", 1,
        profile=_profile(), sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)


# ------------------------------------------------------- persistent cache behaviour
def test_persistent_driver_reuses_one_session_until_close(bench, tmp_path: Path) -> None:
    driver = DetectorDriver(persistent=True)
    profile = _profile()
    for index in range(3):
        result = driver.set_integration_time(
            _cfg(), tmp_path, integration_us=1000 + index, frame_hz=50, profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
        assert result["ack_ok"] is True
    for _index in range(2):
        result = driver.set_config_field(
            _cfg(), tmp_path, "ITR", 1, profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
        assert result["ack_ok"] is True

    # Five CC writes, one SDK session: opened once, never closed while cached.
    assert len(bench.sessions) == 1
    session = bench.sessions[0]
    assert (session.open_calls, session.close_calls) == (1, 0)
    assert session.write_calls == 8  # 3 timing calls x 2 frames + 2 x 0x52 frames
    assert driver.cached_session_count() == 1
    assert bench.sleeps == [0.005], "boot/settle delays only run on the first open"

    driver.close()
    assert session.close_calls == 1
    assert driver.cached_session_count() == 0
    driver.close()
    driver.invalidate()
    assert session.close_calls == 1, "handle release must stay idempotent"

    # A later write transparently opens a fresh handle.
    _open_and_write(driver, tmp_path)
    assert len(bench.sessions) == 2
    assert bench.sessions[1].open_calls == 1
    driver.close()


def test_persistent_interlock_is_checked_before_every_frame_and_write(
    bench, tmp_path: Path
) -> None:
    state = {"power": True, "checks": 0}
    bench.session_checks_power = False  # count only the interlock checks the driver makes
    driver = DetectorDriver(persistent=True)
    profile = _profile()

    def gate() -> bool:
        state["checks"] += 1
        return state["power"]

    driver.set_config_field(
        _cfg(), tmp_path, "ITR", 1, profile=profile,
        sdk_dll_path=tmp_path / "sdk", power_ready=gate)
    session = bench.sessions[0]
    written = list(session.frames)
    assert written
    assert driver.cached_session_count() == 1

    # (a) A refusal detected before the plan starts writes nothing and keeps the handle.
    state["power"] = False
    with pytest.raises(HardwareReadbackError, match="interlock"):
        driver.set_integration_time(
            _cfg(), tmp_path, integration_us=2000, frame_hz=50, profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=gate)
    assert session.frames == written, "no frame may be written once the interlock drops"
    assert session.write_calls == len(written)
    assert driver.cached_session_count() == 1
    assert session.close_calls == 0

    # (b) A refusal *between* frames stops the plan and drops the possibly-dead handle.
    state["power"] = True
    state["checks"] = 0

    def flaky_gate() -> bool:
        state["checks"] += 1
        return state["checks"] <= 2  # pre-flight + first frame pass, the second frame fails

    with pytest.raises(HardwareReadbackError, match="interlock"):
        driver.set_integration_time(
            _cfg(), tmp_path, integration_us=3000, frame_hz=50, profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=flaky_gate)
    assert [command for command, _payload in session.frames[len(written):]] == [0x50]
    assert session.close_calls == 1, "a refused mid-plan write must not keep the handle"
    assert driver.cached_session_count() == 0

    # (c) Power back on: the next write reopens a fresh session and works.
    state["power"] = True
    driver.set_config_field(
        _cfg(), tmp_path, "ITR", 0, profile=profile,
        sdk_dll_path=tmp_path / "sdk", power_ready=gate)
    assert len(bench.sessions) == 2
    assert bench.sessions[1].frames == [(0x52, b"\x08\x00")]  # ITR back to 0, GAIN stays 1
    driver.close()


@pytest.mark.parametrize("status", [7, hd._IR_IO_ERROR, 3, hd._IR_BUSY])
def test_transient_write_error_evicts_and_retries_once(bench, tmp_path: Path, status: int) -> None:
    driver = DetectorDriver(persistent=True)
    profile = _profile()
    driver.set_config_field(
        _cfg(), tmp_path, "ITR", 1, profile=profile,
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
    stale = bench.sessions[0]

    stale._write_errors = [hd.HardwareDriverError("IR_SetDetectorRegister", status, "lost")]
    result = driver.set_config_field(
        _cfg(), tmp_path, "ITR", 1, profile=profile,
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)

    assert result["ack_ok"] is True
    assert stale.close_calls == 1, "the stale handle is closed before reconnecting"
    assert len(bench.sessions) == 2
    fresh = bench.sessions[1]
    assert (fresh.open_calls, fresh.close_calls) == (1, 0)
    assert fresh.frames and fresh.frames[0][0] == 0x52
    assert driver.cached_session_count() == 1
    driver.close()
    assert fresh.close_calls == 1


def test_transient_error_is_retried_only_once(bench, tmp_path: Path) -> None:
    driver = DetectorDriver(persistent=True)
    error = hd.HardwareDriverError("IR_SetDetectorRegister", hd._IR_IO_ERROR, "lost")

    bench.write_scripts = [[error], [error], []]
    with pytest.raises(hd.HardwareDriverError, match="lost"):
        _open_and_write(driver, tmp_path)

    assert len(bench.sessions) == 2, "exactly one reconnect retry"
    assert all(session.close_calls == 1 for session in bench.sessions)
    assert driver.cached_session_count() == 0
    assert not any(session.frames for session in bench.sessions)


def test_transient_open_error_is_retried_once(bench, tmp_path: Path) -> None:
    driver = DetectorDriver(persistent=True)
    bench.open_scripts = [[hd.HardwareDriverError("IR_OpenDevice", 7, "gone")], []]

    result = _open_and_write(driver, tmp_path)

    assert result["ack_ok"] is True
    assert len(bench.sessions) == 2
    assert bench.sessions[0].close_calls == 1
    assert bench.sessions[1].frames
    driver.close()


def test_nontransient_error_is_not_retried_and_leaves_no_session(
    bench, tmp_path: Path
) -> None:
    driver = DetectorDriver(persistent=True)
    # An interlock-style refusal is not transient: no reconnect, no lingering handle.
    bench.write_scripts = [[HardwareReadbackError("power rail off")], []]
    with pytest.raises(HardwareReadbackError, match="power rail off"):
        _open_and_write(driver, tmp_path)
    assert len(bench.sessions) == 1
    assert bench.sessions[0].close_calls == 1
    assert driver.cached_session_count() == 0


def test_closed_cached_session_is_replaced_not_reused(bench, tmp_path: Path) -> None:
    driver = DetectorDriver(persistent=True)
    _open_and_write(driver, tmp_path)
    first = bench.sessions[0]
    first.close()  # e.g. the SDK closed it after an uncertainty
    first.close_calls = 0

    _open_and_write(driver, tmp_path)

    assert len(bench.sessions) == 2
    assert bench.sessions[1].open_calls == 1
    assert driver.cached_session_count() == 1
    driver.close()


# ------------------------------------------------------- cold-boot init / stateless
def test_init_detector_drops_the_cached_session_first(bench, tmp_path: Path) -> None:
    station = tmp_path / "bench"
    station.mkdir()
    driver = DetectorDriver(persistent=True)
    _open_and_write(driver, station)
    cached = bench.sessions[0]
    assert driver.cached_session_count() == 1

    result = driver.init_detector(
        _cfg(profile="detector.profile.jsonc", features="detector.features.jsonc",
             steps=["voltage", "config"], settings={"integration_us": 5000}),
        station,
        sdk_dll_path=station / "sdk",
    )

    assert cached.close_calls == 1, "cold-boot must never hit IR_BUSY on a stale handle"
    assert len(bench.sessions) == 2
    init_session = bench.sessions[1]
    assert init_session.open_calls == 1
    assert init_session.initialized == [(
        ("voltage", "config"), {"integration_us": 5000, "frame_hz": hd._DEFAULT_FRAME_HZ})]
    assert init_session.close_calls == 1, "init stays a one-shot open -> write -> close"
    assert result["ack_ok"] is True
    assert driver.cached_session_count() == 0


def test_class_level_calls_stay_stateless(bench, tmp_path: Path) -> None:
    profile = _profile()
    for _index in range(2):
        result = DetectorDriver.set_config_field(
            _cfg(), tmp_path, "ITR", 1, profile=profile,
            sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
        assert result["ack_ok"] is True

    assert len(bench.sessions) == 2
    for session in bench.sessions:
        assert (session.open_calls, session.close_calls) == (1, 1)
        assert session.frames


# --------------------------------------------------------------- power-off release
class _RecordingDriver:
    """Detector driver double that only records ``close``/``invalidate`` calls."""

    def __init__(self) -> None:
        self.closes = 0
        self.invalidates = 0

    def close(self) -> None:
        self.closes += 1

    def invalidate(self) -> None:
        self.invalidates += 1


def test_power_off_on_the_detector_role_releases_the_serial_session() -> None:
    session = DirectHardwareSession(None)
    driver = _RecordingDriver()
    session._detector_driver = driver
    session._detector_checked = True

    session.power_set_output(None, {"enabled": False, "role": "detector"})

    assert driver.closes == 1, "the COM handle must be released while the supply is still on"
    assert session._detector_driver is driver, "the driver object stays for a later reopen"


def test_power_off_on_another_role_keeps_the_detector_session() -> None:
    session = DirectHardwareSession(None)
    driver = _RecordingDriver()
    session._detector_driver = driver
    session._detector_checked = True

    session.power_set_output(None, {"enabled": False, "role": "cooler"})
    session.power_set_output(None, {"enabled": True, "role": "detector"})
    session.power_set_output(None, {"enabled": True, "role": "cooler"})

    assert driver.closes == 0
    assert session._detector_driver is driver


def test_power_off_without_a_role_is_treated_as_the_detector_channel() -> None:
    session = DirectHardwareSession(None)
    driver = _RecordingDriver()
    session._detector_driver = driver
    session._detector_checked = True

    session.power_set_output(None, {"enabled": False})

    assert driver.closes == 1


def test_release_helper_tolerates_a_missing_or_failing_driver() -> None:
    session = DirectHardwareSession(None)
    session._release_detector_session()  # no driver yet: no-op

    class _Broken:
        def close(self) -> None:
            raise OSError("handle already gone")

        def invalidate(self) -> None:
            raise OSError("handle already gone")

    session._detector_driver = _Broken()
    session._release_detector_session()  # never raises
    session._detector_driver = object()
    session._release_detector_session()  # no close/invalidate attribute: no-op


# --------------------------------------------------- session factory construction
def test_ensure_detector_driver_prefers_persistent(monkeypatch: pytest.MonkeyPatch) -> None:
    class _PersistentAware:
        def __init__(self, *, persistent: bool = False) -> None:
            self.persistent = persistent

    monkeypatch.setattr(
        direct_hardware, "_driver_module",
        lambda: SimpleNamespace(DetectorDriver=_PersistentAware))
    session = DirectHardwareSession(None)
    driver = session._ensure_detector_driver()
    assert isinstance(driver, _PersistentAware)
    assert driver.persistent is True
    assert session._ensure_detector_driver() is driver, "the driver is cached"


def test_ensure_detector_driver_falls_back_to_a_legacy_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Legacy:
        def __init__(self) -> None:  # no ``persistent`` keyword
            self.persistent = "legacy"

    monkeypatch.setattr(
        direct_hardware, "_driver_module", lambda: SimpleNamespace(DetectorDriver=_Legacy))
    session = DirectHardwareSession(None)
    driver = session._ensure_detector_driver()
    assert isinstance(driver, _Legacy)
    assert driver.persistent == "legacy"


def test_session_close_releases_the_cached_detector_session(bench, tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    driver = DetectorDriver(persistent=True)
    _open_and_write(driver, tmp_path)
    cached = bench.sessions[0]
    session._detector_driver = driver
    session._detector_checked = True

    session.close()

    assert cached.close_calls == 1
    assert driver.cached_session_count() == 0
    assert session._detector_driver is None
