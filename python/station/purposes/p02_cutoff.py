"""p02 关断测试：制冷期测试板保电关断，按 DMM 准则监测达稳后上电、初始化并采图。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p02"
TITLE = "关断测试"


def run(ctx):
    setpoint_c = float(ctx.state.get("cutoff_setpoint_c", 120.0 if ctx.options.profile == "FPA" else 20.0))
    gpol_v = float(ctx.state.get("Gpol_cutoff", 3.3))
    integration_us = int(ctx.state.get("Tint_cutoff", 1000))
    frame_hz = int(ctx.state.get("Hz_cutoff", 50))
    bb_set = ctx.set_blackbody(setpoint_c)
    if ctx.fast:
        dmm_timeout = float(ctx.state.get("dmm_timeout_fast_s", 5.0))
    else:
        dmm_timeout = 600.0 if ctx.options.profile == "FPA" else 300.0
    dmm = ctx.wait_dmm_stable(timeout_s=dmm_timeout, alarm_on_timeout=ctx.fast)
    ctx.check_cancelled()
    common.safe_power_on(ctx, "detector_power", threshold=common.POWER_ON_I_DETECTOR_A,
                         wait_s=0.0, retries=common.POWER_ON_RETRIES, audit=ctx.audit)
    boot_wait = float(ctx.config.get("detector_boot_wait_sec", 0) or 0)
    if boot_wait > 0:
        ctx.log(f"[p02] 探测器上电启动等待 {boot_wait}s")
        # Cancellable boot wait: a cancel must not be stuck behind time.sleep().
        ctx.wait_interval(boot_wait)
    ctx.check_cancelled()
    ctx.initialize()
    result = ctx.capture(integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol_v)
    cutoff = result.to_summary()
    cutoff["rms_in_6_8_counts"] = 6.0 < result.spatial_rms_dn <= 8.0
    return {
        "status": "ok",
        "cutoff_setpoint_c": setpoint_c,
        "blackbody_set": bb_set,
        "blackbody_clamped": bool(bb_set.get("clamped")),
        "dmm_stability": dmm,
        "dmm_alarm": bool(dmm.get("alarm")),
        "capture": cutoff,
        "manual_review": {"required": True, "decision": None, "operator": None,
                          "note": "IMG 坐标与 RMS 坐标（6,8] count 由操作员判定后填写"},
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv, skip_detector_on_initially=True)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
