from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .contracts import BindingValidationError

_DEFAULT_PLOT2D_SOURCE = "capture.latest_raw"
_DEFAULT_PLOT1D_X_KEY = "run.ordinal"
_DEFAULT_PLOT1D_SERIES: tuple[dict[str, str], ...] = (
    {"y": "analysis.mean_dn", "label": "Mean DN"},
    {"y": "analysis.noise3d.total", "label": "Δtotal"},
    {"y": "analysis.noise3d.temporal", "label": "Δt"},
    {"y": "analysis.temporal_noise_dn", "label": "TN"},
)


def resolve_command_binding(
    bind: Mapping[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    """Resolve pure declarative command binding {'command': str, 'args': dict}."""
    if not isinstance(bind, Mapping) or not bind.get("command"):
        raise BindingValidationError("Command binding must contain non-empty 'command'")
    command_id = str(bind["command"])
    raw_args = bind.get("args")
    if raw_args is None:
        return (command_id, {})
    if not isinstance(raw_args, Mapping):
        raise BindingValidationError(
            f"Binding 'args' for command {command_id!r} must be a mapping"
        )
    return (command_id, dict(raw_args))


def resolve_plot2d_source(bind: Mapping[str, Any] | None) -> str:
    """Resolve 2D plot image source ID from binding config."""
    if isinstance(bind, Mapping) and bind.get("source"):
        return str(bind["source"])
    return _DEFAULT_PLOT2D_SOURCE


def resolve_plot1d_binding(
    bind: Mapping[str, Any] | None,
) -> tuple[str, list[dict[str, str]]]:
    """Resolve 1D trend plot (x_key, series_list) from declarative binding config."""
    if not bind:
        return (_DEFAULT_PLOT1D_X_KEY, [dict(item) for item in _DEFAULT_PLOT1D_SERIES])
    if not isinstance(bind, Mapping):
        raise BindingValidationError("Plot1D binding must be a mapping")

    x_key = str(bind["x"]) if bind.get("x") else _DEFAULT_PLOT1D_X_KEY
    raw_series = bind.get("series")
    if raw_series is None:
        return (x_key, [dict(item) for item in _DEFAULT_PLOT1D_SERIES])
    if not isinstance(raw_series, Sequence) or isinstance(raw_series, (str, bytes)):
        raise BindingValidationError("Plot1D 'series' must be a sequence of mappings")

    parsed: list[dict[str, str]] = []
    for entry in raw_series:
        if not isinstance(entry, Mapping) or not entry.get("y"):
            raise BindingValidationError(
                "Each plot1d series entry must be a mapping with 'y'"
            )
        y_key = str(entry["y"])
        label = str(entry.get("label") or y_key)
        parsed.append({"y": y_key, "label": label})
    if not parsed:
        raise BindingValidationError("Plot1D 'series' must not be empty")
    return (x_key, parsed)


def resolve_kpi_source(bind: Mapping[str, Any] | None) -> str:
    """Resolve KPI scalar source ID from declarative {'source': str}."""
    if not isinstance(bind, Mapping) or not bind.get("source"):
        raise BindingValidationError("KPI binding must contain non-empty 'source'")
    return str(bind["source"])


_VALID_WIDGET_KINDS = frozenset({"button", "kpi", "plot1d", "plot2d", "log"})


def validate_layout_schema(data: Any, command_registry: Any | None = None) -> None:
    """Validate layout JSON structure, unique widget IDs, and declarative bindings."""
    if isinstance(data, Mapping) and "pages" in data:
        pages = data["pages"]
        if not isinstance(pages, Sequence) or isinstance(pages, (str, bytes)):
            raise BindingValidationError("Layout 'pages' must be a list")
        widgets_iter: list[Any] = []
        for p in pages:
            if not isinstance(p, Mapping):
                raise BindingValidationError("Each layout page must be a mapping")
            raw_w = p.get("widgets")
            if not isinstance(raw_w, Sequence) or isinstance(raw_w, (str, bytes)):
                raise BindingValidationError("Each page 'widgets' must be a list")
            widgets_iter.extend(raw_w)
    elif isinstance(data, Mapping) and "widgets" in data:
        raw_w = data["widgets"]
        if not isinstance(raw_w, Sequence) or isinstance(raw_w, (str, bytes)):
            raise BindingValidationError("Layout 'widgets' must be a list")
        widgets_iter = list(raw_w)
    elif isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
        widgets_iter = list(data)
    else:
        raise BindingValidationError("Unsupported layout schema")

    seen_ids: set[str] = set()
    for w in widgets_iter:
        if not isinstance(w, Mapping):
            raise BindingValidationError("Each widget must be a mapping")
        wid = str(w.get("id") or "")
        if not wid:
            raise BindingValidationError("Widget 'id' must be non-empty")
        if wid in seen_ids:
            raise BindingValidationError(f"Duplicate widget id: {wid!r}")
        seen_ids.add(wid)

        kind = str(w.get("kind") or "")
        if kind not in _VALID_WIDGET_KINDS:
            raise BindingValidationError(f"Unsupported widget kind: {kind!r}")
        raw_bind = w.get("bind")
        if raw_bind is not None and not isinstance(raw_bind, Mapping):
            raise BindingValidationError(f"Widget {wid!r} 'bind' must be a mapping")
        bind = raw_bind or {}
        if kind == "button":
            cmd_id, args = resolve_command_binding(bind)
            if command_registry is not None:
                command_registry.validate_args(cmd_id, args)
        elif kind == "kpi":
            if bind:
                resolve_kpi_source(bind)
        elif kind == "plot1d":
            resolve_plot1d_binding(bind)
        elif kind == "plot2d":
            resolve_plot2d_source(bind)
