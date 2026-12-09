"""CLI entry point for ir_test_runner (--smoke / --headless / --gui)."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import Any

from ir_test_runner.engine import RunnerEngine, RunnerState
from ir_test_runner.snapshot import load_snapshot


# Keep launched windows alive for the whole QApplication lifetime.
_GUI_WINDOWS: list[Any] = []


def _launch_gui(project_dir: Path | None) -> int:
    """Open the WS-1000 style runner window for ``project_dir`` (default project when None)."""
    from PySide6.QtWidgets import QApplication

    from ir_test_designer.core.project import load_project, new_default_project
    from ir_test_runner.ws_runner_window import WsRunnerWindow

    app = QApplication.instance() or QApplication([])
    project = load_project(project_dir) if project_dir is not None else new_default_project()
    # Forward the on-disk directory so project scripts get a real ``__file__`` and exports
    # land in ``<project_dir>/output/`` instead of the launch cwd.
    window = WsRunnerWindow(project, project_dir=project_dir)
    _GUI_WINDOWS.append(window)
    window.show()
    return int(app.exec())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ir_test_runner")
    parser.add_argument("--smoke", action="store_true", help="Run minimal startup check and exit")
    parser.add_argument("--headless", type=Path, default=None, help="Run a project directory headlessly")
    parser.add_argument("--flow", type=str, default=None, help="Target flow_id to execute")
    parser.add_argument(
        "--gui",
        nargs="?",
        const=Path("."),
        default=None,
        type=Path,
        metavar="PROJECT_DIR",
        help="Launch the WS-1000 style runner window (optionally for a project directory)",
    )
    args = parser.parse_args(argv)

    if args.smoke:
        return 0

    if args.gui is not None:
        try:
            return _launch_gui(args.gui)
        except Exception as exc:
            print(f"ir_test_runner: 无法启动运行器界面: {exc}", file=sys.stderr)
            return 1

    if args.headless is not None:
        snap = load_snapshot(args.headless)
        # Anchor the engine to the project directory so scripts get ``__file__`` /
        # ``$project_dir`` and relative exports never resolve against the launch cwd.
        report = RunnerEngine(project_dir=args.headless).run(snap, flow_id=args.flow)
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

    print("ir_test_runner: use --gui [project_dir], --headless <project_dir> or --smoke.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
