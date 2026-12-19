"""Pure offline SVG/HTML reporting and optional RAW batch bundle writer (zero Qt).

Extracted from :mod:`ir_test_runner.drift_service` to keep rendering and replay-package
persistence cohesive and decoupled from the long-run state machine.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

try:  # numpy is a declared dependency; keep importable without it for pure HTML helpers.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]

__all__ = [
    "render_series_svg",
    "render_report_html",
    "save_raw_batch_bundle",
]


_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _as_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        converted = float(value)
    except (TypeError, ValueError):
        return default
    return converted if math.isfinite(converted) else default


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fmt(value: Any, digits: int = 3) -> str:
    number = _as_float(value, None)
    if number is None:
        return "—"
    if abs(number) >= 1000:
        return f"{number:.0f}"
    return f"{number:.{digits}f}"


def _safe_name(text: str, fallback: str = "batch") -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", str(text or "").strip()).strip("._-")
    return cleaned or fallback


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_raw_batch_bundle(
    run_dir: Path | str,
    frames: Any,
    *,
    label: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Atomically save one RAW frame cube + JSON metadata sidecar for offline replay.

    Integers within ``[0, 65535]`` are stored as little-endian ``uint16`` (matching the
    platform/pyimageJ ``.raw`` convention); non-integer or out-of-range arrays are stored
    as little-endian ``float32`` with the exact ``dtype`` recorded in ``.meta.json``.
    """
    if np is None:
        raise RuntimeError("numpy 不可用：无法写出 RAW 帧立方体")
    arr = np.asarray(frames)
    if arr.ndim != 3 or arr.shape[0] < 1:
        raise ValueError(f"RAW 批次必须是三维数组 (N, H, W)，收到 {arr.shape}")
    if np.issubdtype(arr.dtype, np.integer):
        min_v, max_v = int(arr.min()), int(arr.max())
        if 0 <= min_v and max_v <= 65535:
            out_arr = np.ascontiguousarray(arr, dtype="<u2")
            dtype_name = "uint16"
        else:
            out_arr = np.ascontiguousarray(arr, dtype="<f4")
            dtype_name = "float32"
    else:
        if not np.all(np.isfinite(arr)):
            raise ValueError("RAW 批次含有 NaN/Inf，拒绝落盘")
        out_arr = np.ascontiguousarray(arr, dtype="<f4")
        dtype_name = "float32"

    raw_dir = Path(run_dir) / "raw_frames"
    stem = _safe_name(label)
    raw_path = raw_dir / f"{stem}.raw"
    meta_path = raw_dir / f"{stem}.meta.json"
    _atomic_write_bytes(raw_path, out_arr.tobytes())

    meta = dict(metadata or {})
    meta.update(
        {
            "schema": "ir.raw_batch/1",
            "file": raw_path.name,
            "shape": [int(v) for v in out_arr.shape],
            "frame_count": int(out_arr.shape[0]),
            "height": int(out_arr.shape[1]),
            "width": int(out_arr.shape[2]),
            "dtype": dtype_name,
            "byte_order": "little",
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    _atomic_write_bytes(
        meta_path,
        json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    return {"raw_path": str(raw_path), "meta_path": str(meta_path), "dtype": dtype_name}


def render_series_svg(
    series: Sequence[Mapping[str, Any]],
    title: str,
    plan: Any,
    missed: Sequence[Mapping[str, Any]] = (),
    *,
    width: int = 760,
    height: int = 250,
) -> str:
    rows = [row for row in series if _as_float(row.get("mean_dn"), None) is not None]
    if not rows:
        return f'<p class="muted">暂无数据：{html.escape(title)}</p>'
    x_values = [_as_float(row.get("elapsed_s"), 0.0) or 0.0 for row in rows]
    if len({round(value, 6) for value in x_values}) < 2:
        x_values = [float(index) for index in range(len(rows))]
        x_label = "样本序号"
    else:
        x_label = "时间 (s)"
    y_values = [float(_as_float(row.get("mean_dn"), 0.0) or 0.0) for row in rows]
    x_min, x_max = min(x_values), max(x_values)
    y_min, y_max = min(y_values), max(y_values)
    if x_max - x_min <= 1e-9:
        x_max = x_min + 1.0
    if y_max - y_min <= 1e-9:
        y_max = y_min + 1.0
    pad_left, pad_right, pad_top, pad_bottom = 58, 16, 30, 38
    plot_w = max(10, width - pad_left - pad_right)
    plot_h = max(10, height - pad_top - pad_bottom)

    def sx(value: float) -> float:
        return pad_left + (value - x_min) / (x_max - x_min) * plot_w

    def sy(value: float) -> float:
        return pad_top + (y_max - value) / (y_max - y_min) * plot_h

    colors = ("#2f7ed8", "#d9534f", "#2ca02c", "#9467bd", "#e377c2", "#8c564b")
    by_point: dict[str, list[tuple[int, Mapping[str, Any], float]]] = {}
    for index, (row, x_value) in enumerate(zip(rows, x_values)):
        by_point.setdefault(str(row.get("point_id") or "point"), []).append((index, row, x_value))
    parts: list[str] = []
    for series_index, (point_id, items) in enumerate(by_point.items()):
        color = colors[series_index % len(colors)]
        segment: list[tuple[float, float]] = []
        segments: list[list[tuple[float, float]]] = []
        previous: Mapping[str, Any] | None = None
        for _index, row, x_value in items:
            y_value = float(_as_float(row.get("mean_dn"), 0.0) or 0.0)
            if previous is not None:
                prev_slot = _as_int(previous.get("slot_index"), -1)
                slot = _as_int(row.get("slot_index"), -1)
                prev_x = float(_as_float(previous.get("elapsed_s"), 0.0) or 0.0)
                gap = (
                    (prev_slot >= 0 and slot >= 0 and slot - prev_slot > 1)
                    or abs(x_value - prev_x) > max(1.5 * float(plan.slot_s), 1.0)
                )
                if gap:
                    segments.append(segment)
                    segment = []
            segment.append((sx(x_value), sy(y_value)))
            previous = row
        if segment:
            segments.append(segment)
        for segment_points in segments:
            if len(segment_points) >= 2:
                path = " ".join(f"{x:.1f},{y:.1f}" for x, y in segment_points)
                parts.append(
                    f'<polyline fill="none" stroke="{color}" stroke-width="1.8" points="{path}" />'
                )
            for x, y in (segment_points if len(segment_points) <= 60 else segment_points[:60]):
                parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.2" fill="{color}" />')
        label_x = pad_left + 8 + (series_index % 4) * 150
        label_y = pad_top + 14 + (series_index // 4) * 14
        parts.append(
            f'<rect x="{label_x - 6}" y="{label_y - 9}" width="8" height="8" fill="{color}" />'
            f'<text x="{label_x + 4}" y="{label_y}" font-size="10" fill="#333">{html.escape(point_id)}</text>'
        )
    if missed:
        hold_start_elapsed = 0.0
        for item in missed:
            slot = _as_int(item.get("slot_index"), -1)
            if slot < 0:
                continue
            x_value = slot * float(plan.slot_s) - hold_start_elapsed
            if x_min <= x_value <= x_max:
                x = sx(x_value)
                parts.append(
                    f'<line x1="{x:.1f}" y1="{pad_top}" x2="{x:.1f}" y2="{pad_top + plot_h}" '
                    'stroke="#d9534f" stroke-width="1" stroke-dasharray="3,3" opacity="0.7" />'
                )
    ticks: list[str] = []
    for index in range(4):
        value = y_min + (y_max - y_min) * index / 3.0
        y = sy(value)
        ticks.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{pad_left + plot_w}" y2="{y:.1f}" stroke="#e5e5e5" />'
            f'<text x="{pad_left - 6}" y="{y + 3:.1f}" font-size="10" text-anchor="end" fill="#555">{_fmt(value, 1)}</text>'
        )
    for index in range(4):
        value = x_min + (x_max - x_min) * index / 3.0
        x = sx(value)
        ticks.append(
            f'<text x="{x:.1f}" y="{pad_top + plot_h + 16}" font-size="10" text-anchor="middle" fill="#555">{_fmt(value, 1)}</text>'
        )
    return (
        f'<figure class="chart"><figcaption>{html.escape(title)}</figcaption>'
        f'<svg viewBox="0 0 {width} {height}" role="img">'
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#fff" />'
        + "".join(ticks)
        + f'<text x="{pad_left + plot_w / 2:.0f}" y="{height - 6}" font-size="10" text-anchor="middle" fill="#555">{html.escape(x_label)}</text>'
        + f'<text x="12" y="{pad_top + plot_h / 2:.0f}" font-size="10" text-anchor="middle" fill="#555" transform="rotate(-90 12 {pad_top + plot_h / 2:.0f})">均值 (DN)</text>'
        + "".join(parts)
        + "</svg></figure>"
    )


def render_report_html(
    *,
    plan: Any,
    status: Any,
    ui_rows: Sequence[Mapping[str, Any]],
    calibration_rows: Sequence[Mapping[str, Any]],
    series: Mapping[str, Sequence[Mapping[str, Any]]],
    missed: Sequence[Mapping[str, Any]],
    sample_rows: Sequence[Mapping[str, Any]] = (),
    notes: Sequence[str] = (),
    metrics_source: str,
    output_dir: str,
    ui_row_fields: Sequence[str] = (),
    unit_legend: str = "",
) -> str:
    """Single-file offline HTML: summary + per-point/calibration detail + inline SVG charts.

    No script, no external link, no image file.  A stopped/failed run is always
    banner-flagged with its error; it is never rendered as finished.
    """
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    numeric = {
        "temp_c", "gpol_v", "frames", "samples", "mean_dn", "rms_dn", "bn_dn",
        "bn_reference_dn", "bn_residual_dn", "vn_dn", "diff_noise_dn",
        "noise3d_org_T", "noise3d_org_TI", "noise3d_org_TJ", "noise3d_org_TIJ",
        "noise3d_org_total_dn", "noise3d_nuc_IJ", "noise3d_nuc_I", "noise3d_nuc_J",
        "netd_mk", "blind_rate", "blind_total_bad_count", "blind_valid_ratio",
        "flicker_org_pixels", "flicker_org_ratio_percent", "flicker_org_temporal_pixels",
        "flicker_nuc_pixels", "flicker_nuc_ratio_percent", "flicker_nuc_temporal_pixels",
        "well_fill_ratio", "saturation_gap", "well_fill_gap", "saturation_guard_ratio",
        "drift_dn_per_min", "flicker_index", "noise_1f", "drift_limit", "flicker_limit",
        "drift_gap", "flicker_gap", "tint_us", "elapsed_s", "slot_index", "discard",
        "frame_count", "bn_hold_s", "bn_hold_interval_s",
    }
    labels = {
        "point_id": "工作点",
        "slot_index": "槽号",
        "group": "分组",
        "status": "采样状态",
        "run_state": "运行状态",
        "temp_c": "温度 (°C)",
        "hold_c": "hold (°C)",
        "gpol_v": "GPOL (V)",
        "tint_us": "Tint (μs)",
        "frames": "计划帧数",
        "discard": "丢弃帧",
        "frame_count": "实际帧数",
        "samples": "样本/槽数",
        "sampled_at": "采样时间",
        "elapsed_s": "已运行 (s)",
        "committed_at": "提交时间",
        "clock_source": "时钟",
        "calibration_id": "标定 ID",
        "bn_hold_s": "Bn 保持设定 (s)",
        "bn_hold_interval_s": "Bn 实际间隔 (s)",
        "metrics_source": "指标来源",
        "mean_dn": "均值 mean_dn (DN)",
        "rms_dn": "RMS (DN)",
        "bn_dn": "真实 Bn 偏置 (DN)",
        "bn_reference_dn": "Bn 参考 (DN)",
        "bn_residual_dn": "Bn 残差 (DN)",
        "vn_dn": "Vn 时域 σ (DN)",
        "diff_noise_dn": "差分噪声 (DN)",
        "noise3d_org_T": "ORG σ_t (DN)",
        "noise3d_org_TI": "ORG σ_tv (DN)",
        "noise3d_org_TJ": "ORG σ_th (DN)",
        "noise3d_org_TIJ": "ORG σ_tvh (DN)",
        "noise3d_org_total_dn": "ORG 总噪声 (DN)",
        "noise3d_nuc_IJ": "NUC σ_vh (DN)",
        "noise3d_nuc_I": "NUC σ_v (DN)",
        "noise3d_nuc_J": "NUC σ_h (DN)",
        "netd_mk": "NETD (mK, 固定参考)",
        "blind_rate": "盲元率 (%)",
        "blind_total_bad_count": "盲元数 (px)",
        "blind_valid_ratio": "有效像元比 (ratio)",
        "flicker_org_pixels": "原始闪元 (px)",
        "flicker_org_ratio_percent": "原始闪元率 (%)",
        "flicker_org_temporal_pixels": "原始时间跳变 (px)",
        "flicker_nuc_pixels": "NUC 闪元 (px)",
        "flicker_nuc_ratio_percent": "NUC 闪元率 (%)",
        "flicker_nuc_temporal_pixels": "NUC 时间跳变 (px)",
        "well_fill_ratio": "阱填充率 (ratio)",
        "saturation_gap": "饱和缺口 (ratio)",
        "well_fill_gap": "阱填充缺口 (ratio)",
        "saturation_guard_ratio": "饱和防线 (ratio)",
        "drift_dn_per_min": "漂移 (DN/min)",
        "flicker_index": "闪变指数 (慢漂比)",
        "noise_1f": "1/f 噪声 (DN)",
        "drift_limit": "漂移限值 (DN/min)",
        "flicker_limit": "闪变限值",
        "drift_gap": "漂移缺口 (DN/min)",
        "flicker_gap": "闪变缺口",
        "verdict": "判定",
        "note": "备注",
    }

    def label(key: str) -> str:
        return labels.get(key, key)

    def cell(key: str, value: Any) -> str:
        if key in numeric:
            return _fmt(value)
        if isinstance(value, bool):
            return "是" if value else "否"
        return html.escape(str(value if value is not None else "—"))

    def table(header: Sequence[str], rows: Sequence[Mapping[str, Any]], empty: str) -> str:
        return (
            "<table><thead><tr>"
            + "".join(f"<th>{html.escape(label(key))}</th>" for key in header)
            + "</tr></thead><tbody>"
            + (
                "".join(
                    "<tr" + (f' class="verdict-{html.escape(str(row.get("verdict") or ""))}"' if row.get("verdict") else "") + ">"
                    + "".join(f"<td>{cell(key, row.get(key))}</td>" for key in header)
                    + "</tr>"
                    for row in rows
                )
                or f'<tr><td colspan="{max(1, len(header))}">{html.escape(empty)}</td></tr>'
            )
            + "</tbody></table>"
        )

    compare_header = (
        "point_id", "slot_index", "group", "status", "temp_c", "gpol_v", "tint_us",
        "samples", "mean_dn", "rms_dn", "bn_dn", "vn_dn", "diff_noise_dn", "netd_mk",
        "blind_rate", "flicker_org_pixels", "flicker_nuc_pixels", "drift_dn_per_min",
        "flicker_index", "verdict", "note",
    )
    comparison = table(compare_header, ui_rows, "无已提交工作点")
    sample_detail = table(ui_row_fields, sample_rows, "journal 中没有采样行")
    detail = table(ui_row_fields, ui_rows, "无逐点明细")
    calibration_header = (
        "point_id", "group", "status", "sampled_at", "mean_dn", "rms_dn", "bn_dn",
        "bn_reference_dn", "bn_residual_dn", "vn_dn", "diff_noise_dn", "noise3d_org_T",
        "noise3d_org_TI", "noise3d_org_TJ", "noise3d_org_TIJ", "noise3d_nuc_IJ",
        "noise3d_nuc_I", "noise3d_nuc_J", "netd_mk", "blind_total_bad_count",
        "flicker_org_pixels", "flicker_nuc_pixels", "calibration_id",
        "bn_hold_s", "bn_hold_interval_s", "note",
    )
    calibration = table(calibration_header, calibration_rows, "无标定记录")
    charts = "".join(
        render_series_svg(series.get(key, ()), title, plan, missed)
        for key, title in (
            ("35", "35 °C 标定序列"),
            ("hold", f"hold {plan.hold_c:g} °C 长测序列"),
            ("20", "20 °C 独立 Bn 参考序列"),
            ("bn", "独立 Bn 复验序列"),
        )
    )
    note_items = "".join(f"<li>{html.escape(str(item))}</li>" for item in notes) or "<li>无</li>"
    missed_items = "".join(
        f"<li>槽 {_as_int(item.get('slot_index'), -1)}: {html.escape(str(item.get('reason') or ''))}"
        f" @ {html.escape(str(item.get('at') or ''))}</li>"
        for item in missed
    ) or "<li>无</li>"
    banners: list[str] = []
    if status.state != "finished":
        detail_text = {
            "stopped": "操作员停止/中断：已提交点保留，未采槽不补采，本报告不是完整长测归档。",
            "failed": "长测失败并收尾：已提交点保留，失败原因见下方 error，本报告不是完整长测归档。",
        }.get(status.state, f"运行状态 {status.state}：报告不完整。")
        banners.append(
            f'<p class="warn"><strong>未完成长测（{html.escape(status.state)}）</strong>：'
            f"{html.escape(detail_text)}"
            + (f" 错误：{html.escape(status.error)}" if status.error else "")
            + "</p>"
        )
    if status.clock_source == "virtual":
        banners.append(
            '<p class="warn"><strong>虚拟/离线时钟</strong>：本报告时间由 virtual 时钟推进，'
            "不得作为实机长测计时证据。</p>"
        )
    if metrics_source == "drift_metrics":
        source_note = "指标来源：drift_metrics（纯算法，已对齐 C++ 黄金向量）。"
    else:
        source_note = (
            f"指标来源：{metrics_source or '未知'}"
            "（临时/非 drift_metrics）— noise_1f / flicker_index 为临时定义，"
            "不能作为 GJB 结论。"
        )
    style = (
        "body{font-family:Segoe UI,Microsoft YaHei,sans-serif;margin:24px;color:#222;background:#fff}"
        "h1{font-size:20px}h2{font-size:15px;margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}"
        "table{border-collapse:collapse;width:100%;font-size:12px;margin-top:8px}"
        "th,td{border:1px solid #ddd;padding:4px 6px;text-align:left;white-space:nowrap}"
        "th{background:#f6f6f6}tr.verdict-pass td{background:#f2fbf2}tr.verdict-fail td{background:#fdf2f2}"
        "tr.verdict-invalid td{color:#777}.muted{color:#777}.warn{background:#fff6e5;border-left:4px solid #e0a000;padding:8px}"
        ".chart{margin:12px 0}.chart figcaption{font-size:12px;color:#444;margin-bottom:4px}"
        "svg{width:100%;height:auto;border:1px solid #eee}footer{margin-top:28px;font-size:11px;color:#777}"
    )
    summary = (
        "<table><tbody>"
        f"<tr><th>状态</th><td>{html.escape(status.state)} / {html.escape(status.phase)}</td></tr>"
        f"<tr><th>消息</th><td>{html.escape(status.message)}</td></tr>"
        f"<tr><th>错误</th><td>{html.escape(status.error or '—')}</td></tr>"
        f"<tr><th>时钟来源</th><td>{html.escape(status.clock_source)}</td></tr>"
        f"<tr><th>计划</th><td>hold {plan.hold_c:g}°C；{plan.slot_count} 槽 × {plan.slot_s:g}s；"
        f"预算 {plan.duration_s:g}s</td></tr>"
        f"<tr><th>已提交点 / 错过槽 / 总槽</th><td>{status.committed_points} / "
        f"{status.missed_slots} / {status.slot_count}</td></tr>"
        f"<tr><th>运行/覆盖/采样至 (s)</th><td>{float(status.elapsed_s):.3f} / "
        f"{float(status.coverage_s):.3f} / {float(status.sampled_until_s):.3f}</td></tr>"
        f"<tr><th>完成说明</th><td>{html.escape(status.completion_note or '—')}</td></tr>"
        f"<tr><th>标定 ID</th><td>{html.escape(', '.join(status.calibration_ids) or '—')}</td></tr>"
        "</tbody></table>"
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>FPA 长测报告 {html.escape(plan.recipe_id)}</title><style>{style}</style></head><body>"
        f"<h1>FPA 长测报告 — {html.escape(plan.recipe_id)} v{html.escape(plan.recipe_version)}</h1>"
        f'<p class="muted">生成时间 (UTC): {html.escape(generated)}；导出时间戳以本行为准；'
        f"运行目录：<code>{html.escape(output_dir)}</code></p>"
        + "".join(banners)
        + f'<p class="warn">{html.escape(source_note)}</p>'
        f"<p class=\"muted\">{html.escape(unit_legend)}</p>"
        + "<h2>运行摘要</h2>"
        + summary
        + "<h2>全工作点比较（组汇总/可读）</h2>"
        + comparison
        + f"<h2>逐槽采样明细（journal 全量：{len(sample_rows)} 行，slot × point）</h2>"
        + sample_detail
        + "<h2>逐点明细（真实 Bn / Vn / 差分噪声 / ORG 四 / NUC 三 / NETD / 盲元 / 闪元）</h2>"
        + detail
        + "<h2>标定与独立 Bn 验证</h2>"
        + calibration
        + "<h2>趋势</h2>"
        + charts
        + "<h2>错过/暂停跨槽</h2><ul>"
        + missed_items
        + "</ul>"
        + "<h2>备注</h2><ul>"
        + note_items
        + "</ul>"
        + "<footer>限制：未接真实硬件时本报告为离线/仿真结果；"
        "真实 Bn 为固定参考偏置（非时域差分），时域噪声单列 Vn，差分估计单列 diff_noise_dn；"
        "供电只读确认，服务不会自动上电；温度稳定性依赖工位控温回读；"
        "HTML 单文件离线（内嵌 SVG，无脚本、无外链）。</footer></body></html>"
    )
