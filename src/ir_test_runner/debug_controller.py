"""Zero-Qt interactive step / breakpoint controller for the WS-1000 process debugger.

Python re-framing of the decompiled ``shared.dll`` ``ProcessDebugDlg::GetExecState``
state protocol.  The C++ dialog polls a running worker and reports one of four node
states while optionally halting the worker on a breakpoint or in single-step mode; here
the same contract is expressed as a small, testable, **Qt-free** controller that any
caller (Qt dialog, headless CLI, MCP tool, unit test) can drive.

Protocol
--------
``on_before_node`` (worker thread, before a node runs)
    1. state ``执行中`` for the node + the current variable snapshot;
    2. if cancelled -> returns ``False`` immediately (the worker must abort);
    3. if ``single_step`` is enabled **or** ``node_id`` is a breakpoint -> ``paused``
       becomes ``True``, listeners get ``断点暂停`` / ``单步暂停``, and the worker blocks on
       :attr:`_step_event` until :meth:`step_next`, :meth:`continue_run` or
       :meth:`cancel` releases it;
    4. returns ``True`` when the node may run.

``on_after_node`` (worker thread, after a node ran)
    state ``成功`` / ``失败`` / ``不执行`` (plus any alias such as ``success`` /
    ``failed`` / ``skipped``) and the updated variable snapshot.

Guarantees
----------
* **No hard dependency on Qt** — importing this module must never load ``PySide6``,
  ``silx`` or the GUI packages (tests assert this in a subprocess).
* **Thread-safe** — one :class:`threading.RLock` guards the mutable state and one
  :class:`threading.Event` carries the "release one step" permit.
* **No deadlock** — ``cancel()`` always releases a blocked worker, and a stale permit
  can never silently skip a *future* pause (each pause clears the permit first).
* **Callbacks never break the worker** — a raising listener is swallowed so a Qt slot
  or logging hook can never wedge the run.
"""
from __future__ import annotations

from collections import deque

import threading
from typing import Any, Callable

__all__ = [
    "DebugController",
    "EVENT_PAUSED",
    "EVENT_STATE",
    "EVENT_VARS",
    "PAUSE_BREAKPOINT",
    "PAUSE_SINGLE_STEP",
    "STATE_EXECUTING",
    "STATE_FAILED",
    "STATE_PENDING",
    "STATE_SKIPPED",
    "STATE_SUCCEEDED",
    "normalize_state",
]

#: Node states reported by the C++ ``ProcessDebugDlg`` (``wsrunner_zh.qm`` originals).
STATE_PENDING = "待执行"
STATE_EXECUTING = "执行中"
STATE_SUCCEEDED = "成功"
STATE_FAILED = "失败"
STATE_SKIPPED = "不执行"

#: Pause reasons shown in the dialog status line.
PAUSE_BREAKPOINT = "断点暂停"
PAUSE_SINGLE_STEP = "单步暂停"

#: Listener event kinds (``listener(kind, payload)``).
EVENT_STATE = "state"
EVENT_VARS = "vars"
EVENT_PAUSED = "paused"

#: English / snake_case aliases accepted by :func:`normalize_state`.
_STATE_ALIASES: dict[str, str] = {
    "pending": STATE_PENDING,
    "idle": STATE_PENDING,
    "waiting": STATE_PENDING,
    "executing": STATE_EXECUTING,
    "running": STATE_EXECUTING,
    "start": STATE_EXECUTING,
    "success": STATE_SUCCEEDED,
    "succeeded": STATE_SUCCEEDED,
    "ok": STATE_SUCCEEDED,
    "pass": STATE_SUCCEEDED,
    "passed": STATE_SUCCEEDED,
    "failed": STATE_FAILED,
    "failure": STATE_FAILED,
    "fail": STATE_FAILED,
    "error": STATE_FAILED,
    "skipped": STATE_SKIPPED,
    "skip": STATE_SKIPPED,
    "not_executed": STATE_SKIPPED,
    "not-executed": STATE_SKIPPED,
    "non-execution": STATE_SKIPPED,
    "not_execution": STATE_SKIPPED,
}

#: ``listener(kind, payload)`` signature of :meth:`DebugController.add_listener`.
DebugListener = Callable[[str, dict[str, Any]], None]


