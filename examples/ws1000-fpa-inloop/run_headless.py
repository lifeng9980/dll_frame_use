"""已供电工位的单点 FX3 环境诊断。"""
import argparse
import csv
from html import escape
import os
from pathlib import Path

import numpy as np

from ir_test_designer.core.project import load_project
from ir_test_runner.direct_hardware import (
    DirectHardwareSession,
    _power_link,
    _validate_detector_power_binding,
    _validate_power_roles,
    create_runner_registry,
)
from ir_test_runner.drift_metrics import compute_noise3d_dn
from ir_test_runner.engine import RunnerEngine, RunnerState
from ir_test_runner.instrument_modules import resolve_raw_frames


PROJECT = Path(__file__).resolve().parent
SCOPE = "单点环境等效诊断，黑体 27.5 °C 为仿真标签，无真实双温 NUC、无 GJB 掩膜，不作产品放行。"
OUTPUTS = ("selection.csv", "summary.csv", "report.html")


def validate_recipe(project):
    expected = {
        "flow_inloop": [
            ("cooler", "power.read", {"resource_id": "res_cooler_power"}),
            ("detector", "power.read", {"resource_id": "res_detector_power"}),
            ("init", "detector.init", {"resource_id": "res_detector", "integration_us": 5000, "frame_hz": 50}),
            ("gpol", "detector.set_gpol", {"voltage_v": 2.4}),
            ("open", "capture.open", {"resource_id": "res_fx3"}),
        ],
        "flow_org": [
            ("org", "capture.acquire_batch", {"resource_id": "res_fx3", "frames": 100, "discard": 3, "timeout_ms": 45000}),
        ],
        "flow_flicker": [
            ("acquire", "capture.acquire_batch", {"resource_id": "res_fx3", "frames": 500, "discard": 12, "timeout_ms": 45000}),
        ],
    }
    roles = {
        "res_cooler_power": ("power_supply", "cooler_power"),
        "res_detector_power": ("power_supply", "detector_power"),
        "res_detector": ("detector", "detector_ctrl"),
        "res_fx3": ("camera", "capture_source"),
    }
    if [flow.id for flow in project.flows] != list(expected):
        raise ValueError("单点诊断流程列表已变更")
    for flow in project.flows:
        if [(n.id, n.module_id, n.params) for n in flow.nodes] != expected[flow.id]:
            raise ValueError(f"{flow.id} 节点或固定参数已变更")
        for node in flow.nodes:
            if node.children or node.execution != "on_prev_success" or node.result != "self":
                raise ValueError(f"{node.id} 执行条件已变更")
    if len(project.resources) != len(roles) or {r.id: (r.kind, r.role) for r in project.resources} != roles:
        raise ValueError("工位资源用途已变更")


def flicker_rows(frames):
    if frames.ndim != 3 or len(frames) != 500 or frames.dtype != np.uint16:
        raise ValueError("闪元需要 500 帧 uint16 图像")
    # B 用百分之一 DN 表示。比较时乘以像元总数，避免浮点误差把等于 70 DN 算为超限。
    b_sum = frames[:100].sum(axis=0, dtype=np.int64)
    pixels = b_sum.size
    rows = []
    for start in range(100, 500, 100):
        group = frames[start:start + 100]
        counts = np.zeros(b_sum.shape, dtype=np.uint8)
        for frame in group:
            corrected = frame.astype(np.int64) * 100 - b_sum
            counts += np.abs(corrected * pixels - corrected.sum()) > 7000 * pixels
        count = int(np.count_nonzero(counts > 15))
        rows.append({
            "first_frame": start + 1,
            "last_frame": start + 100,
            "org_mean_dn": float(group.mean()),
            "temporal_rms_dn": float(group.std(axis=0).mean()),
            "flicker_count": count,
            "pixels": pixels,
            "flicker_percent": 100 * count / pixels,
            "scope": SCOPE,
        })
    return rows


