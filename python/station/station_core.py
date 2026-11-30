"""L3 station core: hardware session, safety state machine and attempt archive (zero Qt).

This module is the Qt-free business core of the station.  It owns everything that touches
hardware or the attempt archive -- role ownership, the write-uncertain guard, the power
dependency chain (``detector_power`` before ``cooler_power``), ``Station.run()`` and the
traceability fields written into ``result.json`` -- and imports **no** GUI toolkit, so it can be
used head-less from tests, CLI helpers and the production-test purposes.

Layers
------
``station_core`` (L3, this module) -> ``bench`` / ``sdk_binding`` (L1) -> ``IR_station.dll``.
The PySide6 shell lives in :mod:`gui` (L3.5) and :mod:`app` is a thin backwards-compatible
re-export of both.
"""
import csv
import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

import numpy as np

from bench import Bench, DETECTOR_STEPS, DRIVER_KINDS, POWER_DRIVERS, STEPS, commands, read_profile
from sdk_binding import (canonical_sha256, is_cancelled_error, station_config_fingerprint,
                        traceability_metadata)
from config_loader import (  # noqa: F401
    VALID_ROLE_MODES,
    _is_power_role,
    canonical_endpoint_key,
    load_station,
    normalize_station_config,
)
from ownership import (
    HandoffLedger,
    LedgerCorruptError,
    RoleOwnership,
    SHUTDOWN_OWNER_FOR_MODE,
    validate_degradation_transition,
    validate_symmetric_power_handoff,
)
from ports import DirectInstrumentPort, HubInstrumentPort
from powers import (
    DEFAULT_POWER_OFF_MAX_CURRENT_A,
    PowerRoleBinding,
    check_power_off_reading,
    expect_rating,
    validate_power_off_limit,
)


DEFAULT_STATION = Path(__file__).resolve().parents[2] / "station.json"

__all__ = [
    "Bench",
    "DEFAULT_STATION",
    "DETECTOR_STEPS",
    "DRIVER_KINDS",
    "DirectInstrumentPort",
    "HandoffLedger",
    "HubInstrumentPort",
    "LedgerCorruptError",
    "POWER_DRIVERS",
    "PowerRoleBinding",
    "RoleOwnership",
    "SHUTDOWN_OWNER_FOR_MODE",
    "STEPS",
    "PurposeCancelledError",
    "Station",
    "VALID_ROLE_MODES",
    "_finite_number",
    "_is_power_role",
    "_validate_manual_ack",
    "canonical_endpoint_key",
    "canonical_sha256",
    "commands",
    "expect_rating",
    "load_station",
    "normalize_station_config",
    "read_profile",
    "traceability_metadata",
    "validate_degradation_transition",
    "validate_symmetric_power_handoff",
]


class PurposeCancelledError(RuntimeError):
    """Operator cancellation signal shared by the guarded ``Station`` waits and the purposes.

    Defined at L3 so a cancelled start-up wait inside :class:`Station` raises the same error the
    purpose engine classifies as ``cancelled`` (and never as a hardware failure).  The optional
    ``cleanup_error``/``summary`` attributes are attached by
    :func:`purposes.common.execute_purpose` when a cancellation leaves diagnostic artifacts.
    """

    def __init__(self, message="操作员已取消当前目的", *, cleanup_error=None, summary=None):
        super().__init__(message)
        self.cleanup_error = cleanup_error
        self.summary = summary


def _off_check(reading, threshold):
    """Strict OFF evidence (``enabled is False`` + finite ``|current| <= threshold``)."""
    passed, reason, current = check_power_off_reading(reading, threshold)
    return {"phase": "off",
            "enabled": reading.get("enabled") if isinstance(reading, dict) else None,
            "current_a": current,
            "threshold_a": float(threshold),
            "reason": reason,
            "passed": bool(passed)}


def _check_cancel(cancel_event):
    """Raise :class:`PurposeCancelledError` when the operator cancelled the running purpose."""
    if cancel_event is not None and cancel_event.is_set():
        raise PurposeCancelledError("操作员已取消当前目的")


def _wait_or_cancel(seconds, cancel_event=None):
    """Cancellable wait used by the guarded hardware entry points."""
    seconds = float(seconds or 0.0)
    if seconds <= 0:
        if cancel_event is not None and cancel_event.is_set():
            raise PurposeCancelledError("操作员已取消当前目的")
        return
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise PurposeCancelledError("操作员已取消当前目的")


