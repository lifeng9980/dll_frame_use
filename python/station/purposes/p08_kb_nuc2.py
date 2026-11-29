"""p08 KB 校正 2：由 V1/V2 经 SDK C ABI 计算两点 NUC 增益 K/偏置 B，并对比 ORG/NUC 残余非均匀性。

计算路径（不再用 NumPy 手算公式）：
  IR_BuildTwoPointNucF64  -> K = (MeanV1-MeanV2)/(V1-V2)，B = MeanV1 - K*V1
  IR_ApplyAffineMapF64    -> NUC = K*V + B
零差像元（V1 == V2）由 SDK 内 ``safeDivide`` 定义为 K = 0、B = MeanV1；本 purpose 如实统计
``zero_delta_pixels`` 并记录策略，绝不篡改已发布的 IR_analysis.dll 口径。若 SDK 因零差像元
报错，则先做安全掩码后再受控兜底，且把兜底方式写进 summary。
"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

import numpy as np

import analysis_api
from sdk_binding import statistics_mode

PURPOSE_ID = "p08"
TITLE = "KB 校正 2"

SDK_FORMULA = ("IR_BuildTwoPointNucF64: K=(MeanV1-MeanV2)/(V1-V2), B=MeanV1-K*V1; "
               "IR_ApplyAffineMapF64: NUC=K*V+B")
ZERO_DELTA_POLICY = "sdk_safe_divide_k0_b_mean1"


def _rfpn_pct(image):
    image = np.asarray(image, dtype=np.float64)
    mean = float(np.mean(image))
    if not np.isfinite(mean) or mean == 0.0:
        return None
    return float(np.std(image) / abs(mean) * 100.0)


def _conditions(ctx, *, frame_hz=25):
    return (float(ctx.state.get("Gpol0", 1.0)), int(ctx.state.get("Tint0", 1000)))


def _validated_cache(ctx, *, frame_hz=25):
    """Shared-validator load of the operating point (no hardware access)."""
    gpol, tint = _conditions(ctx, frame_hz=frame_hz)
    return common.validate_operating_point_cache(
        ctx, purpose_id=PURPOSE_ID, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
        expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
        expected_geometry=ctx.expected_geometry())


def preflight(ctx):
    """Validate the operating-point archive now (same contract as p10/p11).

    A valid cache means a pure offline recompute; a missing/invalid one is refused before any
    power-on unless the test strategy explicitly authorised on-site re-capture.
    """
    cached, status = _validated_cache(ctx)
    if cached is not None:
        return {"ok": True, "source": "state_npz", "op_npz": status.get("op_npz"),
                "cache_measurement_class": (status.get("meta") or {}).get("measurement_class")}
    return {"ok": False,
            "reason": f"运行点缓存不可用: {status.get('cache_rejected_reason') or status.get('reason')}"}


def _load_or_capture(ctx, *, frame_hz=25):
    gpol, tint = _conditions(ctx, frame_hz=frame_hz)
    cached, cache_status = _validated_cache(ctx, frame_hz=frame_hz)
    if cached is not None:
        return cached["v1_mean"], cached["v2_mean"], "state_npz", cache_status
    # Offline-first: a run already classified as a pure recompute must never capture on-site.
    common.require_offline_evidence(
        ctx, PURPOSE_ID, cache_status.get("cache_rejected_reason") or cache_status.get("reason"))
    captured = {}
    for key, temperature in (("v1", 20.0), ("v2", 35.0)):
        ctx.set_blackbody(temperature)
        ctx.wait_blackbody(temperature, timeout_s=600.0 if not ctx.fast else 5.0)
        result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
        captured[key] = result.mean_map
    return captured["v1"], captured["v2"], "live_capture", cache_status


def _two_point_nuc(dll, v1, v2, valid_mask=None):
    return analysis_api.build_two_point_nuc(dll, v1, v2, valid_mask=valid_mask)


def run(ctx):
    v1, v2, source, cache_status = _load_or_capture(ctx)
    if v1.shape != v2.shape:
        raise ValueError(f"V1/V2 尺寸不一致: {v1.shape} vs {v2.shape}")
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
    summary["npz_payloads"] = {nuc_name: {"k_map": k_map, "b_map": b_map, "nuc_v1": nuc_v1}}
    summary["state_commit"] = {"refs": {"kb_npz": nuc_name},
                               "patch": {"kb_k_mean": summary["k_mean"]},
                               "record": {"purpose": "p08", "kb_k_mean": summary["k_mean"]}}
    return summary


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
