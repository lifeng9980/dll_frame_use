"""Execution context, cancellation, late-callback guard, and simulated node handlers."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4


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

    def __init__(self) -> None:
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
        last_tick = time.monotonic()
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
                now = time.monotonic()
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

    def __init__(self, initial_vars: dict[str, Any] | None = None, *, run_id: str | None = None) -> None:
        self.run_id: str = run_id or f"run_{uuid4().hex[:8]}"
        self.vars: dict[str, Any] = dict(initial_vars or {})
        self.trace: list[ExecutionTraceItem] = []
        self.logs: list[str] = []
        self.prev_ok: bool = True
        self.active_attempt_id: str = ""
        self._finalized: bool = False
        self._cancel_event = threading.Event()
        #: Re-entrant: guarded helpers may be called from inside another guarded block.
        self._lock = threading.RLock()
        self.manual_gate = ManualGateController()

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

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def is_stopped(self) -> bool:
        return self._cancel_event.is_set()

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
        if ms > 0 and not ctx.is_stopped():
            time.sleep(min(ms, 50) / 1000.0)
        return {"waited_ms": ms}

    return {
        "comm.connect": _comm,
        "power.set_output": _power,
        "detector.init": _detector,
        "blackbody.wait_stable": _blackbody,
        "capture.acquire": _capture,
        "analysis.noise3d": _noise3d,
        "flow.countdown": _countdown,
    }
