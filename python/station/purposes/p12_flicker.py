"""p12 闪元测试：20 °C、Gpol0/Gpol1、25 Hz、Tint0/Tint1，统计 |像素-当帧均值| > kσ 超过阈值的闪元。

计算路径：``IR_FlickerDetect``（IR_analysis.dll）。SDK 逐帧用总体标准差 σ 判定超限次数，
再以 ``exceed_count_threshold`` 标记闪元；本 purpose 只做入参校验与 summary 归一化，
不再使用 NumPy 手算阈值。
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

PURPOSE_ID = "p12"
TITLE = "闪元测试"

MAX_FLICKER_COORDS = 200


def _flicker(analysis_dll, frames, *, sigma_multiplier=5.0, exceed_frames=5):
    """Call ``IR_FlickerDetect`` and normalise it to the published summary keys."""
    data = np.asarray(frames)
    if data.ndim != 3:
        raise ValueError(f"闪元检测需要 3D [F,H,W] 帧栈，实际 shape={data.shape}")
    frame_count = int(data.shape[0])
    if not 0 <= int(exceed_frames) < frame_count:
        raise ValueError(
            f"闪元判据 exceed_count_threshold={exceed_frames} 须满足 0 <= 阈值 < 帧数 {frame_count}"
        )
    result = analysis_api.flicker_detect(
        analysis_dll, data,
        std_dev_multiplier=float(sigma_multiplier),
        exceed_count_threshold=int(exceed_frames),
    )
    mask = result["flicker_mask"]
    coords = [[int(y), int(x)] for y, x in zip(*np.nonzero(mask))]
    return {
        "detector_path": "IR_analysis.dll (IR_FlickerDetect)",
        "sigma_multiplier": float(sigma_multiplier),
        "exceed_frames": int(exceed_frames),
        "flicker_count": int(result["flicker_count"]),
        "flicker_coords": coords[:MAX_FLICKER_COORDS],
        "coords_truncated": bool(len(coords) > MAX_FLICKER_COORDS),
        "max_exceed_frames": int(result["max_exceed_frames"]),
        "valid_pixel_count": int(result["valid_pixel_count"]),
        "flicker_ratio_pct": float(result["flicker_ratio_pct"]),
        "mean_frame_sigma_dn": float(result["mean_frame_sigma_dn"]),
        "frame_count": int(result["frame_count"]),
    }


def run(ctx):
    if ctx.options.skip:
        return {"status": "skipped", "note": "--skip 指定跳过闪元测试",
                "flicker": {"flicker_count": None, "skipped": True}}
    criteria = common.load_analysis_config(ctx.options.analysis_config).flicker_criteria
    sigma_multiplier = float(criteria.std_dev_multiplier)
    exceed_frames = int(criteria.exceed_count_threshold)
    frame_hz = 25
    frames_per_run = 20 if ctx.fast else 100
    dll = common.analysis_dll(ctx)
    results = {}
    for key, gpol_key, tint_key in (("Gpol0", "Gpol0", "Tint0"), ("Gpol1", "Gpol1", "Tint1")):
        gpol = float(ctx.state.get(gpol_key, 1.0 if key == "Gpol0" else 0.85))
        tint = int(ctx.state.get(tint_key, 1000))
        ctx.set_blackbody(20.0)
        bb = ctx.wait_blackbody(20.0, timeout_s=600.0 if not ctx.fast else 5.0)
        result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                             frames=frames_per_run, keep=True)
        if result.pixels is None:
            raise RuntimeError("采集未保留帧数据，无法统计闪元")
        stats = _flicker(dll, result.pixels, sigma_multiplier=sigma_multiplier,
                         exceed_frames=exceed_frames)
        results[key] = {"gpol_v": gpol, "integration_us": tint, "blackbody": bb,
                        "capture": result.to_summary(), **stats}
    return {
        "status": "ok",
        "frame_hz": frame_hz,
        "frames_per_run": frames_per_run,
        "sigma_multiplier": sigma_multiplier,
        "exceed_frames": exceed_frames,
        "results": results,
        "flicker_count": sum(int(item["flicker_count"]) for item in results.values()),
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
