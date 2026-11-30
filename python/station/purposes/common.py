"""Shared engine for the 13 production-test purposes (2nd-class flow, FPA & component sheets).

Design boundaries
- Pure Python on top of ``Station`` / ``Bench`` / ``analysis_api`` (SDK untouched).
- No ``.raw`` archiving: synthetic frames live in a temp dir and are removed immediately.
- Every purpose runs through the strict power-cycle wrapper: off -> on -> init -> purpose -> finally off.
- No implicit simulation: ``live`` never fabricates a blackbody.  A missing thermal condition is
  rejected by ``purpose_preflight`` before any power/instrument write; the in-process simulator
  is reachable only through the explicit ``hil`` target and is reported as HIL (never live).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import inspect
import json
import math
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from bench import Bench, DETECTOR_STEPS, PowerReading, commands, read_profile
from config_loader import load_analysis_config, load_station, validate_calc_integration_sync
from powers import check_power_off_reading
from sdk_binding import (canonical_sha256, default_sdk_dir, station_config_fingerprint,
                        statistics_mode, traceability_metadata)
from station_core import PurposeCancelledError, Station

# --------------------------------------------------------------------------- archive owner
# The immutable-attempt archive, the atomic ``latest`` pointer and the manual-review sidecar live
# in ``purposes.artifacts`` (single owner).  These names are re-exported here because the purpose
# engine and the GUI/tests historically import them from ``purposes.common``; the dependency
# direction stays ``common -> artifacts`` (artifacts never imports common).
from purposes.artifacts import (  # noqa: E402  (re-exported owner symbols)
    MANUAL_REVIEW_HISTORY_LIMIT,
    REVIEW_DECISIONS,
    _atomic_write_text,
    _discard_tmp,
    _json_default,
    _write_json_atomic,
    latest_manifest,
    latest_summary_path,
    load_manual_review,
    record_manual_review,
    render_report,
    render_summary_report,
    resolve_latest,
    save_npz_atomic,
    utc_now,
    write_artifacts,
)

# --------------------------------------------------------------------------- provider layer
# The synthetic FPA model, the capture-result DTO and the sim/live providers live in
# ``purposes.providers`` (single owner); re-exported here for the purpose engine and tests.
from purposes.providers import (  # noqa: E402  (re-exported provider layer)
    CAPTURE_SAMPLE_STD,
    CaptureResult,
    LiveProvider,
    SIM_BLACKBODY_DEVICE_ID,
    SIM_DMM_DIODE_V,
    SIM_FLICKER_DN,
    SIM_FLICKER_PIXELS,
    SIM_K_DN_PER_US,
    SIM_KNEE_DN,
    SIM_SIZE,
    SIM_TEMPORAL_NOISE_DN,
    SDK_RELEASE_BIN,
    SimBlackbodyServer,
    SimProvider,
    _result_from_maps,
    _timing_settings,
    sim_blackbody_device,
    sim_response_dn,
    start_sim_blackbody,
    stop_sim_blackbody,
    synthesize_frames,
)

# --------------------------------------------------------------------------- execution lifecycle
# Controlled power on/off, cancellation and explicit restart points live in
# ``purposes.execution``; re-exported here for the purpose modules, GUI/CLI and tests.
from purposes.execution import (  # noqa: E402  (re-exported execution layer)
    COOLER_OFF_RETRIES,
    COOLER_OFF_WAIT_S,
    COOLER_ON_WAIT_S,
    DETECTOR_OFF_RETRIES,
    POWER_OFF_I_COOLER_A,
    POWER_OFF_I_DETECTOR_A,
    POWER_ON_I_COOLER_A,
    POWER_ON_I_DETECTOR_A,
    POWER_ON_RETRIES,
    RESTART_HISTORY_LIMIT,
    RestartPoint,
    _as_restart_point,
    _record,
    _residual_current,
    _safe_off,
    _safe_on,
    _verify_reuse_power,
    _wait_or_cancel,
    _wait_step,
    apply_restart_point,
    check_cancelled,
    evaluate_power_off,
    evaluate_power_on,
    run_with_power_cycle,
    safe_power_on,
)

STATION_DIR = Path(__file__).resolve().parents[1]
USE_ROOT = STATION_DIR.parents[1]
DEFAULT_STATION = USE_ROOT / "station.json"
DEFAULT_SIM_BENCH = USE_ROOT / "config" / "bench.example.jsonc"
DEFAULT_ANALYSIS = USE_ROOT / "config" / "analysis" / "gjb_tc002a.jsonc"
# SDK libraries when the station/purpose config does not pin ``sdk_dir``.  Resolution order is the
# official resolver's: IR_SDK_LIB_DIR -> IR_SDK_BIN_DIR -> IRSDK_DIR -> IR_SDK_ROOT -> package
# layout, with the sibling dev checkout only as the last resort.

DETECTOR_STEPS = tuple(DETECTOR_STEPS)  # canonical order, re-exported from bench

# σ convention used for every station capture (0 = population N, 1 = sample N-1).
#: Mode label bound into every cache (must match ``sdk_binding.statistics_mode``).
CAPTURE_STATISTICS_MODE = statistics_mode(CAPTURE_SAMPLE_STD)

# Operator manual-review verdicts accepted by :func:`record_manual_review`.
REVIEW_DECISIONS = ("pass", "fail", "inconclusive")
MANUAL_REVIEW_HISTORY_LIMIT = 50


BLACKBODY_MIN_POINTS = 30
BLACKBODY_TAIL_POINTS = 15
BLACKBODY_RT_TOL_C = 0.002
BLACKBODY_REL_TOL = 0.0004
BLACKBODY_FAST_POINTS = 6
BLACKBODY_FAST_TAIL = 4
BLACKBODY_DRIVER_MAX_C = {"pcn7-lt": 100.0, "dcn1000": 100.0}

DMM_TAIL_POINTS = 10
DMM_TOL_K = 0.01
DMM_TOL_V = 0.003
DMM_FAST_POINTS = 6
DMM_FAST_TAIL = 4
DIODE_MV_PER_K = 2.0

_CANCEL_SCOPE = threading.local()
_STATION_SCOPE = threading.local()

def current_cancel_event():
    """Ambient cancellation event published by :func:`cancel_scope` (``None`` outside a suite)."""
    return getattr(_CANCEL_SCOPE, "event", None)

@contextmanager
def cancel_scope(cancel_event):
    """Publish ``cancel_event`` for nested ``run_purpose`` calls (used by the suite runner)."""
    previous = getattr(_CANCEL_SCOPE, "event", None)
    _CANCEL_SCOPE.event = cancel_event
    try:
        yield cancel_event
    finally:
        _CANCEL_SCOPE.event = previous

def current_station():
    """Ambient ``Station`` published by :func:`station_scope` (``None`` outside a scope)."""
    return getattr(_STATION_SCOPE, "station", None)

@contextmanager
def station_scope(station):
    """Publish ``station`` so nested ``build_context`` calls reuse it instead of opening a new one."""
    previous = getattr(_STATION_SCOPE, "station", None)
    _STATION_SCOPE.station = station
    try:
        yield station
    finally:
        _STATION_SCOPE.station = previous


# --------------------------------------------------------------------------- criteria

def evaluate_blackbody_stability(samples, setpoint_c, *, fast=False, min_points=None,
                                 tail_points=None, rt_tol_c=None, rel_tol=None):
    """Blackbody criterion from the flow sheet: tail range below 0.002 °C (<=35) or 0.0004*Tset (>35)."""
    min_points = int(min_points if min_points is not None else (BLACKBODY_FAST_POINTS if fast else BLACKBODY_MIN_POINTS))
    tail_points = int(tail_points if tail_points is not None else (BLACKBODY_FAST_TAIL if fast else BLACKBODY_TAIL_POINTS))
    rt_tol_c = BLACKBODY_RT_TOL_C if rt_tol_c is None else float(rt_tol_c)
    rel_tol = BLACKBODY_REL_TOL if rel_tol is None else float(rel_tol)
    values = [float(v) for v in samples if v is not None and math.isfinite(float(v))]
    tolerance = rt_tol_c if float(setpoint_c) <= 35.0 else rel_tol * float(setpoint_c)
    result = {
        "criterion": "blackbody_stability",
        "setpoint_c": float(setpoint_c),
        "sample_count": len(values),
        "required_points": min_points,
        "tail_points": tail_points,
        "tolerance_c": tolerance,
        "tolerance_rule": "abs(0.002)" if float(setpoint_c) <= 35.0 else "0.0004*Tset",
        "fast_mode": bool(fast),
        "tail_range_c": None,
        "mean_c": None,
        "passed": False,
    }
    if len(values) < max(min_points, tail_points):
        return result
    tail = values[-tail_points:]
    tail_range = max(tail) - min(tail)
    result["tail_range_c"] = tail_range
    result["mean_c"] = sum(values) / len(values)
    result["passed"] = tail_range < tolerance
    return result

def evaluate_dmm_stability(samples, *, profile="FPA", fast=False, tail_points=None,
                           tol_k=None, tol_v=None, diode_mv_per_k=None):
    """DMM diode stability: FPA 0.01 K (converted via mV/K) or component 0.003 V."""
    profile = str(profile).lower()
    tail_points = int(tail_points if tail_points is not None else (DMM_FAST_TAIL if fast else DMM_TAIL_POINTS))
    diode_mv_per_k = DIODE_MV_PER_K if diode_mv_per_k is None else float(diode_mv_per_k)
    values = [float(v) for v in samples if v is not None and math.isfinite(float(v))]
    if profile == "component":
        tolerance = DMM_TOL_V if tol_v is None else float(tol_v)
        unit = "V"
    else:
        tolerance = (DMM_TOL_K if tol_k is None else float(tol_k)) * diode_mv_per_k / 1000.0
        unit = "V"
    result = {
        "criterion": "dmm_diode_stability",
        "profile": profile,
        "sample_count": len(values),
        "tail_points": tail_points,
        "tolerance": tolerance,
        "unit": unit,
        "diode_mv_per_k": diode_mv_per_k,
        "fast_mode": bool(fast),
        "tail_range": None,
        "mean": None,
        "passed": False,
    }
    if len(values) < tail_points:
        return result
    tail = values[-tail_points:]
    tail_range = max(tail) - min(tail)
    result["tail_range"] = tail_range
    result["mean"] = sum(values) / len(values)
    result["passed"] = tail_range < tolerance
    return result


# --------------------------------------------------------------------------- blackbody preflight

#: Engineering-only opt-in (ADR-03): a non-empty value is the RFPN/TN metric plugin file.
#: The default/legacy P08 path stays byte-for-byte unchanged when this is unset or empty.
RFPN_TN_PLUGIN_ENV = "IR_APP_RFPN_TN_PLUGIN"

def rfpn_tn_plugin_path():
    """Return the engineering RFPN/TN plugin path, or ``None`` when the opt-in is disabled."""
    value = os.environ.get(RFPN_TN_PLUGIN_ENV)
    if value is None:
        return None
    text = value.strip()
    return text or None

#: Sources that are never acceptable as a formal live thermal condition.
NON_LIVE_BLACKBODY_SOURCES = ("simulated", "replay")

def blackbody_missing_message(target):
    """Operator-facing explanation of the missing-thermal-condition rejection."""
    return ("当前测试目的需要黑体测量条件，但工位没有可用的真实/人工黑体。"
            "请接入真实/人工黑体（roles.blackbody，source=real 或 manual）；"
            "仿真/回放黑体不得用于正式实机测量，请改用显式 HIL 目标 "
            f"（--target hil，结果记为 HIL 且不计作实机测量）。目标 {target!r} 不会自动降级为仿真")

def purpose_blackbody_dependency(purpose_id):
    """Declared blackbody dependency of a purpose (see ``purposes.BLACKBODY_DEPENDENCY``)."""
    from purposes import blackbody_dependency
    return blackbody_dependency(purpose_id)

def blackbody_source(config):
    """Configured blackbody provenance: ``real`` / ``manual`` / ``simulated`` / ``replay`` / ``none``.

    A ``blackbody`` role pointing at a device that is absent from ``devices`` resolves to ``none``
    (dangling reference) so a broken config can never pass the live preflight.
    """
    roles = (config or {}).get("roles") or {}
    role = roles.get("blackbody")
    if not role:
        return "none"
    device_id = role.get("device")
    if device_id is None:
        return "manual"
    device_cfg = ((config or {}).get("devices") or {}).get(device_id)
    if not isinstance(device_cfg, dict) or not device_cfg:
        return "none"
    return str(device_cfg.get("source") or "real")

def _analysis_preflight(ctx, purpose_id):
    """Delegate the offline-evidence check to the purpose's own ``preflight`` hook.

    The hook must run the *same* validator the purpose will use in ``run`` (the loader memo in
    :func:`load_operating_point` guarantees one validated result is shared), so a formal analysis
    run never power-cycles first and never silently re-captures on a broken archive.
    """
    from purposes import purpose_module
    try:
        module = purpose_module(purpose_id)
    except KeyError:
        return {"ok": False, "reason": f"未知目的 {purpose_id!r}"}
    hook = getattr(module, "preflight", None)
    if not callable(hook):
        return {"ok": False, "reason": f"{purpose_id} 未声明离线证据预检"}
    return dict(hook(ctx) or {})

class BlackbodyPreflightError(RuntimeError):
    """The run cannot establish its hardware/thermal/analysis condition; refuse before any write."""

class DutIdentityError(BlackbodyPreflightError):
    """A live/HIL capture has no identity for *this* part (only a stale persisted label)."""

def purpose_preflight(ctx, purpose_id):
    """Classify the run *before* any power-on, serial or capture write.

    Rules (evaluated in this order):

    * ``sim-fpa``: virtual bench (``raw_source`` is its normal capture path) — no checks.
    * ``maintenance`` (shutdown): **always** allowed — a safe, ordered power-off must never be
      blocked by a missing/simulated/replay blackbody or by a replay-only bench config.
    * ``analysis``: a **validated** archive means a pure recompute (no power cycle, no capture).
    * replay bench (``raw_source``): a capture would come from a file, so a formal ``live``/``hil``
      measurement is refused here instead of power-cycling and failing later.
    * ``hil``: explicit HIL target (in-process simulated blackbody, never counted as live).
    * ``live``: only ``source=real`` or operator-attested ``manual`` blackbody passes.

    Returns the offline-analysis verdict (``None`` when the run needs the bench lifecycle).
    """
    # Every preflight call re-derives the verdict: a reused Context (suite, retest, maintenance after
    # an offline run) must never keep a stale ``offline_analysis`` flag, which would skip the ordered
    # power-off or the power cycle of a *different* purpose.
    ctx.offline_analysis = False
    ctx.offline_analysis_status = None
    # Any purpose preflight invalidates a previous P08 engineering one-shot snapshot.  This is a
    # credential, not a lifecycle flag: a later direct execute must revalidate unless *this* call
    # left a usable snapshot for the same purpose.
    ctx.__dict__.pop("_p08_engineering_cache", None)
    target = ctx.options.target
    if purpose_id == "p08" and rfpn_tn_plugin_path():
        # ADR-03 engineering opt-in: P08 is a pure offline recompute.  Classify it **before** the
        # sim-fpa early return (which assumes a virtual bench capture) and before the normal
        # ``--allow-live-recapture`` authorisation: the validated archive is the only admissible
        # input, so an invalid/missing one is refused with zero power/serial/capture writes.
        if target not in TARGETS:
            raise BlackbodyPreflightError(f"{purpose_id}: 未知目标 {target!r}")
        # Every entry (run/retest/direct execute) starts a fresh evidence resolution.  The run body
        # then reuses this same validated source/arrays instead of reading the P07 NPZ again.
        ctx.__dict__.pop("_p08_engineering_cache", None)
        # Loader memo is context-scoped; invalidate it only for this engineering evidence so a
        # later same-Context execution cannot reuse old arrays.  Other purposes keep their memo.
        ctx.__dict__.pop("_operating_point_memo", None)
        verdict = _analysis_preflight(ctx, purpose_id)
        if verdict.get("ok"):
            ctx.offline_analysis = True
            ctx.offline_analysis_status = verdict
            return verdict
        reason = verdict.get("reason") or "证据归档校验未通过"
        raise BlackbodyPreflightError(
            f"{purpose_id}: 工程 RFPN/TN 离线复算要求已校验的工作点归档（{reason}）；"
            "已拒绝现场补采（不上下电、不采集）")
    if target == "sim-fpa":
        return None
    if target not in TARGETS:
        raise BlackbodyPreflightError(f"{purpose_id}: 未知目标 {target!r}")
    dependency = purpose_blackbody_dependency(purpose_id)
    if dependency == "maintenance":
        # Checked FIRST: shutdown must stay possible (and ordered) under any bench misconfiguration.
        return None

    def _require_capture_identity(*, offline: bool):
        """A hardware capture needs an identity for *this* part; state-only is not enough."""
        if offline or ctx.dut_identity_is_authoritative():
            return
        if ctx.dut_id is None:
            reason = "本次运行未登记被测样件（--dut-id / config.dut_id / 探测器 serial）"
        else:
            reason = (f"被测样件身份 {ctx.dut_id!r} 仅来自持久 state（可能是上一只样件），"
                      "不能用于现场采集或可复用缓存")
        raise DutIdentityError(
            f"{purpose_id}: {reason}。请在本次运行显式登记样件后重试")
    source = ctx.blackbody_source_label()
    if dependency == "analysis":
        # A validated archive is a pure recompute: no power cycle, no capture, no blackbody access.
        verdict = _analysis_preflight(ctx, purpose_id)
        if verdict.get("ok"):
            ctx.offline_analysis = True
            ctx.offline_analysis_status = verdict
            return verdict
        if target == "live" and source in NON_LIVE_BLACKBODY_SOURCES:
            raise BlackbodyPreflightError(
                f"{purpose_id}: 工位黑体来源为 {source!r}，不得用于正式实机测量。"
                "请改用显式 HIL 目标（--target hil）或接入真实/人工黑体")
        # Offline-first: an analysis purpose never captures on-site unless the test strategy
        # explicitly authorises it (--allow-live-recapture).  A real/manual blackbody alone is not
        # authorisation.
        if not ctx.options.allow_live_recapture:
            reason = verdict.get("reason") or "证据归档校验未通过"
            raise BlackbodyPreflightError(
                f"{purpose_id}: 分析目的默认只做离线复算，但归档不可用（{reason}）。"
                "已拒绝现场补采（不上下电、不采集）；如确需现场重采，请显式使用 "
                "--allow-live-recapture 由测试策略授权")
        if ctx.fast:
            raise BlackbodyPreflightError(
                f"{purpose_id}: --fast 只用于诊断，不能作为正式现场复算/重采，请以正式参数重跑")
        # Explicitly authorised on-site re-capture: that is a hardware measurement, so the DUT
        # identity must be authoritative (state-only would tag the new part with the old label).
        _require_capture_identity(offline=False)
    if ctx.config.get("raw_source"):
        raise BlackbodyPreflightError(
            f"{purpose_id}: 工位配置了 raw_source（RAW 回放只提供离线采集/复算），"
            f"不能作为 {target!r} 目标的实机测量/HIL 采集；请改用真实采集工位")
    _require_capture_identity(offline=False)
    if target == "hil":
        return None
    if source in NON_LIVE_BLACKBODY_SOURCES:
        raise BlackbodyPreflightError(
            f"{purpose_id}: 工位黑体来源为 {source!r}，不得用于正式实机测量。"
            "请改用显式 HIL 目标（--target hil）或接入真实/人工黑体")
    if source in ("real", "manual"):
        return None
    raise BlackbodyPreflightError(f"{purpose_id}: {blackbody_missing_message(target)}")

def require_offline_evidence(ctx, purpose_id, reason=None):
    """Refuse an on-site capture that a preflight already classified as a pure offline recompute.

    ``purpose_preflight`` sets ``ctx.offline_analysis`` only after the archive validated; if the
    file disappears or changes before ``run`` reads it again, the purpose must fail loudly instead
    of quietly capturing on the bench (the memory cache keeps the preflight payload, so this only
    fires when the archive was never accepted in this context).
    """
    if not getattr(ctx, "offline_analysis", False):
        return
    detail = f"（{reason}）" if reason else ""
    raise RuntimeError(
        f"{purpose_id}: 本次运行已被判定为离线复算，但归档证据不可用{detail}；"
        "拒绝现场补采（不上下电、不采集）。请修复归档，或经测试策略显式授权 "
        "--allow-live-recapture 后重跑")

def measurement_class(ctx, purpose_id):
    """Provenance class recorded in every summary: live/hil/simulation/analysis/maintenance."""
    target = ctx.options.target
    if target == "sim-fpa":
        return "simulation"
    if target == "hil":
        return "hil"
    if getattr(ctx, "offline_analysis", False):
        return "analysis"
    dependency = purpose_blackbody_dependency(purpose_id)
    if dependency == "maintenance":
        return "maintenance"
    return "live"

# --------------------------------------------------------------------------- state file

_STATE_COMMIT_LOCKS = {}
_STATE_COMMIT_LOCKS_GUARD = threading.Lock()


def _state_commit_lock(path):
    """Process-level commit lock per state path (cross-process stays single-writer by contract)."""
    key = str(Path(path).resolve())
    with _STATE_COMMIT_LOCKS_GUARD:
        lock = _STATE_COMMIT_LOCKS.get(key)
        if lock is None:
            lock = _STATE_COMMIT_LOCKS[key] = threading.RLock()
        return lock


#: Archive references are **evidence**, not parameters: a new part may not inherit the parameters but
#: may still read the previous attempts (state-only/compat), so they are not masked/dropped.
#: Fields whose *values* were measured on one specific DUT.  They must never be inherited by a
#: different part: writers are P03/P04/P05/P06/P07/P08 (below), readers are P07 (Gpol0/Tint0),
#: P08/P10/P11 (op_npz / frames / kb_npz + conditions) and the GUI cache views.
#: Configurable station/profile inputs (``blackbody_c``, ``Gpol0`` defaults from profile,
#: ``detector_profile_hash``, geometry, epochs) are deliberately NOT in this set.
DUT_MEASURED_KEYS = frozenset({
    # working point / timing parameters measured by P04/P06/P03
    "Gpol0", "Gpol1", "Gpol3", "Tint0", "Tint1", "Tint3", "Tint_gpol",
    # P05 knee / half well
    "half_well_dn", "tint_scan_knees",
    # P07 published operating point + payload references
    "Tint_op", "Gpol_op", "Hz_op", "V1_mean_dn", "V2_mean_dn", "Vm_mean_dn",
    "op_npz", "op_measurement_id", "v1_frames_npz",
    # P08 NUC payload
    "kb_npz", "kb_k_mean",
    # P03 high-temperature result
    "high_temp_c",
})

#: The inheritance-blocking subset: measured parameters and the working-point scalars.  Archive
#: references (``op_npz``/``v1_frames_npz``/``op_measurement_id``/``kb_npz``) stay readable.
DUT_INHERITED_PARAM_KEYS = frozenset(DUT_MEASURED_KEYS - {
    "op_npz", "v1_frames_npz", "op_measurement_id", "kb_npz",
})


class StateFile:
    """Cross-purpose parameter relay (Gpol0/1/3, Tint0/1/3, half_well_dn, npz paths).

    An *existing* state file is authoritative input: corrupt JSON, a non-object top level or an
    unreadable file is a hard failure.  Silently ignoring it would let a run continue with lost
    calibration parameters (Gpol0/Tint0/half_well_dn), i.e. with silently wrong measurements.
    A *missing* file is the normal first-run case and simply starts from ``initial``.
    """

    def __init__(self, path=None, initial=None):
        self.path = Path(path) if path else None
        self.values = dict(initial or {})
        self._masked = set()
        if self.path is not None:
            try:
                # Only a *missing* file is the normal first-run case.  Any other failure (EACCES,
                # EISDIR, decoding, JSON) must fail loudly instead of silently dropping the
                # calibration parameters the run depends on.
                text = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = None
            if text is not None:
                try:
                    loaded = json.loads(text)
                except ValueError as exc:  # json.JSONDecodeError / UnicodeDecodeError
                    raise ValueError(
                        f"StateFile 损坏或格式无效 ({self.path}): {exc}") from exc
                if not isinstance(loaded, dict):
                    raise ValueError(
                        f"StateFile 损坏或格式无效 ({self.path}): "
                        f"顶层必须为 JSON 对象，实际为 {type(loaded).__name__}")
                self.values.update(loaded)

    def get(self, key, default=None):
        if key in self._masked:
            return default
        return self.values.get(key, default)

    def mask(self, keys):
        """Hide fields from **this run's reads** (e.g. another DUT's measured parameters)."""
        self._masked.update(str(key) for key in keys)

    def unmask(self, keys=()):
        self._masked.clear()
        self._masked.update(str(key) for key in keys)

    def set(self, key, value):
        self.values[key] = value

    def update(self, mapping):
        self.values.update(mapping)

    def save(self):
        if self.path is None:
            return None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self.path,
            json.dumps(self.values, indent=2, ensure_ascii=False, default=_json_default))
        return self.path

    def commit(self, patch, *, purpose_id, record, drop=()):
        """Publish one measurement atomically into this state record (F04 single commit fact).

        The **whole** sequence -- re-read, revision verification, record construction, atomic
        replacement and the in-memory update -- happens inside one per-path critical section.  A
        check that released the lock before the replace would let two writers both "win" (verified
        race in review), so there is deliberately no second acquisition here.

        ``actual != expected`` covers both a stale Context and an unexpectedly deleted/missing file
        (``actual`` is 0 then, and a non-zero expectation must fail).  A raise means nothing was
        published; cross-process writers stay outside this guarantee (documented single-writer scope).
        """
        if self.path is None:
            return None
        with _state_commit_lock(self.path):
            on_disk = {}
            text = None
            try:
                text = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = None
            except OSError:
                raise
            if text is not None:
                loaded = json.loads(text)
                if not isinstance(loaded, dict):
                    raise ValueError(f"StateFile 提交时发现非法顶层: {self.path}")
                on_disk = loaded
            expected = int(self.values.get("state_revision") or 0)
            actual = int(on_disk.get("state_revision") or 0)
            if actual != expected:
                raise ValueError(
                    f"StateFile 提交冲突: 磁盘 revision={actual} 与本次上下文 revision={expected} "
                    f"不一致（{self.path}）；拒绝覆盖，请重新加载状态")
            merged = dict(self.values)
            merged.update(on_disk)
            # Explicit removal: a deleted field must not come back through ``update(on_disk)``.
            for key in drop or ():
                merged.pop(str(key), None)
            merged.update(patch or {})
            published = dict(on_disk.get("published") or self.values.get("published") or {})
            published[str(purpose_id)] = dict(record or {})
            merged["published"] = published
            merged["state_schema"] = max(int(self.values.get("state_schema")
                                             or on_disk.get("state_schema") or 1), 2)
            merged["state_revision"] = actual + 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                self.path,
                json.dumps(merged, indent=2, ensure_ascii=False, default=_json_default))
            self.values = merged
            return self.path

    def snapshot(self):
        return dict(self.values)

# --------------------------------------------------------------------------- context

@dataclass
class PurposeOptions:
    target: str = "sim-fpa"
    profile: str = "FPA"
    out_dir: Path = Path("runs/purposes")
    state_file: Path | None = None
    use_hub: bool = False
    control_port: int = 29101
    fast: bool = False
    skip: bool = False
    power_wait_s: float = COOLER_ON_WAIT_S
    frames: int = 0
    discard: int | None = None
    station: Path = DEFAULT_STATION
    sim_bench: Path = DEFAULT_SIM_BENCH
    analysis_config: Path = DEFAULT_ANALYSIS
    sdk_dir: Path | None = None
    #: Explicit authorisation for an analysis purpose to re-capture on-site when its archive is
    #: missing/invalid.  Default ``False``: a formal offline/analysis entry never touches hardware.
    allow_live_recapture: bool = False
    #: DUT identity registered for **this run** (CLI/GUI/suite).  Takes precedence over a stale
    #: persisted ``state.dut_id``; a bench-level ``config.dut_id``/detector ``serial`` is next.
    dut_id: str | None = None

#: Execution targets.  ``live`` = real bench + real/manual blackbody only; ``hil`` = real bench +
#: in-process simulated blackbody (whole run recorded as HIL); ``sim-fpa`` = fully virtual bench.
TARGETS = ("live", "hil", "sim-fpa")

class PurposeContext:
    def __init__(self, options, station, provider, state, log=None, cancel_event=None,
                 owns_station=True):
        self.options = options
        self.station = station
        self.provider = provider
        self.state = state
        self._log_fn = log
        self.cancel_event = cancel_event
        # ``False`` when the Station was injected (GUI authoritative session): never close it.
        self.owns_station = bool(owns_station)
        self.audit = []
        # Populated by run_with_power_cycle when a shutdown (power-off) step fails.
        self.cleanup_error = None
        # Last explicitly declared timing overrides, replayed by capture() so ``empty_us`` survives.
        self._timing_overrides = None
        self.profile_data = read_profile(self.config.get("profile"))
        #: Profile identity used as health evidence (same run/profile only).
        self.profile_hash = canonical_sha256(self.profile_data) if self.profile_data else None
        self.steps = list(self.config.get("steps") or DETECTOR_STEPS)
        self.settings = dict(self.config.get("settings") or {})
        self.sdk_dir = Path(self.config.get("sdk_dir") or (options.sdk_dir or SDK_RELEASE_BIN))
        self.blackbody_c = float(state.get("blackbody_c", 20.0))
        # Context-scoped simulated blackbody.  Activated **only** by the explicit ``hil`` target, so
        # a ``live`` run can never silently measure a simulated temperature condition.
        self._bb_fallback = None
        self.simulated_blackbody_enabled = False
        # Set by ``purpose_preflight`` when an analysis purpose runs purely from a validated archive
        # (no power cycle, no capture).
        self.offline_analysis = False
        self.offline_analysis_status = None
        # Station execution-ownership token for the current run (set by ``execute_purpose``).
        self.execution_token = None
        self._bb_requested_c = None
        self._bb_effective_c = None
        self._bb_clamped = False
        self._bb_driver_max_c = None
        # APP-D2: resolve the DUT identity once per run (explicit registration wins over stale state).
        self.dut_state_conflict = None
        # Staged DUT identity change (published only by a legal commit).
        self.dut_state_pending = None
        self.dut_id, self.dut_id_source = self._resolve_dut_identity()
        # DUT change isolation: if the persisted state belongs to another part, its *measured*
        # parameters must not be visible to this run (preflight and hardware read the same view).
        self.dut_stale_measured = False
        self.dut_drop_on_commit = ()
        state_dut = self.state.get("dut_id") if hasattr(self.state, "get") else None
        # A missing ``state.dut_id`` (owner-less legacy state) is *not* evidence that the values
        # belong to this part, so an authoritative registration also invalidates them.
        if (self.dut_id is not None
                and (state_dut is None or str(state_dut) != str(self.dut_id))
                and getattr(self, "dut_id_source", None) in ("explicit", "config", "serial")):
            self.dut_stale_measured = True
            self.dut_drop_on_commit = tuple(sorted(DUT_INHERITED_PARAM_KEYS))
            self.state.mask(DUT_INHERITED_PARAM_KEYS)
            self.log(f"[dut] 本次样件 {self.dut_id}（{self.dut_id_source}）与 state.dut_id={state_dut} "
                     "不一致：本次运行隐藏上一只样件的实测工作参数（不继承），提交时一并清除")

    # ---- logging / config helpers
    def log(self, message):
        if self._log_fn is not None:
            self._log_fn(str(message))
        else:
            print(message, flush=True)

    @property
    def config(self):
        return self.station.config

    @property
    def fast(self):
        return bool(self.options.fast)

    # ---- cancellation
    def resolve_cancel_event(self, cancel_event=None):
        return self.cancel_event if cancel_event is None else cancel_event

    def check_cancel(self, cancel_event=None):
        check_cancelled(self.resolve_cancel_event(cancel_event))

    # Canonical spelling used by the purpose engine / power-cycle wrapper.
    check_cancelled = check_cancel

    def wait_interval(self, seconds, *, cancel_event=None):
        """Cancellable wait (the only sleep allowed in the purpose engine)."""
        _wait_or_cancel(self.resolve_cancel_event(cancel_event), seconds)

    def role(self, name):
        return (self.config.get("roles") or {}).get(name) or {}

    def device(self, name):
        return (self.config.get("devices") or {}).get(name) or {}

    def detector_device(self):
        role = self.role("detector")
        dev_id = role.get("device")
        if dev_id is None:
            raise RuntimeError("工位配置缺少 detector 设备")
        return dev_id, self.device(dev_id)

    def default_frames(self, default=8):
        if self.options.frames:
            return int(self.options.frames)
        if self.fast:
            return min(int(default), int(self.settings.get("frames") or default) if self.settings else default)
        return int(self.settings.get("frames") or default)

    def default_discard(self, default=12):
        return int(default if self.options.discard is None else self.options.discard)

    # ---- power / detector lifecycle primitives
    def execution_owner(self):
        """Read-only execution-ownership snapshot forwarded from the Station."""
        return self.station.execution_state()

    def mark_teardown(self):
        """Mark the run as finalizing: late cancel requests must not disturb the safe power-off."""
        token = self.execution_token
        if token is None:
            return False
        return bool(self.station.enter_teardown(token))

    def commit_measurement(self):
        """Atomically commit this run's success (no-op without a station reservation)."""
        token = self.execution_token
        if token is None:
            return False
        if not self.station.commit_measurement(token):
            raise RuntimeError("执行所有权已丢失，拒绝归档成功结果")
        return True

    def _resolve_dut_identity(self):
        """Resolve the DUT identity for this run and keep the persisted state coherent.

        Precedence (stale persisted state must never silently win):
        explicit this-run registration (``--dut-id``) -> bench ``config.dut_id`` -> detector
        device ``serial`` -> persisted ``state.dut_id`` (the only source an offline analysis has)
        -> ``"sim-fpa"`` for the virtual target.  When the persisted value contradicts a more
        authoritative one it is replaced (logged, and recorded in the summary), so a later cache
        write cannot bind to the previous sample.
        """
        def _clean(value):
            return value.strip() if isinstance(value, str) and value.strip() else None

        state_id = _clean(self.state.get("dut_id"))
        candidates = (
            ("explicit", _clean(self.options.dut_id)),
            ("config", _clean(self.config.get("dut_id"))),
            ("serial", _clean(self.device(self.role("detector").get("device") or "").get("serial"))),
        )
        for source, value in candidates:
            if value is None:
                continue
            if state_id is not None and state_id != value:
                self.log(f"[dut] 本次身份 {value}（{source}）覆盖旧 state.dut_id={state_id}；"
                         "旧缓存将因身份不符被拒绝")
                # Stash the identity change: it is published only by a legal commit, so a refused run
                # (preflight/DUT gate) writes nothing to the shared state.
                self.dut_state_pending = {"dut_id": value}
                self.dut_state_conflict = {"previous": state_id, "adopted": value, "source": source}
            return value, source
        if self.options.target == "sim-fpa":
            # A virtual bench must not inherit a real bench's persisted sample identity.
            if state_id is not None:
                self.log(f"[dut] sim-fpa 目标忽略持久 state.dut_id={state_id}（虚拟身份为 sim-fpa）")
            return "sim-fpa", "simulation"
        if state_id is not None:
            # Persisted state alone selects *historical* evidence; it never authorises a live
            # capture or a reusable live cache (see ``dut_identity_is_authoritative``).
            return state_id, "state"
        return None, None

    #: Identity sources that prove *this run's* part (not a stale persisted label).
    AUTHORITATIVE_DUT_SOURCES = ("explicit", "config", "serial", "simulation")

    def dut_identity_is_authoritative(self):
        """True when the DUT identity comes from this run / the bench, not merely from state.

        Persisted ``state.dut_id`` may select historical offline evidence, but it must never
        authorise a live/HIL capture nor a reusable live cache (a same-model swap would otherwise
        be recorded under the previous sample's identity).
        """
        return self.dut_id is not None and self.dut_id_source in self.AUTHORITATIVE_DUT_SOURCES

    def dut_identity(self):
        """Authoritative DUT identity: ``(dut_id, dut_model)`` (see ``_resolve_dut_identity``)."""
        return self.dut_id, self.dut_model()

    def dut_model(self):
        """Model mark from the detector profile (``detector.id`` + optional ``revision``)."""
        detector = (self.profile_data or {}).get("detector") or {}
        model = detector.get("id")
        if not isinstance(model, str) or not model.strip():
            return None
        revision = detector.get("revision")
        if isinstance(revision, str) and revision.strip():
            return f"{model.strip()}/{revision.strip()}"
        return model.strip()

    def acquisition_source(self):
        """Provenance class of *this* run: ``live`` / ``hil`` / ``simulation`` / ``replay``."""
        if self.options.target == "sim-fpa":
            return "simulation"
        if self.options.target == "hil":
            return "hil"
        if self.config.get("raw_source"):
            return "replay"
        return "live"

    def expected_geometry(self):
        """Target ``[height, width]`` when the bench declares one, else ``None``.

        An *explicitly declared* but invalid geometry is a configuration error: it is raised
        instead of being silently treated as "no target" (which would skip the comparison).
        """
        geometry = self.config.get("geometry")
        if geometry is None:
            return None
        if not isinstance(geometry, (list, tuple)) or len(geometry) != 2:
            raise ValueError(f"工位 geometry 必须为 [height, width]，当前为 {geometry!r}")
        try:
            height, width = int(geometry[0]), int(geometry[1])
        except (TypeError, ValueError):
            raise ValueError(f"工位 geometry 必须为两个整数，当前为 {geometry!r}") from None
        if height <= 0 or width <= 0:
            raise ValueError(f"工位 geometry 必须为正整数，当前为 {geometry!r}")
        return [height, width]

    def ownership_epoch_snapshot(self):
        """Role ownership epochs at capture time, for traceability."""
        ownership = getattr(self.station, "ownership", None) or {}
        snapshot = {}
        for role, own in ownership.items():
            epoch = getattr(own, "ownership_epoch", None)
            if isinstance(epoch, int):
                snapshot[role] = epoch
        return snapshot or None

    def power(self, role):
        return self.station.supply(role).read()

    def output(self, role, enabled):
        return self.station.output(role, enabled).get(role)

    def close_detector(self):
        self.station.close_detector_connections()

    def initialize(self):
        self.check_cancelled()
        self._timing_overrides = None
        # The DUT identity is bound **inside** the one complete controlled initialisation; there is
        # deliberately no public "re-stamp" call, so evidence cannot be relabelled afterwards.
        self.provider.initialize(self, dut_id=getattr(self, "dut_id", None))

    def set_gpol(self, gpol_v):
        """Re-apply the detector GPOL bias (provider override or the single guarded Station path)."""
        self.check_cancelled()
        provider_set = getattr(self.provider, "set_gpol", None)
        if provider_set is not None:
            return provider_set(self, float(gpol_v))
        # Single guarded path: a station double must implement the same interface (no bench bypass).
        return self.station.set_gpol(float(gpol_v), cancel_event=self.cancel_event)

    def apply_timing(self, integration_us, frame_hz, settings=None):
        """Re-apply integration/frame timing exactly once.

        ``settings`` carries extra timing overrides (``empty_us`` / clock …).  The provider timing
        hook owns the detector write path and merges ``ctx.settings`` + overrides internally; only
        when no provider hook exists is the timing frame written through the SDK C ABI here.
        """
        self.check_cancelled()
        integration_us, frame_hz = int(integration_us), int(frame_hz)
        overrides = dict(settings or {})
        if overrides:
            self._timing_overrides = ((integration_us, frame_hz), dict(overrides))
        else:
            self._timing_overrides = None
        provider_apply = getattr(self.provider, "apply_timing", None)
        if provider_apply is not None:
            parameters = inspect.signature(provider_apply).parameters
            accepts_settings = "settings" in parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            if accepts_settings:
                return provider_apply(self, integration_us, frame_hz, settings=overrides)
            if overrides:
                # Never silently drop declared overrides on a legacy provider stub.
                raise TypeError("provider.apply_timing does not accept settings overrides")
            return provider_apply(self, integration_us, frame_hz)
        if self.role("detector").get("device") is None:
            return None
        merged = _timing_settings(self, integration_us, frame_hz, overrides)
        return self.station.apply_timing(merged, self.profile_data, log_fn=self.log,
                                         cancel_event=self.cancel_event)

    def timing_override_for(self, integration_us, frame_hz):
        """Declared timing overrides matching this capture (``None`` when none were declared)."""
        if self._timing_overrides is None:
            return None
        key, overrides = self._timing_overrides
        return dict(overrides) if key == (int(integration_us), int(frame_hz)) else None

    # ---- blackbody / dmm
    def has_blackbody_role(self):
        return bool((self.config.get("roles") or {}).get("blackbody"))

    def blackbody_source_label(self):
        """Where the thermal condition comes from: ``real`` / ``manual`` / ``simulated`` / ``replay``.

        ``simulated``/``replay`` are never a formal live condition: they come either from the
        explicit ``hil`` target or from a configured device that declares such a ``source``.
        """
        if self.simulated_blackbody_enabled:
            return "simulated"
        return blackbody_source(self.config)

    def blackbody_fallback(self):
        """Return ``(device_id, device_cfg)`` for the context-scoped simulated blackbody.

        Only reachable for the explicit ``hil`` target (:meth:`enable_hil_blackbody`): the fallback
        device is never injected into ``station.config``/``ownership`` of a reused Station, so a
        GUI session keeps its authoritative roles and ownership epochs untouched.
        """
        self._require_simulated_blackbody()
        if self._bb_fallback is None:
            self._bb_fallback = sim_blackbody_device()
        return self._bb_fallback

    def enable_hil_blackbody(self):
        """Bind the in-process simulated blackbody for the explicit ``hil`` target.

        Started eagerly so a broken simulator fails **before** any power change.  HIL always drives
        the simulator (a configured real blackbody is deliberately not commanded) so the HIL
        contract stays unambiguous; the whole run is archived as HIL.
        """
        if self.has_blackbody_role():
            self.log("[hil] 工位配置了 blackbody 角色；HIL 目标不使用真实黑体，改用进程内仿真黑体")
        self.simulated_blackbody_enabled = True
        self.blackbody_fallback()
        self.log("[hil] 真实探测器/FX3/电源 + 进程内仿真黑体；产物记为 HIL，不计作实机测量")
        return True

    def _require_simulated_blackbody(self):
        if self.simulated_blackbody_enabled:
            return
        raise RuntimeError(blackbody_missing_message(self.options.target))

    def _require_live_blackbody(self):
        """Live/measurement access: only ``real`` or operator-attested ``manual`` is acceptable."""
        source = self.blackbody_source_label()
        if source in NON_LIVE_BLACKBODY_SOURCES:
            raise RuntimeError(
                f"黑体来源 {source!r} 不能用于 {self.options.target!r} 目标的测量"
                "（请改用 `--target hil` 显式 HIL，或接入真实/人工黑体）")
        if source == "none":
            raise RuntimeError(blackbody_missing_message(self.options.target))

    def close_blackbody_fallback(self):
        """Evict the cached fallback device handle so a restarted simulator is really reopened.

        The fallback simulator binds a new TCP port on every start; keeping the previous ``bb_sim``
        handle would point at a dead port for the next purpose in the same reused ``Station``.
        """
        if self._bb_fallback is None:
            return False
        device_id = self._bb_fallback[0]
        self._bb_fallback = None
        sdk = getattr(self.station, "sdk", None)
        close_device = getattr(sdk, "close_device", None) if sdk is not None else None
        if not callable(close_device):
            return False
        return bool(close_device(device_id))

    def _fallback_blackbody(self, setpoint_c=None):
        """Read (``setpoint_c is None``) or set the context-scoped simulated blackbody."""
        device_id, device_cfg = self.blackbody_fallback()
        bench = self.station.bench()
        if setpoint_c is None:
            return bench.read_blackbody(device_id, device_cfg)
        return bench.set_blackbody(device_id, device_cfg, float(setpoint_c))

    def _resolve_blackbody_setpoint(self, target_c):
        requested = float(target_c)
        if isinstance(self.provider, SimProvider) and not self.provider.use_server:
            return requested, False, None
        bb_role = self.role("blackbody")
        bb_id = bb_role.get("device")
        bb_dev = self.device(bb_id) if bb_id else {}
        driver = bb_dev.get("driver")
        max_c = BLACKBODY_DRIVER_MAX_C.get(driver)
        if max_c is not None and requested > max_c:
            if (self.fast or self.simulated_blackbody_enabled
                    or self.options.target == "sim-fpa" or bb_dev.get("source") == "simulated"):
                self.log(f"[warn] 黑体驱动 {driver} 软件上限 {max_c:.1f} °C < 目标 {requested:.1f} °C，"
                         f"按上限 {max_c:.1f} °C 控温并记录 clamped=True")
                return float(max_c), True, float(max_c)
            raise ValueError(
                f"黑体目标 {requested:.1f} °C 超过 {driver} 软件上限 {max_c:.1f} °C；"
                "非 --fast 实测请改用高温黑体/人工控温或显式覆盖目标"
            )
        return requested, False, float(max_c) if max_c is not None else None

    def set_blackbody(self, target_c):
        target_c = float(target_c)
        effective_c, clamped, max_c = self._resolve_blackbody_setpoint(target_c)
        self._bb_requested_c = target_c
        self._bb_effective_c = effective_c
        self._bb_clamped = clamped
        self._bb_driver_max_c = max_c
        provider_set = getattr(self.provider, "set_blackbody", None)
        if provider_set is not None:
            reading = provider_set(self, effective_c)
        elif self.simulated_blackbody_enabled:
            # Explicit HIL target: always the in-process simulator, never a configured instrument.
            reading = self._fallback_blackbody(effective_c)
        else:
            self._require_live_blackbody()
            reading = self.station.set_blackbody(effective_c)
        if not isinstance(reading, dict):
            val = float(reading if reading is not None else effective_c)
            reading = {"actual_c": val, "setpoint_c": val, "stable": True}
        else:
            reading = dict(reading)
        reading["requested_c"] = target_c
        reading["effective_setpoint_c"] = float(effective_c)
        reading["clamped"] = bool(clamped)
        if max_c is not None:
            reading["driver_max_c"] = float(max_c)
        self.blackbody_c = float(reading.get("actual_c", effective_c))
        self.state.set("blackbody_c", self.blackbody_c)
        return reading

    def read_blackbody(self):
        provider_read = getattr(self.provider, "read_blackbody", None)
        if provider_read is not None:
            reading = provider_read(self)
        elif self.simulated_blackbody_enabled:
            reading = self._fallback_blackbody()
        else:
            self._require_live_blackbody()
            reading = self.station.read_blackbody()
        if isinstance(reading, dict) and reading.get("actual_c") is not None:
            self.blackbody_c = float(reading["actual_c"])
        return reading

    def read_dmm(self):
        provider_read = getattr(self.provider, "read_dmm", None)
        if provider_read is not None:
            return float(provider_read(self))
        dmm_role = self.role("dmm")
        if dmm_role.get("device") is None:
            raise RuntimeError("工位配置缺少 dmm 设备，无法读取 DMM")
        return float(self.station.read_dmm())

    def sample_blackbody(self, *, points, interval_s):
        out = []
        for index in range(int(points)):
            reading = self.read_blackbody()
            out.append(float(reading["actual_c"]))
            if index + 1 < int(points) and interval_s > 0:
                self.wait_interval(float(interval_s))
        return out

    def sample_dmm(self, *, points, interval_s):
        out = []
        for index in range(int(points)):
            out.append(self.read_dmm())
            if index + 1 < int(points) and interval_s > 0:
                self.wait_interval(float(interval_s))
        return out

    def wait_blackbody(self, setpoint_c, *, timeout_s=600.0, interval_s=None, criteria_kwargs=None,
                       cancel_event=None):
        cancel_event = self.resolve_cancel_event(cancel_event)
        fast = self.fast
        interval_s = 0.05 if interval_s is None else float(interval_s)
        requested_c = float(setpoint_c)
        clamped_match = (
            self._bb_clamped
            and self._bb_requested_c is not None
            and abs(requested_c - self._bb_requested_c) < 1e-6
        )
        effective = float(self._bb_effective_c) if clamped_match else requested_c
        points = int((criteria_kwargs or {}).get("min_points") or (BLACKBODY_FAST_POINTS if fast else BLACKBODY_MIN_POINTS))
        deadline = time.monotonic() + float(timeout_s)
        samples = []
        result = None
        check_cancelled(cancel_event)
        while True:
            samples.append(float(self.read_blackbody()["actual_c"]))
            # A cancel arriving during the read must not be reported as a stability verdict.
            check_cancelled(cancel_event)
            result = evaluate_blackbody_stability(samples, effective, fast=fast, **(criteria_kwargs or {}))
            if clamped_match:
                result["requested_c"] = requested_c
                result["effective_setpoint_c"] = effective
                result["clamped"] = True
                result["driver_max_c"] = self._bb_driver_max_c
            if result["passed"]:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError(f"黑体 {effective:.2f} °C 稳定超时: {json.dumps(result, ensure_ascii=False)}")
            if len(samples) > max(4000, points * 4):
                samples = samples[-max(points * 2, 64):]
            _wait_or_cancel(cancel_event, interval_s)

    def wait_dmm_stable(self, *, timeout_s, interval_s=None, criteria_kwargs=None,
                        alarm_on_timeout=False, cancel_event=None):
        cancel_event = self.resolve_cancel_event(cancel_event)
        fast = self.fast
        interval_s = 0.05 if interval_s is None else float(interval_s)
        points = int((criteria_kwargs or {}).get("tail_points") or (DMM_FAST_POINTS if fast else DMM_TAIL_POINTS))
        deadline = time.monotonic() + float(timeout_s)
        samples = []
        check_cancelled(cancel_event)
        while True:
            samples.append(self.read_dmm())
            # A cancel arriving during the read must not be reported as a stability verdict.
            check_cancelled(cancel_event)
            result = evaluate_dmm_stability(samples, profile=self.options.profile, fast=fast, **(criteria_kwargs or {}))
            if result["passed"]:
                return result
            if time.monotonic() >= deadline:
                if alarm_on_timeout:
                    result["alarm"] = True
                    result["alarm_reason"] = "dmm_stable_timeout_fast_mode"
                    self.log(f"[warn] DMM 温稳超时（--fast 容错继续）: {json.dumps(result, ensure_ascii=False)}")
                    return result
                raise TimeoutError(f"DMM 温稳超时: {json.dumps(result, ensure_ascii=False)}")
            if len(samples) > max(4000, points * 4):
                samples = samples[-max(points * 2, 64):]
            _wait_or_cancel(cancel_event, interval_s)

    # ---- capture
    def capture(self, *, integration_us, frame_hz, gpol_v, frames=None, discard=None, keep=False):
        self.check_cancelled()
        frames = int(frames if frames is not None else self.default_frames())
        discard = int(discard if discard is not None else self.default_discard())
        return self.provider.capture(self, integration_us=int(integration_us), frame_hz=int(frame_hz),
                                     gpol_v=float(gpol_v), frames=frames, discard=discard, keep=keep)

    # ---- artifact helpers
    def out_dir(self, purpose_id):
        return Path(self.options.out_dir) / purpose_id

    def write(self, purpose_id, title, summary, *, curves=None, notes=None, npz_payload=None,
              npz_payloads=None, publish=True):
        return write_artifacts(self.out_dir(purpose_id), purpose_id, summary, curves=curves,
                               notes=notes, npz_payload=npz_payload,
                               npz_payloads=npz_payloads, publish=publish)

