"""Cmax 转折点选点脚本（自包含 · 零 Qt · 零第三方依赖）。

1:1 对齐 ``optmeas-usb/production_test/ProductionPointSelection.cpp`` 中的
``findProductionCmaxTurningPoint``：先按帧频筛出同一帧频的扫描点，再校验积分时间严格
递增且等间隔、GPOL 一致、图像均值 / GPOL 值域合法，最后用**二阶差分最小值**取转折点
（两次相邻差分后下降趋势开始收敛的点即为 Cmax 工作点）。

在此之上补齐产测需要的半阱投影（与 C++ 的「半阱查找」同源口径）：

* ``half_well_dn = (min_mean + cmax_dn) / 2``：扫描区间最小值（Cmin）与 Cmax 的中点；
* ``tint_half_well_us``：扫描点中均值最接近 ``half_well_dn`` 的实测积分时间；
* ``recommended_hz``：该积分时间超过 50 Hz 允许的 19500 μs 上限时降到 20 Hz，否则保持 50 Hz。

契约::

    def run(ctx, inputs, params) -> dict

参数（``params``）：
    points          扫描点列表；缺省读 ``inputs["scan_points"]``
    frame_rate_hz   目标帧频（默认 50 Hz）；扫描点自带 ``frame_rate_hz`` 时以点为准
    fail_on_invalid ``True`` 时选点无效直接抛 ``RuntimeError(原因)``，让流程以 ``FAILED``
                    收尾（运行器状态栏与日志必须显示真实原因，不能显示「完成」）；
                    默认 ``False``，只返回结构化 ``cmax_valid=False`` 供离线向量核对。

返回（全部标量，便于直接绑定 KPI）：
    ``cmax_valid``、``cmax_method``、``cmax_turning_point``（1 基序号）、
    ``cmax_turning_integration_us``、``cmax_second_difference_dn``、``cmax_dn``、
    ``gpol_v``、``half_well_dn``、``tint_half_well_us``、``recommended_hz``、
    ``cmax_invalid_reason``、``cmax_result``（汇总字典）。

无效时的口径与 C++ 一致：默认不抛异常，只把 ``cmax_valid`` 置 ``False`` 并带上
``cmax_invalid_reason``；产测流程里显式传 ``fail_on_invalid=True`` 时则抛
``RuntimeError(原因)``，使运行器以 ``FAILED`` 结束并把原因显示在状态栏与日志。
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

#: 与 C++ ``CmaxTurningPoint::toJson()`` 完全一致的方法标签。
CMAX_METHOD = "mean_minimum_second_difference"

#: 50 Hz 下 500 μs 空白余量对应的积分时间上限（μs）。
HALF_WELL_HZ_THRESHOLD_US = 19500.0

REASON_BAD_VALUE = "扫描数据含无效积分时间、图像均值或GPOL"
REASON_ORDER = "扫描积分时间未严格递增或GPOL不一致"
REASON_STEP = "二阶差分要求积分时间等间隔"
REASON_COUNT = "二阶差分至少需要3个有效扫描点"


def _finite(value: Any) -> float | None:
    """Best-effort finite float; ``None`` for blanks / bools / non-numeric text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _int_param(value: Any, default: int) -> int:
    number = _finite(value)
    return default if number is None else int(number)


