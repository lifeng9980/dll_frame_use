"""Pure-core extensible step registry."""

from __future__ import annotations

from .base import StepCancelled, StepContext, StepRegistry, TestStep
from .builtins import Hm615DriftReplayStep, PythonScriptStep

__all__ = [
    "StepCancelled",
    "StepContext",
    "TestStep",
    "StepRegistry",
    "Hm615DriftReplayStep",
    "PythonScriptStep",
    "default_registry",
]


def default_registry() -> StepRegistry:
    """Return a fresh registry populated with the starter steps."""
    reg = StepRegistry()
    reg.register(Hm615DriftReplayStep())
    reg.register(PythonScriptStep())
    return reg
