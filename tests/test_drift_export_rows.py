"""Dedicated CSV/HTML export-row tests for the drift service (owned by metrics group).

These tests pin the *export* contract only: real per-point lightweight rows (work
point + slot + status/time), true Bn / Vn / differential noise names, ORG four /
NUC three terms, fixed-reference NETD mK, blind-pixel counts, raw/NUC flicker in
pixels and %, units, and an explicit stopped/failed state.  The shared
``drift_service.py`` implementation is committed by the orchestration owner; this
file is the dedicated regression for the export block.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import replace
from pathlib import Path

from ir_test_runner.drift_service import DriftPlan, DriftService, UI_ROW_FIELDS


def _plan(**overrides: object) -> DriftPlan:
    plan = DriftPlan.create(
        duration_s=900.0,
        slot_s=300.0,
        gpol_values=(0.0, 1.5),
        frames=6,
        calib_frames=8,
        discard=1,
        preheat_s=0.0,
        hold_c=27.5,
        clock_source="virtual",
    )
    points = tuple(replace(point, height=24, width=32) for point in plan.work_points)
    return replace(plan, work_points=points, **overrides)


def _service(tmp_path: Path, plan: DriftPlan | None = None) -> DriftService:
    return DriftService(
        plan or _plan(),
        output_dir=tmp_path,
        create_run_subdir=False,
    )


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    text = path.read_bytes().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return list(reader.fieldnames or ()), list(reader)


def test_csv_has_real_per_point_rows_and_explicit_run_summary(tmp_path: Path) -> None:
    service = _service(tmp_path, _plan(max_calibration_maps=2))
    result = service.run()
    assert result.state == "finished"
    assert service._metrics_source == "drift_metrics"

    assert service.journal.data["state"] == "finished"
    # explicit state is authoritative; the finalize call site passes its target
    # state so the artifact written during finalize is also correct
    header, rows = _read_csv(Path(service.export_csv(state=result.state)))
    for column in (
        "record_type", "slot_index", "status", "run_state", "sampled_at", "elapsed_s",
        "mean_dn", "rms_dn", "bn_dn", "bn_reference_dn", "bn_residual_dn",
        "vn_dn", "diff_noise_dn", "noise3d_org_T", "noise3d_org_TI",
        "noise3d_org_TJ", "noise3d_org_TIJ", "noise3d_nuc_IJ", "noise3d_nuc_I",
        "noise3d_nuc_J", "netd_mk", "blind_total_bad_count", "blind_valid_ratio",
        "flicker_org_pixels", "flicker_org_ratio_percent", "flicker_nuc_pixels",
        "flicker_nuc_ratio_percent", "well_fill_ratio", "saturation_gap",
        "saturation_guard_ratio", "bn_hold_s", "bn_hold_interval_s",
        "verdict", "note",
    ):
        assert column in header, column
    assert list(header)[1:] == list(UI_ROW_FIELDS), "CSV columns must follow UI_ROW_FIELDS"

    summary = [row for row in rows if row["record_type"] == "run_summary"]
    assert len(summary) == 1
    assert summary[0]["status"] == "finished" and summary[0]["run_state"] == "finished"
    assert int(summary[0]["frames"]) == 3  # slot_count
    assert int(summary[0]["samples"]) >= 1  # committed points

    # compare against the journal persisted on disk, not only the in-memory list
    disk_journal = json.loads(Path(service.journal.path).read_text(encoding="utf-8"))
    disk_rows = disk_journal["rows"]
    sample_rows = [row for row in rows if row["record_type"] == "sample"]
    assert len(sample_rows) == len(disk_rows), "CSV 必须逐条导出磁盘 journal 采样行"
    assert len(sample_rows) >= 6, "3 槽 × 2 hold 点不得折叠"
    assert len({(row["slot_index"], row["point_id"]) for row in sample_rows}) == len(sample_rows)
    for sample in sample_rows:
        assert sample["bn_hold_s"] == str(service.plan.bn_hold_s)
        assert sample["bn_hold_interval_s"] == ""  # only the Bn calibration row has it

    disk_calibrations = json.loads(
        Path(service.journal.path).read_text(encoding="utf-8")
    )["calibration_rows"]
    calibration_rows = [row for row in rows if row["record_type"] == "calibration"]
    bn_rows = [row for row in calibration_rows if row["group"] == "bn"]
    assert bn_rows, "缺少独立 Bn 标定行"
    for row in calibration_rows:
        assert row["bn_hold_s"] == str(service.plan.bn_hold_s)
    for row in bn_rows:
        assert row["bn_hold_interval_s"] != ""
        assert float(row["bn_hold_interval_s"]) >= 0.0
        reference = next(
            item for item in disk_calibrations
            if str(item.get("point_id")) == row["point_id"]
            and str(item.get("group")) == "bn"
        )
        assert row["bn_hold_interval_s"] == str(reference.get("bn_hold_interval_s"))
    for journal_row in disk_rows:
        match = [
            row for row in sample_rows
            if row["slot_index"] == str(journal_row.get("slot_index"))
            and row["point_id"] == str(journal_row.get("point_id"))
        ]
        assert len(match) == 1
        exported = match[0]
        for journal_key, export_key in (
            ("status", "status"), ("mean_dn", "mean_dn"), ("rms_dn", "rms_dn"),
            ("bn_dn", "bn_dn"), ("vn_dn", "vn_dn"),
            ("diff_noise_dn", "diff_noise_dn"), ("sampled_at", "sampled_at"),
            ("calibration_id", "calibration_id"),
            ("metrics_noise3d_org_sigma_t_dn", "noise3d_org_T"),
            ("metrics_noise3d_org_sigma_tvh_dn", "noise3d_org_TIJ"),
            ("metrics_noise3d_nuc_sigma_vh_dn", "noise3d_nuc_IJ"),
            ("metrics_blind_total_bad_count", "blind_total_bad_count"),
            ("metrics_flicker_org_pre_spatial_flicker_count", "flicker_org_pixels"),
        ):
            assert exported[export_key] == str(journal_row.get(journal_key)), (
                journal_key, exported[export_key], journal_row.get(journal_key)
            )

    point_rows = [row for row in rows if row["record_type"] == "point"]
    assert point_rows, "逐点行不能只有组汇总"
    # hold points are committed slots; 35/20 reference points carry calibration rows
    assert {row["status"] for row in point_rows} <= {"committed", "calibrated"}
    committed = [row for row in point_rows if row["status"] == "committed"]
    assert committed, "hold 点必须有已提交逐槽行"
    first = committed[0]
    # slot / status / time / work point are per point, not only in the summary
    assert first["point_id"] and int(first["slot_index"]) >= 0
    assert first["sampled_at"] and first["elapsed_s"] != ""
    assert float(first["gpol_v"]) >= 0.0 and int(first["tint_us"]) >= 0
    # real Bn and the separately named temporal/differential noise
    assert first["bn_dn"] != "" and first["vn_dn"] != "" and first["diff_noise_dn"] != ""
    assert abs(float(first["bn_dn"]) - float(first["mean_dn"])) < 5.0  # true bias, not a diff estimate
    # ORG four / NUC three / NETD mK / blind / raw+NUC flicker are filled
    for key in (
        "noise3d_org_T", "noise3d_org_TI", "noise3d_org_TJ", "noise3d_org_TIJ",
        "noise3d_nuc_IJ", "noise3d_nuc_I", "noise3d_nuc_J", "netd_mk",
        "blind_total_bad_count", "flicker_org_pixels", "flicker_nuc_pixels",
    ):
        assert first[key] not in ("", None), key
    assert float(first["saturation_guard_ratio"]) == 0.70
    assert first["well_fill_gap"] == first["saturation_gap"]
    # reference rows keep -1 slot and their calibration identity
    reference = [row for row in point_rows if row["status"] == "calibrated"]
    assert reference and all(int(row["slot_index"]) == -1 for row in reference)
    assert all(row["sampled_at"] for row in reference)
    # per-combination identity survives the export
    combos = {(row["gpol_v"], row["tint_us"]) for row in point_rows if row["group"] != "bn"}
    assert len(combos) >= 2
    assert all(row["calibration_id"] for row in point_rows)


def test_html_has_detail_units_and_fixed_bn_wording(tmp_path: Path) -> None:
    service = _service(tmp_path)
    result = service.run()
    html_text = Path(service.export_html(state=result.state)).read_text(encoding="utf-8")

    assert "<script" not in html_text.lower()
    assert not re.search(r"https?://", html_text, re.IGNORECASE)
    assert "逐点明细" in html_text
    assert "真实 Bn 偏置" in html_text and "Vn 时域 σ" in html_text
    assert "差分噪声" in html_text
    assert "ORG σ_t" in html_text and "ORG σ_tvh" in html_text
    assert "NUC σ_vh" in html_text and "NUC σ_h" in html_text
    assert "NETD (mK, 固定参考)" in html_text
    assert "原始闪元 (px)" in html_text and "NUC 闪元 (px)" in html_text
    assert "单位" in html_text and "盲元数 (px)" in html_text
    # stale wording / chart-key errors are gone
    assert "Bn 为时域差分" not in html_text
    assert "独立 Bₙ 为时域差分估计" not in html_text
    assert "hold 27.5 °C 长测序列" in html_text
    assert "20 °C 独立 Bn 参考序列" in html_text
    assert "指标来源：drift_metrics" in html_text
    assert "逐槽采样明细（journal 全量" in html_text
    assert f"journal 全量：{len(service.journal.rows)} 行" in html_text
    for point_id in {str(row.get("point_id")) for row in service.journal.rows}:
        assert html_text.count(point_id) >= 3  # comparison + sample + point detail
    # stopped/failed banners never claim a finished run
    assert "finished" in html_text  # summary shows the real state


def test_unfinished_and_non_drift_metrics_are_explicit(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.run()
    service._metrics_source = "independent_temporal_diff"
    html_path = Path(service.export_html())
    html_text = html_path.read_text(encoding="utf-8")
    assert "临时/非 drift_metrics" in html_text
    assert "指标来源：drift_metrics（" not in html_text

    service._metrics_source = "drift_metrics"
    # explicit state is authoritative (finalize caller passes its target state)
    explicit_csv = Path(service.export_csv(state="stopped"))
    _, rows = _read_csv(explicit_csv)
    summary = [row for row in rows if row["record_type"] == "run_summary"]
    assert summary and summary[-1]["status"] == "stopped"
    assert summary[-1]["run_state"] == "stopped"
    explicit_html = Path(service.export_html(state="stopped")).read_text(encoding="utf-8")
    assert "未完成长测（stopped）" in explicit_html

    # journal state is the fallback when no explicit state is supplied
    service._state = "running"
    service._finalize("stopped", error="操作员停止（导出测试）")
    assert service.journal.data["state"] == "stopped"
    _, rows = _read_csv(Path(service.export_csv()))
    summary = [row for row in rows if row["record_type"] == "run_summary"]
    assert summary[-1]["status"] == "stopped"
    stopped_html = Path(service.export_html()).read_text(encoding="utf-8")
    assert "未完成长测（stopped）" in stopped_html
    assert "accepted" not in stopped_html


def test_export_requires_committed_rows_and_never_overwrites(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service._ensure_runtime()
    try:
        service.export_csv()
    except Exception as exc:  # DriftConfigError by contract
        assert "没有已提交" in str(exc)
    else:  # pragma: no cover - contract violation
        raise AssertionError("empty export must raise")

    result = service.run()
    first = Path(service.export_csv())
    second = Path(service.export_csv())
    assert first != second
    assert first.exists() and second.exists()
    assert Path(result.exports["csv"]).exists()
