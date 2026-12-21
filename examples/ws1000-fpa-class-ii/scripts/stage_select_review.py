"""Class-II FPA改 rows 15-19 & 25-29 offline stage selection and handoff review.

Self-contained pure Python script (zero Qt, runs inside ``execution_mode="isolated"``):

* Enforces physical frame-period feasibility ``integration_us <= 1_000_000 // frame_hz``
  on every input row and enforces consistent ``(frame_hz, integration_us)`` within each
  GPOL sweep stage.
* 120 ℃ reference check (35000 DN), ``GPOL3`` main-drop 10% leading-edge selection, and
  25000 / 35000 / 45000 DN 3-band verification (``FPA改 ±1000 DN`` vs ``组件 ±500 DN``;
  missing bands explicitly report ``缺档`` and never substitute an out-of-band nearest row).
* 70 ℃ reference check (0.8 V / 50 Hz / <= 19500 us / 30000 ± 500 DN) and side-by-side
  comparison of both ambiguous workbook ``GPOL0 / GPOL1`` candidate rules with
  ``rule_approved=False``.
* Computes unified ``eligible_for_handoff`` + ``blocking_reasons`` shared by UI display
  and handoff export; exports human-editable ``ws1000.workpoint_handoff`` JSON (no SHA-256 lock).
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import tempfile

FIELDS = (
    "source",
    "run_id",
    "device_id",
    "polarity",
    "geometry",
    "calib_version",
    "stage",
    "batch_ref",
    "temp_c",
    "gpol_mv",
    "frame_hz",
    "integration_us",
    "mean_dn",
    "rms_dn",
    "frame_count",
)
IDENTITY_KEYS = FIELDS[:6]
TARGET_BANDS_120C = (25000, 35000, 45000)
PROFILE_TOLERANCES = {"FPA改 (±1000 DN)": 1000, "组件 (±500 DN)": 500}
HANDOFF_SCHEMA_VERSION = 1
HANDOFF_MANIFEST_KIND = "ws1000.workpoint_handoff"
POWER_TINT_CAP_US = 19500


def _parse_geometry(text: str) -> tuple[int, int]:
    parts = str(text or "").lower().split("x")
    if len(parts) != 2:
        raise ValueError(f"阵列几何格式须为 WxH，收到 {text!r}")
    w, h = int(parts[0]), int(parts[1])
    if w <= 0 or h <= 0:
        raise ValueError(f"阵列几何尺寸须为正整数: {text!r}")
    return w, h


def _smooth_5pt(values: list[float]) -> list[float]:
    n = len(values)
    out: list[float] = []
    for idx in range(n):
        lo = idx - 2 if idx > 2 else 0
        hi = min(n - 1, idx + 2)
        out.append(sum(values[lo : hi + 1]) / (hi - lo + 1))
    return out


def _select_gpol3_mv(points: list[dict]) -> dict:
    if len(points) < 12:
        return {"valid": False, "reason": "120℃ GPOL 扫描点不足 12 个"}
    ordered = sorted(points, key=lambda r: r["gpol_mv"])
    mvs = [r["gpol_mv"] for r in ordered]
    if any(mvs[i] <= mvs[i - 1] for i in range(1, len(mvs))):
        return {"valid": False, "reason": "120℃ GPOL 电压未严格递增"}
    step = mvs[1] - mvs[0]
    if any(abs((mvs[i] - mvs[i - 1]) - step) > max(1, round(step * 0.02)) for i in range(2, len(mvs))):
        return {"valid": False, "reason": "120℃ GPOL 扫描步长不均匀"}
    means = [r["mean_dn"] for r in ordered]
    smooth = _smooth_5pt(means)
    slopes = [(smooth[i + 1] - smooth[i]) / (step / 1000.0) for i in range(len(smooth) - 1)]
    steep = min(range(len(slopes)), key=lambda i: slopes[i])
    steepest = slopes[steep]
    span = max(smooth) - min(smooth)
    edge = max(3, len(ordered) // 20)
    left_slope = (smooth[edge] - smooth[0]) / (edge * step / 1000.0)
    right_slope = (smooth[-1] - smooth[len(ordered) - 1 - edge]) / (edge * step / 1000.0)
    if (
        span < 1000
        or steep < 3
        or steep + 4 >= len(slopes)
        or -steepest * (step / 1000.0) < span * 0.015
        or abs(left_slope) > -steepest * 0.2
        or abs(right_slope) > -steepest * 0.2
    ):
        return {"valid": False, "reason": "120℃ GPOL 曲线缺少明显主下降段或两端平台"}
    threshold = steepest * 0.10
    crossing = steep
    while crossing > 1 and (slopes[crossing - 1] <= threshold or slopes[crossing - 2] <= threshold):
        crossing -= 1
    if (
        crossing <= 1
        or crossing >= steep
        or smooth[crossing] - smooth[-1] < span * 0.5
        or smooth[0] - smooth[-1] < span * 0.5
    ):
        return {"valid": False, "reason": "未找到 120℃ 主下降段前缘"}
    chosen = ordered[crossing]
    return {
        "valid": True,
        "gpol3_mv": chosen["gpol_mv"],
        "mean_dn": chosen["mean_dn"],
        "batch_ref": chosen["batch_ref"],
        "reason": "",
    }


def _fit_crossing_mv(points: list[dict], target_dn: float = 30000.0) -> float | None:
    ordered = sorted(points, key=lambda r: r["gpol_mv"])
    for left, right in zip(ordered, ordered[1:]):
        y0, y1 = left["mean_dn"], right["mean_dn"]
        if (y0 - target_dn) * (y1 - target_dn) <= 0 and y0 != y1:
            ratio = (target_dn - y0) / (y1 - y0)
            return left["gpol_mv"] + ratio * (right["gpol_mv"] - left["gpol_mv"])
    return None


def _interp_dn(points: list[dict], target_mv: int) -> float | None:
    if not points:
        return None
    ordered = sorted(points, key=lambda r: r["gpol_mv"])
    if target_mv < ordered[0]["gpol_mv"] or target_mv > ordered[-1]["gpol_mv"]:
        return None
    for row in ordered:
        if row["gpol_mv"] == target_mv:
            return row["mean_dn"]
    for left, right in zip(ordered, ordered[1:]):
        if left["gpol_mv"] <= target_mv <= right["gpol_mv"]:
            span = right["gpol_mv"] - left["gpol_mv"]
            ratio = (target_mv - left["gpol_mv"]) / span if span else 0.0
            return round(left["mean_dn"] + ratio * (right["mean_dn"] - left["mean_dn"]), 1)
    return None


def parse_stage_rows(rows: list[dict]) -> tuple[dict, dict[str, list[dict]]]:
    if not rows:
        raise ValueError("没有输入选点批次")
    identity = {k: rows[0].get(k) for k in IDENTITY_KEYS}
    if identity["source"] not in ("synthetic", "replay") or identity["polarity"] not in ("normal", "inverted"):
        raise ValueError("来源或像素极性无效")
    geometry = _parse_geometry(str(identity["geometry"]))
    refs: set[str] = set()
    by_stage: dict[str, list[dict]] = {
        "120c_ref": [],
        "120c_gpol": [],
        "120c_band": [],
        "70c_ref": [],
        "70c_gpol": [],
        "power_check": [],
        "flicker_check": [],
    }
    for line, raw in enumerate(rows, 2):
        if set(raw) != set(FIELDS) or any(not str(v or "").strip() or v != v.strip() for v in raw.values()):
            raise ValueError(f"第 {line} 行字段缺失、多余或含首尾空格")
        if any(raw[k] != identity[k] for k in IDENTITY_KEYS):
            raise ValueError(f"第 {line} 行器件、运行、几何、标定版本或极性不一致")
        ref = raw["batch_ref"]
        if ref in refs:
            raise ValueError(f"第 {line} 行重复批次 {ref}")
        refs.add(ref)
        stage = raw["stage"]
        if stage not in by_stage:
            raise ValueError(f"第 {line} 行不支持的选点阶段: {stage}")
        item = dict(raw)
        for key in ("gpol_mv", "frame_hz", "integration_us", "frame_count"):
            item[key] = int(raw[key])
        for key in ("temp_c", "mean_dn", "rms_dn"):
            item[key] = float(raw[key])
            if not math.isfinite(item[key]):
                raise ValueError(f"第 {line} 行 {key} 非有限值")
        min_frames = 0 if stage == "flicker_check" else 2
        if not (
            0 <= item["mean_dn"] <= 65535
            and 0 <= item["rms_dn"] <= 65535
            and 0 <= item["gpol_mv"] <= 3300
            and 0 < item["frame_hz"] <= 1_000_000
            and item["integration_us"] > 0
            and item["frame_count"] >= min_frames
        ):
            raise ValueError(f"第 {line} 行读数、积分或帧数越界")
        period_us = 1_000_000 // item["frame_hz"]
        if period_us <= 0 or item["integration_us"] > period_us:
            raise ValueError(
                f"第 {line} 行积分时间 {item['integration_us']} μs 超过 "
                f"{item['frame_hz']} Hz 的帧周期 {period_us} μs"
            )
        by_stage[stage].append(item)

    meta = dict(identity)
    meta["geometry_tuple"] = [geometry[0], geometry[1]]
    return meta, by_stage


def analyze_stage_select(rows: list[dict], profile_label: str) -> dict:
    if profile_label not in PROFILE_TOLERANCES:
        raise ValueError(f"未知容差口径: {profile_label}")
    band_tol = PROFILE_TOLERANCES[profile_label]
    meta, by_stage = parse_stage_rows(rows)

    if len(by_stage["120c_ref"]) != 1 or by_stage["120c_ref"][0]["temp_c"] != 120:
        raise ValueError("须提供唯一 120℃ 基准积分批次 (120c_ref)")
    ref120 = by_stage["120c_ref"][0]
    ref120_err = round(ref120["mean_dn"] - 35000.0, 1)
    ref120_ok = abs(ref120_err) <= band_tol

    gpol120 = by_stage["120c_gpol"]
    if any(r["temp_c"] != 120 for r in gpol120):
        raise ValueError("120c_gpol 阶段温度须为 120℃")
    if any(
        (r["frame_hz"], r["integration_us"]) != (ref120["frame_hz"], ref120["integration_us"])
        for r in gpol120
    ):
        raise ValueError("120c_gpol 扫描点的帧频与积分时间须与 120c_ref 保持一致")
    gpol3 = _select_gpol3_mv(gpol120)

    band_pool = by_stage["120c_band"] or gpol120
    if any(r["temp_c"] != 120 for r in band_pool):
        raise ValueError("120c_band 阶段温度须为 120℃")
    bands: list[dict] = []
    missing_bands = 0
    for target in TARGET_BANDS_120C:
        in_band = [r for r in band_pool if abs(r["mean_dn"] - target) <= band_tol]
        if in_band:
            best = min(in_band, key=lambda r: (abs(r["mean_dn"] - target), r["gpol_mv"]))
            bands.append(
                {
                    "target_dn": target,
                    "tolerance_dn": band_tol,
                    "status": "命中",
                    "missing": False,
                    "batch_ref": best["batch_ref"],
                    "gpol_mv": best["gpol_mv"],
                    "integration_us": best["integration_us"],
                    "mean_dn": best["mean_dn"],
                    "error_dn": round(best["mean_dn"] - target, 1),
                }
            )
        else:
            missing_bands += 1
            nearest = min(band_pool, key=lambda r: abs(r["mean_dn"] - target)) if band_pool else None
            bands.append(
                {
                    "target_dn": target,
                    "tolerance_dn": band_tol,
                    "status": "缺档",
                    "missing": True,
                    "batch_ref": "—",
                    "gpol_mv": None,
                    "integration_us": None,
                    "mean_dn": None,
                    "error_dn": None,
                    "nearest_diagnostic_dn": nearest["mean_dn"] if nearest else None,
                }
            )

    if len(by_stage["70c_ref"]) != 1:
        raise ValueError("须提供唯一 70℃ 基准积分批次 (70c_ref)")
    ref70 = by_stage["70c_ref"][0]
    if (
        ref70["temp_c"] != 70
        or ref70["gpol_mv"] != 800
        or ref70["frame_hz"] != 50
        or ref70["integration_us"] > 19500
    ):
        raise ValueError("70c_ref 须满足 70℃、800 mV (0.8 V)、50 Hz、积分 ≤ 19500 μs")
    ref70_err = round(ref70["mean_dn"] - 30000.0, 1)
    ref70_ok = abs(ref70_err) <= 500.0

    gpol70 = sorted(by_stage["70c_gpol"], key=lambda r: r["gpol_mv"])
    if len(gpol70) < 3 or any(r["temp_c"] != 70 for r in gpol70):
        raise ValueError("70c_gpol 阶段至少需要 3 个 70℃ 扫描点")
    if any(
        (r["frame_hz"], r["integration_us"]) != (ref70["frame_hz"], ref70["integration_us"])
        for r in gpol70
    ):
        raise ValueError("70c_gpol 扫描点的帧频与积分时间须与 70c_ref 保持一致")

    rule_a: dict | None = None
    if gpol3["valid"]:
        a0 = gpol3["gpol3_mv"] - 150
        a1 = gpol3["gpol3_mv"] - 300
        if 0 <= a1 < a0 <= 3300:
            rule_a = {
                "rule_id": "step_150mv",
                "label": "候选A · GPOL3 减 150/300 mV",
                "gpol0_mv": a0,
                "gpol1_mv": a1,
                "gpol0_est_dn": _interp_dn(gpol70, a0),
                "gpol1_est_dn": _interp_dn(gpol70, a1),
                "tint_us": ref70["integration_us"],
                "frame_hz": ref70["frame_hz"],
            }

    fit_mv = _fit_crossing_mv(gpol70, 30000.0)
    rule_b: dict | None = None
    if fit_mv is not None:
        center_mv = round(fit_mv)
        b0 = center_mv + 50
        b1 = center_mv - 50
        if 0 <= b1 < b0 <= 3300:
            rule_b = {
                "rule_id": "fit_pm50mv",
                "label": "候选B · 70℃ 30k拟合 ±50 mV",
                "fit_center_mv": round(fit_mv, 1),
                "gpol0_mv": b0,
                "gpol1_mv": b1,
                "gpol0_est_dn": _interp_dn(gpol70, b0),
                "gpol1_est_dn": _interp_dn(gpol70, b1),
                "tint_us": ref70["integration_us"],
                "frame_hz": ref70["frame_hz"],
            }

    power_plan = None
    if by_stage["power_check"]:
        p_row = by_stage["power_check"][0]
        orig_t = p_row["integration_us"]
        orig_hz = p_row["frame_hz"]
        temp_t = min(orig_t, POWER_TINT_CAP_US)
        temp_hz = 50 if orig_hz <= 50 else orig_hz
        if temp_t > (1_000_000 // temp_hz):
            temp_t = 1_000_000 // temp_hz
        power_plan = {
            "batch_ref": p_row["batch_ref"],
            "original_tint_us": orig_t,
            "original_frame_hz": orig_hz,
            "temporary_tint_us": temp_t,
            "temporary_frame_hz": temp_hz,
            "capped": temp_t < orig_t or temp_hz != orig_hz,
            "restore_tint_us": orig_t,
            "restore_frame_hz": orig_hz,
        }

    flicker_verdict = {"status": "skipped", "label": "跳过", "frame_count": 0}
    if by_stage["flicker_check"]:
        f_row = by_stage["flicker_check"][0]
        fc = f_row["frame_count"]
        flicker_verdict = {
            "batch_ref": f_row["batch_ref"],
            "frame_count": fc,
            "status": "skipped" if fc == 0 else "pending_criterion",
            "label": "跳过" if fc == 0 else "待复核",
        }

    blocking_reasons: list[str] = []
    if not ref120_ok:
        blocking_reasons.append(f"120℃ 35000 DN 基准超差 ({ref120_err:+.1f} DN)")
    if not gpol3["valid"]:
        blocking_reasons.append(str(gpol3["reason"]))
    if missing_bands > 0:
        blocking_reasons.append(f"120℃ 三档存在缺档 ({missing_bands} 档)")
    if not ref70_ok:
        blocking_reasons.append(f"70℃ 30000 DN 基准超差 ({ref70_err:+.1f} DN)")
    eligible_for_handoff = len(blocking_reasons) == 0

    stage_rows = [
        {
            "检查项": "120℃ 35k 基准积分",
            "设定 / 候选": f"{ref120['gpol_mv']} mV · {ref120['frame_hz']} Hz · {ref120['integration_us']} μs",
            "均值 DN": ref120["mean_dn"],
            "偏差 / 说明": f"{ref120_err:+.1f} DN (容差 ±{band_tol})",
            "批次": ref120["batch_ref"],
            "判定": "命中" if ref120_ok else "超差",
        },
        {
            "检查项": "120℃ GPOL3 下降前缘",
            "设定 / 候选": f"{gpol3['gpol3_mv']} mV" if gpol3["valid"] else "无效",
            "均值 DN": gpol3.get("mean_dn", "—"),
            "偏差 / 说明": "10% 最大斜率前缘" if gpol3["valid"] else gpol3["reason"],
            "批次": gpol3.get("batch_ref", "—"),
            "判定": "有效候选" if gpol3["valid"] else "选点失败",
        },
    ]
    for b in bands:
        stage_rows.append(
            {
                "检查项": f"120℃ 三档 {b['target_dn']} DN",
                "设定 / 候选": f"{b['gpol_mv']} mV · {b['integration_us']} μs" if not b["missing"] else "无合格档",
                "均值 DN": b["mean_dn"] if b["mean_dn"] is not None else "—",
                "偏差 / 说明": (
                    f"{b['error_dn']:+.1f} DN"
                    if not b["missing"]
                    else f"缺档 (最近点 {b['nearest_diagnostic_dn']} DN 不冒充合格)"
                ),
                "批次": b["batch_ref"],
                "判定": b["status"],
            }
        )
    stage_rows.append(
        {
            "检查项": "70℃ 30k 基准积分",
            "设定 / 候选": f"800 mV · 50 Hz · {ref70['integration_us']} μs",
            "均值 DN": ref70["mean_dn"],
            "偏差 / 说明": f"{ref70_err:+.1f} DN (容差 ±500)",
            "批次": ref70["batch_ref"],
            "判定": "命中" if ref70_ok else "超差",
        }
    )
    for label, cand in (("70℃ 候选A (减150mV)", rule_a), ("70℃ 候选B (拟合±50mV)", rule_b)):
        if cand is not None:
            stage_rows.append(
                {
                    "检查项": label,
                    "设定 / 候选": f"G0={cand['gpol0_mv']} mV / G1={cand['gpol1_mv']} mV",
                    "均值 DN": f"{cand['gpol0_est_dn'] or '—'} / {cand['gpol1_est_dn'] or '—'}",
                    "偏差 / 说明": "规则未冻结，供 SOP 选型预填",
                    "批次": ref70["batch_ref"],
                    "判定": "待人工确认",
                }
            )
        else:
            stage_rows.append(
                {
                    "检查项": label,
                    "设定 / 候选": "无交点或越界",
                    "均值 DN": "—",
                    "偏差 / 说明": "无法生成双档候选",
                    "批次": "—",
                    "判定": "缺失",
                }
            )
    if power_plan is not None:
        stage_rows.append(
            {
                "检查项": "功耗临时积分与恢复",
                "设定 / 候选": (
                    f"临时 {power_plan['temporary_frame_hz']}Hz/{power_plan['temporary_tint_us']}μs → "
                    f"恢复 {power_plan['restore_frame_hz']}Hz/{power_plan['restore_tint_us']}μs"
                ),
                "均值 DN": "—",
                "偏差 / 说明": "上限 19500 μs 截断并校验 ACK 恢复原时序" if power_plan["capped"] else "未超 19500 μs，退出恢复原值",
                "批次": power_plan["batch_ref"],
                "判定": "已规划恢复",
            }
        )
    stage_rows.append(
        {
            "检查项": "闪元批次计数守卫",
            "设定 / 候选": f"帧数 {flicker_verdict['frame_count']}",
            "均值 DN": "—",
            "偏差 / 说明": "0 帧禁止判通过" if flicker_verdict["frame_count"] == 0 else "按有效帧与判据复核",
            "批次": flicker_verdict.get("batch_ref", "—"),
            "判定": flicker_verdict["label"],
        }
    )

    curve_120c = [
        {"gpol_mv": r["gpol_mv"], "mean_dn": r["mean_dn"], "target_35k": 35000.0}
        for r in sorted(gpol120, key=lambda x: x["gpol_mv"])
    ]
    curve_70c = [
        {"gpol_mv": r["gpol_mv"], "mean_dn": r["mean_dn"], "target_30k": 30000.0}
        for r in gpol70
    ]
    delta_txt = "—"
    if rule_a and rule_b:
        delta_txt = f"ΔG0={rule_a['gpol0_mv'] - rule_b['gpol0_mv']:+d} / ΔG1={rule_a['gpol1_mv'] - rule_b['gpol1_mv']:+d} mV"

    status = (
        "三档齐全 · 双候选待人工选型"
        if eligible_for_handoff
        else f"阻断导出 · {blocking_reasons[0]}"
    )
    return {
        "identity": meta,
        "profile": profile_label,
        "tolerance_dn": band_tol,
        "ref_120c": ref120,
        "gpol3": gpol3,
        "bands_120c": bands,
        "missing_band_count": missing_bands,
        "ref_70c": ref70,
        "candidates_70c": {"step_150mv": rule_a, "fit_pm50mv": rule_b, "delta": delta_txt},
        "power_plan": power_plan,
        "flicker_verdict": flicker_verdict,
        "eligible_for_handoff": eligible_for_handoff,
        "blocking_reasons": blocking_reasons,
        "rule_approved": False,
        "release_authorized": False,
        "curve_120c": curve_120c,
        "curve_70c": curve_70c,
        "stage_rows": stage_rows,
        "stage_status": status,
    }


def _build_handoff_manifest(report: dict, rule_choice: str, *, allow_unqualified: bool = False) -> dict:
    if not report["eligible_for_handoff"] and not allow_unqualified:
        raise ValueError("存在阻断项，禁止导出交接清单: " + "；".join(report["blocking_reasons"]))
    key = {
        "候选A · GPOL3 减 150/300 mV": "step_150mv",
        "候选B · 70℃ 30k拟合 ±50 mV": "fit_pm50mv",
    }.get(rule_choice, "")
    if not key:
        raise ValueError("导出交接清单前须明确选择预填候选规则")
    cand = report["candidates_70c"].get(key)
    if not cand:
        raise ValueError("所选候选规则未能生成有效双档 GPOL，禁止导出交接清单")
    meta = report["identity"]
    return {
        "schema_version": HANDOFF_SCHEMA_VERSION,
        "manifest_kind": HANDOFF_MANIFEST_KIND,
        "source_project_id": "proj_fpa_class_ii",
        "run_id": meta["run_id"],
        "device_id": meta["device_id"],
        "geometry": list(meta["geometry_tuple"]),
        "polarity": meta["polarity"],
        "calibration_version": meta["calib_version"],
        "source_mode": meta["source"],
        "candidate_rule": key,
        "rule_approved": False,
        "release_authorized": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "work_points": [
            {
                "point_id": "G0",
                "gpol_mv": int(cand["gpol0_mv"]),
                "integration_us": int(cand["tint_us"]),
                "readout_mode": "IWR",
                "frame_hz": int(cand["frame_hz"]),
                "source_stage": f"70C_{key}",
                "batch_ref": report["ref_70c"]["batch_ref"],
            },
            {
                "point_id": "G1",
                "gpol_mv": int(cand["gpol1_mv"]),
                "integration_us": int(cand["tint_us"]),
                "readout_mode": "IWR",
                "frame_hz": int(cand["frame_hz"]),
                "source_stage": f"70C_{key}",
                "batch_ref": report["ref_70c"]["batch_ref"],
            },
        ],
    }


def _display(report: dict) -> dict:
    g3 = report["gpol3"]
    cands = report["candidates_70c"]
    ra = cands["step_150mv"]
    rb = cands["fit_pm50mv"]
    return {
        "stage_dataset": "合成演示" if report["identity"]["source"] == "synthetic" else "离线回放",
        "stage_gpol3_mv": f"{g3['gpol3_mv']} mV" if g3["valid"] else "无效",
        "stage_band_hits": f"{3 - report['missing_band_count']} / 3",
        "stage_rule_a": f"{ra['gpol0_mv']}/{ra['gpol1_mv']} mV" if ra else "无效",
        "stage_rule_b": f"{rb['gpol0_mv']}/{rb['gpol1_mv']} mV" if rb else "无效",
        "stage_status": report["stage_status"],
        "stage_curve_120c": report["curve_120c"],
        "stage_curve_70c": report["curve_70c"],
        "stage_rows": report["stage_rows"],
        "stage_review_id": "ready" if report["eligible_for_handoff"] else "blocked",
    }


def run(ctx, inputs, params):
    action = params["action"]
    if action == "clear":
        return {
            "stage_dataset": "",
            "stage_gpol3_mv": "",
            "stage_band_hits": "",
            "stage_rule_a": "",
            "stage_rule_b": "",
            "stage_status": "未完成选点复核",
            "stage_curve_120c": [],
            "stage_curve_70c": [],
            "stage_rows": [],
            "stage_review_id": "",
            "handoff_saved_path": "",
        }
    base = Path(inputs.get("$project_dir") or ".")
    path = base / str(inputs.get("stage_csv_path") or "")
    if path.suffix.lower() != ".csv" or not path.is_file():
        raise ValueError("请选择现有的 120℃/70℃ 选点批次 CSV 文件")
    with path.open("rb") as stream:
        raw = stream.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("选点汇总文件超过 2 MB，请按单轮拆分")
    profile = str(inputs.get("stage_profile") or "FPA改 (±1000 DN)")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("表头缺失或重复")
    rows = list(reader)
    report = analyze_stage_select(rows, profile)
    if action == "review":
        return _display(report)
    if action != "export_handoff":
        raise ValueError(f"不支持的动作: {action!r}")
    rule_choice = str(inputs.get("handoff_rule") or "")
    manifest = _build_handoff_manifest(
        report,
        rule_choice,
        allow_unqualified=bool(params.get("allow_unqualified", False)),
    )
    folder = base / str(inputs.get("handoff_output_dir") or "output_handoff")
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    out = folder / f"handoff_{now:%Y%m%dT%H%M%S_%fZ}.json"
    body = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=str(folder))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, out)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {"handoff_saved_path": str(out)}
