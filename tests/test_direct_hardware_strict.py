"""Direct-hardware foundation regressions (mocked drivers, no real hardware).

Locks the safety contract of ``DirectHardwareSession``:

* real mode **never** degrades to simulation (stand-alone simulation still works);
* the legacy frozen bridge never writes V/I for DP100 / UDP6730 switch-only kinds;
* a failed detector power-off fence is a ``CriticalFaultError`` and the fence counter is
  always released (断电栅栏不泄漏);
* ``power_status`` is read-only and never powers a channel on;
* a stale ``batch_ref`` is never re-collected by ``analysis.noise3d``;
* ``flow.countdown`` has no 60 s truncation and honours the injectable clock;
* warning: no test here opens a serial port, VISA resource or the SDK DLL.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ir_test_runner import direct_hardware
from ir_test_runner.context import CriticalFaultError, RunContext


def _write_station(root: Path, **extra: Any) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    document: dict[str, Any] = {
        "station_id": "strict-demo",
        "sdk_prefix": "missing/IR_station.dll",
        "power": {"device": "it6332a", "channel": 1, "voltage_v": 5.0},
        "blackbody": {"kind": "pcn7-lt"},
        "capture": {"name": "FX3", "backend": "fx3", "prefix": "fx3"},
        "detector": {"kind": "tc002a"},
    }
    document.update(extra)
    path = root / "station.local.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not reached in time")


class ManualClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


# --------------------------------------------------------------------------- strict mode


def test_explicit_real_station_aborts_instead_of_simulation(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        direct_hardware.DirectHardwareSession(missing, simulation=False)

    broken = tmp_path / "broken.local.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        direct_hardware.DirectHardwareSession(broken)

    invalid = tmp_path / "invalid.local.json"
    invalid.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        direct_hardware.DirectHardwareSession(invalid)

    # Explicit simulation is still honoured (and keeps the diagnostic).
    forced = direct_hardware.DirectHardwareSession(broken, simulation=True)
    assert forced.mode == "simulation" and forced.strict_hardware is False
    assert "broken.local.json" in forced.load_error


def test_real_mode_refuses_power_simulation_fallback_and_keeps_mode(tmp_path: Path) -> None:
    station = _write_station(tmp_path)
    session = direct_hardware.DirectHardwareSession(station)
    assert session.mode == "hardware" and session.strict_hardware is True

    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        session.handlers()["power.set_output"](RunContext(), {"enabled": True, "voltage_v": 5.0})
    # A refused real run must not silently become a simulation session.
    assert session.mode == "hardware"
    assert "真实模式禁止仿真降级" in session.load_error


def test_real_mode_refuses_capture_and_blackbody_fallbacks(tmp_path: Path) -> None:
    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    with pytest.raises(RuntimeError):
        session.capture_acquire_batch(RunContext(), {"frames": 2, "discard": 0})
    assert session.mode == "hardware"  # no silent simulation fallback
    with pytest.raises(RuntimeError):
        session.capture_open(RunContext(), {})
    assert session.mode == "hardware"
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        session.blackbody_wait_stable(RunContext(), {"target_c": 30.0})
    with pytest.raises(RuntimeError):
        session.detector_init(RunContext(), {})
    assert session.mode == "hardware"


def test_standalone_simulation_is_still_fully_simulated() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    assert session.mode == "simulation" and session.strict_hardware is False
    ctx = RunContext()

    assert session.handlers()["power.set_output"](ctx, {"enabled": True, "voltage_v": 5.0})[
        "output_enabled"
    ] is True
    batch = session.capture_acquire_batch(ctx, {"frames": 4, "discard": 0})
    assert batch["shape"] == [4, 48, 64]
    noise = session.analysis_noise3d(ctx, {"batch_ref": batch["batch_ref"]})
    assert noise["batch_ref"] == batch["batch_ref"]
    assert session.dmm_read(ctx, {"mode": "dcv"})["valid"] is True
    assert session.blackbody_wait_stable(ctx, {"target_c": 33.0})["stable"] is True


# ------------------------------------------------------------------ legacy output-only bridge


class _FakePowerAbi:
    def __init__(self) -> None:
        self.setpoints: list[tuple[int, float, float]] = []
        self.outputs: list[tuple[int, int]] = []

    def _fill(self, reading: Any) -> None:
        reading.output_enabled = 1
        reading.measured_v = 4.98
        reading.measured_a = 0.42

    def IR_SetPowerChannel(self, _handle, channel, voltage, current, reading, _err, _size):
        self.setpoints.append((int(channel), float(voltage), float(current)))
        self._fill(reading._obj)
        return 0

    def IR_SetPowerOutput(self, _handle, channel, enabled, reading, _err, _size):
        self.outputs.append((int(channel), int(enabled)))
        self._fill(reading._obj)
        return 0


def _legacy_bridge(kind: str) -> tuple[Any, _FakePowerAbi]:
    sdk = object.__new__(direct_hardware._IrStationSdk)
    sdk.abi = _FakePowerAbi()
    sdk.station = {"power": {"device": kind, "connection": {}}}
    sdk._enabled = {}
    sdk._run_opened = lambda _section, _default, action: action(0x77)  # type: ignore[method-assign]
    return sdk, sdk.abi


@pytest.mark.parametrize("kind", ["udp6730", "external-power"])
def test_legacy_bridge_never_writes_setpoints_for_output_only_kinds(kind: str) -> None:
    sdk, abi = _legacy_bridge(kind)
    result = sdk.power_set_output(1, True, 5.0, 1.0)
    assert abi.setpoints == []  # DP100/UDP6730-style bridge: switch only
    assert abi.outputs == [(1, 1)]
    assert result["output_enabled"] is True


def test_legacy_bridge_writes_it6332a_setpoints_and_reads_without_setpoints() -> None:
    sdk, abi = _legacy_bridge("it6332a")
    sdk.power_set_output(2, True, 12.0, 2.0)
    assert abi.setpoints == [(2, 12.0, 2.0)]

    abi.setpoints.clear()
    sdk.power_read(2)
    assert abi.setpoints == []  # a read must never re-send V/I


# ---------------------------------------------------------------------- power status / fence


class _ReadOnlyDriver:
    device_kind = staticmethod(lambda _cfg: "it6332a")

    def __init__(self) -> None:
        self.reads: list[tuple[dict, int]] = []
        self.set_outputs: list[dict] = []

    def read(self, _config: dict, channel: int) -> SimpleNamespace:
        self.reads.append(({}, channel))
        return SimpleNamespace(voltage_v=5.01, current_a=0.4, output_enabled=False)

    def set_output(self, _config: dict, _channel: int, **kwargs: Any) -> dict:
        self.set_outputs.append(dict(kwargs))
        return {"voltage_v": 5.0, "current_a": 0.4, "output_enabled": bool(kwargs.get("enabled"))}


def test_power_status_is_read_only_and_never_powers_on(tmp_path: Path) -> None:
    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    driver = _ReadOnlyDriver()
    session._ensure_power_driver = lambda: driver  # type: ignore[method-assign]

    status = session.power_status({"channel": 1})
    assert status["source"] == "driver"
    assert status["output_enabled"] is False and status["enabled"] is False
    assert status["voltage_v"] == pytest.approx(5.01)
    assert driver.reads and driver.set_outputs == []  # only a pure read happened


def test_power_status_never_touches_the_legacy_bridge(tmp_path: Path) -> None:
    """Long-test read-only confirmation must not use legacy ``IR_SetPowerOutput``."""
    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    session._power_legacy = True
    calls: list[str] = []

    class _LegacyBridge:
        def power_read(self, _channel: int) -> dict:
            calls.append("power_read")
            return {}

        def power_set_output(self, *_args: Any) -> dict:
            calls.append("power_set_output")
            return {}

    session._ensure_power_driver = lambda: _LegacyBridge()  # type: ignore[method-assign]
    status = session.power_status({"channel": 1})
    assert status["source"] == "cache"
    assert calls == []  # no read, no output switch, fake ABI output writes would be 0


def test_power_status_simulation_uses_cache_without_writes() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    ctx = RunContext()
    session.power_set_output(ctx, {"enabled": False})
    status = session.power_status({"channel": 1})
    assert status["source"] == "cache"
    assert status["enabled"] is False
    # No incidental state change: a later status stays off.
    assert session.power_status({"channel": 1})["enabled"] is False


class _FailingPowerDriver:
    device_kind = staticmethod(lambda _cfg: "it6332a")

    def set_output(self, _config: dict, _channel: int, **_kwargs: Any) -> dict:
        raise RuntimeError("bridge refused the power-off")

    def read(self, _config: dict, _channel: int) -> Any:  # pragma: no cover - unused
        raise AssertionError("read must not be reached")


class _FenceRaises:
    def power_off_fence(self) -> Any:
        raise RuntimeError("serial handle busy")

    def close(self) -> None:
        pass


def test_detector_power_off_failure_is_critical_and_releases_the_fence(tmp_path: Path) -> None:
    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    session._ensure_power_driver = lambda: _FailingPowerDriver()  # type: ignore[method-assign]
    with pytest.raises(CriticalFaultError, match="探测器断电失败"):
        session.power_set_output(RunContext(), {"enabled": False, "role": "detector"})
    assert session._detector_power_off_fences == 0
    assert session._detector_active_ops == 0


def test_detector_power_off_fence_setup_failure_is_critical_and_released(tmp_path: Path) -> None:
    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    session._detector_driver = _FenceRaises()
    session._ensure_power_driver = lambda: _FailingPowerDriver()  # type: ignore[method-assign]
    with pytest.raises(CriticalFaultError, match="探测器断电失败"):
        session.power_set_output(RunContext(), {"enabled": False, "role": "detector"})
    assert session._detector_power_off_fences == 0


# --------------------------------------------------------------------------- stale batch ref


def test_stale_batch_reference_is_never_recollected() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    ctx = RunContext()
    batch = session.capture_acquire_batch(ctx, {"frames": 4, "discard": 0})
    assert len(session._batches) == 1

    with pytest.raises(RuntimeError, match="旧批引用不重采"):
        session.analysis_noise3d(ctx, {"batch_ref": "batch_stale0000"})
    assert len(session._batches) == 1  # no fresh acquisition replaced the old reference

    fresh = direct_hardware.DirectHardwareSession(None)
    with pytest.raises(RuntimeError, match="尚未采集 RAW 批次"):
        fresh.analysis_noise3d(RunContext(), {})
    assert fresh._batches == {}
    assert batch["batch_ref"] in session._batches


# --------------------------------------------------------------------------- drift wiring


def test_instrument_modules_refuse_fake_real_hardware(tmp_path: Path) -> None:
    """blackbody.command / chamber.command / detector CC must not fake a real device."""
    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    ctx = RunContext()
    handlers = session.handlers()

    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        handlers["blackbody.command"](ctx, {"operation": "set_abs_temp", "target_c": 33.0})
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        handlers["blackbody.command"](ctx, {"operation": "read_abs_temp"})
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        handlers["chamber.command"](ctx, {"operation": "set_temp", "target_c": 20.0})

    # A hardware session whose DetectorDriver could not load must refuse CC writes
    # instead of writing the shadow profile and reporting a fake ACK.
    session._detector_checked = True
    session._detector_driver = None
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        handlers["detector.set_integration_time"](ctx, {"integration_us": 5000, "frame_hz": 50})
    with pytest.raises(RuntimeError, match="真实模式禁止仿真降级"):
        handlers["detector.set_config_field"](ctx, {"field_id": "ITR", "value": "1"})
    assert session.detector_shadow_state()["last_cc_cmd"] == ""


def test_unknown_power_kind_never_receives_a_voltage_or_current_setpoint(tmp_path: Path) -> None:
    """A broken/unreadable device_kind must fail closed (no switch, no V/I write)."""

    class BrokenKindDriver:
        device_kind = staticmethod(
            lambda _cfg: (_ for _ in ()).throw(ValueError("kind unreadable"))
        )

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def set_output(self, _cfg: dict, _channel: int, **kwargs: Any) -> dict:
            self.calls.append(dict(kwargs))
            return {
                "output_enabled": True,
                "voltage_v": 5.0,
                "current_a": 0.4,
                "setpoint_v": 5.0,
                "current_limit_a": 0.8,
            }

        def read(self, _cfg: dict, _channel: int) -> dict:  # pragma: no cover - unused
            return {}

    session = direct_hardware.DirectHardwareSession(_write_station(tmp_path))
    driver = BrokenKindDriver()
    session._power_driver = driver
    session._power_driver_checked = True
    session._power_legacy = False
    with pytest.raises((RuntimeError, ValueError), match="型号|识别|未知"):
        session.power_set_output(
            RunContext(), {"enabled": True, "voltage_v": 15.0, "current_limit_a": 3.0}
        )
    assert driver.calls == []


def test_drift_modules_are_registered_and_wired_into_session_handlers() -> None:
    from ir_test_runner.direct_hardware import create_runner_registry
    from ir_test_runner.drift_modules import DRIFT_MODULE_IDS

    registry = create_runner_registry()
    assert all(registry.has(module_id) for module_id in DRIFT_MODULE_IDS)

    session = direct_hardware.DirectHardwareSession(None)
    handlers = session.handlers()
    assert all(module_id in handlers for module_id in DRIFT_MODULE_IDS)


def test_flow_countdown_has_no_60s_truncation_and_uses_the_injected_clock() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    clock = ManualClock()
    ctx = RunContext(clock=clock)
    duration_ms = 5 * 3600 * 1000  # 5 h: the old implementation silently capped at 60 s
    result: dict = {}

    def _run() -> None:
        result.update(session.flow_countdown(ctx, {"duration_ms": duration_ms}))

    worker = threading.Thread(target=_run)
    worker.start()
    time.sleep(0.05)
    assert result == {}  # still waiting: the full duration is honoured

    clock.value = duration_ms / 1000.0
    ctx.wake()
    worker.join(2)
    assert result["waited_ms"] == duration_ms
    assert result["elapsed_ms"] == duration_ms
    assert result["cancelled"] is False


def test_flow_countdown_parks_on_pause_and_resumes_to_the_same_deadline() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    clock = ManualClock()
    ctx = RunContext(clock=clock)
    result: dict = {}

    def _run() -> None:
        result.update(session.flow_countdown(ctx, {"duration_ms": 600000}))

    worker = threading.Thread(target=_run)
    worker.start()
    time.sleep(0.05)
    ctx.request_pause("operator")
    _wait_until(lambda: ctx.is_paused)
    assert worker.is_alive() and result == {}  # truly parked, not completed early

    # Resume after 203 ms of physical (virtual) time: the deadline is NOT restarted.
    clock.value = 0.203
    ctx.resume()
    time.sleep(0.05)
    assert worker.is_alive() and result == {}

    clock.value = 600.0
    ctx.wake()
    worker.join(2)
    assert result["cancelled"] is False
    assert result["paused"] is True
    assert result["waited_ms"] == 600000
    assert result["elapsed_ms"] == 600000


def test_flow_countdown_cancel_while_paused_wins() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    ctx = RunContext()
    result: dict = {}
    worker = threading.Thread(
        target=lambda: result.update(session.flow_countdown(ctx, {"duration_ms": 600000}))
    )
    worker.start()
    time.sleep(0.05)
    ctx.request_pause("operator")
    _wait_until(lambda: ctx.is_paused)
    ctx.request_cancel()
    worker.join(2)
    assert result["cancelled"] is True
    assert result["waited_ms"] < 600000  # honest elapsed, no fake full duration


def test_flow_countdown_wakes_on_cancel() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    ctx = RunContext()
    result: dict = {}
    worker = threading.Thread(
        target=lambda: result.update(session.flow_countdown(ctx, {"duration_ms": 600000}))
    )
    worker.start()
    time.sleep(0.05)
    ctx.request_cancel()
    worker.join(2)
    assert result["cancelled"] is True


# ------------------------------------------------------------ PR1 power routing safety


def _write_power_station(root: Path, document: dict[str, Any]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "station.local.json"
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class _RecordingPowerDriver:
    device_kind = staticmethod(
        lambda cfg: str(cfg.get("kind") or "").strip().lower()
    )

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.closed = 0

    def set_output(self, device_cfg: dict[str, Any], channel: int, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"config": dict(device_cfg), "channel": channel, "kwargs": dict(kwargs)})
        enabled = bool(kwargs.get("enabled"))
        return {
            "output_enabled": enabled,
            "voltage_v": 5.0 if enabled else 0.0,
            "current_a": 0.4 if enabled else 0.0,
            "setpoint_v": kwargs.get("voltage_v"),
            "current_limit_a": kwargs.get("current_limit_a"),
        }

    def read(self, device_cfg: dict[str, Any], channel: int) -> dict[str, Any]:
        self.reads.append({"config": dict(device_cfg), "channel": channel})
        return {
            "output_enabled": False,
            "voltage_v": 0.0,
            "current_a": 0.0,
            "setpoint_v": None,
            "current_limit_a": None,
        }

    def close(self) -> None:
        self.closed += 1


def _hardware_power_session(tmp_path: Path, document: dict[str, Any], driver: Any) -> Any:
    station = _write_power_station(tmp_path, document)
    session = direct_hardware.DirectHardwareSession(station)
    session._power_driver = driver
    session._power_driver_checked = True
    session._power_legacy = False
    return session


def _two_role_station() -> dict[str, Any]:
    return {
        "station_id": "pr1-routing",
        "devices": {
            "bench_it": {"kind": "it6332a", "connection": {"visa": "USB0::TEST::INSTR"}},
            "det_udp": {"kind": "udp6730", "connection": {"host": "192.0.2.10", "port": 502}},
            "cool_dp": {
                "kind": "dp100",
                "connection": {
                    "driver_path": "drivers/dp100_bridge.dll",
                    "driver_id": "dp100",
                    "driver_config": {
                        "dll_path": "drivers/dp100_bridge.dll",
                        "serial": "DP100-1",
                        "timeout_ms": 3000,
                    },
                },
            },
        },
        "power": {
            "detector": {"device_id": "bench_it", "channel": 2},
            "cooler": {"device_id": "bench_it", "channel": 3},
        },
        "detector": {
            "kind": "tc002a",
            "power": {"device_id": "bench_it", "channel": 2},
        },
    }


def test_power_roles_route_to_station_channels_and_resolved_device(tmp_path: Path) -> None:
    driver = _RecordingPowerDriver()
    session = _hardware_power_session(tmp_path, _two_role_station(), driver)
    ctx = RunContext()

    session.power_set_output(
        ctx,
        {"resource_id": "res_detector_power", "enabled": True, "voltage_v": 5.0, "current_limit_a": 0.8},
    )
    session.power_set_output(
        ctx,
        {"resource_id": "res_cooler_power", "enabled": True, "voltage_v": 12.0, "current_limit_a": 2.0},
    )

    assert [call["channel"] for call in driver.calls] == [2, 3]
    detector_call, cooler_call = driver.calls
    assert detector_call["config"]["device_id"] == "bench_it"
    assert detector_call["config"]["kind"] == "it6332a"
    assert detector_call["config"]["connection"] == {"visa": "USB0::TEST::INSTR"}
    assert cooler_call["config"]["device_id"] == "bench_it"
    assert cooler_call["config"]["role"] == "cooler"


def test_explicit_channel_conflicting_with_station_purpose_is_rejected(tmp_path: Path) -> None:
    driver = _RecordingPowerDriver()
    session = _hardware_power_session(tmp_path, _two_role_station(), driver)

    with pytest.raises((RuntimeError, ValueError), match="通道|冲突"):
        session.power_set_output(
            RunContext(),
            {"resource_id": "res_detector_power", "channel": 1, "enabled": True},
        )
    assert driver.calls == []


def test_two_devices_on_channel_one_keep_independent_power_state(tmp_path: Path) -> None:
    document = {
        "station_id": "two-ch1",
        "devices": {
            "det_udp": {"kind": "udp6730", "connection": {"host": "192.0.2.10", "port": 502}},
            "cool_dp": {
                "kind": "dp100",
                "connection": {
                    "driver_path": "drivers/dp100_bridge.dll",
                    "driver_id": "dp100",
                    "driver_config": {
                        "dll_path": "drivers/dp100_bridge.dll",
                        "serial": "DP100-1",
                        "timeout_ms": 3000,
                    },
                },
            },
        },
        "power": {
            "detector": {"device_id": "det_udp", "channel": 1},
            "cooler": {"device_id": "cool_dp", "channel": 1},
        },
        "detector": {"kind": "tc002a"},
    }
    station = _write_power_station(tmp_path, document)
    session = direct_hardware.DirectHardwareSession(station, simulation=True)
    ctx = RunContext()

    session.power_set_output(ctx, {"resource_id": "res_detector_power", "enabled": True, "voltage_v": 5.0})
    session.power_set_output(ctx, {"resource_id": "res_cooler_power", "enabled": True, "voltage_v": 12.0})

    detector_status = session.power_status({"resource_id": "res_detector_power"})
    cooler_status = session.power_status({"resource_id": "res_cooler_power"})
    assert detector_status["enabled"] is True
    assert cooler_status["enabled"] is True
    assert detector_status["setpoint_v"] == pytest.approx(5.0)
    assert cooler_status["setpoint_v"] == pytest.approx(12.0)

    session.power_set_output(ctx, {"resource_id": "res_cooler_power", "enabled": False})
    assert session.power_status({"resource_id": "res_detector_power"})["enabled"] is True
    assert session.power_status({"resource_id": "res_cooler_power"})["enabled"] is False


def test_it6332a_without_explicit_setpoint_pair_never_writes_voltage_or_current(tmp_path: Path) -> None:
    document = _two_role_station()
    driver = _RecordingPowerDriver()
    session = _hardware_power_session(tmp_path, document, driver)

    session.power_set_output(RunContext(), {"resource_id": "res_detector_power", "enabled": True})
    assert driver.calls[0]["kwargs"] == {"enabled": True}

    with pytest.raises((RuntimeError, ValueError), match="voltage_v|current_limit_a|同时"):
        session.power_set_output(
            RunContext(),
            {"resource_id": "res_detector_power", "enabled": True, "voltage_v": 5.0},
        )
    assert len(driver.calls) == 1


def test_unknown_power_kind_is_rejected_instead_of_switched_blindly(tmp_path: Path) -> None:
    class BrokenKindDriver(_RecordingPowerDriver):
        device_kind = staticmethod(
            lambda _cfg: (_ for _ in ()).throw(ValueError("kind unreadable"))
        )

    driver = BrokenKindDriver()
    session = _hardware_power_session(tmp_path, _two_role_station(), driver)

    with pytest.raises((RuntimeError, ValueError), match="型号|识别|未知"):
        session.power_set_output(
            RunContext(),
            {"resource_id": "res_detector_power", "enabled": True, "voltage_v": 5.0, "current_limit_a": 0.8},
        )
    assert driver.calls == []


def test_station_override_power_remap_rejects_unknown_state_and_active_op(tmp_path: Path) -> None:
    driver = _RecordingPowerDriver()
    session = _hardware_power_session(tmp_path, _two_role_station(), driver)

    # A brand-new hardware session has no audited supply state: refuse a remap.
    with pytest.raises(RuntimeError, match="状态|带电|未知|拒绝"):
        session.apply_station_overrides(
            {
                "power_devices": {
                    "new_it": {"kind": "it6332a", "connection": {"visa": "USB0::NEW::INSTR"}}
                },
                "power_roles": {"detector": {"device_id": "new_it", "channel": 1}},
            }
        )
    assert session.station["power"]["detector"]["device_id"] == "bench_it"

    # Once the current output state is explicitly known/off, remap succeeds, releases the
    # old handle and never reuses the old power cache or writes any output.
    session.power_set_output(RunContext(), {"resource_id": "res_detector_power", "enabled": False})
    session.power_set_output(RunContext(), {"resource_id": "res_cooler_power", "enabled": False})
    calls_before = len(driver.calls)
    session.apply_station_overrides(
        {
            "power_devices": {
                "new_it": {"kind": "it6332a", "connection": {"visa": "USB0::NEW::INSTR"}}
            },
            "power_roles": {
                "detector": {"device_id": "new_it", "channel": 1},
                "cooler": None,
            },
        }
    )
    assert driver.calls[calls_before:] == []
    assert driver.closed == 1
    assert session.station["power"]["detector"]["device_id"] == "new_it"
    assert session._power == {}

    # Active op blocks a remap in flight.
    entered = threading.Event()
    release = threading.Event()

    class BlockingDriver(_RecordingPowerDriver):
        def set_output(self, device_cfg: dict[str, Any], channel: int, **kwargs: Any) -> dict[str, Any]:
            entered.set()
            release.wait(2.0)
            return super().set_output(device_cfg, channel, **kwargs)

    blocking = BlockingDriver()
    session._power_driver = blocking
    session._power_driver_checked = True
    worker = threading.Thread(
        target=lambda: session.power_set_output(
            RunContext(), {"resource_id": "res_detector_power", "enabled": True}
        )
    )
    worker.start()
    try:
        assert entered.wait(2.0)
        with pytest.raises(RuntimeError, match="执行|活动|重映射|拒绝"):
            session.apply_station_overrides({"detector_port": "COM9"})
    finally:
        release.set()
        worker.join(2.0)
    assert blocking.calls


@pytest.mark.parametrize("action", ["power_set_output", "power_read", "power_status"])
def test_station_cannot_change_between_power_resolution_and_io(tmp_path, monkeypatch, action):
    driver = _RecordingPowerDriver()
    session = _hardware_power_session(tmp_path, _two_role_station(), driver)
    original = session._resolve_power_target
    checked = []

    def resolve(params):
        result = original(params)
        with pytest.raises(RuntimeError, match="电源操作正在执行"):
            session.apply_station_overrides({"detector_port": "FAKE"})
        checked.append(True)
        return result

    monkeypatch.setattr(session, "_resolve_power_target", resolve)
    params = {"resource_id": "res_detector_power", "enabled": True}
    if action == "power_status":
        session.power_status(params)
    else:
        getattr(session, action)(RunContext(), params)
    assert checked


def test_failed_switch_cannot_certify_supply_off_for_remap(tmp_path):
    class Opposite(_RecordingPowerDriver):
        def set_output(self, device_cfg, channel, **kwargs):
            return {"output_enabled": not kwargs["enabled"]}

    session = _hardware_power_session(tmp_path, _two_role_station(), Opposite())
    from ir_test_runner.context import CriticalFaultError
    with pytest.raises(CriticalFaultError):
        session.power_set_output(RunContext(), {"resource_id": "res_detector_power", "enabled": False})
    with pytest.raises(RuntimeError, match="状态未知|仍处于使能"):
        session.apply_station_overrides({"power_roles": {"detector": {"device_id": "bench_it", "channel": 1}}})
