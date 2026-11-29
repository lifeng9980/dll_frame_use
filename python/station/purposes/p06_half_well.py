"""p06 半阱查找：20 °C、Gpol0/Gpol1，优先 50 Hz（≤19500 µs），必要时切 20 Hz（≤40000 µs）二分。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p06"
TITLE = "半阱查找"


def run(ctx):
    target_c = 20.0
    half_well = float(ctx.state.get("half_well_dn", 30000.0))
    gpol0 = float(ctx.state.get("Gpol0", 1.0))
    gpol1 = float(ctx.state.get("Gpol1", round(gpol0 - 0.15, 3)))
    tolerance_dn = 500.0
    ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    results = {}
    tint_state = {}
    for role, gpol, key in (("Gpol0", gpol0, "Tint0"), ("Gpol1", gpol1, "Tint1")):
        attempt_50 = common.find_integration_for_target(
            ctx, half_well, tolerance_dn, gpol_v=gpol, frame_hz=50, lo_us=200, hi_us=19500)
        chosen = {**attempt_50, "frame_hz": 50}
        if not attempt_50["reached"]:
            attempt_20 = common.find_integration_for_target(
                ctx, half_well, tolerance_dn, gpol_v=gpol, frame_hz=20, lo_us=200, hi_us=40000)
            chosen = {**attempt_20, "frame_hz": 20, "fallback_from_hz": 50}
        results[role] = {"gpol_v": gpol, "half_well_dn": half_well, **chosen}
        tint_state[key] = int(chosen["integration_us"])
        if not chosen["reached"]:
            tint_state[key + "_reached"] = False
    return {
        "state_commit": {"patch": dict(tint_state), "record": {"purpose": "p06"}},
        "status": "ok",
        "blackbody_stability": bb,
        "half_well_dn": half_well,
        "tolerance_dn": tolerance_dn,
        "results": results,
        "Tint0": tint_state.get("Tint0"),
        "Tint1": tint_state.get("Tint1"),
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
