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
import threading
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
        fail_after_writes: int | None = None,
    ) -> None:
        self._power_ready = power_ready
        self._checks_power = checks_power
        self._open = False
        self._open_errors = list(open_errors or [])
        self._write_errors = list(write_errors or [])
        #: Raise the first scripted error once this many frames were written (partial plan).
        self._fail_after_writes = fail_after_writes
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
        if (self._fail_after_writes is not None
                and self.write_calls >= self._fail_after_writes):
            self._open = False
            raise self._write_errors.pop(0) if self._write_errors else OSError(
                "serial port vanished mid-plan")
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
        session_factory=None,
        encoder=_FakeEncoder(),
    )

    def fake_sdk(location: Any) -> SimpleNamespace:
        state.sdk_calls.append(str(location))
        return SimpleNamespace(libraries=SimpleNamespace(station=object()))

    def fake_session(sdk: Any, connection: Any, profile: Any, power_ready: Any) -> Any:
        if callable(state.session_factory):
            session = state.session_factory(power_ready)
            state.sessions.append(session)
            return session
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
    driver.close()  # stops the idle owner thread too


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
    driver.close()  # stops the idle owner thread too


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
    driver.close()  # stops the idle owner thread too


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


# ------------------------------------------- single owner-thread affinity (P1-1)
class _ThreadAffineSession:
    """``irworkbench.Detector`` stand-in with its strict single-owner-thread check.

    ``Detector.open`` / ``is_open`` / ``_write`` / ``close`` all call ``_check_owner`` and
    raise ``RuntimeError("Detector must be used on its construction thread")`` when another
    thread touches the handle (``irworkbench/detector.py`` ``_check_owner``).  Opening an
    already-open handle also fails like the real SDK ("port already held").
    """

    def __init__(self, power_ready: Any) -> None:
        self._power_ready = power_ready
        self._owner_ident = threading.get_ident()
        self._owner_name = threading.current_thread().name
        self._open = False
        self._open_guard = threading.Lock()
        self.open_calls = 0
        self.close_calls = 0
        self.frames: list[tuple[int, bytes]] = []
        self.owner_errors: list[str] = []
        self.used_from: list[str] = []

    def _check_owner(self) -> None:
        name = threading.current_thread().name
        if threading.get_ident() != self._owner_ident:
            self.owner_errors.append(name)
            raise RuntimeError("Detector must be used on its construction thread")
        self.used_from.append(name)

    @property
    def is_open(self) -> bool:
        self._check_owner()
        return self._open

    def open(self) -> None:
        self._check_owner()
        with self._open_guard:
            if self._open:
                raise RuntimeError("detector control serial port already held")
            self.open_calls += 1
            self._open = True

    def close(self) -> None:
        self._check_owner()
        with self._open_guard:
            self.close_calls += 1
            self._open = False

    def _write(self, operation: str, frames: Any) -> tuple[Any, ...]:
        self._check_owner()
        if self._power_ready is not None and self._power_ready() is not True:
            raise RuntimeError("power interlock refused the write")
        acks = []
        for command, payload in frames:
            self.frames.append((command, bytes(payload)))
            acks.append(object())
        return tuple(acks)


def _in_thread(name: str, function: Any) -> Any:
    """Run ``function`` on a fresh thread and re-raise whatever it raised."""
    outcome: dict[str, Any] = {}

    def runner() -> None:
        try:
            outcome["result"] = function()
        except BaseException as error:  # surfaced on the test thread below
            outcome["error"] = error

    thread = threading.Thread(target=runner, name=name, daemon=True)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), f"thread {name} did not finish"
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


def test_every_persistent_session_touch_happens_on_one_owner_thread(
    bench, tmp_path: Path
) -> None:
    """``Detector`` is thread affine while every runner flow is a fresh ``QThread``."""
    bench.session_factory = _ThreadAffineSession
    driver = DetectorDriver(persistent=True)
    profile = _profile()
    sdk = tmp_path / "sdk"

    # Thread A: first CC write opens handle 1.
    _in_thread("flow-A", lambda: driver.set_integration_time(
        _cfg(), tmp_path, integration_us=1000, frame_hz=50, profile=profile,
        sdk_dll_path=sdk, power_ready=lambda: True))
    assert len(bench.sessions) == 1
    first = bench.sessions[0]
    assert first.open_calls == 1 and first._open is True

    # Thread B: reuses handle 1 (no second open, no owner-thread violation).
    _in_thread("flow-B", lambda: driver.set_config_field(
        _cfg(), tmp_path, "ITR", 1, profile=profile,
        sdk_dll_path=sdk, power_ready=lambda: True))
    assert len(bench.sessions) == 1, "the cached handle is reused, never reopened"
    assert first.open_calls == 1
    assert first.owner_errors == []
    assert first.used_from and set(first.used_from) == {hd._DETECTOR_OWNER_THREAD_NAME}

    # Thread C: close() releases the handle on the owner thread BEFORE it returns.
    _in_thread("flow-C", driver.close)
    assert first.close_calls == 1
    assert first._open is False, "close() must have really released the COM handle"
    assert first.owner_errors == []
    assert driver.cached_session_count() == 0

    # Thread D: a later write cleanly opens handle 2 on the owner thread again.
    _in_thread("flow-D", lambda: driver.set_integration_time(
        _cfg(), tmp_path, integration_us=2000, frame_hz=50, profile=profile,
        sdk_dll_path=sdk, power_ready=lambda: True))
    assert len(bench.sessions) == 2
    second = bench.sessions[1]
    assert second is not first
    assert second.open_calls == 1 and second._open is True
    assert second.owner_errors == []
    assert second.used_from and set(second.used_from) == {hd._DETECTOR_OWNER_THREAD_NAME}

    driver.close()
    assert second.close_calls == 1 and second._open is False
    assert not first.owner_errors and not second.owner_errors

    # The double really does enforce affinity (the test never broke it).
    with pytest.raises(RuntimeError, match="construction thread"):
        _ = first.is_open


