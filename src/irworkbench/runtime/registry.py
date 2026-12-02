from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .contracts import BindingValidationError, CommandSpec, ParamSpec


def _coerce_value(param: ParamSpec, value: Any) -> Any:
    """Coerce a parameter value according to its ParamSpec type."""
    kind = param.type.strip().lower()
    if kind == "any" or not kind:
        return value

    if kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            norm = value.strip().lower()
            if norm in {"true", "1", "yes", "on"}:
                return True
            if norm in {"false", "0", "no", "off"}:
                return False
        raise BindingValidationError(
            f"Parameter {param.name!r} expects bool, got {value!r}"
        )

    if kind == "int":
        if isinstance(value, bool):
            raise BindingValidationError(
                f"Parameter {param.name!r} expects int, got bool {value!r}"
            )
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if value.is_integer():
                return int(value)
            raise BindingValidationError(
                f"Parameter {param.name!r} expects int, got non-integer float {value!r}"
            )
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError as exc:
                raise BindingValidationError(
                    f"Parameter {param.name!r} expects int, got {value!r}"
                ) from exc
        raise BindingValidationError(
            f"Parameter {param.name!r} expects int, got {value!r}"
        )

    if kind == "float":
        if isinstance(value, bool):
            raise BindingValidationError(
                f"Parameter {param.name!r} expects float, got bool {value!r}"
            )
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError as exc:
                raise BindingValidationError(
                    f"Parameter {param.name!r} expects float, got {value!r}"
                ) from exc
        raise BindingValidationError(
            f"Parameter {param.name!r} expects float, got {value!r}"
        )

    if kind == "str":
        return str(value)

    raise BindingValidationError(
        f"Unsupported parameter type {param.type!r} for {param.name!r}"
    )


class CommandRegistry:
    """Registry of declarative runtime commands with validation and execution gates."""

    def __init__(self) -> None:
        self._specs: dict[str, CommandSpec] = {}
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}

    def register(
        self, spec: CommandSpec, handler: Callable[[dict[str, Any]], Any]
    ) -> None:
        if not spec.command_id:
            raise BindingValidationError("CommandSpec.command_id must be non-empty")
        self._specs[spec.command_id] = spec
        self._handlers[spec.command_id] = handler

    def get(self, command_id: str) -> CommandSpec:
        spec = self._specs.get(command_id)
        if spec is None:
            raise BindingValidationError(f"Unknown command: {command_id!r}")
        return spec

    def list_commands(self) -> list[CommandSpec]:
        return list(self._specs.values())

    def validate_args(
        self, command_id: str, args: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        spec = self.get(command_id)
        if args is None:
            raw: dict[str, Any] = {}
        elif isinstance(args, Mapping):
            raw = dict(args)
        else:
            raise BindingValidationError(
                f"Arguments for {command_id!r} must be a mapping or None"
            )

        validated: dict[str, Any] = dict(raw)
        for param in spec.params:
            if param.name in raw:
                if raw[param.name] is None:
                    raise BindingValidationError(
                        f"Parameter {param.name!r} for {command_id!r} cannot be None"
                    )
                value = raw[param.name]
            elif param.default is not None:
                value = param.default
            else:
                if param.required:
                    raise BindingValidationError(
                        f"Missing required parameter {param.name!r} for {command_id!r}"
                    )
                validated[param.name] = None
                continue

            coerced = _coerce_value(param, value)
            if param.choices and coerced not in param.choices:
                raise BindingValidationError(
                    f"Parameter {param.name!r} value {coerced!r} not in {param.choices!r}"
                )
            validated[param.name] = coerced

        return validated

    def execute(
        self,
        command_id: str,
        args: Mapping[str, Any] | None = None,
        *,
        role: str = "rd_debug",
        state_provider: Callable[[str, Any], Any] | None = None,
    ) -> Any:
        spec = self.get(command_id)
        if spec.role_scope == "rd_debug" and role != "rd_debug":
            raise PermissionError(
                f"Command {command_id!r} requires R&D role (current: {role})"
            )

        if spec.capability_key:
            if state_provider is None or state_provider(spec.capability_key, None) is not True:
                reason = state_provider(f"{spec.capability_key}.reason", "") if state_provider is not None else ""
                raise RuntimeError(
                    str(reason or f"Capability {spec.capability_key} is unavailable")
                )

        validated = self.validate_args(command_id, args)
        handler = self._handlers[command_id]
        return handler(validated)
