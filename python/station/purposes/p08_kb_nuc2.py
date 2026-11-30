"""p08 KB 校正 2：由 V1/V2 经 SDK C ABI 计算两点 NUC 增益 K/偏置 B，并对比 ORG/NUC 残余非均匀性。

计算路径（不再用 NumPy 手算公式）：
  IR_BuildTwoPointNucF64  -> K = (MeanV1-MeanV2)/(V1-V2)，B = MeanV1 - K*V1
  IR_ApplyAffineMapF64    -> NUC = K*V + B
零差像元（V1 == V2）由 SDK 内 ``safeDivide`` 定义为 K = 0、B = MeanV1；本 purpose 如实统计
``zero_delta_pixels`` 并记录策略，绝不篡改已发布的 IR_analysis.dll 口径。若 SDK 因零差像元
报错，则先做安全掩码后再受控兜底，且把兜底方式写进 summary。

工程 opt-in（ADR-03）：``IR_APP_RFPN_TN_PLUGIN`` 非空时，P08 只做离线复算：用同一份已校验
工作点归档里的 V1/V2/Vm/噪声，沿用 V1/V2 两点 NUC 的 K/B，对独立的 27.5 °C Vm 做校正，
再以 ``abs(K)*vm_noise`` 为噪声调用 ``plugin:ir_quality.rfpn_tn``。未启用时保留原有路径。
"""
try:
    from purposes import artifacts, common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import artifacts, common

import json
from pathlib import Path

import numpy as np

import analysis_api
import sdk_binding
from sdk_binding import statistics_mode

PURPOSE_ID = "p08"
TITLE = "KB 校正 2"

SDK_FORMULA = ("IR_BuildTwoPointNucF64: K=(MeanV1-MeanV2)/(V1-V2), B=MeanV1-K*V1; "
               "IR_ApplyAffineMapF64: NUC=K*V+B")
ZERO_DELTA_POLICY = "sdk_safe_divide_k0_b_mean1"
RFPN_TN_NPZ = "rfpn_tn_vm.npz"
LEGACY_CACHE_KEYS = ("v1_mean", "v2_mean")
ENGINEERING_CACHE_KEYS = ("v1_mean", "v2_mean", "vm_mean", "vm_noise")


def _rfpn_pct(image):
    image = np.asarray(image, dtype=np.float64)
    mean = float(np.mean(image))
    if not np.isfinite(mean) or mean == 0.0:
        return None
    return float(np.std(image) / abs(mean) * 100.0)


def _conditions(ctx, *, frame_hz=25):
    return (float(ctx.state.get("Gpol0", 1.0)), int(ctx.state.get("Tint0", 1000)))


def _cache_keys():
    return (ENGINEERING_CACHE_KEYS if common.rfpn_tn_plugin_path()
            else LEGACY_CACHE_KEYS)


def _p07_declared_condition(payload, key):
    """Read one P07 condition from the independent summary and cache.meta declarations.

    Both are optional independently (normal P07 field semantics), but if both declare the same
    condition they must agree.  The NPZ meta itself is deliberately not used as the expected value.
    """
    cache = payload.get("cache") or {}
    cache_meta = cache.get("meta") or {}
    declared = [value for value in (payload.get(key), cache_meta.get(key))
                if value is not None]
    if not declared:
        raise RuntimeError(f"P07 未声明采集条件 {key}")
    normalized = []
    for value in declared:
        if key == "gpol_v":
            number = common.finite_number(value)
            if number is None:
                raise RuntimeError(f"P07 {key} 必须为有限数值，实际 {value!r}")
            normalized.append(float(number))
        else:
            if type(value) is not int:
                raise RuntimeError(f"P07 {key} 必须为整数，实际 {value!r}")
            normalized.append(int(value))
    first = normalized[0]
    for value in normalized[1:]:
        same = (abs(value - first) <= common.GPOL_ABS_TOL_V if key == "gpol_v"
                else value == first)
        if not same:
            raise RuntimeError(
                f"P07 采集条件 {key} 在 summary/cache.meta 中不一致: {normalized}")
    return first


