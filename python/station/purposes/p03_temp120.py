"""p03 120 度测试（FPA 120 °C / 组件 450 °C）：寻 Tint3、扫 Gpol 得 Gpol3，并查找 25000/35000/45000 画面。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p03"
TITLE = "120 度测试"


def run(ctx):
    component = ctx.options.profile == "component"
    target_c = float(ctx.state.get("high_temp_c", 450.0 if component else 120.0))
    first_tol = 500.0 if not component else 1000.0
    target_tol = 1000.0 if not component else 500.0
    frame_hz = int(ctx.state.get("Hz_high", 50))
    bb_set = ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    tint = common.find_integration_for_target(
        ctx, 35000.0, first_tol, gpol_v=1.0, frame_hz=frame_hz, lo_us=500, hi_us=19500)
    tint3 = int(tint["integration_us"])
    gpol_values = [round(0.6 + 0.2 * index, 3) for index in range(13)]
    gpol_rows = common.scan_gpol(ctx, gpol_values, integration_us=tint3, frame_hz=frame_hz)
    gpol_row = common.pick_row(gpol_rows, 35000.0)
    gpol3 = float(gpol_row["gpol_v"])
    gpol_reached = abs(float(gpol_row["mean_dn"]) - 35000.0) <= first_tol
    pictures = {}
    curves = list(gpol_rows)
    for target_dn in (25000.0, 35000.0, 45000.0):
        found = common.find_integration_for_target(
            ctx, target_dn, target_tol, gpol_v=gpol3, frame_hz=frame_hz, lo_us=500, hi_us=19500)
        result = ctx.capture(integration_us=found["integration_us"], frame_hz=frame_hz, gpol_v=gpol3)
        pictures[f"{int(target_dn)}"] = {
            "target_dn": target_dn,
            "tolerance_dn": target_tol,
            "integration_us": int(found["integration_us"]),
            "mean_dn": round(result.mean_dn, 4),
            "reached": bool(found["reached"]),
            "capture": result.to_summary(),
        }
        curves.append({**result.to_summary(), "phase": f"picture_{int(target_dn)}"})
    return {
        "state_commit": {"patch": {"Tint3": tint3, "Gpol3": gpol3, "high_temp_c": target_c}, "record": {"purpose": "p03"}},
        "status": "ok",
        "high_temp_c": target_c,
        "blackbody_set": bb_set,
        "blackbody_clamped": bool(bb_set.get("clamped")),
        "first_target": {"target_dn": 35000.0, "tolerance_dn": first_tol, **tint},
        "Tint3": tint3,
        "gpol_sweep": {"rows": gpol_rows, "selected": gpol_row, "Gpol3": gpol3, "reached": gpol_reached},
        "pictures": pictures,
        "blackbody_stability": bb,
        "note": "某档目标未达到时 reached=false，不得以仿真值冒充实测" if component else None,
        "curves_data": curves,
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
