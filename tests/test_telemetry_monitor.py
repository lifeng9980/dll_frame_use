"""Unit tests for the zero-Qt background station telemetry monitor."""
from __future__ import annotations

import ast
import math
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from ir_test_runner.context import RunContext
from ir_test_runner.telemetry_monitor import StationTelemetryMonitor

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "ir_test_runner" / "telemetry_monitor.py"
)


# --------------------------------------------------------------------------- helpers


class FakeSession:
    """Minimal ``DirectHardwareSession`` read API stand-in with call recording."""

    def __init__(self, power: Any = None, dmm: Any = None) -> None:
        self._power = power
        self._dmm = dmm
        self._lock = threading.Lock()
        self.power_read_count = 0
        self.dmm_read_count = 0
        self.power_calls: list[tuple[Any, dict[str, Any]]] = []
        self.dmm_calls: list[tuple[Any, dict[str, Any]]] = []

    def power_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.power_read_count += 1
            index = self.power_read_count
            self.power_calls.append((ctx, dict(params)))
        if callable(self._power):
            return self._power(index, params)
        if isinstance(self._power, dict):
            return dict(self._power)
        return {"output_enabled": True, "voltage_v": 12.0, "current_a": 0.25}

    def dmm_read(self, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.dmm_read_count += 1
            index = self.dmm_read_count
            self.dmm_calls.append((ctx, dict(params)))
        if callable(self._dmm):
            return self._dmm(index, params)
        if isinstance(self._dmm, dict):
            return dict(self._dmm)
        return {"value": 0.001 * index, "unit": "V", "mode": "diode"}


def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.005) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _telemetry_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith("ir-telemetry")]


@pytest.fixture
def monitors():
    """Create monitors, close them afterwards, and require no leaked monitor threads."""
    created: list[StationTelemetryMonitor] = []

    def make(session: Any, **kwargs: Any) -> StationTelemetryMonitor:
        monitor = StationTelemetryMonitor(session, **kwargs)
        created.append(monitor)
        return monitor

    yield make

    for monitor in created:
        monitor.close()
    assert _wait_until(lambda: not _telemetry_threads(), timeout=2.0), _telemetry_threads()


# --------------------------------------------------------------------- zero Qt guard


def test_module_has_zero_qt_imports() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")

    for name in imported:
        top = name.split(".")[0]
        assert top not in {"PySide6", "silx"}, name
        assert not name.startswith("ir_test_designer"), name

    for token in ("PySide6", "silx", "ir_test_designer"):
        assert token not in source

    # Only stdlib + the same runner package may be imported.
    assert "from ir_test_runner.context import RunContext" in source


# ------------------------------------------------------------------------- power poll


def test_power_poll_updates_state_and_is_fresh(monitors) -> None:
    session = FakeSession(power=lambda index, params: {
        "output_enabled": True,
        "voltage_v": 12.5,
        "current_a": 0.35,
    })
    monitor = monitors(session, stale_ms=5000)

    monitor.start_power_poll(interval_s=0.01)
    assert _wait_until(lambda: monitor.snapshot()["power_updated_at"] > 0.0)

    snapshot = monitor.snapshot()
    assert snapshot["detector_on"] is True
    assert snapshot["detector_voltage"] == pytest.approx(12.5)
    assert snapshot["detector_current"] == pytest.approx(0.35)
    assert snapshot["power_error"] == ""
    assert snapshot["power_stale"] is False
    assert snapshot["power_polling"] is True
    assert monitor.is_power_polling() is True
    assert monitor.power_stale is False

    ctx, params = session.power_calls[0]
    assert isinstance(ctx, RunContext)
    assert params == {"resource_id": "res_detector_power"}

    monitor.stop_power_poll()
    assert monitor.is_power_polling() is False


def test_power_stale_transition(monitors) -> None:
    monitor = monitors(FakeSession(), stale_ms=120)
    # No successful read yet -> stale from the start.
    assert monitor.snapshot()["power_stale"] is True

    monitor.start_power_poll(interval_s=0.01)
    assert _wait_until(lambda: monitor.snapshot()["power_updated_at"] > 0.0)
    assert monitor.snapshot()["power_stale"] is False

    monitor.stop_power_poll()
    time.sleep(0.25)
    assert monitor.snapshot()["power_stale"] is True