def _flag(value: Any, default: bool = False) -> bool:
    """Tolerant boolean (JSON bool / 数字 / ``"true"`` 文案均可，绝不把 ``"false"`` 当 ``True``)。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "是", "真"):
        return True
    if text in ("", "0", "false", "no", "off", "否", "假"):
        return False
    return default


def _points(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> list:
    raw = params.get("points")
    if not isinstance(raw, (list, tuple)) or not raw:
        raw = inputs.get("scan_points")
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _invalid(reason: str, *, fail_on_invalid: bool = False) -> dict:
    """Same shape as a valid result so every bound KPI keeps a stable contract.

    With ``fail_on_invalid`` the rejection is raised so ``RunnerEngine`` marks the node
    (and the flow) as ``FAILED`` with this exact reason instead of a silent 「完成」.
    """
    if fail_on_invalid:
        raise RuntimeError(reason)
    return {
        "cmax_valid": False,
        "cmax_method": CMAX_METHOD,
        "cmax_turning_point": None,
        "cmax_turning_integration_us": None,
        "cmax_second_difference_dn": None,
        "cmax_dn": None,
        "gpol_v": None,
        "half_well_dn": None,
        "tint_half_well_us": None,
        "recommended_hz": None,
        "cmax_invalid_reason": reason,
        "cmax_result": {
            "cmax_valid": False,
            "cmax_method": CMAX_METHOD,
            "cmax_invalid_reason": reason,
        },
    }


def _select(points: Sequence, frame_rate_hz: int) -> tuple[list[tuple[int, float, float, float]], str]:
    """Filter + validate the scan exactly like the C++ loop (same order, same reasons)."""
    selected: list[tuple[int, float, float, float]] = []  # (原始序号, tint, gpol, mean)
    for index, raw in enumerate(points):
        point = raw if isinstance(raw, Mapping) else {}
        point_hz = point.get("frame_rate_hz", frame_rate_hz)
        if _int_param(point_hz, frame_rate_hz) != frame_rate_hz:
            continue
        tint = _finite(point.get("integration_us"))
        mean = _finite(point.get("mean_dn"))
        gpol = _finite(point.get("gpol_v"))
        if (
            tint is None
            or tint <= 0
            or mean is None
            or mean < 0
            or mean > 65535
            or gpol is None
            or gpol < 0
            or gpol > 3.3
        ):
            return selected, REASON_BAD_VALUE
        if selected and (tint <= selected[-1][1] or abs(gpol - selected[0][2]) > 1e-6):
            return selected, REASON_ORDER
        if (
            len(selected) >= 2
            and abs((tint - selected[-1][1]) - (selected[1][1] - selected[0][1])) > 1e-6
        ):
            return selected, REASON_STEP
        selected.append((index, tint, gpol, mean))
    return selected, ""


def _turning_point(selected: Sequence[tuple[int, float, float, float]]) -> tuple[int, float]:
    """Lowest second difference wins; the first minimum is kept (``difference < minimum``)."""
    chosen = 2
    minimum = math.inf
    for position in range(2, len(selected)):
        difference = (
            selected[position][3] - 2 * selected[position - 1][3] + selected[position - 2][3]
        )
        if difference < minimum:
            minimum = difference
            chosen = position
    return chosen, minimum


def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Return the Cmax turning point plus the projected half-well working point."""
    inputs = inputs if isinstance(inputs, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    frame_rate_hz = _int_param(params.get("frame_rate_hz", 50), 50)
    fail_on_invalid = _flag(params.get("fail_on_invalid", False))
    points = _points(params, inputs)

    selected, reason = _select(points, frame_rate_hz)
    if not reason and len(selected) < 3:
        reason = REASON_COUNT
    if reason:
        return _invalid(reason, fail_on_invalid=fail_on_invalid)

    chosen, minimum = _turning_point(selected)
    index, tint, gpol, mean_dn = selected[chosen]

    min_mean = min(point[3] for point in selected)
    half_well_dn = (min_mean + mean_dn) / 2.0
    nearest_tint = tint
    best_distance = math.inf
    for point in selected:
        distance = abs(point[3] - half_well_dn)
        if distance < best_distance:
            best_distance = distance
            nearest_tint = point[1]
    recommended_hz = 20 if nearest_tint > HALF_WELL_HZ_THRESHOLD_US else 50

    result = {
        "cmax_valid": True,
        "cmax_method": CMAX_METHOD,
        "cmax_turning_point": index + 1,
        "cmax_turning_integration_us": tint,
        "cmax_second_difference_dn": minimum,
        "cmax_dn": mean_dn,
        "gpol_v": gpol,
        "half_well_dn": half_well_dn,
        "tint_half_well_us": nearest_tint,
        "recommended_hz": recommended_hz,
        "cmax_invalid_reason": "",
    }
    # 汇总字典与 C++ ``toJson()`` 同源，另加半阱投影字段，可直接进 HTML 报告。
    result["cmax_result"] = {
        "cmax_valid": True,
        "cmax_method": CMAX_METHOD,
        "cmax_turning_point": index + 1,
        "cmax_turning_integration_us": tint,
        "cmax_second_difference_dn": minimum,
        "gpol_v": gpol,
        "cmax_dn": mean_dn,
        "half_well_dn": half_well_dn,
        "tint_half_well_us": nearest_tint,
        "recommended_hz": recommended_hz,
    }
    return result