def _finite_number(value, name, *, min_val=None, exclusive_min=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值，当前为 {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} 必须为有限数值，当前为 {value!r}")
    if min_val is not None:
        if exclusive_min and num <= min_val:
            raise ValueError(f"{name} 必须大于 {min_val}，当前为 {num}")
        if not exclusive_min and num < min_val:
            raise ValueError(f"{name} 不能小于 {min_val}，当前为 {num}")
    return num


def _validate_manual_ack(role_name, action, ans):
    if ans is True:
        return {"confirmed": True, "operator": "operator"}
    if isinstance(ans, dict):
        if ans.get("confirmed") is not True:
            raise RuntimeError(f"操作员拒绝或取消了 {role_name} 的人工确认 ({action})")
        operator = str(ans.get("operator") or "").strip()
        if not operator:
            raise ValueError(f"{role_name} 人工确认缺少有效的 operator")
        return {**ans, "operator": operator}
    raise RuntimeError(f"操作员拒绝或取消了 {role_name} 的人工确认 ({action})")


class Station:
    def __init__(self, config, log, *, hub_port=None, manual_confirm_cb=None, restore_ledger=True):
        self.config, self.log = config, log
        self.sdk = None
        self.supplies = {}
        self.applied = {}
        #: Evidence of the last **successful complete** controlled initialisation of this session
        #: (config/profile/detector link/DUT).  Cleared by close, power-off, write_uncertain and
        #: handoff; partial timing/gpol writes never create it.
        self._init_evidence = None
        self.pending_discard = 0
        self.detector_ready_after = 0.0
        self.state = "READY"
        self.write_uncertain = False
        # Execution-ownership reservation (set only by ``begin_measurement``; released on run exit).
        self._measure_owner = None
        self.attempt_counter = 0
        self._in_native_recipe = False
        self._op_lock = threading.RLock()
        self._direct_port = DirectInstrumentPort(self.bench)
        self._hub_port = hub_port
        self.manual_confirm_cb = manual_confirm_cb
        self._hub_client_id = config.get("hub_client_id") or f"{config.get('system_id') or 'station'}-{os.getpid()}-{uuid4().hex[:6]}"
        self.ownership = {
            name: RoleOwnership.from_role(name, cfg)
            for name, cfg in (config.get("roles") or {}).items()
        }
        self._validate_shared_power_topology()
        out_dir = config.get("output_dir")
        self.handoff_ledger = HandoffLedger(Path(out_dir) / "handoff_ledger.jsonl") if out_dir else None
        self.handoff_events = []
        self._epoch_baselines = {
            name: {"on_commands": 0, "off_commands": 0}
            for name in self.ownership
        }
        if restore_ledger and self.handoff_ledger is not None:
            self._restore_ownership_from_ledger()

    def _validate_shared_power_topology(self):
        roles = self.config.get("roles") or {}
        devices = self.config.get("devices") or {}
        cooler_cfg = roles.get("cooler_power") or {}
        cooler_dev = cooler_cfg.get("device")
        if (cooler_dev is not None
                and self._role_mode("cooler_power") == "managed"
                and devices.get(cooler_dev, {}).get("shared")
                and "detector_power" in roles):
            det_cfg = roles["detector_power"] or {}
            det_dev = det_cfg.get("device")
            if det_dev is None or not devices.get(det_dev, {}).get("shared"):
                raise ValueError(
                    f"cooler_power 使用 shared 设备 {cooler_dev!r} 时，"
                    "detector_power 同样必须绑定 shared 设备（否则 Hub 无法在自动断电前核验探测器已断电）"
                )

    def _endpoint_key_for_role(self, role_name):
        role_cfg = (self.config.get("roles") or {}).get(role_name) or {}
        dev_id = role_cfg.get("device")
        if dev_id is None:
            return None
        dev_cfg = (self.config.get("devices") or {}).get(dev_id) or {}
        driver = dev_cfg.get("driver")
        conn = dev_cfg.get("connection")
        if not driver or not isinstance(conn, dict) or not conn.get("type"):
            return None
        try:
            return canonical_endpoint_key(driver, conn)
        except Exception:
            return None

    def _restore_ownership_from_ledger(self):
        sys_id = self.config.get("system_id")
        roles_cfg = self.config.get("roles") or {}
        try:
            entries = self.handoff_ledger.read_all()
        except LedgerCorruptError as err:
            for own in self.ownership.values():
                own.isolated = True
                own.isolated_reason = str(err)
                own.write_authority = False
            return
        ep_by_role = {role: self._endpoint_key_for_role(role) for role in self.ownership}
        for entry in entries:
            entry_ep = entry.get("endpoint_key")
            matched = []
            for role, own in self.ownership.items():
                cur_ep = ep_by_role.get(role)
                ep_match = (cur_ep is not None and entry_ep is not None
                            and entry_ep == cur_ep and entry.get("channel") == own.channel)
                role_match = (role == entry.get("role")
                              and ("system_id" not in entry or entry["system_id"] == sys_id)
                              and (entry.get("device_id"), entry.get("channel")) == (own.device_id, own.channel))
                if ep_match or role_match:
                    matched.append((role, own))
            status = entry.get("commit_status")
            for role, own in matched:
                if status in ("preparing", "aborted_unknown"):
                    own.isolated = True
                    default_msg = "上次交接未提交即中断" if status == "preparing" else "上次交接未知中止"
                    own.isolated_reason = str(entry.get("error") or entry.get("reason") or default_msg)
                    own.write_authority = False
                elif status == "committed":
                    new_mode = entry.get("new_mode")
                    if new_mode in VALID_ROLE_MODES:
                        own.isolated = False
                        own.isolated_reason = None
                        own.degraded_from = entry.get("old_mode") or own.mode
                        own.mode = new_mode
                        own.write_authority = (new_mode == "managed")
                        own.shutdown_owner = entry.get("new_shutdown_owner") or SHUTDOWN_OWNER_FOR_MODE[new_mode]
                        own.ownership_epoch = max(own.ownership_epoch, int(entry.get("new_epoch") or 0))
                        own.last_handoff_utc = entry.get("timestamp_utc")
                        if isinstance(roles_cfg.get(role), dict):
                            roles_cfg[role]["mode"] = new_mode

    def bench(self):
        if self.sdk is None:
            self.sdk = Bench(self.config)
        return self.sdk

    def hub_port(self):
        if self._hub_port is None:
            hub_cfg = self.config.get("hub") or {}
            host = hub_cfg.get("host", "127.0.0.1")
            port = hub_cfg.get("port")
            if port is None:
                raise RuntimeError("使用 shared 设备必须配置 hub.port")
            token_env = hub_cfg.get("token_env") or "IR_BENCH_HUB_TOKEN"
            token = hub_cfg.get("token") or os.environ.get(token_env)
            if not token:
                raise RuntimeError(f"使用 shared 设备必须配置 hub.token 或 {token_env}")
            ttl_s = float(hub_cfg.get("lease_ttl_s", 15.0))
            timeout_s = float(hub_cfg.get("request_timeout_s", 5.0))
            self._hub_port = HubInstrumentPort(
                f"http://{host}:{int(port)}",
                token=token,
                client_id=self._hub_client_id,
                lease_ttl_s=ttl_s,
                timeout_s=timeout_s,
            )
        return self._hub_port

    def _port_for_cfg(self, device_cfg):
        if (device_cfg or {}).get("shared"):
            return self.hub_port()
        return self._direct_port

    def _role_mode(self, role_name):
        if role_name in self.ownership:
            return self.ownership[role_name].mode
        return ((self.config.get("roles") or {}).get(role_name) or {}).get("mode", "managed")

    def _power_depends_on(self, role_name):
        if role_name != "cooler_power":
            return None
        det_cfg = (self.config.get("roles") or {}).get("detector_power") or {}
        det_dev = det_cfg.get("device")
        det_ch = det_cfg.get("channel")
        if det_dev is None or det_ch is None:
            return None
        if not ((self.config.get("devices") or {}).get(det_dev, {}).get("shared")):
            return None
        return {"resource_type": "power", "device_id": det_dev, "channel": int(det_ch)}

    def power_roles(self):
        roles = self.config.get("roles") or {}
        devices = self.config.get("devices") or {}
        return {
            name: cfg
            for name, cfg in roles.items()
            if _is_power_role(name, devices.get(cfg.get("device"), {}).get("driver"))
        }

    def supply(self, role_name):
        if role_name not in self.supplies:
            role_cfg = self.config["roles"][role_name]
            dev_id = role_cfg.get("device")
            device_cfg = self.config["devices"][dev_id] if dev_id is not None else {}
            self.supplies[role_name] = PowerRoleBinding(
                lambda d=device_cfg: self._port_for_cfg(d),
                role_name,
                role_cfg,
                device_cfg,
                mode=self._role_mode(role_name),
                depends_on=self._power_depends_on(role_name),
            )
        return self.supplies[role_name]

    def read_role_with_retry(self, role_name, max_retries=1, source=None):
        binding = self.supply(role_name)
        last_error = None
        for _ in range(max_retries + 1):
            try:
                state = binding.read(source=source)
                if binding.observation.is_fresh():
                    return state
            except Exception as error:
                last_error = error
        raise RuntimeError(f"{role_name} 回读失败或已陈旧：{last_error}") from last_error

    def power_lease_id(self, role_name):
        """Current Hub lease id for a shared rail (``None`` for direct rails / no lease)."""
        own = self.ownership.get(role_name)
        device_id = getattr(own, "device_id", None) if own is not None else None
        if device_id is None:
            return None
        device_cfg = (self.config.get("devices") or {}).get(device_id) or {}
        if not device_cfg.get("shared"):
            return None
        channel = getattr(own, "channel", None) if own is not None else None
        try:
            return self._port_for_cfg(device_cfg).current_lease_id("power", device_id, channel)
        except Exception:
            return None

    def power_lease_held(self, role_name):
        """Whether this client still holds a Hub write lease for ``role_name`` (F03).

        Kept separate from the physical reading: an already-OFF rail can still hold software
        authority, and that authority must be retired before a dependent rail may be touched.
        Direct (non-shared) ports have no leases and answer ``False``.
        """
        own = self.ownership.get(role_name)
        device_id = getattr(own, "device_id", None) if own is not None else None
        if device_id is None:
            return False
        device_cfg = (self.config.get("devices") or {}).get(device_id) or {}
        if not device_cfg.get("shared"):
            return False
        channel = getattr(own, "channel", None) if own is not None else None
        try:
            return bool(self._port_for_cfg(device_cfg).has_lease("power", device_id, channel))
        except Exception:
            return False

    def _require_detector_power_off_for_cooler_off(self):
        roles = self.config.get("roles") or {}
        if "detector_power" not in roles:
            return
        det_own = self.ownership.get("detector_power")
        if det_own is not None and det_own.isolated:
            raise RuntimeError("detector_power 处于故障隔离状态，状态未知，禁止关断 cooler_power")
        det_mode = self._role_mode("detector_power")
        det_cfg = roles["detector_power"] or {}
        if det_mode == "manual" and det_cfg.get("device") is None:
            # No physical readback instrument is bound: trust only a fresh manual attestation that
            # the operator observed ``enabled is False`` (there is no measured current to verify).
            obs = self.supply("detector_power").observation
            if obs.last_reading is not None and obs.is_fresh() and obs.last_reading.get("enabled") is False:
                return
            raise RuntimeError("detector_power 为 manual 未绑定设备且未确认已断电，禁止关断 cooler_power")
        det_state = self.read_role_with_retry(
            "detector_power",
            max_retries=1,
            source="attach" if det_mode == "attach" else None,
        )
        limit = validate_power_off_limit(
            det_cfg.get("off_current_max_a", DEFAULT_POWER_OFF_MAX_CURRENT_A))
        passed, reason, _current = check_power_off_reading(det_state, limit)
        if not passed:
            if reason == "enabled_output":
                raise RuntimeError("detector_power 仍处于上电状态，禁止关断 cooler_power")
            raise RuntimeError("detector_power 断电核验未通过：实测电流超限或无效，禁止关断 cooler_power")

    def telemetry(self):
        result = {}
        roles = self.config.get("roles") or {}
        keys = [*self.power_roles().keys(), *(("dmm",) if "dmm" in roles else ())]
        for key in keys:
            try:
                mode = self._role_mode(key)
                if key == "dmm":
                    dmm_id = roles["dmm"].get("device")
                    if dmm_id is None:
                        result[key] = f"{mode} (未绑定设备)"
                    else:
                        dmm_cfg = self.config["devices"][dmm_id]
                        result[key] = self._port_for_cfg(dmm_cfg).read_dmm(dmm_id, dmm_cfg)
                else:
                    role_cfg = roles[key]
                    if mode == "manual" and role_cfg.get("device") is None:
                        result[key] = self.supply(key).observation.snapshot()
                    else:
                        result[key] = self.supply(key).read(
                            source="attach" if mode == "attach" else None
                        )
                        if (key == "detector_power" and isinstance(result[key], dict)
                                and result[key].get("enabled") is False):
                            # Only an explicit OFF sample is a candidate; a missing field or a failed
                            # read is *unknown* and must never close a link.  Housekeeping failures
                            # are logged, never turned into a read failure (the sample stands).
                            try:
                                self._release_stale_detector_link(self._detector_role_generation())
                            except Exception as housekeeping_error:
                                self.log("[warn] 陈旧探测器链路释放失败（保留读回）: "
                                         f"{housekeeping_error}")
            except Exception as error:
                result[key] = str(error)
        return result

    def _detector_role_generation(self):
        """Detector role generation ``(mode, epoch, shutdown_owner)`` for stale-close decisions."""
        with self._op_lock:
            own = self.ownership.get("detector")
            if own is None:
                return None
            return {"mode": own.mode, "epoch": own.ownership_epoch,
                    "shutdown_owner": own.shutdown_owner}

    def _release_stale_detector_link(self, observed):
        """Close a stale detector link after an explicit OFF sample -- owner-scoped and re-checked.

        ``observed`` is the *generation* the sample was taken under (mode/epoch/shutdown owner), not
        the sample itself: a handoff between the sample and this call changes it, and the stale
        observation must not tear down the new owner's link.  Freshness is decided by a live re-read
        **inside** the reservation -- only an explicit ``enabled is False`` may close (a missing
        ``enabled`` or a read failure is unknown, never OFF).  No new lock: the reservation is the
        existing owner scope, and a busy owner means "skip the housekeeping", not a telemetry error.
        """
        owner = self._measure_owner
        if owner is not None and owner["thread"] != threading.get_ident():
            return False
        with self._op_lock:
            if (self.state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED")
                    or self._in_native_recipe):
                return False
        try:
            with self._control_scope("释放陈旧探测器连接"):
                with self._op_lock:
                    if (self.state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED")
                            or self._in_native_recipe):
                        return False
                    if self._detector_role_generation_unlocked() != observed:
                        return False          # handoff/mode change since the sample: not ours
                    mode = self._role_mode("detector_power")
                current = self.supply("detector_power").read(
                    source="attach" if mode == "attach" else None)
                if not isinstance(current, dict) or current.get("enabled") is not False:
                    return False              # ON or unknown: never close on an inferred OFF
                with self._op_lock:
                    if self._detector_role_generation_unlocked() != observed:
                        return False          # generation moved while reading: drop the observation
                self.release_detector(clear_uncertain=False)
                return True
        except PermissionError:
            return False                      # another thread owns the station now
        except RuntimeError:
            current_owner = self._measure_owner
            if current_owner is not None and current_owner["thread"] != threading.get_ident():
                return False                  # a foreign reservation won the race
            raise

    def _detector_role_generation_unlocked(self):
        own = self.ownership.get("detector")
        if own is None:
            return None
        return {"mode": own.mode, "epoch": own.ownership_epoch,
                "shutdown_owner": own.shutdown_owner}

    def output(self, role_name, enabled):
        # Rejected before the state lock so an intruder never queues behind a slow owner write.
        self._require_owner_thread("控制电源输出")
        with self._control_scope(f"电源输出 {role_name}") as (created, token):
            result = self._output_locked(role_name, enabled)
            self._finish_control(created, token)
            return result

    def _output_locked(self, role_name, enabled):
        with self._op_lock:
            # PAUSED stays controllable: a safety power-off must remain possible on a bench whose
            # register state is only partially known.
            self._require_control("控制电源输出", blocked_states=("RUNNING", "HANDOFF_PENDING",
                                                              "TEARDOWN", "CLOSED"))
            own = self.ownership.get(role_name)
            if own is not None:
                if own.isolated:
                    raise RuntimeError(f"角色 {role_name} 处于故障隔离态 ({own.isolated_reason})，禁止控制输出")
                if own.mode != "managed" or not own.write_authority:
                    raise PermissionError(f"角色 {role_name} 当前处于 {own.mode} 模式，禁止写入电源输出")
        # Owner-exclusive device section (the caller holds the reservation via ``_control_scope``):
        # the dependency readbacks and the rail write run without the state lock, so a cancel and a
        # state read stay reachable while the supply answers slowly.  No second lock is used --
        # exclusion is the owner token, and ``degrade_role`` refuses while an owner exists.
        if role_name == "cooler_power" and not enabled:
            self._require_detector_power_off_for_cooler_off()
        if role_name == "detector_power" and enabled:
            # Symmetric ON gate: never energize the detector without credible cooler evidence
            # (managed/attach readback or a *fresh* manual attestation -- no bypass).
            self._require_power_on("cooler_power")
        if role_name == "detector_power":
            try:
                self.release_detector(clear_uncertain=False)
            except Exception as err:
                if enabled:
                    raise
                # A failed link close must never skip the provably safe power OFF: the rail write
                # below is the safety action, the link close is housekeeping.
                self.log(f"[warn] 关断前释放探测器连接失败（继续执行电源关断）: {err}")
        state = self.supply(role_name).set_output(enabled)
        with self._op_lock:
            if role_name == "detector_power":
                if not enabled:
                    # A physical power cycle ends the session the evidence described.
                    self._init_evidence = None
                if enabled:
                    self.detector_ready_after = time.monotonic() + self.config.get("detector_boot_wait_sec", 0)
                else:
                    role_cfg = (self.config.get("roles") or {}).get("detector_power") or {}
                    limit = validate_power_off_limit(
                        role_cfg.get("off_current_max_a", DEFAULT_POWER_OFF_MAX_CURRENT_A))
                    passed, _reason, _current = check_power_off_reading(state, limit)
                    if passed:
                        self.clear_write_uncertain(reason="verified_power_off")
        return {role_name: state}

    def close_detector_connections(self):
        """Release camera + detector links under a real reservation (never a bare state check).

        Closing the link invalidates the initialisation evidence: a later "healthy reuse" would
        otherwise assume a session that no longer exists.

        A *direct* call (GUI/CLI teardown outside a run) must itself own the station for the whole
        close: checking the owner thread alone would let a foreign thread reserve the station (and
        start a write) while the close is still in flight.  Nested calls (purpose teardown,
        ``safe_shutdown``, ``degrade_role`` handoff, ``Station.run``) reuse the outer reservation.

        No ``_finish_control`` here: a stop accepted during the close must not abort it; the stop is
        consumed by the run's commit point instead.  The state lock only guards the short handle
        snapshot, so ``execution_state`` / ``request_stop`` stay reachable during a slow close.
        """
        # Foreign-thread rejection first (PermissionError, no side effect); then reserve so a direct
        # call is itself the exclusive owner for the whole close.
        self._require_owner_thread("释放探测器连接")
        with self._control_scope("释放探测器连接"):
            with self._op_lock:
                self._init_evidence = None
            self._close_detector_in_scope()

    def _close_detector_in_scope(self):
        """Caller must already own the station (direct or nested ``_control_scope``)."""
        with self._op_lock:
            # Handle ownership: the reservation above makes this the run owner's own close.
            self._require_owner_thread("释放探测器连接")
            if self.state == "CLOSED":
                raise RuntimeError("工位已关闭，禁止释放探测器连接")
            sdk, det_id = self._detector_handles()
        # The instrument close is device I/O: it runs after the short state check (still inside the
        # caller's owner reservation), so a slow/hung close cannot block cancel or state reads.
        self._close_detector_handles(sdk, det_id)

    def _detector_handles(self):
        if not self.sdk:
            return None, None
        det_role = (self.config.get("roles") or {}).get("detector")
        return self.sdk, (det_role.get("device") if det_role else None)

    def _close_detector_handles(self, sdk, det_id):
        if sdk is None:
            return
        try:
            sdk.close_camera()
        finally:
            sdk.close_detector(det_id)

    def invalidate_detector_state(self):
        self.applied.clear()
        self.pending_discard = 0
        self.detector_ready_after = 0.0

    def clear_write_uncertain(self, reason="manual_clear", operator=None):
        self._require_owner_thread("清除 write_uncertain")
        with self._op_lock:
            # Owner-aware: a verified power-off during the run's own teardown may clear the flag; a
            # foreign thread (or a status query) must never reacquire write control this way.
            # ``PAUSED`` stays clearable (unchanged: that is the retest-decision state).
            self._require_control("清除 write_uncertain",
                                  blocked_states=("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED"))
            was_uncertain = self.write_uncertain
            if was_uncertain and self.handoff_ledger is not None:
                # Ledger first: a failed audit append must fail closed and keep write_uncertain set.
                self.handoff_ledger.append({
                    "system_id": self.config.get("system_id"),
                    "run_id": None,
                    "checkpoint": "clear_write_uncertain",
                    "role": "detector",
                    "device_id": ((self.config.get("roles") or {}).get("detector") or {}).get("device"),
                    "channel": None,
                    "old_mode": self._role_mode("detector"),
                    "new_mode": self._role_mode("detector"),
                    "old_shutdown_owner": self.ownership.get("detector").shutdown_owner if "detector" in self.ownership else None,
                    "new_shutdown_owner": self.ownership.get("detector").shutdown_owner if "detector" in self.ownership else None,
                    "old_epoch": self.ownership.get("detector").ownership_epoch if "detector" in self.ownership else 0,
                    "new_epoch": self.ownership.get("detector").ownership_epoch if "detector" in self.ownership else 0,
                    "operator": operator,
                    "hardware_snapshot": None,
                    "epoch_power_commands": {},
                    "reason": reason,
                    "commit_status": "uncertain_cleared",
                })
            self.write_uncertain = False
            if self.state == "AWAITING_RETEST_DECISION":
                self.state = "READY"

    def release_detector(self, *, clear_uncertain=False):
        """Reserve *first*, then invalidate: a refused caller must have no side effect at all."""
        self._require_owner_thread("释放探测器连接")
        with self._control_scope("释放探测器连接"):
            with self._op_lock:
                self._require_owner_thread("释放探测器连接")
                self.invalidate_detector_state()
                if clear_uncertain:
                    # Unified, audited transition: the ledger append happens before any state change.
                    self.clear_write_uncertain(reason="release_detector")
            self._close_detector_in_scope()

    def software_off_authorized(self, *roles):
        """Whether this client may perform an automatic software OFF on exactly ``roles``.

        Structured, short-lock, owner-checked evidence (no config guessing): every named role must be
        bound to a device, be a software shutdown owner with current write authority, be non-isolated,
        and sit on a *direct* (non-shared) endpoint.  The caller must be the measurement owner, so a
        late handoff can never be overridden.  Anything unproven -> ``authorized: False`` with reasons
        (the caller then keeps ``write_uncertain`` and only audits).
        """
        reasons = []
        with self._op_lock:
            owner = self._measure_owner
            if owner is None or owner.get("thread") != threading.get_ident():
                return {"authorized": False, "roles": list(roles),
                        "reasons": ["当前线程不是测量 owner，禁止自动关断"]}
            role_cfg_all = self.config.get("roles") or {}
            for role in roles:
                if role not in self.power_roles():
                    reasons.append(f"{role} 不是有效的电源角色")
                    continue
                own = self.ownership.get(role)
                device_id = getattr(own, "device_id", None) if own is not None else None
                if own is None or device_id is None:
                    reasons.append(f"{role} 未绑定物理设备")
                    continue
                bound = role_cfg_all.get(role) or {}
                if (str(bound.get("device")) != str(device_id)
                        or bound.get("channel") != getattr(own, "channel", None)):
                    reasons.append(f"{role} 的所有权绑定与当前角色配置不一致")
                    continue
                if device_id not in (self.config.get("devices") or {}):
                    # A stale/typo device id must never be treated as a direct rail.
                    reasons.append(f"{role} 的供电设备 {device_id!r} 不存在")
                    continue
                if own.isolated:
                    reasons.append(f"{role} 处于故障隔离状态")
                if own.mode != "managed" or not own.write_authority:
                    reasons.append(f"{role} 模式/写权限不允许自动关断 ({own.mode})")
                if own.shutdown_owner != "software":
                    reasons.append(f"{role} 的关断权不属软件 ({own.shutdown_owner})")
                device_cfg = (self.config.get("devices") or {}).get(own.device_id) or {}
                if device_cfg.get("shared"):
                    reasons.append(f"{role} 走共享通道（{own.device_id}），需 Hub 授权")
        return {"authorized": not reasons, "roles": list(roles), "reasons": reasons}

    def power_session_health(self, *, steps=None, expected_profile_hash=None,
                             expected_dut_id=None):
        """Evidence for a **healthy power-preserving session** (S04/S07 first slice).

        Healthy only when every fact is provable *now*, from live evidence:

        * the lifecycle state allows a measurement -- ``RUNNING`` is accepted **for the measuring
          owner thread only** (that is the phase a retest runs in); a foreign thread or a
          teardown/handoff/paused state is refused;
        * no isolated role and no ``write_uncertain``;
        * the detector register set was written completely in this session, the boot window elapsed,
          and the detector handle is still open;
        * every configured power role reads back a **strict boolean** ``enabled is True`` with a
          **finite numeric** current, in a supported mode, and (for shared rails) this client still
          holds its Hub lease;
        * the station configuration is the same one the session started with.

        Ownership epochs / booleans are never used as proof of health or of a physical power cycle;
        anything unknown is refused with a reason so the caller uses the controlled Recover path.
        """
        checks = {"reason": None}
        try:
            with self._op_lock:
                state = self.state
                owner = self._measure_owner
                isolated = [own.role for own in self.ownership.values() if own.isolated]
                uncertain = bool(self.write_uncertain)
                evidence = dict(self._init_evidence or {})
                remaining = self.detector_ready_after - time.monotonic()
            checks.update({"state": state, "isolated": isolated, "write_uncertain": uncertain,
                           "boot_remaining_s": remaining,
                           "init_evidence": {k: evidence.get(k) for k in
                                             ("config_hash", "profile_hash", "detector_device",
                                              "steps", "dut_id")},
                           "owner": None if owner is None else {"phase": owner.get("phase"),
                                                                "thread": owner.get("thread")}})

            def unhealthy(reason):
                return {"healthy": False, "reason": reason, "checks": checks}

            if state == "RUNNING":
                if owner is None or owner.get("thread") != threading.get_ident():
                    return unhealthy("RUNNING 但当前线程不是测量 owner，不能证明健康会话")
                if owner.get("phase") != "measuring":
                    return unhealthy(f"测量 owner 已进入 {owner.get('phase')} 阶段，拒绝普通测量")
            elif state in self._HW_BLOCKED_STATES:
                return unhealthy(f"工位状态 {state} 不允许普通测量")
            if isolated:
                return unhealthy(f"存在故障隔离角色 {isolated}")
            if uncertain:
                return unhealthy("上次寄存器写入状态未知 (write_uncertain)")
            if not evidence:
                return unhealthy("本次会话没有成功完整受控初始化的证据")
            steps = tuple(steps or self.config.get("steps") or ())
            if steps and not set(steps) <= set(evidence.get("steps") or ()):
                return unhealthy("初始化证据不覆盖当前配置的步骤")
            if remaining > 0:
                return unhealthy(f"探测器启动窗口尚未结束（剩 {remaining:.1f}s）")
            if evidence.get("config_hash") != station_config_fingerprint(self.config):
                return unhealthy("工位配置与那次完整初始化时不一致，不能复用该会话")
            if expected_profile_hash is not None                     and evidence.get("profile_hash") != expected_profile_hash:
                return unhealthy("探测器 profile 与那次完整初始化时不一致，不能复用该会话")
            if evidence.get("dut_id") is None:
                return unhealthy("初始化证据没有绑定 DUT，健康复用按未知处理")
            if expected_dut_id is not None and str(evidence.get("dut_id")) != str(expected_dut_id):
                return unhealthy(f"会话的 DUT 证据 {evidence.get('dut_id')!r} 与本次 "
                                 f"{expected_dut_id!r} 不一致")

            sdk, det_id = self._detector_handles()
            if sdk is None:
                return unhealthy("没有可证明存活的探测器链接（sdk 未打开）")
            handles = getattr(sdk, "handles", None)
            if not isinstance(handles, dict):
                return unhealthy("探测器句柄状态不可证（无法读取 handles）")
            target = evidence.get("detector_device") or det_id
            if target is not None and target not in handles:
                return unhealthy("探测器链路已关闭，健康会话不可复用")
            recorded_token = evidence.get("handle_token")
            if not recorded_token:
                return unhealthy("初始化证据没有绑定探测器句柄实例，健康不可证")
            epoch_fn = getattr(sdk, "handle_epoch", None)
            current_token = (str(epoch_fn(target)) if callable(epoch_fn)
                             else f"id:{id(handles.get(target))}")
            if current_token != recorded_token:
                return unhealthy("探测器句柄已被替换（世代不一致），健康会话不可复用")

            configured = self.config.get("roles") or {}
            bound_roles = set(self.power_roles())
            missing = [role for role in ("detector_power", "cooler_power")
                       if role not in configured or role not in bound_roles]
            if missing:
                # A configured key is not a rail: both roles must be *readable* right now.
                return unhealthy(f"必需的两路供电角色不可读回 {missing}，无法证明两路保电")

            roles = {}
            for role in self.power_roles():
                mode = self._role_mode(role)
                if mode not in ("managed", "attach", "manual"):
                    return unhealthy(f"{role} 模式 {mode} 不支持健康复用")
                try:
                    reading = self.read_role_with_retry(role, max_retries=1)
                except Exception as err:
                    return unhealthy(f"{role} 读回失败，无法证明保电状态: {err}")
                if not isinstance(reading, dict):
                    return unhealthy(f"{role} 读回不是对象: {reading!r}")
                enabled = reading.get("enabled")
                current = reading.get("current")
                roles[role] = {"enabled": enabled, "current": current, "mode": mode}
                if enabled is not True:
                    return unhealthy(f"{role} 读回 enabled={enabled!r} 不是严格 True")
                if type(current) is bool or not isinstance(current, (int, float)):
                    return unhealthy(f"{role} 电流读回非数值: {current!r}")
                if not math.isfinite(float(current)):
                    return unhealthy(f"{role} 电流读回非有限数值: {current!r}")
            checks["power"] = roles

            # Shared rails: the client lease must be held *and* the Hub must confirm it is active.
            owned = {role: (self.ownership.get(role).device_id
                            if self.ownership.get(role) is not None else None)
                     for role in roles}
            active = []
            for role, device_id in owned.items():
                if device_id is None:
                    return unhealthy(f"{role} 未绑定物理设备，健康无法证明")
                device_cfg = (self.config.get("devices") or {}).get(device_id) or {}
                if not device_cfg.get("shared"):
                    continue
                channel = getattr(self.ownership.get(role), "channel", None)
                if not self.power_lease_held(role):
                    return unhealthy(f"{role} 共享租约已失（本地缓存无租约）")
                recorded_lease = (evidence.get("leases") or {}).get(role)
                current_lease = self.power_lease_id(role)
                if recorded_lease is None or current_lease != recorded_lease:
                    # A new lease is a new session generation, not continuity of the old one.
                    return unhealthy(f"{role} 租约世代与初始化时不一致 "
                                     f"({current_lease!r} != {recorded_lease!r})")
                active.append(("power", device_id, channel))
            if active:
                port = self.hub_port()
                try:
                    port.verify_leases_active(active)
                except Exception as err:
                    return unhealthy(f"Hub 未确认共享租约仍有效: {err}")
                checks["hub_leases"] = active
            return {"healthy": True, "reason": None, "checks": checks}
        except Exception as err:  # never claim health on an unexpected error
            return {"healthy": False, "reason": f"健康检查异常: {err}", "checks": checks}

    def require_capture_power(self):
        if not self.config.get("capture_requires_detector_power", False):
            return
        det_mode = self._role_mode("detector_power")
        if det_mode == "manual":
            observation = self.supply("detector_power").observation
            if observation.source != "manual" or not observation.is_fresh() or not observation.last_reading["enabled"]:
                raise RuntimeError("采集需要新鲜的人工供电确认")
            return
        try:
            state = self.read_role_with_retry(
                "detector_power",
                max_retries=1,
                source="attach" if det_mode == "attach" else None,
            )
        except Exception:
            if self.sdk is not None:
                self.sdk.close_camera()
            raise
        if not state["enabled"]:
            self.release_detector(clear_uncertain=False)
            raise RuntimeError("detector_power 输出未开启，无法采集")

    # ------------------------------------------------------------------ unified hardware ops
    # Every GUI / purpose hardware action goes through exactly one of the methods below so the
    # write-uncertain guard, the isolation rule, the role mode and the power interlock can never be
    # bypassed by a caller that talks to ``bench()`` directly.

    _HW_BLOCKED_STATES = ("HANDOFF_PENDING", "TEARDOWN", "CLOSED", "PAUSED", "RUNNING")

    def _require_operable(self, action):
        """Reject a hardware action while the station is busy, paused or holds an isolated role."""
        if self.state in self._HW_BLOCKED_STATES or self._in_native_recipe:
            raise RuntimeError(f"当前状态 {self.state} 禁止{action}")
        self._require_no_isolation(action)

    def _require_no_isolation(self, action):
        isolated = [own.role for own in self.ownership.values() if own.isolated]
        if isolated:
            raise RuntimeError(
                f"以下角色处于未提交/未知隔离状态，禁止{action}: {', '.join(isolated)}")

    #: States in which instrument *reads* are refused.  ``RUNNING`` is deliberately absent: a
    #: measurement owner must be able to read DMM/blackbody/supply while it owns the station, and
    #: other threads may still query state.
    _READ_BLOCKED_STATES = ("HANDOFF_PENDING", "TEARDOWN", "CLOSED", "PAUSED")

    def _require_read(self, action):
        """Read gate: queries stay available during a measurement (from any thread)."""
        if self.state in self._READ_BLOCKED_STATES or self._in_native_recipe:
            raise RuntimeError(f"当前状态 {self.state} 禁止{action}")

    def _require_control(self, action, *, blocked_states=None):
        """Control-op gate: while a measurement owns the station, only its thread may write.

        Reads (``telemetry`` / power / DMM / :meth:`execution_state`) and :meth:`request_stop` stay
        reachable from any thread.  Power writes, detector register writes, capture and device
        handle changes are reserved to the execution owner thread (nested same-thread calls keep
        working because the owner is compared by thread id, not depth).

        The foreign-owner check runs **before** the state lock, so an intruder is rejected
        immediately instead of queueing behind a slow owner operation (a queued call could
        otherwise slip through once the run released ownership).

        ``blocked_states`` overrides the default blocked set for operations that must remain
        available in a partially-written (``PAUSED``) session, e.g. the safety power-off.
        """
        self._require_owner_thread(action)  # fast path: immediate mismatch rejection
        with self._op_lock:
            owner = self._measure_owner
            blocked = self._HW_BLOCKED_STATES if blocked_states is None else tuple(blocked_states)
            if owner is not None and owner["thread"] == threading.get_ident():
                # The owner exemption only covers its own RUNNING sub-operations: it must never
                # bypass RUNNING-adjacent states (HANDOFF/TEARDOWN/PAUSED/CLOSED) or isolation.
                if self.state != "RUNNING" and (self.state in blocked or self._in_native_recipe):
                    raise RuntimeError(f"当前状态 {self.state} 禁止{action}")
                self._require_no_isolation(action)
                return owner
            if owner is not None:
                raise PermissionError(
                    f"工位正在执行 {owner['label']}（线程 {owner['thread']}），禁止跨线程{action}")
            if self.state in blocked or self._in_native_recipe:
                raise RuntimeError(f"当前状态 {self.state} 禁止{action}")
            self._require_no_isolation(action)
            return owner

    def _require_owner_thread(self, action):
        """Reject a control op issued by a thread other than the current run owner."""
        owner = self._measure_owner
        if owner is not None and owner["thread"] != threading.get_ident():
            raise PermissionError(
                f"工位正在执行 {owner['label']}（线程 {owner['thread']}），禁止跨线程{action}；"
                "其他线程只能读取状态或请求取消")
        return owner

    def begin_measurement(self, label="purpose", *, check_write_uncertain=True,
                          require_operable=True, enter_running=True, action_label="启动测量"):
        """Reserve the station for one measurement run (short lock: registration only).

        Returns an opaque token.  The same thread may nest (depth is counted), so a purpose can call
        the guarded operations without re-registering.  The lock is **not** held during the run:
        state reads, telemetry and :meth:`request_stop` stay available to other threads.

        ``require_operable``/``enter_running`` exist for the **direct public call** path
        (:meth:`_control_scope`): such a call only needs exclusivity, not a state transition, so a
        safety power-off on a ``PAUSED`` bench keeps working.
        """
        with self._op_lock:
            owner = self._measure_owner
            if owner is not None:
                if owner["thread"] == threading.get_ident():
                    owner["depth"] += 1
                    return owner["token"]
                raise RuntimeError(
                    f"工位已被 {owner['label']} 占用（线程 {owner['thread']}），禁止并发测量")
            if require_operable:
                self._require_operable("启动测量")
            if check_write_uncertain and self.write_uncertain:
                raise RuntimeError(
                    "上一次寄存器写入状态未知 (write_uncertain)，禁止启动新的硬件会话，"
                    "请先重新确认或完整初始化")
            if self.state == "RUNNING":
                # A RUNNING station without an owner means another engine (native recipe / stale
                # session) is in flight: a direct call must not join it as a pseudo-owner.
                raise RuntimeError(f"工位当前状态 RUNNING 禁止{action_label}：已有运行未持有本会话所有权")
            entered = bool(enter_running) and self.state != "RUNNING"
            if enter_running:
                self.state = "RUNNING"
            self._measure_owner = {
                "token": uuid4().hex,
                "run_id": uuid4().hex[:8],
                "thread": threading.get_ident(),
                "label": str(label),
                "depth": 1,
                "phase": "measuring",
                "entered_running": entered,
                # Set by ``request_stop``; consumed by ``raise_if_cancelled`` between native calls.
                "stop_requested": False,
                "started_utc": datetime.now(timezone.utc).isoformat(),
            }
            return self._measure_owner["token"]

    @contextmanager
    def _control_scope(self, action):
        """Auto-reserve one direct public hardware call (nested when the run already owns it).

        Yields ``(created, token)``: ``created`` is ``True`` only when this call **created** the
        outermost reservation, which lets the caller make an atomic success commitment
        (:meth:`_finish_control`).  A nested call (inside a purpose / ``Station.run``) never commits
        and never flips the outer phase.

        A direct ``capture_measurement`` / ``output`` / register write is therefore itself an
        exclusive execution: a foreign thread cannot write concurrently, and ``request_stop``
        reaches the thread that is actually inside the call.  The station state is not changed, so
        safety power-off from ``PAUSED`` keeps its semantics.
        """
        with self._op_lock:
            owner = self._measure_owner
            nested = owner is not None and owner["thread"] == threading.get_ident()
            if nested:
                owner["depth"] += 1
                token, created = owner["token"], False
        if not nested:
            token = self.begin_measurement(action, check_write_uncertain=False,
                                           require_operable=False, enter_running=False,
                                           action_label=action)
            created = True
        try:
            yield created, token
        finally:
            self.end_measurement(token)

    def _finish_control(self, created, token):
        """Commit (outermost direct call) or consume (nested call) the stop before returning.

        Outermost: success and ``phase=teardown`` are committed in one short lock, so a stop
        accepted anywhere up to that instant cancels instead of returning a result, and a later stop
        is refused (``request_stop() is False``).  Nested: only consumes the outer owner's stop --
        the outer run keeps ownership, its phase stays ``measuring`` and its stop stays live.
        """
        if created:
            if not self.commit_measurement(token):
                raise RuntimeError("执行所有权已丢失，拒绝返回成功结果")
        else:
            self.raise_if_cancelled()

    def enter_teardown(self, token):
        """Mark the run as finalizing; late stop requests are then refused (owner keeps control)."""
        with self._op_lock:
            owner = self._measure_owner
            if owner is None or owner["token"] != token:
                return False
            owner["phase"] = "teardown"
            return True

    def commit_measurement(self, token):
        """Atomically commit the run's result: success and ``phase=teardown`` in one short lock.

        A stop accepted *before* this point turns the commit into a cancellation (the caller must
        not write ``status=ok``); once committed, :meth:`request_stop` returns ``False`` so a caller
        never sees a "stopped" answer for a result that was already promised.
        """
        with self._op_lock:
            owner = self._measure_owner
            if owner is None or owner["token"] != token:
                return False
            if owner.get("stop_requested"):
                raise PurposeCancelledError("操作员已取消当前运行")
            owner["phase"] = "teardown"
            owner["committed"] = True
            return True

    def end_measurement(self, token):
        """Release the run reservation (idempotent; safe to call from a ``finally``)."""
        with self._op_lock:
            owner = self._measure_owner
            if owner is None or owner["token"] != token:
                return False
            owner["depth"] -= 1
            if owner["depth"] > 0:
                return False
            self._measure_owner = None
            if owner.get("entered_running") and self.state == "RUNNING":
                # An unresolved register write stays visible after the run (never silently cleared).
                self.state = "AWAITING_RETEST_DECISION" if self.write_uncertain else "READY"
            return True

    def execution_state(self):
        """Read-only execution-ownership snapshot (never mutates state or ``write_uncertain``)."""
        with self._op_lock:
            owner = self._measure_owner
            return {
                "state": self.state,
                "owner": None if owner is None else {
                    "run_id": owner["run_id"],
                    "thread": owner["thread"],
                    "label": owner["label"],
                    "phase": owner["phase"],
                    "depth": owner["depth"],
                    "stop_requested": bool(owner.get("stop_requested")),
                    "started_utc": owner["started_utc"],
                },
                "write_uncertain": bool(self.write_uncertain),
            }

    def request_stop(self):
        """Ask the current run's SDK calls to stop (any thread, never closes a handle).

        Delivered under the state lock so a stop can never slip into the teardown phase or the
        *next* run: the owner record and the SDK call are one atomic step.  The request is also
        recorded **on the owner** because ``IR_RequestStop`` only aborts the *current* native
        operation scope -- a later capture/retry in the same run would otherwise proceed normally.
        Once the owner entered its safe teardown the request is refused instead of disturbing the
        ordered power-off / lease release that is already in flight.
        """
        with self._op_lock:
            owner = self._measure_owner
            if owner is None:
                return False
            if owner["phase"] == "teardown":
                self.log(f"[cancel] {owner['label']} 已进入安全收尾，忽略迟到的停止请求")
                return False
            owner["stop_requested"] = True
            bench = self.sdk
            if bench is None:
                return True  # the flag alone still cancels a run that has no SDK handle yet
            try:
                bench.request_stop()
            except Exception as error:  # pragma: no cover - transport failure is not a cancel
                self.log(f"[warn] IR_RequestStop 失败: {error}")
            return True

    def cancel_requested(self):
        """Whether the current owner received a stop request that it has not consumed yet."""
        with self._op_lock:
            owner = self._measure_owner
            return bool(owner is not None and owner.get("stop_requested"))

    def raise_if_cancelled(self):
        """Consume the owner's stop request between native calls / before a retry.

        Never fires during the safe teardown: the ordered power-off must complete after a cancel.
        """
        with self._op_lock:
            owner = self._measure_owner
            if owner is None or not owner.get("stop_requested") or owner["phase"] != "measuring":
                return False
        raise PurposeCancelledError("操作员已取消当前运行")

    def assert_operable(self, action="purpose", *, check_write_uncertain=True):
        """Station-wide preflight: prove a hardware session may start before anything is issued.

        Rejects a busy/paused/closed station, a native recipe in flight, any isolated role and
        (optionally) an unresolved ``write_uncertain`` register state.  Callers must run this
        BEFORE any power-off/on command so an inoperable session never touches the bench.
        """
        with self._op_lock:
            self._require_operable(action)
            if check_write_uncertain and self.write_uncertain:
                raise RuntimeError(
                    "上一次寄存器写入状态未知 (write_uncertain)，禁止启动新的硬件会话，"
                    "请先重新确认或完整初始化")
            return True

    def assert_controllable(self, action="purpose", *, check_write_uncertain=True):
        """Owner-aware preflight for an in-flight run (the run owner may proceed).

        Same evidence as :meth:`assert_operable`, but a write/measurement call coming from the
        current execution owner thread is allowed even though the station is ``RUNNING``.
        """
        with self._op_lock:
            self._require_control(action)
            if check_write_uncertain and self.write_uncertain:
                raise RuntimeError(
                    "上一次寄存器写入状态未知 (write_uncertain)，禁止继续硬件操作，"
                    "请先重新确认或完整初始化")
            return True

    def _require_role_managed(self, role_name, action):
        own = self.ownership.get(role_name)
        if own is None:
            if self._role_mode(role_name) != "managed":
                raise PermissionError(f"角色 {role_name} 当前不处于 managed 模式，禁止{action}")
            return None
        if own.isolated:
            raise RuntimeError(f"角色 {role_name} 处于故障隔离态 ({own.isolated_reason})，禁止{action}")
        if own.mode != "managed" or not own.write_authority:
            raise PermissionError(f"角色 {role_name} 当前处于 {own.mode} 模式，禁止{action}")
        return own

    def _role_device_target(self, role_name, action):
        role_cfg = (self.config.get("roles") or {}).get(role_name) or {}
        dev_id = role_cfg.get("device")
        if dev_id is None:
            raise RuntimeError(f"工位配置缺少 {role_name} 设备，无法{action}")
        dev_cfg = (self.config.get("devices") or {}).get(dev_id)
        if not isinstance(dev_cfg, dict):
            raise RuntimeError(f"工位配置缺少设备详情 {dev_id!r}，无法{action}")
        return dev_id, dev_cfg

    def _require_detector_writable(self, action):
        if self.config.get("raw_source") and not self.config.get("allow_simulated_capture"):
            raise RuntimeError(f"RAW 回放模式只提供采集和复算，禁止{action}")
        self._require_role_managed("detector", action)
        return self._role_device_target("detector", action)

    def _require_detector_write_ready(self, cancel_event=None, action="写入探测器寄存器"):
        """Prove ``detector_power`` is ON and wait out the boot window before any register write.

        ``set_gpol`` / ``apply_timing`` / ``initialize_detector`` all share this interlock so a
        serial register can never be written while the detector rail is OFF or still booting.  The
        boot wait is cancellable so an operator cancel is honoured before the write happens.

        Two cancel sources are consumed here, after the readback **and** after the boot wait: the
        caller-provided ``cancel_event`` (purpose level) and the station owner's stop flag, which
        ``path request_stop()`` sets **without** a ``cancel_event``.  Consuming the owner flag is
        what keeps the promise "an accepted stop never starts a register write" even when the
        blocked call was a power readback rather than the write itself.
        """
        _check_cancel(cancel_event)
        self.raise_if_cancelled()
        roles = self.config.get("roles") or {}
        if "detector_power" in roles:
            role_cfg = roles["detector_power"] or {}
            mode = self._role_mode("detector_power")
            if mode == "manual" and role_cfg.get("device") is None:
                observation = self.supply("detector_power").observation
                reading = observation.last_reading
                if (observation.source != "manual" or not observation.is_fresh()
                        or (reading or {}).get("enabled") is not True):
                    raise RuntimeError(f"detector_power 需要新鲜的人工上电确认，禁止{action}")
            else:
                try:
                    state = self.read_role_with_retry(
                        "detector_power", max_retries=1,
                        source="attach" if mode == "attach" else None,
                    )
                except Exception:
                    if self.sdk is not None:
                        try:
                            self.sdk.close_camera()
                        except Exception:  # pragma: no cover
                            pass
                    raise
                if not state.get("enabled"):
                    self.release_detector(clear_uncertain=False)
                    raise RuntimeError(f"detector_power 输出未开启，禁止{action}")
        # Check again after the readback, even when the boot deadline has already elapsed.
        _check_cancel(cancel_event)
        self.raise_if_cancelled()
        remaining = self.detector_ready_after - time.monotonic()
        if remaining > 0:
            self.log(f"等待探测器上电启动 {remaining:.1f} 秒")
            _wait_or_cancel(remaining, cancel_event)
        # ... and after the boot wait, immediately before the caller writes a register.
        _check_cancel(cancel_event)
        self.raise_if_cancelled()

    def _apply_step(self, step, wire, *, log, det_id, det_cfg, cancel_event=None,
                    invalidate_init_evidence=False, mark_state=True):
        """Admit a register write under the state lock, then execute the I/O outside it."""
        with self._op_lock:
            _check_cancel(cancel_event)
            self.raise_if_cancelled()
            if invalidate_init_evidence:
                self._init_evidence = None
            self.applied.pop(step, None)
        try:
            self.bench().apply(wire, log, det_id, det_cfg)
        except Exception:
            with self._op_lock:
                # ``mark_state=False`` keeps the outer state machine (e.g. ``run``'s RUNNING until
                # the attempt is archived); the flag alone is what the caller acts on.
                self._mark_write_uncertain(transition=mark_state)
            raise
        record = [[code, payload.hex()] for code, payload in wire]
        with self._op_lock:
            self.applied[step] = record
        return record

    def _mark_write_uncertain(self, *, transition=True):
        """Fail closed: flag an ambiguous detector write (optionally move the outer state)."""
        self.write_uncertain = True
        self._init_evidence = None
        if transition:
            self.state = "AWAITING_RETEST_DECISION"

    def _power_on_state(self, role_name):
        """Mode-appropriate ON-state evidence (``None`` when the role is not bound to a supply)."""
        roles = self.config.get("roles") or {}
        if role_name not in roles or role_name not in self.power_roles():
            return None
        role_cfg = roles[role_name] or {}
        mode = self._role_mode(role_name)
        if mode == "manual" and role_cfg.get("device") is None:
            observation = self.supply(role_name).observation
            reading = observation.last_reading
            if observation.source != "manual" or not observation.is_fresh() or not (reading or {}).get("enabled"):
                raise RuntimeError(f"{role_name} 需要新鲜的人工供电确认")
            return dict(reading)
        return self.read_role_with_retry(
            role_name, max_retries=1, source="attach" if mode == "attach" else None)

    def _require_power_on(self, role_name):
        """Verify a bound power role is really enabled (``None`` when the role is unbound)."""
        state = self._power_on_state(role_name)
        if state is not None and not state.get("enabled"):
            raise RuntimeError(f"{role_name} 输出未开启")
        return state

    def verify_power_on(self, role_name, *, check_rating=True):
        """Shared ON-state verification for ``run()`` prechecks and power-preserving retests.

        Proves the rail is ON with live, mode-appropriate evidence (a reused rail legitimately draws
        far less than the cold-start inrush threshold, so no current threshold is applied here).
        """
        state = self._power_on_state(role_name)
        if state is None:
            return None
        if check_rating:
            role_cfg = ((self.config.get("roles") or {}).get(role_name) or {})
            expect_rating(state, role_cfg.get("expected_voltage_v", 12.0),
                          role_cfg.get("expected_current_a", 2.0))
        return state

    def initialize_detector(self, steps, settings, profile_data, *, acknowledge_uncertain=False,
                            log_fn=None, cancel_event=None, dut_id=None):
        """Write the full detector step list atomically and fail closed on any write error."""
        log = log_fn or self.log
        self._require_owner_thread("执行探测器初始化")
        with self._control_scope("探测器初始化") as (created, token):
            result = self._initialize_detector_locked(
                steps, settings, profile_data, acknowledge_uncertain=acknowledge_uncertain,
                log=log, cancel_event=cancel_event, dut_id=dut_id)
            self._finish_control(created, token)
            return result

    def _initialize_detector_locked(self, steps, settings, profile_data, *, acknowledge_uncertain,
                                    log, cancel_event, dut_id=None):
        with self._op_lock:
            self._require_control("执行探测器初始化")
            det_id, det_cfg = self._require_detector_writable("执行探测器初始化")
            provided_steps = tuple(steps or ())
            required_steps = tuple(self.config.get("steps") or DETECTOR_STEPS)
            if self.write_uncertain:
                if not acknowledge_uncertain:
                    raise RuntimeError(
                        "上一次寄存器写入状态未知，请先重新确认或完整初始化后再继续")
                missing_steps = sorted(set(required_steps) - set(provided_steps))
                if not provided_steps or missing_steps:
                    # A partial initialisation cannot restore a known register state.
                    self.write_uncertain = True
                    self.state = "AWAITING_RETEST_DECISION"
                    raise RuntimeError(
                        "acknowledge_uncertain=True 只接受完整初始化步骤恢复；缺失 "
                        f"{', '.join(missing_steps) or '全部步骤'}，write_uncertain 保持为 True")
                self.applied.clear()
        written = []
        # One owner-exclusive device section: the step list stays an atomic *sequence* (no other
        # writer can interleave) while no state lock is held across the serial writes, so a cancel
        # stays registrable and is honoured at the commit point below.
        self._require_detector_write_ready(cancel_event, "执行探测器初始化")
        self._require_power_on("cooler_power")
        for step in provided_steps:
            # Consume both cancel sources at every step boundary: a stop accepted while the
            # previous step was in flight must block the next serial write.  A partially written
            # list keeps ``write_uncertain`` (the register state is no longer known).
            try:
                _check_cancel(cancel_event)
                self.raise_if_cancelled()
                wire = commands(step, dict(settings or {}), profile_data)
                self._apply_step(step, wire, log=log, det_id=det_id, det_cfg=det_cfg,
                                 cancel_event=cancel_event)
            except PurposeCancelledError:
                if written:
                    with self._op_lock:
                        self._mark_write_uncertain()
                raise
            written.append(step)
        with self._op_lock:
            self.write_uncertain = False
            if self.state == "AWAITING_RETEST_DECISION":
                self.state = "READY"
            # Evidence is only produced by a *complete* successful initialisation.
            complete = not required_steps or set(required_steps) <= set(written)
            if complete:
                handles = getattr(self.sdk, "handles", None)
                handle_token = None
                if isinstance(handles, dict) and det_id in handles:
                    epoch_fn = getattr(self.sdk, "handle_epoch", None)
                    handle_token = (str(epoch_fn(det_id)) if callable(epoch_fn)
                                    else f"id:{id(handles[det_id])}")
                leases = {}
                for role in self.power_roles():
                    lease_id = self.power_lease_id(role)
                    if lease_id is not None:
                        leases[role] = lease_id
                self._init_evidence = {
                    "leases": leases,
                    "config_hash": station_config_fingerprint(self.config),
                    "profile_hash": canonical_sha256(profile_data) if profile_data else None,
                    "detector_device": det_id,
                    "handle_token": handle_token,
                    "steps": sorted(written),
                    "dut_id": str(dut_id) if dut_id is not None else None,
                    "created_monotonic": time.monotonic(),
                }
        return written

    def set_gpol(self, gpol_v, *, cancel_event=None):
        """Apply the detector GPOL bias through the single guarded write path."""
        value = _finite_number(gpol_v, "gpol_v")
        self._require_owner_thread("写入 GPOL")
        with self._control_scope("写入 GPOL") as (created, token):
            result = self._set_gpol_locked(value, cancel_event)
            self._finish_control(created, token)
            return result

    def _detector_write_target(self, action):
        """Short state-lock snapshot of what a register write needs before touching the device.

        S01/F02: the register write, the power readback and the boot wait must not hold
        ``_op_lock`` -- ``request_stop()`` takes the same lock, so a cancel would queue behind a
        blocking serial call.  Exclusion is provided by the *owner reservation* instead: every
        write path runs inside ``_control_scope(...)``, which registers exactly one owner thread
        (a second thread is refused), so the read-check-write group stays serial without a lock.

        Cancel consumption happens at the device boundary (``_require_detector_write_ready``) and
        again immediately before each write, via both the purpose ``cancel_event`` and the
        station owner's stop flag.
        """
        with self._op_lock:
            self._require_control(action)
            if self.write_uncertain:
                raise RuntimeError(f"上一次寄存器写入状态未知，禁止{action}")
            return self._require_detector_writable(action)

    def _set_gpol_locked(self, value, cancel_event):
        det_id, det_cfg = self._detector_write_target("写入 GPOL")
        # Owner-exclusive, lock-free device section: power proof + boot wait + serial write.
        self._require_detector_write_ready(cancel_event, "写入 GPOL")
        try:
            return self.bench().set_detector_gpol(det_id, det_cfg, float(value))
        except Exception:
            with self._op_lock:
                self._mark_write_uncertain()
            raise

    def apply_timing(self, settings, profile_data, *, log_fn=None, cancel_event=None):
        """Write the integration/frame timing frame once through the guarded write path."""
        log = log_fn or self.log
        self._require_owner_thread("写入 timing")
        with self._control_scope("写入 timing") as (created, token):
            result = self._apply_timing_locked(settings, profile_data, log=log,
                                               cancel_event=cancel_event)
            self._finish_control(created, token)
            return result

    def _apply_timing_locked(self, settings, profile_data, *, log, cancel_event):
        det_id, det_cfg = self._detector_write_target("写入 timing")
        # Interlock before payload encoding so an OFF/booting rail is refused before anything else.
        self._require_detector_write_ready(cancel_event, "写入 timing")
        wire = commands("timing", dict(settings or {}), profile_data)
        return self._apply_step("timing", wire, log=log, det_id=det_id, det_cfg=det_cfg,
                                cancel_event=cancel_event)

    def capture_measurement(self, frames, discard, *, sample_std=0, keep_pixels=True):
        """Capture one batch with the power interlock (``keep_pixels=False`` is zero-copy).

        The gate is validated under the state lock, then the (potentially multi-second) native
        capture runs **outside** it: ``execution_state`` and ``request_stop`` must stay reachable
        while the SDK call blocks.
        """
        self._require_owner_thread("执行采集")
        with self._control_scope("执行采集") as (created, token):
            with self._op_lock:
                self._require_control("执行采集")
                if self.write_uncertain:
                    raise RuntimeError("上一次寄存器写入状态未知，禁止执行采集")
                self.require_capture_power()
            self.raise_if_cancelled()
            try:
                result = self.bench().capture_with_maps(
                    int(frames), int(discard), sample_std=int(sample_std), keep=bool(keep_pixels))
            except RuntimeError as error:
                if self.cancel_requested() or is_cancelled_error(error):
                    # A stop is a cancellation, never a hardware failure (and never retried here).
                    raise PurposeCancelledError("操作员已取消当前运行") from error
                raise
            # Atomic success commitment (outermost) / stop consumption (nested) before returning.
            self._finish_control(created, token)
            return result

    def set_blackbody(self, target_c):
        value = _finite_number(target_c, "blackbody.target_c")
        self._require_owner_thread("设置黑体温度")
        with self._control_scope("设置黑体温度") as (created, token):
            result = self._set_blackbody_locked(value)
            self._finish_control(created, token)
            return result

    def _set_blackbody_locked(self, value):
        with self._op_lock:
            self._require_control("设置黑体温度")
            self._require_role_managed("blackbody", "设置黑体温度")
            bb_id, bb_cfg = self._role_device_target("blackbody", "设置黑体温度")
            return self._port_for_cfg(bb_cfg).set_blackbody(bb_id, bb_cfg, float(value))

    def read_blackbody(self):
        with self._op_lock:
            # Reads stay available during a measurement (the owner must be able to poll it);
            # only genuinely blocked lifecycle states refuse them.
            self._require_read("读取黑体温度")
            self._require_readable("blackbody", "读取黑体温度")
            bb_id, bb_cfg = self._role_device_target("blackbody", "读取黑体温度")
            return self._port_for_cfg(bb_cfg).read_blackbody(bb_id, bb_cfg)

    def read_dmm(self):
        # NOTE (F04 follow-up): the read stays inside the state lock on purpose.  ``DirectInstrumentPort``
        # binds ``self.bench`` late and ``Bench.close()`` enumerates a *snapshot* of handles, so a read
        # that released the gate could open a new handle after that enumeration (or recreate the Bench
        # after close).  Releasing the lock therefore needs a handle-lifetime reservation for
        # close / release_all_handles / handoff -- not a read-specific hack.  Tracked as a remaining
        # long lock (measured: a stuck read blocks ``execution_state`` for the whole device timeout).
        with self._op_lock:
            self._require_read("读取 DMM")
            self._require_readable("dmm", "读取 DMM")
            dmm_id, dmm_cfg = self._role_device_target("dmm", "读取 DMM")
            return self._port_for_cfg(dmm_cfg).read_dmm(dmm_id, dmm_cfg)

    def _require_readable(self, role_name, action):
        own = self.ownership.get(role_name)
        if own is not None:
            if own.isolated:
                raise RuntimeError(f"角色 {role_name} 处于故障隔离态 ({own.isolated_reason})，禁止{action}")
            if own.device_id is None:
                raise RuntimeError(f"角色 {role_name} 未绑定物理设备，禁止{action}")
            return own
        if (self.config.get("roles") or {}).get(role_name, {}).get("device") is None:
            raise RuntimeError(f"工位配置缺少 {role_name} 设备，无法{action}")
        return None

    def release_all_handles(self):
        """Close every cached SDK handle while keeping the station READY and power untouched."""
        # Rejected before the state lock: an intruder must not queue behind the owner and then win.
        self._require_owner_thread("释放硬件句柄")
        with self._op_lock:
            if self.state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED") or self._in_native_recipe:
                raise RuntimeError(f"当前状态 {self.state} 禁止释放硬件句柄")
            if self._hub_port is not None and self._hub_port.has_active_leases():
                raise RuntimeError(
                    "存在活跃 Hub 租约，拒绝仅释放本地句柄；请先交接/释放租约或共享同一 Station")
            try:
                if self.sdk is not None:
                    self.sdk.close()
            finally:
                self.sdk = None
                self.applied.clear()
                self.pending_discard = 0
            return True

    def _power_command_snapshot(self):
        return {
            role_name: {
                "on_commands": binding.power_on_commands,
                "off_commands": binding.power_off_commands,
            }
            for role_name, binding in self.supplies.items()
        }

    def _epoch_power_command_snapshot(self):
        snap = {}
        for role_name, binding in self.supplies.items():
            base = self._epoch_baselines.get(role_name, {"on_commands": 0, "off_commands": 0})
            own = self.ownership.get(role_name)
            snap[role_name] = {
                "ownership_epoch": own.ownership_epoch if own else 0,
                "on_commands": binding.power_on_commands - base["on_commands"],
                "off_commands": binding.power_off_commands - base["off_commands"],
            }
        return snap

    def _power_observation_snapshot(self):
        return {
            role_name: binding.observation.snapshot()
            for role_name, binding in self.supplies.items()
        }

    def pause(self, reason="operator_gate"):
        with self._op_lock:
            if self.state == "RUNNING" or self._in_native_recipe:
                raise RuntimeError("运行中禁止直接进入 PAUSED，请先等待当前步骤收束")
            if self.state in ("HANDOFF_PENDING", "TEARDOWN", "CLOSED"):
                raise RuntimeError(f"当前状态 {self.state} 禁止进入 PAUSED")
            if self.state in ("READY", "AWAITING_RETEST_DECISION", "PAUSED"):
                self.state = "PAUSED"
                self.log(f"工位已暂停 ({reason})")
            return self.state

    def resume(self):
        with self._op_lock:
            if self.state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED") or self._in_native_recipe:
                raise RuntimeError(f"当前状态 {self.state} 禁止恢复运行")
            isolated_roles = [own.role for own in self.ownership.values() if own.isolated]
            if isolated_roles:
                raise RuntimeError(
                    f"以下角色处于未提交/未知隔离状态，禁止恢复运行: {', '.join(isolated_roles)}"
                )
            if self.state == "PAUSED":
                self.state = "AWAITING_RETEST_DECISION" if self.write_uncertain else "READY"
            return self.state

    def _read_role_snapshot_for_handoff(self, role_name):
        role_cfg = (self.config.get("roles") or {})[role_name]
        dev_id = role_cfg.get("device")
        if dev_id is None:
            return {"mode": role_cfg.get("mode", "manual"), "device": None}
        dev_cfg = (self.config.get("devices") or {})[dev_id]
        port = self._port_for_cfg(dev_cfg)
        if role_name in self.power_roles():
            return port.read_power(dev_id, dev_cfg, int(role_cfg["channel"]))
        if role_name == "blackbody":
            return port.read_blackbody(dev_id, dev_cfg)
        if role_name == "dmm":
            return {"value": port.read_dmm(dev_id, dev_cfg)}
        return {"device": dev_id, "applied_steps": sorted(self.applied.keys())}

    def degrade_role(
        self,
        role_name: str,
        new_mode: str,
        *,
        operator: str,
        handoff_confirmed: bool = False,
        reason: str = "",
        allow_fault_isolation: bool = False,
        checkpoint: str = "operator_gate",
        run_id: str | None = None,
    ) -> dict:
        if new_mode not in VALID_ROLE_MODES:
            raise ValueError(f"无效目标模式: {new_mode!r}")
        with self._op_lock:
            if self.state == "RUNNING" or self._in_native_recipe:
                raise RuntimeError("运行中（含原生配方执行期间）禁止切换或退化模式")
            owner = self._measure_owner
            if owner is not None:
                # The state lock no longer spans device I/O, so a handoff must be refused by the
                # owner reservation itself: never revoke authority while a write/OFF is in flight.
                raise PermissionError(
                    f"工位正被 {owner['label']} 占用（线程 {owner['thread']}），禁止交接角色")
            if self.state not in ("PAUSED", "AWAITING_RETEST_DECISION"):
                raise RuntimeError(f"当前状态 {self.state} 不允许退化，须先停稳并进入 PAUSED 或故障检查点")
            if role_name not in self.ownership:
                raise ValueError(f"未知角色: {role_name!r}")

            own = self.ownership[role_name]
            if own.isolated:
                raise RuntimeError(f"角色 {role_name} 已处于故障隔离状态，禁止再次交接")
            validate_degradation_transition(own.mode, new_mode)
            if own.mode == new_mode:
                return own.to_dict()

            if self.write_uncertain:
                raise RuntimeError("write_uncertain 为真时禁止退化角色，请先核验并清除不确定状态")
            if not str(operator or "").strip():
                raise ValueError("角色退化必须提供明确的 operator 确认人")
            if not handoff_confirmed:
                raise PermissionError("角色退化须由操作员明确确认当前状态与收尾责任 (handoff_confirmed=True)")
            saved_state = self.state
            self.state = "HANDOFF_PENDING"
            self._init_evidence = None

        try:
            roles_cfg = self.config.get("roles") or {}
            if role_name == "blackbody" and new_mode == "manual" and own.device_id is not None:
                bb_cfg = (self.config.get("devices") or {})[own.device_id]
                allowed, msg = self._port_for_cfg(bb_cfg).can_degrade_blackbody_to_manual(own.device_id)
                if not allowed:
                    raise RuntimeError(f"共享黑体存在其他活跃租约，禁止单方面退化为 manual: {msg}")

            handoff_tx_id = uuid4().hex
            endpoint_key = self._endpoint_key_for_role(role_name)
            dev_cfg = (self.config.get("devices") or {}).get(own.device_id, {})
            resource = "power" if own.channel is not None else role_name
            if dev_cfg.get("shared"):
                prep = self.hub_port().prepare_handoff(resource, own.device_id, own.channel, own.shutdown_owner)
                handoff_tx_id = prep.get("handoff_tx_id") or handoff_tx_id

            if self.handoff_ledger is not None:
                prep_entry = {
                    "system_id": self.config.get("system_id"),
                    "run_id": run_id,
                    "checkpoint": checkpoint,
                    "handoff_tx_id": handoff_tx_id,
                    "role": role_name,
                    "device_id": own.device_id,
                    "channel": own.channel,
                    "endpoint_key": endpoint_key,
                    "old_mode": own.mode,
                    "new_mode": new_mode,
                    "old_shutdown_owner": own.shutdown_owner,
                    "new_shutdown_owner": SHUTDOWN_OWNER_FOR_MODE[new_mode],
                    "old_epoch": own.ownership_epoch,
                    "new_epoch": own.ownership_epoch,
                    "operator": operator,
                    "reason": reason,
                    "commit_status": "preparing",
                }
                try:
                    self.handoff_ledger.append(prep_entry)
                except OSError as error:
                    if dev_cfg.get("shared"):
                        try:
                            self.hub_port().isolate_lease(resource, own.device_id, own.channel, f"preparing write failed: {error}")
                        except Exception:
                            pass
                    with self._op_lock:
                        own.isolated = True
                        own.isolated_reason = f"交接预写审计失败: {error}"
                    raise

            def _record_aborted(err_msg, *, isolate_hub=True):
                if isolate_hub and dev_cfg.get("shared"):
                    try:
                        response = self.hub_port().isolate_lease(resource, own.device_id, own.channel, err_msg)
                        if not response:
                            err_msg = f"{err_msg} / Hub 未找到本会话可隔离的租约"
                    except Exception as hub_error:
                        err_msg = f"{err_msg} / Hub 隔离未确认: {hub_error}"
                with self._op_lock:
                    own.isolated = True
                    own.isolated_reason = str(err_msg)
                    entry = {
                        "system_id": self.config.get("system_id"),
                        "run_id": run_id,
                        "checkpoint": checkpoint,
                        "handoff_tx_id": handoff_tx_id,
                        "role": role_name,
                        "device_id": own.device_id,
                        "channel": own.channel,
                        "endpoint_key": endpoint_key,
                        "old_mode": own.mode,
                        "new_mode": new_mode,
                        "old_shutdown_owner": own.shutdown_owner,
                        "new_shutdown_owner": own.shutdown_owner,
                        "old_epoch": own.ownership_epoch,
                        "new_epoch": own.ownership_epoch,
                        "operator": operator,
                        "hardware_snapshot": None,
                        "epoch_power_commands": self._epoch_power_command_snapshot(),
                        "reason": reason or str(err_msg),
                        "error": str(err_msg),
                        "commit_status": "aborted_unknown",
                    }
                    if self.handoff_ledger is not None:
                        entry = self.handoff_ledger.append(entry)
                    self.handoff_events.append(entry)

            hw_snapshot = None
            if role_name in self.power_roles() and own.device_id is not None:
                try:
                    hw_snapshot = self._read_role_snapshot_for_handoff(role_name)
                    if own.mode == "managed" and not allow_fault_isolation:
                        det_cfg = roles_cfg.get("detector_power") or {}
                        cool_cfg = roles_cfg.get("cooler_power") or {}
                        if det_cfg.get("device") is not None and cool_cfg.get("device") is not None:
                            det_snap = hw_snapshot if role_name == "detector_power" else self._read_role_snapshot_for_handoff("detector_power")
                            cool_snap = hw_snapshot if role_name == "cooler_power" else self._read_role_snapshot_for_handoff("cooler_power")
                            validate_symmetric_power_handoff(det_snap, cool_snap, det_cfg, cool_cfg)
                except Exception as err:
                    _record_aborted(err)
                    raise RuntimeError(f"交接回读/安全态校验失败，已隔离角色 {role_name}: {err}") from err
            elif role_name in ("blackbody", "dmm") and own.device_id is not None:
                try:
                    hw_snapshot = self._read_role_snapshot_for_handoff(role_name)
                except Exception as err:
                    _record_aborted(err)
                    raise RuntimeError(f"交接回读失败，已隔离角色 {role_name}: {err}") from err
            elif role_name == "detector":
                try:
                    self.close_detector_connections()
                    hw_snapshot = self._read_role_snapshot_for_handoff(role_name)
                except Exception as err:
                    _record_aborted(err)
                    raise RuntimeError(f"探测器断连回读失败，已隔离角色 {role_name}: {err}") from err

            old_mode = own.mode
            old_owner = own.shutdown_owner
            old_epoch = own.ownership_epoch
            new_owner = SHUTDOWN_OWNER_FOR_MODE[new_mode]
            new_epoch = old_epoch + 1

            role_epoch_cmds = {}
            binding = self.supplies.get(role_name)
            if binding is not None:
                base = self._epoch_baselines.get(role_name, {"on_commands": 0, "off_commands": 0})
                role_epoch_cmds = {
                    "on_commands": binding.power_on_commands - base["on_commands"],
                    "off_commands": binding.power_off_commands - base["off_commands"],
                }

            if dev_cfg.get("shared"):
                try:
                    response = self.hub_port().release_role_leases(
                        role_name, own.device_id, own.channel, handoff_to=new_owner
                    )
                    if not response:
                        raise RuntimeError("Hub 未确认本会话的共享租约交接")
                except Exception as error:
                    _record_aborted(error, isolate_hub=False)
                    raise RuntimeError(f"Hub 交接未确认，已隔离角色 {role_name}: {error}") from error

            entry = {
                "system_id": self.config.get("system_id"),
                "run_id": run_id,
                "checkpoint": checkpoint,
                "handoff_tx_id": handoff_tx_id,
                "role": role_name,
                "device_id": own.device_id,
                "channel": own.channel,
                "endpoint_key": endpoint_key,
                "old_mode": old_mode,
                "new_mode": new_mode,
                "old_shutdown_owner": old_owner,
                "new_shutdown_owner": new_owner,
                "old_epoch": old_epoch,
                "new_epoch": new_epoch,
                "operator": operator,
                "hardware_snapshot": hw_snapshot,
                "epoch_power_commands": role_epoch_cmds,
                "reason": reason,
                "commit_status": "committed",
            }
            if self.handoff_ledger is not None:
                try:
                    entry = self.handoff_ledger.append(entry)
                except OSError as error:
                    with self._op_lock:
                        own.isolated = True
                        own.isolated_reason = f"交接审计写入失败: {error}"
                    raise
            with self._op_lock:
                own.degraded_from = old_mode
                own.mode = new_mode
                own.write_authority = False
                own.shutdown_owner = new_owner
                own.ownership_epoch = new_epoch
                own.last_handoff_utc = datetime.now(timezone.utc).isoformat()
                roles_cfg[role_name]["mode"] = new_mode
                if binding is not None:
                    binding.mode = new_mode
                    self._epoch_baselines[role_name] = {
                        "on_commands": binding.power_on_commands,
                        "off_commands": binding.power_off_commands,
                    }
                self.handoff_events.append(entry)
            self.log(f"角色 {role_name} 已退化: {old_mode}({old_owner}) -> {new_mode}({new_owner}), epoch={new_epoch}")
            return own.to_dict()
        finally:
            with self._op_lock:
                if self.state == "HANDOFF_PENDING":
                    self.state = saved_state

    def power_off_action(self, role_name, *, force=False, threshold=None):
        """The single controlled OFF *action* (shared lease authority + detector-first ordering).

        Shared rails are retired through their Hub lease (``handoff_to="software"``); an independent
        rail is written through the guarded ``output``.  ``cooler_power`` first requires a *proven*
        detector OFF -- an unproven OFF or a stale/failed readback raises here, leaving the cooler
        untouched (no attach/manual bypass).  Returned evidence is what the caller audits:

        ``{"role", "shared", "action", "verified", "verified_by", "lease_retired"}`` where
        ``action`` is ``output_off`` / ``already_off`` / ``lease_retired`` / ``skipped``.

        ``threshold`` defaults to the role's configured ``off_current_max_a``: **every** action --
        including ``already_off`` and ``lease_retired`` -- must pass the strict OFF current check
        before it may be reported as a shutdown.  Retirement (software authority) and physical OFF
        are separate facts; the caller gets both and may not infer one from the other.
        """
        self._require_owner_thread(f"关断 {role_name}")
        with self._control_scope(f"关断 {role_name}"):
            # Deliberately **no** ``_finish_control``: a stop accepted during a safety OFF must not
            # abort the ordered power-off (it is consumed later by the run's commit point).
            with self._op_lock:
                self._require_control(f"关断 {role_name}")
                own = self.ownership.get(role_name)
                if own is not None and own.isolated:
                    raise RuntimeError(f"{role_name} 处于故障隔离状态，状态未知，禁止关断")
                if own is not None and own.shutdown_owner != "software":
                    return {"role": role_name, "shared": False, "action": "skipped",
                            "reason": f"shutdown_owner={own.shutdown_owner}", "verified": None}
                device_id = getattr(own, "device_id", None) if own is not None else None
                device_cfg = (self.config.get("devices") or {}).get(device_id) or {}
                shared = bool(device_cfg.get("shared"))
                channel = getattr(own, "channel", None) if own is not None else None
                if threshold is None:
                    # Unified criterion: the same configured OFF-current limit the local paths use.
                    threshold = validate_power_off_limit(
                        (self.config.get("roles") or {}).get(role_name, {}).get(
                            "off_current_max_a", DEFAULT_POWER_OFF_MAX_CURRENT_A))
            # Owner-exclusive device section: dependency proof, lease retirement, rail write and the
            # OFF readback all happen without the state lock (cancel/state reads stay reachable).
            if role_name == "cooler_power":
                self._require_detector_power_off_for_cooler_off()

            evidence = {"role": role_name, "shared": shared, "action": None, "verified": None,
                        "verified_by": None, "lease_retired": False}

            def _verified(reading, source):
                check = _off_check(reading, threshold)
                evidence["verified"] = check
                evidence["verified_by"] = source
                if not check["passed"]:
                    # Fail closed: an unverified OFF is never a success and never proof for a
                    # dependent rail (a still-drawing rail is reported with its measurement).
                    raise RuntimeError(
                        f"{role_name} 关断未通过电流门槛: "
                        f"{json.dumps(check, ensure_ascii=False)}")
                return check

            if shared and device_id is not None:
                port = self.hub_port()
                prior_lease = port.current_lease_id("power", device_id, channel)
                if prior_lease is not None:
                    # Lease authority: the Hub schedules *and* performs the physical OFF on
                    # retirement (its own detector-OFF dependency is enforced hub-side).  The
                    # station must not write the rail behind the lease it is about to release.
                    try:
                        reply = port.release_role_leases(role_name, device_id, channel,
                                                         handoff_to="software")
                    except Exception as err:
                        # The lease may or may not be gone and the rail may or may not be off:
                        # never report this as a completed shutdown.
                        raise RuntimeError(
                            f"{role_name} 租约退役结果不确定: {err}") from err
                    if not isinstance(reply, dict) or reply.get("released") is not True:
                        # No positive acknowledgement -> no positive evidence (never invent one).
                        raise RuntimeError(
                            f"{role_name} 租约退役未获确认: {reply!r}")
                    evidence.update(action="lease_retired", lease_retired=True,
                                    hub_cleanup_pending=bool(reply.get("cleanup_pending")))
                    _verified(self.supply(role_name).read(), "hub_retire+readback")
                    return evidence
                wrote = False
                try:
                    if force or self.supply(role_name).read().get("enabled"):
                        # ``_output_locked`` directly: we already own the reservation, and a stop
                        # accepted during the safety OFF must not be consumed here.
                        self._output_locked(role_name, False)
                        wrote = True
                        evidence["action"] = "output_off"
                    else:
                        evidence["action"] = "already_off"
                except Exception as off_error:
                    # A shared write acquires a lease before it writes: whatever it created must be
                    # retired here, otherwise a failed OFF silently keeps software authority.
                    acquired = port.current_lease_id("power", device_id, channel)
                    if acquired is not None and acquired != prior_lease:
                        try:
                            reply = port.release_role_leases(role_name, device_id, channel,
                                                             handoff_to="software")
                        except Exception as recycle_error:
                            # Both the OFF and the rollback failed: the message carries BOTH texts so
                            # the persisted audit/diagnostic keeps the original OFF error too.
                            raise RuntimeError(
                                f"{role_name} 关断失败: {off_error}; "
                                f"回收租约失败: {recycle_error}") from recycle_error
                        if not isinstance(reply, dict) or reply.get("released") is not True:
                            raise RuntimeError(
                                f"{role_name} 关断失败: {off_error}; "
                                f"回收租约未获确认: {reply!r}")
                        evidence["lease_retired"] = True
                        evidence["lease_retired_after_failed_off"] = True
                        raise RuntimeError(
                            f"{role_name} 关断未确认（写响应丢失）；已回收本次取得的租约")
                    raise
                acquired = port.current_lease_id("power", device_id, channel)
                if acquired is not None and acquired != prior_lease:
                    # Normal path: retire the lease this OFF acquired, and treat a lost retirement
                    # reply as "unproven", never as success.
                    try:
                        reply = port.release_role_leases(role_name, device_id, channel,
                                                         handoff_to="software")
                    except Exception as err:
                        raise RuntimeError(
                            f"{role_name} 关断租约退役结果不确定: {err}") from err
                    if not isinstance(reply, dict) or reply.get("released") is not True:
                        raise RuntimeError(f"{role_name} 关断租约退役未获确认: {reply!r}")
                    evidence["lease_retired"] = True
                    evidence["hub_cleanup_pending"] = bool(reply.get("cleanup_pending"))
                _verified(self.supply(role_name).read(),
                          "hub_write+readback" if wrote else "readback")
                return evidence

            if force or self.supply(role_name).read().get("enabled"):
                self._output_locked(role_name, False)
                evidence["action"] = "output_off"
                _verified(self.supply(role_name).read(), "station")
                return evidence
            evidence["action"] = "already_off"
            _verified(self.supply(role_name).read(), "readback")
            return evidence

    def safe_shutdown(self, standby_c=25.0):
        """Shut down only hardware still owned by software (detector_power -> cooler_power -> blackbody)."""
        self._require_owner_thread("执行安全收尾")
        with self._op_lock:
            if self.state in ("HANDOFF_PENDING", "CLOSED") or self._in_native_recipe:
                raise RuntimeError(f"当前状态 {self.state} 禁止执行安全收尾")
        # The shutdown itself runs as one owner-scoped device section: the state lock only guarded
        # the entry check, so ``execution_state`` / ``request_stop`` stay reachable while a rail or
        # a handle close answers slowly.
        with self._control_scope("执行安全收尾"):
            errors = []
            shutdown_roles = []
            skipped_roles = []
            # Set when the detector stop action fails: the cooler must then be skipped in this call.
            detector_blocked = None
            try:
                self.close_detector_connections()
            except Exception as err:  # a comm-close failure must never skip the power handling
                errors.append(f"close_detector: {err}")

            ordered_power = [
                name for name in ("detector_power", "cooler_power") if name in self.power_roles()
            ] + [name for name in self.power_roles() if name not in ("detector_power", "cooler_power")]
            for role_name in ordered_power:
                own = self.ownership.get(role_name)
                if own is None or own.device_id is None:
                    continue
                if role_name == "cooler_power" and detector_blocked is not None:
                    # Same shutdown call: the detector stop failed (or its retirement result is
                    # unknown), so the cooler must NOT be attempted at all -- a later Hub rejection
                    # is not the assembly guarantee we rely on.
                    reason = f"blocked_by_detector_power: {detector_blocked}"
                    skipped_roles.append({"role": role_name, "reason": reason})
                    errors.append(f"{role_name}: {reason}")
                    continue
                if own.isolated:
                    skipped_roles.append({"role": role_name, "reason": "isolated"})
                    continue
                if own.shutdown_owner != "software":
                    skipped_roles.append({"role": role_name, "reason": f"shutdown_owner={own.shutdown_owner}"})
                    continue
                try:
                    # One controlled action for both shared (lease authority) and independent rails.
                    evidence = self.power_off_action(role_name)
                    if evidence["action"] == "skipped":
                        skipped_roles.append({"role": role_name, "reason": evidence.get("reason")})
                    else:
                        shutdown_roles.append(role_name)
                except Exception as err:
                    errors.append(f"{role_name}: {err}")
                    if role_name == "detector_power":
                        # Any detector failure (write, verification or lease retirement) blocks the
                        # cooler for the rest of THIS shutdown; the cooler lease is retained.
                        detector_blocked = str(err) or type(err).__name__

            bb_own = self.ownership.get("blackbody")
            if bb_own is not None and bb_own.device_id is not None:
                if bb_own.isolated:
                    skipped_roles.append({"role": "blackbody", "reason": "isolated"})
                elif bb_own.shutdown_owner != "software":
                    skipped_roles.append({"role": "blackbody", "reason": f"shutdown_owner={bb_own.shutdown_owner}"})
                else:
                    bb_cfg = (self.config.get("devices") or {}).get(bb_own.device_id, {})
                    try:
                        if bb_cfg.get("shared"):
                            port = self._port_for_cfg(bb_cfg)
                            if port.has_lease("blackbody", bb_own.device_id, None):
                                port.release_role_leases("blackbody", bb_own.device_id, handoff_to="software")
                                shutdown_roles.append("blackbody")
                            else:
                                skipped_roles.append({"role": "blackbody", "reason": "no_active_lease"})
                        else:
                            self._port_for_cfg(bb_cfg).set_blackbody(bb_own.device_id, bb_cfg, float(standby_c))
                            shutdown_roles.append("blackbody")
                    except Exception as err:
                        errors.append(f"blackbody: {err}")

            if errors:
                raise RuntimeError("安全收尾存在异常: " + " ; ".join(errors))
            return {"shutdown": shutdown_roles, "skipped": skipped_roles}

    def _confirm_manual(self, role_name, action, details, manual_confirm_cb, manual_confirmed):
        cb = manual_confirm_cb or self.manual_confirm_cb
        if cb is not None:
            return _validate_manual_ack(role_name, action, cb(role_name, action, details))
        if isinstance(manual_confirmed, dict) and role_name in manual_confirmed:
            return _validate_manual_ack(role_name, action, manual_confirmed[role_name])
        if manual_confirmed is True:
            return {"confirmed": True, "operator": "operator"}
        raise RuntimeError(f"{role_name} 处于 manual 模式，需操作员确认 ({action})")

    def _attest_power(self, role_name, role_cfg, manual_confirm_cb, manual_confirmed):
        ack = self._confirm_manual(role_name, "confirm_power_on", role_cfg, manual_confirm_cb, manual_confirmed)
        if ack.get("enabled") is False:
            raise RuntimeError(f"{role_name} 人工供电确认为关闭状态 (enabled=False)")
        exp_v = float(role_cfg.get("expected_voltage_v", 12.0))
        exp_a = float(role_cfg.get("expected_current_a", 2.0))
        reading = {
            "enabled": True,
            "set_voltage": _finite_number(ack.get("set_voltage", exp_v), f"{role_name}.set_voltage", min_val=0.0),
            "set_current": _finite_number(ack.get("set_current", exp_a), f"{role_name}.set_current", min_val=0.0),
            "voltage": _finite_number(ack.get("voltage", exp_v), f"{role_name}.voltage", min_val=0.0),
            "current": _finite_number(ack.get("current", 0.0), f"{role_name}.current", min_val=0.0),
            "attested_explicit": all(k in ack for k in ("set_voltage", "set_current", "voltage", "current")),
        }
        expect_rating(reading, exp_v, exp_a)
        return self.supply(role_name).record_manual_attestation(reading, str(ack.get("operator") or "operator"))

    def confirm_manual_power_off(self, role_name="detector_power", *, operator=None,
                                 manual_confirm_cb=None, manual_confirmed=False):
        """Record an operator-attested OFF for an unbound ``manual`` power role.

        Only an unbound manual role may be attested this way: when a physical supply is bound the
        station requires measured readback, and contradictory operator evidence is rejected.
        """
        self._require_owner_thread("人工确认电源断电")
        with self._op_lock:
            self._require_control("人工确认电源断电")
            if self._role_mode(role_name) != "manual":
                raise PermissionError(f"角色 {role_name} 不是 manual 模式，禁止人工断电确认")
            role_cfg = (self.config.get("roles") or {}).get(role_name) or {}
            if role_cfg.get("device") is not None:
                raise PermissionError(
                    f"角色 {role_name} 已绑定物理电源，禁止人工断电确认，请以实测电流核验")
            ack = self._confirm_manual(role_name, "confirm_power_off", {"role": role_name},
                                       manual_confirm_cb, manual_confirmed)
            if "enabled" in ack and ack["enabled"] is not False:
                raise ValueError("contradictory manual OFF confirmation: enabled must be False")
            limit = validate_power_off_limit(
                role_cfg.get("off_current_max_a", DEFAULT_POWER_OFF_MAX_CURRENT_A))
            if "current" in ack:
                passed, _reason, current_a = check_power_off_reading(
                    {"enabled": False, "current": ack["current"]}, limit)
                if not passed or current_a is None or current_a < 0.0:
                    raise ValueError(
                        "contradictory manual OFF confirmation: current must be finite, "
                        f"non-negative and <= {limit} A")
            for field_name in ("voltage", "set_voltage"):
                if field_name in ack:
                    value = _finite_number(ack[field_name], f"{role_name}.{field_name}", min_val=0.0)
                    if value > 0.1:
                        raise ValueError(
                            f"contradictory manual OFF confirmation: {field_name} must be 0, got {value}")
            reading = {"enabled": False, "voltage": 0.0, "current": 0.0,
                       "set_voltage": 0.0, "set_current": 0.0}
            attested_operator = str(operator or ack.get("operator") or "operator")
            self.supply(role_name).record_manual_attestation(reading, attested_operator)
            return dict(reading)

    def run(self, steps, settings, profile_path, *, point_id=None, run_id=None,
            blackbody_target=None, read_dmm=False, max_capture_retries=1,
            acknowledge_uncertain=False, archive_raw=True,
            manual_confirm_cb=None, manual_confirmed=False):
        self._require_owner_thread("启动运行")
        with self._op_lock:
            if self.state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED") or self._in_native_recipe:
                raise RuntimeError(f"工位当前状态 {self.state} 不允许启动运行")
            isolated_roles = [own.role for own in self.ownership.values() if own.isolated]
            if isolated_roles:
                raise RuntimeError(f"存在故障隔离角色 ({', '.join(isolated_roles)})，禁止继续测试")
            if self.state == "PAUSED":
                raise RuntimeError("工位当前处于 PAUSED，请先调用 resume() 并核验状态")
        # Unified execution reservation: `run()` is one owner-scoped measurement like a purpose, so
        # `execution_state`/`request_stop` recognise it and foreign threads cannot write into it.
        # The write_uncertain policy stays run()'s own (acknowledge_uncertain/recovery report).
        token = self.begin_measurement(
            f"run {run_id or point_id or self.state}".strip(),
            check_write_uncertain=False, require_operable=False, enter_running=True)

        attempt = None
        report = None
        run_error = None
        try:
            self.attempt_counter += 1
            attempt = Path(self.config["output_dir"]) / (
                datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
            attempt.mkdir(parents=True)
            trace = traceability_metadata(
                self.config, sample_std=int(self.config.get("sample_std", 0) or 0))
            report = {
                "run_id": run_id or attempt.name,
                "point_id": point_id,
                "attempt_index": self.attempt_counter,
                "started_utc": datetime.now(timezone.utc).isoformat(),
                "steps": list(steps),
                "settings": dict(settings),
                "profile": str(profile_path),
                "raw_archived": bool(archive_raw),
                "sdk_station_version": trace["sdk_station_version"],
                "sdk_analysis_version": trace["sdk_analysis_version"],
                "sdk_abi_version": trace["sdk_abi_version"],
                "sdk_build_id": trace["sdk_build_id"],
                "sdk_version_error": trace["sdk_version_error"],
                "sdk_dir": trace["sdk_dir"],
                "station_config_hash": trace["station_config_hash"],
                "detector_profile_hash": None,
                "statistics_mode": trace["statistics_mode"],
                "events": [],
                "status": "error",
                "command_ok": False,
                "valid_frames": 0,
                "metrics_available": False,
                "failure_category": None,
                "write_uncertain": self.write_uncertain,
                "power_telemetry": {},
                "power_commands": self._power_command_snapshot(),
                "epoch_power_commands": self._epoch_power_command_snapshot(),
                "ownership_epoch": {role: own.ownership_epoch for role, own in self.ownership.items()},
                "role_ownership": {role: own.to_dict() for role, own in self.ownership.items()},
                "handoff_events": list(self.handoff_events),
                "blackbody": None,
                "dmm_voltage_v": None,
            }

            def event(message):
                report["events"].append(message)
                self.log(message)

            profile = read_profile(profile_path)
            report["detector"] = profile["detector"]
            report["detector_profile_hash"] = canonical_sha256(profile)
            (attempt / "detector.json").write_text(
                json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            wire = [(step, commands(step, settings, profile)) for step in steps]
            if not wire and self.write_uncertain:
                # Fail-closed: a pure-capture run cannot prove the register state is known again.
                report["failure_category"] = "write_uncertain"
                raise RuntimeError("上一次寄存器写入状态未知，纯采集运行被拒绝，请先完整初始化或核验并清除")
            active_hub_leases = []
            hub_port = None
            for role_name, role_cfg in self.power_roles().items():
                mode = self._role_mode(role_name)
                dev_id = role_cfg.get("device")
                dev_cfg = (self.config.get("devices") or {}).get(dev_id, {}) if dev_id is not None else {}
                if not dev_cfg.get("shared") or mode not in ("managed", "attach"):
                    continue
                hub_port = hub_port or self.hub_port()
                ch = int(role_cfg["channel"])
                if mode == "managed":
                    try:
                        hub_port.ensure_lease(
                            "power",
                            dev_id,
                            ch,
                            shutdown_owner="software",
                            depends_on=self._power_depends_on(role_name),
                        )
                    except Exception:
                        report["failure_category"] = "power_precheck"
                        raise
                    active_hub_leases.append(("power", dev_id, ch))
                elif hub_port.has_lease("power", dev_id, ch):
                    active_hub_leases.append(("power", dev_id, ch))
            if read_dmm:
                dmm_role_cfg = (self.config.get("roles") or {}).get("dmm") or {}
                dmm_dev = dmm_role_cfg.get("device")
                if dmm_dev is not None and (self.config.get("devices") or {}).get(dmm_dev, {}).get("shared"):
                    hub_port = hub_port or self.hub_port()
                    if hub_port.has_lease("dmm", dmm_dev, None):
                        active_hub_leases.append(("dmm", dmm_dev, None))

            if wire:
                if "detector" not in (self.config.get("roles") or {}):
                    report["failure_category"] = "device_config"
                    raise RuntimeError("roles 未配置 detector 设备，无法执行探测器寄存器写入步骤")
                if self._role_mode("detector") != "managed":
                    report["failure_category"] = "detector_write_forbidden"
                    raise PermissionError("探测器角色没有寄存器写权限")
                if self.write_uncertain:
                    if not acknowledge_uncertain:
                        report["failure_category"] = "write_uncertain"
                        raise RuntimeError("上一次寄存器写入状态未知，请先重新确认或完整初始化后再继续")
                    required_steps = tuple(self.config.get("steps") or DETECTOR_STEPS)
                    provided_steps = tuple(steps or ())
                    missing_steps = sorted(set(required_steps) - set(provided_steps))
                    report["recovery_steps"] = {
                        "required": sorted(required_steps),
                        "provided": list(provided_steps),
                        "missing": missing_steps,
                    }
                    if not provided_steps or missing_steps:
                        # fail-closed: 部分初始化不能让寄存器回到已知状态，write_uncertain 必须保留
                        self.write_uncertain = True
                        report["write_uncertain"] = True
                        report["failure_category"] = "write_uncertain_incomplete_recovery"
                        raise RuntimeError(
                            "acknowledge_uncertain=True 只接受完整初始化步骤恢复；缺失 "
                            f"{', '.join(missing_steps) or '全部步骤'}，write_uncertain 保持为 True"
                        )
                    self.applied.clear()
                if self.config.get("raw_source") and not self.config.get("allow_simulated_capture"):
                    report["failure_category"] = "raw_replay_readonly"
                    raise RuntimeError("RAW 回放模式只提供采集和复算")
                for role_name, role_cfg in self.power_roles().items():
                    mode = self._role_mode(role_name)
                    if mode == "manual":
                        try:
                            report["power_telemetry"][role_name] = self._attest_power(
                                role_name, role_cfg, manual_confirm_cb, manual_confirmed
                            )
                        except Exception:
                            report["failure_category"] = "manual_precheck"
                            raise
                        continue
                    try:
                        # Shared precheck with the power-preserving retest path (one implementation).
                        state = self.verify_power_on(role_name)
                        report["power_telemetry"][role_name] = state
                        if not state.get("enabled"):
                            if role_name == "detector_power" and mode == "managed":
                                self.release_detector(clear_uncertain=False)
                            raise RuntimeError(f"{role_name} 输出未开启")
                    except Exception:
                        if mode == "attach":
                            report["failure_category"] = "attach_precheck_inconclusive"
                            report["status"] = "inconclusive"
                        else:
                            report["failure_category"] = "power_precheck"
                        raise
                remaining = self.detector_ready_after - time.monotonic()
                if remaining > 0:
                    self.log(f"等待探测器上电启动 {remaining:.1f} 秒")
                    # The boot wait must be owner-cancellable: a bare sleep would swallow a stop for
                    # the whole window (the register write is only allowed after this gate).
                    deadline = time.monotonic() + remaining
                    while True:
                        self.raise_if_cancelled()
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        time.sleep(min(0.05, left))
                self.pending_discard = settings["discard"]

            bb_spec = blackbody_target or self.config.get("blackbody_target")
            bb_role = (self.config.get("roles") or {}).get("blackbody")
            bb_mode = self._role_mode("blackbody") if bb_role else None
            bb_id = bb_role.get("device") if bb_role else None
            if bb_spec and bb_role:
                if bb_mode == "manual":
                    try:
                        ack = self._confirm_manual("blackbody", "confirm_blackbody_stable", bb_spec, manual_confirm_cb, manual_confirmed)
                        if bb_id is not None:
                            bb_cfg = self.config["devices"][bb_id]
                            bb_obs = self._port_for_cfg(bb_cfg).stabilize_blackbody(
                                bb_id, bb_cfg,
                                bb_spec["target_c"], bb_spec["tolerance_c"],
                                bb_spec["stable_window_ms"], bb_spec["timeout_ms"],
                                bb_spec.get("require_device_stable", False),
                                read_only=True,
                                reserve_condition=not self.ownership["blackbody"].degraded_from,
                            )
                            bb_obs["source"] = "manual"
                            bb_obs["operator"] = str(ack.get("operator") or "operator")
                            report["blackbody"] = bb_obs
                        else:
                            if ack.get("actual_c") is None:
                                raise ValueError("blackbody 人工确认必须提供有效的 actual_c 实测温度")
                            target_c = _finite_number(bb_spec["target_c"], "blackbody.target_c")
                            tol_c = _finite_number(bb_spec["tolerance_c"], "blackbody.tolerance_c", min_val=0.0, exclusive_min=True)
                            actual_c = _finite_number(ack.get("actual_c"), "blackbody.actual_c")
                            if abs(actual_c - target_c) > tol_c:
                                raise RuntimeError(
                                    f"黑体人工实测温度 {actual_c:.3f} °C 超出目标 {target_c:.3f} ± {tol_c:.3f} °C 容差"
                                )
                            report["blackbody"] = {
                                "source": "manual",
                                "target_c": target_c,
                                "actual_c": actual_c,
                                "tolerance_c": tol_c,
                                "operator": str(ack.get("operator") or "operator"),
                                "stabilized_mono_ns": time.monotonic_ns(),
                                "stabilized_utc": datetime.now(timezone.utc).isoformat(),
                            }
                    except Exception:
                        report["failure_category"] = "blackbody_manual_unconfirmed"
                        raise
                else:
                    try:
                        bb_cfg = self.config["devices"][bb_id]
                        report["blackbody"] = self._port_for_cfg(bb_cfg).stabilize_blackbody(
                            bb_id,
                            bb_cfg,
                            bb_spec["target_c"],
                            bb_spec["tolerance_c"],
                            bb_spec["stable_window_ms"],
                            bb_spec["timeout_ms"],
                            bb_spec.get("require_device_stable", True),
                            read_only=(bb_mode == "attach"),
                            reserve_condition=not self.ownership["blackbody"].degraded_from,
                        )
                    except Exception:
                        report["failure_category"] = "blackbody_unstable"
                        raise

            if bb_spec and bb_role and bb_id is not None and (self.config.get("devices") or {}).get(bb_id, {}).get("shared"):
                if self.hub_port().has_lease("blackbody", bb_id, None):
                    active_hub_leases.append(("blackbody", bb_id, None))
            if active_hub_leases:
                try:
                    self.hub_port().verify_leases_active(active_hub_leases)
                except Exception:
                    report["failure_category"] = "power_precheck"
                    raise

            for step, frames in wire:
                # A stop requested between native calls must end the run, not be forgotten.
                self.raise_if_cancelled()
                event(STEPS[step])
                # Event delivery can accept a stop. Recheck before admitting the write and
                # invalidate the old evidence only once the write is admitted.
                det_role = self.config["roles"]["detector"]
                det_id = det_role["device"]
                det_cfg = self.config["devices"][det_id]
                try:
                    self._apply_step(step, frames, log=event, det_id=det_id, det_cfg=det_cfg,
                                     invalidate_init_evidence=True, mark_state=False)
                except PurposeCancelledError:
                    report["write_uncertain"] = self.write_uncertain
                    raise
                except Exception:
                    # Same fail-closed mark as the primitive; the state machine stays RUNNING until
                    # result.json is archived (the finally block owns the transition).
                    report["write_uncertain"] = True
                    report["failure_category"] = "detector_write_uncertain"
                    raise
            if wire:
                report["command_ok"] = True
                self.write_uncertain = False
                report["write_uncertain"] = False

            try:
                if (self.config.get("capture_requires_detector_power") and not wire
                        and self._role_mode("detector_power") == "manual"):
                    report["power_telemetry"]["detector_power"] = self._attest_power(
                        "detector_power", self.config["roles"]["detector_power"], manual_confirm_cb, manual_confirmed
                    )
                self.require_capture_power()
            except Exception:
                det_mode = self._role_mode("detector_power")
                if det_mode == "attach":
                    report["failure_category"] = "attach_precheck_inconclusive"
                    report["status"] = "inconclusive"
                else:
                    report["failure_category"] = "power_precheck"
                raise

            last_capture_err = None
            for cap_attempt in range(max_capture_retries + 1):
                # Before a retry (and before the first attempt) the owner's stop request wins:
                # IR_RequestStop only aborts the *current* native scope, never the next one.
                self.raise_if_cancelled()
                if cap_attempt > 0:
                    try:
                        self.require_capture_power()
                    except Exception:
                        det_mode = self._role_mode("detector_power")
                        if det_mode == "attach":
                            report["failure_category"] = "attach_precheck_inconclusive"
                            report["status"] = "inconclusive"
                        else:
                            report["failure_category"] = "power_precheck"
                        raise
                    if bb_spec and bb_role and bb_id is not None:
                        try:
                            bb_cfg = self.config["devices"][bb_id]
                            bb_now = self._port_for_cfg(bb_cfg).read_blackbody(bb_id, bb_cfg)
                            req_stable = bb_spec.get("require_device_stable", bb_mode != "manual")
                            if (abs(float(bb_now["actual_c"]) - float(bb_spec["target_c"])) > float(bb_spec["tolerance_c"])
                                    or (req_stable and not bool(bb_now.get("stable")))):
                                raise RuntimeError(
                                    f"actual={bb_now.get('actual_c')}, target={bb_spec['target_c']}±{bb_spec['tolerance_c']}, stable={bb_now.get('stable')}"
                                )
                        except Exception as bb_err:
                            report["failure_category"] = "blackbody_unstable"
                            raise RuntimeError(f"采集重试前黑体偏离或失稳：{bb_err}") from bb_err
                if active_hub_leases:
                    try:
                        self.hub_port().verify_leases_active(active_hub_leases)
                    except Exception:
                        report["failure_category"] = "power_precheck"
                        raise
                try:
                    pixels, stamps, (mean, noise), cap_mono_ns = self.bench().capture(
                        settings["frames"], settings["discard"]
                    )
                    report["capture_started_mono_ns"] = cap_mono_ns
                    break
                except RuntimeError as error:
                    if self.cancel_requested() or is_cancelled_error(error):
                        # Operator cancel (or IR_CANCELLED from the SDK): never retried, never
                        # recorded as a normal capture failure.  The teardown still runs.
                        report["status"] = "cancelled"
                        report["failure_category"] = "cancelled"
                        report["capture_cancelled"] = True
                        self.log("[cancel] 采集已取消，停止重试并按安全收尾退出")
                        raise PurposeCancelledError("操作员已取消当前运行") from error
                    last_capture_err = error
                    try:
                        self.bench().close_camera()
                    except RuntimeError:
                        pass
                    if cap_attempt >= max_capture_retries:
                        prefix = "配置命令已收到 ACK，" if wire else ""
                        report["failure_category"] = "capture_failed"
                        raise RuntimeError(f"{prefix}FX3 取图失败：{last_capture_err}") from last_capture_err
                    event(f"采集失败，重试一次（第 {cap_attempt + 1} 次）：{error}")

            if active_hub_leases:
                try:
                    self.hub_port().verify_leases_active(active_hub_leases)
                except Exception:
                    report["failure_category"] = "lease_lost_during_capture"
                    raise

            self.pending_discard = 0
            if archive_raw:
                pixels.astype("<u2", copy=False).tofile(attempt / "frames.raw")
                with (attempt / "frames.csv").open("w", newline="", encoding="utf-8") as file:
                    rows = csv.writer(file)
                    rows.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                                   "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
                    for index, stamp in enumerate(stamps):
                        rows.writerow([index, pixels.shape[2], pixels.shape[1], pixels.shape[2] * 2,
                                       "RAW16_LE", self.sdk.camera.valid_bits or 16, "little",
                                       stamp.sequence, stamp.timestamp_ns, stamp.time_origin, stamp.lost_frames])
            if read_dmm:
                dmm_role = (self.config.get("roles") or {}).get("dmm") or {}
                dmm_id = dmm_role.get("device")
                if self._role_mode("dmm") == "manual" and dmm_id is None:
                    try:
                        ack = self._confirm_manual("dmm", "read_dmm_manual", dmm_role, manual_confirm_cb, manual_confirmed)
                        if "value" not in ack or ack["value"] is None:
                            raise ValueError("manual 模式 DMM 确认必须提供有限 numeric value")
                        report["dmm_voltage_v"] = _finite_number(ack["value"], "dmm.value")
                    except Exception:
                        report["failure_category"] = "dmm_manual_unconfirmed"
                        raise
                elif dmm_id is not None:
                    dmm_cfg = self.config["devices"][dmm_id]
                    report["dmm_voltage_v"] = self._port_for_cfg(dmm_cfg).read_dmm(dmm_id, dmm_cfg)
            # The native call returned successfully, but a stop accepted while it was running still
            # wins: consume it before any result work (never record an "ok" after a stop).
            self.raise_if_cancelled()
            uniform = np.flatnonzero(pixels.min(axis=(1, 2)) == pixels.max(axis=(1, 2))).tolist()
            if active_hub_leases:
                try:
                    self.hub_port().verify_leases_active(active_hub_leases)
                except Exception:
                    report["failure_category"] = "lease_lost_during_capture"
                    raise
            # Final linearization: either the result is committed (teardown entered, later stops are
            # refused) or a stop that arrived up to this instant cancels the run.
            if not self.commit_measurement(token):
                # Defensive: losing the reservation must never be reported as a successful run.
                raise RuntimeError("执行所有权已丢失，拒绝写入成功结果")
            report.update(
                status="ok",
                valid_frames=int(pixels.shape[0]),
                metrics_available=True,
                uniform_frame_indices=uniform,
                shape=list(pixels.shape),
                mean_dn=mean,
                temporal_noise_dn=noise,
                min_dn=int(pixels.min()),
                max_dn=int(pixels.max()),
            )
            return pixels[-1].copy(), report, attempt
        except Exception as error:
            run_error = error
            if report is not None:
                report["error"] = str(error)
                if isinstance(error, PurposeCancelledError):
                    # Cancellation is not a hardware failure: archive it as such, never as "ok".
                    report["status"] = "cancelled"
                    report["failure_category"] = "cancelled"
                elif report["failure_category"] is None:
                    report["failure_category"] = "unexpected_error"
            raise
        finally:
            # Finalizing: late stop requests are refused from here on, so the archive write and the
            # ordered exit cannot be disturbed by a cancel that arrives during teardown.
            self.enter_teardown(token)
            try:
                if report is not None and attempt is not None:
                    # Snapshot every report field while the station is still RUNNING, then persist
                    # result.json atomically BEFORE the state machine leaves RUNNING: the archive
                    # records the transition target, so it can never lag the hardware state.
                    with self._op_lock:
                        report["finished_utc"] = datetime.now(timezone.utc).isoformat()
                        report["station_state"] = self._run_exit_state()
                        report["acknowledged_commands"] = copy.deepcopy(self.applied)
                        report["power_commands"] = self._power_command_snapshot()
                        report["epoch_power_commands"] = self._epoch_power_command_snapshot()
                        report["ownership_epoch"] = {role: own.ownership_epoch for role, own in self.ownership.items()}
                        report["role_ownership"] = {role: own.to_dict() for role, own in self.ownership.items()}
                        report["handoff_events"] = list(self.handoff_events)
                        report["power_observations"] = self._power_observation_snapshot()
                        try:
                            self._archive_result(attempt, report)
                        except Exception as archive_error:
                            if run_error is not None:
                                # Never mask the original failure with an archive error.
                                self.log(f"result.json 归档失败（保留原始异常）: {archive_error}")
                            else:
                                raise
            finally:
                # Same owner-aware exit transition as a purpose: an unresolved register write keeps
                # AWAITING_RETEST_DECISION (never silently cleared by leaving the run).
                self.end_measurement(token)

    def _run_exit_state(self):
        """Target state once :meth:`run` leaves ``RUNNING`` (``write_uncertain`` gates the restest)."""
        if self.state != "RUNNING":
            return self.state
        return "AWAITING_RETEST_DECISION" if self.write_uncertain else "READY"

    @staticmethod
    def _archive_result(attempt, report):
        """Atomically write ``result.json`` (temp file + ``os.replace``), cleaning stale temps."""
        target = Path(attempt) / "result.json"
        tmp = target.with_name(target.name + ".tmp")
        try:
            tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, target)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        return target

    def preview(self):
        self._require_owner_thread("执行 preview()")
        with self._op_lock:
            if self.state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED") or self._in_native_recipe:
                raise RuntimeError(f"当前状态 {self.state} 禁止执行 preview()")
            if self.write_uncertain:
                raise RuntimeError("上一次寄存器写入状态未知，禁止执行 preview()")
            self.require_capture_power()
            if self.pending_discard:
                self.bench().start_camera()
                self.bench().call("IR_FlushFrames", self.pending_discard, 2000, None)
                self.pending_discard = 0
            return self.bench().preview()

    def close(self):
        """Close direct handles without changing power.

        Shared software leases request Hub shutdown or standby. Frozen handoffs
        are released into isolation, preserving their hardware state.
        """
        self._require_owner_thread("立即 close()")
        with self._op_lock:
            if self.state in ("RUNNING", "HANDOFF_PENDING") or self._in_native_recipe:
                raise RuntimeError(f"当前状态 {self.state} 禁止立即 close()")
            if self.state == "CLOSED":
                return
            self.state = "TEARDOWN"
        errors = []
        try:
            if self.sdk is not None:
                try:
                    self.sdk.close()
                except Exception as err:
                    errors.append(str(err))
            if self._hub_port is not None:
                try:
                    self._hub_port.close()
                except Exception as err:
                    errors.append(str(err))
            if errors:
                raise RuntimeError(" / ".join(errors))
        finally:
            with self._op_lock:
                self.state = "CLOSED"


