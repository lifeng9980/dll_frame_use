"""Execution lifecycle: controlled power on/off, cancellation and explicit restart points.

Extracted verbatim from ``purposes.common`` (behaviour, ordering and error semantics unchanged).
Dependency direction: ``purposes.common -> purposes.execution``; this module never imports
``purposes.common``.  It only uses the purpose ``ctx`` duck-typed interface (``ctx.station`` /
``ctx.output`` / ``ctx.power`` / ``ctx.audit`` / ``ctx.cancel_event`` / ``ctx.log`` ...) and the
guarded ``Station`` power action -- there is no second hardware path and no engine of its own.

Deliberately *not* moved here: ``execute_purpose`` and ``retest_purpose``.  They orchestrate the
purpose artifacts/status/state and the policy hooks (``measurement_class`` /
``purpose_blackbody_dependency``) that live in ``common``; moving them would force a
``common <-> execution`` cycle or a callback adapter for a single call site.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

from powers import check_power_off_reading
from station_core import PurposeCancelledError

from purposes.artifacts import _json_default, utc_now

RESTART_HISTORY_LIMIT = 20


POWER_ON_I_DETECTOR_A = 0.01


POWER_ON_I_COOLER_A = 0.1


POWER_OFF_I_DETECTOR_A = 0.01


POWER_OFF_I_COOLER_A = 0.1


COOLER_ON_WAIT_S = 2.0


COOLER_OFF_WAIT_S = 1.0


DETECTOR_OFF_RETRIES = 2


COOLER_OFF_RETRIES = 2


POWER_ON_RETRIES = 2


def _wait_or_cancel(cancel_event, seconds):
    """Cancellable wait: raise :class:`PurposeCancelledError` as soon as the event is set."""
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


def check_cancelled(cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        raise PurposeCancelledError("操作员已取消当前目的")


def evaluate_power_on(reading, threshold_a):
    current = float(reading.get("current") or 0.0)
    ok = bool(reading.get("enabled")) and current > float(threshold_a)
    return {"phase": "on", "enabled": bool(reading.get("enabled")), "current_a": current,
            "threshold_a": float(threshold_a), "passed": ok}


def evaluate_power_off(reading, threshold_a):
    """Strict off criterion: explicit ``enabled is False`` AND finite ``abs(current) <= threshold``."""
    passed, reason, current = check_power_off_reading(reading, threshold_a)
    return {"phase": "off",
            "enabled": reading.get("enabled") if isinstance(reading, dict) else None,
            "current_a": current,
            "threshold_a": float(threshold_a),
            "reason": reason,
            "passed": bool(passed)}


def _record(audit, action, role, detail, ok):
    entry = {"timestamp_utc": utc_now(), "action": action, "role": role, "detail": detail, "ok": bool(ok)}
    audit.append(entry)
    return entry


def _residual_current(reading):
    """Measured current magnitude, or ``None`` when the reading cannot prove the channel is off."""
    value = (reading or {}).get("current")
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _wait_step(ctx, seconds, *, cancellable=True):
    """Interruptible wait for the power-cycle engine (never interruptible in the safe-off)."""
    if not seconds:
        return
    if not cancellable:
        time.sleep(float(seconds))
        return
    _wait_or_cancel(getattr(ctx, "cancel_event", None), seconds)


def _safe_off(ctx, role, *, threshold, wait_s, retries, audit, cancellable=True):
    """Strict per-role OFF with retries/readback, delegating the *action* to the station.

    ``Station.power_off_action`` owns the single controlled OFF: shared rails are retired through
    their Hub lease and the cooler can only be touched after a proven detector OFF.  The loop here
    keeps the historical audit trail (``read_before_off`` / ``safe_off_cmd`` / ``safe_off``), the
    residual-current threshold and the retry policy.
    """
    check = None
    action_error = None
    for _attempt in range(1, int(retries) + 2):
        force_off = False
        try:
            reading = ctx.power(role)
        except Exception as exc:
            _record(audit, "read_before_off", role, f"读取失败: {exc}", False)
            ctx.log(f"[warn] 读取 {role} 状态失败，仍执行断电: {exc}")
            reading = {}
            force_off = True
        residual = _residual_current(reading)
        # F03: a rail can read OFF (credible residual) and still hold software authority.  The lease
        # must be retired too, otherwise the dependent rail is blocked by our own stale authority.
        lease_held = bool(getattr(ctx.station, "power_lease_held", lambda _r: False)(role))
        # An earlier attempt that raised leaves an *unproven* acquire/retire state: the next attempt
        # must perform the action again.  A pure readback (locally no lease, rail reads OFF) can
        # never resolve it -- the Hub may still hold a lease this client lost track of.
        if (force_off or reading.get("enabled") or residual is None
                or abs(residual) > float(threshold) or lease_held or action_error is not None):
            try:
                action = ctx.station.power_off_action(role, force=True, threshold=threshold)
            except Exception as exc:
                # An OFF action that raised is *unproven*: a rail that later reads 0 A must not turn
                # the failure into a success.  Retry the **action** (never accept a readback-only
                # pass), and propagate the error when no retry is left.
                _record(audit, "safe_off_cmd", role, f"断电命令失败: {exc}", False)
                action_error = str(exc) or type(exc).__name__
                check = None
                continue
            else:
                if action.get("action") == "lease_retired":
                    # Two independent facts: the lease was retired (software authority gone) and the
                    # physical OFF still has to pass its own current threshold.  Never synthesize a
                    # "passed" OFF proof from the retirement alone.
                    verified = action.get("verified") or {
                        "phase": "off", "passed": False, "verified_by": action.get("verified_by"),
                        "threshold_a": float(threshold), "reason": "no_off_readback_after_retire"}
                    _record(audit, "safe_off", role,
                            json.dumps({**verified, "action": action["action"],
                                        "lease_retired": True}, ensure_ascii=False,
                                       default=_json_default), bool(verified.get("passed")))
                    if verified.get("passed"):
                        return verified
                    action_error = action_error or "lease_retired_without_verified_off"
                    check = None
                    continue
            if wait_s:
                _wait_step(ctx, wait_s, cancellable=cancellable)
        try:
            check = evaluate_power_off(ctx.power(role), threshold)
        except Exception as exc:
            _record(audit, "safe_off", role, f"回读失败: {exc}", False)
            check = None
            continue
        _record(audit, "safe_off", role, json.dumps(check, ensure_ascii=False), check["passed"])
        if check["passed"]:
            if action_error is not None:
                # The action only succeeded after an earlier failure: keep the trace, but this
                # attempt really did perform (and verify) the OFF.
                _record(audit, "safe_off_recovered", role,
                        json.dumps({"previous_error": action_error}, ensure_ascii=False),
                        True)
            return check
    detail = json.dumps(check, ensure_ascii=False) if check is not None else "无有效断电回读"
    if action_error is not None:
        detail = f"{detail}; 动作异常: {action_error}"
    raise RuntimeError(f"{role} 关断未通过电流门槛: {detail}")


def _safe_on(ctx, role, *, threshold, wait_s, retries, audit, cancellable=True):
    for _attempt in range(1, int(retries) + 2):
        ctx.output(role, True)
        if wait_s:
            _wait_step(ctx, wait_s, cancellable=cancellable)
        check = evaluate_power_on(ctx.power(role), threshold)
        _record(audit, "safe_on", role, json.dumps(check, ensure_ascii=False), check["passed"])
        if check["passed"]:
            return check
    raise RuntimeError(f"{role} 上电未通过电流门槛: {json.dumps(check, ensure_ascii=False)}")


def _verify_reuse_power(ctx, *, skip_detector_on_initially=False):
    """Prove the reused rails are really ON before a ``require_power_cycle=False`` retest.

    This verifies the *live ON state* (plus a finite current when the rail reports one) instead of
    requiring the initial inrush threshold used by the regular power-on phase: a rail powered for
    hours legitimately draws far less than the cold-start threshold.

    Mode-appropriate evidence:
    * unbound ``manual`` rail -> fresh operator attestation (``source == "manual"``, fresh,
      ``enabled is True``);
    * ``managed`` / ``attach`` / bound ``manual`` -> live readback with ``enabled is True``.
    """
    roles = ctx.config.get("roles") or {}
    if not roles:  # no role topology configured: nothing to prove
        return True
    audit = ctx.audit
    for role, required in (("cooler_power", True),
                           ("detector_power", not skip_detector_on_initially)):
        if not required:
            continue
        if role not in roles:
            raise RuntimeError(
                f"reuse_power_state 需要 {role} 角色保持上电，工位配置缺少该角色，拒绝保电重测")
        # One shared implementation with ``Station.run()``'s power precheck: mode-appropriate live
        # evidence (fresh manual attestation / live readback).  No inrush threshold is applied.
        try:
            reading = ctx.station.verify_power_on(role, check_rating=False)
        except Exception as exc:
            _record(audit, "verify_reuse_power", role, str(exc), False)
            raise
        enabled = bool((reading or {}).get("enabled"))
        ok = bool(reading is not None and enabled)
        _record(audit, "verify_reuse_power", role,
                json.dumps({"reading": reading}, ensure_ascii=False, default=_json_default), ok)
        if not ok:
            raise RuntimeError(
                f"reuse_power_state 要求 {role} 保持上电（实测 enabled={enabled}），"
                "拒绝在未知供电状态下重测")
    return True


def _strict_off(ctx, audit):
    """Existing strict detector->cooler OFF (fail-closed). Returns ``cleanup_error`` or ``None``."""
    try:
        _safe_off(ctx, "detector_power", threshold=POWER_OFF_I_DETECTOR_A, wait_s=0.0,
                  retries=DETECTOR_OFF_RETRIES, audit=audit, cancellable=False)
    except Exception as exc:
        _record(audit, "safe_off_blocked", "cooler_power",
                "detector_power 断电校验失败，保持 cooler_power 运行", False)
        return exc
    try:
        _safe_off(ctx, "cooler_power", threshold=POWER_OFF_I_COOLER_A, wait_s=COOLER_OFF_WAIT_S,
                  retries=COOLER_OFF_RETRIES, audit=audit, cancellable=False)
    except Exception as exc:
        _record(audit, "safe_off", "cooler_power", f"失败: {exc}", False)
        return exc
    return None


def _write_uncertain_evidence(ctx):
    """Structured Station evidence: this session produced an unresolved register write."""
    try:
        return bool(getattr(ctx.station, "write_uncertain", False))
    except Exception:
        return False


def _authorized_direct_dual_rails(ctx):
    """Ask the Station (single authority) whether this client may OFF the two target rails."""
    checker = getattr(ctx.station, "software_off_authorized", None)
    if not callable(checker):
        return False
    try:
        verdict = checker("detector_power", "cooler_power")
    except Exception:
        return False
    return bool(isinstance(verdict, dict) and verdict.get("authorized"))


def _propagate_cleanup(ctx, cleanup_error, body_error):
    """Single place that turns a failed safe-off into the propagated error (both OFF paths)."""
    if cleanup_error is None:
        return
    ctx.cleanup_error = f"{type(cleanup_error).__name__}: {cleanup_error}"
    try:
        cleanup_error.cleanup_error = ctx.cleanup_error
    except AttributeError:  # pragma: no cover - exotic exception types
        pass
    if body_error is None:
        # A failed power-off must never be reported as a successful purpose run.
        raise cleanup_error
    if isinstance(body_error, PurposeCancelledError):
        # Cleanup failure ALWAYS has precedence over cancellation.
        escalated = RuntimeError(
            "目的已取消，但安全断电失败（电源状态未证实）: " + ctx.cleanup_error)
        escalated.cleanup_error = ctx.cleanup_error
        escalated.cancelled = True
        raise escalated from cleanup_error
    try:
        body_error.cleanup_error = ctx.cleanup_error
    except AttributeError:  # pragma: no cover - exotic exception types
        pass


def run_with_power_cycle(ctx, body, *, skip_detector_on_initially=False, power_off_only=False,
                         cooler_wait_s=None, reuse_power_state=False, power_off_on_exit=None,
                         healthy_reacquire=False):
    """Strict lifecycle: pre-off -> safe on -> init -> body -> finally safe off (detector before cooler).

    ``reuse_power_state=True`` is used by :func:`retest_purpose` for a ``RestartPoint`` that declares
    ``require_power_cycle=False``: the current power state is kept, but the detector link is closed
    and the full initialisation sequence is replayed so no register write is assumed reversible.

    ``power_off_on_exit`` defaults to ``not reuse_power_state``: a normal run always cuts both
    supplies in the ``finally`` block, while a power-preserving retest leaves a healthy, powered
    and connected detector running.  Pass ``power_off_on_exit=True`` to force the strict safe-off
    after a reuse run, or ``False`` to keep the supplies up after a regular run.
    """
    audit = ctx.audit
    if reuse_power_state and power_off_only:
        raise ValueError(
            "reuse_power_state=True 与 power_off_only=True 互斥：保电重测不能以关断收尾为目标")
    # Station-wide, owner-aware preflight BEFORE prepare()/close_detector()/any power command: a
    # paused, isolated or write_uncertain session must never touch the bench, and once a measurement
    # owns the station only its thread may continue.  ``power_off_only`` (maintenance shutdown) is
    # the single exemption for ``write_uncertain``: an unresolved register write must not block an
    # ordered power-off, and the exemption does not extend to any runtime write.
    ctx.station.assert_controllable("purpose", check_write_uncertain=not power_off_only)
    if healthy_reacquire and (power_off_only or not reuse_power_state):
        raise ValueError("healthy_reacquire 只能用于保电重测（reuse_power_state=True）")
    ctx.cleanup_error = None
    body_error = None
    lifecycle_entered = False
    cooler_wait_s = COOLER_ON_WAIT_S if cooler_wait_s is None else float(cooler_wait_s)
    if power_off_on_exit is None:
        power_off_on_exit = not reuse_power_state
    power_off_on_exit = bool(power_off_on_exit)
    try:
        if healthy_reacquire:
            # Same-run evidence the Station cannot know: DUT identity and detector profile must be the
            # committed ones (no borrowing of an ownership epoch).  Checked before any provider write.
            state_dut = ctx.state.get("dut_id")
            if getattr(ctx, "dut_id", None) is not None and state_dut is not None                     and str(state_dut) != str(ctx.dut_id):
                raise RuntimeError(
                    f"无法证明健康保电会话（state.dut_id={state_dut} 与本次 {ctx.dut_id} 不一致），"
                    "拒绝 Reacquire；请走受控恢复/正常上下电路径")
            health = ctx.station.power_session_health(
                expected_profile_hash=getattr(ctx, "profile_hash", None),
                expected_dut_id=getattr(ctx, "dut_id", None))
            _record(audit, "reacquire_health", None,
                    json.dumps(health, ensure_ascii=False, default=_json_default),
                    bool(health.get("healthy")))
            if not health.get("healthy"):
                raise RuntimeError(
                    f"无法证明健康保电会话（{health.get('reason')}），拒绝 Reacquire；"
                    "请走受控恢复/正常上下电路径")
            # Only now does the run take over the teardown obligation; a refused precheck above has no
            # hardware side effect at all (no close, no OFF).
            lifecycle_entered = True
        else:
            # The normal lifecycle owns the strict safe-off from this point (unchanged semantics).
            lifecycle_entered = True
        if not healthy_reacquire:
            # A healthy reacquire must not touch instrument configuration (prepare may write limits).
            prepare = getattr(ctx.provider, "prepare", None)
            if callable(prepare):
                prepare(ctx)
        if healthy_reacquire:
            # Proven healthy before any provider write: keep power/links, rebuild conditions only.
            _record(audit, "reacquire_conditions", None, "只重建明示测量条件，保持供电与连接", True)
        else:
            ctx.close_detector()
            _record(audit, "close_detector", None, "释放探测器串口与 FX3", True)
        if reuse_power_state:
            _record(audit, "reuse_power_state", None, "保持当前供电，按 RestartPoint 重放前置条件", True)
            # Never cycle OFF/ON on entry: only prove the reused state is really ON.
            _verify_reuse_power(ctx, skip_detector_on_initially=skip_detector_on_initially)
            ctx.check_cancelled()
            if healthy_reacquire:
                # The session is already healthy and fully initialised: no re-init here.
                _record(audit, "reacquire_skip_init", None, "复用现有初始化证据，不重复全量初始化", True)
            elif not skip_detector_on_initially:
                ctx.initialize()
        else:
            ctx.check_cancelled()
            _safe_off(ctx, "detector_power", threshold=POWER_OFF_I_DETECTOR_A, wait_s=0.0,
                      retries=DETECTOR_OFF_RETRIES, audit=audit)
            _safe_off(ctx, "cooler_power", threshold=POWER_OFF_I_COOLER_A, wait_s=COOLER_OFF_WAIT_S,
                      retries=COOLER_OFF_RETRIES, audit=audit)
            if not power_off_only:
                # No rail may be energized after a cancel: check before every ON command.
                ctx.check_cancelled()
                _safe_on(ctx, "cooler_power", threshold=POWER_ON_I_COOLER_A, wait_s=cooler_wait_s,
                         retries=POWER_ON_RETRIES, audit=audit)
                if not skip_detector_on_initially:
                    ctx.check_cancelled()
                    _safe_on(ctx, "detector_power", threshold=POWER_ON_I_DETECTOR_A, wait_s=0.0,
                             retries=POWER_ON_RETRIES, audit=audit)
                    ctx.check_cancelled()
                    wait_s = float(ctx.config.get("detector_boot_wait_sec", 0) or 0)
                    if wait_s > 0:
                        _record(audit, "detector_boot_wait", "detector_power", f"等待 {wait_s}s", True)
                        _wait_or_cancel(getattr(ctx, "cancel_event", None), wait_s)
                    ctx.check_cancelled()
                    ctx.initialize()
                    note_dut = getattr(ctx.station, "note_session_dut", None)
                    if callable(note_dut):
                        note_dut(getattr(ctx, "dut_id", None))
        ctx.check_cancelled()
        result = body()
        # A swallowed hardware failure must not become a successful measurement: an unresolved
        # register write is refused *before* the commit (diagnostics are still archived).
        if getattr(ctx.station, "write_uncertain", False):
            raise RuntimeError(
                "本次测量产生了未确认的寄存器写入 (write_uncertain)，拒绝提交成功结果；"
                "诊断已保留，请按受控恢复流程处理")
        # Atomic success commitment (Station short lock): a stop accepted anywhere up to this
        # instant cancels the run instead of archiving ok; a later stop is refused.
        ctx.commit_measurement()
        return result
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        if lifecycle_entered:
            # From here on this is the safe teardown: late cancel requests are refused, while the
            # owner keeps control of the ordered power-off.
            ctx.mark_teardown()
            cleanup_error = None
            if power_off_on_exit:
                try:
                    ctx.close_detector()
                    _record(audit, "close_detector", None, "收尾释放探测器串口与 FX3", True)
                except Exception as exc:  # pragma: no cover
                    _record(audit, "close_detector", None, f"失败: {exc}", False)
                # Never cancellable: a pending cancel must not skip the strict safe-off.
                cleanup_error = _strict_off(ctx, audit)
                _propagate_cleanup(ctx, cleanup_error, body_error)
            else:
                recover_off = (healthy_reacquire and _write_uncertain_evidence(ctx))
                if recover_off and not _authorized_direct_dual_rails(ctx):
                    # Unknown authority (shared/manual/attach): never re-acquire leases or guess OFF.
                    _record(audit, "recover_off_skipped", None,
                            "写状态不确定，但供电通道非软件管理直连双轨：只记录审计并要求人工恢复", False)
                    recover_off = False
                if recover_off:
                    _record(audit, "recover_off_after_write_uncertain", None,
                            "保电重采产生写不确定：复用既有 detector→cooler 安全 OFF（不上电）", True)
                    cleanup_error = _strict_off(ctx, audit)
                    _propagate_cleanup(ctx, cleanup_error, body_error)
                else:
                    # Power-preserving exit: no OFF command may be issued here.
                    _record(audit, "preserve_power_on_exit", None,
                            "保持 detector_power / cooler_power 上电，不执行上下电收尾", True)
                if body_error is not None:
                    # Only a failed body closes the detector link; a clean exit keeps it healthy.
                    try:
                        ctx.close_detector()
                        _record(audit, "close_detector", None, "异常收尾释放探测器串口与 FX3", True)
                    except Exception as exc:  # pragma: no cover
                        _record(audit, "close_detector", None, f"失败: {exc}", False)


@dataclass
class RestartPoint:
    """Explicit description of where a purpose must be re-entered from after a failure.

    A restart point never assumes that hardware state can be rolled back: it declares every
    precondition (power state, blackbody target, GPOL bias, integration/frame timing) that must be
    re-applied from scratch before the retest captures anything.
    """

    purpose_id: str
    step_name: str
    reason: str
    blackbody_c: float | None = None
    gpol_v: float | None = None
    integration_us: int | None = None
    frame_hz: int | None = None
    require_power_cycle: bool = True
    notes: str | None = None
    settings: dict = field(default_factory=dict)
    #: Optional single-point checkpoint (currently only 20.0 °C for P07).  ``None`` = full run.
    temperature_c: float | None = None

    created_utc: str = field(default_factory=utc_now)

    def __post_init__(self):
        for name in ("purpose_id", "step_name", "reason"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"RestartPoint.{name} 必须为非空字符串，当前为 {value!r}")
        if not isinstance(self.require_power_cycle, bool):
            raise ValueError(f"RestartPoint.require_power_cycle 必须为布尔值，当前为 {self.require_power_cycle!r}")
        for name in ("blackbody_c", "gpol_v"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"RestartPoint.{name} 必须为有限数值，当前为 {value!r}")
            setattr(self, name, float(value))
        for name in ("integration_us", "frame_hz"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"RestartPoint.{name} 必须为正整数，当前为 {value!r}")
        if (self.integration_us is None) != (self.frame_hz is None):
            raise ValueError("RestartPoint 重放 timing 需要同时声明 integration_us 与 frame_hz")
        if self.settings is None:
            self.settings = {}
        if not isinstance(self.settings, dict):
            raise ValueError("RestartPoint.settings 必须为对象")
        checkpoint = self.temperature_c
        if checkpoint is None:
            return
        if self.purpose_id != "p07":
            raise ValueError(f"单点检查点恢复只支持 p07，实际为 {self.purpose_id!r}")
        if isinstance(checkpoint, bool) or not isinstance(checkpoint, float):
            raise ValueError(f"检查点温度必须为 float，实际为 {checkpoint!r}")
        if not math.isfinite(checkpoint):
            raise ValueError(f"检查点温度必须为有限数值，实际为 {checkpoint!r}")
        if checkpoint != 20.0:
            raise ValueError(f"p07 只支持 20.0 °C 检查点恢复，实际请求 {checkpoint!r}")
        if self.require_power_cycle:
            raise ValueError("20 °C 检查点恢复必须是保电重测（require_power_cycle=False）")
        if self.blackbody_c is not None and self.blackbody_c != checkpoint:
            raise ValueError(
                f"显式 blackbody_c={self.blackbody_c!r} 与检查点 {checkpoint} 矛盾")
        if self.settings:
            raise ValueError("20 °C 检查点恢复不接受额外 settings（测点条件由 P07 统一设置）")
        if self.notes is not None and not isinstance(self.notes, str):
            raise ValueError("RestartPoint.notes 必须为字符串或 None")
        if not isinstance(self.created_utc, str) or not self.created_utc.strip():
            raise ValueError("RestartPoint.created_utc 必须为 ISO 时间字符串")

    def to_dict(self):
        return {
            "purpose_id": self.purpose_id,
            "step_name": self.step_name,
            "reason": self.reason,
            "blackbody_c": self.blackbody_c,
            "gpol_v": self.gpol_v,
            "integration_us": self.integration_us,
            "frame_hz": self.frame_hz,
            "require_power_cycle": self.require_power_cycle,
            "notes": self.notes,
            "settings": dict(self.settings),
            "temperature_c": self.temperature_c,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict):
            raise ValueError("RestartPoint 必须为对象")
        known = {"purpose_id", "step_name", "reason", "blackbody_c", "gpol_v", "integration_us",
                 "frame_hz", "require_power_cycle", "notes", "settings", "temperature_c",
                 "created_utc"}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"RestartPoint 存在未知字段: {', '.join(unknown)}")
        return cls(**raw)


def _as_restart_point(value):
    return value if isinstance(value, RestartPoint) else RestartPoint.from_dict(value)


def apply_restart_point(ctx, restart_point, *, blackbody_timeout_s=None):
    """Re-apply every precondition declared by ``restart_point`` (never assume reversibility)."""
    rp = _as_restart_point(restart_point)
    audit = ctx.audit
    applied = []
    if rp.blackbody_c is not None:
        reading = ctx.set_blackbody(float(rp.blackbody_c))
        _record(audit, "restart_blackbody_set", "blackbody",
                json.dumps({"target_c": float(rp.blackbody_c), "reading": reading}, ensure_ascii=False,
                           default=_json_default), True)
        timeout_s = float(blackbody_timeout_s if blackbody_timeout_s is not None
                          else ctx.config.get("blackbody_settle_timeout_s", 600.0))
        stable = ctx.wait_blackbody(float(rp.blackbody_c), timeout_s=timeout_s)
        passed = bool(stable.get("passed"))
        _record(audit, "restart_blackbody_stable", "blackbody",
                json.dumps(stable, ensure_ascii=False, default=_json_default), passed)
        if not passed:
            raise RuntimeError(f"重启点黑体 {rp.blackbody_c:.3f} °C 未达稳，拒绝重测采集")
        applied.append({"action": "blackbody", "target_c": float(rp.blackbody_c),
                        "actual_c": reading.get("actual_c") if isinstance(reading, dict) else None,
                        "tolerance_c": stable.get("tolerance_c")})
    if rp.gpol_v is not None:
        ctx.set_gpol(float(rp.gpol_v))
        _record(audit, "restart_gpol", "detector", f"GPOL -> {rp.gpol_v:.4f} V", True)
        applied.append({"action": "gpol", "gpol_v": float(rp.gpol_v)})
    if rp.integration_us is not None and rp.frame_hz is not None:
        ctx.apply_timing(int(rp.integration_us), int(rp.frame_hz), settings=rp.settings)
        detail = {"integration_us": int(rp.integration_us), "frame_hz": int(rp.frame_hz),
                  "settings": dict(rp.settings)}
        _record(audit, "restart_timing", "detector", json.dumps(detail, ensure_ascii=False), True)
        applied.append({"action": "timing", **detail})
    elif rp.integration_us is not None or rp.frame_hz is not None:
        raise ValueError("RestartPoint 重放 timing 需要同时声明 integration_us 与 frame_hz")
    return applied


safe_power_on = _safe_on
