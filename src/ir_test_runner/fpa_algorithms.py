"""``FPA改`` production-test algorithms and acceptance criteria (zero Qt).

This module makes the ``FPA改`` production-test flow declarative: the four node kinds below
replace the hand-written Runner Python that used to decide stability, hunt the half-well
integration time, build the two-point KB correction and export the run summary. Each node
is a pure function over flow variables / images, so the same table serves simulation, the
offscreen runner and a real station.

Nodes
-----
``analysis.stability_check``
    Blackbody / diode temperature stability plus the cooler pump-down slope criterion
    (``二类生产测试程序流程.xlsx`` ``FPA改`` R01/R02/R08/R13).
``analysis.half_well_search``
    Integration-time sweep -> half-well DN and the 50 Hz / 20 Hz recommendation (R20/R21).
``analysis.kb_nuc``
    Two-point (K/B) non-uniformity correction of one mean frame, with graceful
    single-point / unavailable-reference fallbacks.
``file.export_fpa_report``
    Atomic UTF-8-SIG ``指标,数值`` CSV + JSON KPI summary with a table-bindable row list.

Design rules
------------
* **Zero Qt.** No GUI/plotting import exists here, so the module stays importable from a
  plain headless Python process and its handlers run inside the runner engine.
* **No hidden I/O.** Every path, threshold and series comes from the node parameters or
  from the caller's flow variables; nothing is read from disk except the report target.
* **Never fake a pass.** Missing or non-finite measurements raise instead of quietly
  reporting ``stable``/``within_tolerance``, and each result carries the tolerance and
  sample count that produced it so the run log can explain the verdict.
"""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterable, Sequence

from ir_test_designer.core.modules import (
    ModuleRegistry,
    ModuleSpec,
    OutputPortDef,
    ParamDef,
)
from ir_test_runner.context import NodeHandler, RunContext

try:  # numpy is a declared dependency; keep the module importable without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


STABILITY_CRITERIA = ("blackbody", "diode_temp", "cooler_slope")

#: Blackbody rule (``FPA改`` R01/R02): <= 35 C absolute, above that a relative floor.
DEFAULT_BLACKBODY_SETPOINT_C = 20.0
DEFAULT_BLACKBODY_MIN_POINTS = 30
DEFAULT_BLACKBODY_TAIL_POINTS = 15
DEFAULT_BLACKBODY_ABSOLUTE_TOLERANCE_C = 0.002
DEFAULT_BLACKBODY_RELATIVE_TOLERANCE = 0.0004
DEFAULT_BLACKBODY_RELATIVE_FROM_C = 35.0

#: Diode temperature rule (``FPA改`` R08): 10 points, span < 0.01 K.
DEFAULT_DIODE_MIN_POINTS = 10
DEFAULT_DIODE_TAIL_POINTS = 10
DEFAULT_DIODE_TOLERANCE_K = 0.01

#: Cooler slope rule (``FPA改`` R13): after the current drops below 0.35 A, |slope| <= 0.005.
DEFAULT_COOLER_MIN_POINTS = 10
DEFAULT_COOLER_TAIL_POINTS = 10
DEFAULT_COOLER_CURRENT_THRESHOLD_A = 0.35
DEFAULT_COOLER_TOLERANCE = 0.005

#: Half-well search (``FPA改`` R20/R21).
DEFAULT_HALF_WELL_CMIN = 0.0
DEFAULT_HALF_WELL_TOLERANCE_DN = 500.0
DEFAULT_MAX_50HZ_US = 19500.0
DEFAULT_RECOMMENDED_HZ_50 = 50
DEFAULT_RECOMMENDED_HZ_20 = 20

#: KB two-point NUC defaults.
DEFAULT_KB_LOW_VAR = "mean_low"
DEFAULT_KB_HIGH_VAR = "mean_high"
DEFAULT_KB_FRAME_VAR = "mean_image"
KB_MIN_RESPONSE_DN = 1e-6

