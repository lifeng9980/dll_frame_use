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


def _load_state_maps(ctx):
    op_npz = ctx.state.get("op_npz")
    if not op_npz or not common.Path(op_npz).is_file():
        return None
    with np.load(op_npz) as data:
        return {"v1": data["v1_mean"].copy(), "v2": data["v2_mean"].copy(),
                "vm": data["vm_mean"].copy(), "vn": data["v1_noise"].copy()}


def _capture_maps(ctx):
    frame_hz = 25
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    maps = {}
    for key, temperature in (("v1", 20.0), ("v2", 35.0), ("vm", 27.5)):
        ctx.set_blackbody(temperature)
        ctx.wait_blackbody(temperature, timeout_s=600.0 if not ctx.fast else 5.0)
        result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                             frames=20 if ctx.fast else 100)
        maps[key] = result.mean_map
        if key == "v1":
            maps["vn"] = result.noise_map
    return maps


def run(ctx):
    analysis = common.load_analysis_config(ctx.options.analysis_config)
    maps = _load_state_maps(ctx)
    source = "state_npz"
    if maps is None:
        maps = _capture_maps(ctx)
        source = "live_capture"
    calc = analysis.calc_params
    settings = dict(ctx.settings)
    actual_integration = int(ctx.state.get("Tint_op") or ctx.state.get("Tint0")
                             or settings.get("integration_us") or calc.integration_time_us)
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
        "analysis_config": str(ctx.options.analysis_config),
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
