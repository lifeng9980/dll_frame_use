"""GPOL3 自动选点脚本（自包含 · 零 Qt · 零第三方依赖）。

1:1 对齐 ``optmeas-usb/production_test/ProductionPointSelection.cpp`` 中的
``findProductionGpol3``：针对 120 ℃ GPOL 响应曲线，先做 5 点滑动平均，再找最陡下降段，
要求曲线跨度足够、两端存在平台，然后从最陡点向前回溯到「下降速度达到最大值 10%」的
前缘，并把该前缘实测点作为 Gpol3 工作电压。

校验口径（与 C++ 完全一致，含顺序与容差）：

* 电压严格递增、``0 ≤ v ≤ 3.3``、``0 ≤ mean_dn ≤ 65535`` → 否则「含无效数据或电压未严格递增」；
* 至少 12 个点 → 否则「GPOL扫描点不足，无法识别完整下降段」；
* 相邻步长偏差 ≤ ``max(1e-6, step * 0.01)`` → 否则「GPOL扫描间隔不均匀」；
* 跨度 ≥ 1000 DN、最陡点不在两端、单段下降量 ≥ 跨度 1.5%、两端平台斜率 ≤ 最陡斜率的 20%
  → 否则「缺少明显的主下降段或两端平台」；
* 回溯后须满足 ``1 < crossing < steep`` 且两端都有至少半个跨度的落差
  → 否则「未找到主下降段前缘或扫描两端平台不完整」。

契约::

    def run(ctx, inputs, params) -> dict

参数（``params``）：
    points          电压扫描点；缺省依次读 ``inputs["gpol_points"]``、``inputs["scan_points"]``
    fail_on_invalid ``True`` 时选点无效直接抛 ``RuntimeError(原因)``，让流程以 ``FAILED``
                    收尾（运行器状态栏与日志必须显示真实原因，不能显示「完成」）；
                    默认 ``False``，只返回结构化 ``gpol3_valid=False`` 供离线向量核对。

返回：
    ``gpol3_valid``、``gpol3_method``、``gpol3_v``、``gpol3_point_index``（1 基序号）、
    ``gpol3_mean_dn``、``gpol3_steepest_slope_dn_per_v``、
    ``gpol3_threshold_slope_dn_per_v``、``gpol3_invalid_reason``、``gpol3_result``。

无效时与 C++ 一致：默认不抛异常，只置 ``gpol3_valid=False`` 并带原因；产测流程里显式传
``fail_on_invalid=True`` 时则抛 ``RuntimeError(原因)``，使运行器以 ``FAILED`` 结束。
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

#: 与 C++ ``Gpol3Selection::toJson()`` 完全一致的方法标签。
GPOL3_METHOD = "smoothed_main_drop_slope_10_percent"

REASON_BAD_VALUE = "GPOL曲线含无效数据或电压未严格递增"
REASON_COUNT = "GPOL扫描点不足，无法识别完整下降段"
REASON_STEP = "GPOL扫描间隔不均匀"
REASON_SHAPE = "GPOL曲线缺少明显的主下降段或两端平台"
REASON_EDGE = "未找到主下降段前缘或扫描两端平台不完整"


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


def _points(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> list:
    raw = params.get("points")
    if not isinstance(raw, (list, tuple)) or not raw:
        raw = inputs.get("gpol_points")
    if not isinstance(raw, (list, tuple)) or not raw:
        raw = inputs.get("scan_points")
    return list(raw) if isinstance(raw, (list, tuple)) else []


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


def _invalid(reason: str, *, fail_on_invalid: bool = False) -> dict:
    if fail_on_invalid:
        raise RuntimeError(reason)
    return {
        "gpol3_valid": False,
        "gpol3_method": GPOL3_METHOD,
        "gpol3_v": None,
        "gpol3_point_index": None,
        "gpol3_mean_dn": None,
        "gpol3_steepest_slope_dn_per_v": None,
        "gpol3_threshold_slope_dn_per_v": None,
        "gpol3_invalid_reason": reason,
        "gpol3_result": {
            "gpol3_valid": False,
            "gpol3_method": GPOL3_METHOD,
            "gpol3_invalid_reason": reason,
        },
    }


def _smooth(values: Sequence[float]) -> list[float]:
    """C++ window ``[i > 2 ? i - 2 : 0 .. min(n - 1, i + 2)]`` (left-clipped 5-point mean)."""
    count = len(values)
    smoothed: list[float] = []
    for index in range(count):
        low = index - 2 if index > 2 else 0
        high = min(count - 1, index + 2)
        total = 0.0
        for position in range(low, high + 1):
            total += values[position]
        smoothed.append(total / (high - low + 1))
    return smoothed


def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Return the Gpol3 working voltage found on the main-drop leading edge."""
    inputs = inputs if isinstance(inputs, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    fail_on_invalid = _flag(params.get("fail_on_invalid", False))
    raw_points = _points(params, inputs)

    points: list[tuple[float, float]] = []  # (gpol_v, mean_dn)
    for raw in raw_points:
        point = raw if isinstance(raw, Mapping) else {}
        voltage = _finite(point.get("gpol_v"))
        mean_dn = _finite(point.get("mean_dn"))
        if (
            voltage is None
            or voltage < 0
            or voltage > 3.3
            or mean_dn is None
            or mean_dn < 0
            or mean_dn > 65535
            or (points and voltage <= points[-1][0])
        ):
            return _invalid(REASON_BAD_VALUE, fail_on_invalid=fail_on_invalid)
        points.append((voltage, mean_dn))

    if len(points) < 12:
        return _invalid(REASON_COUNT, fail_on_invalid=fail_on_invalid)

    step = points[1][0] - points[0][0]
    tolerance = max(1e-6, step * 0.01)
    for index in range(2, len(points)):
        if abs((points[index][0] - points[index - 1][0]) - step) > tolerance:
            return _invalid(REASON_STEP, fail_on_invalid=fail_on_invalid)

    smooth = _smooth([point[1] for point in points])
    slopes = [(smooth[index + 1] - smooth[index]) / step for index in range(len(smooth) - 1)]

    steep = min(range(len(slopes)), key=lambda index: slopes[index])
    steepest = slopes[steep]
    span = max(smooth) - min(smooth)
    edge = max(3, len(points) // 20)
    left_slope = (smooth[edge] - smooth[0]) / (edge * step)
    right_slope = (smooth[-1] - smooth[len(points) - 1 - edge]) / (edge * step)

    if (
        span < 1000
        or steep < 3
        or steep + 4 >= len(slopes)
        or -steepest * step < span * 0.015
        or abs(left_slope) > -steepest * 0.2
        or abs(right_slope) > -steepest * 0.2
    ):
        return _invalid(REASON_SHAPE, fail_on_invalid=fail_on_invalid)

    # 在主下降段前缘回溯：连续两段斜率都低于阈值后，选其后的实测点。
    threshold = steepest * 0.10
    crossing = steep
    while crossing > 1 and (
        slopes[crossing - 1] <= threshold or slopes[crossing - 2] <= threshold
    ):
        crossing -= 1
    if (
        crossing <= 1
        or crossing >= steep
        or smooth[crossing] - smooth[-1] < span * 0.5
        or smooth[0] - smooth[-1] < span * 0.5
    ):
        return _invalid(REASON_EDGE, fail_on_invalid=fail_on_invalid)

    voltage, mean_dn = points[crossing]
    selection = {
        "gpol3_valid": True,
        "gpol3_method": GPOL3_METHOD,
        "gpol3_v": voltage,
        "gpol3_point_index": crossing + 1,
        "gpol3_mean_dn": mean_dn,
        "gpol3_steepest_slope_dn_per_v": steepest,
        "gpol3_threshold_slope_dn_per_v": threshold,
    }
    result = dict(selection)
    result["gpol3_invalid_reason"] = ""
    result["gpol3_result"] = dict(selection)
    return result