#: Report export defaults.
DEFAULT_REPORT_DIR = "output"
DEFAULT_REPORT_PREFIX = "fpa_report"
#: Standard ``FPA改`` acceptance KPIs shown on the production summary page/table.
FPA_REPORT_FIELDS: tuple[str, ...] = (
    "mean_dn",
    "rms_mean_dn",
    "img_over_count",
    "rms_over_count",
    "dmm_voltage",
    "fpa_pass",
    "cmin",
    "cmax",
    "half_well_dn",
    "tint_half_well_us",
)
REPORT_CSV_HEADER = ("指标", "数值")
REPORT_CSV_SUFFIX = ".csv"
REPORT_JSON_SUFFIX = ".json"
CSV_BOM = b"\xef\xbb\xbf"
JSON_INDENT = 2


FPA_ALGORITHM_MODULES: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        module_id="analysis.stability_check",
        name="稳定判据判定",
        category="分析",
        description="按 FPA改 判据判定黑体温度 / 二极管温度 / 制冷机电流斜率是否稳定",
        inputs=(),
        params=(
            ParamDef(
                "criterion",
                "enum",
                "blackbody",
                choices=STABILITY_CRITERIA,
                description="判据 blackbody/diode_temp/cooler_slope",
            ),
            ParamDef("samples", "list", None, description="采样序列（数值列表或变量名）"),
            ParamDef(
                "setpoint",
                "float",
                DEFAULT_BLACKBODY_SETPOINT_C,
                "C",
                description="黑体设定温度（决定 0.002 C / 相对容差）",
            ),
            ParamDef(
                "min_points",
                "int",
                None,
                description="最少采样点数；缺省按判据取 30/10/10",
            ),
            ParamDef(
                "tail_points",
                "int",
                None,
                description="尾部判定点数；缺省按判据取 15/10/10",
            ),
            ParamDef(
                "tolerance",
                "float",
                None,
                description="容差覆盖值；缺省按判据与设定点推导",
            ),
            ParamDef(
                "current_threshold_a",
                "float",
                DEFAULT_COOLER_CURRENT_THRESHOLD_A,
                "A",
                description="cooler_slope 起始点电流门限",
            ),
        ),
        outputs=(
            OutputPortDef("stable", "bool"),
            OutputPortDef("criterion", "str"),
            OutputPortDef("tail_span", "float"),
            OutputPortDef("slope", "float", unit="1/point"),
            OutputPortDef("tolerance", "float"),
            OutputPortDef("sample_count", "int"),
        ),
    ),
    ModuleSpec(
        module_id="analysis.half_well_search",
        name="积分时间扫描/半阱查找",
        category="分析",
        description="按积分时间扫描的均值/RMS 求半阱码值与 50Hz/20Hz 建议",
        inputs=(),
        params=(
            ParamDef("tint_us_list", "list", None, description="积分时间序列（数值列表或变量名）"),
            ParamDef("mean_dn_list", "list", None, description="各积分时间的均值序列或变量名"),
            ParamDef("rms_dn_list", "list", None, description="各积分时间的 RMS 序列或变量名"),
            ParamDef("cmin", "float", DEFAULT_HALF_WELL_CMIN, "DN", description="暗场最小码值"),
            ParamDef(
                "tolerance_dn",
                "float",
                DEFAULT_HALF_WELL_TOLERANCE_DN,
                "DN",
                description="半阱匹配容差",
            ),
            ParamDef(
                "max_50hz_us",
                "float",
                DEFAULT_MAX_50HZ_US,
                "us",
                description="50Hz 可用积分时间上限",
            ),
        ),
        outputs=(
            OutputPortDef("cmin", "float", unit="DN"),
            OutputPortDef("cmax", "float", unit="DN"),
            OutputPortDef("half_well_dn", "float", unit="DN"),
            OutputPortDef("tint_at_cmax_us", "float", unit="us"),
            OutputPortDef("tint_half_well_us", "float", unit="us"),
            OutputPortDef("within_tolerance", "bool"),
            OutputPortDef("recommended_hz", "int", unit="Hz"),
        ),
    ),
    ModuleSpec(
        module_id="analysis.kb_nuc",
        name="KB 两点校正",
        category="分析",
        description="用高低温均值帧求逐像素 K/B 增益偏置并输出二维校正图像",
        inputs=(),
        params=(
            ParamDef("mean_low_var", "str", DEFAULT_KB_LOW_VAR, description="低温均值帧变量名"),
            ParamDef("mean_high_var", "str", DEFAULT_KB_HIGH_VAR, description="高温均值帧变量名"),
            ParamDef("frame_var", "str", DEFAULT_KB_FRAME_VAR, description="待校正二维图像变量名"),
        ),
        outputs=(
            OutputPortDef("nuc_image", "array", unit="DN"),
            OutputPortDef("k_mean", "float"),
            OutputPortDef("b_mean", "float", unit="DN"),
            OutputPortDef("nuc_mean_dn", "float", unit="DN"),
            OutputPortDef("nuc_std_dn", "float", unit="DN"),
        ),
    ),
    ModuleSpec(
        module_id="file.export_fpa_report",
        name="导出产测汇总报表",
        category="文件操作",
        description="原子写出 FPA 产测 KPI 的 UTF-8-SIG CSV 与 JSON 汇总（含表格行集）",
        inputs=(),
        params=(
            ParamDef("output_dir", "str", DEFAULT_REPORT_DIR, description="报表输出目录"),
            ParamDef("prefix", "str", DEFAULT_REPORT_PREFIX, description="报表文件名前缀"),
            ParamDef(
                "fields",
                "list",
                None,
                description="KPI 字段名列表；缺省为标准 FPA 产测指标",
            ),
        ),
        outputs=(
            OutputPortDef("csv_path", "str"),
            OutputPortDef("json_path", "str"),
            OutputPortDef("summary_table", "array"),
            OutputPortDef("row_count", "int"),
            OutputPortDef("ok", "bool"),
        ),
    ),
)


