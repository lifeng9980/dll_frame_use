"""run_all_purposes: 串联执行 13 个测试目的（每条仍走独立上下电循环）并汇总套件报告。"""
try:
    from purposes import PURPOSES, PURPOSE_IDS, purpose_module
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import PURPOSES, PURPOSE_IDS, purpose_module
    from purposes import common

import argparse
import json
from pathlib import Path


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Run the 13 production-test purposes in sequence")
    parser.add_argument("--only", default="", help="逗号分隔的目的编号，如 01,02,10")
    parser.add_argument("--cycle-each", action="store_true", help="每条独立上下电循环（默认行为，保留兼容）")
    parser.add_argument("--target", choices=("live", "sim-fpa"), default="sim-fpa")
    parser.add_argument("--profile", choices=("FPA", "component"), default="FPA")
    parser.add_argument("--out-dir", default="runs/purposes")
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--use-hub", action="store_true")
    parser.add_argument("--control-port", type=int, default=29101)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--skip", action="store_true")
    parser.add_argument("--frames", type=int, default=0)
    parser.add_argument("--discard", type=int, default=None)
    parser.add_argument("--power-wait-s", type=float, default=common.COOLER_ON_WAIT_S)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    wanted = set()
    for part in args.only.split(","):
        token = part.strip().lower()
        if not token:
            continue
        token = token.lstrip("p")
        wanted.add(token.zfill(2))
    selected = [item for item in PURPOSES if not wanted or item[0][1:] in wanted]
    if not selected:
        raise SystemExit(f"--only 未匹配任何目的；可用: {', '.join(PURPOSE_IDS)}")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_file = args.state_file or str(out_dir / "state.json")
    results = []
    for pid, module_name, title, _temp in selected:
        module = purpose_module(pid)
        child_argv = [
            "--target", args.target,
            "--profile", args.profile,
            "--out-dir", str(out_dir),
            "--state-file", str(state_file),
            "--control-port", str(args.control_port),
            "--power-wait-s", str(args.power_wait_s),
            "--frames", str(args.frames),
        ]
        if args.use_hub:
            child_argv.append("--use-hub")
        if args.fast:
            child_argv.append("--fast")
        if args.skip:
            child_argv.append("--skip")
        if args.discard is not None:
            child_argv.extend(["--discard", str(args.discard)])
        print(f"[suite] {pid} {title} ...", flush=True)
        summary = module.main(child_argv)
        results.append({
            "purpose_id": pid,
            "title": title,
            "status": summary.get("status"),
            "artifacts": summary.get("_artifacts_dir"),
        })
    suite = {
        "meta": {
            "target": args.target,
            "profile": args.profile,
            "fast_mode": bool(args.fast),
            "use_hub": bool(args.use_hub),
            "cycle_each": True,
            "state_file": str(state_file),
            "started_utc": common.utc_now(),
        },
        "purposes": results,
        "status": "ok" if all(item["status"] in ("ok", "skipped") for item in results) else "error",
    }
    path = out_dir / "suite_summary.json"
    path.write_text(json.dumps(suite, indent=2, ensure_ascii=False), encoding="utf-8")
    lines = ["# 二类生产测试流程套件报告", "",
             f"- target: `{suite['meta']['target']}` / profile: `{suite['meta']['profile']}`"
             f" / fast: `{suite['meta']['fast_mode']}`",
             f"- status: `{suite['status']}`", "",
             "| 目的 | 标题 | 状态 | 产物 |", "|---|---|---|---|"]
    for item in results:
        lines.append(f"| {item['purpose_id']} | {item['title']} | {item['status']} | `{item['artifacts']}` |")
    (out_dir / "suite_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[suite] {suite['status']} -> {path}", flush=True)
    return suite


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
