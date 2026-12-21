"""Drift / long-run node modules and their runner handler table (zero Qt).

This module is the orchestration face of :mod:`ir_test_runner.drift_service`:

* :func:`register_drift_modules` adds ``drift.*`` :class:`ModuleSpec` entries so the
  Designer, flow validation and the runner registry agree on ids/params/outputs.
* :func:`build_drift_handlers` returns the handler table the station session merges into
  ``DirectHardwareSession.handlers()``.  Every handler is a thin adapter: it resolves the
  plan from node params / recipe JSONC / ``ctx.vars``, reuses one :class:`DriftService`
  stored on the session (``session._drift_service``), and publishes the UI contract into
  ``ctx.vars``.

Safety rules
------------
* **No automatic power-on** — the power hook only calls the session's *read-only*
  ``power_status()`` (or ``power_read`` fallback).  It never calls ``power.set_output``.
* **No silent simulation** — on a strict hardware session a missing capture / power /
  blackbody capability raises :class:`CriticalFaultError` instead of fabricating data.
* **Pause at safe boundaries only** — the per-slot handler calls
  ``ctx.wait_while_paused()`` before any acquisition and uses ``ctx.wait_ms`` for pacing;
  cancellation is always checked first.
* **Zero Qt** — only the core module dataclasses, the runner context and the drift
  service are imported.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from ir_test_designer.core.modules import (
    ModuleRegistry,
    ModuleSpec,
    OutputPortDef,
    ParamDef,
)
from ir_test_runner.context import CriticalFaultError, NodeHandler, RunContext
from ir_test_runner.drift_service import (
    JOURNAL_NAME,
    BatchEvidence,
    DriftBatchMismatch,
    DriftConfigError,
    DriftError,
    DriftHooks,
    DriftPlan,
    DriftService,
    DriftStopped,
    DriftWorkPoint,
    PowerEvidence,
    TemperatureEvidence,
    _as_bool,
    _as_dict,
    _as_float,
    _as_int,
    _as_sequence,
    _as_text,
    _strip_jsonc,
    load_recipe_json,
    unique_run_dir,
)
from ir_test_runner.workpoint_handoff import (
    WorkpointHandoffError,
    is_handoff_manifest_mapping,
    validate_handoff_for_import,
)

try:  # numpy is a declared dependency; the adapter stays importable without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


#: Plan-bearing node parameter block (kept identical across drift modules for binding).
_PLAN_PARAMS: tuple[ParamDef, ...] = (
    ParamDef("recipe_path", "str", "", description="配方 JSON/JSONC 路径（相对项目目录解析）"),
    ParamDef("handoff_manifest_path", "str", "", description="跨工程工作点交接清单 JSON/JSONC 路径（透传帧频与读出模式，校验极性与物理时序）"),
    ParamDef("work_points_json", "str", "", description="内联工作点数组 JSON；空则用配方/GPOL×Tint 生成"),
    ParamDef("plan_json", "str", "", description="内联计划 JSON/JSONC；优先于 recipe_path"),
    ParamDef("output_dir", "str", "", description="输出基目录；默认 project_dir/output（自动创建 run_*）"),
    ParamDef("high_c", "float", 35.0, "°C", description="标定高点温度"),
    ParamDef("low_c", "float", 20.0, "°C", description="标定低点温度"),
    ParamDef("hold_c", "float", 20.0, "°C", description="长测 hold 温度"),
    ParamDef("duration_s", "float", 18000.0, "s", description="长测预算（默认 5 h）"),
    ParamDef("slot_s", "float", 300.0, "s", description="分时采样槽周期"),
    ParamDef("preheat_s", "float", 600.0, "s", description="控温后预热/浸泡时间"),
    ParamDef("bn_hold_s", "float", 60.0, "s", description="20 °C 低点标定到独立 Bn 的最短间隔（TE 可改）"),
    ParamDef("gpol_values", "str", "0", description="逗号分隔 GPOL 工作点，如 0,1.5"),
    ParamDef("tint_values", "str", "0", description="逗号分隔积分时间 (us)，如 0,1000"),
    ParamDef("frames", "int", 100, "frames", description="每槽每点帧数"),
    ParamDef("calib_frames", "int", 100, "frames", description="标定/独立 Bₙ 帧数"),
    ParamDef("discard", "int", 12, "frames", description="每批丢弃帧数"),
    ParamDef("clock_source", "enum", "auto", "", choices=("auto", "virtual", "wall"), description="时钟来源（真实硬件禁止 virtual）"),
    ParamDef("drift_limit_dn_per_min", "float", 1.0, "DN/min", description="漂移阈值"),
    ParamDef("flicker_limit", "float", 0.5, "", description="闪烁指数阈值"),
    ParamDef("bn_rel_tolerance", "float", 0.15, "", description="独立 Bₙ 相对容差"),
    ParamDef("bn_abs_tolerance_dn", "float", 0.75, "DN", description="独立 Bₙ 绝对容差"),
    ParamDef("power_resource_id", "str", "", description="只读供电确认的逻辑资源 ID"),
    ParamDef("power_channel", "int", 1, "", description="只读供电确认通道"),
    ParamDef("power_min_voltage_v", "float", 0.0, "V", description="供电确认最低电压（0=只要求已开启）"),
    ParamDef("power_min_current_a", "float", 0.0, "A", description="供电确认最低电流"),
    ParamDef("save_raw_batches", "bool", False, "", description="是否按批次原子落盘原始 RAW 帧立方体与 meta.json（供外部复算/ISP 回放）"),
)

_PLAN_OUTPUTS: tuple[OutputPortDef, ...] = (
    OutputPortDef("plan_fingerprint", "str"),
    OutputPortDef("plan_id", "str"),
    OutputPortDef("work_points", "array"),
    OutputPortDef("hold_points", "array"),
    OutputPortDef("slot_count", "int"),
    OutputPortDef("clock_source", "str"),
    OutputPortDef("budget_s", "float", unit="s"),
    OutputPortDef("output_dir", "str"),
    OutputPortDef("summary", "object"),
)

#: All drift node ids in execution order (UI binding / example authors use this list).
DRIFT_MODULE_IDS = (
    "drift.plan",
    "drift.preflight",
    "drift.calibrate",
    "drift.verify_bn",
    "drift.begin_hold",
    "drift.sample_slot",
    "drift.analyze",
    "drift.nearstate_check",
    "drift.run",
    "drift.export_report",
)

DRIFT_MODULES: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        module_id="drift.plan",
        name="长测计划/配方预检",
        category="长测与漂移",
        description="解析配方 JSONC/节点参数，校验 ≥2 工作点、5 h 预算与输出目录；不写入结果",
        required_resource_kind="",
        params=_PLAN_PARAMS,
        outputs=_PLAN_OUTPUTS,
    ),
    ModuleSpec(
        module_id="drift.preflight",
        name="长测预检（只读）",
        category="长测与漂移",
        description="只读确认供电、温度与输出目录可写；不自动上电，不启动采样",
        required_resource_kind="",
        params=_PLAN_PARAMS,
        outputs=(
            OutputPortDef("preflight_ok", "bool"),
            OutputPortDef("issues", "array"),
            OutputPortDef("warnings", "array"),
            OutputPortDef("log", "array"),
            OutputPortDef("power_ok", "bool"),
            OutputPortDef("power_source", "str"),
            OutputPortDef("temp_ok", "bool"),
            OutputPortDef("temp_source", "str"),
            OutputPortDef("actual_c", "float", unit="°C"),
            OutputPortDef("clock_source", "str"),
            OutputPortDef("work_points", "array"),
            OutputPortDef("budget", "object"),
        ),
    ),
    ModuleSpec(
        module_id="drift.calibrate",
        name="35→20 标定与独立 Bₙ 验证",
        category="长测与漂移",
        description="按工作点配置执行 35 °C 高点、20 °C 低点、独立 Bₙ 验证批；缺标定的组合禁止进入监测",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("stage", "enum", "all", "", choices=("all", "high", "low", "bn"), description="阶段：all=35+20+Bn；high/low/bn=三按钮独立流程"),
            ParamDef("soak", "bool", True, description="每次控温后执行预热/浸泡"),
            ParamDef("require_bn_pass", "bool", True, description="Bₙ 未通过时阻断监测"),
        ),
        outputs=(
            OutputPortDef("calibration_ok", "bool"),
            OutputPortDef("stage", "str"),
            OutputPortDef("stage_complete", "bool"),
            OutputPortDef("calibration_ids", "array"),
            OutputPortDef("point_count", "int"),
            OutputPortDef("group_count", "int"),
            OutputPortDef("failures", "array"),
            OutputPortDef("rows", "array"),
            OutputPortDef("verify", "object"),
            OutputPortDef("clock_source", "str"),
        ),
    ),
    ModuleSpec(
        module_id="drift.verify_bn",
        name="独立 Bₙ 复验",
        category="长测与漂移",
        description="在低点重新采集一批，独立估计 Bₙ 并与标定参考值比较；失败阻断后续监测",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("point_id", "str", "", description="仅复验指定工作点；空=全部 hold 工作点"),
        ),
        outputs=(
            OutputPortDef("passed", "bool"),
            OutputPortDef("failures", "array"),
            OutputPortDef("rows", "array"),
            OutputPortDef("bn_dn", "float", unit="DN"),
            OutputPortDef("clock_source", "str"),
        ),
    ),
    ModuleSpec(
        module_id="drift.begin_hold",
        name="开始长测（控温/预热）",
        category="长测与漂移",
        description="确认供电与 hold 温度、执行预热、初始化计时起点；要求已有通过 Bₙ 的标定",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("soak", "bool", True, description="执行预热/浸泡"),
        ),
        outputs=(
            OutputPortDef("hold_started", "bool"),
            OutputPortDef("hold_started_at", "str"),
            OutputPortDef("slot_count", "int"),
            OutputPortDef("next_slot", "int"),
            OutputPortDef("missed_slots", "int"),
            OutputPortDef("reconciled_points", "int"),
            OutputPortDef("temp_c", "float", unit="°C"),
            OutputPortDef("power_ok", "bool"),
            OutputPortDef("clock_source", "str"),
        ),
    ),
    ModuleSpec(
        module_id="drift.sample_slot",
        name="分时采样槽",
        category="长测与漂移",
        description="在安全边界暂停检查后等待槽截止、确认供电/温度、采集并逐点原子提交；跨槽记录 missed",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("slot_index", "int", -1, description="-1=按日志下一槽；>=0=指定槽"),
            ParamDef("wait", "bool", True, description="未到截止时间时协作等待"),
        ),
        outputs=(
            OutputPortDef("slot_index", "int"),
            OutputPortDef("status", "str"),
            OutputPortDef("committed", "int"),
            OutputPortDef("failed_points", "int"),
            OutputPortDef("late_by_s", "float", unit="s"),
            OutputPortDef("missed_slots", "int"),
            OutputPortDef("reconciled_points", "int"),
            OutputPortDef("rows", "array"),
            OutputPortDef("batch_refs", "array"),
            OutputPortDef("elapsed_s", "float", unit="s"),
            OutputPortDef("remaining_s", "float", unit="s"),
            OutputPortDef("last_mean_image", "array"),
            OutputPortDef("last_rms_image", "array"),
            OutputPortDef("clock_source", "str"),
        ),
    ),
    ModuleSpec(
        module_id="drift.analyze",
        name="同批多工作点分析",
        category="长测与漂移",
        description="对会话缓存中的同一批次一次性计算多个工作点的均值/RMS/独立 Bₙ（不重采、不提交）",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("batch_ref", "str", "", description="会话缓存批次引用；空=最近批次"),
            ParamDef("point_ids", "str", "", description="逗号分隔工作点；空=hold 工作点"),
            ParamDef("apply_nuc", "bool", True, description="应用该工作点自己的 K/B"),
        ),
        outputs=(
            OutputPortDef("batch_ref", "str"),
            OutputPortDef("point_count", "int"),
            OutputPortDef("rows", "array"),
            OutputPortDef("mean_image", "array", unit="DN"),
            OutputPortDef("rms_image", "array", unit="DN"),
            OutputPortDef("mean_dn", "float", unit="DN"),
            OutputPortDef("metrics_source", "str"),
            OutputPortDef("saturation_dn", "float", unit="DN"),
        ),
    ),
    ModuleSpec(
        module_id="drift.run",
        name="长测全流程（阻塞）",
        category="长测与漂移",
        description="预检→标定→hold→逐槽采样→导出一次跑完；用于 headless/离线 5 h；UI 长测按钮建议用 begin_hold+loop(sample_slot)",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("soak", "bool", True, description="控温后预热/浸泡"),
            ParamDef("force_calibration", "bool", False, description="即使已有标定也重标"),
            ParamDef("export", "bool", True, description="结束时导出 CSV/HTML"),
        ),
        outputs=(
            OutputPortDef("state", "str"),
            OutputPortDef("error", "str"),
            OutputPortDef("committed_points", "int"),
            OutputPortDef("missed_slots", "int"),
            OutputPortDef("slot_count", "int"),
            OutputPortDef("elapsed_s", "float", unit="s"),
            OutputPortDef("calibration_ids", "array"),
            OutputPortDef("exports", "object"),
            OutputPortDef("output_dir", "str"),
            OutputPortDef("clock_source", "str"),
        ),
    ),
    ModuleSpec(
        module_id="drift.export_report",
        name="导出长测报告",
        category="长测与漂移",
        description="导出全工作点比较 CSV（UTF-8-SIG）或单文件离线 HTML（内嵌 SVG，无脚本/外链）；不覆盖已有文件",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("format", "enum", "html", "", choices=("csv", "html"), description="导出格式"),
            ParamDef("path", "str", "", description="目标路径；默认写入运行目录"),
            ParamDef("include_calibration", "bool", True, description="CSV 是否附带标定行"),
            ParamDef("detail", "bool", False, description="CSV 导出逐槽明细（默认聚合表）"),
        ),
        outputs=(
            OutputPortDef("ok", "bool"),
            OutputPortDef("format", "str"),
            OutputPortDef("path", "str"),
            OutputPortDef("bytes", "int"),
            OutputPortDef("row_count", "int"),
            OutputPortDef("exported_at", "str"),
            OutputPortDef("csv_path", "str"),
            OutputPortDef("html_path", "str"),
            OutputPortDef("output_dir", "str"),
        ),
    ),
    ModuleSpec(
        module_id="drift.nearstate_check",
        name="近态双账单与双温盲元分析",
        category="长测与漂移",
        description="按 self_b/split_b/external_b 解耦纯时域闪元（Bill A）与 FPN 慢漂固残（Bill B），可选对比单/双温盲元掩膜",
        required_resource_kind="",
        params=_PLAN_PARAMS + (
            ParamDef("frames_var", "str", "frames", description="三维帧栈变量名 (N, H, W)"),
            ParamDef("service_batch_ref", "str", "", description="从长测服务当前批只读视图分析（禁止重采）"),
            ParamDef("point_id", "str", "", description="service_batch_ref 模式对应工作点"),
            ParamDef("mode", "enum", "standard", "", choices=("standard", "explore"), description="standard=强制精确帧数；explore=显式记录切分"),
            ParamDef("b_mode", "enum", "indep_b", "", choices=("indep_b", "split_b", "self_b", "external_b"), description="基准 B 模式（默认 indep_b，防 self_b 漏检慢 RTS）"),
            ParamDef("b_frames", "int", 100, "frames", description="indep_b 模式前段基准帧数（默认 100）"),
            ParamDef("eval_frames", "int", 100, "frames", description="indep_b 标准配方后段评价帧数（默认 100，总帧数 200）"),
            ParamDef("external_b_var", "str", "", description="external_b 模式使用的二维基准 B 变量名"),
            ParamDef("blind_mask_var", "str", "", description="盲元掩膜变量名（非零=盲元）"),
            ParamDef("vn_low_var", "str", "", description="可选：低温 Vn 图变量名（用于双温盲元对比）"),
            ParamDef("vn_high_var", "str", "", description="可选：高温 Vn 图变量名（用于双温盲元对比）"),
            ParamDef("dead_mask_var", "str", "", description="可选：死像元掩膜变量名（非零=死像元）"),
            ParamDef("stripe_mask_var", "str", "", description="可选：斜纹掩膜变量名（非零=斜纹，仅排除对照不改盲元）"),
            ParamDef("threshold_factor", "float", 2.0, "", description="双温过噪倍数阈值（默认 2×mean）"),
            ParamDef("dn_thresholds", "str", "50,70,100", description="固定 DN 阈值列（逗号分隔）"),
        ),
        outputs=(
            OutputPortDef("b_mode", "str"),
            OutputPortDef("valid_pixels", "int"),
            OutputPortDef("blind_pixels", "int"),
            OutputPortDef("bill_a_temporal", "object"),
            OutputPortDef("bill_b_fpn_drift", "object"),
            OutputPortDef("combined_dn_exceedance", "object"),
            OutputPortDef("same_eval_comparison", "object"),
            OutputPortDef("diagnostics", "object"),
            OutputPortDef("stripe_analysis", "object"),
            OutputPortDef("dual_temp_mask_summary", "object"),
            OutputPortDef("dual_temp_cross_check", "object"),
            OutputPortDef("frame_contract", "object"),
            OutputPortDef("split_record", "object"),
            OutputPortDef("reference_meta", "object"),
            OutputPortDef("warnings", "array"),
        ),
    ),
)


def register_drift_modules(registry: ModuleRegistry) -> ModuleRegistry:
    """Idempotently register every ``drift.*`` module spec."""
    for spec in DRIFT_MODULES:
        if not registry.has(spec.module_id):
            registry.register(spec)
    return registry




# --------------------------------------------------------------------------- plan resolution


def _project_dir(ctx: RunContext | None, session: Any) -> Path:
    for name in ("project_dir", "$project_dir"):
        if ctx is not None:
            try:
                value = ctx.get_var(name)
            except Exception:  # pragma: no cover - duck-typed ctx
                value = None
            if value:
                return Path(str(value))
    for attr in ("project_dir", "_project_dir"):
        value = getattr(session, attr, None)
        if value:
            return Path(str(value))
    return Path.cwd()


def _resolve_path(raw: str | Path, ctx: RunContext | None, session: Any) -> Path:
    path = Path(str(raw))
    if path.is_absolute():
        return path
    return _project_dir(ctx, session) / path


def _float_list(value: Any, default: Sequence[float]) -> tuple[float, ...]:
    if isinstance(value, str):
        items = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return tuple(default)
    numbers = [_as_float(item, None) for item in items]
    return tuple(float(item) for item in numbers if item is not None) or tuple(default)


def _is_fx3_streaming(session: Any) -> bool:
    """Return True only when an FX3 live capture stream is actively running."""
    if session is None:
        return False
    fx3 = getattr(session, "_fx3", None)
    if fx3 is None:
        return False
    is_st = getattr(fx3, "is_streaming", None)
    if callable(is_st):
        return bool(is_st())
    if isinstance(is_st, bool):
        return is_st
    thread = getattr(fx3, "_thread", None)
    if thread is not None:
        return bool(
            thread.is_alive()
            and not getattr(fx3, "_stopped", False)
            and not getattr(fx3, "_released", False)
        )
    return False


def _authoritative_geometry(session: Any, data: Mapping[str, Any]) -> tuple[int, int] | None:
    """Resolve array geometry in strict authority order: device -> station -> session -> recipe."""
    physical: tuple[int, int] | None = None
    if session is not None:
        fx3 = getattr(session, "_fx3", None)
        fx3_info = _as_dict(getattr(fx3, "_info", None))
        for candidate in (
            (_as_int(fx3_info.get("width"), 0), _as_int(fx3_info.get("height"), 0)),
            (_as_int(getattr(fx3, "width", 0), 0), _as_int(getattr(fx3, "height", 0), 0)),
            (
                _as_int(_as_dict(_as_dict(getattr(session, "station", None)).get("capture")).get("width"), 0),
                _as_int(_as_dict(_as_dict(getattr(session, "station", None)).get("capture")).get("height"), 0),
            ),
            (
                _as_int(_as_dict(_as_dict(getattr(session, "station", None)).get("image")).get("width"), 0),
                _as_int(_as_dict(_as_dict(getattr(session, "station", None)).get("image")).get("height"), 0),
            ),
            (
                _as_int(_as_dict(getattr(session, "_detector_state", None)).get("width"), 0),
                _as_int(_as_dict(getattr(session, "_detector_state", None)).get("height"), 0),
            ),
        ):
            if candidate[0] > 0 and candidate[1] > 0:
                physical = candidate
                break

    rec_cap = _as_dict(data.get("capture"))
    rec_w = _as_int(rec_cap.get("width"), 0)
    rec_h = _as_int(rec_cap.get("height"), 0)
    recipe_geom = (rec_w, rec_h) if (rec_w > 0 and rec_h > 0) else None
    if physical is not None:
        if recipe_geom is not None and recipe_geom != physical:
            raise DriftConfigError(
                f"配方/清单声明的采集尺寸 {recipe_geom} 与当前工位物理尺寸 {physical} 冲突"
            )
        return physical
    return recipe_geom


def _authoritative_polarity(session: Any, data: Mapping[str, Any]) -> str:
    """Resolve pixel polarity in strict authority order: station/session -> recipe expectation."""
    physical_pol = ""
    if session is not None:
        station = _as_dict(getattr(session, "station", None))
        station_inv = None
        for sec_name in ("image", "detector"):
            sec = _as_dict(station.get(sec_name))
            if "pixels_inverted" in sec:
                station_inv = bool(sec["pixels_inverted"])
                break
        if station_inv is not None:
            physical_pol = "inverted" if station_inv else "normal"
        elif hasattr(session, "pixels_inverted"):
            physical_pol = "inverted" if bool(getattr(session, "pixels_inverted")) else "normal"
        elif getattr(session, "_pixels_inverted", None) is not None:
            physical_pol = "inverted" if bool(getattr(session, "_pixels_inverted")) else "normal"

    req_pol = _as_text(data.get("expected_polarity")).strip().lower()
    if physical_pol:
        if req_pol and req_pol != physical_pol:
            raise DriftConfigError(
                f"配方/清单声明的 expected_polarity={req_pol!r} 与当前工位物理极性 {physical_pol!r} 冲突"
            )
        return physical_pol
    return req_pol


def _plan_mapping(
    params: Mapping[str, Any],
    ctx: RunContext | None,
    session: Any = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    plan_json = _as_text(params.get("plan_json"))
    if plan_json:
        try:
            parsed = json.loads(_strip_jsonc(plan_json))
        except json.JSONDecodeError as exc:
            raise DriftConfigError(f"plan_json 不是合法 JSON/JSONC: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise DriftConfigError("plan_json 根节点必须是对象")
        data.update(parsed)
    elif _as_text(params.get("recipe_path")):
        data.update(load_recipe_json(_resolve_path(params["recipe_path"], ctx, session)))
    if ctx is not None:
        for name in ("drift_plan", "recipe", "drift_recipe"):
            try:
                value = ctx.get_var(name)
            except Exception:  # pragma: no cover
                value = None
            if isinstance(value, Mapping):
                data.update(dict(value))
    work_points = params.get("work_points_json") or params.get("work_points")
    if work_points is None:
        work_points = data.get("work_points", data.get("points"))
    if isinstance(work_points, str) and work_points.strip():
        work_points = json.loads(_strip_jsonc(work_points))

    handoff_path = _as_text(params.get("handoff_manifest_path") or data.get("handoff_manifest_path"))
    handoff_source: Any = None
    handoff_is_root = False
    if handoff_path:
        handoff_source = _resolve_path(handoff_path, ctx, session)
    elif is_handoff_manifest_mapping(data):
        handoff_source = dict(data)
        handoff_is_root = True
    elif is_handoff_manifest_mapping(work_points):
        handoff_source = work_points

    if handoff_source is not None:
        high_val = _as_float(params.get("high_c"), None)
        if high_val is None:
            high_val = _as_float(data.get("high_c"), 35.0) or 35.0
        low_val = _as_float(params.get("low_c"), None)
        if low_val is None:
            low_val = _as_float(data.get("low_c"), 20.0) or 20.0
        hold_val = _as_float(params.get("hold_c"), None)
        if hold_val is None:
            default_hold = 27.5 if handoff_is_root else 20.0
            hold_val = _as_float(data.get("hold_c"), default_hold) or default_hold
        target_mode = str(getattr(session, "mode", "simulation") or "simulation")
        expected_pol = _authoritative_polarity(session, data)
        station_doc = _as_dict(getattr(session, "station", None))
        expected_dev = _as_text(
            station_doc.get("dut_id")
            or station_doc.get("device_id")
            or data.get("expected_device_id")
        )
        expected_geom = _authoritative_geometry(session, data)
        try:
            verified = validate_handoff_for_import(
                handoff_source,
                runner_busy=False,
                expected_device_id=expected_dev,
                expected_geometry=expected_geom,
                expected_polarity=expected_pol,
                expected_calibration_version=_as_text(
                    station_doc.get("calibration_version") or data.get("expected_calibration_version")
                ),
                target_mode=target_mode,
                strict_identity=_as_bool(data.get("strict_handoff_identity"), False),
                high_c=float(high_val),
                low_c=float(low_val),
                hold_c=float(hold_val),
            )
        except WorkpointHandoffError as exc:
            raise DriftConfigError(f"工作点交接清单校验失败: {exc}") from exc
        work_points = verified["drift_work_points"]
        data["hold_c"] = float(hold_val)
        data["handoff_device_id"] = verified["device_id"]
        if verified["warnings"]:
            notes = list(data.get("notes") or [])
            for item in verified["warnings"]:
                if item not in notes:
                    notes.append(item)
            data["notes"] = notes

    if work_points is not None:
        data["work_points"] = work_points
    return data


def _mid_temperature(plan: DriftPlan) -> float:
    temperatures = sorted({float(point.temperature_c) for point in plan.work_points})
    if len(temperatures) >= 3:
        return temperatures[len(temperatures) // 2]
    return float(plan.low_c)


def _overlay_plan_params(
    plan: DriftPlan, params: Mapping[str, Any], *, rebuild_points: bool = True
) -> DriftPlan:
    from dataclasses import replace

    overrides: dict[str, Any] = {}
    float_fields = (
        "high_c", "low_c", "hold_c", "duration_s", "slot_s", "preheat_s", "bn_hold_s",
        "drift_limit_dn_per_min", "flicker_limit", "bn_rel_tolerance",
        "bn_abs_tolerance_dn", "bn_spatial_tolerance_dn", "power_min_voltage_v", "power_min_current_a",
        "temp_stability_c", "min_valid_ratio", "max_saturated_ratio",
        "saturation_guard_ratio",
    )
    int_fields = (
        "calib_frames", "discard", "sample_frames",
        "temp_stability_points", "min_samples_for_verdict",
        "max_consecutive_failures", "max_batch_retries", "max_temp_retries",
    )
    for key in float_fields:
        raw = params.get(key)
        if raw is None or raw == "":
            continue
        value = _as_float(raw, None)
        if value is not None:
            overrides[key] = float(value)
    for key in int_fields:
        raw = params.get(key)
        if raw is None or raw == "":
            continue
        value = _as_float(raw, None)
        if value is not None:
            overrides[key] = int(value)
    if "frames" in params and params.get("frames") not in (None, ""):
        frames_value = _as_float(params.get("frames"), None)
        if frames_value is not None:
            overrides["sample_frames"] = int(frames_value)
    for key in ("clock_source", "recipe_id", "recipe_version", "virtual_epoch"):
        raw = params.get(key)
        if raw is not None and str(raw).strip():
            overrides[key] = str(raw).strip()
    for key in (
        "block_on_temp_unstable", "fail_fast", "persist_calibration_maps",
        "publish_images", "power_allow_cache_source", "save_raw_batches",
    ):
        if key in params:
            overrides[key] = _as_bool(params[key], bool(getattr(plan, key)))
    if rebuild_points and ("gpol_values" in params or "tint_values" in params):
        gpols = _float_list(
            params.get("gpol_values"),
            tuple(sorted({point.gpol_v for point in plan.work_points})),
        )
        tints = _float_list(
            params.get("tint_values"),
            tuple(sorted({point.integration_us for point in plan.work_points})),
        )
        rebuilt = DriftPlan.create(
            high_c=overrides.get("high_c", plan.high_c),
            mid_c=_mid_temperature(plan),
            low_c=overrides.get("low_c", plan.low_c),
            hold_c=overrides.get("hold_c", plan.hold_c),
            duration_s=overrides.get("duration_s", plan.duration_s),
            slot_s=overrides.get("slot_s", plan.slot_s),
            gpol_values=gpols,
            tint_values=tuple(int(value) for value in tints),
            frames=overrides.get("frames", plan.sample_frames),
            calib_frames=overrides.get("calib_frames", plan.calib_frames),
            discard=overrides.get("discard", plan.discard),
        )
        overrides["work_points"] = rebuilt.work_points
    power = dict(plan.power)
    if "power_resource_id" in params:
        power["resource_id"] = _as_text(params.get("power_resource_id"))
    if "power_channel" in params:
        power["channel"] = _as_int(params.get("power_channel"), 1)
    if power:
        overrides["power"] = power
    return replace(plan, **overrides)


def _plan_from_params(
    params: Mapping[str, Any],
    ctx: RunContext | None = None,
    session: Any = None,
) -> DriftPlan:
    data = _plan_mapping(params, ctx, session)
    has_points = bool(data and ("work_points" in data or "points" in data))
    if has_points:
        plan = DriftPlan.from_dict(data)
    else:
        merged = dict(data)
        merged.update({key: value for key, value in params.items() if value not in (None, "")})
        gpols = _float_list(merged.get("gpol_values"), (0.0,))
        tints = _float_list(merged.get("tint_values"), (0.0,))
        plan = DriftPlan.create(
            high_c=_as_float(merged.get("high_c"), 35.0) or 35.0,
            low_c=_as_float(merged.get("low_c"), 20.0) or 20.0,
            hold_c=_as_float(merged.get("hold_c"), _as_float(merged.get("low_c"), 20.0)),
            duration_s=_as_float(merged.get("duration_s"), 18000.0) or 18000.0,
            slot_s=_as_float(merged.get("slot_s"), 300.0) or 300.0,
            gpol_values=gpols,
            tint_values=tuple(int(value) for value in tints),
            frames=_as_int(merged.get("frames"), 100),
            calib_frames=_as_int(merged.get("calib_frames"), 100),
            discard=_as_int(merged.get("discard"), 12),
            clock_source=_as_text(merged.get("clock_source"), "auto"),
        )
    return _overlay_plan_params(plan, params, rebuild_points=not has_points).normalized()


def _output_base(
    params: Mapping[str, Any], plan: DriftPlan, ctx: RunContext | None, session: Any
) -> Path:
    raw = _as_text(params.get("output_dir")) or _as_text(plan.output_dir)
    if raw:
        return _resolve_path(raw, ctx, session)
    return _project_dir(ctx, session) / "output"


# --------------------------------------------------------------------------- station hooks


def _strict(session: Any) -> bool:
    if session is None:
        return False
    return bool(getattr(session, "strict_hardware", False)) or str(getattr(session, "mode", "")) == "hardware"


def _runtime_identity(session: Any, ctx: RunContext | None = None) -> dict[str, Any]:
    """Concrete station/DUT identity persisted with every calibration record."""
    identity: dict[str, Any] = {}
    if session is not None:
        mode = _as_text(getattr(session, "mode", ""))
        if mode:
            identity["mode"] = mode
        polarity = getattr(session, "_pixels_inverted", None)
        if polarity is None:
            polarity = getattr(session, "pixels_inverted", None)
        if polarity is not None:
            identity["polarity"] = "inverted" if bool(polarity) else "normal"
        station = _as_dict(getattr(session, "station", None))
        for key in ("dut_id", "dut", "dut_profile", "profile_id", "profile", "station_id", "serial"):
            value = station.get(key)
            if isinstance(value, (Mapping, list, tuple)) or isinstance(value, bool):
                continue  # mutable profile dicts are not an identity
            text = _as_text(value)
            if text:
                identity[key] = text
    if ctx is not None:
        for key in ("dut_id", "dut_profile", "profile_id", "detector_serial"):
            try:
                text = _as_text(ctx.get_var(key))
            except Exception:  # pragma: no cover
                text = ""
            if text:
                identity[key] = text
    return identity


def _session_hooks(session: Any) -> DriftHooks:
    """Duck-typed station adapter; read-only power, never switches anything on."""

    def confirm_power(point: DriftWorkPoint, plan: DriftPlan, ctx: Any) -> PowerEvidence | None:
        if session is None:
            return None
        params = dict(plan.power or {})
        params.setdefault("channel", 1)
        status_fn = getattr(session, "power_status", None)
        read_fn = getattr(session, "power_read", None)
        try:
            if callable(status_fn):
                outputs = status_fn(params)
            elif callable(read_fn):
                outputs = read_fn(ctx, params)
            else:
                if _strict(session):
                    raise CriticalFaultError("真实硬件缺少只读供电确认能力 power_status()")
                return None
        except CriticalFaultError:
            raise
        except Exception as exc:
            return PowerEvidence(False, "error", detail=f"只读供电确认失败: {exc}")
        if not isinstance(outputs, Mapping):
            return PowerEvidence(False, "invalid", detail="power_status 返回非对象")
        enabled = bool(outputs.get("output_enabled", outputs.get("enabled", False)))
        source = str(outputs.get("source") or "session")
        confirmed = enabled
        detail = "" if enabled else "供电通道未开启"
        if confirmed and source == "cache" and _strict(session) and plan.power_allow_cache_source is not True:
            confirmed = False
            detail = "真实硬件只读供电来源为 cache，拒绝以缓存冒充实测回读"
        return PowerEvidence(
            confirmed=confirmed,
            source=source,
            enabled=enabled,
            voltage_v=_as_float(outputs.get("voltage_v"), None),
            current_a=_as_float(outputs.get("current_a"), None),
            channel=_as_int(outputs.get("channel"), _as_int(params.get("channel"), 1)),
            detail=detail,
        )

    def set_temperature(target: float, plan: DriftPlan, ctx: Any) -> TemperatureEvidence | None:
        if session is None:
            return None
        wait_fn = getattr(session, "blackbody_wait_stable", None)
        if not callable(wait_fn):
            if _strict(session):
                raise CriticalFaultError("真实硬件缺少黑体控温能力 blackbody_wait_stable()")
            return None
        params = dict(plan.blackbody or {})
        params.update(
            {
                "target_c": float(target),
                "tolerance_c": float(plan.temp_setpoint_tolerance_c),
                "stable_window_ms": int(plan.temp_stable_window_ms),
                "timeout_ms": int(plan.temp_stable_timeout_ms),
            }
        )
        outputs = wait_fn(ctx, params)
        if not isinstance(outputs, Mapping):
            raise DriftError("blackbody_wait_stable 返回非对象")
        actual = _as_float(outputs.get("actual_c"), None)
        if actual is None:
            if _strict(session):
                raise CriticalFaultError("控温回读缺失/非法，拒绝冒充目标温度")
            actual = float(target)
        stable = _as_bool(outputs.get("stable"), False)
        return TemperatureEvidence(
            target_c=float(target),
            actual_c=float(actual),
            stable=bool(stable),
            source=str(outputs.get("source") or "session_settle"),
            tolerance_c=float(plan.temp_setpoint_tolerance_c),
            detail="" if stable else "控温未达稳",
        )

    def read_temperature(target: float, plan: DriftPlan, ctx: Any) -> TemperatureEvidence | None:
        if session is None:
            return None
        status_fn = getattr(session, "blackbody_status", None)
        outputs: Mapping[str, Any] | None = None
        source = "session_readback"
        if callable(status_fn):
            outputs = status_fn(dict(plan.blackbody or {}))
        else:
            tracked = getattr(session, "_ws_blackbody", None)
            if not isinstance(tracked, Mapping):
                tracked = getattr(session, "_blackbody", None)
            if isinstance(tracked, Mapping) and tracked.get("actual_c") is not None:
                outputs = dict(tracked)
                source = "session_cache"
            elif _strict(session):
                raise CriticalFaultError("真实硬件缺少黑体只读回读能力")
            else:
                return None
        actual = _as_float((outputs or {}).get("actual_c"), None)
        if actual is None:
            if _strict(session):
                raise CriticalFaultError("黑体温度回读缺失/非法，拒绝冒充目标温度")
            actual = float(target)
        return TemperatureEvidence(
            target_c=float(target),
            actual_c=float(actual),
            stable=abs(float(actual) - float(target)) <= float(plan.temp_setpoint_tolerance_c),
            source=source,
            tolerance_c=float(plan.temp_setpoint_tolerance_c),
            detail="控温回读缓存（SDK 无独立读温接口时）" if source == "session_cache" else "",
        )

    def acquire(
        point: DriftWorkPoint, plan: DriftPlan, slot: int, ctx: Any
    ) -> BatchEvidence | None:
        if session is None:
            return None
        acquire_fn = getattr(session, "capture_acquire_batch", None)
        if not callable(acquire_fn):
            if _strict(session):
                raise CriticalFaultError("真实硬件缺少采集能力 capture_acquire_batch()")
            return None
        # Real detector interlocks: set GPOL / integration time before touching the
        # camera.  A failed/NAK write raises here, so capture is never called and no
        # downstream row can look like a successful measurement.
        gpol_fn = getattr(session, "detector_set_gpol", None)
        if callable(gpol_fn):
            gpol_out = gpol_fn(ctx, {"voltage_v": float(point.gpol_v), "gpol_v": float(point.gpol_v)})
            if isinstance(gpol_out, Mapping) and gpol_out.get("ack_ok") is False:
                raise CriticalFaultError(f"工作点 {point.point_id} 的 GPOL 设置未 ACK")
        elif _strict(session):
            raise CriticalFaultError("真实硬件缺少探测器 GPOL 设置能力 detector_set_gpol()")
        if point.readout_mode:
            cfg_fn = getattr(session, "detector_set_config_field", None)
            itr_bit = "1" if point.readout_mode == "ITR" else "0"
            if callable(cfg_fn):
                cfg_out = cfg_fn(
                    ctx,
                    {
                        "field_id": "ITR",
                        "value": itr_bit,
                        "readout_mode": point.readout_mode,
                    },
                )
                if isinstance(cfg_out, Mapping) and cfg_out.get("ack_ok") is False:
                    raise CriticalFaultError(
                        f"工作点 {point.point_id} 的读出模式 ({point.readout_mode}) 设置未 ACK"
                    )
            elif _strict(session):
                raise CriticalFaultError(
                    "真实硬件缺少读出模式设置能力 detector_set_config_field()"
                )
        resolved_hz = (
            int(point.frame_hz)
            if int(point.frame_hz) > 0
            else _as_int(_as_dict(plan.capture).get("frame_hz"), 25)
        )
        if int(point.integration_us) > 0:
            if resolved_hz > 0 and int(point.integration_us) > (1_000_000 // resolved_hz):
                raise DriftConfigError(
                    f"工作点 {point.point_id} 积分时间 {point.integration_us} us 超过 "
                    f"{resolved_hz} Hz 的帧周期 {1_000_000 // resolved_hz} us"
                )
            tint_fn = getattr(session, "detector_set_integration_time", None)
            if callable(tint_fn):
                tint_out = tint_fn(
                    ctx,
                    {
                        "integration_us": int(point.integration_us),
                        "frame_hz": resolved_hz,
                    },
                )
                if isinstance(tint_out, Mapping) and tint_out.get("ack_ok") is False:
                    raise CriticalFaultError(f"工作点 {point.point_id} 的积分时间设置未 ACK")
            elif _strict(session):
                raise CriticalFaultError(
                    "真实硬件缺少积分时间设置能力 detector_set_integration_time()"
                )
        params = dict(plan.capture or {})
        params.update(
            {
                "frames": int(point.resolved_frames(plan)),
                "discard": int(point.resolved_discard(plan)),
                "frame_hz": resolved_hz,
                "tag": f"drift_{'calib' if slot < 0 else 'slot'}_{slot}",
            }
        )
        if point.readout_mode:
            params["readout_mode"] = point.readout_mode
        if int(point.height) > 0:
            params["height"] = int(point.height)
        if int(point.width) > 0:
            params["width"] = int(point.width)
        if not _strict(session):
            # Offline station simulation: emulate the 35/20 °C scene level so a two-point
            # K/B is measurable.  Real hardware ignores these simulation hints entirely.
            scene = float(point.mean_dn)
            if slot == -1:
                scene += 800.0
            elif slot in (-2, -3, -4):
                scene -= 800.0
            params["mean_dn"] = scene
            params["noise_sigma_dn"] = float(point.noise_sigma_dn)
            base_seed = (
                int(point.seed)
                if point.seed is not None
                else int(hashlib.sha256(point.point_id.encode("utf-8")).hexdigest()[:8], 16)
            )
            params["seed"] = (base_seed ^ (int(slot) & 0xFFFF) ^ 0x5EED) & 0xFFFFFFFF
        outputs = acquire_fn(ctx, params)
        if not isinstance(outputs, Mapping):
            raise DriftError("capture_acquire_batch 返回非对象")
        reference = _as_text(outputs.get("batch_ref"))
        batches = getattr(session, "_batches", None)
        frames: Any = None
        if reference and isinstance(batches, Mapping):
            frames = batches.get(reference)
        if frames is None and reference:
            getter = getattr(session, "get_batch", None) or getattr(session, "batch_frames", None)
            if callable(getter):
                frames = getter(reference)
        if frames is None:
            raise DriftBatchMismatch(
                f"采集返回的批次 {reference or '(空)'} 未在会话缓存中，拒绝使用（疑似错批）"
            )
        declared_shape = outputs.get("shape")
        shape = tuple(int(value) for value in declared_shape) if isinstance(declared_shape, (list, tuple)) else ()
        frame_count = int(np.shape(frames)[0]) if np is not None else _as_int(outputs.get("frames"), 0)
        return BatchEvidence(
            frames=frames,
            batch_ref=reference,
            source=str(outputs.get("source") or "session_capture"),
            frames_count=_as_int(outputs.get("frames"), frame_count),
            shape=shape,
            pixel_inverted=(
                bool(outputs["pixel_inverted"]) if outputs.get("pixel_inverted") is not None else None
            ),
            mean_dn_hint=_as_float(outputs.get("mean_dn"), None),
            meta=dict(outputs),
        )

    return DriftHooks(
        confirm_power=confirm_power,
        set_temperature=set_temperature,
        read_temperature=read_temperature,
        acquire=acquire,
        source="session" if session is not None else "simulation",
    )


# --------------------------------------------------------------------------- service resolution


_RUNNING_STATES = {
    "calibrating",
    "holding",
    "running",
    "paused",
    "stopping",
    "verifying",
}


def _service(
    session: Any, params: Mapping[str, Any], ctx: RunContext | None, *, new_run: bool = False
) -> DriftService:
    plan = _plan_from_params(params, ctx, session)
    runtime_identity = _runtime_identity(session, ctx)
    if runtime_identity:
        from dataclasses import replace as _replace

        merged_identity = dict(plan.identity)
        merged_identity.update(runtime_identity)
        plan = _replace(plan, identity=merged_identity)
    base = _output_base(params, plan, ctx, session)
    existing = getattr(session, "_drift_service", None) if session is not None else None
    if existing is not None:
        same_base = Path(existing.base_output_dir) == Path(base)
        if same_base and existing.plan.identity != plan.identity:
            has_data = bool(
                existing._calibration_ids
                or existing.calibration_index.records
                or (existing._journal is not None and existing._journal.rows)
                or any(existing._stage_stats.values())
            )
            if has_data:
                raise DriftConfigError(
                    "DUT/极性与标定身份不一致，拒绝复用旧 K/Bₙ；请重新标定 "
                    f"({existing.plan.identity} -> {plan.identity})"
                )
            existing.plan = plan
            existing._calibration_index.plan = plan
            if existing._journal is not None:
                existing._journal.plan = plan
                existing._journal.data["plan"] = plan.to_dict(include_runtime=True)
                existing._journal.data["plan_fingerprint"] = plan.fingerprint()
            existing._ctx = ctx
            return existing
        same = existing.plan.fingerprint() == plan.fingerprint() and same_base
        if same and not (new_run and existing.state in {"finished", "failed", "stopped"}):
            existing._ctx = ctx
            return existing
        if existing.state in _RUNNING_STATES or _is_fx3_streaming(session):
            raise DriftConfigError(
                "运行、暂停、标定进行中或设备实时取流占用期间禁止导入或更换工作点计划；请先停止并收尾 "
                f"(plan {plan.fingerprint()} vs {existing.plan.fingerprint()}, "
                f"base {base} vs {existing.base_output_dir})"
            )
    elif _is_fx3_streaming(session):
        raise DriftConfigError(
            "运行、暂停、清理或设备实时取流占用期间禁止导入工作点计划；请先停止实时取流"
        )
    service = DriftService(
        plan,
        session=session,
        output_dir=base,
        hooks=_session_hooks(session),
        ctx=ctx,
    )
    if session is not None:
        setattr(session, "_drift_service", service)
    return service


def _attach_latest_journal(
    base: Path, plan: DriftPlan, session: Any, ctx: RunContext | None
) -> DriftService | None:
    """Reuse the newest completed run under ``base`` for read-only export/analysis.

    Page-4 export buttons may run in a fresh session (or after ``drift.plan`` created a
    new empty run dir).  They must export the real previous result, not an empty table,
    and must never overwrite the historical run directory.
    """
    candidates: list[Path] = []
    direct = base / JOURNAL_NAME
    if direct.exists():
        candidates.append(direct)
    try:
        candidates.extend(base.glob(f"run_*/{JOURNAL_NAME}"))
    except OSError:
        pass
    fingerprint = plan.fingerprint()
    for path in sorted(candidates, key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        if str(payload.get("plan_fingerprint") or "") != fingerprint:
            continue
        rows = payload.get("rows") or []
        if not any(isinstance(row, Mapping) and row.get("status") == "committed" for row in rows):
            continue
        try:
            service = DriftService.resume_from(
                path, session=session, hooks=_session_hooks(session), ctx=ctx
            )
        except DriftError:
            continue
        if session is not None:
            setattr(session, "_drift_service", service)
        return service
    return None


def _plan_outputs(plan: DriftPlan, service: DriftService) -> dict[str, Any]:
    budget = plan.budget_summary()
    return {
        "plan_fingerprint": plan.fingerprint(),
        "plan_id": f"{plan.recipe_id}@{plan.recipe_version}",
        "work_points": [
            service._ui_work_point_row(point, idx)
            for idx, point in enumerate(plan.work_points)
        ],
        "hold_points": [point.point_id for point in plan.hold_points],
        "slot_count": plan.slot_count,
        "clock_source": service.clock_source,
        "budget_s": float(plan.duration_s),
        "output_dir": str(service.output_dir),
        "summary": budget,
    }


def _publish_plan(ctx: RunContext, plan: DriftPlan, service: DriftService) -> None:
    try:
        preflight_ok = bool(service._preflight.get("preflight_ok", False))
        preflight_issues = list(_as_sequence(service._preflight.get("issues")))
        preflight_warnings = list(
            _as_sequence(service._preflight.get("warnings"))
            or [str(n) for n in plan.notes if str(n).strip()]
        )
        preflight_log = list(
            _as_sequence(service._preflight.get("log"))
            or [f"[提示] {w}" for w in preflight_warnings]
        )
        ctx.update_vars(
            {
                "drift_state": service.ui_state(ctx),
                "drift_message": service._message or "长测计划已就绪（尚未启动）",
                "drift_work_points": [
                    service._ui_work_point_row(point, index)
                    for index, point in enumerate(plan.work_points)
                ],
                "drift_budget_summary": plan.budget_summary(),
                "drift_saturation_guard_ratio": float(plan.saturation_guard_ratio),
                "drift_preflight_ok": preflight_ok,
                "drift_preflight_issues": preflight_issues,
                "drift_preflight_warnings": preflight_warnings,
                "drift_preflight_log": preflight_log,
                "drift_point_total": len(plan.work_points),
                "drift_missed_slots": 0,
                "drift_committed_count": 0,
                "drift_output_dir": str(service.output_dir),
                "drift_clock_source": service.clock_source,
                "drift_plan_id": f"{plan.recipe_id}@{plan.recipe_version}",
                "drift_plan_fingerprint": plan.fingerprint(),
                "drift_slot_count": plan.slot_count,
                "drift_hold_points": [point.point_id for point in plan.hold_points],
                "drift_recipe_id": plan.recipe_id,
                "drift_recipe_version": plan.recipe_version,
                "drift_plan_ready": True,
                "recipe_polarity_locked": False,
            }
        )
    except Exception:  # pragma: no cover - publishing must not break plan preview
        pass


# --------------------------------------------------------------------------- handlers


def build_drift_handlers(session: Any = None) -> dict[str, NodeHandler]:
    """Build the ``drift.*`` handler table for one station session (zero Qt)."""

    def plan_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx, new_run=True)
        _publish_plan(ctx, service.plan, service)
        return _plan_outputs(service.plan, service)

    def preflight_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx)
        report = service.preflight(ctx)
        if not report.get("preflight_ok"):
            service._fail_critical(
                "预检未通过: " + "；".join(str(item) for item in report.get("issues") or []),
                ctx,
            )
        return {
            "preflight_ok": bool(report.get("preflight_ok")),
            "issues": list(report.get("issues") or []),
            "warnings": list(report.get("warnings") or []),
            "log": list(report.get("log") or []),
            "power_ok": bool(report.get("power_ok")),
            "power_source": str((report.get("power") or {}).get("source") or ""),
            "temp_ok": bool(report.get("temp_ok")),
            "temp_source": str((report.get("temp") or {}).get("source") or ""),
            "actual_c": _as_float((report.get("temp") or {}).get("actual_c"), None),
            "clock_source": str(report.get("clock_source") or service.clock_source),
            "work_points": [
                service._ui_work_point_row(point, idx)
                for idx, point in enumerate(service.plan.work_points)
            ],
            "budget": dict(report.get("budget") or {}),
        }

    def calibrate_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx)
        stage = _as_text(params.get("stage"), "all")
        result = service.calibrate(
            ctx,
            soak=_as_bool(params.get("soak"), True),
            require_bn_pass=_as_bool(params.get("require_bn_pass"), True),
            stage=stage,
        )
        calibration_rows = list(service.journal.calibration_rows) if service._journal is not None else []
        ctx.update_vars(
            {
                "drift_stage": str(result.get("stage") or stage),
                "drift_stage_complete": bool(result.get("stage_complete")),
                "drift_calibration_ok": bool(result.get("calibration_ok")),
                "drift_calibration_ids": list(result.get("calibration_ids") or []),
                "drift_verify_failures": list(result.get("failures") or []),
                "drift_verify_rows": calibration_rows,
                "drift_bn_rows": [row for row in calibration_rows if str(row.get("group")) == "bn"],
            }
        )
        return {
            "calibration_ok": bool(result.get("calibration_ok")),
            "stage": str(result.get("stage") or "all"),
            "stage_complete": bool(result.get("stage_complete")),
            "calibration_ids": list(result.get("calibration_ids") or []),
            "point_count": int(result.get("point_count") or 0),
            "group_count": int(result.get("group_count") or 0),
            "failures": list(result.get("failures") or []),
            "rows": list(result.get("rows") or []),
            "verify": dict(result.get("verify") or {}),
            "clock_source": str(result.get("clock_source") or service.clock_source),
        }

    def verify_bn_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx)
        try:
            result = service.verify_bn(ctx, point_id=_as_text(params.get("point_id")))
        except DriftCalibrationError as exc:
            service._fail_critical(str(exc), ctx)
            raise
        calibration_rows = list(service.journal.calibration_rows) if service._journal is not None else []
        ctx.update_vars(
            {
                "drift_verify_rows": calibration_rows,
                "drift_bn_rows": [row for row in calibration_rows if str(row.get("group")) == "bn"],
                "drift_verify_failures": list(result.get("failures") or []),
            }
        )
        return {
            "passed": bool(result.get("passed")),
            "failures": list(result.get("failures") or []),
            "rows": list(result.get("rows") or []),
            "bn_dn": _as_float(result.get("bn_dn"), None),
            "clock_source": str(result.get("clock_source") or service.clock_source),
        }

    def begin_hold_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx)
        result = service.begin_hold(ctx, soak=_as_bool(params.get("soak"), True))
        return {
            "hold_started": bool(result.get("hold_started")),
            "hold_started_at": str(result.get("hold_started_at") or ""),
            "slot_count": int(result.get("slot_count") or 0),
            "next_slot": int(result.get("next_slot") or 0),
            "missed_slots": int(result.get("missed_slots") or 0),
            "reconciled_points": int(result.get("reconciled_points") or 0),
            "temp_c": _as_float((result.get("temp") or {}).get("actual_c"), service.plan.hold_c),
            "power_ok": bool((result.get("power") or {}).get("confirmed")),
            "clock_source": str(result.get("clock_source") or service.clock_source),
        }

    def sample_slot_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx)
        # Safe boundary: pause is honoured before any device operation, cancel wins.
        if not ctx.wait_while_paused():
            raise DriftStopped("长测已取消")
        try:
            result = service.sample_slot(
                ctx,
                slot_index=_as_int(params.get("slot_index"), -1),
                wait=_as_bool(params.get("wait"), True),
            )
        except DriftStopped:
            # Keep the operator's already-committed results and finalize the summary even
            # though the engine will mark this run CANCELLED.
            service.complete(ctx)
            raise
        return {
            "slot_index": int(result.get("slot_index") or 0),
            "status": str(result.get("status") or ""),
            "committed": int(result.get("committed") or 0),
            "failed_points": int(result.get("failed_points") or 0),
            "late_by_s": _as_float(result.get("late_by_s"), 0.0),
            "missed_slots": int(result.get("missed_slots") or 0),
            "reconciled_points": int(result.get("reconciled_points") or 0),
            "rows": list(result.get("rows") or []),
            "batch_refs": list(result.get("batch_refs") or []),
            "elapsed_s": _as_float(result.get("elapsed_s"), 0.0),
            "remaining_s": _as_float(result.get("remaining_s"), 0.0),
            "last_mean_image": result.get("last_mean_image"),
            "last_rms_image": result.get("last_rms_image"),
            "clock_source": str(result.get("clock_source") or service.clock_source),
        }

    def analyze_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx)
        if service._journal is None or not service.journal.rows:
            attached = _attach_latest_journal(
                Path(service.base_output_dir), service.plan, session, ctx
            )
            if attached is not None:
                service = attached
        result = service.analyze_batch(
            ctx,
            batch_ref=_as_text(params.get("batch_ref")),
            point_ids=_as_text(params.get("point_ids")),
            apply_nuc=_as_bool(params.get("apply_nuc"), True),
        )
        return {
            "batch_ref": str(result.get("batch_ref") or ""),
            "point_count": int(result.get("point_count") or 0),
            "rows": list(result.get("rows") or []),
            "mean_image": result.get("mean_image"),
            "rms_image": result.get("rms_image"),
            "mean_dn": _as_float(result.get("mean_dn"), None),
            "metrics_source": str(result.get("metrics_source") or ""),
            "saturation_dn": _as_float(result.get("saturation_dn"), None),
        }

    def run_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        service = _service(session, params, ctx, new_run=True)
        result = service.run(
            ctx,
            soak=_as_bool(params.get("soak"), True),
            force_calibration=_as_bool(params.get("force_calibration"), False),
            export=_as_bool(params.get("export"), True),
        )
        outputs = result.to_dict()
        if result.state == "stopped":
            raise DriftStopped(result.error or "长测已取消")
        if result.state == "failed":
            raise CriticalFaultError(result.error or "长测失败")
        return outputs

    def export_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        from datetime import datetime, timezone

        service = _service(session, params, ctx)
        if service.state in {"idle", "finished", "failed", "stopped"} and (
            service._journal is None or not service.journal.rows
        ):
            attached = _attach_latest_journal(
                Path(service.base_output_dir), service.plan, session, ctx
            )
            if attached is not None:
                service = attached
        if service._journal is None or not any(
            row.get("status") == "committed" for row in service._journal.rows
        ):
            raise DriftConfigError(
                "未找到可导出的长测结果（没有已提交采样行）；"
                "拒绝导出空表。可先用 resume_from(latest journal) 恢复或重新长测。"
            )
        finished = service._journal is not None and (
            service._journal.next_slot >= int(service.plan.slot_count)
            or bool(ctx.is_stopped())
        )
        if finished:
            service.complete(ctx)
        export_format = _as_text(params.get("format"), "html").lower()
        target = _as_text(params.get("path"))
        if export_format == "csv":
            path = service.export_csv(
                target or None,
                include_calibration=_as_bool(params.get("include_calibration"), True),
                detail=_as_bool(params.get("detail"), False),
            )
        elif export_format == "html":
            notes = None
            try:
                notes = ctx.get_var("drift_notes")
            except Exception:  # pragma: no cover
                notes = None
            path = service.export_html(target or None, notes=notes)
        else:
            raise DriftConfigError(f"未知导出格式: {export_format!r}（csv/html）")
        file_path = Path(path)
        try:
            size = file_path.stat().st_size
        except OSError:
            size = 0
        ctx.update_vars(
            {
                "drift_csv_path": path if export_format == "csv" else ctx.get_var("drift_csv_path", ""),
                "drift_html_path": path if export_format == "html" else ctx.get_var("drift_html_path", ""),
                f"drift_{export_format}_ok": bool(file_path.exists()),
                f"drift_{export_format}_rows": len(service.ui_rows()),
            }
        )
        return {
            "ok": file_path.exists(),
            "format": export_format,
            "path": path,
            "csv_path": path if export_format == "csv" else "",
            "html_path": path if export_format == "html" else "",
            "output_dir": str(service.output_dir),
            "bytes": int(size),
            "row_count": len(service.ui_rows()),
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    def nearstate_check_handler(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        from ir_test_runner import drift_metrics

        mode = _as_text(params.get("mode"), "standard").lower()
        if mode not in {"standard", "explore"}:
            raise DriftConfigError(f"未知近态模式: {mode!r}（standard/explore）")
        service_ref = _as_text(params.get("service_batch_ref"))
        batch_view_summary: dict[str, Any] | None = None
        frames: Any = None
        if service_ref:
            service = getattr(session, "_drift_service", None) if session is not None else None
            if service is None or not hasattr(service, "current_batch_view"):
                raise DriftConfigError("service_batch_ref 需要活动的 DriftService，且拒绝重采")
            point_id = _as_text(params.get("point_id"))
            view = service.current_batch_view(service_ref, point_id)
            frames = view.frames
            batch_view_summary = view.summary()
        else:
            frames_var = _as_text(params.get("frames_var"), "frames")
            frames = ctx.get_var(frames_var)
            if frames is None:
                raise DriftConfigError(f"drift.nearstate_check 缺少帧栈变量: {frames_var}")
        b_mode = _as_text(params.get("b_mode"), "indep_b").lower()
        ext_var = _as_text(params.get("external_b_var"))
        ext_b = ctx.get_var(ext_var) if ext_var else None
        if b_mode == "external_b" and ext_b is None:
            raise DriftConfigError("external_b 模式必须提供 external_b_var 且变量存在")
        blind_var = _as_text(params.get("blind_mask_var"))
        blind_mask = ctx.get_var(blind_var) if blind_var else None
        if blind_var and blind_mask is None:
            raise DriftConfigError(f"缺少盲元掩膜变量 {blind_var}")
        if service_ref and view.point_id:
            point = service.plan.point_by_id(view.point_id)
            valid = service._calibration_valid_mask(point)
            if valid is None:
                raise DriftConfigError("工作点缺少有效标定掩膜，拒绝按全有效计算")
            invalid = ~np.asarray(valid, dtype=bool)
            if blind_mask is not None:
                if np.shape(blind_mask) != invalid.shape:
                    raise DriftConfigError("盲元掩膜与标定尺寸不符")
                invalid |= np.asarray(blind_mask, dtype=bool)
            blind_mask = invalid
        stripe_var = _as_text(params.get("stripe_mask_var"))
        stripe_mask = ctx.get_var(stripe_var) if stripe_var else None

        vn_low_var = _as_text(params.get("vn_low_var"))
        vn_high_var = _as_text(params.get("vn_high_var"))
        vn_low = vn_high = None
        dead_mask = None
        if vn_low_var and vn_high_var:
            vn_low = ctx.get_var(vn_low_var)
            vn_high = ctx.get_var(vn_high_var)
            if vn_low is None or vn_high is None:
                raise DriftConfigError("双温盲元对比缺少 vn_low / vn_high 变量")
            dead_var = _as_text(params.get("dead_mask_var"))
            dead_mask = ctx.get_var(dead_var) if dead_var else None

        raw_thresholds = _as_text(params.get("dn_thresholds"), "50,70,100")
        thresholds = tuple(
            float(_as_float(item, None))
            for item in raw_thresholds.split(",")
            if _as_text(item)
            and _as_float(item, None) is not None
        ) or (50.0, 70.0, 100.0)
        allow_partial = mode == "explore"
        eval_frames_param = params.get("eval_frames", 100)
        try:
            report = drift_metrics.compute_nearstate_flicker_report(
                frames,
                b_mode=b_mode,
                b_frames=int(_as_int(params.get("b_frames"), 100)),
                eval_frames=(
                    int(_as_int(eval_frames_param, 100))
                    if b_mode == "indep_b" and eval_frames_param not in (None, "")
                    else None
                ),
                external_b=ext_b,
                blind_mask=blind_mask,
                dn_thresholds=thresholds,
                allow_partial_frames=allow_partial,
                vn_low=vn_low,
                vn_high=vn_high,
                dead_mask=dead_mask,
                threshold_factor=float(_as_float(params.get("threshold_factor"), 2.0) or 2.0),
                stripe_mask=stripe_mask,
                reference_meta={
                    "batch_ref": service_ref,
                    "point_id": _as_text(params.get("point_id")),
                    "units": {"raw_mean_dn": "DN", "k_corrected_reference_dn": "DN", "b_intercept_dn": "DN"},
                    "mode": mode,
                },
            )
        except DriftConfigError:
            raise
        except ValueError as exc:
            raise DriftConfigError(f"近态分析参数/帧数错误: {exc}") from exc
        double_summary = report.get("dual_temp_mask_summary")
        out = {
            "b_mode": report["b_mode"],
            "valid_pixels": report["valid_pixels"],
            "blind_pixels": report["blind_pixels"],
            "bill_a_temporal": report["bill_a_temporal"],
            "bill_b_fpn_drift": report["bill_b_fpn_drift"],
            "combined_dn_exceedance": report["combined_dn_exceedance"],
            "same_eval_comparison": report["same_eval_comparison"],
            "diagnostics": report["diagnostics"],
            "stripe_analysis": report["stripe_analysis"],
            "dual_temp_mask_summary": double_summary,
            "dual_temp_cross_check": report.get("dual_temp_cross_check"),
            "frame_contract": report["frame_contract"],
            "split_record": report["split_record"],
            "reference_meta": report.get("reference_meta", {}),
            "batch_view": batch_view_summary,
            "warnings": report.get("warnings", []),
        }
        ctx.update_vars(
            {
                "nearstate_report": out,
                "nearstate_bill_a": out["bill_a_temporal"],
                "nearstate_bill_b": out["bill_b_fpn_drift"],
                "nearstate_diagnostics": out["diagnostics"],
                "nearstate_split": out["split_record"],
                "nearstate_frame_contract": out["frame_contract"],
            }
        )
        return out

    return {
        "drift.plan": plan_handler,
        "drift.preflight": preflight_handler,
        "drift.calibrate": calibrate_handler,
        "drift.verify_bn": verify_bn_handler,
        "drift.begin_hold": begin_hold_handler,
        "drift.sample_slot": sample_slot_handler,
        "drift.analyze": analyze_handler,
        "drift.nearstate_check": nearstate_check_handler,
        "drift.run": run_handler,
        "drift.export_report": export_handler,
    }


__all__ = [
    "DRIFT_MODULES",
    "DRIFT_MODULE_IDS",
    "register_drift_modules",
    "build_drift_handlers",
]
