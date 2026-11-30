"""Pure scan plans; callers own dispatch, waiting, acquisition and DUT validation.

frame_hz and empty_us are independent explicit inputs. A plan never derives one
from the other or claims that a requested rate is the observed physical rate.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import NamedTuple


class ScanCommand(NamedTuple):
    """One station dispatch request, without executing it."""
    operation: str
    args: tuple[int | float, ...]


def _integer(value, field, minimum):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")


def _values(variable, values):
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("values must be a nonempty ordered array of numbers")
    for index, value in enumerate(values):
        field = f"values[{index}]"
        if variable == "tint":
            _integer(value, field, 1)
        elif (type(value) not in (int, float)
              or (type(value) is float and not math.isfinite(value))):
            raise ValueError(f"{field} must be a finite number")
    return tuple(values)


@dataclass(frozen=True)
class ScanPlan:
    """Immutable single-variable plan with explicit timing and wait policy.

    initial_timing is a one-time request before gpol/phase points; tint points
    carry their own timing. point(index) selects an operation only: callers must
    apply settle_ms, enforce ready_timeout_ms, and invoke DetectorProfile for
    model-specific range/encoding checks before sending any hardware commands.
    """
    variable: str
    values: tuple[int | float, ...]
    frame_hz: int
    empty_us: int
    settle_ms: int
    ready_timeout_ms: int
    integration_us: int | None = None

    def __post_init__(self):
        if type(self.variable) is not str or self.variable not in ("tint", "gpol", "phase"):
            raise ValueError("variable must be tint, gpol or phase")
        for field, minimum in (("frame_hz", 1), ("empty_us", 0),
                               ("settle_ms", 0), ("ready_timeout_ms", 1)):
            _integer(getattr(self, field), field, minimum)
        if self.variable == "tint":
            if self.integration_us is not None:
                raise ValueError("integration_us must not be supplied for a tint scan")
        else:
            _integer(self.integration_us, "integration_us", 1)
        object.__setattr__(self, "values", _values(self.variable, self.values))

    def __len__(self) -> int:
        return len(self.values)

    @property
    def initial_timing(self) -> ScanCommand | None:
        if self.variable == "tint":
            return None
        return ScanCommand("detector_set_tint", (self.integration_us, self.frame_hz, self.empty_us))

    def point(self, index: int) -> ScanCommand:
        if type(index) is not int:
            raise TypeError("point index must be an integer")
        if not 0 <= index < len(self):
            raise IndexError("point index is outside the scan plan")
        value = self.values[index]
        if self.variable == "tint":
            return ScanCommand("detector_set_tint", (value, self.frame_hz, self.empty_us))
        operation = "detector_set_gpol" if self.variable == "gpol" else "detector_set_phase"
        return ScanCommand(operation, (value,))


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate scan field: {key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"Nonfinite JSON number: {value}")


def load_scan_plan(path: str | Path) -> ScanPlan:
    """Read a strict UTF-8 JSON object; reject missing, duplicate or unknown fields.

    Parsing touches only the supplied file. There are no timing defaults, implied
    ranges, hardware endpoints, or executable instructions in the plan format.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"),
                      object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    if not isinstance(data, dict):
        raise ValueError("scan plan must be a JSON object")
    required = {"variable", "values", "frame_hz", "empty_us", "settle_ms", "ready_timeout_ms"}
    missing = required - data.keys()
    if missing:
        raise ValueError(f"Missing scan fields: {', '.join(sorted(missing))}")
    extra = data.keys() - required - {"integration_us"}
    if extra:
        raise ValueError(f"Unknown scan fields: {', '.join(sorted(extra))}")
    if data["variable"] == "tint" and "integration_us" in data:
        raise ValueError("integration_us must not be supplied for a tint scan")
    if not isinstance(data["values"], list):
        raise ValueError("values must be a nonempty ordered array of numbers")
    return ScanPlan(**data)
