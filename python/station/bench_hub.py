"""Loopback owner and lease arbiter for shared station instruments."""
import argparse
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
import json
import logging
import math
import os
from pathlib import Path
from queue import Full, PriorityQueue
import tempfile
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

import json5

from bench import Bench
from config_loader import canonical_endpoint_key, load_station
from powers import (
    DEFAULT_POWER_OFF_MAX_CURRENT_A,
    check_power_off_reading,
    validate_power_off_limit,
)

DRIVERS = {
    "it6332a": ("power", (1, 2, 3)),
    "udp6730": ("power", (1,)),
    "pcn7-lt": ("blackbody", (None,)),
    "dcn1000": ("blackbody", (None,)),
    "dmm6500": ("dmm", (None,)),
}
OWNERS = ("software", "operator", "external")
LOG = logging.getLogger(__name__)


class HubError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def utc(timestamp=None):
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, timezone.utc).isoformat()


def finite(value, name):
    if type(value) in (int, float):
        try:
            value = float(value)
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    raise HubError(400, f"{name} must be a finite number")


def required_text(body, name):
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise HubError(400, f"{name} must be a nonempty string of at most 256 characters")
    return value


def resource_fields(key):
    return dict(zip(("resource_type", "device_id", "channel"), key, strict=True))


@dataclass
class WriteRequest:
    request_id: str
    lease_id: str | None
    epoch: int | None
    started: bool = False
    finished: bool = False
    aborted: bool = False


class DeviceWorker:
    """Reserve one queue slot for the wakeup that drains durable safety work."""

    def __init__(self, name, max_depth, bench, on_safety_error=None):
        self._queue = PriorityQueue(maxsize=max_depth + 1)
        self._slots = threading.BoundedSemaphore(max_depth)
        self._sequence = count()
        self.thread = threading.Thread(target=self._run, name=f"BenchHub:{name}", daemon=True)
        self._bench = bench
        self._name = name
        self._on_safety_error = on_safety_error
        self._stop_requested = threading.Event()

    def submit(self, priority, deadline, operation):
        if not self._slots.acquire(blocking=False):
            raise HubError(503, "BUSY: device queue full")
        result = Future()
        try:
            self._queue.put_nowait((priority, next(self._sequence), deadline, operation, result))
        except Full as error:
            self._slots.release()
            raise HubError(503, "BUSY: device queue full") from error
        return result

    def wake_safety(self, operation):
        self._queue.put_nowait((0, next(self._sequence), None, operation, None))

    def _run(self):
        try:
            while not self._stop_requested.is_set():
                _, _, deadline, operation, result = self._queue.get()
                if self._stop_requested.is_set() or operation is None:
                    return
                if result is None:
                    try:
                        operation(self._bench)
                    except Exception as error:
                        # A safety operation must never kill the worker thread: isolate instead.
                        LOG.warning("Safety worker %s failed: %s", self._name, error)
                        if self._on_safety_error is not None:
                            try:
                                self._on_safety_error(self._name, error)
                            except Exception:
                                LOG.exception("Safety worker %s error handler failed", self._name)
                    continue
                self._slots.release()
                if not result.set_running_or_notify_cancel():
                    continue
                try:
                    if time.monotonic() >= deadline:
                        raise HubError(503, "BUSY: request deadline exceeded")
                    result.set_result(operation(self._bench, deadline))
                except Exception as error:
                    result.set_exception(error)
        finally:
            self._bench.close()

    def close(self, timeout=None):
        """Stop the worker without ever blocking the caller indefinitely."""
        self._stop_requested.set()
        if self.thread.ident is None:
            self._bench.close()
            return
        try:
            self._queue.put_nowait((100, next(self._sequence), None, None, None))
        except Full:
            LOG.warning("BenchHub worker %s queue is full; skipping the stop sentinel", self._name)
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            # Never close the bench handle underneath a still-running operation, never hang forever.
            LOG.warning("BenchHub worker %s did not stop within the shutdown budget; abandoning it",
                        self._name)


