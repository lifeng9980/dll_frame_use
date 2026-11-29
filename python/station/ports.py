"""Unified direct vs BenchHub loopback instrument ports (same semantics, zero fallback)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def _poll_blackbody_stable(read_fn, target_c, tolerance_c, stable_window_ms, timeout_ms,
                           require_device_stable, source, setpoint_readback_c=None, cancel_event=None):
    for val, name in ((target_c, "target_c"),):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} 必须为有限数值，当前为 {val!r}")
    if isinstance(tolerance_c, bool) or not isinstance(tolerance_c, (int, float)) or not math.isfinite(float(tolerance_c)) or float(tolerance_c) <= 0:
        raise ValueError(f"tolerance_c 必须为有限正数，当前为 {tolerance_c!r}")
    if isinstance(stable_window_ms, bool) or not isinstance(stable_window_ms, (int, float)) or not math.isfinite(float(stable_window_ms)) or float(stable_window_ms) < 0:
        raise ValueError(f"stable_window_ms 必须为有限非负数，当前为 {stable_window_ms!r}")
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)) or not math.isfinite(float(timeout_ms)) or float(timeout_ms) <= 0:
        raise ValueError(f"timeout_ms 必须为有限正数，当前为 {timeout_ms!r}")
    deadline = time.monotonic() + max(0.05, float(timeout_ms) / 1000.0)
    window_s = max(0.0, float(stable_window_ms) / 1000.0)
    in_band_since = None
    last_reading = None
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("黑体等稳已取消")
        last_reading = read_fn()
        in_tol = abs(float(last_reading["actual_c"]) - float(target_c)) <= float(tolerance_c)
        dev_ok = (not require_device_stable) or bool(last_reading["stable"])
        now = time.monotonic()
        if in_tol and dev_ok:
            if in_band_since is None:
                in_band_since = now
            if (now - in_band_since) >= window_s:
                return {
                    "source": source or last_reading.get("source") or "real",
                    "target_c": float(target_c),
                    "setpoint_readback_c": float(
                        last_reading["setpoint_c"] if setpoint_readback_c is None else setpoint_readback_c
                    ),
                    "actual_c": float(last_reading["actual_c"]),
                    "device_stable": bool(last_reading["stable"]),
                    "tolerance_c": float(tolerance_c),
                    "stable_window_ms": int(stable_window_ms),
                    "timeout_ms": int(timeout_ms),
                    "stabilized_mono_ns": time.monotonic_ns(),
                    "stabilized_utc": datetime.now(timezone.utc).isoformat(),
                }
        else:
            in_band_since = None
        if now >= deadline:
            raise TimeoutError(
                f"黑体等待 {target_c:.2f}±{tolerance_c:.2f} °C 超时 "
                f"(last_actual={last_reading.get('actual_c')}, stable={last_reading.get('stable')})"
            )
        time.sleep(0.05)


class DirectInstrumentPort:
    """Direct in-process SDK wrapper port for non-shared bench setups."""

    def __init__(self, bench_fn):
        self._bench_fn = bench_fn

    def read_power(self, device_id, device_cfg, channel):
        return self._bench_fn().read_power(device_id, device_cfg, channel)

    def set_power_output(self, device_id, device_cfg, channel, enabled, **_ignored):
        return self._bench_fn().set_power_output(device_id, device_cfg, channel, enabled)

    def current_lease_id(self, _resource_type, _device_id, _channel=None):
        """Direct ports own the endpoint in-process: there is no Hub lease to track."""
        return None

    def read_dmm(self, device_id, device_cfg):
        return self._bench_fn().read_dmm(device_id, device_cfg)

    def read_blackbody(self, device_id, device_cfg):
        return self._bench_fn().read_blackbody(device_id, device_cfg)

    def set_blackbody(self, device_id, device_cfg, target_c):
        return self._bench_fn().set_blackbody(device_id, device_cfg, target_c)

    def stabilize_blackbody(self, device_id, device_cfg, target_c, tolerance_c,
                            stable_window_ms, timeout_ms, require_device_stable=True,
                            *, read_only=False, cancel_event=None, reserve_condition=True):
        bench = self._bench_fn()
        if not read_only:
            return bench.stabilize_blackbody(
                device_id, device_cfg, target_c, tolerance_c,
                stable_window_ms, timeout_ms, require_device_stable,
            )
        source = device_cfg.get("source") or "real"
        return _poll_blackbody_stable(
            lambda: bench.read_blackbody(device_id, device_cfg),
            target_c,
            tolerance_c,
            stable_window_ms,
            timeout_ms,
            require_device_stable,
            source,
            cancel_event=cancel_event,
        )

    def release_role_leases(self, *_a, **_k):
        return None

    def can_degrade_blackbody_to_manual(self, _device_id):
        return True, "direct"

    def verify_leases_active(self, _keys):
        return None

    def close(self):
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class HubInstrumentPort:
    """Loopback HTTP client port talking to BenchHub for Mode B shared instruments."""

    def __init__(self, hub_url: str, token: str, client_id: str,
                 lease_ttl_s: float = 15.0, timeout_s: float = 5.0):
        parsed = urllib.parse.urlparse(hub_url)
        if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
            raise ValueError(f"HubInstrumentPort 只允许本机回环 http://127.0.0.1，实际为 {hub_url!r}")
        if parsed.port is None or not 1 <= parsed.port <= 65535:
            raise ValueError(f"HubInstrumentPort URL 必须包含 1..65535 端口，实际为 {hub_url!r}")
        if isinstance(lease_ttl_s, bool) or not isinstance(lease_ttl_s, (int, float)) or not math.isfinite(lease_ttl_s) or lease_ttl_s < 0.25:
            raise ValueError(f"lease_ttl_s 必须 >= 0.25s 有限数，当前为 {lease_ttl_s!r}")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError(f"timeout_s 必须为正有限数，当前为 {timeout_s!r}")
        self.hub_url = hub_url.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.token = str(token)
        self.client_id = str(client_id)
        self.lease_ttl_s = float(lease_ttl_s)
        self.timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._leases = {}
        self._lease_errors = {}
        self._handoff_tokens = {}
        self._closed = False
        self._stop_hb = threading.Event()
        self._hb_thread = None
        self.last_heartbeat_error = None

    def _start_heartbeat_locked(self):
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        interval = min(2.0, self.lease_ttl_s / 4.0)

        hb_timeout = min(self.timeout_s, max(0.05, self.lease_ttl_s / 3.0))

        def renew(key, lease_id):
            if self._stop_hb.is_set():
                return
            error = None
            try:
                self._request("POST", "/lease/heartbeat", {
                    "client_id": self.client_id,
                    "lease_id": lease_id,
                }, timeout_s=hb_timeout)
            except Exception as exc:
                error = str(exc)
            with self._lock:
                current = self._leases.get(key)
                if current is None or current["lease_id"] != lease_id or self._closed:
                    return
                if error is None:
                    self._lease_errors.pop(key, None)
                else:
                    self._lease_errors[key] = error
                self.last_heartbeat_error = next(iter(self._lease_errors.values()), None)

        def _beat():
            pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="BenchHub-heartbeat")
            pending = {}
            try:
                while not self._stop_hb.wait(interval):
                    with self._lock:
                        if self._closed:
                            return
                        items = [(key, info["lease_id"]) for key, info in self._leases.items()]
                    pending = {item: future for item, future in pending.items() if not future.done()}
                    for item in items:
                        if item not in pending:
                            pending[item] = pool.submit(renew, *item)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        self._hb_thread = threading.Thread(target=_beat, daemon=True)
        self._hb_thread.start()

    def _request(self, method: str, path: str, payload: dict | None = None, *, timeout_s: float | None = None) -> dict:
        req_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        if payload is not None and path in ("/power/read", "/power/output", "/dmm/read",
                                            "/blackbody/read", "/blackbody/set"):
            payload = {"deadline_mono": time.monotonic() + req_timeout, **payload}
        data = None if payload is None else json.dumps(payload, allow_nan=False).encode("utf-8")
        headers = {"X-Hub-Token": self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.hub_url}{path}", data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=req_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
                msg = body.get("error") or raw
            except Exception:
                msg = raw
            if err.code in (401, 403, 410):
                raise PermissionError(f"BenchHub ({err.code}): {msg}") from err
            if err.code == 409:
                raise RuntimeError(f"BenchHub 资源冲突 (409): {msg}") from err
            if err.code == 423:
                raise RuntimeError(f"BenchHub 资源已隔离 (423): {msg}") from err
            raise RuntimeError(f"BenchHub ({err.code}): {msg}") from err
        except (urllib.error.URLError, OSError) as err:
            raise ConnectionError(f"无法连接 BenchHub ({self.hub_url}): {err}") from err

    def has_lease(self, resource_type: str, device_id: str, channel: int | None = None) -> bool:
        with self._lock:
            return (resource_type, device_id, channel) in self._leases

    def current_lease_id(self, resource_type, device_id, channel=None):
        """Lease identity currently held for this endpoint (``None`` when none).

        Needed to tell "the lease we already had" apart from "the lease a failed write acquired",
        so a failure path retires exactly the one it created and never someone else's.
        """
        with self._lock:
            lease = self._leases.get((resource_type, device_id, channel))
            return lease["lease_id"] if lease else None

    def has_active_leases(self) -> bool:
        """True when this client still holds Hub leases (an isolated local release would orphan)."""
        with self._lock:
            return bool(self._leases)

    def ensure_lease(self, resource_type: str, device_id: str, channel: int | None = None, *,
                     shutdown_owner: str = "software", target_c: float | None = None,
                     tolerance_c: float | None = None, depends_on: dict | None = None) -> dict:
        key = (resource_type, device_id, channel)
        with self._lock:
            if self._closed:
                raise RuntimeError("HubInstrumentPort 已关闭，禁止申请租约")
            existing = self._leases.get(key)
            if existing is not None:
                if existing["shutdown_owner"] != shutdown_owner:
                    raise PermissionError("Cannot change the shutdown owner of a cached lease")
                same_dep = (existing.get("depends_on") or None) == (depends_on or None)
                if same_dep and (resource_type != "blackbody" or (
                    existing["target_c"] == target_c and existing["tolerance_c"] == tolerance_c
                )):
                    return dict(existing)
            req_body = {
                "client_id": self.client_id,
                "resource_type": resource_type,
                "device_id": device_id,
                "channel": channel,
                "ttl_s": self.lease_ttl_s,
                "shutdown_owner": shutdown_owner,
                "target_c": target_c,
                "tolerance_c": tolerance_c,
                "lease_id": existing["lease_id"] if existing else None,
            }
            if depends_on is not None:
                req_body["depends_on"] = dict(depends_on)
        # Network I/O outside lock so heartbeat / other operations are never starved.
        reply = self._request("POST", "/lease/acquire", req_body)
        lease = dict(reply["lease"])
        rollback = False
        with self._lock:
            if self._closed:
                rollback = True
            else:
                self._leases[key] = lease
                self._start_heartbeat_locked()
        if rollback:
            try:
                self._request("POST", "/lease/release", {
                    "client_id": self.client_id,
                    "lease_id": lease["lease_id"],
                    "handoff_to": None,
                })
            except Exception:
                pass
            raise RuntimeError("HubInstrumentPort 已在租约获取期间关闭")
        return dict(lease)

    def prepare_handoff(self, resource_type, device_id, channel, shutdown_owner):
        key = (resource_type, device_id, channel)
        with self._lock:
            if self._closed:
                raise RuntimeError("HubInstrumentPort 已关闭，禁止准备交接")
            existing = self._leases.get(key)
            req_body = {
                "client_id": self.client_id,
                "resource_type": resource_type,
                "device_id": device_id,
                "channel": channel,
                "shutdown_owner": shutdown_owner,
                "handoff_token": self._handoff_tokens.get(key),
                "lease_id": existing["lease_id"] if existing else None,
            }
        # Always inform Hub before readback so existing write authority is frozen immediately.
        reply = self._request("POST", "/lease/prepare_handoff", req_body)
        lease = dict(reply["lease"])
        lease.setdefault("frozen_for_handoff", True)
        rollback = False
        with self._lock:
            if self._closed:
                rollback = True
            else:
                self._leases[key] = lease
                self._start_heartbeat_locked()
        if rollback:
            try:
                self._request("POST", "/lease/release", {
                    "client_id": self.client_id,
                    "lease_id": lease["lease_id"],
                    "handoff_to": None,
                })
            except Exception:
                pass
            raise RuntimeError("HubInstrumentPort 已关闭")
        return dict(lease)

    def verify_leases_active(self, keys):
        pending = []
        with self._lock:
            if self._closed:
                raise RuntimeError("HubInstrumentPort 已关闭，无法核验租约")
            for key in keys:
                norm = (key[0], key[1], int(key[2]) if key[2] is not None else None)
                lease = self._leases.get(norm)
                if lease is None:
                    raise PermissionError(f"缺少活跃 Hub 租约: {norm}")
                hb_err = self._lease_errors.get(norm)
                if hb_err:
                    raise RuntimeError(f"Hub 租约心跳曾在采集窗口内失败 ({norm}): {hb_err}")
                pending.append((norm, lease["lease_id"]))
        for norm, lease_id in pending:
            reply = self._request(
                "POST",
                "/lease/heartbeat",
                {"client_id": self.client_id, "lease_id": lease_id},
            )
            refreshed = dict(reply["lease"])
            with self._lock:
                cur = self._leases.get(norm)
                if cur is not None and cur["lease_id"] == lease_id:
                    if cur.get("frozen_for_handoff") and not refreshed.get("frozen_for_handoff"):
                        refreshed["frozen_for_handoff"] = True
                    if cur.get("handoff_tx_id") and not refreshed.get("handoff_tx_id"):
                        refreshed["handoff_tx_id"] = cur["handoff_tx_id"]
                    self._leases[norm] = refreshed
                self._lease_errors.pop(norm, None)

    def drop_cached_lease(self, resource_type: str, device_id: str, channel: int | None = None):
        with self._lock:
            key = (resource_type, device_id, channel)
            self._leases.pop(key, None)
            self._lease_errors.pop(key, None)

    def release_lease(self, resource_type: str, device_id: str, channel: int | None = None,
                      handoff_to: str | None = None, cancel_handoff_tx_id: str | None = None):
        key = (resource_type, device_id, channel)
        with self._lock:
            lease = self._leases.get(key)
            if lease is None:
                return None
            lease_id = lease["lease_id"]
        req_body = {
            "client_id": self.client_id,
            "lease_id": lease_id,
            "handoff_to": handoff_to,
        }
        if cancel_handoff_tx_id is not None:
            req_body["cancel_handoff_tx_id"] = cancel_handoff_tx_id
        reply = self._request("POST", "/lease/release", req_body)
        with self._lock:
            cur = self._leases.get(key)
            if cur is not None and cur["lease_id"] == lease_id:
                del self._leases[key]
            self._lease_errors.pop(key, None)
            if reply.get("handoff_token"):
                self._handoff_tokens[key] = reply["handoff_token"]
        return reply

    def isolate_lease(self, resource_type, device_id, channel, reason):
        key = (resource_type, device_id, channel)
        with self._lock:
            lease = self._leases.get(key)
            if lease is None:
                return None
            lease_id = lease["lease_id"]
        reply = self._request("POST", "/lease/isolate", {
            "client_id": self.client_id,
            "lease_id": lease_id,
            "resource_type": resource_type,
            "device_id": device_id,
            "channel": channel,
            "reason": str(reason)[:256],
        })
        with self._lock:
            cur = self._leases.get(key)
            if cur is not None and cur["lease_id"] == lease_id:
                del self._leases[key]
        return reply

    def release_role_leases(self, role_name: str, device_id: str | None, channel: int | None = None,
                            handoff_to: str | None = None, cancel_handoff_tx_id: str | None = None):
        if device_id is None:
            return None
        if channel is not None:
            return self.release_lease("power", device_id, channel, handoff_to=handoff_to,
                                      cancel_handoff_tx_id=cancel_handoff_tx_id)
        if role_name == "blackbody":
            return self.release_lease("blackbody", device_id, None, handoff_to=handoff_to,
                                      cancel_handoff_tx_id=cancel_handoff_tx_id)
        if role_name == "dmm":
            return self.release_lease("dmm", device_id, None, handoff_to=handoff_to,
                                      cancel_handoff_tx_id=cancel_handoff_tx_id)
        return None

    def can_degrade_blackbody_to_manual(self, device_id: str):
        reply = self._request("POST", "/lease/check_degrade", {
            "client_id": self.client_id,
            "resource_type": "blackbody",
            "device_id": device_id,
            "new_mode": "manual",
        })
        return bool(reply["allowed"]), str(reply.get("reason") or "")

    def read_power(self, device_id, device_cfg, channel):
        # Allow read-only telemetry even without exclusive write lease if channel is owned or attach-readable.
        with self._lock:
            lease = self._leases.get(("power", device_id, int(channel)))
            lease_id = lease["lease_id"] if lease else None
        reply = self._request("POST", "/power/read", {
            "client_id": self.client_id,
            "device_id": device_id,
            "channel": int(channel),
            "lease_id": lease_id,
        })
        return reply["reading"]

    def set_power_output(self, device_id, device_cfg, channel, enabled, *, depends_on=None):
        lease = self.ensure_lease("power", device_id, int(channel), depends_on=depends_on)
        reply = self._request("POST", "/power/output", {
            "client_id": self.client_id,
            "device_id": device_id,
            "channel": int(channel),
            "enabled": bool(enabled),
            "lease_id": lease["lease_id"],
            "epoch": lease["epoch"],
        })
        return reply["reading"]

    def read_dmm(self, device_id, device_cfg):
        with self._lock:
            lease = self._leases.get(("dmm", device_id, None))
            lease_id = lease["lease_id"] if lease else None
        reply = self._request("POST", "/dmm/read", {
            "client_id": self.client_id,
            "device_id": device_id,
            "lease_id": lease_id,
        })
        return float(reply["value"])

    def read_blackbody(self, device_id, device_cfg):
        with self._lock:
            lease = self._leases.get(("blackbody", device_id, None))
            lease_id = lease["lease_id"] if lease else None
        reply = self._request("POST", "/blackbody/read", {
            "client_id": self.client_id,
            "device_id": device_id,
            "lease_id": lease_id,
        })
        reading = dict(reply["reading"])
        if device_cfg and "source" in device_cfg:
            reading["source"] = device_cfg["source"]
        return reading

    def set_blackbody(self, device_id, device_cfg, target_c, *, tolerance_c=0.5):
        lease = self.ensure_lease(
            "blackbody", device_id, None,
            shutdown_owner="software", target_c=float(target_c), tolerance_c=float(tolerance_c),
        )
        reply = self._request("POST", "/blackbody/set", {
            "client_id": self.client_id,
            "device_id": device_id,
            "target_c": float(target_c),
            "tolerance_c": float(tolerance_c),
            "lease_id": lease["lease_id"],
            "epoch": lease["epoch"],
        })
        return float(reply["setpoint_c"])

    def stabilize_blackbody(self, device_id, device_cfg, target_c, tolerance_c,
                            stable_window_ms, timeout_ms, require_device_stable=True,
                            *, read_only=False, cancel_event=None, reserve_condition=True):
        setpoint_c = None
        if read_only:
            if reserve_condition:
                self.ensure_lease("blackbody", device_id, shutdown_owner="external",
                                  target_c=float(target_c), tolerance_c=float(tolerance_c))
        else:
            setpoint_c = self.set_blackbody(device_id, device_cfg, target_c, tolerance_c=tolerance_c)
        source = (device_cfg or {}).get("source") or "real"
        return _poll_blackbody_stable(
            lambda: self.read_blackbody(device_id, device_cfg),
            target_c,
            tolerance_c,
            stable_window_ms,
            timeout_ms,
            require_device_stable,
            source,
            setpoint_readback_c=setpoint_c,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _close_sort_key(lease):
        rtype = lease.get("resource_type")
        if rtype == "power":
            rank = 1 if lease.get("depends_on") else 0
        elif rtype == "blackbody":
            rank = 2
        else:
            rank = 3
        return (rank, -int(lease.get("epoch") or 0))

    def close(self):
        with self._lock:
            self._closed = True
            leases = sorted(self._leases.values(), key=self._close_sort_key)
        self._stop_hb.set()
        if self._hb_thread is not None and self._hb_thread.is_alive():
            self._hb_thread.join(1.0)
        for lease in leases:
            try:
                handoff = None if lease.get("frozen_for_handoff") else lease.get("shutdown_owner")
                self.release_lease(
                    lease["resource_type"],
                    lease["device_id"],
                    lease.get("channel"),
                    handoff_to=handoff,
                )
            except Exception:
                pass