def _published_p07_source(ctx):
    """Resolve the *committed* P07 attempt and its measurement identity.

    This mirrors P07's checkpoint-source contract: only the current physical state domain's
    ``published.p07`` commit is admissible.  A decoy/legacy top-level ``state['op_npz']`` is never
    a source, and no folder/latest-pointer fallback is allowed.  Conditions are taken from the
    independent summary/cache.meta declarations, never from the NPZ being validated.
    """
    state_path = ctx.state.path
    if state_path is None:
        raise RuntimeError("没有物理 state 域，无法解析 published.p07")
    records, schema = artifacts.read_state_commit(state_path)
    if schema < 2:
        raise RuntimeError("状态域没有 published 提交事实")
    record = records.get("p07") or {}
    if not record.get("attempt_id"):
        raise RuntimeError("没有已发布的 P07 工作点证据")
    attempt_dir, summary_path, record, source = artifacts.resolve_committed(
        state_path, "p07", purpose_dir=ctx.out_dir("p07"))
    if source != "state_commit":
        raise RuntimeError("P07 证据不是当前状态域的提交事实")
    payload = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    if payload.get("status") not in ("ok", "skipped") or payload.get("partial"):
        raise RuntimeError("已发布的 P07 不是一次成功的完整测量")
    summary_meta = (payload.get("meta") or {}) if isinstance(payload, dict) else {}
    cache = payload.get("cache") or {}
    cache_meta = cache.get("meta") or {}
    summary_ids = {
        "summary.meta": summary_meta.get("measurement_id"),
        "summary.cache": cache.get("measurement_id"),
        "summary.cache.meta": cache_meta.get("measurement_id"),
    }
    summary_declared = {key: value for key, value in summary_ids.items()
                        if value not in (None, "")}
    record_id = record.get("measurement_id")
    state_id = ctx.state.get("op_measurement_id")
    if not record_id or not state_id or not summary_declared:
        raise RuntimeError(
            f"P07 测量身份不完整 record={record_id!r} summary={summary_ids} state={state_id!r}")
    declared = {"record": record_id, "state": state_id, **summary_declared}
    if len({str(value) for value in declared.values()}) != 1:
        raise RuntimeError(f"P07 测量身份不一致 {declared}")
    measurement_id = str(record_id)

    attempt_root = attempt_dir.resolve()

    def _committed_path(value, *, prefer_attempt):
        """Resolve one archived path by its writer convention, then prove containment.

        ``record.op_npz`` is written by the archive writer as ``str(attempt_dir / name)``: with a
        relative ``--out-dir`` that is CWD-relative.  ``summary.cache.operating_point_npz`` is the
        attempt-scoped name.  Prefer the documented convention and keep a compatibility fallback,
        but the result must always land inside the same committed attempt.
        """
        raw = Path(str(value or ""))
        if not raw.name:
            return None
        if raw.is_absolute():
            candidates = [raw]
        elif prefer_attempt:
            candidates = [attempt_root / raw, raw.resolve()]
        else:
            candidates = [raw.resolve(), attempt_root / raw]
        resolved = [candidate.resolve() for candidate in candidates]
        for candidate in resolved:
            if candidate.is_relative_to(attempt_root) and candidate.is_file():
                return candidate
        return resolved[0]

    record_op = _committed_path(record.get("op_npz"), prefer_attempt=False)
    summary_op = _committed_path(cache.get("operating_point_npz"), prefer_attempt=True)
    if record_op is None or summary_op is None:
        raise RuntimeError("P07 op_npz 在 record/summary.cache 中不完整")
    if record_op != summary_op:
        raise RuntimeError(
            f"P07 record.op_npz 与 summary.cache.operating_point_npz 不一致: "
            f"{record_op} != {summary_op}")
    if not record_op.is_relative_to(attempt_root):
        raise RuntimeError("P07 op_npz 不在所验证的 attempt 目录下")
    if not record_op.is_file():
        raise RuntimeError("已发布的 P07 工作点 NPZ 不存在")

    conditions = {key: _p07_declared_condition(payload, key)
                  for key in ("integration_us", "frame_hz", "gpol_v")}
    return attempt_dir, record, conditions, measurement_id, record_op