class BenchHub:
    """Run one worker and one SDK handle per configured shared physical device."""

    def __init__(self, config, *, token, port=29200, ledger_path="hub_ledger.json",
                 admin_token=None, max_queue_depth=32, watchdog_interval_s=0.5,
                 request_timeout_s=4.0, standby_c=25.0, shutdown_timeout_s=15.0,
                 bench_factory=Bench):
        if not token or admin_token == token:
            raise ValueError("Hub needs a nonempty token and a distinct optional admin token")
        if type(max_queue_depth) is not int or max_queue_depth < 1:
            raise ValueError("max_queue_depth must be a positive integer")
        if not all(math.isfinite(n) and n > 0
                   for n in (watchdog_interval_s, request_timeout_s, shutdown_timeout_s)):
            raise ValueError("Hub intervals must be finite and positive")
        self.token = token.encode("utf-8")
        self.admin_token = admin_token.encode("utf-8") if admin_token else None
        self.watchdog_interval_s = watchdog_interval_s
        self.request_timeout_s = request_timeout_s
        self.shutdown_timeout_s = shutdown_timeout_s
        self.standby_c = finite(standby_c, "standby_c")
        self.devices = {name: deepcopy(cfg) for name, cfg in config["devices"].items() if cfg.get("shared")}
        if not self.devices:
            raise ValueError("No shared instruments configured")
        self._keys = set()
        self._endpoints = {}
        for name, cfg in self.devices.items():
            driver = cfg["driver"]
            if driver not in DRIVERS:
                raise ValueError(f"Unsupported shared instrument: {name} ({driver})")
            endpoint = canonical_endpoint_key(driver, cfg["connection"])
            if endpoint in self._endpoints.values():
                raise ValueError(f"Duplicate shared physical endpoint: {endpoint}")
            self._endpoints[name] = endpoint
            kind, channels = DRIVERS[driver]
            self._keys.update((kind, name, channel) for channel in channels)

        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._safety_changed = threading.Condition(self._lock)
        self._http_slots = threading.BoundedSemaphore(64)
        self._dependencies = {}
        self._off_limits = {}
        self._safety_inflight = set()
        self._ledger_released = False
        self._unsafe_auto_shutdown = set()
        self._read_only_resources = set()
        self._configured_topology = False
        self._off_guards = set()
        self._waiting_on = {}
        self._closed = threading.Event()
        self._server_thread = self._watchdog = self._server = self._ledger_lock = None
        self._storage_error = None
        self._epoch = 0
        self._leases = {}
        self._anchor = {}
        self._inflight = set()
        self._power_fences = {}
        self._pending = {}
        self._cleanup_waiters = {}
        self._probe = set()
        self._waking = set()
        self._isolations = {}
        self._observations = {}
        self._workers = {}
        self._close_drain_thread = None
        self._close_drained = False
        self._ledger = Path(ledger_path).resolve()
        try:
            self._lock_ledger()
            self._recover()
            self._configure_topology(config)
            self._persist()
            for name in self.devices:
                self._workers[name] = DeviceWorker(name, max_queue_depth, bench_factory(config),
                                                   on_safety_error=self._on_worker_safety_error)
            self._server = ThreadingHTTPServer(("127.0.0.1", port), HubHandler)
            self._server.hub = self
            self.url = f"http://127.0.0.1:{self._server.server_port}"
        except Exception:
            self.close()
            raise

    def _configure_topology(self, config):
        def role_key(role):
            device_id = role.get("device")
            cfg = self.devices.get(device_id)
            if cfg is None:
                return None
            kind, _ = DRIVERS[cfg["driver"]]
            key = (kind, device_id, role.get("channel"))
            return key if key in self._keys else None

        groups = [config.get("roles") or {}]
        for view in ("systems", "_all_systems_preview"):
            for system in (config.get(view) or {}).values():
                roles = {name: system[name] for name in ("detector_power", "cooler_power", "blackbody", "dmm")
                         if name in system}
                roles.update(system.get("roles") or {})
                groups.append(roles)

        configured, managed = set(), set()
        for roles in groups:
            for role in roles.values():
                key = role_key(role)
                if key is not None:
                    configured.add(key)
                    if role.get("mode", "managed") == "managed":
                        managed.add(key)
                    if key[0] == "power":
                        limit = validate_power_off_limit(
                            role.get("off_current_max_a", DEFAULT_POWER_OFF_MAX_CURRENT_A))
                        # Shared channels must keep the strictest limit any system declared.
                        if key in self._off_limits:
                            self._off_limits[key] = min(self._off_limits[key], limit)
                        else:
                            self._off_limits[key] = limit
            cooler = roles.get("cooler_power")
            if cooler is None:
                continue
            key = role_key(cooler)
            if key is None:
                continue
            dep = role_key(roles.get("detector_power") or {})
            if dep is None or dep[0] != "power":
                self._unsafe_auto_shutdown.add(key)
            else:
                self._declare_dependency(key, dep)
        self._read_only_resources = configured - managed
        self._configured_topology = bool(configured)

    def _lock_ledger(self):
        self._ledger.parent.mkdir(parents=True, exist_ok=True)
        path = self._ledger.with_name(self._ledger.name + ".lock")
        stream = path.open("a+b")
        try:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            stream.close()
            raise RuntimeError(f"BenchHub ledger lock unavailable: {self._ledger}") from error
        self._ledger_lock = stream

    def _persist(self):
        if self._ledger_released:
            # A hub that timed out on shutdown must never overwrite a replacement hub's ledger.
            raise HubError(503, "BUSY: BenchHub ledger released")
        state = {
            "version": 1,
            "epoch": self._epoch,
            "endpoints": self._endpoints,
            "dependencies": [{**resource_fields(key), "depends_on": resource_fields(dep)}
                             for key, dep in self._dependencies.items()],
            "leases": [self._public_lease(lease) for lease in self._leases.values()],
            "isolations": list(self._isolations.values()),
            "pending": list(self._pending.values()),
        }
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                             dir=self._ledger.parent, prefix=self._ledger.name + ".") as stream:
                temp_path = Path(stream.name)
                json.dump(state, stream, allow_nan=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self._ledger)
            self._storage_error = None
        except OSError as error:
            self._storage_error = str(error)
            LOG.exception("BenchHub could not persist its lease ledger")
            raise HubError(503, "BUSY: lease ledger unavailable") from error
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    LOG.warning("Could not remove temporary ledger %s", temp_path)

    def _recover(self):
        if self._ledger.exists():
            state = json.loads(self._ledger.read_text(encoding="utf-8"))
            if state["version"] != 1 or type(state["epoch"]) is not int or state["epoch"] < 0:
                raise ValueError(f"Unsupported BenchHub ledger: {self._ledger}")
            self._epoch = state["epoch"]
            for record in state.get("dependencies", []):
                key = self._key(record, "power")
                dep = self._dependency_key(record["depends_on"])
                for device in (key[1], dep[1]):
                    if state.get("endpoints", {}).get(device) != self._endpoints[device]:
                        raise ValueError(f"Ledger dependency endpoint changed for {device!r}")
                self._declare_dependency(key, dep)
            for record in state["leases"] + state["pending"] + state["isolations"]:
                key = tuple(record[field] for field in ("resource_type", "device_id", "channel"))
                if key not in self._keys:
                    raise ValueError(f"Ledger references an unknown resource {key!r}")
                prior_endpoint = state.get("endpoints", {}).get(key[1])
                if prior_endpoint is not None and prior_endpoint != self._endpoints[key[1]]:
                    raise ValueError(f"Ledger endpoint changed for {key[1]!r}; resolve the prior resource first")
                if key[0] != "dmm" or record.get("isolated"):
                    self._mark_isolated(key, record.get("reason") or "restart: prior state not confirmed",
                                        record.get("shutdown_owner", "software"))
                    self._probe.add(key)
        self._persist()

    def start(self):
        if self._closed.is_set() or self._server_thread is not None:
            raise RuntimeError("BenchHub is closed or already started")
        for worker in self._workers.values():
            worker.thread.start()
        with self._lock:
            for device_id in {key[1] for key in self._probe}:
                self._schedule_safety(device_id)
        self._watchdog = threading.Thread(target=self._watch, name="BenchHub:watchdog", daemon=True)
        self._watchdog.start()
        self._server_thread = threading.Thread(target=self._server.serve_forever,
                                               kwargs={"poll_interval": 0.05}, name="BenchHub:http",
                                               daemon=True)
        self._server_thread.start()
        return self

    def _run_close_drain(self, deadline):
        """Join the running drain or start a new bounded one; never run _persist() on the caller."""
        if self._close_drained:
            return
        thread = self._close_drain_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._close_drained or (thread is not None and thread.is_alive()):
            return
        # The previous attempt finished without draining (lock contention or error): retry once.
        self._close_drain_thread = threading.Thread(
            target=self._close_drain_worker, args=(deadline,),
            name="BenchHub:close-drain", daemon=True)
        self._close_drain_thread.start()
        self._close_drain_thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def _any_thread_alive(self):
        threads = [self._server_thread, self._watchdog, self._close_drain_thread]
        threads.extend(worker.thread for worker in self._workers.values())
        return any(thread is not None and thread.is_alive() for thread in threads)

    def _close_drain_worker(self, deadline):
        acquired = self._lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if not acquired:
            LOG.warning("BenchHub lock still held at shutdown; skipping the safety drain")
            return
        try:
            self._drain_on_close(deadline)
            self._close_drained = True
        except Exception:
            LOG.exception("BenchHub shutdown safety drain failed")
        finally:
            self._lock.release()

    def _shutdown(self, deadline):
        if self._server is not None and self._server_thread is not None and self._server_thread.is_alive():
            # shutdown() must not block the caller: bound it like every other join.
            stopper = threading.Thread(target=self._server.shutdown, daemon=True,
                                       name="BenchHub:http-stop")
            stopper.start()
            stopper.join(timeout=max(0.0, deadline - time.monotonic()))
            if stopper.is_alive():
                LOG.warning("BenchHub HTTP shutdown call did not return within the shutdown budget")
        if self._server_thread is not None:
            self._server_thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if self._server_thread.is_alive():
                LOG.warning("BenchHub HTTP thread did not stop within the shutdown budget")
        if self._server is not None:
            try:
                self._server.server_close()
            except Exception:
                LOG.exception("BenchHub HTTP socket close failed")
        if self._watchdog is not None:
            self._watchdog.join(timeout=max(0.0, deadline - time.monotonic()))
            if self._watchdog.is_alive():
                LOG.warning("BenchHub watchdog did not stop within the shutdown budget")
        if self._server_thread is not None and not self._close_drained:
            self._run_close_drain(deadline)
            if self._close_drain_thread is not None and self._close_drain_thread.is_alive():
                LOG.warning("BenchHub shutdown drain did not finish within the budget")
        # Keep workers alive until the drain has actually run: a retry close() enqueues the leased
        # safety OFF work onto these very workers, so stopping them early would isolate instead.
        if self._server_thread is None or self._close_drained:
            for worker in self._workers.values():
                worker.close(timeout=max(0.0, deadline - time.monotonic()))
        # The ledger may only be released when nothing in this Hub can still touch it.
        if self._any_thread_alive():
            LOG.error("BenchHub threads still alive at shutdown; keeping the ledger lock open")
            return
        ledger_acquired = self._lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if not ledger_acquired:
            # A still-running thread (e.g. stuck in _persist) owns the lock: keep the file
            # lock open so a replacement Hub cannot share a ledger this process may still
            # write to.
            LOG.error("BenchHub lock still held; keeping the ledger lock open")
            return
        try:
            self._ledger_released = True
        finally:
            self._lock.release()
        try:
            if self._ledger_lock is not None:
                self._ledger_lock.close()
        except Exception:
            LOG.exception("BenchHub ledger lock release failed")
        finally:
            self._ledger_lock = None

    def close(self):
        deadline = time.monotonic() + self.shutdown_timeout_s
        if not self._close_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            LOG.warning("Concurrent BenchHub.close() still running; shutdown remains bounded")
            return
        try:
            if (self._closed.is_set() and self._ledger_lock is None
                    and not self._any_thread_alive()):
                return
            self._closed.set()
            self._shutdown(deadline)
        finally:
            self._close_lock.release()

    def _drain_on_close(self, deadline):
        """Retire leases and drain queued safety work while ``self._lock`` is held by the caller."""
        if self._leases:
            leases = sorted(self._leases.values(), key=lambda lease: self._shutdown_rank(lease["_key"]))
            for lease in leases:
                self._retire(lease)
            try:
                self._commit_safety()
            except HubError:
                LOG.exception("Shutdown ledger unavailable; draining queued safety operations")
        while self._pending:
            if time.monotonic() >= deadline:
                stuck = len(self._pending)
                self._abandon_pending(
                    "shutdown safety drain timed out",
                    HubError(504, "Shutdown safety drain timed out"),
                )
                LOG.warning("Shutdown safety drain timed out with %d pending resource(s)", stuck)
                break
            self._schedule_pending()
            self._safety_changed.wait(
                timeout=min(self.watchdog_interval_s, max(0.01, deadline - time.monotonic()))
            )

    @staticmethod
    def _public_lease(lease):
        return {**{key: value for key, value in lease.items() if not key.startswith("_")},
                "frozen_for_handoff": bool(lease.get("_frozen_for_handoff")),
                "handoff_tx_id": lease.get("_handoff_tx_id")}

    def snapshot(self):
        with self._lock:
            leases = [
                {k: v for k, v in self._public_lease(lease).items() if k not in ("lease_id", "handoff_tx_id")}
                for lease in self._leases.values() if lease["_expires"] > time.monotonic()
            ]
            isolations = [{k: v for k, v in record.items() if k != "handoff_token"}
                          for record in self._isolations.values()]
            return deepcopy({"leases": leases, "isolations": isolations,
                             "pending": list(self._pending.values()), "observations": list(self._observations.values()),
                             **self._ledger_status()})

    def _ledger_status(self):
        return {"ledger_ok": self._storage_error is None, "storage_error": self._storage_error,
                "pending_count": len(self._pending)}

    def _dependency_key(self, record):
        if not isinstance(record, dict) or set(record) != {"resource_type", "device_id", "channel"}:
            raise HubError(400, "depends_on must name one power resource")
        if record["resource_type"] != "power":
            raise HubError(400, "depends_on must name one power resource")
        return self._key(record, "power")

    def _declare_dependency(self, key, dep):
        if key[0] != "power":
            raise HubError(400, "depends_on is only valid for power resources")
        previous = self._dependencies.get(key)
        if previous is not None and previous != dep:
            raise HubError(409, "Power dependency is already configured")
        ancestor = dep
        while ancestor is not None:
            if ancestor == key:
                raise HubError(409, "Cyclic power dependency")
            ancestor = self._dependencies.get(ancestor)
        self._dependencies[key] = dep

    def _shutdown_rank(self, key):
        if key[0] != "power":
            return (1, key[0] != "blackbody")
        depth = 0
        while key in self._dependencies:
            key = self._dependencies[key]
            depth += 1
        return (0, depth)

    def _key(self, body, kind):
        device = required_text(body, "device_id")
        channel = body.get("channel")
        if (kind == "power" and type(channel) is not int) or (kind != "power" and channel is not None):
            raise HubError(400, "Invalid channel for resource")
        key = kind, device, channel
        if key not in self._keys:
            raise HubError(404, "Unknown shared resource")
        return key

    def _ready(self):
        if self._closed.is_set() or self._storage_error is not None:
            raise HubError(503, "BUSY: BenchHub unavailable")

    def _check_available(self, key):
        if key in self._isolations:
            raise HubError(423, self._isolations[key]["reason"])
        if key in self._pending or key in self._off_guards:
            raise HubError(503, "BUSY: resource is in safety cleanup or verification")

    def _holders(self, key):
        # An expired record remains a blocker until its retirement is committed.
        return [lease for lease in self._leases.values() if lease["_key"] == key]

    def _lease(self, body, key=None, *, write=False):
        lease_id = body.get("lease_id")
        if not isinstance(lease_id, str):
            raise HubError(403, "A lease is required")
        lease = self._leases.get(lease_id)
        if lease is None or lease["_expires"] <= time.monotonic():
            raise HubError(410, "Lease is expired or retired")
        if lease["client_id"] != body.get("client_id") or (key is not None and lease["_key"] != key):
            raise HubError(403, "Lease belongs to a different client or resource")
        if write:
            epoch = body.get("epoch")
            if (type(epoch) is not int or epoch != lease["epoch"] or
                    lease["shutdown_owner"] != "software" or lease.get("_handoff_only")):
                raise HubError(403, "Lease epoch or write authority does not match")
        return lease

    def _renew(self, lease):
        lease["_expires"] = time.monotonic() + lease["_ttl"]
        lease["expires_utc"] = utc(time.time() + lease["_ttl"])

    def _acquire(self, body, key):
        self._check_available(key)
        client = required_text(body, "client_id")
        ttl = finite(body.get("ttl_s", 15), "ttl_s")
        if not 0.25 <= ttl <= 3600:
            raise HubError(400, "ttl_s must be between 0.25 and 3600 seconds")
        owner = body.get("shutdown_owner", "software")
        if owner not in OWNERS:
            raise HubError(400, "Invalid shutdown_owner")

        if owner == "software" and key in self._read_only_resources:
            raise HubError(403, "Configured resource has no managed role")
        if owner == "software" and key in self._unsafe_auto_shutdown:
            raise HubError(409, "Shared cooler cannot hold a software lease without a configured Hub detector supply")
        dep = self._dependency_key(body["depends_on"]) if body.get("depends_on") is not None else None
        if dep is not None and self._configured_topology and dep != self._dependencies.get(key):
            raise HubError(403, "Client cannot override configured Hub power topology")

        old = self._lease(body, key) if body.get("lease_id") is not None else None
        if dep is not None and key[0] != "power":
            raise HubError(400, "depends_on is only valid for power resources")
        active = [lease for lease in self._holders(key) if lease is not old]
        if any(lease["client_id"] == client or lease.get("_handoff_only")
               or lease.get("_frozen_for_handoff") for lease in active):
            raise HubError(409, "Client already holds a lease or resource is reserved for handoff")
        if old is not None and (owner != old["shutdown_owner"] or key in self._inflight
                                or old.get("_handoff_only") or old.get("_frozen_for_handoff")
                                or (key[0] != "blackbody" and key[0] != "power")):
            raise HubError(409, "Cannot replace this lease while its authority may be in use")

        target = tolerance = None
        if key[0] == "blackbody":
            target = finite(body.get("target_c"), "target_c")
            tolerance = finite(body.get("tolerance_c"), "tolerance_c")
            if tolerance <= 0:
                raise HubError(400, "tolerance_c must be positive")
            if active and (
                abs(target - self._anchor[key]) > tolerance
                or any(abs(target - lease["target_c"]) > min(tolerance, lease["tolerance_c"])
                       for lease in active)
            ):
                raise HubError(409, "Conflicting blackbody thermal condition")
            if not active:
                self._anchor[key] = target
        elif active:
            raise HubError(409, "Resource already leased")

        if dep is not None:
            self._declare_dependency(key, dep)
        if old is not None:
            del self._leases[old["lease_id"]]
        return self._new_lease(key, client, owner, ttl, target, tolerance)

    def _new_lease(self, key, client, owner, ttl, target=None, tolerance=None, *, handoff_only=False):
        self._epoch += 1
        lease = {
            **resource_fields(key), "lease_id": uuid4().hex, "client_id": client, "epoch": self._epoch,
            "shutdown_owner": owner, "target_c": target, "tolerance_c": tolerance,
            "_key": key, "_ttl": ttl, "_handoff_only": handoff_only,
        }
        if handoff_only:
            self._freeze_handoff(lease)
        if key in self._dependencies:
            lease["depends_on"] = resource_fields(self._dependencies[key])
        self._renew(lease)
        self._leases[lease["lease_id"]] = lease
        self._persist()
        return {"lease": self._public_lease(lease)}

    def _mark_isolated(self, key, reason, owner):
        self._isolations[key] = {**resource_fields(key), "isolated": True, "reason": reason,
                                 "shutdown_owner": owner, "timestamp_utc": utc()}

    def _retire(self, lease, handoff=None):
        key = lease["_key"]
        del self._leases[lease["lease_id"]]
        if any(other["_key"] == key for other in self._leases.values()):
            return
        self._anchor.pop(key, None)
        owner = lease["shutdown_owner"] if handoff is None else handoff
        if handoff in ("operator", "external"):
            self._mark_isolated(key, f"resource handed to {handoff}", handoff)
        elif handoff is None and lease.get("_frozen_for_handoff") and key not in self._isolations:
            self._mark_isolated(key, "frozen handoff closed without completion", owner)
        elif (owner == "software" and key[0] != "dmm" and key not in self._isolations
              and not lease.get("_handoff_only")):
            self._pending[key] = {**resource_fields(key), "shutdown_owner": owner,
                                  "epoch": lease["epoch"], "timestamp_utc": utc()}

    def _commit_safety(self):
        try:
            self._persist()
        finally:
            self._schedule_pending()

    def _cleanup_ready(self, key):
        if key[0] == "blackbody" and any(item[0] == "power" for item in self._pending):
            return False
        return self._dependencies.get(key) not in self._pending

    def _schedule_pending(self):
        for device in dict.fromkeys(key[1] for key in self._pending if self._cleanup_ready(key)):
            self._schedule_safety(device)

    def _expire(self):
        now = time.monotonic()
        expired = [lease for lease in self._leases.values() if lease["_expires"] <= now]
        for lease in sorted(expired, key=lambda entry: entry["_expires"]):
            self._retire(lease)
        if expired:
            self._commit_safety()

    def _watch(self):
        while not self._closed.wait(self.watchdog_interval_s):
            with self._lock:
                try:
                    self._expire()
                    if self._storage_error:
                        self._persist()
                except HubError:
                    LOG.warning("Watchdog could not persist lease state; safety cleanup remains scheduled")
                finally:
                    self._schedule_pending()

    def _abandon_pending(self, reason, error):
        """Isolate and stop waiting for safety cleanup that cannot complete in time (lock held)."""
        for key in list(self._pending):
            effective_reason = f"{reason} (in-flight)" if key in self._safety_inflight else reason
            self._mark_isolated(key, effective_reason, "software")
            del self._pending[key]
            self._waking.discard(key[1])
            waiter = self._cleanup_waiters.pop(key, None)
            if waiter is not None and not waiter.done():
                waiter.set_exception(error)
        try:
            self._persist()
        except HubError:
            LOG.warning("Could not persist isolated safety drain state", exc_info=True)
        self._safety_changed.notify_all()

    def _on_worker_safety_error(self, device_id, error):
        """Keep the worker alive: isolate every resource of a device whose safety task crashed.

        An existing operator/external handoff isolation is never overwritten: its reason, owner and
        handoff token stay valid so the operator can still complete the handoff.
        """
        with self._lock:
            self._waking.discard(device_id)
            reason = f"safety worker failed: {error}"
            for key in [item for item in self._keys if item[1] == device_id]:
                existing = self._isolations.get(key)
                if existing is not None and existing.get("shutdown_owner") in ("operator", "external"):
                    existing["worker_error"] = str(error)
                else:
                    self._mark_isolated(key, reason, "software")
                if key in self._pending:
                    del self._pending[key]
                    waiter = self._cleanup_waiters.pop(key, None)
                    if waiter is not None and not waiter.done():
                        waiter.set_exception(HubError(423, reason))
            try:
                self._persist()
            except HubError:
                LOG.warning("Could not persist safety worker isolation for %s", device_id, exc_info=True)
            self._safety_changed.notify_all()

    def _schedule_safety(self, device_id):
        if device_id not in self._waking:
            self._waking.add(device_id)
            try:
                self._workers[device_id].wake_safety(lambda bench: self._drain_safety(bench, device_id))
            except Exception as error:
                self._waking.discard(device_id)
                LOG.warning("Could not queue safety work for %s; will retry", device_id,
                            exc_info=not isinstance(error, Full))

    def _drain_safety(self, bench, device_id):
        while True:
            with self._lock:
                cleanup = [key for key in self._pending if key[1] == device_id and self._cleanup_ready(key)]
                probes = [key for key in self._probe if key[1] == device_id]
                if not (cleanup or probes):
                    self._waking.discard(device_id)
                    return
                key = min(cleanup, key=self._shutdown_rank) if cleanup else probes[0]
                self._probe.discard(key)
            error = None
            try:
                if not cleanup:
                    self._sample(bench, key)
                elif key[0] == "power":
                    budget = max(2.0 * self.request_timeout_s, 1.0)
                    with self._verified_dependency_off(bench, key, time.monotonic() + budget):
                        # Fence late OFF dispatches under one lock: abandonment/isolation wins over
                        # a cleanup that reached the dispatch point after its pending entry vanished.
                        with self._lock:
                            abandoned = (key not in self._pending or key in self._isolations
                                         or self._ledger_released)
                            if not abandoned:
                                self._safety_inflight.add(key)
                        if abandoned:
                            LOG.warning("Skipping abandoned safety OFF for %r", key)
                        else:
                            try:
                                self._power_output(bench, key, False)
                            finally:
                                with self._lock:
                                    self._safety_inflight.discard(key)
                else:
                    self._blackbody_set(bench, key, self.standby_c)
                    self._sample(bench, key)
            except Exception as exc:
                error = str(exc)
                self._observe(key, error=error)
            if cleanup:
                with self._lock:
                    abandoned = key not in self._pending
                    self._pending.pop(key, None)
                    if error is not None and not abandoned and key not in self._isolations:
                        self._mark_isolated(key, f"cleanup failed: {error}", "software")
                    waiter = self._cleanup_waiters.pop(key, None)
                    persisted = False
                    if not self._ledger_released:
                        try:
                            self._persist()
                            persisted = True
                        except HubError as failure:
                            if waiter is not None and not waiter.done():
                                waiter.set_exception(failure)
                    if waiter is not None and not waiter.done() and persisted:
                        if error is None:
                            waiter.set_result({"released": True, "cleanup_pending": False, "cleanup_confirmed": True})
                        else:
                            waiter.set_exception(HubError(423, f"Cleanup failed: {error}"))
                    self._schedule_pending()
                    self._safety_changed.notify_all()

    @contextmanager
    def _verified_dependency_off(self, bench, key, deadline):
        with self._lock:
            dep = self._dependencies.get(key)
            if dep is not None:
                if dep in self._isolations:
                    raise HubError(423, "Detector dependency is isolated or handed off")
                if dep in self._pending or dep in self._inflight or dep in self._off_guards or self._holders(dep):
                    raise HubError(409, "Detector dependency still has a lease or pending work")
                self._off_guards.add(dep)
        try:
            if dep is not None:
                try:
                    reading = self._dependency_read(bench, key, dep, deadline)
                except FutureTimeout as error:
                    raise HubError(502, "Detector dependency readback timed out") from error
                except Exception as error:
                    raise HubError(502, f"Detector dependency readback failed: {error}") from error
                if not isinstance(reading, dict):
                    raise HubError(502, "Detector dependency readback failed: output state unknown")
                if reading.get("enabled") is True:
                    raise HubError(409, "Detector dependency remained powered ON")
                if reading.get("enabled") is not False:
                    raise HubError(502, "Detector dependency readback failed: output state unknown")
                limit = self._off_limits.get(dep, DEFAULT_POWER_OFF_MAX_CURRENT_A)
                passed, reason, current = check_power_off_reading(reading, limit)
                if not passed:
                    if reason == "residual_current_exceeded":
                        raise HubError(
                            409,
                            f"Detector dependency residual current {abs(current):.4f} A"
                            f" exceeds {limit:.4f} A",
                        )
                    raise HubError(502, "Detector dependency readback failed: current unknown or non-finite")
            yield
        finally:
            if dep is not None:
                with self._lock:
                    self._off_guards.remove(dep)

    def _dependency_read(self, bench, key, dep, deadline):
        self._check_deadline(deadline)
        origin, peer = key[1], dep[1]
        if peer == origin:
            return self._sample(bench, dep)

        # The resource graph can be acyclic while the shared device queues form a wait cycle.
        with self._lock:
            ancestor = peer
            while ancestor is not None:
                if ancestor == origin:
                    raise HubError(409, "Concurrent device dependency verification would wait in a cycle")
                ancestor = self._waiting_on.get(ancestor)
            self._waiting_on[origin] = peer
        try:
            pending = self._workers[peer].submit(0, deadline, lambda other, _limit: self._sample(other, dep))
            try:
                return pending.result(timeout=max(0, deadline - time.monotonic()))
            except FutureTimeout:
                pending.cancel()
                raise
        finally:
            with self._lock:
                self._waiting_on.pop(origin, None)

    def _observe(self, key, *, reading=None, error=None):
        with self._lock:
            previous = self._observations.get(key, {})
            self._observations[key] = {
                **resource_fields(key), "timestamp_utc": utc(), "source": self.devices[key[1]].get("source", "hub"),
                "reading": reading if error is None else previous.get("reading"),
                "last_ok_utc": utc() if error is None else previous.get("last_ok_utc"),
                "severity": "NO_ALARM" if error is None else "INVALID", "error": error,
            }

    def _sample(self, bench, key):
        kind, name, channel = key
        cfg = self.devices[name]
        if kind == "power":
            reading = bench.read_power(name, cfg, channel)
        elif kind == "blackbody":
            reading = bench.read_blackbody(name, cfg)
        else:
            reading = {"value": finite(bench.read_dmm(name, cfg), "DMM sample")}
        self._observe(key, reading=reading)
        return reading

    def _power_output(self, bench, key, enabled):
        _, name, channel = key
        reading = bench.set_power_output(name, self.devices[name], channel, enabled)
        if reading.get("enabled") is not enabled:
            raise RuntimeError("Power output readback does not match command")
        self._observe(key, reading=reading)
        return reading

    def _blackbody_set(self, bench, key, target):
        _, name, _ = key
        applied = finite(bench.set_blackbody(name, self.devices[name], target), "setpoint readback")
        if abs(applied - target) > 0.0100001:
            raise RuntimeError("Blackbody setpoint readback does not match command")
        return applied

    @staticmethod
    def _check_deadline(deadline):
        if time.monotonic() >= deadline:
            raise HubError(503, "BUSY: request deadline exceeded")

    def _authorize_write(self, body, key):
        if key in self._isolations:
            raise HubError(423, self._isolations[key]["reason"])
        lease = self._lease(body, key, write=True)
        if lease.get("_frozen_for_handoff"):
            raise HubError(409, "Lease is frozen for handoff")
        self._check_available(key)
        return lease

    def _start_write(self, state, body, key, deadline, fence=None):
        """Called under the Hub lock immediately before entering the instrument write."""
        self._ready()
        self._check_deadline(deadline)
        if state.aborted:
            raise HubError(503, "BUSY: write request expired before dispatch")
        self._authorize_write(body, key)
        if fence is not None and fence != self._power_fences.get(key, 0):
            raise HubError(409, "Power ON was superseded by a later OFF request")
        state.started = True

    def _isolate_uncertain_write(self, key, state, reason):
        """Only write the ledger for the generation that issued the uncertain command."""
        lease = self._leases.get(state.lease_id)
        if lease is not None and (lease["_key"] != key or lease["epoch"] != state.epoch):
            return False
        pending = self._pending.get(key)
        own_cleanup = pending is not None and pending["epoch"] == state.epoch
        if key in self._isolations or (lease is None and not own_cleanup):
            return False
        if pending is not None and not own_cleanup:
            return False
        owner = lease["shutdown_owner"] if lease is not None else pending["shutdown_owner"]
        self._mark_isolated(key, f"{reason} (request {state.request_id})", owner)
        if own_cleanup:
            del self._pending[key]
            waiter = self._cleanup_waiters.pop(key, None)
            if waiter is not None:
                waiter.set_exception(HubError(423, "Cleanup blocked by an uncertain write"))
        if lease is not None:
            self._retire(lease)
        try:
            self._commit_safety()
        except HubError:
            LOG.warning("Uncertain write isolation could not be persisted for %r", key)
        self._safety_changed.notify_all()
        return True

    def _device_operation(self, bench, deadline, path, body, key, fence=None, state=None):
        write = state is not None
        with self._lock:
            self._ready()
            self._expire()
            self._check_deadline(deadline)
            if write:
                if state.aborted:
                    raise HubError(503, "BUSY: write request expired before dispatch")
                lease = self._authorize_write(body, key)
                if fence is not None and fence != self._power_fences.get(key, 0):
                    raise HubError(409, "Power ON was superseded by a later OFF request")
            elif body.get("lease_id") is not None:
                self._lease(body, key)
            elif key[0] == "dmm" and self._holders(key):
                raise HubError(403, "DMM has an exclusive measurement lease")

            if path == "/blackbody/set":
                requested = finite(body.get("target_c"), "target_c")
                tolerance = finite(body.get("tolerance_c", lease["tolerance_c"]), "tolerance_c")
                if tolerance <= 0:
                    raise HubError(400, "tolerance_c must be positive")
                if requested != lease["target_c"] or tolerance != lease["tolerance_c"]:
                    raise HubError(403, "Thermal condition does not match lease")
                target = self._anchor[key]
            if write:
                self._inflight.add(key)
        try:
            if path == "/power/output":
                if not body["enabled"]:
                    with self._verified_dependency_off(bench, key, deadline):
                        with self._lock:
                            self._start_write(state, body, key, deadline)
                        return {"reading": self._power_output(bench, key, False)}
                with self._lock:
                    self._start_write(state, body, key, deadline, fence)
                return {"reading": self._power_output(bench, key, True)}
            reading = self._sample(bench, key)
            if path == "/blackbody/set":
                applied = reading["setpoint_c"]
                if abs(applied - target) > min(0.01, lease["tolerance_c"]):
                    with self._lock:
                        self._start_write(state, body, key, deadline)
                    applied = self._blackbody_set(bench, key, target)
                    self._sample(bench, key)
                return {"setpoint_c": applied}
            return reading if key[0] == "dmm" else {"reading": reading}
        except HubError:
            raise
        except Exception as error:
            self._observe(key, error=str(error))
            if write and state.started:
                with self._lock:
                    self._isolate_uncertain_write(key, state, f"write not confirmed: {error}")
            raise HubError(502, f"Instrument operation failed: {error}") from error
        finally:
            if write:
                with self._lock:
                    state.finished = True
                    self._inflight.discard(key)

    def _queued(self, key, body, operation, priority=10, *, power_output=False, write=False):
        maximum = time.monotonic() + self.request_timeout_s
        deadline = min(maximum, finite(body.get("deadline_mono", maximum), "deadline_mono"))
        state = WriteRequest(uuid4().hex, body.get("lease_id"), body.get("epoch")) if write else None
        with self._lock:
            self._ready()
            self._check_deadline(deadline)
            if power_output:
                self._expire()
                self._authorize_write(body, key)
                fence = self._power_fences.get(key, 0)
                if body["enabled"]:
                    future = self._workers[key[1]].submit(
                        priority, deadline, lambda bench, limit: operation(bench, limit, fence, state))
                else:
                    future = self._workers[key[1]].submit(
                        priority, deadline, lambda bench, limit: operation(bench, limit, None, state))
                    self._power_fences[key] = fence + 1
            elif write:
                future = self._workers[key[1]].submit(
                    priority, deadline, lambda bench, limit: operation(bench, limit, None, state))
            else:
                future = self._workers[key[1]].submit(priority, deadline, operation)
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout as error:
            if state is None:
                future.cancel()
                raise HubError(503, "BUSY: request deadline exceeded") from error
            with self._lock:
                if state.finished:
                    detail = "write finished after the response deadline"
                elif not state.started:
                    state.aborted = True
                    future.cancel()
                    detail = "write deadline expired before instrument dispatch"
                elif self._isolate_uncertain_write(key, state, "write timed out; hardware state is unknown"):
                    detail = "write outcome unknown; resource isolated"
                else:
                    detail = "write outcome unknown; a separate isolation or lease transition already exists"
            raise HubError(503, f"BUSY: {detail} (request {state.request_id})") from error

    def _clear_isolation(self, bench, deadline, key):
        with self._lock:
            self._ready()
            self._check_pending(key)
            if self._holders(key):
                raise HubError(409, "Resource is reserved for handoff")
            record = self._isolations.get(key)
        if record is None:
            return {"cleared": False}
        with self._verified_dependency_off(bench, key, deadline):
            try:
                self._sample(bench, key)
            except Exception as error:
                self._observe(key, error=str(error))
                raise HubError(423, f"Cannot clear isolation without successful readback: {error}") from error
            with self._lock:
                self._ready()
                self._check_deadline(deadline)
                if self._isolations.get(key) is not record or self._holders(key):
                    raise HubError(409, "Isolation or handoff reservation changed during readback")
                del self._isolations[key]
                self._persist()
        return {"cleared": True}

    def _check_pending(self, key):
        if key in self._pending or key in self._inflight or key in self._off_guards:
            raise HubError(503, "BUSY: wait for in-flight device work")

    @staticmethod
    def _freeze_handoff(lease):
        if not lease.get("_frozen_for_handoff"):
            lease["_handoff_tx_id"] = uuid4().hex
            lease["_frozen_for_handoff"] = True

    def _prepare_handoff(self, body, key):
        client = required_text(body, "client_id")
        owner = body.get("shutdown_owner")
        if owner not in OWNERS:
            raise HubError(400, "Invalid shutdown_owner")
        self._check_pending(key)
        hold = self._isolations.get(key)
        if body.get("lease_id") is not None:
            if hold is not None:
                raise HubError(423, hold["reason"])
            lease = self._lease(body, key)
            if lease["shutdown_owner"] != owner:
                raise HubError(403, "Shutdown owner does not match the lease")
            if any(other is not lease for other in self._holders(key)):
                raise HubError(409, "Other clients still depend on this resource")
            self._freeze_handoff(lease)
            self._renew(lease)
            self._persist()
            return {"lease": self._public_lease(lease)}
        if hold:
            token = body.get("handoff_token")
            if (not isinstance(token, str) or not token.isascii() or hold["shutdown_owner"] != owner
                    or hold.get("handoff_client") != client
                    or not compare_digest(token, hold.get("handoff_token", ""))):
                raise HubError(423, hold["reason"])
        if self._holders(key):
            raise HubError(409, "Resource already leased")
        # A reservation for observing/handing off an unleased resource never authorizes a write or cleanup.
        return self._new_lease(key, client, owner, 15.0, handoff_only=True)

    def _lease_route(self, path, body):
        if path in ("/lease/acquire", "/lease/check_degrade", "/lease/isolate", "/lease/prepare_handoff"):
            key = self._key(body, required_text(body, "resource_type"))
            if path == "/lease/acquire":
                return self._acquire(body, key)
            if path == "/lease/prepare_handoff":
                return self._prepare_handoff(body, key)
            client = required_text(body, "client_id")
            others = [lease for lease in self._holders(key) if lease["client_id"] != client]
            if path == "/lease/check_degrade":
                allowed = key[0] != "blackbody" or body.get("new_mode") != "manual" or not others
                return {"allowed": allowed, "reason": "" if allowed else "Other clients hold thermal leases"}

            self._check_pending(key)
            holder = self._lease(body, key)
            if others:
                raise HubError(409, "Other clients still depend on this resource")
            self._mark_isolated(key, required_text(body, "reason"), holder["shutdown_owner"])
            self._retire(holder)
            self._persist()
            return {"isolated": True}

        if path not in ("/lease/heartbeat", "/lease/release"):
            raise HubError(404, "Unknown route")
        lease = self._lease(body)
        if path == "/lease/heartbeat":
            isolation = self._isolations.get(lease["_key"])
            if isolation is not None and not lease.get("_handoff_only"):
                raise HubError(423, isolation["reason"])
            self._renew(lease)
            self._persist()
            return {"lease": self._public_lease(lease)}

        handoff = body.get("handoff_to")
        if handoff is not None and handoff not in OWNERS:
            raise HubError(400, "Invalid handoff_to")
        key = lease["_key"]
        if handoff in ("operator", "external"):
            self._check_pending(key)
            if any(other is not lease for other in self._holders(key)):
                raise HubError(409, "Other clients still depend on this resource")
        if handoff == "software":
            if lease.get("_frozen_for_handoff"):
                token = body.get("cancel_handoff_tx_id")
                expected = lease.get("_handoff_tx_id")
                if (not expected or not isinstance(token, str) or not token.isascii()
                        or not compare_digest(token, expected)):
                    raise HubError(409, "Frozen handoff requires its explicit cancellation credential")
            if lease["shutdown_owner"] != "software" or lease.get("_handoff_only"):
                raise HubError(403, "Read-only lease cannot request software shutdown")
        self._retire(lease, handoff)
        reply = {"released": True, "cleanup_pending": key in self._pending}
        if handoff in ("operator", "external"):
            token = uuid4().hex
            self._isolations[key].update(handoff_client=lease["client_id"], handoff_token=token)
            reply["handoff_token"] = token
        waiter = None
        if handoff == "software" and key in self._pending:
            waiter = Future()
            self._cleanup_waiters[key] = waiter
        try:
            self._commit_safety()
        except Exception:
            if waiter is not None:
                self._cleanup_waiters.pop(key, None)
            raise
        return waiter if waiter is not None else reply

    def dispatch(self, method, path, body, *, admin):
        if method == "GET":
            if path == "/health":
                with self._lock:
                    return {"ok": not self._closed.is_set() and self._storage_error is None,
                            **self._ledger_status()}
            if path == "/pv":
                return self.snapshot()
            raise HubError(404, "Unknown route")

        if path in ("/power/read", "/power/output", "/dmm/read", "/blackbody/read", "/blackbody/set"):
            key = self._key(body, path.split("/")[1])
            if path == "/power/output" and type(body.get("enabled")) is not bool:
                raise HubError(400, "enabled must be a boolean")
            priority = 0 if path == "/power/output" and not body["enabled"] else 10
            return self._queued(key, body, lambda bench, deadline, fence=None, state=None: self._device_operation(
                bench, deadline, path, body, key, fence, state), priority, power_output=path == "/power/output",
                write=path in ("/power/output", "/blackbody/set"))

        if path == "/admin/clear_isolation":
            if not admin:
                raise HubError(403, "Administrator token required")
            key = self._key(body, required_text(body, "resource_type"))
            return self._queued(key, body, lambda bench, deadline: self._clear_isolation(bench, deadline, key), 0)

        with self._lock:
            self._ready()
            self._expire()
            result = self._lease_route(path, body)
        if isinstance(result, Future):
            try:
                return result.result(timeout=self.request_timeout_s)
            except FutureTimeout as error:
                raise HubError(503, "BUSY: lease retired; cleanup is still in progress") from error
        return result


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


class HubHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        hub = self.server.hub
        if not hub._http_slots.acquire(blocking=False):
            self._reply(503, b'{"error":"BUSY: HTTP request limit reached"}')
            return
        try:
            self._reply(*self._response(hub, method))
        finally:
            hub._http_slots.release()

    def _response(self, hub, method):
        try:
            path = urlsplit(self.path).path
        except ValueError:
            return 400, b'{"error":"Invalid request path"}'
        try:
            supplied = self.headers.get("X-Hub-Token", "").encode("utf-8")
            admin = hub.admin_token is not None and compare_digest(supplied, hub.admin_token)
            if not admin and not compare_digest(supplied, hub.token):
                raise HubError(401, "Invalid Hub token")
            body = {}
            if method == "POST":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 16_384 or self.headers.get("Transfer-Encoding"):
                        raise ValueError
                    body = json.loads(self.rfile.read(size), object_pairs_hook=unique_object,
                                      parse_constant=invalid_constant)
                    if not isinstance(body, dict):
                        raise ValueError
                except (ValueError, OSError, RecursionError):
                    raise HubError(400, "Expected a bounded JSON object") from None
            result = hub.dispatch(method, path, body, admin=admin)
            data = json.dumps(result, allow_nan=False).encode("utf-8")
            status = 200
        except HubError as error:
            status, data = error.status, json.dumps({"error": str(error)}).encode("utf-8")
        except Exception:
            LOG.exception("Unexpected BenchHub request failure")
            status, data = 500, b'{"error":"Internal Hub error"}'
        return status, data

    def _reply(self, status, data):
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bench", required=True, type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--sdk-dir", type=Path)
    parser.add_argument("--ledger", type=Path)
    args = parser.parse_args()
    raw = json5.loads(args.bench.read_text(encoding="utf-8-sig"), allow_duplicate_keys=False)
    system = raw.get("default_system") or next(iter(raw.get("systems") or {}), None)
    cfg = load_station(args.bench, system_id=system)
    if "systems" in raw:
        cfg["systems"] = raw["systems"]
    if args.sdk_dir:
        cfg["sdk_dir"] = str(args.sdk_dir.resolve())
    elif raw.get("sdk_dir"):
        cfg["sdk_dir"] = str((args.bench.resolve().parent / raw["sdk_dir"]).resolve())
    hub_cfg = cfg.get("hub", {})
    token = hub_cfg.get("token") or os.environ.get(hub_cfg.get("token_env") or "IR_BENCH_HUB_TOKEN")
    if not token:
        parser.error("Configure hub.token or the Hub token environment variable")
    logging.basicConfig(level=logging.INFO)
    port = args.port if args.port is not None else hub_cfg.get("port", 29200)
    hub = BenchHub(cfg, port=port, token=token,
                   request_timeout_s=hub_cfg.get("request_timeout_s", 5.0),
                   admin_token=os.environ.get("IR_BENCH_HUB_ADMIN_TOKEN"),
                   ledger_path=args.ledger or args.bench.resolve().with_name("hub_ledger.json"))
    try:
        hub.start()
        print(f"BenchHub listening on {hub.url}", flush=True)
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        hub.close()


if __name__ == "__main__":
    main()
