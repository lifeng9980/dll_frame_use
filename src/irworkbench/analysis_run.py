"""Execute and archive offline analysis with explicit input roles."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import KW_ONLY, dataclass
from itertools import combinations
import json
from pathlib import Path

import numpy as np

from . import analysis
from .sdk import load_installed_sdk
from .storage import RunArchive, dataset_keys, load_dataset


@dataclass(frozen=True, slots=True)
class AnalysisInput:
    path: Path | str
    _: KW_ONLY
    key: str | None = None
    width: int | None = None
    height: int | None = None
    data_type: str = "u16"


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    operation: str
    evaluation: AnalysisInput
    _: KW_ONLY
    low: AnalysisInput | None = None
    high: AnalysisInput | None = None
    blind_mask: AnalysisInput | None = None
    sample_std: bool = False
    low_temp_c: float | None = None
    high_temp_c: float | None = None
    evaluation_temp_c: float | None = None
    volts_per_dn: float | None = None
    response_min_dn: float | None = None
    response_max_dn: float | None = None
    noise_max_dn: float | None = None
    dut: str | None = None
    save_maps: bool = True


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    directory: Path
    record: dict
    maps: dict[str, np.ndarray]


class _Cancelled(Exception):
    pass


_CALIBRATED = {"nuc", "burst", "blind_threshold"}
_CAPTURE_FIELDS = ("measurement_class", "dut", "station_id", "sdk_build_id", "thermal_conditions",
                   "requested_settings", "detector_settings", "telemetry_csv")


def _capture_reference(path):
    if path.suffix.lower() != ".raw":
        return None
    for parent in (path.parent, path.parent.parent):
        record_path = parent / "record.json"
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or not isinstance(record.get("batches"), list):
            continue
        for batch in record["batches"]:
            raw = batch.get("raw") if isinstance(batch, dict) else None
            if isinstance(raw, str) and (parent / raw).resolve() == path:
                return {"record": str(record_path), "status": record.get("status"), "batch": batch,
                        **{name: record.get(name) for name in _CAPTURE_FIELDS}}
    return None


def _describe(source):
    path = Path(source.path).expanduser().resolve()
    info = {"path": str(path), "key": source.key}
    if path.suffix.lower() == ".raw":
        info.update(width=source.width, height=source.height, data_type=source.data_type)
    return info


def _number(value, name):
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"{name} must be a finite, explicitly entered number")
    number = float(value)
    if not np.isfinite(number):
        raise ValueError(f"{name} must be a finite, explicitly entered number")
    return number


def _parameters(request):
    if request.operation == "statistics":
        return {"ddof": int(request.sample_std), "temporal_aggregation": "mean_pixel_std", "spatial_ddof": 0}
    if request.operation == "noise3d":
        return {"mode": "ORG", "ddof": 1}
    if request.operation == "burst":
        low = _number(request.low_temp_c, "Actual low temperature")
        high = _number(request.high_temp_c, "Actual high temperature")
        scale = _number(request.volts_per_dn, "Volts per DN")
        if high <= low or scale <= 0:
            raise ValueError("High temperature must exceed low temperature and volts per DN must be positive")
        evaluation = request.evaluation_temp_c
        return {"low_temp_c": low, "high_temp_c": high, "delta_t_c": _number(high - low, "Temperature difference"),
                "evaluation_temp_c": None if evaluation is None else _number(evaluation, "Evaluation temperature"),
                "thermal_conditions_source": "operator_entered", "volts_per_dn": scale,
                "temporal_ddof": 0, "spatial_ddof": 0,
                "netd_aggregation": "global_ratio", "rfpn_noise_subtraction_factor": 1.0}
    if request.operation == "blind_threshold":
        return {"response_min_dn": _number(request.response_min_dn, "Minimum response [DN]"),
                "response_max_dn": _number(request.response_max_dn, "Maximum response [DN]"),
                "noise_max_dn": _number(request.noise_max_dn, "Maximum noise [DN]"), "ddof": 0}
    return {}


def _load_inputs(sources, inputs, check):
    paths = {role: Path(info["path"]) for role, info in inputs.items()}
    for role, path in paths.items():
        check()
        info = inputs[role]
        if info["key"] is not None and path.suffix.lower() != ".npz":
            raise ValueError(f"{role}: only NPZ files have dataset keys")
        if info["key"] is None and path.suffix.lower() == ".npz":
            keys = dataset_keys(path)
            if len(keys) == 1:
                info["key"] = keys[0]
    for first, second in combinations(paths, 2):
        if inputs[first]["key"] == inputs[second]["key"] and paths[first].samefile(paths[second]):
            raise ValueError(f"{first} and {second} must identify distinct input data")

    arrays = {}
    for role, path in paths.items():
        check()
        source = sources[role]
        info = inputs[role]
        array = load_dataset(path, key=info["key"], width=source.width, height=source.height,
                             data_type=source.data_type)
        arrays[role] = array
        capture = _capture_reference(path)
        info.update(shape=list(array.shape), dtype=str(array.dtype), capture=capture)
        if capture is not None:
            frames, height, width = array.shape
            for name, actual in (("width", width), ("height", height),
                                 ("data_type", source.data_type), ("frames", frames)):
                recorded = capture["batch"].get(name)
                if recorded is not None and (type(recorded) is not type(actual) or recorded != actual):
                    raise ValueError(f"{role}: RAW {name} {actual!r} disagrees with capture record ({recorded!r})")
    return arrays


def _mean_map(sdk, data):
    return analysis.frame_statistics(sdk, data).mean_map if data.ndim == 3 else data.astype(np.float64)


def _check_burst_capture_conditions(inputs):
    conditions = {}
    for role in ("low", "high", "evaluation"):
        capture = inputs[role]["capture"] or {}
        fields = {"dut": capture.get("dut")}
        for group in ("requested_settings", "detector_settings"):
            values = capture.get(group)
            if isinstance(values, dict):
                for name in ("integration_us", "frame_hz", "empty_us", "gpol_v", "phase_ns", "clock_mhz", "sample"):
                    fields[f"{group}.{name}"] = values.get(name)
        conditions[role] = {name: value for name, value in fields.items() if value is not None}
    compared = set()
    for first, second in combinations(conditions, 2):
        a, b = conditions[first], conditions[second]
        for name in sorted(a.keys() & b.keys()):
            if a[name] != b[name]:
                raise ValueError(f"{first} and {second} capture records disagree on {name}")
            compared.add(name)
    return sorted(compared)


def _statistics(sdk, evaluation, parameters, valid):
    result = analysis.frame_statistics(sdk, evaluation, sample_std=bool(parameters["ddof"]))
    mean, noise = result.mean_map, result.noise_map
    return ({"mean_dn": float(mean[valid].mean()), "temporal_noise_dn": float(noise[valid].mean()),
             "spatial_rms_dn": float(mean[valid].std()), "valid_pixel_count": int(valid.sum())},
            {"mean_map": np.where(valid, mean, np.nan), "noise_map": np.where(valid, noise, np.nan)})


def _calibrated_analysis(sdk, operation, evaluation, arrays, valid, parameters, check):
    low, high = arrays["low"], arrays["high"]
    if operation == "burst":
        result = analysis.burst_metrics(sdk, low, high, evaluation, delta_t_c=parameters["delta_t_c"],
                                        volts_per_dn=parameters["volts_per_dn"], valid_mask=valid)
        return ({name: getattr(result, name) for name in (
                    "mean_dn", "tn_mean_dn", "tn_rms_dn", "estimated_netd_mk", "rfpn_dn", "rfpn_v",
                    "rfpn_denoised_dn", "rfpn_denoised_v", "valid_pixel_count", "evaluation_frame_count")},
                {name: getattr(result, name) for name in (
                    "low_mean_map", "high_mean_map", "evaluation_mean_map", "noise_map", "k_map", "b_map",
                    "nuc_mean_map", "nuc_noise_map", "valid_mask")})

    low_mean = _mean_map(sdk, low)
    check()
    high_mean = _mean_map(sdk, high)
    check()
    response = high_mean - low_mean
    if operation == "blind_threshold":
        if evaluation.ndim != 3 or len(evaluation) < 2:
            raise ValueError("Blind-pixel analysis requires at least two evaluation frames")
        noise = analysis.frame_statistics(sdk, evaluation).noise_map
        check()
        result = analysis.threshold_blind_pixels(
            sdk, response, noise, response_min_dn=parameters["response_min_dn"],
            response_max_dn=parameters["response_max_dn"], noise_max_dn=parameters["noise_max_dn"], valid_mask=valid,
        )
        return ({"bad_pixel_count": result.bad_pixel_count},
                {"response_map": response, "noise_map": noise, "response_blind_mask": result.response_blind_mask,
                 "noise_blind_mask": result.noise_blind_mask, "total_blind_mask": result.total_blind_mask,
                 "valid_mask": result.valid_mask})

    mean = _mean_map(sdk, evaluation)
    check()
    valid = valid & np.isfinite(low_mean) & np.isfinite(high_mean) & np.isfinite(mean) & (response != 0)
    calibration = analysis.two_point_nuc(sdk, low_mean, high_mean, valid_mask=valid)
    check()
    corrected = analysis.apply_nuc(sdk, mean, calibration)
    return ({"nuc_mean_dn": float(corrected[valid].mean()), "valid_pixel_count": int(valid.sum())},
            {"k_map": np.where(valid, calibration.k_map, np.nan),
             "b_map": np.where(valid, calibration.b_map, np.nan),
             "nuc_mean_map": np.where(valid, corrected, np.nan), "valid_mask": valid})


def _calculate(sdk, request, arrays, parameters, check):
    evaluation = arrays["evaluation"]
    shape = evaluation.shape[-2:]
    if any(arrays[role].shape[-2:] != shape for role in ("low", "high") if role in arrays):
        raise ValueError("Low, high and evaluation image dimensions must match")
    mask = arrays.get("blind_mask")
    blind = None if mask is None else analysis._mask(mask, shape)
    valid = np.ones(shape, dtype=bool) if blind is None else blind == 0
    if not valid.any():
        raise ValueError("The mask excludes every pixel")
    if request.operation == "statistics":
        return _statistics(sdk, evaluation, parameters, valid)
    if request.operation == "noise3d":
        result = analysis.noise3d(sdk, evaluation, blind_mask=blind)
        return ({**{f"delta_{name}_dn": value for name, value in result.components_dn.items()},
                 "total_dn": result.total_dn, "global_mean_dn": result.global_mean_dn,
                 "valid_pixel_count": result.valid_pixel_count, "valid_sample_count": result.valid_sample_count},
                {"map_ij": result.map_ij, "map_ti": result.map_ti, "map_tj": result.map_tj})
    return _calibrated_analysis(sdk, request.operation, evaluation, arrays, valid, parameters, check)


def _units(metrics):
    suffixes = {"dn": "DN", "v": "V", "mk": "mK"}
    return {name: suffixes.get(name.rsplit("_", 1)[-1], "count") for name in metrics}


def run_analysis(sdk_prefix, request: AnalysisRequest, destination, *, cancelled=lambda: False) -> AnalysisResult:
    """Run offline and publish maps only together with a completed record."""
    def check():
        if cancelled():
            raise _Cancelled("Offline analysis was cancelled")

    sources = {role: source for role in ("evaluation", "low", "high", "blind_mask")
               if (source := getattr(request, role)) is not None}
    inputs = {role: _describe(source) for role, source in sources.items()}
    details = {"inputs": inputs, "sdk_build_id": None, "parameters": {}, "maps_npz": None,
               "metrics": {}, "units": {}}
    archive = RunArchive(Path(destination).expanduser().resolve(), "analysis", {
        "operation": request.operation, "measurement_class": "offline_analysis", "dut": request.dut,
        "sdk_prefix": str(Path(sdk_prefix).expanduser().resolve()), **details,
    })
    path = archive.directory / "maps.npz"
    with ExitStack() as cleanup:
        try:
            check()
            if request.operation not in _CALIBRATED | {"noise3d", "statistics"}:
                raise ValueError(f"Unsupported analysis operation: {request.operation}")
            if "evaluation" not in sources or (request.operation in _CALIBRATED and not {"low", "high"} <= sources.keys()):
                raise ValueError("Select the required independent evaluation and calibration inputs")
            details["parameters"] = _parameters(request)
            sdk = load_installed_sdk(sdk_prefix)
            details["sdk_build_id"] = sdk.build_id
            arrays = _load_inputs(sources, inputs, check)
            if request.operation == "burst":
                details["parameters"]["capture_fields_compared"] = _check_burst_capture_conditions(inputs)
            check()
            metrics, maps = _calculate(sdk, request, arrays, details["parameters"], check)
            check()
            for name, value in metrics.items():
                if not np.isfinite(value):
                    raise ValueError(f"Analysis metric {name} is not finite")
            if request.save_maps:
                with path.open("xb") as stream:
                    cleanup.callback(path.unlink, missing_ok=True)
                    np.savez(stream, **maps)
            check()
        except _Cancelled as error:
            record = archive.finish("cancelled", diagnostic=str(error), details=details)
            return AnalysisResult(archive.directory, record, {})
        except Exception as error:
            record = archive.finish("failed", diagnostic=str(error), details=details)
            return AnalysisResult(archive.directory, record, {})

        details.update(metrics=metrics, units=_units(metrics), maps_npz=path.name if request.save_maps else None)
        record = archive.finish("completed", details=details)
        cleanup.pop_all()
    return AnalysisResult(archive.directory, record, maps)
