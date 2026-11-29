"""p04 Gpol 测试：70 °C、预设 Gpol=0.8 V，寻 30000±500 的积分时间后扫 Gpol 得 Gpol0/Gpol1。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p04"
TITLE = "Gpol 测试"


def run(ctx):
    target_c = 70.0
    preset_gpol = float(ctx.state.get("Gpol_preset", 0.8))
    target_dn, tolerance_dn = 30000.0, 500.0
    frame_hz = int(ctx.state.get("Hz_gpol", 50))
    ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    found = common.find_integration_for_target(
        ctx, target_dn, tolerance_dn, gpol_v=preset_gpol, frame_hz=frame_hz,
        lo_us=500, hi_us=19500)
    integration_us = int(found["integration_us"])
    gpol_values = [round(0.4 + 0.1 * index, 3) for index in range(27)]
    rows = common.scan_gpol(ctx, gpol_values, integration_us=integration_us, frame_hz=frame_hz)
    row = common.pick_row(rows, target_dn)
    gpol0 = float(row["gpol_v"])
    gpol1 = round(gpol0 - 0.15, 3)
    reached = abs(float(row["mean_dn"]) - target_dn) <= tolerance_dn
    return {
        "state_commit": {"patch": {"Gpol0": gpol0, "Gpol1": gpol1, "Tint_gpol": integration_us}, "record": {"purpose": "p04"}},
        "status": "ok",
        "blackbody_c": target_c,
        "blackbody_stability": bb,
        "preset_gpol_v": preset_gpol,
        "integration_search": {**found, "integration_us": integration_us},
        "gpol_sweep": {"rows": rows, "selected": row, "Gpol0": gpol0, "Gpol1": gpol1, "reached": reached},
        "curves_data": rows,
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
