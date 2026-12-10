"""扫描点累加脚本（自包含 · 零 Qt · 零第三方依赖）。

``flow.loop`` 每次迭代都会用本轮输出覆盖同名会话变量，扫描曲线因此只剩最后一个点。
本脚本把每个点的实测指标追加进会话变量中的列表，供 ``cmax_knee.py`` /
``gpol3_select.py`` 以及 TIFF / HTML 导出脚本消费（跨按钮交接的载体就是这些列表）。

契约::

    def run(ctx, inputs, params) -> dict

参数（``params``）：
    list_var        目标列表变量名，默认 ``scan_points``
    reset           ``True`` 时先清空目标列表并直接返回（不追加本点）
    integration_us  本点积分时间（μs）
    gpol_v          本点 GPOL 偏压（V）
    frame_rate_hz   本点帧频（Hz）
    mean_dn         本点图像均值（DN）
    rms_mean_dn     本点 RMS 均值（DN）
    pixel_inverted  像素口径标记（从 ``inputs`` 透传，默认 ``None`` = 未声明）

上述实测值缺省时回落到 ``inputs`` 中的同名变量；非有限值按 0 处理，绝不写入
``NaN`` / ``Inf``（否则选点脚本与报告都会被污染）。

每个扫描点额外派生两个字段，供 PTC 曲线直接消费：

* ``rms2_dn2`` —— ``round(rms_mean_dn ** 2, 6)``（RMS 缺失时为 ``None``，不伪造 0）；
* ``pixel_inverted`` —— 与采集口径一致的像素反相标记（缺失时为 ``None``）。

返回：
    目标列表变量名 -> 追加后的列表；另附 ``scan_count``（列表长度）与
    ``last_scan_mean_dn``（本点均值，供日志 / KPI 显示）。
"""
from __future__ import annotations

import math
from typing import Any, Mapping


def _finite(value: Any) -> float | None:
    """Best-effort finite float; ``None`` for blanks / bools / non-finite text."""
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


def _number(value: Any, default: float = 0.0) -> float | int:
    """Finite number, keeping integral values as ``int`` so the JSON report stays readable."""
    number = _finite(value)
    if number is None:
        return default
    return int(number) if float(number).is_integer() else number


def _pick(params: Mapping[str, Any], inputs: Mapping[str, Any], key: str) -> Any:
    """``params`` wins over ``inputs``; an explicit ``None`` falls through to ``inputs``."""
    value = params.get(key)
    if value is None:
        value = inputs.get(key)
    return value


def _list_var(params: Mapping[str, Any]) -> str:
    name = str(params.get("list_var") or "").strip()
    return name or "scan_points"


def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Append one measured scan point to the session list named by ``list_var``."""
    inputs = inputs if isinstance(inputs, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    list_var = _list_var(params)

    if bool(params.get("reset", False)):
        # Reset 分支只清空目标列表：默认变量名 => {"scan_points": [], "scan_count": 0}
        return {list_var: [], "scan_count": 0}

    existing = inputs.get(list_var)
    points = list(existing) if isinstance(existing, (list, tuple)) else []
    rms_value = _finite(_pick(params, inputs, "rms_mean_dn"))
    entry = {
        "integration_us": _number(_pick(params, inputs, "integration_us"), 0),
        "gpol_v": float(_finite(_pick(params, inputs, "gpol_v")) or 0.0),
        "frame_rate_hz": int(_number(_pick(params, inputs, "frame_rate_hz"), 0)),
        "mean_dn": float(_finite(_pick(params, inputs, "mean_dn")) or 0.0),
        "rms_mean_dn": float(rms_value or 0.0),
        # PTC（RMS² vs Mean）直接读这一列：缺失 RMS 时保持 None，绝不伪造 0 让曲线失真
        "rms2_dn2": round(rms_value ** 2, 6) if rms_value is not None else None,
        # 像素口径随点落盘，报告抬头与 JSONC 都会引用
        "pixel_inverted": inputs.get("pixel_inverted"),
    }
    points.append(entry)
    return {
        list_var: points,
        "scan_count": len(points),
        "last_scan_mean_dn": entry["mean_dn"],
    }
