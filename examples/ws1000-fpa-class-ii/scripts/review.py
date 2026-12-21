"""Class-II FPA summary replay. No device access or product release verdict."""
import csv
import hashlib
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path

GRID = tuple(range(1000, 30001, 500))
TOLERANCE = 500
FIELDS = ("source", "run_id", "device_id", "polarity", "stage", "group",
          "batch_ref", "temp_c", "gpol_mv", "frame_hz", "integration_us",
          "mean_dn", "rms_dn", "frame_count")
IDENTITY = FIELDS[:4]


def parse(rows):
    if not rows:
        raise ValueError("没有输入批次")
    identity = {key: rows[0].get(key) for key in IDENTITY}
    if identity["source"] not in ("synthetic", "replay") or identity["polarity"] not in ("normal", "inverted"):
        raise ValueError("来源或像素极性无效")
    groups = [{"sweep": {}, "search": {}, "verify": {}} for _ in range(2)]
    refs = set()
    off = None
    for line, raw in enumerate(rows, 2):
        if set(raw) != set(FIELDS) or any(not str(v or "").strip() or v != v.strip() for v in raw.values()):
            raise ValueError(f"第 {line} 行字段缺失、多余或有首尾空格")
        if any(raw[k] != identity[k] for k in IDENTITY):
            raise ValueError(f"第 {line} 行器件、运行、来源或极性不匹配")
        ref = raw["batch_ref"]
        if ref in refs:
            raise ValueError(f"第 {line} 行重复使用批次 {ref}")
        refs.add(ref)
        row = dict(raw)
        for key in ("gpol_mv", "frame_hz", "integration_us", "frame_count"):
            row[key] = int(raw[key])
        for key in ("temp_c", "mean_dn", "rms_dn"):
            row[key] = float(raw[key])
            if not math.isfinite(row[key]):
                raise ValueError(f"第 {line} 行 {key} 非有限值")
        hz, tint, mv = row["frame_hz"], row["integration_us"], row["gpol_mv"]
        if not (0 <= row["mean_dn"] <= 65535 and 0 <= row["rms_dn"] <= 65535
                and 0 <= mv <= 3300 and row["frame_count"] >= 2):
            raise ValueError(f"第 {line} 行读数或帧数越界")
        stage = row["stage"]
        if stage == "off":
            if off or row["group"] != "-" or (mv, hz, tint) != (3300, 50, 1000):
                raise ValueError("关断批次须唯一，使用 3300 mV、50 Hz、1000 μs")
            off = row
            continue
        if stage not in ("sweep", "search", "verify") or row["group"] not in ("0", "1"):
            raise ValueError(f"第 {line} 行阶段或工作点不支持")
        group = groups[int(row["group"])]
        if group.setdefault("mv", mv) != mv:
            raise ValueError(f"第 {line} 行同一工作点混入不同 GPOL")
        if stage == "sweep":
            if row["temp_c"] != 70 or hz != 30 or tint not in GRID:
                raise ValueError(f"第 {line} 行不符合 70℃、30 Hz 扫描网格")
        elif row["temp_c"] != 20 or hz not in (50, 20) or not 0 < tint <= {50: 19500, 20: 40000}[hz]:
            raise ValueError(f"第 {line} 行不符合 20℃ 半阱寻点或复测范围")
        key = (hz, tint)
        if key in group[stage]:
            raise ValueError(f"第 {line} 行同阶段重复测点，须先选择复核轮次")
        group[stage][key] = row
    if off is None:
        raise ValueError("缺少独立关断批次，不能以扫描最小值替代")
    if any(len(g["sweep"]) != len(GRID) for g in groups):
        raise ValueError("每档 GPOL 须覆盖全部 59 个积分点")
    if groups[0]["mv"] == groups[1]["mv"]:
        raise ValueError("两个 GPOL 工作点不能相同")
    return identity, off, groups


