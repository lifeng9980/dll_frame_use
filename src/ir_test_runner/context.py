"""Execution context, cancellation, late-callback guard, and simulated node handlers."""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable
from uuid import uuid4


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


class RunContext:
    """Runtime execution context shared across flow nodes (zero Qt)."""

    def __init__(self, initial_vars: dict[str, Any] | None = None, *, run_id: str | None = None) -> None:
        self.run_id: str = run_id or f"run_{uuid4().hex[:8]}"
        self.vars: dict[str, Any] = dict(initial_vars or {})
        self.trace: list[ExecutionTraceItem] = []
        self.logs: list[str] = []
        self.prev_ok: bool = True
        self.active_attempt_id: str = ""
        self._finalized: bool = False
        self._cancel_event = threading.Event()

    def log(self, msg: str) -> None:
        self.logs.append(msg)

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def is_stopped(self) -> bool:
        return self._cancel_event.is_set()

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
