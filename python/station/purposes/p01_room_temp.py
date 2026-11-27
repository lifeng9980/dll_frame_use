"""p01 室温测试：20 °C、Gpol=1.0 V、50 Hz、1000 µs，采图统计均值/RMS 供人工判定。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p01"
TITLE = "室温测试"


def run(ctx):
    target_c = 20.0
    gpol_v = float(ctx.state.get("Gpol_room", 1.0))
    integration_us = int(ctx.state.get("Tint_room", 1000))
    frame_hz = int(ctx.state.get("Hz_room", 50))
    ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    result = ctx.capture(integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol_v)
    summary = {
        "status": "ok",
        "blackbody_c": target_c,
        "blackbody_stability": bb,
        "capture": result.to_summary(),
        "manual_review": {"required": True, "decision": None, "operator": None,
                          "note": "室内图像与 RMS 由操作员目视判定后填写"},
    }
    return summary


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