def review_group(group, cmin, method):
    sweep = [group["sweep"][30, t] for t in GRID]
    rms = [p["rms_dn"] for p in sweep]
    means = [p["mean_dn"] for p in sweep]
    peak = rms.index(max(rms))
    # Align the index with production-v2/cmax_knee.py: right endpoint of the triple.
    differences = [means[i] - 2 * means[i-1] + means[i-2] for i in range(2, len(GRID))]
    knee = differences.index(min(differences)) + 2
    out = {"gpol_mv": group["mv"], "rms_peak_us": GRID[peak], "rms_peak_dn": means[peak],
           "knee_us": GRID[knee], "knee_dn": means[knee], "min_second_diff": min(differences)}
    if method == "rms" and (peak in (0, len(GRID)-1) or rms.count(rms[peak]) != 1):
        return dict(out, status="RMS 峰值不唯一或在边界")
    if method == "knee" and (min(differences) >= 0 or differences.count(min(differences)) != 1):
        return dict(out, status="差分拐点不唯一或无下降")
    selection = sweep[peak if method == "rms" else knee]
    cmax = selection["mean_dn"]
    if cmax <= cmin or cmax >= 65535:
        return dict(out, status="Cmax 无效或已削顶")
    target = (cmin + cmax) / 2
    out.update(target_dn=target, cmax_dn=cmax, cmax_ref=selection["batch_ref"])
    search = group["search"]
    for hz in (50, 20):
        candidates = [p for (rate, _), p in search.items()
                      if rate == hz and abs(p["mean_dn"] - target) <= TOLERANCE]
        if candidates:
            best = min(candidates, key=lambda p: (abs(p["mean_dn"] - target), p["integration_us"]))
            tint = best["integration_us"]
            out.update(hz=hz, tint_us=tint, search_ref=best["batch_ref"], search_dn=best["mean_dn"])
            check = group["verify"].get((hz, tint))
            if not check:
                return dict(out, status="待独立复测")
            error = check["mean_dn"] - target
            out.update(verify_ref=check["batch_ref"], verify_dn=check["mean_dn"], error_dn=error)
            return dict(out, status="复测命中" if abs(error) <= TOLERANCE else "复测超差")
        if hz == 50:
            limit = search.get((50, 19500))
            if not limit:
                return dict(out, status="缺少 50 Hz 上限证据")
            out["limit_ref"] = limit["batch_ref"]
            if any(p["mean_dn"] >= target - TOLERANCE for (rate, _), p in search.items() if rate == 50):
                return dict(out, status="50 Hz 跨过目标，需细扫")
    return dict(out, status="20 Hz 未命中或缺少数据")


def analyze(rows, method):
    if method not in ("rms", "knee"):
        raise ValueError("未选择 Cmax 口径")
    identity, off, groups = parse(rows)
    results = [review_group(g, off["mean_dn"], method) for g in groups]
    curve = []
    for tint in GRID:
        pair = [g["sweep"][30, tint] for g in groups]
        curve.append({"us": tint, "mean0": pair[0]["mean_dn"], "mean1": pair[1]["mean_dn"],
                      "rms0": pair[0]["rms_dn"], "rms1": pair[1]["rms_dn"],
                      "ref0": pair[0]["batch_ref"], "ref1": pair[1]["batch_ref"]})
    return dict(identity, method=method, tolerance_dn=TOLERANCE, shutdown=off,
                cmin_dn=off["mean_dn"], cmin_ref=off["batch_ref"], curve=curve, results=results,
                hit_count=sum(r["status"] == "复测命中" for r in results))


def display(report):
    points = []
    for i, row in enumerate(report["results"]):
        points.append({
            "档位": f"G{i} · {row['gpol_mv']} mV", "峰值 μs": row["rms_peak_us"],
            "拐点 μs": row["knee_us"], "半阱 DN": row.get("target_dn", "—"),
            "帧频 Hz": row.get("hz", "—"), "积分 μs": row.get("tint_us", "—"),
            "误差 DN": row.get("error_dn", "—"), "复核": row["status"],
        })
    label = {"rms": "RMS 峰值", "knee": "二阶差分"}[report["method"]]
    return {"points": points, "curve": report["curve"], "cmin_dn": report["cmin_dn"],
            "cmin_ref": report["cmin_ref"], "hit_count": report["hit_count"],
            "dataset": "合成演示" if report["source"] == "synthetic" else "离线回放",
            "review_id": report["review_id"], "used_method": label,
            "review_status": "两档命中 · 仅供复核" if report["hit_count"] == 2 else "未全部命中 · 查看明细"}


def run(ctx, inputs, params):
    action = params["action"]
    if action == "clear":
        return dict(points=[], curve=[], cmin_dn=None, cmin_ref="", hit_count=None,
                    dataset="", review_id="", used_method="", review_status="未完成复核", saved_path="")
    base = Path(inputs.get("$project_dir") or ".")
    path = base / inputs["csv_path"]
    if path.suffix.lower() != ".csv" or not path.is_file():
        raise ValueError("请选择现有的 CSV 批次汇总文件")
    with path.open("rb") as stream:
        raw = stream.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("汇总文件超过 2 MB，请按单轮拆分")
    method = {"RMS 峰值": "rms", "二阶差分": "knee"}[inputs["method"]]
    digest = hashlib.sha256(method.encode() + b"\0" + raw).hexdigest()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("表头缺失或重复")
    rows = list(reader)
    report = analyze(rows, method)
    report.update(review_id=digest, file=path.name, release_authorized=False)
    if action == "review":
        return display(report)
    if action != "export" or inputs.get("review_id") != digest:
        raise ValueError("文件或口径已改变，请重新复核后导出")
    report["measurements"] = rows
    folder = base / inputs["output_dir"]
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    output = folder / f"class_ii_{now:%Y%m%dT%H%M%S_%fZ}.json"
    report["exported_at"] = now.isoformat()
    with output.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, allow_nan=False)
    return {"saved_path": str(output)}
