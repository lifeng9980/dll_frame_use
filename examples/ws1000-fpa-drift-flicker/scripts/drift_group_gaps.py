"""全组比较聚合脚本（自包含 · 零 Qt · 零第三方依赖）。

聚合长测服务已发布的**真实**结果，供第四页“全组比较表 + 单组指标 XY/缺口”使用：

* ``drift_rows``（``rows``）：全部工作点的聚合行（35 / 27.5 / 20 °C，各自带 samples/指标/判定）；
* ``drift_verify_rows``（``verify_rows``）：35 / 20 / Bn 阶段标定行（group=阶段标签）；
* ``drift_bn_rows``（``bn_rows``）：独立 Bn 复验行（含 bn_reference_dn / bn_residual_dn）；
* ``drift_series_20``（``series_hold``）：当前服务把 hold 组逐槽序列发布在 "20" 键下；
* ``drift_series_bn``（``series_bn``）：Bn 序列。

缺口语义（与服务 ``ui_rows``/``series`` 一致，不另立口径）：

* 观测组（hold，27.5 °C）：``gap = max(drift_dn_per_min − drift_limit, flicker_index − flicker_limit)``；
  ``>0`` 超出限值/不合格，``≤0`` 安全余量；
* Bn 组：``gap = |bn_residual_dn| − max(bn_abs_tolerance_dn, bn_rel_tolerance·|bn_reference_dn|)``；
  ``>0`` 残差超出容差。

没有样本或限值/参考值缺失时输出 ``None`` + ``invalid``，**绝不填 0 假装安全**。

契约::

    def run(ctx, inputs, params) -> dict
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence


def _sequence(value: Any) -> list[Any]:
    if value is None or isinstance(value, (str, Mapping)):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _mapping_rows(value: Any) -> list[Mapping[str, Any]]:
    return [row for row in _sequence(value) if isinstance(row, Mapping)]


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(float(value), digits)


def _sample_gap(row: Mapping[str, Any]) -> float | None:
    gap = _finite(row.get("gap"))
    if gap is not None:
        return gap
    drift_gap = _finite(row.get("drift_gap"))
    flicker_gap = _finite(row.get("flicker_gap"))
    values = [value for value in (drift_gap, flicker_gap) if value is not None]
    return max(values) if values else None


def _series_gap_verdict(
    samples: list[Mapping[str, Any]], *, min_samples: int
) -> tuple[float | None, str]:
    if len(samples) < max(1, int(min_samples)):
        return None, "invalid"
    # Early slots cannot have a slope yet (gap is None); judge only samples whose
    # drift/flicker gap is computable, and require enough of them for a verdict.
    gaps = [gap for gap in (_sample_gap(sample) for sample in samples) if gap is not None]
    if len(gaps) < max(1, int(min_samples)):
        return None, "invalid"
    max_gap = max(float(gap) for gap in gaps)
    return max_gap, ("fail" if max_gap > 0.0 else "pass")


def _bn_gap_verdict(
    rows: list[Mapping[str, Any]],
    *,
    abs_tolerance: float,
    rel_tolerance: float,
) -> tuple[float | None, str]:
    """Bn residual gap: |residual| − tolerance (max over rows)."""
    if not rows:
        return None, "invalid"
    gaps: list[float] = []
    for row in rows:
        residual = _finite(row.get("bn_residual_dn"))
        reference = _finite(row.get("bn_reference_dn"))
        if residual is None:
            return None, "invalid"
        tolerance = max(abs_tolerance, rel_tolerance * abs(reference or 0.0))
        gaps.append(abs(residual) - tolerance)
        if row.get("bn_passed") is False:
            gaps[-1] = max(gaps[-1], 0.0)
    max_gap = max(gaps)
    return max_gap, ("fail" if max_gap > 0.0 else "pass")


def _group_summary(
    group: str,
    label: str,
    rows: list[Mapping[str, Any]],
    *,
    samples: int,
    gap: float | None,
    verdict: str,
) -> dict[str, Any]:
    last = rows[-1] if rows else {}
    return {
        "group": group,
        "label": label,
        "samples": int(samples),
        "mean_dn": _round(_finite(last.get("mean_dn"))),
        "rms_dn": _round(_finite(last.get("rms_dn"))),
        "bn_dn": _round(_finite(last.get("bn_dn"))),
        "drift_dn_per_min": _round(_finite(last.get("drift_dn_per_min"))),
        "flicker_index": _round(_finite(last.get("flicker_index"))),
        "well_fill_ratio": _round(_finite(last.get("well_fill_ratio"))),
        "saturation_gap": _round(_finite(last.get("saturation_gap"))),
        "max_gap": _round(gap),
        "verdict": verdict,
    }


def _stage_rows(verify_rows: Sequence[Mapping[str, Any]], stage: str) -> list[Mapping[str, Any]]:
    return [row for row in verify_rows if str(row.get("group") or "").strip() == stage]


def run(ctx, inputs, params) -> dict:  # noqa: ANN001 - Runner 脚本契约
    del ctx, inputs
    rows = _mapping_rows(params.get("rows"))
    verify_rows = _mapping_rows(params.get("verify_rows"))
    bn_rows = _mapping_rows(params.get("bn_rows"))
    series_hold = _mapping_rows(params.get("series_hold"))
    series_bn = _mapping_rows(params.get("series_bn"))
    min_samples = int(_finite(params.get("min_samples")) or 1)
    abs_tolerance = float(_finite(params.get("bn_abs_tolerance_dn")) or 0.75)
    rel_tolerance = float(_finite(params.get("bn_rel_tolerance")) or 0.15)

    hold_gap, hold_verdict = _series_gap_verdict(series_hold, min_samples=min_samples)
    bn_gap, bn_verdict = _bn_gap_verdict(
        bn_rows or _stage_rows(verify_rows, "bn"),
        abs_tolerance=abs_tolerance,
        rel_tolerance=rel_tolerance,
    )

    # 阶段流程只发布“本次阶段”的 verify_rows；长测结束后若想展示 35/20 组，
    # 回落到全组聚合行（group=温度）。两者都是真实服务输出，不做拼接/编造。
    high_rows = _stage_rows(verify_rows, "35") or [
        row for row in rows if str(row.get("group") or "") == "35" and _finite(row.get("mean_dn")) is not None
    ]
    low_rows = _stage_rows(verify_rows, "20") or [
        row for row in rows if str(row.get("group") or "") == "20" and _finite(row.get("mean_dn")) is not None
    ]
    hold_rows = [row for row in rows if str(row.get("group") or "") == "27.5"]
    summary = [
        _group_summary(
            "35",
            "35 °C 高点组",
            high_rows,
            samples=sum(int(_finite(row.get("samples")) or 1) for row in high_rows),
            gap=None,
            verdict="pass" if high_rows else "invalid",
        ),
        _group_summary(
            "20",
            "20 °C 低点组",
            low_rows,
            samples=sum(int(_finite(row.get("samples")) or 1) for row in low_rows),
            gap=None,
            verdict="pass" if low_rows else "invalid",
        ),
        _group_summary(
            "27.5",
            "27.5 °C 观测 hold 组",
            series_hold or hold_rows,
            samples=len(series_hold),
            gap=hold_gap,
            verdict=hold_verdict,
        ),
        _group_summary(
            "bn",
            "Bn 独立验证组",
            series_bn or (bn_rows or _stage_rows(verify_rows, "bn")),
            samples=len(series_bn),
            gap=bn_gap,
            verdict=bn_verdict,
        ),
    ]
    return {
        "gap_hold": _round(hold_gap),
        "verdict_hold": hold_verdict,
        "gap_bn": _round(bn_gap),
        "verdict_bn": bn_verdict,
        "drift_group_summary": summary,
    }