def test_power_poll_survives_transient_errors(monitors) -> None:
    def power(index: int, params: dict[str, Any]) -> dict[str, Any]:
        if index <= 3:
            raise RuntimeError("电源总线超时")
        return {"output_enabled": True, "voltage_v": 9.0, "current_a": 0.1}

    session = FakeSession(power=power)
    monitor = monitors(session, stale_ms=5000)
    monitor.start_power_poll(interval_s=0.02)

    assert _wait_until(lambda: "电源总线超时" in monitor.snapshot()["power_error"])
    assert monitor.is_power_polling() is True
    assert monitor.snapshot()["power_stale"] is True

    assert _wait_until(lambda: monitor.snapshot()["power_updated_at"] > 0.0)
    assert _wait_until(lambda: monitor.snapshot()["power_error"] == "")
    snapshot = monitor.snapshot()
    assert snapshot["power_stale"] is False
    assert snapshot["detector_voltage"] == pytest.approx(9.0)
    assert snapshot["detector_on"] is True
    assert monitor.is_power_polling() is True


def test_power_poll_persistent_failure_keeps_thread_alive(monitors) -> None:
    def power(index: int, params: dict[str, Any]) -> dict[str, Any]:
        raise OSError("USB 设备已拔出")

    monitor = monitors(FakeSession(power=power), stale_ms=100)
    monitor.start_power_poll(interval_s=0.01)

    assert _wait_until(lambda: "USB 设备已拔出" in monitor.snapshot()["power_error"])
    snapshot = monitor.snapshot()
    assert snapshot["power_stale"] is True
    assert snapshot["detector_on"] is False
    assert monitor.is_power_polling() is True
    # Keep failing for a while; the daemon thread must never die from the exception.
    time.sleep(0.05)
    assert monitor.is_power_polling() is True


def test_power_poll_is_start_idempotent(monitors) -> None:
    session = FakeSession()
    monitor = monitors(session, stale_ms=5000)
    monitor.start_power_poll(interval_s=0.01)
    monitor.start_power_poll(interval_s=0.01)

    assert _wait_until(lambda: monitor.snapshot()["power_updated_at"] > 0.0)
    assert sum(t.name == "ir-telemetry-power" for t in _telemetry_threads()) == 1
    monitor.stop_power_poll()
    monitor.stop_power_poll()
    assert monitor.is_power_polling() is False


def test_power_on_update_callback(monitors) -> None:
    updates: list[dict[str, Any]] = []
    monitor = monitors(FakeSession(), stale_ms=5000)
    monitor.start_power_poll(interval_s=0.01, on_update=updates.append)

    assert _wait_until(lambda: len(updates) >= 2)
    assert updates[-1]["detector_on"] is True
    assert updates[-1]["detector_voltage"] == pytest.approx(12.0)
    assert "power_stale" in updates[-1]


def test_power_callback_exception_does_not_kill_thread(monitors) -> None:
    def broken(payload: dict[str, Any]) -> None:
        raise RuntimeError("回调崩溃")

    monitor = monitors(FakeSession(), stale_ms=5000)
    monitor.start_power_poll(interval_s=0.01, on_update=broken)

    assert _wait_until(lambda: monitor.snapshot()["power_updated_at"] > 0.0)
    time.sleep(0.05)
    assert monitor.is_power_polling() is True
    assert monitor.snapshot()["power_error"] == ""


# -------------------------------------------------------------------------- dmm trend


def test_dmm_trend_records_finite_samples(monitors) -> None:
    received: list[dict[str, Any]] = []
    session = FakeSession(dmm=lambda index, params: {
        "value": 0.01 * index,
        "unit": "V",
        "mode": "diode",
    })
    monitor = monitors(session)
    monitor.start_dmm_trend(mode="diode", interval_s=0.005, on_sample=received.append)

    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 3)
    snapshot = monitor.snapshot()
    assert snapshot["dmm_mode"] == "diode"
    assert snapshot["dmm_unit"] == "V"
    assert snapshot["dmm_running"] is True
    assert snapshot["dmm_error"] == ""
    assert monitor.is_dmm_running() is True
    assert all(math.isfinite(value) for value in snapshot["dmm_history"])
    assert snapshot["dmm_voltage"] == pytest.approx(0.01 * snapshot["dmm_sample_count"])
    assert received[-1]["value"] == pytest.approx(snapshot["dmm_voltage"])
    assert received[-1]["mode"] == "diode"
    assert received[-1]["unit"] == "V"

    ctx, params = session.dmm_calls[0]
    assert isinstance(ctx, RunContext)
    assert params == {"resource_id": "res_dmm", "mode": "diode"}

    monitor.stop_dmm_trend()
    assert monitor.is_dmm_running() is False