# --------------------------------------------------------------------------- retest / restart
def retest_purpose(ctx, purpose_id, title, run_fn, restart_point, *, retest_of=None, notes=None,
                   skip_detector_on_initially=False, power_off_only=False,
                   healthy_reacquire=False):
    """Re-run a purpose from an explicit :class:`RestartPoint` and record the traceability (F06).

    The retest entry is **not** a second business entry: it runs the same ``purpose_preflight`` as a
    normal run *before* any state write or hardware action, so a live/replay or unregistered-DUT
    retest is refused exactly like the formal entry (no power cycle, no shared-state write).  The
    restart audit travels in the attempt trace; the reusable restart fields are published only by the
    one state commit of a formally successful run, merged with the purpose's own candidate patch.
    """
    rp = _as_restart_point(restart_point)
    if rp.purpose_id != purpose_id:
        raise ValueError(f"RestartPoint.purpose_id {rp.purpose_id!r} 与重测目的 {purpose_id!r} 不一致")
    retest_of = str(retest_of or purpose_id)
    # Same gate as a formal run: zero hardware / zero shared write on refusal.
    purpose_preflight(ctx, purpose_id)
    checkpoint = getattr(rp, "temperature_c", None)
    prior_record = {}
    if checkpoint is not None:
        if purpose_id != "p07":
            raise ValueError(f"单点检查点恢复只支持 p07，实际为 {purpose_id!r}")
        # The purpose module owns its own prior-evidence contract (no registry: the existing lazy
        # loader resolves it, exactly like ``purpose_preflight`` does for the module validator).
        from purposes import purpose_module
        module = purpose_module(purpose_id)
        validator = getattr(module, "validate_checkpoint", None)
        if not callable(validator):
            raise ValueError(f"{purpose_id} 不支持单点检查点恢复")
        prior_record = validator(ctx, rp)
    trace = {"restart_point": rp.to_dict(), "retest_of": retest_of, "restart_applied": []}
    _record(ctx.audit, "retest_start", rp.step_name,
            f"retest_of={retest_of}; purpose={purpose_id}; reason={rp.reason}", True)

    def body(_ctx=None):
        if checkpoint is not None:
            trace["restart_applied"] = []
            _record(ctx.audit, "restart_checkpoint", rp.step_name,
                    json.dumps({"temperature_c": checkpoint, "prior": prior_record.get("attempt_id")},
                               ensure_ascii=False), True)
            result = run_fn(ctx, checkpoint=checkpoint, prior=prior_record)
            return result if isinstance(result, dict) else {}
        elif getattr(ctx, "offline_analysis", False):
            # Pure recompute verdict: never replay blackbody / GPOL / timing or power-cycle.  The
            # audit keeps the declared restart point so the evidence stays explainable.
            _record(ctx.audit, "restart_skipped_offline", rp.step_name,
                    json.dumps({"restart_point": rp.to_dict()}, ensure_ascii=False,
                               default=_json_default), True)
        else:
            trace["restart_applied"] = apply_restart_point(ctx, rp)
            _record(ctx.audit, "restart_preconditions", rp.step_name,
                    json.dumps([item["action"] for item in trace["restart_applied"]]), True)
        result = run_fn(ctx)
        # The audit is published with the commit, so refresh the applied list after the body.
        retest_patch["last_restart"]["applied"] = [item["action"]
                                                   for item in trace["restart_applied"]]
        return result if isinstance(result, dict) else {}

    history = list(ctx.state.get("restart_history") or [])
    history.append({"purpose_id": purpose_id, "retest_of": retest_of, "restart_point": rp.to_dict(),
                    "requested_utc": utc_now()})
    retest_patch = {
        "restart_point": rp.to_dict(),
        "retest_of": retest_of,
        "restart_history": history[-RESTART_HISTORY_LIMIT:],
        "last_restart": {
            "purpose_id": purpose_id,
            "retest_of": retest_of,
            "restart_point": rp.to_dict(),
            "applied": [item["action"] for item in trace["restart_applied"]],
            "finished_utc": utc_now(),
        },
    }
    return execute_purpose(purpose_id, title, body, ctx,
                           skip_detector_on_initially=skip_detector_on_initially,
                           power_off_only=power_off_only,
                           reuse_power_state=not rp.require_power_cycle,
                           healthy_reacquire=bool(healthy_reacquire or checkpoint is not None),
                           trace_extra=trace,
                           archive_only=checkpoint is not None,
                           state_commit_extra=None if checkpoint is not None else
                           {"patch": retest_patch,
                            "record": {"retest_of": retest_of, "restart_point": rp.to_dict()}})