def normalize_state(state: Any) -> str:
    """Map ``state`` onto the four WS-1000 node states (unknown values pass through)."""
    text = str(state if state is not None else "").strip()
    if not text:
        return STATE_PENDING
    return _STATE_ALIASES.get(text.lower(), text)


def _snapshot(values: dict[str, Any] | None) -> dict[str, Any]:
    """Copy a variable snapshot so callers can never mutate the controller's state."""
    if not values:
        return {}
    try:
        return dict(values)
    except Exception:  # pragma: no cover - a non-dict mapping is not fatal
        return {}


class DebugController:
    """Thread-safe single-step / breakpoint gate shared by the worker and the dialog.

    The worker calls :meth:`on_before_node` before every node and :meth:`on_after_node`
    afterwards; the GUI (or any other driver) calls :meth:`step_next`,
    :meth:`continue_run` and :meth:`cancel`.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        #: Per-branch FIFO pause waiters: (wait_event, flow_id, node_id, node_name, reason).
        #: Using one Event per parked thread guarantees ``step_next()`` releases *exactly one*
        #: branch even under ``flow.parallel``.
        self._waiters: deque[tuple[threading.Event, str, str, str, str]] = deque()
        #: Set while at least one worker is parked on a pause (lets tests await the pause).
        self._paused_event = threading.Event()
        self._breakpoints: set[str] = set()
        self._single_step = False
        self._cancelled = False
        self._paused = False
        self._pause_reason = ""
        self._current_flow_id = ""
        self._current_node_id = ""
        self._current_node_name = ""
        self._current_vars: dict[str, Any] = {}
        self._listeners: list[DebugListener] = []
        #: Optional focused callbacks (in addition to :meth:`add_listener`).
        self.on_state_changed: Callable[[str, str, str, str], None] | None = None
        self.on_vars_changed: Callable[[dict[str, Any]], None] | None = None
        self.on_paused_changed: Callable[[bool, str, str], None] | None = None

    # ------------------------------------------------------------------ listeners
    def add_listener(self, listener: DebugListener) -> None:
        """Register ``listener(kind, payload)``; duplicates are ignored."""
        if not callable(listener):
            raise TypeError("listener 必须可调用")
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: DebugListener) -> None:
        """Unregister a previously added listener (safe when absent)."""
        with self._lock:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

    def listener_count(self) -> int:
        """Return the number of registered listeners (used by tests/diagnostics)."""
        with self._lock:
            return len(self._listeners)

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        """Deliver one event to listeners + focused callbacks, swallowing failures.

        Listeners are snapshotted under the lock and invoked *outside* it, so a callback
        may safely call back into the controller (e.g. ``continue_run``) from the same
        thread without re-entrancy surprises.
        """
        with self._lock:
            listeners = list(self._listeners)
            state_callback = self.on_state_changed
            vars_callback = self.on_vars_changed
            paused_callback = self.on_paused_changed

        body = dict(payload)
        for listener in listeners:
            try:
                listener(kind, dict(body))
            except Exception:  # a broken listener must never wedge the worker thread
                continue

        try:
            if kind == EVENT_STATE and state_callback is not None:
                state_callback(
                    str(body.get("flow_id") or ""),
                    str(body.get("node_id") or ""),
                    str(body.get("node_name") or ""),
                    str(body.get("state") or ""),
                )
            elif kind == EVENT_VARS and vars_callback is not None:
                vars_callback(_snapshot(body.get("vars")))
            elif kind == EVENT_PAUSED and paused_callback is not None:
                paused_callback(
                    bool(body.get("paused")),
                    str(body.get("reason") or ""),
                    str(body.get("node_id") or ""),
                )
        except Exception:  # pragma: no cover - defensive only
            pass

    # ------------------------------------------------------------------ properties
    @property
    def single_step(self) -> bool:
        """``True`` when every node must be released individually."""
        with self._lock:
            return self._single_step

    @single_step.setter
    def single_step(self, enabled: bool) -> None:
        self.set_single_step(enabled)

    def set_single_step(self, enabled: bool) -> None:
        """Enable/disable single-step mode (thread-safe; never releases a pause)."""
        with self._lock:
            self._single_step = bool(enabled)

    @property
    def is_paused(self) -> bool:
        """``True`` while the worker is blocked on a breakpoint / single step."""
        with self._lock:
            return self._paused

    @property
    def is_cancelled(self) -> bool:
        """``True`` once :meth:`cancel` was called (until :meth:`reset`)."""
        with self._lock:
            return self._cancelled

    @property
    def pause_reason(self) -> str:
        """``断点暂停`` / ``单步暂停`` while paused, otherwise an empty string."""
        with self._lock:
            return self._pause_reason

    @property
    def current_flow_id(self) -> str:
        with self._lock:
            return self._current_flow_id

    @property
    def current_node_id(self) -> str:
        with self._lock:
            return self._current_node_id

    @property
    def current_node_name(self) -> str:
        with self._lock:
            return self._current_node_name

    @property
    def current_vars(self) -> dict[str, Any]:
        """Copy of the last reported variable snapshot."""
        with self._lock:
            return dict(self._current_vars)

    # ------------------------------------------------------------------ breakpoints
    def add_breakpoint(self, node_id: str) -> None:
        """Mark ``node_id`` as a breakpoint (empty ids are ignored)."""
        key = str(node_id or "").strip()
        if not key:
            return None
        with self._lock:
            self._breakpoints.add(key)

    def remove_breakpoint(self, node_id: str) -> None:
        """Clear the breakpoint on ``node_id`` (safe when absent)."""
        key = str(node_id or "").strip()
        with self._lock:
            self._breakpoints.discard(key)

    def toggle_breakpoint(self, node_id: str) -> bool:
        """Flip the breakpoint on ``node_id`` and return ``True`` when it is now set."""
        key = str(node_id or "").strip()
        if not key:
            return False
        with self._lock:
            if key in self._breakpoints:
                self._breakpoints.discard(key)
                return False
            self._breakpoints.add(key)
            return True

    def has_breakpoint(self, node_id: str) -> bool:
        """Return whether ``node_id`` currently carries a breakpoint."""
        key = str(node_id or "").strip()
        with self._lock:
            return key in self._breakpoints

    def list_breakpoints(self) -> set[str]:
        """Return a copy of every breakpoint node id."""
        with self._lock:
            return set(self._breakpoints)

    def clear_breakpoints(self) -> None:
        """Drop every breakpoint (single-step mode is untouched)."""
        with self._lock:
            self._breakpoints.clear()

    # ------------------------------------------------------------------ worker hooks
    def on_before_node(
        self,
        flow_id: str,
        node_id: str,
        node_name: str,
        vars_snapshot: dict[str, Any],
    ) -> bool:
        """Report ``执行中`` for a node and block while a pause is requested.

        Returns ``False`` only when the run was cancelled (the worker must abort).
        """
        flow_key = str(flow_id or "")
        node_key = str(node_id or "").strip()
        node_label = str(node_name or node_key)
        snapshot = _snapshot(vars_snapshot)

        with self._lock:
            if self._cancelled:
                return False
            self._current_flow_id = flow_key
            self._current_node_id = node_key
            self._current_node_name = node_label
            self._current_vars = snapshot
            single_step = bool(self._single_step)
            hit_breakpoint = node_key in self._breakpoints if node_key else False
            should_pause = single_step or hit_breakpoint
            reason = PAUSE_BREAKPOINT if hit_breakpoint else PAUSE_SINGLE_STEP

        state_payload = {
            "flow_id": flow_key,
            "node_id": node_key,
            "node_name": node_label,
            "state": STATE_EXECUTING,
            "vars": dict(snapshot),
        }
        self._emit(EVENT_STATE, state_payload)
        self._emit(EVENT_VARS, dict(state_payload))

        if not should_pause:
            return True

        wait_ev = threading.Event()
        waiter = (wait_ev, flow_key, node_key, node_label, reason)
        with self._lock:
            if self._cancelled:
                return False
            self._waiters.append(waiter)
            self._paused = True
            self._pause_reason = self._waiters[0][4]
            self._paused_event.set()

        self._emit(
            EVENT_PAUSED,
            {
                "flow_id": flow_key,
                "node_id": node_key,
                "node_name": node_label,
                "paused": True,
                "reason": reason,
                "vars": dict(snapshot),
            },
        )

        # Park only this branch until step_next(), continue_run(), cancel(), or reset().
        wait_ev.wait()

        with self._lock:
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass
            if self._waiters:
                self._paused = True
                self._pause_reason = self._waiters[0][4]
                self._paused_event.set()
            else:
                self._paused = False
                self._pause_reason = ""
                self._paused_event.clear()
            cancelled = self._cancelled

        self._emit(
            EVENT_PAUSED,
            {
                "flow_id": flow_key,
                "node_id": node_key,
                "node_name": node_label,
                "paused": False,
                "reason": "",
                "vars": dict(snapshot),
            },
        )
        return not cancelled

    def on_after_node(
        self,
        flow_id: str,
        node_id: str,
        state: str,
        vars_snapshot: dict[str, Any],
    ) -> None:
        """Report the final node state (``成功`` / ``失败`` / ``不执行``) and its variables."""
        flow_key = str(flow_id or "")
        node_key = str(node_id or "").strip()
        snapshot = _snapshot(vars_snapshot)
        normalized = normalize_state(state)

        with self._lock:
            # Keep the label captured by ``on_before_node`` for the same node only, so an
            # after-node call for another node never inherits a stale name.
            same_node = bool(node_key) and node_key == self._current_node_id
            previous_name = self._current_node_name if same_node else ""
            node_label = previous_name or node_key
            self._current_flow_id = flow_key
            self._current_node_id = node_key
            self._current_node_name = node_label
            self._current_vars = snapshot

        self._emit(
            EVENT_STATE,
            {
                "flow_id": flow_key,
                "node_id": node_key,
                "node_name": node_label,
                "state": normalized,
                "vars": dict(snapshot),
            },
        )
        self._emit(
            EVENT_VARS,
            {
                "flow_id": flow_key,
                "node_id": node_key,
                "node_name": node_label,
                "state": normalized,
                "vars": dict(snapshot),
            },
        )

    # ------------------------------------------------------------------ operator API
    def step_next(self) -> bool:
        """Release exactly one blocked step (single-step mode stays as it is)."""
        with self._lock:
            if not self._waiters:
                return False
            wait_ev, _fid, _nid, _nname, _reason = self._waiters.popleft()
            if self._waiters:
                self._paused = True
                self._pause_reason = self._waiters[0][4]
                self._paused_event.set()
            else:
                self._paused = False
                self._pause_reason = ""
                self._paused_event.clear()
            wait_ev.set()
            return True

    def continue_run(self) -> bool:
        """Disable single-step mode and release all parked workers (breakpoints stay armed)."""
        with self._lock:
            self._single_step = False
            released = bool(self._waiters)
            while self._waiters:
                self._waiters.popleft()[0].set()
            self._paused = False
            self._pause_reason = ""
            self._paused_event.clear()
            return released

    def cancel(self) -> None:
        """Abort the run and always release every blocked worker (never deadlocks)."""
        with self._lock:
            self._cancelled = True
            while self._waiters:
                self._waiters.popleft()[0].set()
            self._paused = False
            self._pause_reason = ""
            self._paused_event.clear()

    def reset(self) -> None:
        """Prepare a fresh run: clear cancelled/paused state, keep breakpoints + stepping."""
        with self._lock:
            self._cancelled = False
            while self._waiters:
                self._waiters.popleft()[0].set()
            self._paused = False
            self._pause_reason = ""
            self._paused_event.clear()
            self._current_flow_id = ""
            self._current_node_id = ""
            self._current_node_name = ""
            self._current_vars = {}

    # ------------------------------------------------------------------ waiting helpers
    def wait_until_paused(self, timeout_s: float | None = None) -> bool:
        """Block until the worker reports a pause; return ``False`` on timeout."""
        if self._paused_event.wait(None if timeout_s is None else max(0.0, float(timeout_s))):
            return True
        with self._lock:
            return self._paused

    def snapshot(self) -> dict[str, Any]:
        """Return the full controller state (handy for diagnostics and tests)."""
        with self._lock:
            return {
                "single_step": self._single_step,
                "paused": self._paused,
                "pause_reason": self._pause_reason,
                "cancelled": self._cancelled,
                "breakpoints": set(self._breakpoints),
                "flow_id": self._current_flow_id,
                "node_id": self._current_node_id,
                "node_name": self._current_node_name,
                "vars": dict(self._current_vars),
            }
