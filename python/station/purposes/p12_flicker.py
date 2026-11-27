"""p12 闪元测试：20 °C、Gpol0/Gpol1、25 Hz、Tint0/Tint1，统计 |像素-均值| > 5σ 超过 5 帧的闪元。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

import numpy as np

PURPOSE_ID = "p12"
TITLE = "闪元测试"


def _flicker(frames, *, sigma_multiplier=5.0, exceed_frames=5):
    frames = np.asarray(frames, dtype=np.float64)
    mean = frames.mean(axis=0)
    std = frames.std(axis=0, ddof=1)
    threshold = sigma_multiplier * np.where(std > 0, std, np.inf)
    exceed_counts = (np.abs(frames - mean[None, :, :]) > threshold[None, :, :]).sum(axis=0)
    mask = exceed_counts > int(exceed_frames)
    coords = [[int(y), int(x)] for y, x in zip(*np.nonzero(mask))]
    return {
        "sigma_multiplier": float(sigma_multiplier),
        "exceed_frames": int(exceed_frames),
        "flicker_count": int(mask.sum()),
        "flicker_coords": coords[:200],
        "max_exceed_frames": int(exceed_counts.max()) if exceed_counts.size else 0,
    }


def run(ctx):
    if ctx.options.skip:
        return {"status": "skipped", "note": "--skip 指定跳过闪元测试",
                "flicker": {"flicker_count": None, "skipped": True}}
    frame_hz = 25
    frames_per_run = 20 if ctx.fast else 100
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
        stats = _flicker(result.pixels)
        results[key] = {"gpol_v": gpol, "integration_us": tint, "blackbody": bb,
                        "capture": result.to_summary(), **stats}
    return {
        "status": "ok",
        "frame_hz": frame_hz,
        "frames_per_run": frames_per_run,
        "results": results,
        "flicker_count": sum(int(item["flicker_count"]) for item in results.values()),
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
