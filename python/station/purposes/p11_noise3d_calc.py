"""p11 3D 噪声计算：使用 V1 归档或获准现场补采，调用 IR_Noise3DComputeFramesDn。

The V1 frame cache is *measurement evidence*: p07 archives it under a measurement-scoped, immutable
name and p11 never deletes it nor clears the state reference, so the same frames stay reusable for
repeated recomputes.  A cache whose ``meta_json`` no longer matches the current conditions and
``op_measurement_id`` is rejected instead of silently using stale frames, and a **formal** run
requires the frame count defined by the validated ``noise3d_criteria.frames``.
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

PURPOSE_ID = "p11"
TITLE = "3D 噪声计算"

DEFAULT_FRAME_HZ = 25

COMPONENT_KEYS = ("delta_t", "delta_i", "delta_j", "delta_ij", "delta_ti", "delta_tj",
                  "delta_tij", "delta_total", "delta_sys", "global_mean",
                  "valid_pixel_count", "frame_count")


def _criteria(ctx):
    """The validated P11 criteria (resolved once per run by the callers)."""
    analysis = common.load_analysis_config(ctx.options.analysis_config)
    criteria = analysis.noise3d_criteria
    frames = criteria.frames
    if isinstance(frames, bool) or not isinstance(frames, int) or frames < 2:
        raise ValueError(f"noise3d_criteria.frames 必须为 >= 2 的整数，当前为 {frames!r}")
    return criteria


def _is_diagnostic(ctx):
    return bool(ctx.fast or ctx.acquisition_source() == "simulation"
                or ctx.options.target in ("hil", "sim-fpa"))


def _minimum_frames(ctx, criteria):
    """Formal runs need the configured count; diagnostic chains keep the 2-frame floor."""
    return 2 if _is_diagnostic(ctx) else int(criteria.frames)


def _capture_frames(ctx, criteria):
    """How many frames to request when capturing: diagnostics keep their historical request."""
    if ctx.fast:
        return 20
    return 100 if _is_diagnostic(ctx) else int(criteria.frames)


def _load_frames_cache(ctx, *, integration_us, frame_hz, gpol_v, criteria=None):
    """Validate the archived V1 frames cache (conditions + measurement id + 3D payload)."""
    frames_npz = ctx.state.get("v1_frames_npz")
    if not frames_npz:
        return None, {"source": "live_capture", "frames_npz": None,
                      "cache_rejected_reason": None,
                      "reason": "no_cache_path", "accepted": False, "meta": None}
    measurement_id = ctx.state.get("op_measurement_id")
    if not measurement_id:
        # Without the measurement id the frames cannot be tied to the accepted operating point.
        reason = "missing_op_measurement_id"
        ctx.log(f"[warn] {PURPOSE_ID} 拒绝 v1_frames_u16 缓存（{reason}），改为现场重新采集")
        return None, {"source": "live_capture", "frames_npz": str(frames_npz),
                      "cache_rejected_reason": reason, "reason": reason,
                      "accepted": False, "meta": None}
    # ``load_operating_point`` addresses one explicit npz; the archived frames get their own path
    # so both caches share one strict validator without state juggling.  The dtype is pinned to
    # uint16: a float32/int32 frame stack would otherwise fail deep inside the SDK call.
    frames, status = common.validate_operating_point_cache(
        ctx, purpose_id=PURPOSE_ID, integration_us=integration_us, frame_hz=frame_hz,
        gpol_v=gpol_v, keys=("frames",), ndim=3,
        expected_measurement_id=str(measurement_id), cache_path=frames_npz,
        expected_dtypes={"frames": np.dtype(np.uint16)},
        expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
        expected_geometry=ctx.expected_geometry())
    status["frames_npz"] = str(frames_npz)
    if frames is None:
        return None, status
    array = frames["frames"]
    criteria = criteria if criteria is not None else _criteria(ctx)
    status["frame_count"] = int(array.shape[0])
    status["required_frames"] = _minimum_frames(ctx, criteria)
    if array.shape[0] < status["required_frames"]:
        reason = (f"frame_count_below_required:{array.shape[0]}"
                  f"<{status['required_frames']}")
        status["reason"] = reason
        status["cache_rejected_reason"] = reason
        status["accepted"] = False
        status["source"] = "live_capture"
        ctx.log(f"[warn] {PURPOSE_ID} 拒绝 v1_frames_u16 缓存（{reason}），改为现场重新采集")
        return None, status
    return array, status


def _load_or_capture(ctx, criteria=None):
    frame_hz = DEFAULT_FRAME_HZ
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    criteria = criteria if criteria is not None else _criteria(ctx)
    frames, status = _load_frames_cache(ctx, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                                        criteria=criteria)
    if frames is not None:
        return frames, str(status.get("frames_npz")), "state_npz", status
    # Offline-first: a run already classified as a pure recompute must never capture on-site.
    common.require_offline_evidence(ctx, PURPOSE_ID,
                                    status.get("cache_rejected_reason") or status.get("reason"))
    required = _minimum_frames(ctx, criteria)
    ctx.set_blackbody(20.0)
    ctx.wait_blackbody(20.0, timeout_s=600.0 if not ctx.fast else 5.0)
    result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                         frames=_capture_frames(ctx, criteria), keep=True)
    if result.pixels is None:
        raise RuntimeError("采集未保留帧数据，无法计算 3D 噪声")
    captured = int(result.pixels.shape[0])
    status["frame_count"] = captured
    status["required_frames"] = required
    if captured < required:
        # Never let a short on-site batch masquerade as a formal result (no silent truncation
        # either: longer batches are used as-is).
        raise RuntimeError(
            f"本次采集帧数 {captured} 低于正式口径 {required}（noise3d_criteria.frames），"
            "拒绝作为正式 P11 结果")
    return result.pixels, None, "live_capture", status


def preflight(ctx):
    """Validate the frame requirement + archived V1 frames **now** (no hardware)."""
    criteria = _criteria(ctx)
    frame_hz = DEFAULT_FRAME_HZ
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    frames, status = _load_frames_cache(ctx, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                                        criteria=criteria)
    if frames is None:
        return {"ok": False,
                "reason": f"V1 帧归档不可用: {status.get('cache_rejected_reason') or status.get('reason')}"}
    return {"ok": True, "source": "state_npz", "frames_npz": status.get("frames_npz"),
            "frame_count": int(frames.shape[0]),
            "cache_measurement_class": (status.get("meta") or {}).get("measurement_class")}


def run(ctx):
    criteria = _criteria(ctx)
    frames, frames_path, source, cache_status = _load_or_capture(ctx, criteria)
    if frames.ndim != 3 or frames.shape[0] < 2:
        raise ValueError(f"3D 噪声需要至少 2 帧，实际 shape={frames.shape}")
    result = analysis_api.compute_noise3d_org(
        common.analysis_dll(ctx), frames, hist_interval=int(criteria.hist_interval))
    hist = {"hist_interval": int(criteria.hist_interval),
            "component_count": len(COMPONENT_KEYS),
            "frames": int(frames.shape[0]), "shape": list(frames.shape[1:])}
    # F04: the archived frames are immutable evidence owned by p07 and bound to a verified
    # ``op_measurement_id``.  Consuming them must not invalidate them: keep the reference so the same
    # evidence can be recomputed repeatedly (validity is decided by identity, not by use).
    preserved = [str(frames_path)] if frames_path else []
    return {
        "status": "ok",
        "source": source,
        "cache_measurement_class": (cache_status.get("meta") or {}).get("measurement_class"),
        "frames_cache": cache_status,
        "cache_rejected_reason": cache_status.get("cache_rejected_reason"),
        "criteria": {"frames": criteria.frames, "hist_interval": criteria.hist_interval,
                     "k_epsilon": criteria.k_epsilon},
        "components": {key: result.get(key) for key in COMPONENT_KEYS},
        "histogram": hist,
        "frames_preserved": preserved,
        "note": "V1 帧归档为 P07 的不可变证据，保留文件和引用以供复算",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
