from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class BindingValidationError(ValueError):
    """Raised when a runtime command binding or argument validation fails."""


@dataclass(frozen=True)
class ParamSpec:
    """Declarative parameter specification for a runtime command."""

    name: str
    type: str
    default: Any = None
    unit: str = ""
    required: bool = False
    choices: tuple[Any, ...] = ()


@dataclass(frozen=True)
class CommandSpec:
    """Declarative metadata for a registered runtime command."""

    command_id: str
    title: str
    params: tuple[ParamSpec, ...] = ()
    capability_key: str | None = None
    role_scope: str = "all"
    description: str = ""


@dataclass(frozen=True)
class DataSourceSpec:
    """Declarative metadata for a DataStore scalar or image source."""

    source_id: str
    kind: str
    unit: str = ""
    description: str = ""


@dataclass(frozen=True)
class StateSpec:
    """Declarative metadata for a DataStore boolean/enum state key."""

    state_id: str
    description: str = ""


@dataclass(frozen=True)
class DataSample:
    """Timestamped measurement sample with run identity and data quality."""

    source_id: str
    value: Any
    unit: str = ""
    timestamp_ns: int = 0
    run_id: str = ""
    sequence: int = 0
    quality: str = "valid"
