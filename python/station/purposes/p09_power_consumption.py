"""p09 功耗计算：20 °C、Gpol0、50 Hz、min(Tint0,19500) µs，计算测试板/制冷机/总功耗。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

PURPOSE_ID = "p09"
TITLE = "功耗计算"


def _power_w(reading):
    voltage = float(reading.get("voltage") or reading.get("set_voltage") or 0.0)
    current = float(reading.get("current") or 0.0)
    return round(voltage * current, 6), {"voltage_v": round(voltage, 6), "current_a": round(current, 6)}


def run(ctx):
    target_c = 20.0
    gpol = float(ctx.state.get("Gpol0", 1.0))
    frame_hz = 50
    tint = int(min(int(ctx.state.get("Tint0", 1000)), 19500))
    ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    capture = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
    samples = 1 if ctx.fast else 3
    detector_power, cooler_power = [], []
    for _ in range(samples):
        detector_power.append(ctx.power("detector_power"))
        cooler_power.append(ctx.power("cooler_power"))
    det_w, det_detail = _power_w(detector_power[-1])
    cool_w, cool_detail = _power_w(cooler_power[-1])
    return {
        "status": "ok",
        "blackbody_stability": bb,
        "capture": capture.to_summary(),
        "integration_us": tint,
        "frame_hz": frame_hz,
        "gpol_v": gpol,
        "samples": samples,
        "detector_power": {**det_detail, "power_w": det_w, "readings": detector_power},
        "cooler_power": {**cool_detail, "power_w": cool_w, "readings": cooler_power},
        "total_power_w": round(det_w + cool_w, 6),
        "note": "功耗按 V*I 计算，采样时刻与图像采集同工况",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