def test_power_off_release_is_synchronous_across_threads(bench, tmp_path: Path) -> None:
    """``power_set_output(enabled=False)`` must not race a still-open COM handle."""
    bench.session_factory = _ThreadAffineSession
    session = DirectHardwareSession(None)
    driver = DetectorDriver(persistent=True)
    session._detector_driver = driver
    session._detector_checked = True

    _in_thread("flow-write", lambda: driver.set_config_field(
        _cfg(), tmp_path, "ITR", 1, profile=_profile(),
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True))
    handle = bench.sessions[0]
    assert handle._open is True

    # Power off happens on the GUI thread, the flow thread never touches the handle again.
    _in_thread("gui-power", lambda: session.power_set_output(
        None, {"enabled": False, "role": "detector"}))

    assert handle.close_calls == 1
    assert handle._open is False, "the supply is switched off only after the port is closed"
    assert handle.owner_errors == []
    assert session._detector_driver is driver, "the driver stays cached for a later reopen"


# --------------------------------------------- no replay of ACKed frames (P1-2)
def test_partial_write_failure_never_replays_acknowledged_frames(
    bench, tmp_path: Path
) -> None:
    """Frame #1 is ACKed, frame #2 dies: reconnect would replay an applied register."""
    bench.session_factory = lambda power_ready: _FakeDetectorSession(
        power_ready, fail_after_writes=1)
    driver = DetectorDriver(persistent=True)
    plan = ((0x50, (5000).to_bytes(3, "little")), (0x51, (15000).to_bytes(3, "little")))

    with pytest.raises(OSError, match="mid-plan") as info:
        driver.execute_frames(
            _cfg(), tmp_path, plan,
            sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)

    session = bench.sessions[0]
    assert [command for command, _payload in session.frames] == [0x50], (
        "the ACKed 0x50 frame must never be sent a second time")
    assert len(bench.sessions) == 1, "no reconnect is attempted after a partial write"
    assert session.close_calls == 1 and session._open is False
    assert driver.cached_session_count() == 0
    notes = "\n".join(getattr(info.value, "__notes__", []))
    assert "already-ACKed frames are never replayed" in notes
    assert "1 of 2" in notes
    driver.close()  # stops the idle owner thread too


def test_first_frame_failure_still_gets_the_single_reconnect_retry(
    bench, tmp_path: Path
) -> None:
    """Nothing was ACKed yet, so the stale-handle retry stays available."""
    attempts = {"count": 0}

    def factory(power_ready: Any) -> Any:
        attempts["count"] += 1
        if attempts["count"] == 1:
            # The very first frame dies on a stale handle: 0 frames ACKed.
            return _FakeDetectorSession(
                power_ready,
                write_errors=[
                    hd.HardwareDriverError("IR_SetDetectorRegister", hd._IR_IO_ERROR, "lost")],
                fail_after_writes=0,
            )
        return _FakeDetectorSession(power_ready)

    bench.session_factory = factory
    driver = DetectorDriver(persistent=True)
    plan = ((0x50, b"\x01\x02\x03"), (0x51, b"\x04\x05\x06"))

    result = driver.execute_frames(
        _cfg(), tmp_path, plan, sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)

    assert result["writes"] == len(plan)
    assert len(bench.sessions) == 2
    assert bench.sessions[0].frames == [], "nothing was ACKed on the stale handle"
    assert bench.sessions[0].close_calls == 1
    assert bench.sessions[1].frames == list(plan)
    assert driver.cached_session_count() == 1
    driver.close()
    assert bench.sessions[1].close_calls == 1


