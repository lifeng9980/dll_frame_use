"""p11 3D 噪声计算：读取 V1 100 帧（或现采），调用 IR_Noise3DComputeFramesDn，算完清理百帧缓存。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

import numpy as np
from pathlib import Path

import analysis_api

PURPOSE_ID = "p11"
TITLE = "3D 噪声计算"

COMPONENT_KEYS = ("delta_t", "delta_i", "delta_j", "delta_ij", "delta_ti", "delta_tj",
                  "delta_tij", "delta_total", "delta_sys", "global_mean",
                  "valid_pixel_count", "frame_count")


def _load_or_capture(ctx):
    frames_npz = ctx.state.get("v1_frames_npz")
    if frames_npz and Path(frames_npz).is_file():
        with np.load(frames_npz) as data:
            return data["frames"].copy(), str(frames_npz), "state_npz"
    frame_hz = 25
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    ctx.set_blackbody(20.0)
    ctx.wait_blackbody(20.0, timeout_s=600.0 if not ctx.fast else 5.0)
    result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                         frames=20 if ctx.fast else 100, keep=True)
    if result.pixels is None:
        raise RuntimeError("采集未保留帧数据，无法计算 3D 噪声")
    return result.pixels, None, "live_capture"


def run(ctx):
    frames, frames_path, source = _load_or_capture(ctx)
    if frames.ndim != 3 or frames.shape[0] < 2:
        raise ValueError(f"3D 噪声需要至少 2 帧，实际 shape={frames.shape}")
    analysis = common.load_analysis_config(ctx.options.analysis_config)
    criteria = analysis.noise3d_criteria
    result = analysis_api.compute_noise3d_org(
        common.analysis_dll(ctx), frames, hist_interval=int(criteria.hist_interval))
    hist = {"hist_interval": int(criteria.hist_interval),
            "component_count": len(COMPONENT_KEYS),
            "frames": int(frames.shape[0]), "shape": list(frames.shape[1:])}
    cleaned = []
    if frames_path:
        try:
            Path(frames_path).unlink()
            cleaned.append(frames_path)
            ctx.state.set("v1_frames_npz", None)
            ctx.state.save()
        except OSError:
            pass
    return {
        "status": "ok",
        "source": source,
        "criteria": {"frames": criteria.frames, "hist_interval": criteria.hist_interval,
                     "k_epsilon": criteria.k_epsilon},
        "components": {key: result.get(key) for key in COMPONENT_KEYS},
        "histogram": hist,
        "frames_cleaned": cleaned,
        "note": "按流程表要求，算完即清理 V1 百帧临时缓存",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
