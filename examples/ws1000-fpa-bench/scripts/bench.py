"""环境扫描的整数工作点校验和本轮统计。"""
import math


def integer(inputs, key, minimum, maximum):
    value = float(inputs[key])
    if not value.is_integer() or not minimum <= value <= maximum:
        raise ValueError(f"{key} 须为 {minimum} 到 {maximum} 的整数")
    return int(value)


def run(ctx, inputs, params):
    action = params["action"]
    if action == "append":
        point = {
            "gpol_v": inputs["gpol_applied_v"],
            "integration_us": inputs["applied_integration_us"],
            "frame_hz": inputs["applied_frame_hz"],
        }
        for key in ("mean_dn", "p05_dn", "p95_dn", "rms_mean_dn"):
            value = float(inputs[key])
            if not math.isfinite(value):
                raise ValueError(f"无效测量值 {key}")
            point[key] = round(value, 3)
        rows = [*inputs["gpol_points"], point]
        return {"gpol_points": rows, "scan_count": len(rows)}

    hz = integer(inputs, "cmax_frame_hz", 1, 100)
    tint = integer(inputs, "gpol_tint_us", 100, 19500)
    if tint * hz > 1_000_000:
        raise ValueError("积分时间超过帧周期，请降低帧频或缩短积分时间")
    voltage = integer(inputs, "gpol_mv", 2200, 2600)
    if action == "prepare":
        return {"work_v": voltage / 1000}
    if action != "scan":
        raise ValueError(f"未知操作 {action}")
    integer(inputs, "scan_frames", 2, 500)
    start = integer(inputs, "start_mv", 2200, 2600)
    stop = integer(inputs, "stop_mv", 2200, 2600)
    step = integer(inputs, "step_mv", 10, 400)
    if start >= stop or (stop - start) % step:
        raise ValueError("终点须高于起点，且范围须能被步长整除")
    sweep = [mv / 1000 for mv in range(start, stop + 1, step)]
    return {
        "work_v": voltage / 1000,
        "sweep": sweep,
        "total_points": len(sweep),
        "scan_count": 0,
        "gpol_points": [],
    }
