"""p13 停机：黑体设回 20 °C（不等待达稳）→ 关串口/FX3 → 先关探测器电源后关制冷机并验电流。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p13"
TITLE = "停机"


def run(ctx):
    standby_c = float(ctx.state.get("standby_c", 20.0))
    reading = ctx.set_blackbody(standby_c)
    ctx.close_detector()
    return {
        "status": "ok",
        "standby_c": standby_c,
        "blackbody_set": reading,
        "note": "按流程表不等待黑体达稳；断电顺序由 power_cycle_audit 记录（先探测器后制冷机）",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv, power_off_only=True)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
