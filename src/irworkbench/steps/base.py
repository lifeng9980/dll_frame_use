"""Pure-core extensible test step contracts (zero Qt dependencies)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


class StepCancelled(Exception):
    """Raised when a running TestStep is cancelled via ctx.is_stopped()."""


@dataclass
class StepContext:
    """Shared execution context passed to every TestStep."""

    sdk_prefix: Path | None = None
    vars: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    on_frame: Callable[[Any], None] = lambda _img: None
    on_image: Callable[[str, Any], None] | None = None
    on_point: Callable[[dict[str, Any]], None] = lambda _row: None
    on_log: Callable[[str], None] = lambda _msg: None
    on_progress: Callable[[int, int], None] = lambda _cur, _tot: None
    is_stopped: Callable[[], bool] = lambda: False

    def emit_metric(self, name: str, value: float, *, ordinal: int | None = None) -> None:
        idx = ordinal if ordinal is not None else len(self.history) + 1
        row = {"ordinal": idx, "name": str(name), "value": float(value)}
        self.history.append(row)
        self.on_point(row)


class TestStep:
    """Base contract for pluggable workbench test steps."""

    step_id: str = ""
    name: str = ""
    description: str = ""
    default_params: dict[str, Any] = {}

    def run(self, ctx: StepContext, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


class StepRegistry:
    """Ordered registry of available TestStep implementations."""

    def __init__(self) -> None:
        self._steps: dict[str, TestStep] = {}

    def register(self, step: TestStep) -> None:
        if not step.step_id:
            raise ValueError("TestStep.step_id must be non-empty")
        self._steps[step.step_id] = step

    def list_steps(self) -> list[TestStep]:
        return list(self._steps.values())

    def get(self, step_id: str) -> TestStep:
        if step_id not in self._steps:
            raise KeyError(f"Unknown test step: {step_id!r}")
        return self._steps[step_id]