def _published_p07_cache(ctx):
    try:
        attempt_dir, record, conditions, measurement_id, op_path = _published_p07_source(ctx)
    except Exception as exc:
        reason = f"published_p07_unusable:{exc}"
        return None, {"op_npz": None, "accepted": False, "reason": reason,
                      "cache_rejected_reason": reason, "meta": None,
                      "conditions": None, "source": "live_capture"}
    maps, status = common.load_operating_point(
        ctx, integration_us=conditions["integration_us"],
        frame_hz=conditions["frame_hz"], gpol_v=conditions["gpol_v"],
        keys=ENGINEERING_CACHE_KEYS,
        expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
        expected_measurement_id=measurement_id,
        expected_geometry=ctx.expected_geometry(),
        cache_path=str(op_path))
    status["published_p07_attempt_dir"] = str(attempt_dir)
    status["published_p07_measurement_id"] = measurement_id
    status["published_p07_conditions"] = dict(conditions)
    if maps is None:
        status["cache_rejected_reason"] = status.get("reason") or "cache_rejected"
    return maps, status


def _validated_cache(ctx, *, frame_hz=25):
    """Shared-validator load of the operating point (no hardware access).

    The engineering opt-in needs Vm/噪声 from the *same* validated archive, so one validation
    covers all four arrays.  Its source is the committed P07 attempt, not the mutable top-level
    pointer.  It deliberately uses ``load_operating_point`` (no "re-capture" warning): an
    offline-only purpose must never imply an on-site fallback.
    """
    if common.rfpn_tn_plugin_path():
        # One resolution per execution: preflight and run share the validated P07 path,
        # measurement id, conditions and the exact same four arrays.  ``purpose_preflight``
        # clears this context-scoped record, so a retest/next execution re-resolves it.
        cached = getattr(ctx, "_p08_engineering_cache", None)
        if cached is None:
            maps, status = _published_p07_cache(ctx)
            ctx._p08_engineering_cache = (maps, dict(status))
            return maps, dict(status)
        maps, status = cached
        return maps, dict(status)
    gpol, tint = _conditions(ctx, frame_hz=frame_hz)
    return common.validate_operating_point_cache(
        ctx, purpose_id=PURPOSE_ID, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
        keys=LEGACY_CACHE_KEYS,
        expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
        expected_geometry=ctx.expected_geometry())


def preflight(ctx):
    """Validate the operating-point archive now (same contract as p10/p11).

    A valid cache means a pure offline recompute; a missing/invalid one is refused before any
    power-on unless the test strategy explicitly authorised on-site re-capture.
    """
    cached, status = _validated_cache(ctx)
    if cached is not None:
        verdict = {"ok": True, "source": "state_npz", "op_npz": status.get("op_npz"),
                   "cache_measurement_class": (status.get("meta") or {}).get("measurement_class")}
        if common.rfpn_tn_plugin_path():
            verdict.update({
                "cache_keys": list(_cache_keys()),
                "source_measurement_id": (status.get("meta") or {}).get("measurement_id"),
                "rfpn_tn_plugin": common.rfpn_tn_plugin_path(),
            })
        return verdict
    reason = status.get("cache_rejected_reason") or status.get("reason")
    if common.rfpn_tn_plugin_path():
        return {"ok": False, "reason": f"工程 RFPN/TN 工作点归档不可用: {reason}"}
    return {"ok": False, "reason": f"运行点缓存不可用: {reason}"}