def test_dmm_ring_buffer_is_bounded(monitors) -> None:
    recorded: list[float] = []
    session = FakeSession(dmm=lambda index, params: {"value": float(index), "unit": "V"})
    monitor = monitors(session, dmm_maxlen=5)
    monitor.start_dmm_trend(mode="diode", interval_s=0.005, on_sample=lambda s: recorded.append(s["value"]))

    assert _wait_until(lambda: len(recorded) >= 20)
    monitor.stop_dmm_trend()

    snapshot = monitor.snapshot()
    assert monitor.dmm_history.maxlen == 5
    assert len(snapshot["dmm_history"]) == 5
    assert snapshot["dmm_history"] == recorded[-5:]
    assert snapshot["dmm_sample_count"] >= 20
    assert snapshot["dmm_history"][-1] == pytest.approx(float(recorded[-1]))


def test_dmm_ignores_non_finite_values(monitors) -> None:
    sequence = [float("nan"), float("inf"), -float("inf"), math.nan, 0.7, 0.8]
    received: list[float] = []

    def dmm(index: int, params: dict[str, Any]) -> dict[str, Any]:
        position = min(index - 1, len(sequence) - 1)
        return {"value": sequence[position], "unit": "V", "mode": "diode"}

    monitor = monitors(FakeSession(dmm=dmm))
    monitor.start_dmm_trend(mode="diode", interval_s=0.005, on_sample=lambda s: received.append(s["value"]))

    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 2)
    monitor.stop_dmm_trend()

    snapshot = monitor.snapshot()
    assert snapshot["dmm_history"] == pytest.approx([0.7, 0.8])
    assert snapshot["dmm_sample_count"] == 2
    assert snapshot["dmm_voltage"] == pytest.approx(0.8)
    assert received == pytest.approx([0.7, 0.8])
    assert all(math.isfinite(value) for value in snapshot["dmm_history"])


def test_dmm_survives_transient_errors(monitors) -> None:
    def dmm(index: int, params: dict[str, Any]) -> dict[str, Any]:
        if index <= 2:
            raise TimeoutError("DMM 超时")
        return {"value": 1.0 + index, "unit": "V", "mode": "diode"}

    session = FakeSession(dmm=dmm)
    monitor = monitors(session)
    monitor.start_dmm_trend(mode="diode", interval_s=0.02)

    assert _wait_until(lambda: "DMM 超时" in monitor.snapshot()["dmm_error"])
    assert monitor.is_dmm_running() is True
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 2)
    assert _wait_until(lambda: monitor.snapshot()["dmm_error"] == "")
    snapshot = monitor.snapshot()
    assert snapshot["dmm_running"] is True
    assert all(math.isfinite(value) for value in snapshot["dmm_history"])


def test_dmm_trend_is_independent_of_power_poll(monitors) -> None:
    monitor = monitors(FakeSession(), stale_ms=50)
    monitor.start_power_poll(interval_s=0.01)
    monitor.start_dmm_trend(mode="diode", interval_s=0.01)
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 2)

    monitor.stop_power_poll()
    before = monitor.snapshot()["dmm_sample_count"]
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] > before)
    assert monitor.is_power_polling() is False
    assert monitor.is_dmm_running() is True

    # A power failure (stale / error) must not disturb the curve either.
    monitor.start_power_poll(interval_s=0.01)
    monitor.stop_power_poll()
    after = monitor.snapshot()["dmm_sample_count"]
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] > after)
    assert monitor.is_dmm_running() is True


def test_dmm_callback_runs_outside_lock(monitors) -> None:
    seen: list[int] = []

    monitor_holder: list[StationTelemetryMonitor] = []

    def on_sample(sample: dict[str, Any]) -> None:
        monitor = monitor_holder[0]
        snapshot = monitor.snapshot()  # would deadlock if called under the monitor lock
        seen.append(snapshot["dmm_sample_count"])
        monitor.stop_dmm_trend()  # must not deadlock on itself either
        assert sample["value"] == pytest.approx(snapshot["dmm_voltage"])

    monitor = monitors(FakeSession())
    monitor_holder.append(monitor)
    monitor.start_dmm_trend(mode="diode", interval_s=0.01, on_sample=on_sample)

    assert _wait_until(lambda: len(seen) >= 1)
    assert _wait_until(lambda: monitor.is_dmm_running() is False)
    assert seen[0] >= 1


