"""D1 safety/resilience tests for the BenchHub device workers and bounded shutdown drain.

The hub runs against a fake bench so a crashing safety task and a stuck cleanup queue are
exercised without touching any instrument.  Every test asserts that the worker thread stays
alive (or that ``close()`` returns) instead of hanging the process.
"""
import contextlib
import json
import time
import tempfile
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
import sys

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

from bench_hub import BenchHub, HubError  # noqa: E402


def _config(*, with_roles=False):
    config = {
        "devices": {
            "power": {
                "driver": "it6332a",
                "shared": True,
                "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 1, "timeout_ms": 250},
            },
        },
    }
    if with_roles:
        config["roles"] = {
            "detector_power": {"device": "power", "channel": 1},
            "cooler_power": {"device": "power", "channel": 2},
        }
    return config


class FakeBench:
    """Minimal shared IT6332A stand-in: three channels, no hardware I/O."""

    def __init__(self, _config):
        self.output = {}
        self.readings = {}

    def read_power(self, _device_id, _device_cfg, channel):
        if channel in self.readings:
            return dict(self.readings[channel])
        return {"enabled": bool(self.output.get(channel, False)), "current": 0.0}

    def set_power_output(self, _device_id, _device_cfg, channel, enabled):
        self.output[channel] = bool(enabled)
        return {"enabled": bool(enabled), "current": 0.0}

    def close(self):
        pass


class BlockingBench(FakeBench):
    """Channel 3 read hangs until the test releases it (simulates a stuck instrument call)."""

    def __init__(self, config):
        super().__init__(config)
        self.entered = threading.Event()
        self.release = threading.Event()

    def read_power(self, device_id, device_cfg, channel):
        if channel == 3:
            self.entered.set()
            self.release.wait(10)
        return super().read_power(device_id, device_cfg, channel)

    def set_power_output(self, device_id, device_cfg, channel, enabled):
        if channel == 2:
            self.entered.set()
            self.release.wait(10)
        return super().set_power_output(device_id, device_cfg, channel, enabled)