def _load_or_capture(ctx, *, frame_hz=25):
    gpol, tint = _conditions(ctx, frame_hz=frame_hz)
    cached, cache_status = _validated_cache(ctx, frame_hz=frame_hz)
    if cached is not None:
        return cached["v1_mean"], cached["v2_mean"], "state_npz", cache_status
    reason = cache_status.get("cache_rejected_reason") or cache_status.get("reason")
    # Offline-first: a run already classified as a pure recompute must never capture on-site.
    common.require_offline_evidence(ctx, PURPOSE_ID, reason)
    if common.rfpn_tn_plugin_path():
        # Direct ``p08.run`` (without the official preflight) still may not fall back to capture.
        raise RuntimeError(
            f"{PURPOSE_ID}: 工程 RFPN/TN 只允许离线复算，工作点归档不可用（{reason}）；"
            "拒绝现场补采（不上下电、不采集）")
    captured = {}
    for key, temperature in (("v1", 20.0), ("v2", 35.0)):
        ctx.set_blackbody(temperature)
        ctx.wait_blackbody(temperature, timeout_s=600.0 if not ctx.fast else 5.0)
        result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
        captured[key] = result.mean_map
    return captured["v1"], captured["v2"], "live_capture", cache_status


def _two_point_nuc(dll, v1, v2, valid_mask=None):
    return analysis_api.build_two_point_nuc(dll, v1, v2, valid_mask=valid_mask)


def _engineering_rfpn_tn(ctx, libs, plugin_path, v1, v2, vm, vm_noise, k_map, b_map, dll):
    """Calibrate the independent 27.5 °C Vm and run the real standalone metric host."""
    calibrated_vm = analysis_api.apply_affine_map(dll, vm, k_map, b_map)
    calibration_delta = v1 - v2
    scaled_noise = np.abs(k_map) * vm_noise
    # Final domain: finite/non-zero calibration delta, original non-negative noise, finite K/B and
    # a finite calibrated result.  The plugin performs its own finite/non-negative-noise filtering.
    valid = (np.isfinite(v1) & np.isfinite(v2) & np.isfinite(calibration_delta)
             & (calibration_delta != 0.0)
             & np.isfinite(vm) & np.isfinite(vm_noise) & (vm_noise >= 0.0)
             & np.isfinite(k_map) & np.isfinite(b_map)
             & np.isfinite(calibrated_vm) & np.isfinite(scaled_noise))
    valid_mask = np.ascontiguousarray(valid, dtype=np.uint8)
    try:
        result = analysis_api.run_rfpn_tn(
            libs, plugin_path, calibrated_vm, scaled_noise, valid_mask,
            cancel_event=ctx.cancel_event)
    except sdk_binding.SdkCallError as exc:
        # Only the official SDK call error with the exact IR_CANCELLED status is a cancellation.
        # A plain FileNotFoundError/RuntimeError whose *text* merely looks like a cancel (e.g. a
        # plugin path containing "(8) [IR_CANCELLED]") must keep its own error type.
        if int(getattr(exc, "status", -1)) == int(sdk_binding.IR_CANCELLED):
            raise common.PurposeCancelledError(f"IR_CANCELLED: {exc}") from exc
        raise
    return result, valid_mask


