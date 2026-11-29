"""p11 3D 噪声计算：读取 V1 100 帧（或现采），调用 IR_Noise3DComputeFramesDn。

The 100-frame V1 cache is *measurement evidence*: p07 archives it under a measurement-scoped,
immutable name and p11 never deletes it (only the in-memory/state pointer is cleared once the
computation is done).  A cache whose ``meta_json`` no longer matches the current conditions and
``op_measurement_id`` is rejected and re-captured instead of silently using stale frames.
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


def _load_frames_cache(ctx, *, integration_us, frame_hz, gpol_v):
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
    if array.shape[0] < 2:
        reason = f"frame_count_too_small:{array.shape[0]}"
        status["cache_rejected_reason"] = reason
        status["accepted"] = False
        status["source"] = "live_capture"
        ctx.log(f"[warn] {PURPOSE_ID} 拒绝 v1_frames_u16 缓存（{reason}），改为现场重新采集")
        return None, status
    return array, status


def _load_or_capture(ctx):
    frame_hz = DEFAULT_FRAME_HZ
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    frames, status = _load_frames_cache(ctx, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
    if frames is not None:
        return frames, str(status.get("frames_npz")), "state_npz", status
    # Offline-first: a run already classified as a pure recompute must never capture on-site.
    common.require_offline_evidence(ctx, PURPOSE_ID,
                                    status.get("cache_rejected_reason") or status.get("reason"))
    ctx.set_blackbody(20.0)
    ctx.wait_blackbody(20.0, timeout_s=600.0 if not ctx.fast else 5.0)
    result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                         frames=20 if ctx.fast else 100, keep=True)
    if result.pixels is None:
        raise RuntimeError("采集未保留帧数据，无法计算 3D 噪声")
    return result.pixels, None, "live_capture", status


def preflight(ctx):
    """Validate the archived V1 frames **now** (no hardware): never power-cycle then fail."""
    frame_hz = DEFAULT_FRAME_HZ
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    frames, status = _load_frames_cache(ctx, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
    if frames is None:
        return {"ok": False,
                "reason": f"百帧归档不可用: {status.get('cache_rejected_reason') or status.get('reason')}"}
    return {"ok": True, "source": "state_npz", "frames_npz": status.get("frames_npz"),
            "frame_count": int(frames.shape[0]),
            "cache_measurement_class": (status.get("meta") or {}).get("measurement_class")}


def run(ctx):
    frames, frames_path, source, cache_status = _load_or_capture(ctx)
    if frames.ndim != 3 or frames.shape[0] < 2:
        raise ValueError(f"3D 噪声需要至少 2 帧，实际 shape={frames.shape}")
    analysis = common.load_analysis_config(ctx.options.analysis_config)
    criteria = analysis.noise3d_criteria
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
        "note": "百帧 V1 缓存为 p07 的不可变证据，计算完成后只清除引用、不删除文件",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