def validate_station(session):
    detector = session.station.get("detector", {})
    steps = detector.get("steps")
    if "steps" in detector and (not isinstance(steps, list) or "timing" not in steps):
        raise ValueError("探测器初始化缺少 timing 步骤")
    _validate_detector_power_binding(session.station)
    devices = {}
    roles = {}
    for role in ("cooler", "detector"):
        target = session._resolve_power_target({"resource_id": f"res_{role}_power"})
        config = target["config"]
        link = config.get("connection", {})
        # 同一台电源可有多个设备别名，按实际连接标识和通道检查冲突。
        if target["kind"] in {"it6332a", "udp6730"}:
            link = _power_link(target["kind"], link)
            address = link.get("port") or link.get("visa_resource")
        else:
            address = link.get("driver_config", {}).get("serial")
        if not address:
            raise ValueError(f"{role} 缺少电源连接标识")
        key = str(address).strip().casefold()
        devices[key] = config
        roles[role] = {"device_id": key, "channel": target["channel"]}
    _validate_power_roles(roles, devices)


def guarded_handler(module, handler):
    def checked(ctx, params):
        result = handler(ctx, params)
        if module == "power.read" and result.get("output_enabled") is not True:
            raise RuntimeError(f"{params['resource_id']} 未确认上电")
        if module.startswith("detector."):
            if result.get("mode") != "hardware" or result.get("ack_ok") is not True:
                raise RuntimeError(f"{module} 缺少实机 ACK")
        if module == "detector.init":
            if ("timing" not in result.get("steps", []) or not result.get("writes")
                    or result.get("integration_us") != 5000 or result.get("frame_hz") != 50):
                raise RuntimeError("探测器初始化未确认 5000 μs / 50 Hz 时序下发")
        if module == "capture.open" and (result.get("backend") != "fx3" or result.get("valid_bits") != 16):
            raise RuntimeError("未打开 16 位 FX3")
        return result

    return checked


def measure(session):
    capture = session.station.get("capture", {})
    if not session.has_hardware or not session.pixels_inverted or capture.get("valid_bits", 16) != 16:
        raise RuntimeError("需要实机工位与 16 位反向配置")
    if capture.get("replay_dir") or os.getenv("IR_RAW_REPLAY_DIR"):
        raise RuntimeError("实机在环禁止 RAW 回放")
    shape = (int(capture.get("height", 512)), int(capture.get("width", 640)))
    project = load_project(PROJECT)
    validate_recipe(project)
    validate_station(session)
    allowed = {node.module_id for flow in project.flows for node in flow.nodes}
    handlers = session.handlers()
    engine = RunnerEngine(
        registry=create_runner_registry(),
        handlers={key: guarded_handler(key, handlers[key]) for key in allowed},
    )

    def execute(flow_id):
        report = engine.run(project, flow_id=flow_id)
        if report.state != RunnerState.COMPLETED:
            raise RuntimeError(report.error or f"{flow_id} 未完成")
        return {step.node_id: step.outputs for step in report.trace}

    def acquire(flow, node, count, discard):
        info = execute(flow)[node]
        if (info.get("source") != "fx3" or info.get("pixel_inverted") is not True
                or info.get("discarded") != discard or not info.get("batch_ref")):
            raise RuntimeError("采集来源、反向标志、丢帧数或批次引用不符")
        frames, source = resolve_raw_frames(session, {"batch_ref": info["batch_ref"]})
        if source != "batch" or frames.dtype != np.uint16 or frames.shape != (count, *shape):
            raise RuntimeError(f"FX3 期望 {count} 帧 {shape} uint16，实际 {frames.shape} {frames.dtype}")
        return frames

    ready = execute("flow_inloop")
    candidates = []
    selection = []
    for number in range(1, 11):
        frames = acquire("flow_org", "org", 100, 3)
        candidates.append(frames)
        selection.append({
            "batch": number,
            "org_mean_dn": float(frames.mean()),
            "temporal_rms_dn": float(frames.std(axis=0).mean()),
            "selected": False,
        })
    chosen = sorted(selection, key=lambda row: row["temporal_rms_dn"])[4]
    chosen["selected"] = True
    representative = candidates[chosen["batch"] - 1]
    del candidates, frames
    noise = compute_noise3d_dn(representative, None, *shape, compute_mode=0)["scalars"]
    del representative
    summary = flicker_rows(acquire("flow_flicker", "acquire", 500, 12))
    return ready, selection, noise, summary


