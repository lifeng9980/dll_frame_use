"""p05 积分时间扫描：70 °C、30 Hz、按 Gpol0/Gpol1 扫描积分时间，检测饱和拐点并估计半阱。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p05"
TITLE = "积分时间扫描"


def _knee(rows):
    """Return (knee_integration_us, plateau_dn) from a monotonic-with-saturation scan."""
    if not rows:
        return None, None
    means = [float(row["mean_dn"]) for row in rows]
    integrations = [int(row["integration_us"]) for row in rows]
    plateau = max(means)
    if len(rows) < 3:
        return integrations[-1], plateau
    slopes = [(means[i + 1] - means[i]) / max(1, integrations[i + 1] - integrations[i])
              for i in range(len(means) - 1)]
    initial = abs(slopes[0]) if slopes[0] else 1.0
    knee_index = len(integrations) - 1
    for index, slope in enumerate(slopes):
        if abs(slope) < 0.10 * initial:
            knee_index = index
            break
    return integrations[knee_index], plateau


def run(ctx):
    target_c = 70.0
    frame_hz = 30
    gpol0 = float(ctx.state.get("Gpol0", 1.0))
    gpol1 = float(ctx.state.get("Gpol1", round(gpol0 - 0.15, 3)))
    step = 5000 if ctx.fast else 500
    values = common.frange(1000, 30000, step)
    ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    curves = []
    knee_by_gpol = {}
    plateau_by_gpol = {}
    for gpol in (gpol0, gpol1):
        rows = common.scan_integration(ctx, values, gpol_v=gpol, frame_hz=frame_hz)
        for row in rows:
            curves.append({"gpol_v": gpol, **row})
        knee, plateau = _knee(rows)
        knee_by_gpol[str(gpol)] = knee
        plateau_by_gpol[str(gpol)] = plateau
    plateau = max(v for v in plateau_by_gpol.values() if v is not None)
    half_well = round(plateau / 2.0, 3)
    # F04: proposed only; committed with the attempt (see p03).
    return {
        "state_commit": {"patch": {"half_well_dn": half_well, "tint_scan_knees": knee_by_gpol}, "record": {"purpose": "p05"}},
        "status": "ok",
        "blackbody_stability": bb,
        "gpol0": gpol0,
        "gpol1": gpol1,
        "frame_hz": frame_hz,
        "integration_range_us": [values[0], values[-1]],
        "integration_step_us": step,
        "knee_by_gpol": knee_by_gpol,
        "plateau_by_gpol": plateau_by_gpol,
        "half_well_dn": half_well,
        "curves_data": curves,
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