class HubWorkerSafety(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self._hubs = 0
        self.hub = self._hub()
        self.hub.start()
        self.addCleanup(self.hub.close)

    def _hub(self, *, with_roles=False, ledger_name=None, **kwargs):
        self._hubs += 1
        kwargs.setdefault("bench_factory", FakeBench)
        name = ledger_name or f"hub_ledger_{self._hubs}.json"
        return BenchHub(_config(with_roles=with_roles), port=0, token="test-hub-token",
                        ledger_path=self.temp / name,
                        watchdog_interval_s=0.05, **kwargs)

    def test_safety_worker_exception_isolates_device_without_killing_worker(self):
        hub = self.hub
        key = ("power", "power", 1)
        waiter = Future()
        # Keep the watchdog from draining the pending entry before the safety task crashes.
        hub._schedule_pending = lambda: None
        with hub._lock:
            hub._pending[key] = {"resource_type": "power", "device_id": "power", "channel": 1,
                                 "shutdown_owner": "software", "epoch": 1}
            hub._cleanup_waiters[key] = waiter
        hub._workers["power"].wake_safety(
            lambda _bench: (_ for _ in ()).throw(RuntimeError("safety boom"))
        )

        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not waiter.done():
            time.sleep(0.01)
        self.assertTrue(waiter.done(), "cleanup waiter was never failed by the safety worker")
        with self.assertRaises(HubError) as raised:
            waiter.result(0)
        self.assertEqual(raised.exception.status, 423)
        self.assertIn("safety worker failed", str(raised.exception))

        with hub._lock:
            isolated = {item for item in hub._isolations if item[1] == "power"}
            pending = {item for item in hub._pending if item[1] == "power"}
            waking = "power" in hub._waking
        self.assertEqual(isolated, {("power", "power", 1), ("power", "power", 2),
                                    ("power", "power", 3)})
        self.assertEqual(pending, set())
        self.assertFalse(waking)
        self.assertTrue(hub._workers["power"].thread.is_alive())

        # The worker keeps serving normal (non-write) requests after the safety crash.
        result = hub._workers["power"].submit(10, time.monotonic() + 2,
                                              lambda bench, _deadline: "ok")
        self.assertEqual(result.result(2), "ok")

    def test_close_times_out_instead_of_hanging_on_stuck_safety_drain(self):
        hub = self._hub(shutdown_timeout_s=0.3)
        self.addCleanup(hub.close)
        hub.start()
        key = ("power", "power", 2)
        waiter = Future()
        hub._schedule_pending = lambda: None
        with hub._lock:
            hub._pending[key] = {"resource_type": "power", "device_id": "power", "channel": 2,
                                 "shutdown_owner": "software", "epoch": 1}
            hub._cleanup_waiters[key] = waiter
        started = time.monotonic()
        hub.close()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, "close() must not hang on a stuck safety drain")
        # The drain thread may complete its abandonment a few microseconds after close() returns.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not waiter.done():
            time.sleep(0.01)
        self.assertTrue(waiter.done())
        with self.assertRaises(HubError) as raised:
            waiter.result(0)
        self.assertEqual(raised.exception.status, 504)
        self.assertIn("Shutdown safety drain timed out", str(raised.exception))
        with self.assertRaises(HubError) as isolated:
            hub._check_available(key)
        self.assertEqual(isolated.exception.status, 423)
        self.assertIn("shutdown safety drain timed out", str(isolated.exception))
        with hub._lock:
            self.assertEqual(hub._pending, {})

    def test_dependency_off_verification_rejects_residual_and_nonfinite_current(self):
        hub = self._hub(with_roles=True)
        self.addCleanup(hub.close)
        hub.start()
        bench = hub._workers["power"]._bench
        cooler_key = ("power", "power", 2)
        for reading, status, message in [
            ({"enabled": False, "current": 0.3}, 409, "residual current"),
            ({"enabled": False, "current": float("inf")}, 502,
             "current unknown or non-finite"),
            ({"enabled": False, "current": float("nan")}, 502,
             "current unknown or non-finite"),
            ({"enabled": False}, 502, "current unknown or non-finite"),
            ({"enabled": True, "current": 0.0}, 409, "remained powered ON"),
        ]:
            with self.subTest(reading=reading):
                bench.readings[1] = dict(reading)
                with self.assertRaises(HubError) as rejected:
                    with hub._verified_dependency_off(bench, cooler_key, time.monotonic() + 2):
                        self.fail("dependency verification must not yield for an unsafe reading")
                self.assertEqual(rejected.exception.status, status)
                self.assertIn(message, str(rejected.exception))
        bench.readings[1] = {"enabled": False, "current": 0.005}
        with hub._verified_dependency_off(bench, cooler_key, time.monotonic() + 2):
            pass

    def test_close_returns_quickly_when_worker_is_blocked_in_an_operation(self):
        hub = self._hub(shutdown_timeout_s=0.4, bench_factory=BlockingBench)
        self.addCleanup(hub.close)
        hub.start()
        bench = hub._workers["power"]._bench
        self.addCleanup(bench.release.set)
        future = hub._workers["power"].submit(
            10, time.monotonic() + 30,
            lambda current, _deadline: current.read_power("power", {}, 3))
        self.assertTrue(bench.entered.wait(2), "worker never entered the blocking operation")
        started = time.monotonic()
        hub.close()
        self.assertLess(time.monotonic() - started, 5.0,
                        "close() must not wait for a hung instrument call")
        self.assertTrue(hub._workers["power"].thread.is_alive())
        bench.release.set()
        future.cancel()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and hub._workers["power"].thread.is_alive():
            time.sleep(0.01)
        self.assertFalse(hub._workers["power"].thread.is_alive())

    def test_drain_safety_skips_late_off_after_abandonment(self):
        hub = self.hub
        bench = hub._workers["power"]._bench
        key = ("power", "power", 2)
        with hub._lock:
            hub._pending[key] = {"resource_type": "power", "device_id": "power", "channel": 2,
                                 "shutdown_owner": "software", "epoch": 1}
            hub._waking.add("power")

        @contextlib.contextmanager
        def abandon_before_dispatch(_bench, target, _deadline):
            with hub._lock:
                hub._pending.pop(target, None)
                hub._mark_isolated(target, "abandoned before OFF dispatch", "software")
            yield

        hub._verified_dependency_off = abandon_before_dispatch
        hub._drain_safety(bench, "power")
        self.assertNotIn(2, bench.output)
        with hub._lock:
            self.assertNotIn(key, hub._pending)
            self.assertIn(key, hub._isolations)

    def test_worker_safety_error_preserves_operator_handoff_isolation(self):
        hub = self.hub
        key1, key2 = ("power", "power", 1), ("power", "power", 2)
        waiter = Future()
        with hub._lock:
            hub._mark_isolated(key1, "resource handed to operator", "operator")
            hub._isolations[key1]["handoff_token"] = "token-1"
            hub._pending[key2] = {"resource_type": "power", "device_id": "power", "channel": 2,
                                  "shutdown_owner": "software", "epoch": 1}
            hub._cleanup_waiters[key2] = waiter
        hub._on_worker_safety_error("power", RuntimeError("safety boom"))
        with hub._lock:
            first = dict(hub._isolations[key1])
            second = dict(hub._isolations[key2])
            self.assertNotIn(key2, hub._pending)
        self.assertEqual(first["reason"], "resource handed to operator")
        self.assertEqual(first["shutdown_owner"], "operator")
        self.assertEqual(first["handoff_token"], "token-1")
        self.assertEqual(first["worker_error"], "safety boom")
        self.assertEqual(second["shutdown_owner"], "software")
        self.assertEqual(second["reason"], "safety worker failed: safety boom")
        self.assertTrue(waiter.done())
        with self.assertRaises(HubError) as raised:
            waiter.result(0)
        self.assertEqual(raised.exception.status, 423)

    def test_drain_safety_skips_off_after_pause_and_abandonment(self):
        hub = self._hub(with_roles=True)
        self.addCleanup(hub.close)
        hub.start()
        bench = hub._workers["power"]._bench
        key = ("power", "power", 2)
        with hub._lock:
            hub._pending[key] = {"resource_type": "power", "device_id": "power", "channel": 2,
                                 "shutdown_owner": "software", "epoch": 1}
        paused, resume = threading.Event(), threading.Event()

        @contextlib.contextmanager
        def pause_before_fence(_bench, _key, _deadline):
            paused.set()
            self.assertTrue(resume.wait(5), "test never resumed the paused safety task")
            yield

        hub._verified_dependency_off = pause_before_fence
        worker = threading.Thread(target=hub._drain_safety, args=(bench, "power"))
        worker.start()
        self.assertTrue(paused.wait(2), "safety task never paused inside dependency verification")
        with hub._lock:
            hub._abandon_pending("shutdown safety drain timed out",
                                 HubError(504, "Shutdown safety drain timed out"))
        resume.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertNotIn(2, bench.output, "abandoned safety cleanup must never dispatch OFF")
        with hub._lock:
            self.assertNotIn(key, hub._pending)
            self.assertNotIn(key, hub._safety_inflight)
            self.assertEqual(hub._isolations[key]["reason"], "shutdown safety drain timed out")

    def test_timed_out_hub_cannot_overwrite_replacement_ledger(self):
        ledger_name = "shared-ledger.json"
        hub1 = self._hub(shutdown_timeout_s=0.2, ledger_name=ledger_name,
                         bench_factory=BlockingBench)
        hub1.start()
        bench = hub1._workers["power"]._bench
        self.addCleanup(bench.release.set)
        key = ("power", "power", 2)
        with hub1._lock:
            hub1._pending[key] = {"resource_type": "power", "device_id": "power", "channel": 2,
                                  "shutdown_owner": "software", "epoch": 1}
        hub1._schedule_safety("power")
        self.assertTrue(bench.entered.wait(2), "hub1 worker never entered the blocked OFF")
        started = time.monotonic()
        hub1.close()
        self.assertLess(time.monotonic() - started, 5.0)
        # Abandonment can finish just after close() returns; wait for it before reading the ledger.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and hub1._pending:
            time.sleep(0.01)
        # The worker is still alive, so hub1 must keep the ledger lock open.
        self.assertTrue(hub1._workers["power"].thread.is_alive())
        self.assertIsNotNone(hub1._ledger_lock)
        self.assertFalse(hub1._ledger_released)
        with hub1._lock:
            self.assertEqual(hub1._isolations[key]["reason"],
                             "shutdown safety drain timed out (in-flight)")
        with self.assertRaisesRegex(RuntimeError, "ledger lock unavailable"):
            BenchHub(_config(), port=0, token="replacement-token",
                     ledger_path=self.temp / ledger_name, watchdog_interval_s=0.05,
                     bench_factory=FakeBench)

        # Unblock hub1's lingering worker, then retry close(): it must release the ledger cleanly.
        bench.release.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and hub1._safety_inflight:
            time.sleep(0.01)
        hub1.close()
        self.assertFalse(hub1._workers["power"].thread.is_alive())
        self.assertIsNone(hub1._ledger_lock)
        self.assertTrue(hub1._ledger_released)

        hub2 = self._hub(shutdown_timeout_s=1.0, ledger_name=ledger_name)
        self.addCleanup(hub2.close)
        lease = hub2.dispatch("POST", "/lease/acquire", {
            "client_id": "hub2-client", "resource_type": "power",
            "device_id": "power", "channel": 1, "ttl_s": 15,
        }, admin=False)["lease"]
        ledger_path = self.temp / ledger_name
        before = ledger_path.read_bytes()
        self.assertIn(lease["lease_id"].encode(), before)
        with self.assertRaises(HubError) as released:
            hub1._persist()
        self.assertEqual(released.exception.status, 503)
        self.assertEqual(ledger_path.read_bytes(), before)
        state = json.loads(before)
        self.assertIn(lease["lease_id"], [item["lease_id"] for item in state["leases"]])

    def test_close_drain_is_bounded_when_persist_stalls(self):
        ledger_name = "drain-stall-ledger.json"
        hub = self._hub(shutdown_timeout_s=0.3, ledger_name=ledger_name)
        self.addCleanup(hub.close)
        hub.start()
        with hub._lock:
            hub._new_lease(("power", "power", 1), "drain-client", "software", 15.0)
        entered, release = threading.Event(), threading.Event()
        original = hub._persist

        def blocking_persist():
            entered.set()
            self.assertTrue(release.wait(5), "test never released the blocked persist")
            return original()

        with hub._lock:
            hub._persist = blocking_persist
        started = time.monotonic()
        hub.close()
        self.assertLess(time.monotonic() - started, 5.0,
                        "close() must not block on a stalled _persist()")
        self.assertTrue(entered.is_set())
        self.assertIsNotNone(hub._ledger_lock)
        self.assertFalse(hub._ledger_released)
        self.assertTrue(hub._close_drain_thread.is_alive())
        with self.assertRaisesRegex(RuntimeError, "ledger lock unavailable"):
            BenchHub(_config(), port=0, token="replacement-token",
                     ledger_path=self.temp / ledger_name, watchdog_interval_s=0.05,
                     bench_factory=FakeBench)

        release.set()
        hub._close_drain_thread.join(3)
        self.assertFalse(hub._close_drain_thread.is_alive())
        hub.close()
        self.assertIsNone(hub._ledger_lock)
        self.assertTrue(hub._ledger_released)
        replacement = BenchHub(_config(), port=0, token="replacement-token",
                               ledger_path=self.temp / ledger_name, watchdog_interval_s=0.05,
                               bench_factory=FakeBench)
        self.addCleanup(replacement.close)

    def test_close_is_bounded_when_watchdog_holds_the_lock(self):
        ledger_name = "watchdog-lock-ledger.json"
        hub = self._hub(shutdown_timeout_s=0.2, ledger_name=ledger_name)
        self.addCleanup(hub.close)
        hub.start()
        lease = hub.dispatch("POST", "/lease/acquire", {
            "client_id": "watchdog-lease", "resource_type": "power",
            "device_id": "power", "channel": 1, "ttl_s": 30,
        }, admin=False)["lease"]
        hub.dispatch("POST", "/power/output", {
            "client_id": "watchdog-lease", "resource_type": "power", "device_id": "power",
            "channel": 1, "lease_id": lease["lease_id"], "epoch": lease["epoch"],
            "enabled": True,
        }, admin=False)
        bench = hub._workers["power"]._bench
        key = ("power", "power", 1)
        self.assertTrue(bench.output[1])
        entered, release = threading.Event(), threading.Event()
        original = hub._persist

        def blocking_persist():
            entered.set()
            release.wait(5)
            return original()

        hub._persist = blocking_persist
        hub._storage_error = "simulated storage failure"
        self.assertTrue(entered.wait(2), "watchdog never entered the blocking persist")
        started = time.monotonic()
        hub.close()
        self.assertLess(time.monotonic() - started, 5.0,
                        "close() must not hang on a lock held by the watchdog")
        self.assertFalse(hub._ledger_released)
        self.assertIsNotNone(hub._ledger_lock)
        # The drain never ran, so the leased output must still be ON and the worker must still run.
        self.assertTrue(bench.output[1])
        self.assertTrue(hub._workers["power"].thread.is_alive())
        release.set()
        hub._watchdog.join(2)
        self.assertFalse(hub._watchdog.is_alive())

        hub.close()
        self.assertFalse(bench.output[1], "retry close() must execute the leased safety OFF")
        self.assertNotIn(key, hub._isolations)
        self.assertIsNone(hub._ledger_lock)
        self.assertTrue(hub._ledger_released)
        replacement = BenchHub(_config(), port=0, token="replacement-token",
                               ledger_path=self.temp / ledger_name, watchdog_interval_s=0.05,
                               bench_factory=FakeBench)
        self.addCleanup(replacement.close)
        replacement.start()


class HubShutdownTimeoutValidation(unittest.TestCase):
    def test_shutdown_timeout_must_be_finite_and_positive(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for value in (0, -1.0, float("nan"), float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    BenchHub(_config(), port=0, token="test-hub-token",
                             ledger_path=temp / "invalid.json", shutdown_timeout_s=value,
                             bench_factory=FakeBench)


if __name__ == "__main__":
    unittest.main()