def run(ctx):
    plugin_path = common.rfpn_tn_plugin_path()
    engineering = None
    vm = vm_noise = None
    libs = None
    if plugin_path:
        cached, cache_status = _validated_cache(ctx)
        # The preflight snapshot belongs to this execution only; a later direct execute on the
        # same Context must re-resolve instead of consuming stale arrays.
        ctx.__dict__.pop("_p08_engineering_cache", None)
        if cached is None:
            # Same offline guard as the legacy loader, then an explicit refusal (no capture).
            reason = cache_status.get("cache_rejected_reason") or cache_status.get("reason")
            common.require_offline_evidence(ctx, PURPOSE_ID, reason)
            raise RuntimeError(
                f"{PURPOSE_ID}: 工程 RFPN/TN 只允许离线复算，工作点归档不可用（{reason}）；"
                "拒绝现场补采（不上下电、不采集）")
        v1 = cached["v1_mean"]
        v2 = cached["v2_mean"]
        vm = cached["vm_mean"]
        vm_noise = cached["vm_noise"]
        source = "state_npz"
    else:
        v1, v2, source, cache_status = _load_or_capture(ctx)
    if v1.shape != v2.shape:
        raise ValueError(f"V1/V2 尺寸不一致: {v1.shape} vs {v2.shape}")
    if plugin_path:
        # One SDK pair for V1/V2/Vm *and* the standalone host (no Station/bench detour).
        libs = sdk_binding.load_sdk(ctx.sdk_dir)
        dll = libs.analysis
    else:
        dll = common.analysis_dll(ctx)
    v1 = np.ascontiguousarray(v1, dtype=np.float64)
    v2 = np.ascontiguousarray(v2, dtype=np.float64)

    zero_delta = v2 == v1
    zero_delta_pixels = int(np.count_nonzero(zero_delta))
    finite_mask = np.isfinite(v1) & np.isfinite(v2)

    fallback = None
    try:
        built = _two_point_nuc(dll, v1, v2)
    except RuntimeError as exc:
        if zero_delta_pixels == 0:
            raise
        # 受控兜底：显式安全掩码后重算，零差像元按 SDK 的 safeDivide 口径补齐，并完整留痕。
        mask = (finite_mask & ~zero_delta).astype(np.uint8)
        try:
            built = _two_point_nuc(dll, v1, v2, valid_mask=mask)
        except RuntimeError as retry_exc:
            ctx.log(f"[warn] IR_BuildTwoPointNucF64 安全掩码后仍失败: {retry_exc}")
            raise retry_exc from exc
        fallback = {
            "reason": "zero_delta_pixels_rejected_by_sdk",
            "masked_pixels": zero_delta_pixels,
            "sdk_error": str(exc),
        }
        built["k_map"][zero_delta] = 0.0
        built["b_map"][zero_delta] = built["mean_v1"]

    k_map = built["k_map"]
    b_map = built["b_map"]
    mean_v1 = float(built["mean_v1"])
    mean_v2 = float(built["mean_v2"])
    nuc_v1 = analysis_api.apply_affine_map(dll, v1, k_map, b_map)
    nuc_v2 = analysis_api.apply_affine_map(dll, v2, k_map, b_map)

    if plugin_path:
        if vm.shape != v1.shape or vm_noise.shape != v1.shape:
            raise ValueError(
                f"Vm/噪声尺寸与 V1 不一致: {vm.shape}/{vm_noise.shape} vs {v1.shape}")
        vm = np.ascontiguousarray(vm, dtype=np.float64)
        vm_noise = np.ascontiguousarray(vm_noise, dtype=np.float64)
        engineering = _engineering_rfpn_tn(
            ctx, libs, plugin_path, v1, v2, vm, vm_noise, k_map, b_map, dll)
        # Shrink the late-cancel window: a cancel observed after the native call but before the
        # immutable archive/publication still terminates as an archived cancellation.
        ctx.check_cancel()

    summary = {
        "status": "ok",
        "source": source,
        "operating_point_cache": cache_status,
        "cache_rejected_reason": cache_status.get("cache_rejected_reason"),
        "formula": SDK_FORMULA,
        "detector_path": "IR_analysis.dll (IR_BuildTwoPointNucF64 + IR_ApplyAffineMapF64)",
        "statistics_mode": statistics_mode(0),
        "mean_v1_dn": round(mean_v1, 4),
        "mean_v2_dn": round(mean_v2, 4),
        "sdk_valid_count": int(built["valid_count"]),
        "sdk_mean_ref_dn": round(float(built["mean_ref"]), 4),
        "k_mean": round(float(np.mean(k_map)), 6),
        "b_mean_dn": round(float(np.mean(b_map)), 4),
        "zero_delta_pixels": zero_delta_pixels,
        "total_pixels": int(v1.size),
        "zero_delta_policy": ZERO_DELTA_POLICY,
        "zero_delta_ratio": (round(zero_delta_pixels / v1.size, 8) if v1.size else 0.0),
        "sdk_fallback": fallback,
        "rfpn_pct": {
            "org_v1": _rfpn_pct(v1),
            "nuc_v1": _rfpn_pct(nuc_v1),
            "org_v2": _rfpn_pct(v2),
            "nuc_v2": _rfpn_pct(nuc_v2),
        },
        "spatial_rms_dn": {
            "org_v1": round(float(np.std(v1)), 4),
            "nuc_v1": round(float(np.std(nuc_v1)), 4),
        },
        "residual_mean_shift_dn": {
            "nuc_v1": round(float(np.mean(nuc_v1) - mean_v1), 6),
            "nuc_v2": round(float(np.mean(nuc_v2) - mean_v2), 6),
        },
    }
    if zero_delta_pixels:
        summary["zero_delta_alarm"] = True
        summary["zero_delta_warning"] = (
            f"{zero_delta_pixels}/{int(v1.size)} 个像元 V1==V2，SDK 按 safeDivide 输出 K=0、B=MeanV1，"
            "这些像元的 NUC 结果为该像元平均响应（不参与温差定标）"
        )
    else:
        summary["zero_delta_alarm"] = False
    # F04: the NUC payload belongs to this run's immutable attempt; the executor archives + verifies
    # it and only then commits ``kb_npz`` (a failed run therefore never replaces the previous cache).
    nuc_name = "kb_nuc2.npz"
    npz_payloads = {nuc_name: {"k_map": k_map, "b_map": b_map, "nuc_v1": nuc_v1}}
    refs = {"kb_npz": nuc_name}
    patch = {"kb_k_mean": summary["k_mean"]}
    record = {"purpose": "p08", "kb_k_mean": summary["k_mean"]}
    if engineering is not None:
        result, valid_mask = engineering
        meta = cache_status.get("meta") or {}
        source_measurement_id = meta.get("measurement_id")
        temperatures = meta.get("temperatures_c") or {}
        actuals = meta.get("blackbody_actual_c") or {}
        summary["rfpn_tn"] = {
            "method": result["method"],
            "plugin_path": result["plugin_path"],
            "source": source,
            "source_measurement_id": source_measurement_id,
            "vm_temperature_c": temperatures.get("vm"),
            "vm_actual_c": actuals.get("vm"),
            "vm_shape": [int(vm.shape[0]), int(vm.shape[1])],
            "source_measurement_class": meta.get("measurement_class"),
            "source_acquisition_source": meta.get("acquisition_source"),
            "source_blackbody_source": meta.get("blackbody_source"),
            "integration_us": meta.get("integration_us"),
            "frame_hz": meta.get("frame_hz"),
            "gpol_v": meta.get("gpol_v"),
            "valid_count": int(result["metrics"]["valid_count"]),
            "metrics": dict(result["metrics"]),
            # Relative name only: resolve via the committed published.p08.attempt_dir.
            "npz": RFPN_TN_NPZ,
        }
        npz_payloads[RFPN_TN_NPZ] = {
            "residual_map": result["residual_map"],
            "outlier_mask": result["outlier_mask"],
            "valid_mask": valid_mask,
        }
        # Keep the original business state schema: only the existing published.p08 record carries
        # the relative engineering traceability (no new top-level refs/patch keys).
        record["rfpn_tn_npz"] = RFPN_TN_NPZ
        record["rfpn_tn_source_measurement_id"] = source_measurement_id
    summary["npz_payloads"] = npz_payloads
    summary["state_commit"] = {"refs": refs, "patch": patch, "record": record}
    return summary


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