# --------------------------------------------------------------------------- value helpers


def _as_float(value: Any, default: float | None = None) -> float | None:
    """Best-effort finite float; ``default`` is returned for blanks/booleans/non-finite text."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            value = float(text)
        except ValueError:
            return default
    if isinstance(value, (int, float)) and np is not None and np.isfinite(float(value)):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value) if value == value else default  # NaN-tolerant without numpy
    return default


def _as_int(value: Any, default: int) -> int:
    number = _as_float(value, None)
    return default if number is None else int(number)


def _as_text(value: Any, default: str = "") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip()
    return text or default


def _criterion(value: Any) -> str:
    """Normalize the criterion combo value; unknown labels fail loudly with the choices."""
    text = _as_text(value, "blackbody").lower()
    if text in STABILITY_CRITERIA:
        return text
    raise ValueError(f"未知的稳定判据: {value!r}（可选 {', '.join(STABILITY_CRITERIA)}）")


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` through a same-directory temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- variable access


def _lookup_var(ctx: RunContext | None, session: Any, name: str) -> Any:
    """Flow variable by name: ``ctx.vars`` first, then ``session.runtime_vars``.

    The runner publishes outputs both flat and per module id, so a nested hit counts too.
    """
    if not name:
        return None
    if ctx is not None and name in ctx.vars:
        return ctx.vars[name]
    runtime = getattr(session, "runtime_vars", None) if session is not None else None
    if not isinstance(runtime, dict):
        return None
    if name in runtime:
        return runtime[name]
    for outputs in runtime.values():
        if isinstance(outputs, dict) and name in outputs:
            return outputs[name]
    return None


def _float_series(
    value: Any,
    what: str,
    ctx: RunContext | None,
    session: Any,
) -> list[float]:
    """Resolve a numeric series (list/tuple/ndarray or a variable name) into floats."""
    resolved = value
    if isinstance(value, str):
        resolved = _lookup_var(ctx, session, value.strip())
        if resolved is None:
            raise KeyError(f"未找到{what}变量: {value}")
    if resolved is None:
        return []
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise RuntimeError(f"{what}需要 NumPy")
    array = np.asarray(resolved, dtype="float64").ravel()
    if array.size and not np.all(np.isfinite(array)):
        raise ValueError(f"{what}包含非有限值，无法判定")
    return [float(item) for item in array]


def _resolve_image(value: Any, what: str, ctx: RunContext | None, session: Any) -> Any:
    """Resolve a 2D image (variable name or array); ``None`` when nothing is bound."""
    resolved = value
    if isinstance(value, str):
        resolved = _lookup_var(ctx, session, value.strip())
        if resolved is None:
            return None
    if resolved is None:
        return None
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise RuntimeError(f"{what}需要 NumPy")
    array = np.asarray(resolved, dtype="float64")
    if array.ndim == 3 and array.shape[0] == 1:
        array = array[0]
    if array.ndim != 2:
        raise ValueError(
            f"{what}必须是二维图像，实际形状 {tuple(int(item) for item in array.shape)}"
        )
    return array if array.size else None


# --------------------------------------------------------------------------- statistics


def _tail(values: Sequence[float], tail_points: int) -> list[float]:
    count = max(1, abs(int(tail_points)))
    return list(values[-count:])


def _span(values: Sequence[float]) -> float:
    return float(max(values) - min(values))


def _max_abs_deviation(values: Sequence[float]) -> float:
    mean = sum(values) / len(values)
    return float(max(abs(value - mean) for value in values))


def _slope(values: Sequence[float]) -> float:
    """Least-squares slope over ``values`` against the sample index (0 for a single point)."""
    if len(values) < 2:  # pragma: no cover - callers keep >= 2 tail points
        return 0.0
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise RuntimeError("斜率拟合需要 NumPy")
    x = np.arange(len(values), dtype="float64")
    coefficients = np.polyfit(x, np.asarray(values, dtype="float64"), 1)
    return float(coefficients[0])


def _blackbody_tolerance(setpoint: float) -> float:
    """0.002 C at or below 35 C, otherwise 0.04 % of the setpoint (``FPA改`` R01/R02)."""
    if setpoint <= DEFAULT_BLACKBODY_RELATIVE_FROM_C:
        return DEFAULT_BLACKBODY_ABSOLUTE_TOLERANCE_C
    return float(setpoint) * DEFAULT_BLACKBODY_RELATIVE_TOLERANCE


def _default_min_points(criterion: str) -> int:
    return {
        "blackbody": DEFAULT_BLACKBODY_MIN_POINTS,
        "diode_temp": DEFAULT_DIODE_MIN_POINTS,
        "cooler_slope": DEFAULT_COOLER_MIN_POINTS,
    }[criterion]


def _default_tail_points(criterion: str) -> int:
    return {
        "blackbody": DEFAULT_BLACKBODY_TAIL_POINTS,
        "diode_temp": DEFAULT_DIODE_TAIL_POINTS,
        "cooler_slope": DEFAULT_COOLER_TAIL_POINTS,
    }[criterion]


def _default_tolerance(criterion: str, setpoint: float) -> float:
    if criterion == "blackbody":
        return _blackbody_tolerance(setpoint)
    if criterion == "diode_temp":
        return DEFAULT_DIODE_TOLERANCE_K
    return DEFAULT_COOLER_TOLERANCE


# --------------------------------------------------------------------------- pure algorithms


def evaluate_stability(
    samples: Sequence[float],
    criterion: str = "blackbody",
    *,
    setpoint: float = DEFAULT_BLACKBODY_SETPOINT_C,
    min_points: int | None = None,
    tail_points: int | None = None,
    tolerance: float | None = None,
    current_threshold_a: float = DEFAULT_COOLER_CURRENT_THRESHOLD_A,
) -> dict[str, Any]:
    """Apply one ``FPA改`` stability rule to an ordered measurement series.

    * ``blackbody``: at least ``min_points`` samples and the tail's maximum deviation from
      its own mean within the tolerance (0.002 C, or 0.04 % of the setpoint above 35 C).
    * ``diode_temp``: at least ``min_points`` samples and a tail span strictly below the
      tolerance (0.01 K).
    * ``cooler_slope``: keep the samples from the first reading below
      ``current_threshold_a`` (all samples when the series never crosses it), then require
      ``|slope| <= tolerance`` (0.005) over the tail.

    ``sample_count`` reports the points actually judged (post threshold filter), and an
    over-specified ``min_points`` can never be satisfied by fewer samples.
    """
    criterion = _criterion(criterion)
    values = [float(value) for value in samples]
    if not values:
        raise RuntimeError("稳定判据判定需要非空采样序列")
    limit = _default_min_points(criterion) if min_points is None else int(min_points)
    tail_count = _default_tail_points(criterion) if tail_points is None else int(tail_points)
    limit = max(1, limit)
    tail_count = max(2, tail_count)

    judged = values
    if criterion == "cooler_slope":
        threshold = float(current_threshold_a)
        start = next(
            (index for index, value in enumerate(values) if value < threshold), 0
        )
        judged = values[start:]

    tail = _tail(judged, tail_count)
    span = _span(tail)
    slope = _slope(tail)
    allowed = (
        _default_tolerance(criterion, float(setpoint))
        if tolerance is None
        else float(tolerance)
    )

    enough = len(judged) >= limit
    if criterion == "blackbody":
        stable = enough and _max_abs_deviation(tail) <= allowed
    elif criterion == "diode_temp":
        stable = enough and span < allowed
    else:
        stable = enough and abs(slope) <= allowed
    return {
        "stable": bool(stable),
        "criterion": criterion,
        "tail_span": float(span),
        "slope": float(slope),
        "tolerance": float(allowed),
        "sample_count": int(len(judged)),
    }


def search_half_well(
    tint_us: Sequence[float],
    mean_dn: Sequence[float],
    rms_dn: Sequence[float],
    *,
    cmin: float = DEFAULT_HALF_WELL_CMIN,
    tolerance_dn: float = DEFAULT_HALF_WELL_TOLERANCE_DN,
    max_50hz_us: float = DEFAULT_MAX_50HZ_US,
) -> dict[str, Any]:
    """Locate the half-well integration time from one integration-time sweep.

    The RMS peak marks the full-well end (``cmax`` at ``tint_at_cmax_us``); the half-well
    DN is the midpoint between ``cmin`` and ``cmax``; the sweep point whose mean is closest
    to it gives ``tint_half_well_us``. Above ``max_50hz_us`` the 20 Hz branch is recommended.
    """
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise RuntimeError("半阱查找需要 NumPy")
    tints = [float(value) for value in tint_us]
    means = [float(value) for value in mean_dn]
    rms = [float(value) for value in rms_dn]
    if not tints and not means and not rms:
        raise RuntimeError("半阱查找需要非空积分时间扫描序列")
    if not (len(tints) == len(means) == len(rms)):
        raise ValueError(
            "积分时间/均值/RMS 序列长度必须一致: "
            f"{len(tints)}/{len(means)}/{len(rms)}"
        )
    peak_index = int(np.argmax(np.asarray(rms, dtype="float64")))
    cmax = float(means[peak_index])
    floor = float(cmin)
    half_well = (floor + cmax) / 2.0
    deviations = np.abs(np.asarray(means, dtype="float64") - half_well)
    best_index = int(np.argmin(deviations))
    tint_half = float(tints[best_index])
    within = abs(float(means[best_index]) - half_well) <= abs(float(tolerance_dn))
    recommended_hz = (
        DEFAULT_RECOMMENDED_HZ_20
        if tint_half > float(max_50hz_us)
        else DEFAULT_RECOMMENDED_HZ_50
    )
    return {
        "cmin": floor,
        "cmax": cmax,
        "half_well_dn": float(half_well),
        "tint_at_cmax_us": float(tints[peak_index]),
        "tint_half_well_us": tint_half,
        "within_tolerance": bool(within),
        "recommended_hz": int(recommended_hz),
    }


def apply_kb_nuc(frame: Any, mean_low: Any = None, mean_high: Any = None) -> dict[str, Any]:
    """Two-point K/B non-uniformity correction of ``frame`` (``(H, W) float32`` output).

    ``K = mean(mean_high - mean_low) / max(mean_high - mean_low, 1e-6)`` (element-wise, so a
    pixel with no response keeps a finite gain) and ``B = mean(mean_low) - K * mean_low``;
    the corrected image is ``(frame - mean_low) * K + mean(mean_low)``.

    Fallbacks keep the node usable in a single-point room test: one reference frame only
    becomes a single-point offset correction (``K = 1``), and with no usable reference the
    frame passes through unchanged so downstream uniformity checks still get a valid image.
    """
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise RuntimeError("KB 两点校正需要 NumPy")
    if frame is None:
        raise RuntimeError("KB 两点校正需要二维图像（frame_var）")
    data = np.asarray(frame, dtype="float64")
    if data.ndim != 2:
        shape = tuple(int(item) for item in data.shape)
        raise ValueError(f"KB 两点校正图像必须是二维图像，实际形状 {shape}")
    low = None if mean_low is None else np.asarray(mean_low, dtype="float64")
    high = None if mean_high is None else np.asarray(mean_high, dtype="float64")
    compatible = (
        low is not None
        and high is not None
        and low.shape == data.shape
        and high.shape == data.shape
    )

    if compatible:
        response = high - low
        gain = float(response.mean()) / np.maximum(response, KB_MIN_RESPONSE_DN)
        offset = float(low.mean()) - gain * low
        corrected = (data - low) * gain + float(low.mean())
    else:
        reference = None
        for candidate in (low, high):
            if candidate is not None and candidate.shape == data.shape:
                reference = candidate
                break
        gain = np.ones_like(data)
        if reference is not None:
            offset = float(reference.mean()) - reference
            corrected = (data - reference) + float(reference.mean())
        else:
            offset = np.zeros_like(data)
            corrected = data.copy()

    nuc_image = np.ascontiguousarray(corrected.astype(np.float32))
    return {
        "nuc_image": nuc_image,
        "k_mean": float(np.asarray(gain, dtype="float64").mean()),
        "b_mean": float(np.asarray(offset, dtype="float64").mean()),
        "nuc_mean_dn": float(nuc_image.astype("float64").mean()),
        "nuc_std_dn": float(nuc_image.astype("float64").std()),
    }


# --------------------------------------------------------------------------- report helpers


def _report_fields(value: Any) -> list[str]:
    """Requested KPI names: list/tuple of names, comma text, or the standard FPA defaults."""
    if value is None:
        return list(FPA_REPORT_FIELDS)
    if isinstance(value, str):
        items: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        items = [value]
    names: list[str] = []
    for item in items:
        name = _as_text(item)
        if name and name not in names:
            names.append(name)
    return names or list(FPA_REPORT_FIELDS)


def _report_stem(prefix: str) -> str:
    """Bare file stem for the report pair (never a path fragment, never a doubled suffix)."""
    stem = Path(prefix or DEFAULT_REPORT_PREFIX).name
    lowered = stem.lower()
    for suffix in (REPORT_CSV_SUFFIX, REPORT_JSON_SUFFIX, ".tmp"):
        if lowered.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem.strip() or DEFAULT_REPORT_PREFIX


def _plain_value(value: Any) -> Any:
    """NumPy scalar/array -> plain (recursively JSON-friendly) Python value."""
    if np is not None:
        if isinstance(value, np.generic):
            value = value.item()
        elif isinstance(value, np.ndarray):
            value = value.tolist()
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, (list, tuple)):
        return [_plain_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain_value(item) for key, item in value.items()}
    return str(value)


def _report_cell(value: Any) -> str:
    """One CSV/table cell: numbers as text, blanks for missing, JSON for containers."""
    plain = _plain_value(value)
    if plain is None:
        return ""
    if isinstance(plain, (list, dict)):
        return json.dumps(plain, ensure_ascii=False)
    return str(plain)


# --------------------------------------------------------------------------- handler builder


def build_fpa_algorithm_handlers(session: Any) -> dict[str, NodeHandler]:
    """Build the ``FPA改`` algorithm/criteria handler table for ``session``.

    ``session`` only needs the duck-typed ``runtime_vars`` mapping the runner maintains;
    ``None`` is valid when the flow publishes everything through ``RunContext.vars``.
    """

    # -- analysis.stability_check ------------------------------------------
    def stability_check(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        criterion = _criterion(params.get("criterion"))
        samples = _float_series(params.get("samples"), "采样", ctx, session)
        if not samples:
            raise RuntimeError("稳定判据判定需要非空采样序列（samples）")
        setpoint = _as_float(params.get("setpoint"), DEFAULT_BLACKBODY_SETPOINT_C)
        min_points = _as_float(params.get("min_points"), None)
        tail_points = _as_float(params.get("tail_points"), None)
        tolerance = _as_float(params.get("tolerance"), None)
        threshold = _as_float(
            params.get("current_threshold_a"), DEFAULT_COOLER_CURRENT_THRESHOLD_A
        )
        return evaluate_stability(
            samples,
            criterion,
            setpoint=setpoint if setpoint is not None else DEFAULT_BLACKBODY_SETPOINT_C,
            min_points=None if min_points is None else int(min_points),
            tail_points=None if tail_points is None else int(tail_points),
            tolerance=tolerance,
            current_threshold_a=(
                threshold if threshold is not None else DEFAULT_COOLER_CURRENT_THRESHOLD_A
            ),
        )

    # -- analysis.half_well_search -----------------------------------------
    def half_well_search(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        tints = _float_series(params.get("tint_us_list"), "积分时间", ctx, session)
        means = _float_series(params.get("mean_dn_list"), "均值", ctx, session)
        rms = _float_series(params.get("rms_dn_list"), "RMS", ctx, session)
        cmin = _as_float(params.get("cmin"), DEFAULT_HALF_WELL_CMIN)
        tolerance_dn = _as_float(params.get("tolerance_dn"), DEFAULT_HALF_WELL_TOLERANCE_DN)
        max_50hz = _as_float(params.get("max_50hz_us"), DEFAULT_MAX_50HZ_US)
        return search_half_well(
            tints,
            means,
            rms,
            cmin=cmin if cmin is not None else DEFAULT_HALF_WELL_CMIN,
            tolerance_dn=(
                tolerance_dn if tolerance_dn is not None else DEFAULT_HALF_WELL_TOLERANCE_DN
            ),
            max_50hz_us=max_50hz if max_50hz is not None else DEFAULT_MAX_50HZ_US,
        )

    # -- analysis.kb_nuc ---------------------------------------------------
    def kb_nuc(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        frame = _resolve_image(
            params.get("frame_var", DEFAULT_KB_FRAME_VAR), "KB 校正图像", ctx, session
        )
        if frame is None:
            raise RuntimeError(
                f"KB 两点校正需要二维图像变量 {params.get('frame_var', DEFAULT_KB_FRAME_VAR)!r}"
            )
        low = _resolve_image(
            params.get("mean_low_var", DEFAULT_KB_LOW_VAR), "低温均值帧", ctx, session
        )
        high = _resolve_image(
            params.get("mean_high_var", DEFAULT_KB_HIGH_VAR), "高温均值帧", ctx, session
        )
        return apply_kb_nuc(frame, low, high)

    # -- file.export_fpa_report --------------------------------------------
    def export_fpa_report(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        directory = Path(_as_text(params.get("output_dir"), DEFAULT_REPORT_DIR)).expanduser()
        if not directory.is_absolute():
            directory = (Path.cwd() / directory).resolve()
        stem = _report_stem(_as_text(params.get("prefix"), DEFAULT_REPORT_PREFIX))
        fields = _report_fields(params.get("fields"))

        kpis: dict[str, Any] = {}
        missing: list[str] = []
        for name in fields:
            value = _lookup_var(ctx, session, name)
            if value is None:
                missing.append(name)
                continue
            kpis[name] = _plain_value(value)
        summary_table = [
            {"指标": name, "数值": value} for name, value in kpis.items()
        ]

        csv_buffer = io.StringIO()
        writer = csv.writer(csv_buffer, lineterminator="\r\n")
        writer.writerow(REPORT_CSV_HEADER)
        for name, value in kpis.items():
            writer.writerow([name, _report_cell(value)])
        csv_path = directory / f"{stem}{REPORT_CSV_SUFFIX}"
        json_path = directory / f"{stem}{REPORT_JSON_SUFFIX}"
        _atomic_write_bytes(csv_path, CSV_BOM + csv_buffer.getvalue().encode("utf-8"))

        payload = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "prefix": stem,
            "kpis": kpis,
            "summary_table": summary_table,
            "missing_fields": missing,
        }
        _atomic_write_bytes(
            json_path,
            json.dumps(payload, ensure_ascii=False, indent=JSON_INDENT).encode("utf-8") + b"\n",
        )
        return {
            "csv_path": str(csv_path),
            "json_path": str(json_path),
            "summary_table": summary_table,
            "row_count": len(summary_table),
            "ok": True,
        }

    return {
        "analysis.stability_check": stability_check,
        "analysis.half_well_search": half_well_search,
        "analysis.kb_nuc": kb_nuc,
        "file.export_fpa_report": export_fpa_report,
    }


# --------------------------------------------------------------------------- registry


def register_fpa_algorithm_modules(registry: ModuleRegistry) -> ModuleRegistry:
    """Register the ``FPA改`` algorithm / criteria / report modules (idempotent)."""
    for spec in FPA_ALGORITHM_MODULES:
        if not registry.has(spec.module_id):
            registry.register(spec)
    return registry


__all__ = [
    "FPA_ALGORITHM_MODULES",
    "FPA_REPORT_FIELDS",
    "STABILITY_CRITERIA",
    "apply_kb_nuc",
    "build_fpa_algorithm_handlers",
    "evaluate_stability",
    "register_fpa_algorithm_modules",
    "search_half_well",
]
