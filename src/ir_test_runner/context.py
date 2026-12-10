"""Execution context, cancellation, late-callback guard, and simulated node handlers."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4


#: Monotonic clock callable (``time.monotonic`` by default; injectable in tests).
Clock = Callable[[], float]


def _default_clock() -> float:
    return time.monotonic()


class CriticalFaultError(RuntimeError):
    """关键故障：必须停止派发后续普通节点（``always`` 安全清理仍可执行）。

    Handlers raise this for safety-critical failures (e.g. a failed detector power-off
    fence) where continuing the flow would be unsafe. The engine records a ``FAILED``
    trace, marks the run as a critical fault and skips every remaining normal node.
    """


@dataclass(frozen=True)
class PauseState:
    """Point-in-time snapshot of cooperative pause (polled by the operator UI)."""

    requested: bool = False
    active: bool = False
    reason: str = ""


#: Prefix reserved for WS-1000 ``ProcessVarFuncCfgWidget`` system built-in variables.
SYSTEM_VAR_PREFIX = "$"


@dataclass(frozen=True)
class ExecutionTraceItem:
    ordinal: int
    node_id: str
    module_id: str
    name: str
    status: str  # COMPLETED | FAILED | SKIPPED | CANCELLED
    attempt_id: str
    params: dict[str, Any]
    outputs: dict[str, Any]
    error: str = ""
    duration_ms: float = 0.0


MANUAL_GATE_DECISIONS = ("pass", "retry", "skip", "fail", "cancel")


@dataclass(frozen=True)
class ManualGateState:
    """Point-in-time snapshot of one waiting manual gate (goal: operator panel)."""

    active: bool = False
    node_id: str = ""
    prompt: str = ""
    remaining_s: float = 0.0
    paused: bool = False
    attempt: int = 1


class ManualGateController:
    """Thread-safe hand-off between the headless engine and the operator UI (zero Qt).

    The run thread blocks in :meth:`wait_for_decision`; the UI thread polls
    :meth:`state` and answers with :meth:`submit` / :meth:`toggle_pause`. A decision is
    accepted only while a gate is active, so a stale click can never answer the next
    gate. Decisions are never synthesized here beyond the configured auto-pass timeout.
    """

    DECISIONS = MANUAL_GATE_DECISIONS
    POLL_INTERVAL_S = 0.02

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or _default_clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._active = False
        self._decision = ""
        self._node_id = ""
        self._prompt = ""
        self._remaining_s = 0.0
        self._paused = False
        self._attempt = 1

    @staticmethod
    def _normalize(decision: str) -> str:
        return str(decision or "").strip().lower()

    def submit(self, decision: str) -> bool:
        """Answer the waiting gate; returns False when no gate is waiting."""
        text = self._normalize(decision)
        if text not in self.DECISIONS:
            raise ValueError(f"未知的人工判定结果 {decision!r}，可选 {list(self.DECISIONS)}")
        with self._lock:
            if not self._active:
                return False
            self._decision = text
            self._wake.set()
            return True

    def toggle_pause(self) -> bool:
        """Pause/resume the countdown of the waiting gate; returns the new paused state."""
        with self._lock:
            if not self._active:
                return False
            self._paused = not self._paused
            self._wake.set()
            return self._paused

    def state(self) -> ManualGateState:
        """Thread-safe snapshot for the operator panel."""
        with self._lock:
            return ManualGateState(
                active=self._active,
                node_id=self._node_id,
                prompt=self._prompt,
                remaining_s=self._remaining_s,
                paused=self._paused,
                attempt=self._attempt,
            )

    def wait_for_decision(
        self,
        node_id: str,
        prompt: str,
        timeout_s: float,
        cancel_event: threading.Event | None,
        *,
        attempt: int = 1,
        allow_auto_pass: bool = True,
    ) -> str:
        """Activate one gate until a decision, cancellation, or the auto-pass timeout.

        ``timeout_s <= 0`` waits indefinitely. When the timeout expires and
        ``allow_auto_pass`` is False the gate stays open for an explicit decision.
        """
        timeout = max(0.0, float(timeout_s))
        with self._lock:
            self._active = True
            self._node_id = str(node_id)
            self._prompt = str(prompt)
            self._remaining_s = timeout
            self._paused = False
            self._attempt = max(1, int(attempt))
            self._decision = ""
            self._wake.clear()
        remaining = timeout
        last_tick = self._clock()
        try:
            while True:
                with self._lock:
                    decision = self._decision
                    paused = self._paused
                    self._wake.clear()
                if decision:
                    return decision
                if cancel_event is not None and cancel_event.is_set():
                    return "cancel"
                now = self._clock()
                if not paused and timeout > 0.0:
                    remaining = max(0.0, remaining - (now - last_tick))
                last_tick = now
                with self._lock:
                    self._remaining_s = remaining
                if timeout > 0.0 and not paused and remaining <= 0.0:
                    if allow_auto_pass:
                        return "pass"
                    # No auto-pass: hold the gate open for an explicit operator choice.
                    wait_s = self.POLL_INTERVAL_S
                elif paused or timeout <= 0.0:
                    wait_s = self.POLL_INTERVAL_S
                else:
                    wait_s = min(self.POLL_INTERVAL_S, remaining)
                self._wake.wait(wait_s)
        finally:
            with self._lock:
                self._active = False
                self._decision = ""
                self._paused = False
                self._remaining_s = 0.0
                self._wake.clear()


class RunContext:
    """Runtime execution context shared across flow nodes (zero Qt).

    ``vars`` stays a plain ``dict`` for full backward compatibility, but every access made
    through the helpers below (and every ``log``/``trace`` append) is serialized by a
    re-entrant lock, so concurrent ``flow.parallel`` branches cannot corrupt the shared
    state or duplicate trace ordinals.
    """

    #: WS-1000 system built-in variables (``$start_time`` / ``$elapsed_s`` / ...).
    SYSTEM_VAR_PREFIX = "$"

    #: Real-time poll interval for cooperative waits (only a safety net: cancel/resume/
    #: :meth:`wake` release every wait immediately).
    WAIT_POLL_INTERVAL_S = 0.05

    def __init__(
        self,
        initial_vars: dict[str, Any] | None = None,
        *,
        run_id: str | None = None,
        clock: Clock | None = None,
        control_owner: "RunContext | None" = None,
        pause_enabled: bool = True,
    ) -> None:
        self.run_id: str = run_id or f"run_{uuid4().hex[:8]}"
        self.vars: dict[str, Any] = dict(initial_vars or {})
        self.trace: list[ExecutionTraceItem] = []
        self.logs: list[str] = []
        self.prev_ok: bool = True
        self.active_attempt_id: str = ""
        self._finalized: bool = False
        self._cancel_event = threading.Event()
        #: Injectable monotonic clock: every timeout/elapsed calculation goes through it.
        self._clock: Clock = clock or _default_clock
        #: Wakes every cooperative wait (cancel, pause, resume, explicit :meth:`wake`).
        self._control_wake = threading.Event()
        self._pause_requested = False
        self._pause_active = False
        self._pause_reason = ""
        self._critical_fault = ""
        #: ``flow.parallel`` branch contexts share the parent's pause/critical state.
        self._control_owner: RunContext | None = control_owner
        #: Cooperative pause is serial-only: parallel branch contexts never park (the
        #: parent acknowledges the pause after the whole parallel node joins).
        self._pause_enabled = bool(pause_enabled)
        #: Set by a handler after it durably committed its rows; a cancel then keeps the
        #: already-committed outputs instead of rolling them back.
        self._commit_marker = False
        #: Re-entrant: guarded helpers may be called from inside another guarded block.
        self._lock = threading.RLock()
        self.manual_gate = ManualGateController(self._clock)

    # ------------------------------------------------------------------ 线程安全变量
    @property
    def lock(self) -> threading.RLock:
        """Re-entrant lock guarding ``vars`` / ``logs`` / ``trace``."""
        return self._lock

    @staticmethod
    def is_system_var(name: str) -> bool:
        """Return ``True`` for reserved WS-1000 system variables (``$``-prefixed)."""
        return str(name).startswith(SYSTEM_VAR_PREFIX)

    def set_var(self, name: str, value: Any) -> None:
        """Thread-safe single variable write."""
        with self._lock:
            self.vars[str(name)] = value

    def get_var(self, name: str, default: Any = None) -> Any:
        """Thread-safe single variable read."""
        with self._lock:
            return self.vars.get(str(name), default)

    def update_vars(self, mapping: Mapping[str, Any]) -> None:
        """Thread-safe bulk write (no clear); values are stored as given."""
        with self._lock:
            for key, value in dict(mapping).items():
                self.vars[str(key)] = value

    def replace_vars(self, mapping: Mapping[str, Any]) -> None:
        """Thread-safe full replacement of ``vars`` (used by cancel rollback)."""
        with self._lock:
            self.vars.clear()
            for key, value in dict(mapping).items():
                self.vars[str(key)] = value

    def snapshot_vars(self) -> dict[str, Any]:
        """Deep, thread-safe copy of ``vars`` (for rollback snapshots and scripts)."""
        with self._lock:
            return deepcopy(self.vars)

    def system_vars(self) -> dict[str, Any]:
        """Reserved ``$``-prefixed system variables only (deep copy)."""
        with self._lock:
            return {k: deepcopy(v) for k, v in self.vars.items() if self.is_system_var(k)}

    def user_vars(self) -> dict[str, Any]:
        """User data variables only, excluding the reserved system namespace."""
        with self._lock:
            return {k: deepcopy(v) for k, v in self.vars.items() if not self.is_system_var(k)}

    # ------------------------------------------------------------------ 日志/轨迹
    def log(self, msg: str) -> None:
        with self._lock:
            self.logs.append(msg)

    def append_trace(self, item: ExecutionTraceItem) -> ExecutionTraceItem:
        """Append a trace item under the lock, assigning a unique 1-based ordinal."""
        with self._lock:
            ordered = replace(item, ordinal=len(self.trace) + 1)
            self.trace.append(ordered)
            return ordered

    # ------------------------------------------------------------------ 时钟/协作等待
    @property
    def clock(self) -> Clock:
        """Injected monotonic clock callable (``time.monotonic`` by default)."""
        return self._clock

    def now(self) -> float:
        """Current monotonic time from the injected clock."""
        return self._clock()

    def wake(self) -> None:
        """Release any cooperative wait so it re-checks cancel/pause/clock immediately."""
        self._control_wake.set()

    def wait_ms(self, duration_ms: float, *, pause_interrupt: bool = False) -> bool:
        """Cooperative wait on the injected clock; ``False`` when the run was cancelled.

        Cancel and :meth:`wake` release the wait instantly, so a long countdown never has
        to poll the wall clock. With ``pause_interrupt=True`` an idle wait (next sampling
        slot / warm-up) returns immediately on a pause request so the caller can park at
        the next safe boundary; the monotonic clock itself is never frozen.
        """
        duration = max(0.0, float(duration_ms)) / 1000.0
        if duration <= 0.0:
            return not self.is_stopped()
        deadline = self._clock() + duration
        while True:
            if self.is_stopped():
                return False
            if pause_interrupt and self.is_pause_requested:
                return True
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                return True
            self._control_wake.wait(min(remaining, self.WAIT_POLL_INTERVAL_S))
            self._control_wake.clear()

    # ------------------------------------------------------------------ 已提交行标记
    def mark_committed(self) -> None:
        """Mark that this node durably committed its rows (cancel-safe outputs)."""
        self._commit_marker = True

    def clear_commit_marker(self) -> None:
        """Reset the per-node commit marker (engine calls it before each dispatch)."""
        self._commit_marker = False

    @property
    def has_committed(self) -> bool:
        """``True`` when the current node already committed durable rows."""
        return bool(self._commit_marker)

    # ------------------------------------------------------------------ 协作暂停
    def request_pause(self, reason: str = "") -> bool:
        """Request a cooperative pause; honoured at the next safe boundary only."""
        owner = self._control_owner
        if owner is not None:
            return owner.request_pause(reason)
        with self._lock:
            if self._finalized or self.is_stopped():
                return False
            self._pause_requested = True
            if reason:
                self._pause_reason = str(reason)
        self._control_wake.set()
        return True

    def resume(self) -> bool:
        """Release a pending/active pause; returns ``True`` when something was paused."""
        owner = self._control_owner
        if owner is not None:
            return owner.resume()
        with self._lock:
            was_paused = self._pause_requested or self._pause_active
            self._pause_requested = False
            self._pause_active = False
            self._pause_reason = ""
        self._control_wake.set()
        return was_paused

    @property
    def is_pause_requested(self) -> bool:
        owner = self._control_owner
        if owner is not None:
            return owner.is_pause_requested
        with self._lock:
            return self._pause_requested

    @property
    def is_paused(self) -> bool:
        owner = self._control_owner
        if owner is not None:
            return owner.is_paused
        with self._lock:
            return self._pause_active

    def pause_state(self) -> PauseState:
        """Thread-safe pause snapshot for the operator UI."""
        owner = self._control_owner
        if owner is not None:
            return owner.pause_state()
        with self._lock:
            return PauseState(
                requested=self._pause_requested,
                active=self._pause_active,
                reason=self._pause_reason,
            )

    def wait_while_paused(self) -> bool:
        """Block at a **safe boundary** until resumed; ``False`` means cancelled.

        Cancellation always wins: a cancel request releases the pause immediately and
        returns ``False``. Handlers must call this only between device operations (never
        in the middle of a write/acquisition) so a pause can never leave hardware in an
        inconsistent state.
        """
        owner = self._control_owner
        if not self._pause_enabled:
            # Parallel branch: finish the device operation and let the parent acknowledge
            # the pause only after the whole parallel node has joined.
            return not self.is_stopped()
        if owner is not None:
            return owner.wait_while_paused()
        while True:
            with self._lock:
                if self.is_stopped():
                    self._pause_active = False
                    return False
                if not self._pause_requested:
                    self._pause_active = False
                    return True
                self._pause_active = True
                self._control_wake.clear()
            self._control_wake.wait(self.WAIT_POLL_INTERVAL_S)

    # ------------------------------------------------------------------ 取消/关键故障
    def request_cancel(self) -> None:
        """Cooperative cancel; always wins over a pending/active pause."""
        self._cancel_event.set()
        self._control_wake.set()

    def is_stopped(self) -> bool:
        return self._cancel_event.is_set()

    def stop_critical(self, reason: str) -> None:
        """Stop the run for a safety-critical fault (run ends ``FAILED``, not cancelled)."""
        owner = self._control_owner
        if owner is not None:
            owner.stop_critical(reason)
            return
        with self._lock:
            self._critical_fault = str(reason or "关键故障")
        self.request_cancel()

    @property
    def critical_fault(self) -> str:
        """Non-empty reason when a critical fault stopped the run."""
        owner = self._control_owner
        if owner is not None:
            return owner.critical_fault
        with self._lock:
            return self._critical_fault

    @property
    def is_critical_fault(self) -> bool:
        return bool(self.critical_fault)

    @property
    def cancel_event(self) -> threading.Event:
        """Cooperative cancellation event shared with manual gates and long waits."""
        return self._cancel_event

    @property
    def is_finalized(self) -> bool:
        return self._finalized

    def finalize(self) -> None:
        self._finalized = True
        self.active_attempt_id = ""
        self._pause_requested = False
        self._pause_active = False
        self._pause_reason = ""
        self._control_wake.set()

    def accept_callback(self, run_id: str, attempt_id: str) -> bool:
        """Reject stale/late callbacks from previous runs, cancelled runs, or finalized contexts."""
        return (
            not self._finalized
            and not self.is_stopped()
            and run_id == self.run_id
            and bool(attempt_id)
            and attempt_id == self.active_attempt_id
        )


NodeHandler = Callable[[RunContext, dict[str, Any]], dict[str, Any]]


def default_simulated_handlers() -> dict[str, NodeHandler]:
    """Provide deterministic simulated handlers for the 6 core IR bench modules + countdown."""

    def _comm(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        return {"connected": True, "resource_id": params.get("resource_id", "")}

    def _power(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(params.get("enabled", True))
        return {"output_enabled": enabled, "voltage_v": 12.0 if enabled else 0.0, "current_a": 0.45 if enabled else 0.0}

    def _detector(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        return {"ack_ok": True, "integration_us": int(params.get("integration_us", 5000))}

    def _blackbody(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        target = float(params.get("target_c", 25.0))
        return {"actual_c": target, "stable": True}

    def _capture(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        frames = int(params.get("frames", 100))
        return {"batch_ref": f"sim_batch_{frames}f", "frames": frames}

    def _noise3d(_ctx: RunContext, _params: dict[str, Any]) -> dict[str, Any]:
        return {"mean_dn": 3250.5, "noise3d_total": 1.42}

    def _countdown(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        ms = max(0, int(params.get("duration_ms", 0)))
        started = ctx.now()
        deadline = started + ms / 1000.0
        cancelled = False
        paused = False
        while True:
            if ctx.is_stopped():
                cancelled = True
                break
            if ctx.is_pause_requested:
                paused = True
                if not ctx.wait_while_paused():
                    cancelled = True
                    break
                continue
            remaining = deadline - ctx.now()
            if remaining <= 0.0:
                break
            if not ctx.wait_ms(remaining * 1000.0, pause_interrupt=True):
                cancelled = True
                break
        elapsed_ms = max(0, int(round((ctx.now() - started) * 1000.0)))
        return {
            "waited_ms": min(ms, elapsed_ms) if cancelled else ms,
            "requested_ms": ms,
            "elapsed_ms": elapsed_ms,
            "cancelled": bool(cancelled),
            "paused": bool(paused),
            "interrupted_by_pause": bool(paused),
        }

    return {
        "comm.connect": _comm,
        "power.set_output": _power,
        "detector.init": _detector,
        "blackbody.wait_stable": _blackbody,
        "capture.acquire": _capture,
        "analysis.noise3d": _noise3d,
        "flow.countdown": _countdown,
    }