def write_report(output, ready, selection, noise, summary):
    for name, rows in (("selection.csv", selection), ("summary.csv", summary)):
        with (output / name).open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)

    results = []
    for key, label in (("cooler", "制冷机"), ("detector", "探测器")):
        power = ready[key]
        reading = f"{power['voltage_v']} V / {power['current_a']} A"
        results.append((label + "电源", "已上电", reading, "已开启", f"只读通道 {power['channel']}"))
    init = ready["init"]
    point = f"{ready['gpol']['voltage_v']:.2f} V / {init['integration_us']} μs / {init['frame_hz']} Hz"
    results.extend([
        ("工作点", "2.40 V / 5000 μs / 50 Hz", point, "ACK", "下发值，FX3 16 位反向"),
        ("黑体", "27.5 °C 仿真", "—", "跳过", "环境背景，无温度实测"),
        ("双温 NUC 与 GJB 掩膜", "—", "—", "跳过", "全阵列统计"),
    ])
    for row in selection:
        measured = f"{row['org_mean_dn']:.4f} / {row['temporal_rms_dn']:.6f} DN"
        results.append((f"候选批 {row['batch']}", "丢 3 采 100", measured,
                        "代表批" if row["selected"] else "记录", "ORG 均值 / 时域 RMS 均值"))
    for key, value in noise.items():
        if key.startswith("DELTA_"):
            results.append(("三维噪声 " + key, "代表批 ORG", f"{value:.6f} DN", "记录", "全阵列"))
    for row in summary:
        measured = f"{row['flicker_count']} / {row['pixels']} ({row['flicker_percent']:.6f}%)"
        note = f"ORG 均值 {row['org_mean_dn']:.4f} DN，时域 RMS {row['temporal_rms_dn']:.6f} DN"
        results.append((f"闪元 {row['first_frame']}–{row['last_frame']} 帧", ">70 DN 且 >15 次",
                        measured, "记录", note))

    body = "".join(
        "<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>"
        for row in results
    )
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>FPA 单点环境诊断</title><style>
body{{font:15px system-ui;margin:2rem;color:#17324d}}table{{border-collapse:collapse;width:100%}}
th,td{{padding:.55rem;text-align:left;border:1px solid #cfdae5}}th{{background:#17324d;color:white}}
tr:nth-child(even){{background:#f0f6fa}}</style>
<h1>FPA 单点环境诊断</h1><p>{SCOPE}</p>
<p>十批按逐像元时域总体标准差的均值升序排列，同值按采集顺序，选第 5 批。</p>
<p>独立丢 12 采 500，前 100 帧逐像元均值作 B，K=1。后四组分别统计校正后偏离当帧空间均值的绝对值。</p>
<table><thead><tr><th>测试项目</th><th>设定值</th><th>实测值</th><th>判定</th><th>说明</th></tr></thead>
<tbody>{body}</tbody></table></html>"""
    with (output / "report.html").open("x", encoding="utf-8") as stream:
        stream.write(html)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", required=True)
    parser.add_argument("--station", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    for name in OUTPUTS:
        if (args.output / name).exists():
            raise FileExistsError(f"已有 {name}，请使用新输出目录")
    session = DirectHardwareSession(args.station, simulation=False)
    try:
        result = measure(session)
    finally:
        session.close()
        session.reset_runtime_state()
    write_report(args.output, *result)
    print(args.output / "report.html")


if __name__ == "__main__":
    main()
