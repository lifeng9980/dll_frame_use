"""CLI entry point for ir_test_runner (--smoke and --headless)."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from ir_test_runner.engine import RunnerEngine, RunnerState
from ir_test_runner.snapshot import load_snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ir_test_runner")
    parser.add_argument("--smoke", action="store_true", help="Run minimal startup check and exit")
    parser.add_argument("--headless", type=Path, default=None, help="Run a project directory headlessly")
    parser.add_argument("--flow", type=str, default=None, help="Target flow_id to execute")
    args = parser.parse_args(argv)

    if args.smoke:
        return 0

    if args.headless is not None:
        snap = load_snapshot(args.headless)
        report = RunnerEngine().run(snap, flow_id=args.flow)
        payload = {
            "run_id": report.run_id,
            "flow_id": report.flow_id,
            "state": report.state.value,
            "error": report.error,
            "trace_count": len(report.trace),
            "trace": [asdict(t) for t in report.trace],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if report.state == RunnerState.COMPLETED else 1

    print("ir_test_runner: use --headless <project_dir> or --smoke.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
