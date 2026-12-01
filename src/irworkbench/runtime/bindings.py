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

_LEGACY_KPI_METRIC_MAP: dict[str, str] = {
    "mean_dn": "analysis.mean_dn",
    "noise3d_total": "analysis.noise3d.total",
    "noise3d_t": "analysis.noise3d.temporal",
    "temporal_noise_dn": "analysis.temporal_noise_dn",
}


def resolve_command_binding(
    bind: Mapping[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    """Resolve declarative or legacy action binding into (command_id, args)."""
    if not isinstance(bind, Mapping) or not bind:
        raise BindingValidationError("Command binding must be a non-empty mapping")

    if "command" in bind and bind["command"]:
        command_id = str(bind["command"])
        raw_args = bind.get("args")
        if raw_args is None:
            return (command_id, {})
        if not isinstance(raw_args, Mapping):
            raise BindingValidationError(
                f"Binding 'args' for command {command_id!r} must be a mapping"
            )
        return (command_id, dict(raw_args))

    action = bind.get("action")
    if not action:
        raise BindingValidationError(
            "Command binding must contain 'command' or 'action'"
        )
    action_str = str(action)

    static_map: dict[str, tuple[str, dict[str, Any]]] = {
        "station_connect_all": ("station.connect_all", {}),
        "station_disconnect_all": ("station.disconnect_all", {}),
        "station_cooler_on": ("power.enable", {"role": "cooler", "enabled": True}),
        "station_cooler_off": ("power.enable", {"role": "cooler", "enabled": False}),
        "station_detector_on": ("power.enable", {"role": "detector", "enabled": True}),
        "station_detector_off": (
            "power.enable",
            {"role": "detector", "enabled": False},
        ),
        "detector_open": ("detector.open", {}),
        "detector_initialize": ("detector.initialize", {}),
        "detector_close": ("detector.close", {}),
        "capture_start_preview": ("capture.start_preview", {}),
        "capture_stop_preview": ("capture.stop_preview", {}),
        "capture_acquire_batch": ("capture.acquire", {}),
        "stop": ("runner.stop", {}),
    }
    if action_str in static_map:
        cmd, args = static_map[action_str]
        return (cmd, dict(args))

    if action_str == "station_custom_power":
        return (
            "power.custom",
            {
                "role": bind.get("role", "detector"),
                "enabled": bool(bind.get("enabled", True)),
            },
        )
    if action_str == "detector_set_tint":
        return (
            "detector.set_timing",
            {
                "integration_us": float(bind.get("integration_us", 1000.0)),
                "frame_hz": float(bind.get("frame_hz", 50.0)),
                "empty_us": float(bind.get("empty_us", 200.0)),
            },
        )
    if action_str == "detector_set_gpol":
        return ("detector.set_gpol", {"gpol_v": float(bind.get("gpol_v", 3.0))})
    if action_str == "detector_set_phase":
        return ("detector.set_phase", {"phase_ns": float(bind.get("phase_ns", 0.0))})
    if action_str == "python_script":
        return ("python.script", {"code": str(bind.get("code", ""))})
    if action_str == "serial_cmd":
        return ("serial.cmd", {"serial_cmd": str(bind.get("serial_cmd", ""))})
    if action_str == "step":
        return (
            "step.run",
            {"step_id": str(bind.get("step_id") or "hm615_drift_replay")},
        )

    raise BindingValidationError(f"Unknown legacy binding action: {action_str!r}")


def resolve_plot2d_source(bind: Mapping[str, Any] | None) -> str:
    """Resolve 2D plot image source ID from binding config."""
    if isinstance(bind, Mapping) and bind.get("source"):
        return str(bind["source"])
    return _DEFAULT_PLOT2D_SOURCE


def resolve_plot1d_binding(
    bind: Mapping[str, Any] | None,
) -> tuple[str, list[dict[str, str]]]:
    """Resolve 1D trend plot (x_key, series_list) from binding config."""
    x_key = _DEFAULT_PLOT1D_X_KEY
    series_list = [dict(item) for item in _DEFAULT_PLOT1D_SERIES]

    if not isinstance(bind, Mapping):
        return (x_key, series_list)

    if bind.get("x"):
        x_key = str(bind["x"])

    raw_series = bind.get("series")
    if isinstance(raw_series, Sequence) and not isinstance(raw_series, (str, bytes)):
        parsed: list[dict[str, str]] = []
        for entry in raw_series:
            if not isinstance(entry, Mapping) or not entry.get("y"):
                raise BindingValidationError(
                    "Each plot1d series entry must be a mapping with 'y'"
                )
            y_key = str(entry["y"])
            label = str(entry.get("label") or y_key)
            parsed.append({"y": y_key, "label": label})
        if parsed:
            series_list = parsed

    return (x_key, series_list)


def resolve_kpi_source(bind: Mapping[str, Any] | None) -> str:
    """Resolve KPI scalar source ID from declarative 'source' or legacy 'metric'."""
    if not isinstance(bind, Mapping) or not bind:
        raise BindingValidationError("KPI binding must be a non-empty mapping")

    if bind.get("source"):
        return str(bind["source"])

    metric = bind.get("metric")
    if metric:
        metric_str = str(metric)
        if metric_str in _LEGACY_KPI_METRIC_MAP:
            return _LEGACY_KPI_METRIC_MAP[metric_str]
        raise BindingValidationError(f"Unknown legacy KPI metric: {metric_str!r}")

    raise BindingValidationError("KPI binding must contain 'source' or 'metric'")
