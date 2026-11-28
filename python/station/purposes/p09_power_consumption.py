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


def _power_sample(reading):
    """Per-reading measured V/I sample, or ``None`` when the reading cannot prove a finite power.

    Only the *measured* ``voltage``/``current`` are accepted: ``set_voltage`` is a setpoint, and a
    ``None``/bool/NaN/inf value is rejected instead of being coerced to ``0.0`` (which would
    understate the power budget).
    """
    if not isinstance(reading, dict):
        return None
    voltage = common.finite_number(reading.get("voltage"))
    current = common.finite_number(reading.get("current"))
    if voltage is None or current is None:
        return None
    return {"voltage_v": round(voltage, 6), "current_a": round(current, 6),
            "power_w": round(voltage * current, 6)}


def _aggregate(samples, readings, label, *, expected_count):
    """Mean/min/max over ALL collected samples (every one of them must be valid)."""
    valid = [sample for sample in samples if sample is not None]
    if len(valid) != int(expected_count) or len(valid) != len(samples):
        bad = [index for index, sample in enumerate(samples) if sample is None]
        raise RuntimeError(
            f"{label} 存在无效电压/电流读数（样本索引 {bad}，有效 {len(valid)}/{len(samples)}），"
            f"拒绝以 0 W 兜底或丢弃样本")
    powers = [sample["power_w"] for sample in valid]
    latest = valid[-1]
    return {
        "power_w": round(sum(powers) / len(powers), 6),
        "aggregation": "mean",
        "min_power_w": round(min(powers), 6),
        "max_power_w": round(max(powers), 6),
        "voltage_v": latest["voltage_v"],
        "current_a": latest["current_a"],
        "latest": dict(latest),
        "samples_used": len(powers),
        "samples_rejected": 0,
        "readings": [dict(item) if isinstance(item, dict) else item for item in readings],
    }


def run(ctx):
    target_c = 20.0
    gpol = float(ctx.state.get("Gpol0", 1.0))
    frame_hz = 50
    tint = int(min(int(ctx.state.get("Tint0", 1000)), 19500))
    ctx.set_blackbody(target_c)
    bb = ctx.wait_blackbody(target_c, timeout_s=600.0 if not ctx.fast else 5.0)
    capture = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
    samples = 1 if ctx.fast else 3
    detector_readings, cooler_readings = [], []
    detector_samples, cooler_samples, total_w = [], [], []
    for index in range(samples):
        detector = ctx.power("detector_power")
        cooler = ctx.power("cooler_power")
        detector_readings.append(detector)
        cooler_readings.append(cooler)
        detector_sample = _power_sample(detector)
        cooler_sample = _power_sample(cooler)
        # Every collected pair must be valid: detector/cooler/total must aggregate the exact same
        # population, otherwise "mean" would silently describe three different sample sets.
        if detector_sample is None:
            raise RuntimeError(f"detector_power 第 {index + 1} 次读数缺少有限实测电压/电流: {detector!r}")
        if cooler_sample is None:
            raise RuntimeError(f"cooler_power 第 {index + 1} 次读数缺少有限实测电压/电流: {cooler!r}")
        detector_samples.append(detector_sample)
        cooler_samples.append(cooler_sample)
        total_w.append(round(detector_sample["power_w"] + cooler_sample["power_w"], 6))
    det = _aggregate(detector_samples, detector_readings, "测试板功耗", expected_count=samples)
    cool = _aggregate(cooler_samples, cooler_readings, "制冷机功耗", expected_count=samples)
    if len(total_w) != samples:
        raise RuntimeError(f"总功耗样本数与采集样本数不一致: {len(total_w)} != {samples}")
    return {
        "status": "ok",
        "blackbody_stability": bb,
        "capture": capture.to_summary(),
        "integration_us": tint,
        "frame_hz": frame_hz,
        "gpol_v": gpol,
        "samples": samples,
        "detector_power": det,
        "cooler_power": cool,
        "total_power_w": round(sum(total_w) / len(total_w), 6),
        "total_power": {
            "power_w": round(sum(total_w) / len(total_w), 6),
            "aggregation": "mean",
            "min_power_w": round(min(total_w), 6),
            "max_power_w": round(max(total_w), 6),
            "samples_used": len(total_w),
            "samples": total_w,
        },
        "note": "功耗按实测 V*I 计算，采样时刻与图像采集同工况；power_w 为全部有效样本均值",
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