def test_clear_dmm_history(monitors) -> None:
    monitor = monitors(FakeSession())
    monitor.start_dmm_trend(mode="diode", interval_s=0.005)
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 3)
    monitor.stop_dmm_trend()

    monitor.clear_dmm_history()
    snapshot = monitor.snapshot()
    assert snapshot["dmm_history"] == []
    assert snapshot["dmm_sample_count"] == 0

    monitor.start_dmm_trend(mode="diode", interval_s=0.005)
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 2)
    monitor.stop_dmm_trend()
    assert len(monitor.snapshot()["dmm_history"]) >= 2


# ---------------------------------------------------------------- snapshot / close


def test_snapshot_returns_defensive_copy(monitors) -> None:
    monitor = monitors(FakeSession(dmm={"value": 0.5, "unit": "V"}))
    monitor.start_dmm_trend(mode="diode", interval_s=0.005)
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 1)
    monitor.stop_dmm_trend()

    snapshot = monitor.snapshot()
    assert isinstance(snapshot["dmm_history"], list)
    expected = list(snapshot["dmm_history"])
    snapshot["dmm_history"].clear()
    snapshot["detector_on"] = "mutated"
    snapshot["power_error"] = "mutated"

    fresh = monitor.snapshot()
    assert fresh["dmm_history"] == expected
    assert fresh["detector_on"] is False
    assert fresh["power_error"] == ""
    assert "dmm_voltage" in fresh and "power_stale" in fresh


def test_close_is_idempotent_and_leaves_no_threads(monitors) -> None:
    session = FakeSession()
    monitor = monitors(session, stale_ms=1000, dmm_maxlen=50)
    monitor.start_power_poll(interval_s=0.002)
    monitor.start_dmm_trend(mode="dcv", interval_s=0.002)
    assert _wait_until(lambda: monitor.snapshot()["power_updated_at"] > 0.0)
    assert _wait_until(lambda: monitor.snapshot()["dmm_sample_count"] >= 1)

    monitor.close()
    monitor.close()
    monitor.stop_power_poll()
    monitor.stop_dmm_trend()

    snapshot = monitor.snapshot()
    assert snapshot["power_polling"] is False
    assert snapshot["dmm_running"] is False
    assert monitor.is_power_polling() is False
    assert monitor.is_dmm_running() is False
    assert _telemetry_threads() == []


def test_concurrent_poll_trend_snapshot_and_close(monitors) -> None:
    session = FakeSession()
    monitor = monitors(session, stale_ms=1000, dmm_maxlen=32)
    monitor.start_power_poll(interval_s=0.002)
    monitor.start_dmm_trend(mode="diode", interval_s=0.002)

    failures: list[BaseException] = []
    stop_reading = threading.Event()

    def reader() -> None:
        try:
            while not stop_reading.is_set():
                snapshot = monitor.snapshot()
                assert isinstance(snapshot["dmm_history"], list)
                assert len(snapshot["dmm_history"]) <= 32
                assert all(math.isfinite(value) for value in snapshot["dmm_history"])
                time.sleep(0.001)
        except BaseException as exc:  # pragma: no cover - failure path
            failures.append(exc)

    readers = [threading.Thread(target=reader, name="ir-telemetry-reader") for _ in range(3)]
    for thread in readers:
        thread.start()
    time.sleep(0.2)

    monitor.close()
    monitor.close()
    stop_reading.set()
    for thread in readers:
        thread.join(2.0)

    assert failures == []
    assert all(not thread.is_alive() for thread in readers)
    assert _telemetry_threads() == []
    snapshot = monitor.snapshot()
    assert snapshot["dmm_sample_count"] >= 1
    assert snapshot["power_stale"] is False


def test_close_before_start_is_safe(monitors) -> None:
    monitor = monitors(FakeSession())
    monitor.close()
    monitor.close()
    snapshot = monitor.snapshot()
    assert snapshot["power_stale"] is True
    assert snapshot["dmm_history"] == []
    assert snapshot["dmm_sample_count"] == 0