def test_power_off_fence_blocks_concurrent_reopen_until_power_off_ends(
    bench, tmp_path: Path
) -> None:
    """P1: while power_off_fence() is active, concurrent writes cannot reopen a handle."""
    driver = DetectorDriver(persistent=True)
    driver.execute_frames(
        _cfg(), tmp_path, ((0x50, b"\x01\x02\x03"),),
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
    assert len(bench.sessions) == 1
    assert bench.sessions[0].close_calls == 0

    with driver.power_off_fence():
        assert bench.sessions[0].close_calls == 1
        assert driver.cached_session_count() == 0
        # A concurrent CC write from another thread must be refused instead of reopening.
        with pytest.raises(hd.HardwareReadbackError, match="power-off in progress"):
            driver.execute_frames(
                _cfg(), tmp_path, ((0x50, b"\x04\x05\x06"),),
                sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
        assert len(bench.sessions) == 1
        assert driver.cached_session_count() == 0

    # Once power-off finishes, normal writes cleanly open a fresh handle.
    driver.execute_frames(
        _cfg(), tmp_path, ((0x50, b"\x04\x05\x06"),),
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
    assert len(bench.sessions) == 2
    driver.close()


def test_power_off_fence_propagates_close_failure_and_preserves_open_handle(
    bench, tmp_path: Path
) -> None:
    """P1: if closing a handle fails while it remains open, power-off must abort."""
    class _StickyCloseSession(_FakeDetectorSession):
        def close(self) -> None:
            self.close_calls += 1
            raise hd.HardwareDriverError("IR_CloseDevice", hd._IR_BUSY, "handle still busy")

    bench.session_factory = lambda pr: _StickyCloseSession(pr)
    driver = DetectorDriver(persistent=True)
    driver.execute_frames(
        _cfg(), tmp_path, ((0x50, b"\x01\x02\x03"),),
        sdk_dll_path=tmp_path / "sdk", power_ready=lambda: True)
    assert driver.cached_session_count() == 1

    entered = False
    with pytest.raises(hd.HardwareDriverError, match="handle still busy"):
        with driver.power_off_fence():
            entered = True
    assert entered is False, "power-off body must never execute when close failed"
    assert driver.cached_session_count() == 1, "still-open handle must not be silently dropped"
    driver.close()


def test_power_off_fence_also_blocks_init_detector(
    bench, tmp_path: Path
) -> None:
    """P1: init_detector() on a fenced driver must refuse before touching SDK/serial."""
    driver = DetectorDriver(persistent=True)
    with driver.power_off_fence():
        with pytest.raises(hd.HardwareReadbackError, match="power-off in progress"):
            driver.init_detector(
                _cfg(
                    profile="profile.jsonc",
                    features="features.jsonc",
                    boot_wait_ms=0,
                    serial_settle_ms=0,
                ),
                tmp_path,
                sdk_dll_path=tmp_path / "sdk",
            )
    assert bench.sessions == []


def test_session_power_off_blocks_first_cc_write_and_init_even_before_driver_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1: session-level power-off fence blocks lazy first driver creation and detector.init."""
    from ir_test_runner.context import RunContext

    entered = threading.Event()
    release = threading.Event()
    created: list[str] = []

    class _BlockingPowerDriver:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        @staticmethod
        def device_kind(_cfg: Any) -> str:
            return "it6332a"

        def set_output(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            entered.set()
            assert release.wait(5.0)
            return {"output_enabled": False, "voltage_v": 0.0, "current_a": 0.0}

    class _SpyDetectorDriver:
        def __init__(self, *, persistent: bool = False) -> None:
            created.append("created")

    (tmp_path / "sdk" / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "sdk" / "bin" / "IR_station.dll").write_bytes(b"\x00")
    station_path = tmp_path / "station.local.json"
    station_path.write_text(
        json.dumps(
            {
                "station_id": "fence-test",
                "sdk_prefix": "sdk",
                "sdk_dll": "sdk/bin/IR_station.dll",
                "power": {"detector": {"kind": "it6332a", "channel": 1}},
                "detector": {"kind": "tc002a", "connection": {"port": "COM_TEST"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        direct_hardware,
        "_driver_module",
        lambda: SimpleNamespace(
            PowerDriver=_BlockingPowerDriver,
            DetectorDriver=_SpyDetectorDriver,
        ),
    )
    session = direct_hardware.DirectHardwareSession(station_path)
    session.mode = "hardware"
    session._power_driver = _BlockingPowerDriver()
    session._power_driver_checked = True
    assert session._detector_driver is None

    errors: list[BaseException] = []

    def _power_off() -> None:
        try:
            session.power_set_output(RunContext(), {"role": "detector", "enabled": False})
        except BaseException as exc:  # pragma: no cover - defensive
            errors.append(exc)

    worker = threading.Thread(target=_power_off, daemon=True)
    worker.start()
    try:
        assert entered.wait(5.0)
        with pytest.raises(RuntimeError, match="正在断电"):
            session.detector_set_gpol(RunContext(), {"voltage_v": 3.3})
        with pytest.raises(RuntimeError, match="正在断电"):
            session.detector_init(RunContext(), {"integration_us": 5000, "frame_hz": 50})
        assert created == [], "no detector driver should be created while powering off"
    finally:
        release.set()
        worker.join(timeout=5.0)
    assert errors == []