# --------------------------------------------------------------------------- manual review

# --------------------------------------------------------------------------- scan helpers

def _capture_slope_probes(ctx, *, gpol_v, frame_hz, lo_us, hi_us, frames, discard, tolerance_dn):
    """Probe the response polarity (``mean_dn`` vs ``integration_us``) with <=3 captures."""
    lo, hi = int(lo_us), int(hi_us)
    points = [lo] if lo >= hi else [lo, (lo + hi) // 2, hi]
    probes = []
    for integration in points:
        result = ctx.capture(integration_us=integration, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        probes.append({"integration_us": integration, **result.to_summary()})
    threshold = max(abs(float(tolerance_dn)), 1e-9)
    best = None
    for earlier, later in zip(probes, probes[1:]):
        delta = float(later["mean_dn"]) - float(earlier["mean_dn"])
        if abs(delta) > threshold and (best is None or abs(delta) > abs(best)):
            best = delta
    if best is None:
        return 1, "auto_fallback", probes
    return (1 if best > 0 else -1), "auto", probes

def find_integration_for_target(ctx, target_dn, tolerance_dn, *, gpol_v, frame_hz, lo_us, hi_us,
                                frames=None, discard=None, max_iterations=14, slope_sign="auto"):
    """Bisect ``integration_us`` for ``target_dn``, honouring the detector response polarity.

    ``slope_sign`` is ``+1`` (mean DN rises with integration time), ``-1`` (TC002A real bench: mean
    DN falls as integration grows) or ``"auto"`` (default: probe the endpoints first).  A fixed sign
    keeps the historical call-sites free of extra captures while still searching in the right
    direction; ``"auto"`` costs at most three probe captures.
    """
    lo, hi = int(lo_us), int(hi_us)
    if lo > hi:
        raise ValueError(f"lo_us ({lo}) 不能大于 hi_us ({hi})")
    target = float(target_dn)
    tolerance = abs(float(tolerance_dn))
    history = []
    probes = []
    if slope_sign == "auto" or slope_sign is None:
        sign, source, probes = _capture_slope_probes(
            ctx, gpol_v=gpol_v, frame_hz=frame_hz, lo_us=lo, hi_us=hi, frames=frames,
            discard=discard, tolerance_dn=tolerance)
        history.extend(probes)
    else:
        if isinstance(slope_sign, bool) or slope_sign not in (-1, 1):
            raise ValueError(f"slope_sign 只能为 +1、-1 或 'auto'，当前为 {slope_sign!r}")
        sign, source = int(slope_sign), "explicit"
    best = None
    for _ in range(int(max_iterations)):
        mid = (lo + hi) // 2
        result = ctx.capture(integration_us=mid, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        history.append({"integration_us": mid, **result.to_summary()})
        delta = result.mean_dn - target
        if best is None or abs(delta) < abs(best[1]):
            best = (mid, delta, result)
        if abs(delta) <= tolerance:
            break
        rising = delta > 0
        if (sign > 0 and rising) or (sign < 0 and not rising):
            hi = mid - 1
        else:
            lo = mid + 1
        if lo > hi:
            break
    if best is None:  # max_iterations <= 0 - still capture the midpoint once
        result = ctx.capture(integration_us=(lo + hi) // 2, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        history.append({"integration_us": (lo + hi) // 2, **result.to_summary()})
        best = ((lo + hi) // 2, result.mean_dn - target, result)
    integration, _delta, result = best
    return {
        "target_dn": target,
        "tolerance_dn": tolerance,
        "integration_us": int(integration),
        "mean_dn": float(result.mean_dn),
        "delta_dn": float(result.mean_dn - target),
        "reached": abs(result.mean_dn - target) <= tolerance,
        "gpol_v": float(gpol_v),
        "frame_hz": int(frame_hz),
        "slope_sign": int(sign),
        "slope_sign_source": source,
        "slope_probes": probes,
        "history": history,
    }

def scan_integration(ctx, values, *, gpol_v, frame_hz, frames=None, discard=None):
    rows = []
    for integration in values:
        result = ctx.capture(integration_us=integration, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        rows.append(result.to_summary())
    return rows

def scan_gpol(ctx, values, *, integration_us, frame_hz, frames=None, discard=None):
    rows = []
    for gpol in values:
        result = ctx.capture(integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol,
                             frames=frames, discard=discard)
        rows.append(result.to_summary())
    return rows

def pick_row(rows, target_dn):
    return min(rows, key=lambda row: abs(float(row["mean_dn"]) - float(target_dn)))

def frange(start, stop, step):
    values = []
    current = float(start)
    while current <= float(stop) + 1e-9:
        values.append(int(round(current)))
        current += float(step)
    return values

# --------------------------------------------------------------------------- sim blackbody server

# --------------------------------------------------------------------------- context builder

def build_parser(default_out="runs/purposes"):
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--target", choices=TARGETS, default="sim-fpa",
                        help="live=真实台架+真实/人工黑体；hil=真实台架+进程内仿真黑体（HIL）；sim-fpa=全虚拟")
    parser.add_argument("--profile", choices=("FPA", "component"), default="FPA")
    parser.add_argument("--out-dir", default=default_out)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--use-hub", action="store_true")
    parser.add_argument("--control-port", type=int, default=29101)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--skip", action="store_true")
    parser.add_argument("--power-wait-s", type=float, default=COOLER_ON_WAIT_S)
    parser.add_argument("--frames", type=int, default=0)
    parser.add_argument("--discard", type=int, default=None)
    parser.add_argument("--station", default=str(DEFAULT_STATION))
    parser.add_argument("--sim-bench", default=str(DEFAULT_SIM_BENCH))
    parser.add_argument("--analysis-config", default=str(DEFAULT_ANALYSIS))
    parser.add_argument("--sdk-dir", default=None)
    parser.add_argument("--allow-live-recapture", action="store_true",
                        help="分析目的（p08/p10/p11）归档缺失/失效时允许现场补采（默认拒绝，绝不隐式 I/O）")
    parser.add_argument("--dut-id", default=None,
                        help="本次运行的被测样件身份（优先于旧 state.dut_id；换同型号样件必填）")
    return parser

def options_from_args(args):
    return PurposeOptions(
        target=args.target,
        profile=args.profile,
        out_dir=Path(args.out_dir),
        # One explicit default domain per ``--out-dir`` (suite, single-purpose CLI and GUI agree);
        # an explicit ``--state-file`` always wins and is read/written as the same domain.
        # One explicit default domain per ``--out-dir`` (single-purpose CLI, suite and GUI agree);
        # an explicit ``--state-file`` always wins and is the same read/write domain.
        state_file=Path(args.state_file) if args.state_file
        else (Path(args.out_dir) / "state.json"),
        use_hub=bool(args.use_hub),
        control_port=int(args.control_port),
        fast=bool(args.fast),
        skip=bool(args.skip),
        power_wait_s=float(args.power_wait_s),
        frames=int(args.frames or 0),
        discard=args.discard,
        station=Path(args.station),
        sim_bench=Path(args.sim_bench),
        analysis_config=Path(args.analysis_config),
        sdk_dir=Path(args.sdk_dir) if args.sdk_dir else None,
        allow_live_recapture=bool(args.allow_live_recapture),
        dut_id=(args.dut_id or None),
    )

SIM_FPA_SERIAL_PORTS = {
    "it6332a": ("COM10", 115200),
    "udp6730": ("COM10", 9600),
    "dmm6500": ("COM14", 115200),
    "detector-serial": ("COM16", 115200),
    "dcn1000": ("COM20", 9600),
}

def _make_station(options):
    global _SIM_BLACKBODY
    if options.target == "sim-fpa":
        config = load_station(options.sim_bench, "fpa_station")
        config["output_dir"] = str(Path(options.out_dir) / "attempts")
        config["raw_source"] = str(Path(options.out_dir) / "replay")
        config["allow_simulated_capture"] = True
        config["detector_boot_wait_sec"] = 0.2
        if options.sdk_dir is not None:
            config["sdk_dir"] = str(Path(options.sdk_dir))
        if not options.use_hub:
            # Point the virtual FPA bench (ir_virtual_station --mode serial-map) at its COM endpoints
            # and keep only the devices actually referenced by the selected system roles.
            config.pop("hub", None)
            used = {role.get("device") for role in (config.get("roles") or {}).values() if role.get("device")}
            devices = {}
            for dev_id, dev in config["devices"].items():
                if dev_id not in used:
                    continue
                dev["shared"] = False
                driver = dev.get("driver")
                if driver in ("pcn7-lt", "dcn1000"):
                    dev["driver"] = "dcn1000"
                    dev["connection"] = {"type": "serial", "port": "COM20", "timeout_ms": 1500}
                elif driver in SIM_FPA_SERIAL_PORTS:
                    port, baud = SIM_FPA_SERIAL_PORTS[driver]
                    dev["connection"] = {"type": "serial", "port": port, "baud_rate": baud,
                                         "timeout_ms": 1500}
                devices[dev_id] = dev
            config["devices"] = devices
    else:
        config = load_station(options.station)
        config["output_dir"] = str(Path(options.out_dir) / "attempts")
        # No blackbody device/role is ever injected for a live run: a missing thermal condition
        # must be rejected by ``purpose_preflight`` instead of silently measured with a simulator.
    return config

def build_context(argv=None, *, station=None, provider=None, station_factory=None, provider_factory=None,
                  log=None, cancel_event=None, purpose_id=None):
    args = build_parser().parse_args(argv)
    options = options_from_args(args)
    if station is None:
        # An injected/scoped Station (GUI authoritative session) must be reused, never replaced.
        station = current_station()
    owns_station = station is None
    custom_station = station is not None or station_factory is not None
    state = StateFile(options.state_file)
    if station is None:
        if station_factory is not None:
            station = station_factory(options)
        else:
            station = Station(_make_station(options), log or (lambda _m: None))
    if provider is None:
        if provider_factory is not None:
            provider = provider_factory(options)
        elif options.target == "sim-fpa":
            provider = SimProvider(options.sdk_dir or SDK_RELEASE_BIN,
                                   control_port=options.control_port,
                                   use_server=not custom_station)
        else:
            provider = LiveProvider()
    ctx = PurposeContext(options, station, provider, state, log=log, cancel_event=cancel_event,
                         owns_station=owns_station)
    if options.target == "hil":
        # Explicit HIL target only; the live target never fabricates a thermal condition.
        if purpose_id == "p08" and rfpn_tn_plugin_path():
            # The engineering P08 opt-in is a pure offline recompute: keep the HIL provenance label
            # (so cache identity matches the P07 HIL capture) but never start/bind the simulator
            # before the archive preflight, and never touch it during the recompute.
            ctx.simulated_blackbody_enabled = True
            ctx.log("[hil] 工程 RFPN/TN 离线复算：不启动进程内仿真黑体")
        else:
            ctx.enable_hil_blackbody()
    return ctx

def execute_purpose(purpose_id, title, run_fn, ctx, *, skip_detector_on_initially=False,
                    power_off_only=False, notes=None, reuse_power_state=False, trace_extra=None,
                    power_off_on_exit=None, state_commit_extra=None, healthy_reacquire=False,
                    archive_only=False):
    if purpose_id == "p08" and rfpn_tn_plugin_path():
        # Same-scope guard for direct execute_purpose callers (there is no production entry that
        # bypasses ``run_purpose``/``retest_purpose``): only a currently valid, accepted snapshot
        # from this exact Context may be consumed.  Anything else re-runs the full offline
        # preflight before the Station reservation/power cycle.
        snapshot = getattr(ctx, "_p08_engineering_cache", None)
        snapshot_ready = (
            bool(getattr(ctx, "offline_analysis", False))
            and isinstance(snapshot, tuple)
            and len(snapshot) == 2
            and isinstance(snapshot[0], dict)
            and isinstance(snapshot[1], dict)
            and bool(snapshot[1].get("accepted"))
            and all(key in snapshot[0] for key in ("v1_mean", "v2_mean",
                                                   "vm_mean", "vm_noise")))
        if not snapshot_ready:
            purpose_preflight(ctx, purpose_id)
        if not getattr(ctx, "offline_analysis", False):
            raise RuntimeError(
                "工程 P08 未取得有效离线预检快照，拒绝进入 Station/power")
    ctx.state.set("last_purpose", purpose_id)
    started = utc_now()
    body_result = {}
    error = None
    cancelled = False
    cancel_error = None
    token = None
    try:
        if not getattr(ctx, "offline_analysis", False):
            # Reserve the station for THIS run (short lock, registration only).  The owner thread
            # keeps control through measurement *and* teardown; other threads may still read
            # state/cancel.  Inside the try so a refused start is still archived for diagnosis.
            # A maintenance shutdown (``power_off_only``) must still run when a register write is
            # unresolved: the exemption is scoped to this safe-off entry, never to normal runs.
            token = ctx.station.begin_measurement(
                f"{purpose_id} {title}", check_write_uncertain=not power_off_only)
            ctx.execution_token = token
        if getattr(ctx, "offline_analysis", False):
            # Offline recompute from a *validated* archive (preflight already ran the purpose's own
            # validator): no power cycle, no capture, no detector/blackbody write at all.
            _record(ctx.audit, "offline_analysis", None, "基于已校验归档复算，不上下电", True)
            body_result = run_fn(ctx)
        else:
            body_result = run_with_power_cycle(
                ctx, lambda: run_fn(ctx), skip_detector_on_initially=skip_detector_on_initially,
                power_off_only=power_off_only, cooler_wait_s=ctx.options.power_wait_s,
                reuse_power_state=reuse_power_state, power_off_on_exit=power_off_on_exit,
                healthy_reacquire=healthy_reacquire)
        if body_result is None:
            body_result = {}
    except PurposeCancelledError as exc:
        # Cancellation is not a failure: record it and keep the diagnostic artifacts.
        cancelled = True
        cancel_error = exc
        error = f"{type(exc).__name__}: {exc}"
        body_result = {"error": error, "cancelled": True}
        raise
    except Exception as exc:  # keep artifacts for diagnosis
        error = f"{type(exc).__name__}: {exc}"
        body_result = {"error": error}
        if getattr(exc, "cancelled", False):
            # A cancel whose safe power-off failed is escalated to a hard error upstream.
            cancelled = True
            cancel_error = exc
        raise
    finally:
        # F04: the owner is held through the **whole** diagnostic archive and the final publication;
        # it is released last, on every path (success / failure / cancel), so a concurrent writer
        # can never start between "measurement finished" and "evidence written".
        try:
            summary = _publish_purpose_result(ctx, purpose_id, title, body_result, cancelled,
                                              cancel_error, error, notes, trace_extra=trace_extra,
                                              started=started,
                                              state_commit_extra=state_commit_extra,
                                              archive_only=archive_only)
        finally:
            if token is not None:
                try:
                    ctx.station.end_measurement(token)
                except Exception as release_error:  # pragma: no cover - release must never raise
                    ctx.log(f"[warn] 释放执行所有权失败: {release_error}")
                finally:
                    ctx.execution_token = None
    return ctx.last_summary

def _publish_purpose_result(ctx, purpose_id, title, body_result, cancelled, cancel_error, error,
                            notes, *, trace_extra=None, started=None, state_commit_extra=None,
                            archive_only=False):
    """Build, archive and publish one purpose result (called with the owner still held)."""
    summary = dict(body_result or {})
    trace = traceability_metadata(ctx.config, sample_std=CAPTURE_SAMPLE_STD,
                                  profile=ctx.profile_data, sdk_dir=ctx.sdk_dir)
    bb_class = measurement_class(ctx, purpose_id)
    summary["meta"] = {
        "purpose_id": purpose_id,
        "title": title,
        "target": ctx.options.target,
        "blackbody_dependency": purpose_blackbody_dependency(purpose_id),
        "blackbody_source": ctx.blackbody_source_label(),
        "dut_id": getattr(ctx, "dut_id", None),
        "dut_id_source": getattr(ctx, "dut_id_source", None),
        "dut_state_conflict": getattr(ctx, "dut_state_conflict", None),
        "measurement_class": bb_class,
        # A fast run is diagnostic only: never a live measurement, never a reusable cache.
        "counts_as_live_measurement": bb_class == "live" and not ctx.fast,
        "diagnostic_only": bool(ctx.fast and bb_class == "live"),
        "offline_analysis": bool(getattr(ctx, "offline_analysis", False)),
        "profile": ctx.options.profile,
        "fast_mode": ctx.fast,
        "use_hub": ctx.options.use_hub,
        "started_utc": started,
        "finished_utc": utc_now(),
        "sdk_dir": str(ctx.sdk_dir),
        "state_file": str(ctx.state.path) if ctx.state.path else None,
        "python": sys.version.split()[0],
        "sdk_station_version": trace["sdk_station_version"],
        "sdk_analysis_version": trace["sdk_analysis_version"],
        "sdk_abi_version": trace["sdk_abi_version"],
        "sdk_build_id": trace["sdk_build_id"],
        "sdk_version_error": trace["sdk_version_error"],
        "sdk_library_dir": trace["sdk_dir"],
        "station_config_hash": trace["station_config_hash"],
        "detector_profile_hash": trace["detector_profile_hash"],
        "statistics_mode": trace["statistics_mode"],
    }
    summary["power_cycle_audit"] = list(ctx.audit)
    summary["state"] = ctx.state.snapshot()
    cleanup_error = getattr(ctx, "cleanup_error", None)
    if cancelled:
        summary["cancelled"] = True
    if cleanup_error:
        # A failed safe-off always escalates a cancelled run to a hard error.
        summary["cleanup_error"] = cleanup_error
        summary["status"] = "error"
        if cancel_error is not None:
            cancel_error.cleanup_error = cleanup_error
            cancel_error.summary = summary
    elif cancelled:
        summary["status"] = "cancelled"
        if cancel_error is not None:
            cancel_error.cleanup_error = None
            cancel_error.summary = summary
    elif error:
        summary["status"] = "error"
    else:
        summary.setdefault("status", "ok")
    for key, value in (trace_extra or {}).items():
        summary.setdefault(key, value)
    curves = summary.pop("curves_data", None)
    npz_payload = summary.pop("npz_payload", None)
    # NOTE: no unconditional ``state.save()`` here -- the only write to the shared state record is
    # ``StateFile.commit`` below, and only for a run that is actually published.
    # Publication eligibility: cancelled/failed/uncertain runs keep their diagnostic attempt but
    # never advance the latest pointer (the previous valid measurement stays addressable).
    # A live/hil fast run is a diagnostic sample: it is archived (viewable) but must never replace a
    # formal reusable cache or working parameter, so it never commits state.
    diagnostic_only = bool(
        (ctx.fast and measurement_class(ctx, purpose_id) == "live"
         and not getattr(ctx, "offline_analysis", False))
        or archive_only)
    publish = (summary.get("status") in ("ok", "skipped")
               and not summary.get("cleanup_error")
               and not summary.get("error")
               and not diagnostic_only)
    if diagnostic_only:
        summary["diagnostic_only"] = True
        summary["cache_eligible"] = False
    # The immutable summary records only the *eligibility* decided by the run status; whether it
    # really became ``latest`` is decided by the atomic pointer write and lives in the manifest
    # (a failed pointer write must never leave a "published: true" claim in the evidence).
    summary["publication_eligible"] = bool(publish)
    state_commit = summary.pop("state_commit", None) or {}
    # Merge the caller's own commit candidate (e.g. retest audit) without clobbering the purpose's
    # refs/summary_keys: only patch/record are merged, purpose keys win on its own field names.
    extra_commit = state_commit_extra or {}
    if extra_commit:
        merged_patch = dict(extra_commit.get("patch") or {})
        merged_patch.update(state_commit.get("patch") or {})
        merged_record = dict(extra_commit.get("record") or {})
        merged_record.update(state_commit.get("record") or {})
        state_commit = {**state_commit, "patch": merged_patch, "record": merged_record}
    npz_payloads = summary.pop("npz_payloads", None) or {}
    # 1) immutable attempt only: the archive never publishes by itself.  Every NPZ is streamed and
    #    verified (NPY header/CRC) inside the attempt before it may be referenced by the commit.
    written = ctx.write(purpose_id, title, summary, curves=curves, notes=notes,
                        npz_payload=npz_payload, npz_payloads=npz_payloads, publish=False)
    summary["published"] = False
    if publish:
        record = dict(state_commit.get("record") or {})
        # Reference only the archived (and already verified) payloads.
        verified = dict(written.get("payload_paths") or {})
        summary_keys = dict(state_commit.get("summary_keys") or {})
        # Generic refs: a purpose declares ``refs = {state_key: archived_name}`` (+ optional
        # ``summary_keys``); no hardcoded op_npz/v1_frames_npz list has to grow per purpose.
        for patch_key, name in (state_commit.get("refs") or {}).items():
            if not name:
                continue
            # Only a payload the writer archived **and verified** may be referenced; anything else is
            # an unarchived/unverified reference and refuses the commit.
            referenced = verified.get(name)
            if not referenced:
                raise RuntimeError(f"提交引用了未归档/未校验的 payload: {name!r}")
            path = Path(referenced)
            (state_commit.setdefault("patch", {}))[patch_key] = str(path)
            record[patch_key] = str(path)
            # The run summary reports the archived location (the only place the payload lives now).
            summary.setdefault("cache", {})[summary_keys.get(patch_key, patch_key)] = str(path)
        # A retest audit is finalised with the run's real terminal status and commit instant.
        last_restart = (state_commit.get("patch") or {}).get("last_restart")
        if isinstance(last_restart, dict):
            last_restart["status"] = summary.get("status")
            last_restart["finished_utc"] = utc_now()
        drop_keys = tuple(getattr(ctx, "dut_drop_on_commit", ()) or ())
        if getattr(ctx, "dut_id", None) is not None and getattr(ctx, "dut_id_source", None) in (
                "explicit", "config", "serial"):
            # A formal run always records the authoritative identity it ran under (first registration
            # included), so a legacy owner-less state can never be mistaken for this part.
            (state_commit.setdefault("patch", {}))["dut_id"] = ctx.dut_id
        pending_dut = getattr(ctx, "dut_state_pending", None)
        if pending_dut:
            # The identity change travels with the same commit fact as the rest of the result.
            (state_commit.setdefault("patch", {})).update(pending_dut)
        # Immutable evidence pointers (always present, whatever the purpose declares).
        record.setdefault("attempt_id", written.get("attempt_id"))
        record.setdefault("attempt_dir", written.get("attempt_dir"))
        record.setdefault("summary_json", written.get("summary_json"))
        record.setdefault("dut_id", getattr(ctx, "dut_id", None))
        record.setdefault("status", summary.get("status"))
        record.setdefault("committed_utc", utc_now())
        if purpose_id == "p08" and rfpn_tn_plugin_path():
            # The engineering candidate is already archived and verified.  A cancel that arrives
            # during archive compression/verification must still stop the commit fact.  The
            # candidate stays byte-identical and unpublished; a separate lightweight cancelled
            # attempt (no NPZ) carries the operator-facing diagnostic, then the original exception
            # is re-raised with that summary attached.
            try:
                ctx.check_cancel()
            except PurposeCancelledError as exc:
                diagnostic = {
                    "status": "cancelled",
                    "cancelled": True,
                    "error": f"{type(exc).__name__}: {exc}",
                    "publication_eligible": False,
                    "diagnostic_only": True,
                    "cache_eligible": False,
                    "purpose_id": purpose_id,
                    "title": title,
                    "meta": dict(summary.get("meta") or {}),
                    "candidate_attempt_id": written.get("attempt_id"),
                    "candidate_attempt_dir": written.get("attempt_dir"),
                    "candidate_summary_json": written.get("summary_json"),
                    "cancelled_utc": utc_now(),
                }
                try:
                    # ``ctx.write`` mutates the summary with attempt/artifact pointers and returns
                    # the archive descriptor; keep the summary object itself for the exception.
                    ctx.write(purpose_id, title, diagnostic, publish=False)
                except Exception as diagnostic_error:  # never mask the original cancellation
                    ctx.log(f"[warn] 写工程 P08 取消诊断 attempt 失败: {diagnostic_error}")
                exc.summary = diagnostic
                ctx.last_summary = diagnostic
                raise
        # 2) the commit fact: DUT parameters + payload refs + per-purpose index, one atomic replace.
        #    A failure here leaves the previous reusable state and the latest locator untouched.
        ctx.state.commit(state_commit.get("patch") or {},
                         purpose_id=purpose_id, record=record, drop=drop_keys)
        # No per-purpose ``latest.json`` write on an ordinary publish: the committed state index is
        # the one publication fact.  A legacy directory may keep an old pointer (compatibility read).
        summary["published"] = True
        summary["state_committed"] = True
        # The atomic swap is complete: this context now reads the committed values, and a following
        # commit in the same context must not drop them again.
        ctx.state.unmask()
        ctx.dut_stale_measured = False
        ctx.dut_drop_on_commit = ()
        ctx.dut_state_pending = None
    # ``_artifacts_dir`` is the immutable attempt (evidence); ``_latest_dir`` is the
    # operator/GUI view that every re-run refreshes atomically.
    summary["_artifacts_dir"] = written.get("attempt_dir") or str(ctx.out_dir(purpose_id))
    summary["_latest_dir"] = str(ctx.out_dir(purpose_id))
    ctx.last_summary = summary
    return summary


def run_purpose(purpose_id, title, run_fn, argv=None, *, skip_detector_on_initially=False,
                power_off_only=False, notes=None, cancel_event=None, **context_kwargs):
    if cancel_event is None:
        cancel_event = current_cancel_event()
    engineering_p08_offline = purpose_id == "p08" and rfpn_tn_plugin_path()
    context_kwargs.setdefault("purpose_id", purpose_id)
    ctx = build_context(argv, cancel_event=cancel_event, **context_kwargs)
    try:
        # Preflight BEFORE the power cycle: an unmeasurable live run must fail without any
        # power-on, serial or camera write.
        purpose_preflight(ctx, purpose_id)
        summary = execute_purpose(purpose_id, title, run_fn, ctx,
                                  skip_detector_on_initially=skip_detector_on_initially,
                                  power_off_only=power_off_only, notes=notes)
    finally:
        close_provider = getattr(ctx.provider, "close", None)
        if callable(close_provider):
            try:
                close_provider()
            except Exception:  # pragma: no cover
                pass
        try:
            # Close the cached bb_sim handle BEFORE the simulator socket is torn down.
            ctx.close_blackbody_fallback()
        except Exception as exc:  # pragma: no cover - never mask the purpose result
            ctx.log(f"[warn] 释放模拟黑体句柄失败: {exc}")
        if not engineering_p08_offline:
            # The engineering P08 opt-in is a pure offline recompute: it never starts the
            # process-wide simulated blackbody, so it must not stop one owned by another purpose.
            stop_sim_blackbody()
        if getattr(ctx, "owns_station", True):
            # An injected Station (GUI authoritative session) keeps its handles/ownership state.
            try:
                ctx.station.close()
            except Exception:  # pragma: no cover
                pass
    print(f"[{purpose_id}] {summary['status']} -> {summary['_artifacts_dir']}", flush=True)
    return summary

def cli_exit_code(result):
    return 0 if isinstance(result, dict) and result.get("status") in ("ok", "skipped") else 1

def analysis_dll(ctx):
    return ctx.station.bench().analysis

def frame_statistics_maps(frames_u16, ctx, sample_std=0):
    import analysis_api
    return analysis_api.compute_frame_stats(analysis_dll(ctx), frames_u16, sample_std=sample_std)

def finite_number(value):
    """Finite ``float`` for a real (non-bool) number, else ``None``.

    ``None``/``bool``/strings/NaN/inf are rejected instead of being coerced to ``0.0``, so a
    missing instrument reading can never masquerade as a valid measurement.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None

def write_state_npz(ctx, name, payload, *, suffix=None):
    """Write ``state/<name>[_<suffix>].npz`` atomically and return its path."""
    filename = f"{name}_{suffix}.npz" if suffix else f"{name}.npz"
    return save_npz_atomic(Path(ctx.options.out_dir) / "state" / filename, payload)

# ------------------------------------------------------------------ operating point cache binding

OPERATING_POINT_NPZ = "operating_point"
FRAMES_NPZ = "v1_frames_u16"
#: Conditions that bind a cached ``operating_point.npz`` to the run that produced it.  A cache
#: whose metadata does not match the *current* ctx conditions must never feed NUC/GJB math.
OPERATING_POINT_CONDITION_KEYS = ("integration_us", "frame_hz", "gpol_v", "detector_profile_hash",
                                  "dut_id", "dut_model", "acquisition_source", "blackbody_source",
                                  "statistics_mode", "sample_std")
OPERATING_POINT_TEMPERATURES_C = {"v2": 35.0, "vm": 27.5, "v1": 20.0}
#: Metadata keys every cache must carry (string identity + provenance).
OPERATING_POINT_IDENTITY_KEYS = ("measurement_id", "created_utc")
TEMPERATURE_TOL_C = 1e-6
#: Coarse guard for the *measured* blackbody readings stored in the cache (the strict stability
#: criterion is enforced at capture time; this only rejects a cache from another temperature set).
BLACKBODY_ACTUAL_TOL_C = 1.0
GPOL_ABS_TOL_V = 1e-9

def detector_profile_hash(profile_data):
    """Canonical SHA-256 of ``ctx.profile_data`` (``None`` when no profile is bound)."""
    return canonical_sha256(profile_data) if profile_data is not None else None

def operating_point_conditions(ctx, *, integration_us, frame_hz, gpol_v):
    """The current run conditions a cached operating point has to match to be reusable.

    ``gpol_v`` is stored verbatim (no rounding): the validator compares it with ``math.isclose``
    so a rounded cache can never be mistaken for an exact match.
    """
    dut_id, dut_model = ctx.dut_identity()
    return {
        "integration_us": int(integration_us),
        "frame_hz": int(frame_hz),
        "gpol_v": float(gpol_v),
        "detector_profile_hash": detector_profile_hash(ctx.profile_data),
        "station_config_hash": station_config_fingerprint(ctx.config),
        # Identity + provenance: a same-model but different part, or a different source class,
        # must never reuse this measurement.
        "dut_id": dut_id,
        "dut_model": dut_model,
        "acquisition_source": ctx.acquisition_source(),
        "blackbody_source": ctx.blackbody_source_label(),
        "statistics_mode": CAPTURE_STATISTICS_MODE,
        "sample_std": int(CAPTURE_SAMPLE_STD),
    }

def build_operating_point_meta(ctx, *, integration_us, frame_hz, gpol_v, temperatures_c=None,
                               measurement_id=None, blackbody_actual_c=None, geometry=None,
                               require_all_temperatures=True):
    """Metadata scalar embedded in ``operating_point.npz`` / ``v1_frames_u16.npz`` meta_json.

    The cache carries the full reuse contract: DUT identity, acquisition/blackbody provenance,
    the measured blackbody readings, geometry, statistics convention and (when applicable) the
    power epochs.  A ``live``/``hil`` capture must supply the real readings and a DUT identity -- a
    measurement without them can never be written as a reusable cache.
    """
    temperatures = dict(temperatures_c or OPERATING_POINT_TEMPERATURES_C)
    meta = operating_point_conditions(ctx, integration_us=integration_us, frame_hz=frame_hz,
                                      gpol_v=gpol_v)
    dut_id = meta.get("dut_id")
    if ctx.acquisition_source() != "simulation" and not ctx.dut_identity_is_authoritative():
        raise RuntimeError(
            "无法写入测量缓存：本次运行没有权威的被测样件身份"
            f"（当前 dut_id={dut_id!r}, 来源={ctx.dut_id_source!r}）。"
            "仅来自持久 state 的身份只能选择历史离线证据，不能给现场采集贴标；"
            "请用 --dut-id / config.dut_id / 探测器 serial 登记本次样件")
    if blackbody_actual_c is None:
        if ctx.acquisition_source() != "simulation":
            raise RuntimeError("无法写入测量缓存：缺少各温度点的实测黑体读数 blackbody_actual_c")
        blackbody_actual_c = dict(temperatures)
    actuals = {}
    for key in (("v1", "v2", "vm") if require_all_temperatures else tuple(temperatures)):
        number = finite_number((blackbody_actual_c or {}).get(key))
        if number is None:
            raise ValueError(f"blackbody_actual_c.{key} 必须为有限数值，"
                             f"当前为 {(blackbody_actual_c or {}).get(key)!r}")
        actuals[key] = number
    meta.update({
        "measurement_id": str(measurement_id or uuid.uuid4().hex),
        "created_utc": utc_now(),
        "temperatures_c": temperatures,
        "measurement_class": measurement_class(ctx, "p07"),
        "blackbody_source": ctx.blackbody_source_label(),
        "blackbody_actual_c": actuals,
        "dut_id_source": getattr(ctx, "dut_id_source", None),
        # Explicit quality evidence: a fast sample is a diagnostic, never a formal reusable cache.
        "fast_mode": bool(ctx.fast),
        "quality_level": "diagnostic_fast" if ctx.fast else "formal",
    })
    resolved_geometry = geometry if geometry is not None else ctx.expected_geometry()
    if resolved_geometry is not None:
        meta["geometry"] = [int(resolved_geometry[0]), int(resolved_geometry[1])]
    epochs = ctx.ownership_epoch_snapshot()
    if epochs:
        meta["ownership_epoch"] = epochs
    return meta

def _parse_operating_point_meta(data):
    """Decode the ``meta_json`` scalar of an open npz; returns ``(meta, error_reason)``."""
    if "meta_json" not in getattr(data, "files", ()):
        return None, "meta_json 缺失"
    try:
        scalar = data["meta_json"]
        text = scalar.item() if hasattr(scalar, "item") else scalar
    except (TypeError, ValueError) as exc:
        return None, f"meta_json 读取失败: {exc}"
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            return None, f"meta_json 非 UTF-8: {exc}"
    if not isinstance(text, str):
        return None, f"meta_json 必须为字符串，实际为 {type(text).__name__}"
    try:
        meta = json.loads(text)
    except ValueError as exc:
        return None, f"meta_json 非法 JSON: {exc}"
    if not isinstance(meta, dict):
        return None, f"meta_json 顶层必须为 JSON 对象，实际为 {type(meta).__name__}"
    return meta, None

def _cache_quality_problem(ctx, meta):
    """Reusable-cache quality gate (fast isolation).

    A **strict live** run (``target=live``, non-fast) must be able to prove that the archive is a
    formal measurement, so the quality fields are validated by shape *and* consistency:

    * ``fast_mode`` must be a real ``bool``; a string/int is malformed, not "unknown".
    * ``fast_mode is True`` -> a diagnostic sample, never evidence for a formal run.
    * ``fast_mode`` missing -> quality cannot be proven -> refused for strict live (a legacy archive is
      still readable by diagnostic/HIL/simulation paths, and no file is rewritten or re-captured).
    * when ``fast_mode is False`` a ``quality_level`` that says ``diagnostic_fast`` is contradictory.

    HIL / simulation / fast consumers keep their existing (permissive) behaviour; only strict live is
    gated here so diagnostic chains and legacy compatibility are preserved.
    """
    if not isinstance(meta, dict):
        return "meta 非法"
    fast = meta.get("fast_mode")
    quality = meta.get("quality_level")
    if fast is not None and type(fast) is not bool:
        return f"fast_mode 必须为布尔值，实际为 {fast!r}"
    if quality is not None and quality not in ("formal", "diagnostic_fast"):
        return f"quality_level 非法: {quality!r}"
    strict = (getattr(ctx.options, "target", None) == "live") and not ctx.fast
    if not strict:
        return ""
    if fast is True:
        return "缓存来自快测诊断样本（fast_mode=True），正式 live 复算拒绝使用"
    if fast is None:
        return "缓存缺少可验证的质量证据（fast_mode 缺失），拒绝用于正式 live 复算"
    if quality == "diagnostic_fast":
        return "质量字段矛盾：fast_mode=False 但 quality_level=diagnostic_fast"
    return ""


def _meta_condition_problem(key, meta, current):
    """Return a mismatch description for one condition key, or ``""`` when it matches."""
    if not isinstance(meta, dict) or key not in meta:
        return f"{key} 缺失"
    value = meta.get(key)
    if key in ("integration_us", "frame_hz"):
        # Strict ints: ``True`` and ``1000.9`` must never pass as 1000.
        if type(value) is not int or type(current) is not int:
            return f"{key} 必须为整数类型，缓存={value!r}"
        if value != current:
            return f"{key} 缓存={value!r} 当前={current!r}"
        return ""
    if key == "gpol_v":
        number = finite_number(value)
        if number is None:
            return f"gpol_v 必须为有限数值，缓存={value!r}"
        if current is None or not math.isclose(number, float(current), rel_tol=0.0,
                                               abs_tol=GPOL_ABS_TOL_V):
            return f"gpol_v 缓存={value!r} 当前={current!r}"
        return ""
    if str(value or "") != str(current or ""):
        return f"{key} 缓存={value!r} 当前={current!r}"
    return ""

def _validate_meta(meta, expected, *, expected_temperatures=None, expected_measurement_id=None,
                   expected_geometry=None):
    """Full strict-metadata check; returns a mismatch description (``""`` when valid)."""
    problems = []
    # DUT identity is required evidence: a cache whose part cannot be proven must not be reused.
    cached_dut = meta.get("dut_id")
    if not isinstance(cached_dut, str) or not cached_dut.strip():
        problems.append(f"dut_id 缺失（旧缓存无法证明被测样件）: {cached_dut!r}")
    expected_dut = expected.get("dut_id")
    if expected_dut is None:
        problems.append("当前工位未登记 DUT 序列号，无法证明与该缓存为同一只样件")
    for key in OPERATING_POINT_CONDITION_KEYS:
        problem = _meta_condition_problem(key, meta, expected.get(key))
        if problem:
            problems.append(problem)
    station_hash = expected.get("station_config_hash")
    if str(meta.get("station_config_hash") or "") != str(station_hash or ""):
        problems.append(f"station_config_hash 缓存={meta.get('station_config_hash')!r} "
                        f"当前={station_hash!r}")
    for key in OPERATING_POINT_IDENTITY_KEYS:
        value = meta.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{key} 必须为非空字符串，缓存={value!r}")
    if expected_measurement_id is not None:
        if str(meta.get("measurement_id") or "") != str(expected_measurement_id):
            problems.append(f"measurement_id 缓存={meta.get('measurement_id')!r} "
                            f"当前={expected_measurement_id!r}")
    temperatures = meta.get("temperatures_c")
    if not isinstance(temperatures, dict):
        problems.append(f"temperatures_c 必须为对象，缓存={temperatures!r}")
    else:
        parsed = {}
        for key in ("v1", "v2", "vm"):
            number = finite_number(temperatures.get(key))
            if number is None:
                problems.append(f"temperatures_c.{key} 必须为有限数值，"
                                f"缓存={temperatures.get(key)!r}")
            else:
                parsed[key] = number
        if expected_temperatures is not None and len(parsed) == 3:
            for key in ("v1", "v2", "vm"):
                try:
                    target = float(expected_temperatures[key])
                except (KeyError, TypeError, ValueError):
                    problems.append(f"expected_temperatures.{key} 缺失或非数值")
                    continue
                if not math.isclose(parsed[key], target, rel_tol=0.0, abs_tol=TEMPERATURE_TOL_C):
                    problems.append(f"temperatures_c.{key} 缓存={parsed[key]!r} 当前={target!r}")
    # Measured blackbody readings: required evidence and a coarse cross-temperature guard.
    actuals = meta.get("blackbody_actual_c")
    if not isinstance(actuals, dict):
        problems.append(f"blackbody_actual_c 缺失（无法证明实测温度）: {actuals!r}")
    else:
        parsed_actuals = {}
        for key in ("v1", "v2", "vm"):
            number = finite_number(actuals.get(key))
            if number is None:
                problems.append(f"blackbody_actual_c.{key} 必须为有限数值，"
                                f"缓存={actuals.get(key)!r}")
            else:
                parsed_actuals[key] = number
        if expected_temperatures is not None and len(parsed_actuals) == 3:
            for key in ("v1", "v2", "vm"):
                try:
                    target = float(expected_temperatures[key])
                except (KeyError, TypeError, ValueError):
                    continue
                if abs(parsed_actuals[key] - target) > BLACKBODY_ACTUAL_TOL_C:
                    problems.append(
                        f"blackbody_actual_c.{key} 缓存={parsed_actuals[key]!r} "
                        f"与目标 {target!r} 相差超过 {BLACKBODY_ACTUAL_TOL_C} °C")
    # Geometry: required evidence (positive int pair); the arrays must actually have that shape
    # (checked in ``load_operating_point``) and an explicit target must match exactly.
    geometry = meta.get("geometry")
    if not isinstance(geometry, (list, tuple)) or len(geometry) != 2:
        problems.append(f"geometry 缺失或不是 [height, width] 二元组，缓存={geometry!r}")
    else:
        try:
            height, width = int(geometry[0]), int(geometry[1])
        except (TypeError, ValueError):
            problems.append(f"geometry 必须为 [height, width] 整数对，缓存={geometry!r}")
        else:
            if height <= 0 or width <= 0:
                problems.append(f"geometry 必须为正整数，缓存={geometry!r}")
            elif expected_geometry is not None and [height, width] != list(expected_geometry):
                problems.append(f"geometry 缓存={[height, width]!r} "
                                f"当前={list(expected_geometry)!r}")
    return "; ".join(problems)

def _validate_arrays(data, keys, ndim, expected_dtypes=None):
    """Validate every required array: ndim, non-empty, numeric dtype, shared shape, all finite.

    ``expected_dtypes`` can pin the exact dtype of specific arrays (e.g. ``frames`` must be
    ``uint16``); a mismatch is reported as ``<key>_dtype_mismatch`` so callers never hand a wrong
    dtype to the SDK (which would raise a ``TypeError`` mid-computation instead of falling back).
    """
    arrays = {}
    problems = []
    available = getattr(data, "files", ())
    pinned = {key: np.dtype(value) for key, value in (expected_dtypes or {}).items()}
    for key in keys:
        if key not in available:
            problems.append(f"{key} 缺失")
            break
        array = np.asarray(data[key])
        if array.ndim != int(ndim):
            problems.append(f"{key} 必须为 {int(ndim)} 维，实际 {array.ndim} 维")
            continue
        if array.size <= 0:
            problems.append(f"{key} 不得为空")
            continue
        if array.dtype.kind not in ("f", "i", "u"):
            problems.append(f"{key} 必须为数值 dtype，实际 {array.dtype}")
            continue
        if key in pinned and array.dtype != pinned[key]:
            problems.append(f"{key}_dtype_mismatch")
            continue
        if not np.all(np.isfinite(array)):
            problems.append(f"{key} 含非有限值（NaN/inf）")
            continue
        arrays[key] = array
    if problems:
        return None, "; ".join(problems)
    shapes = {key: array.shape for key, array in arrays.items()}
    if len(set(shapes.values())) > 1:
        return None, f"数组形状不一致: {shapes}"
    return arrays, ""

def load_operating_point(ctx, *, integration_us, frame_hz, gpol_v, keys=("v1_mean", "v2_mean"),
                         ndim=2, expected_temperatures=None, expected_measurement_id=None,
                         cache_path=None, expected_dtypes=None, expected_geometry=None):
    """Load a ``state/*.npz`` cache only when its metadata *and* payload are fully valid.

    Returns ``(maps, status)``; ``maps`` is ``None`` whenever the cache is absent, unreadable, has
    a malformed/stale ``meta_json`` or a payload that fails the strict array checks.  ``status``
    records the evidence (``accepted``/``reason``/``meta``/``conditions``) for the summary.
    ``cache_path`` overrides the ``ctx.state['op_npz']`` lookup (used for the archived frames).
    The validated result is memoised per (file identity + conditions), so a preflight verdict and
    the subsequent ``run`` use one and the same validated payload (no second load, no re-capture).
    """
    status = {"op_npz": None, "accepted": False, "reason": None, "meta": None,
              "conditions": None, "cache_rejected_reason": None,
              "source": "live_capture"}
    op_npz = cache_path if cache_path is not None else ctx.state.get("op_npz")
    if not op_npz:
        status["reason"] = "no_cache_path"
        return None, status
    path = Path(op_npz)
    status["op_npz"] = str(path)
    if not path.is_file():
        status["reason"] = "cache_file_missing"
        return None, status
    memo_key = _operating_point_memo_key(
        path, integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol_v, keys=keys,
        ndim=ndim, expected_temperatures=expected_temperatures,
        expected_measurement_id=expected_measurement_id, expected_dtypes=expected_dtypes,
        expected_geometry=expected_geometry)
    memo = ctx.__dict__.setdefault("_operating_point_memo", {})
    if memo_key in memo:
        maps, cached_status = memo[memo_key]
        return (None if maps is None else dict(maps)), dict(cached_status)
    expected = operating_point_conditions(ctx, integration_us=integration_us,
                                         frame_hz=frame_hz, gpol_v=gpol_v)
    status["conditions"] = expected
    try:
        with np.load(path) as data:
            meta, meta_error = _parse_operating_point_meta(data)
            status["meta"] = meta
            if meta_error:
                status["reason"] = f"meta_json_invalid:{meta_error}"
                return None, status
            quality_problem = _cache_quality_problem(ctx, meta)
            if quality_problem:
                status["reason"] = f"cache_quality_rejected:{quality_problem}"
                return None, status
            if isinstance(meta, dict) and "fast_mode" not in meta:
                # Legacy archive with verifiable identity: accepted, but flagged so the caller can
                # document that its quality was not explicitly recorded at capture time.
                status["legacy_unknown_quality"] = True
            problem = _validate_meta(meta, expected,
                                     expected_temperatures=expected_temperatures,
                                     expected_measurement_id=expected_measurement_id,
                                     expected_geometry=expected_geometry)
            if problem:
                status["reason"] = f"metadata_mismatch:{problem}"
                return None, status
            arrays, array_problem = _validate_arrays(data, tuple(keys), ndim,
                                                     expected_dtypes=expected_dtypes)
            if array_problem:
                status["reason"] = f"cache_payload_invalid:{array_problem}"
                return None, status
            # The declared geometry must be the *actual* frame shape of every array (2D maps use
            # their shape, 3D frame stacks their last two dims).  A meta that merely claims a
            # geometry is not evidence.
            declared = meta.get("geometry") if isinstance(meta, dict) else None
            if isinstance(declared, (list, tuple)) and len(declared) == 2:
                try:
                    declared_shape = [int(declared[0]), int(declared[1])]
                except (TypeError, ValueError):
                    declared_shape = None
                if declared_shape is not None:
                    mismatched = {key: list(array.shape[-2:]) for key, array in arrays.items()
                                  if list(array.shape[-2:]) != declared_shape}
                    if mismatched:
                        status["reason"] = (
                            f"cache_payload_invalid:geometry 与实际数组形状不符 "
                            f"声明={declared_shape!r} 实际={mismatched!r}")
                        return None, status
            # ``np.load`` already materialises each member as an independent array, so no extra copy
            # is needed here. Analysis reads the input arrays and writes to separate output buffers.
            maps = arrays
    except Exception as exc:  # a damaged cache degrades to live capture, never crashes the run
        status["reason"] = f"cache_unreadable:{type(exc).__name__}: {exc}"
        return None, status
    status["accepted"] = True
    status["source"] = "state_npz"
    # One validated payload per (file identity + conditions): the preflight verdict and the run
    # consume exactly the same arrays instead of loading a large archive twice.
    memo[memo_key] = (maps, dict(status))
    return maps, status

def _operating_point_memo_key(path, *, integration_us, frame_hz, gpol_v, keys, ndim,
                              expected_temperatures, expected_measurement_id, expected_dtypes,
                              expected_geometry=None):
    """Identity of one cache validation: file inode/mtime + every condition that is enforced."""
    try:
        stat = Path(path).stat()
        identity = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        identity = None
    temperatures = None
    if expected_temperatures is not None:
        temperatures = tuple((key, float(expected_temperatures[key])) for key in ("v1", "v2", "vm"))
    dtypes = tuple(sorted((key, str(np.dtype(value)))
                          for key, value in (expected_dtypes or {}).items()))
    return (str(path), identity, int(integration_us), int(frame_hz), float(gpol_v), tuple(keys),
            int(ndim), temperatures,
            None if expected_measurement_id is None else str(expected_measurement_id), dtypes,
            None if expected_geometry is None else tuple(int(v) for v in expected_geometry))

def validate_operating_point_cache(ctx, *, purpose_id, integration_us, frame_hz, gpol_v,
                                  keys=("v1_mean", "v2_mean"), ndim=2,
                                  expected_temperatures=None, expected_measurement_id=None,
                                  cache_path=None, expected_dtypes=None, expected_geometry=None):
    """Load + validate a cached npz, logging a clear warning and falling back on rejection."""
    maps, status = load_operating_point(ctx, integration_us=integration_us, frame_hz=frame_hz,
                                       gpol_v=gpol_v, keys=keys, ndim=ndim,
                                       expected_temperatures=expected_temperatures,
                                       expected_measurement_id=expected_measurement_id,
                                       cache_path=cache_path,
                                       expected_dtypes=expected_dtypes,
                                       expected_geometry=expected_geometry)
    if maps is None:
        reason = status.get("reason") or "unknown"
        status["cache_rejected_reason"] = reason
        status["accepted"] = False
        status["source"] = "live_capture"
        ctx.log(f"[warn] {purpose_id} 拒绝缓存（{reason}），改为现场重新采集")
    return maps, status
