"""扫描区间 / 时序配对构建脚本（自包含 · 零 Qt · 零第三方依赖）。

产测里最容易出错的两件事是「扫描点写死」和「积分时间超过固定帧频的帧周期」。
本脚本把它们变成**可配置、可预检**的一步：

* ``kind="gpol"``：按 ``start/stop/step`` 用 ``Decimal`` 生成精确等步长电压序列
  （``1.5, 1.6, …, 3.0``，绝无 ``0.30000000000000004`` 类漂移），供 ``flow.loop`` 的
  ``items`` 直接消费；
* ``kind="integration"``：按当前固定帧频算出帧周期 ``1_000_000 // frame_hz``，**强制拒绝**
  超过帧周期的积分时间，并顺带给出扫描末点的自动空白 ``blank_us_at_stop``；
* ``kind="timing_preview"``：只算不下发，返回 ``frame_period_us`` / ``blank_us``，供界面
  KPI 显示「固定帧频下自动配对的空白时间」；
* ``kind="itr_value"``：把界面下拉值（``"0 (IWR/默认)"`` / ``"1 (ITR)"`` / ``"IWR"`` /
  ``"ITR"`` / ``0`` / ``1``）规范化成 ``"0"``/``"1"``，供 ``detector.set_config_field``
  写 ``0x52`` 的 ``ITR`` 位（TC002A 为 1-bit、``start_bit=0``、默认 ``"0"``）。

真正的下发仍然走既有模块：``detector.set_integration_time(integration_us, frame_hz)`` 内部
已按 ``blank_us = 1_000_000 // frame_hz − integration_us`` 编码 ``0x50``（积分）+ ``0x51``
（空白）；``detector.set_config_field(field_id="ITR", value=…)`` 走 ``0x52`` 位域并受供电联锁
保护。本脚本不碰任何硬件句柄。

契约::

    def run(ctx, inputs, params) -> dict

``params``（``kind`` 必填，其余按模式取用）：

* ``gpol``：``start``、``stop``、``step``（V，``0.0 ≤ start ≤ stop ≤ 3.3``）
* ``integration``：``start``、``stop``、``step``（μs，整数）、``frame_hz``（默认 50）
* ``timing_preview``：``frame_hz``、``integration_us``
* ``itr_value``：``mode``（也接受 ``itr_mode`` / 同名的 ``inputs`` 变量）

返回（按模式）：

* ``gpol`` → ``{"gpol_sweep_items": [...], "gpol_sweep_count": n}``
* ``integration`` → ``{"cmax_sweep_items": [int…], "cmax_sweep_count": n,
  "frame_period_us": p, "blank_us_at_stop": p − last}``
* ``timing_preview`` → ``{"frame_period_us": p, "blank_us": p − integration_us,
  "integration_us": int, "frame_hz": int}``
* ``itr_value`` → ``{"itr_bit": "0" | "1"}``

非法输入一律抛带中文原因与允许范围的 ``ValueError``（绝不让"半截扫描"进入设备）。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

#: 一次扫描允许的点数上限（防止手滑把 step 写成 0.001 导致几万点）。
MAX_POINTS = 500

#: 最小/最大允许的帧频（Hz）。
MIN_FRAME_HZ = 1
MAX_FRAME_HZ = 1_000_000

#: TC002A 的 GPOL 偏压安全范围（V）。
MIN_GPOL_V = Decimal("0.0")
MAX_GPOL_V = Decimal("3.3")

#: ``ITR`` 位可接受的界面写法（其余写法也会被规范化，见 ``_normalize_itr``）。
ITR_MODE_CHOICES = ("0 (IWR/默认)", "1 (ITR)")

KIND_GPOL = "gpol"
KIND_INTEGRATION = "integration"
KIND_TIMING_PREVIEW = "timing_preview"
KIND_ITR_VALUE = "itr_value"
SUPPORTED_KINDS = (KIND_GPOL, KIND_INTEGRATION, KIND_TIMING_PREVIEW, KIND_ITR_VALUE)


# --------------------------------------------------------------------------- 取值助手
def _text(value: Any, default: str = "") -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return default
    text = str(value).strip()
    return text or default


def _pick(params: Mapping[str, Any], inputs: Mapping[str, Any], key: str) -> Any:
    """``params`` wins; an explicit ``None`` falls through to the same-named ``inputs`` var."""
    value = params.get(key)
    if value is None:
        value = inputs.get(key)
    return value


def _decimal(value: Any, label: str) -> Decimal:
    """Strict ``Decimal`` conversion (bools/containers/NaN/Inf are rejected)."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{label} 必须是数值，当前为 {value!r}")
    if isinstance(value, Decimal):
        number = value
    else:
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, AttributeError) as exc:
            raise ValueError(f"{label} 不是合法数值: {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"{label} 必须是有限数值，当前为 {value!r}")
    return number


def _integer(value: Any, label: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    """Strict integer conversion that refuses non-integral / out-of-range values."""
    number = _decimal(value, label)
    if number != number.to_integral_value():
        raise ValueError(f"{label} 必须是整数 μs/Hz，当前为 {value!r}")
    result = int(number)
    if minimum is not None and result < minimum:
        raise ValueError(f"{label} 必须 ≥ {minimum}，当前为 {result}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{label} 必须 ≤ {maximum}，当前为 {result}")
    return result


def _sequence(start: Decimal, stop: Decimal, step: Decimal, *, label: str) -> list[Decimal]:
    """Exact equal-step sequence ``start, start+step, … ≤ stop`` (2…``MAX_POINTS`` points)."""
    if step <= 0:
        raise ValueError(f"{label} 步长必须 > 0，当前为 {step}")
    if stop < start:
        raise ValueError(f"{label} 终止值必须 ≥ 起始值，当前 start={start} stop={stop}")
    span = stop - start
    count = int(span // step) + 1
    if count < 2:
        raise ValueError(
            f"{label} 至少需要 2 个扫描点（当前 start={start} stop={stop} step={step} 只有 {count} 点）"
        )
    if count > MAX_POINTS:
        raise ValueError(
            f"{label} 扫描点数 {count} 超过上限 {MAX_POINTS}，请放大步长或收窄区间"
        )
    return [start + step * index for index in range(count)]


def _frame_period_us(frame_hz: int) -> int:
    period = 1_000_000 // frame_hz
    if period <= 0:  # pragma: no cover - guarded by MAX_FRAME_HZ
        raise ValueError(f"帧频 {frame_hz} Hz 过高，无法得到有效帧周期")
    return period


def _normalize_itr(value: Any) -> str:
    """Normalize an operator-facing IWR/ITR value to ``"0"`` (IWR) or ``"1"`` (ITR)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return str(int(value))
        raise ValueError(
            f"IWR/ITR 模式只支持 0 或 1（或 {list(ITR_MODE_CHOICES)}），当前为 {value!r}"
        )
    text = str(value or "").strip()
    lowered = text.casefold()
    if not lowered:
        return "0"  # 未配置时保持 TC002A 默认 IWR
    if lowered.startswith("1"):
        return "1"
    if lowered.startswith("0"):
        return "0"
    if "itr" in lowered:
        return "1"
    if "iwr" in lowered:
        return "0"
    raise ValueError(
        "无法识别的 IWR/ITR 模式: "
        f"{value!r}（支持 \"0\" / \"1\" / \"IWR\" / \"ITR\" / \"0 (IWR/默认)\" / \"1 (ITR)\"）"
    )


# --------------------------------------------------------------------------- 各模式
def _build_gpol(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict:
    start = _decimal(_pick(params, inputs, "start"), "GPOL 起始电压 start_v")
    stop = _decimal(_pick(params, inputs, "stop"), "GPOL 终止电压 stop_v")
    step = _decimal(_pick(params, inputs, "step"), "GPOL 步长 step_v")
    if start < MIN_GPOL_V or stop > MAX_GPOL_V:
        raise ValueError(
            f"GPOL 电压必须在 {MIN_GPOL_V}…{MAX_GPOL_V} V 之间，当前 start={start} stop={stop}"
        )
    if start > stop:
        raise ValueError(f"GPOL 起始电压必须 ≤ 终止电压，当前 start={start} stop={stop}")
    points = _sequence(start, stop, step, label="GPOL 扫描")
    items = [float(point) for point in points]
    return {"gpol_sweep_items": items, "gpol_sweep_count": len(items)}


def _build_integration(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict:
    frame_hz = _integer(
        _pick(params, inputs, "frame_hz"),
        "帧频 frame_hz",
        minimum=MIN_FRAME_HZ,
        maximum=MAX_FRAME_HZ,
    )
    period = _frame_period_us(frame_hz)
    start = _integer(_pick(params, inputs, "start"), "积分时间起始值 start_us", minimum=1)
    stop = _integer(_pick(params, inputs, "stop"), "积分时间终止值 stop_us", minimum=1)
    step = _integer(_pick(params, inputs, "step"), "积分时间步长 step_us", minimum=1)
    if start > stop:
        raise ValueError(f"积分时间起始值必须 ≤ 终止值，当前 start={start} stop={stop}")
    if stop > period:
        raise ValueError(
            f"积分时间终止值 {stop} us 超过 {frame_hz} Hz 的帧周期 {period} us；"
            "请降低扫描上限或降低帧频（下发前必须保证 integration_us ≤ 帧周期）"
        )
    points = _sequence(Decimal(start), Decimal(stop), Decimal(step), label="积分时间扫描")
    items = [int(point) for point in points]
    return {
        "cmax_sweep_items": items,
        "cmax_sweep_count": len(items),
        "frame_period_us": period,
        "blank_us_at_stop": period - items[-1],
    }


def _build_timing_preview(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict:
    frame_hz = _integer(
        _pick(params, inputs, "frame_hz"),
        "帧频 frame_hz",
        minimum=MIN_FRAME_HZ,
        maximum=MAX_FRAME_HZ,
    )
    period = _frame_period_us(frame_hz)
    integration_us = _integer(
        _pick(params, inputs, "integration_us"), "积分时间 integration_us", minimum=1
    )
    if integration_us > period:
        raise ValueError(
            f"积分时间 {integration_us} us 超过 {frame_hz} Hz 的帧周期 {period} us；"
            "请降低积分时间或降低帧频"
        )
    return {
        "frame_period_us": period,
        "blank_us": period - integration_us,
        "integration_us": integration_us,
        "frame_hz": frame_hz,
    }


def _build_itr(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict:
    raw = _pick(params, inputs, "mode")
    if raw is None:
        raw = _pick(params, inputs, "itr_mode")
    return {"itr_bit": _normalize_itr(raw)}


# --------------------------------------------------------------------------- 入口
def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Build a sweep list / timing pair / ITR bit from the configured parameters."""
    inputs = inputs if isinstance(inputs, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    kind = _text(_pick(params, inputs, "kind")).casefold()
    if kind not in SUPPORTED_KINDS:
        raise ValueError(
            f"kind 必须是 {'/'.join(SUPPORTED_KINDS)} 之一，当前为 {kind or '<空>'!r}"
        )
    if kind == KIND_GPOL:
        return _build_gpol(params, inputs)
    if kind == KIND_INTEGRATION:
        return _build_integration(params, inputs)
    if kind == KIND_TIMING_PREVIEW:
        return _build_timing_preview(params, inputs)
    return _build_itr(params, inputs)
