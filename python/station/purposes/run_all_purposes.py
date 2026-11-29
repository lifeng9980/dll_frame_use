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
    parser.add_argument("--target", choices=common.TARGETS, default="sim-fpa",
                        help="live/hil/sim-fpa（hil = 真实台架 + 进程内仿真黑体，产物记为 HIL）")
    parser.add_argument("--profile", choices=("FPA", "component"), default="FPA")
    parser.add_argument("--dut-id", default=None,
                        help="本次运行的被测样件身份（透传给每条目的；换同型号样件必填）")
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


def main(argv=None, *, cancel_event=None, station=None):
    """Run the selected purposes in sequence.

    ``cancel_event`` is checked between purposes and propagated into each child purpose via
    :func:`purposes.common.cancel_scope`, so a suite cancellation still performs every strict
    safe power-off.  A cancelled suite writes ``status="cancelled"`` to ``suite_summary.json``.

    ``station`` is published through :func:`purposes.common.station_scope`, so every child purpose
    reuses that authoritative ``Station`` (GUI session with its ownership/isolation/Hub leases)
    instead of opening a second one.  A failed safe power-off always wins over a cancellation:
    the suite then reports ``status="error"`` with ``cleanup_error`` and re-raises.
    """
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
    cancelled = False
    failure = None
    for pid, module_name, title, _temp in selected:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            print(f"[suite] cancelled before {pid}", flush=True)
            break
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
        if args.dut_id:
            child_argv.extend(["--dut-id", str(args.dut_id)])
        if args.use_hub:
            child_argv.append("--use-hub")
        if args.fast:
            child_argv.append("--fast")
        if args.skip:
            child_argv.append("--skip")
        if args.discard is not None:
            child_argv.extend(["--discard", str(args.discard)])
        print(f"[suite] {pid} {title} ...", flush=True)
        try:
            with common.cancel_scope(cancel_event), common.station_scope(station):
                summary = module.main(child_argv)
        except common.PurposeCancelledError as exc:
            cleanup_error = getattr(exc, "cleanup_error", None)
            child_summary = getattr(exc, "summary", None) or {}
            if cleanup_error or child_summary.get("status") == "error":
                # Cleanup failure has precedence: this is a hard error, never a quiet cancel.
                failure = exc
                entry = {
                    "purpose_id": pid,
                    "title": title,
                    "status": "error",
                    "error": cleanup_error or str(exc),
                    "artifacts": str(out_dir / pid),
                }
                if cleanup_error:
                    entry["cleanup_error"] = cleanup_error
                results.append(entry)
                print(f"[suite] error during {pid}: {cleanup_error or exc}", flush=True)
            else:
                cancelled = True
                results.append({
                    "purpose_id": pid,
                    "title": title,
                    "status": "cancelled",
                    "artifacts": str(out_dir / pid),
                })
                print(f"[suite] cancelled during {pid}", flush=True)
            break
        except Exception as exc:
            # Any other failure (including a safe-off error raised after a cancel) is fatal.
            failure = exc
            cleanup_error = getattr(exc, "cleanup_error", None)
            entry = {
                "purpose_id": pid,
                "title": title,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "artifacts": str(out_dir / pid),
            }
            if cleanup_error:
                # Preserved on the re-raised exception and in suite_summary.json.
                entry["cleanup_error"] = cleanup_error
            results.append(entry)
            print(f"[suite] error during {pid}: {exc}", flush=True)
            break
        results.append({
            "purpose_id": pid,
            "title": title,
            "status": summary.get("status"),
            "measurement_class": (summary.get("meta") or {}).get("measurement_class"),
            "blackbody_source": (summary.get("meta") or {}).get("blackbody_source"),
            "artifacts": summary.get("_artifacts_dir"),
        })
    suite = {
        "meta": {
            "target": args.target,
            "profile": args.profile,
            "fast_mode": bool(args.fast),
            "use_hub": bool(args.use_hub),
            "dut_id": args.dut_id,
            "cycle_each": True,
            "cancelled": bool(cancelled),
            "state_file": str(state_file),
            "started_utc": common.utc_now(),
        },
        "purposes": results,
        "status": ("error" if failure is not None else
                   "cancelled" if cancelled else
                   "ok" if all(item["status"] in ("ok", "skipped") for item in results) else "error"),
    }
    path = out_dir / "suite_summary.json"
    path.write_text(json.dumps(suite, indent=2, ensure_ascii=False), encoding="utf-8")
    lines = ["# 二类生产测试流程套件报告", "",
             f"- target: `{suite['meta']['target']}` / profile: `{suite['meta']['profile']}`"
             f" / fast: `{suite['meta']['fast_mode']}`",
             f"- status: `{suite['status']}`", "",
             "| 目的 | 标题 | 状态 | 测量来源 | 产物 |", "|---|---|---|---|---|"]
    for item in results:
        lines.append(f"| {item['purpose_id']} | {item['title']} | {item['status']} | "
                     f"{item.get('measurement_class') or '-'} | `{item['artifacts']}` |")
    (out_dir / "suite_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[suite] {suite['status']} -> {path}", flush=True)
    if failure is not None:
        # Propagate so the GUI/CLI alerts loudly instead of reporting a quiet cancel.
        raise failure
    return suite


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
