"""p10 国军标计算：读取/现采 V1、V2、Vm 与 Vn，调用 IR_analysis 的 GJB/GB 评价。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

import dataclasses

import numpy as np

import analysis_api

PURPOSE_ID = "p10"
TITLE = "国军标计算"

DEFAULT_FRAME_HZ = 25


def _expected_temperatures(calc):
    """The three blackbody temperatures the GB/GJB math actually assumes."""
    return {"v1": float(calc.t0_c), "v2": float(calc.t1_c), "vm": float(calc.tm_c)}


def _load_state_maps(ctx, *, frame_hz, gpol_v, integration_us, expected_temperatures):
    maps, cache_status = common.validate_operating_point_cache(
        ctx, purpose_id=PURPOSE_ID, integration_us=integration_us, frame_hz=frame_hz,
        gpol_v=gpol_v, keys=("v1_mean", "v2_mean", "vm_mean", "v1_noise"),
        expected_temperatures=expected_temperatures)
    if maps is None:
        return None, cache_status
    return {"v1": maps["v1_mean"], "v2": maps["v2_mean"],
            "vm": maps["vm_mean"], "vn": maps["v1_noise"]}, cache_status


def _capture_maps(ctx, *, frame_hz, gpol_v, integration_us, temperatures):
    """Fresh capture at exactly the blackbody temperatures the criteria expect."""
    maps = {}
    for key in ("v1", "v2", "vm"):
        temperature = float(temperatures[key])
        ctx.set_blackbody(temperature)
        ctx.wait_blackbody(temperature, timeout_s=600.0 if not ctx.fast else 5.0)
        result = ctx.capture(integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=20 if ctx.fast else 100)
        maps[key] = result.mean_map
        if key == "v1":
            maps["vn"] = result.noise_map
    return maps


def run(ctx):
    # The analysis criteria are loaded FIRST: the expected blackbody temperatures come from the
    # same calc_params that the GB/GJB math uses, for cache validation *and* the live fallback.
    analysis = common.load_analysis_config(ctx.options.analysis_config)
    calc = analysis.calc_params
    temperatures = _expected_temperatures(calc)

    frame_hz = DEFAULT_FRAME_HZ
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))

    maps, cache_status = _load_state_maps(ctx, frame_hz=frame_hz, gpol_v=gpol,
                                         integration_us=tint,
                                         expected_temperatures=temperatures)
    source = cache_status["source"]
    if maps is None:
        maps = _capture_maps(ctx, frame_hz=frame_hz, gpol_v=gpol, integration_us=tint,
                             temperatures=temperatures)
        source = "live_capture"

    if source == "state_npz":
        # Never trust a stale ``Tint_op``: the accepted cache carries the integration it was
        # measured with, and that is what the criteria must be synchronized against.
        actual_integration = int(cache_status["meta"]["integration_us"])
    else:
        # Fresh capture: the parameters above are the ones just used on the hardware.
        actual_integration = int(tint)

    settings = dict(ctx.settings)
    integration_overridden = actual_integration != int(calc.integration_time_us)
    if integration_overridden:
        calc = dataclasses.replace(calc, integration_time_us=actual_integration)
    else:
        common.validate_calc_integration_sync(calc, actual_integration)
    dll = common.analysis_dll(ctx)
    gb = analysis_api.evaluate_gb_maps(dll, maps["v1"], maps["v2"], maps["vn"],
                                       calc, analysis.gb_criteria)
    gb.pop("masks", None)
    bb_role = ctx.role("blackbody")
    bb_id = bb_role.get("device") if bb_role else None
    bb_source = (ctx.device(bb_id).get("source") if bb_id else None) or "real"
    gjb_alarm = False
    try:
        gjb = analysis_api.evaluate_gjb_maps(dll, maps["v1"], maps["v2"], maps["vn"], maps["vm"],
                                             calc, analysis.gjb_criteria)
        gjb.pop("masks", None)
    except RuntimeError as exc:
        if ctx.fast or bb_source == "simulated":
            ctx.log(f"[warn] IR_GjbEvaluateMaps 在无真实光学黑体温差/--fast 模式下不可用，"
                    f"保留 GB 结果并记录 gjb_alarm=True: {exc}")
            gjb_alarm = True
            gjb = {
                "status": "unavailable",
                "reason": "zero_two_point_response_on_uncooled_or_simulated_blackbody",
                "error": str(exc),
                "zero_delta_pixels": int(np.count_nonzero(maps["v2"] == maps["v1"])),
                "total_pixels": int(maps["v1"].size),
                "blackbody_source": bb_source,
            }
        else:
            raise
    return {
        "status": "ok",
        "source": source,
        "operating_point_cache": cache_status,
        "cache_rejected_reason": cache_status.get("cache_rejected_reason"),
        "analysis_config": str(ctx.options.analysis_config),
        "conditions": {"integration_us": actual_integration, "frame_hz": frame_hz,
                       "gpol_v": round(gpol, 6), "temperatures_c": temperatures},
        "calc_params": {
            "t0_c": calc.t0_c, "t1_c": calc.t1_c, "tm_c": calc.tm_c,
            "vmax_per_count": calc.vmax_per_count, "digital_full": calc.digital_full,
            "integration_time_us": calc.integration_time_us,
            "vn_sample_std": calc.vn_sample_std, "vn_source": calc.vn_source,
        },
        "integration_overridden_from_config": integration_overridden,
        "gjb_alarm": gjb_alarm,
        "gjb": gjb,
        "gb": gb,
        "note": "军标评价不计盲元簇；GB 与 GJB 噪声图均使用总体标准差 sample_std=0",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
