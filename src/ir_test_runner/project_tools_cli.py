"""Zero-Qt CLI over :mod:`ir_test_runner.project_tools` — inspect, validate, preview.

Usage::

    python -m ir_test_runner.project_tools_cli inspect  <project_dir>
    python -m ir_test_runner.project_tools_cli validate <project_dir>
    python -m ir_test_runner.project_tools_cli preview  <project_dir> --out out.png [--page 0] [--dark]
        [--sample-vars-json '{...}' | --sample-vars-stdin] [--synthetic-frames]

Every command prints one formatted UTF-8 JSON document on stdout so an agent or a CI
job can consume it without parsing logs. ``validate`` exits 1 when the project is not
``ok``; ``inspect`` and ``preview`` exit 0 on success. Importing this module never loads
Qt: the offscreen preview pulls in ``PySide6``/``silx`` lazily inside
``render_project_preview`` only.

``--sample-vars-stdin`` exists because Windows caps a single command line at ~32KB
(``WinError 206``): large curve payloads are streamed through stdin as UTF-8 JSON,
while ``--sample-vars-json`` stays available for small inline values.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from ir_test_runner.project_tools import (
    inspect_ws_project,
    render_project_preview,
    validate_ws_project,
)

PROG = "python -m ir_test_runner.project_tools_cli"


def _emit(payload: Any) -> None:
    """Write one UTF-8 JSON document, independent of the console code page."""
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:  # redirected to a text stream (tests, embedded callers)
        sys.stdout.write(text)
        sys.stdout.flush()
        return
    buffer.write(text.encode("utf-8"))
    buffer.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="WS-1000 / FPA project tools (zero Qt).")
    commands = parser.add_subparsers(dest="command", required=True)

    inspect_cmd = commands.add_parser("inspect", help="project structure as JSON")
    inspect_cmd.add_argument("project_dir", type=Path)

    validate_cmd = commands.add_parser("validate", help="static + layout issues as JSON (exit 1 when not ok)")
    validate_cmd.add_argument("project_dir", type=Path)

    preview_cmd = commands.add_parser("preview", help="offscreen PNG of the published runner UI")
    preview_cmd.add_argument("project_dir", type=Path)
    preview_cmd.add_argument("--out", type=Path, required=True, help="PNG output path")
    preview_cmd.add_argument("--page", type=int, default=0, help="page index (default 0)")
    preview_cmd.add_argument("--dark", action="store_true", help="render with the dark runner theme")
    preview_cmd.add_argument("--sample-vars-json", type=str, default="", help="JSON object of sample vars")
    preview_cmd.add_argument(
        "--sample-vars-stdin",
        action="store_true",
        help="read the sample vars JSON object from stdin (avoids the Windows 32KB argv limit)",
    )
    preview_cmd.add_argument(
        "--synthetic-frames",
        action="store_true",
        help="populate every plot2d on the page with synthetic uint16 frames",
    )
    return parser


def _build_synthetic_frames(project_dir: Path, page_index: int) -> dict[str, Any] | None:
    """Return synthetic frames keyed by ``plot2d`` widget id, scoped to ``page_index``.

    Keying by widget id (not by ``bind.source``) keeps two pages that bind the same
    source (e.g. ``live``) from sharing one frame dict entry, so the preview always
    paints the requested page's own widget.

    ``plot_idx`` counts only ``plot2d`` widgets and is taken modulo 8, and the arithmetic
    runs in ``int32`` before being clipped to ``uint16``; a page with any number of
    widgets (e.g. 44 labels before the 45th widget) therefore can never raise
    ``OverflowError`` while building the synthetic frames.
    """
    import numpy as np

    report = inspect_ws_project(project_dir)
    pages = report.get("pages") or []
    if not (0 <= page_index < len(pages)):
        return None
    frames: dict[str, Any] = {}
    yy, xx = np.mgrid[0:64, 0:80]
    base = (12000 + yy * 25 + xx * 15).astype(np.int32)
    plot_idx = 0
    for widget in pages[page_index].get("widgets") or []:
        if widget.get("kind") != "plot2d":
            continue
        widget_id = str(widget.get("id") or "").strip()
        if not widget_id:
            continue
        offset = (plot_idx % 8) * 1500
        frames[widget_id] = np.clip(base + offset, 0, 65535).astype(np.uint16)
        plot_idx += 1
    return frames or None


def _read_stdin_json_object() -> dict[str, Any] | None:
    """Read one UTF-8 JSON object from stdin (used by ``--sample-vars-stdin``)."""
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        raw = stream.read()
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else str(raw)
    else:  # redirected to a text stream (tests, embedded callers)
        text = sys.stdin.read()
    if not text.strip():
        return None
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("--sample-vars-stdin 必须是 JSON 对象")
    return parsed


def _parse_sample_vars(args: argparse.Namespace) -> dict[str, Any] | None:
    """Resolve sample vars from stdin (preferred) or the inline ``--sample-vars-json``."""
    inline = str(getattr(args, "sample_vars_json", "") or "").strip()
    from_stdin = bool(getattr(args, "sample_vars_stdin", False))
    if inline and from_stdin:
        raise ValueError("请只使用 --sample-vars-json 或 --sample-vars-stdin 之一")
    if from_stdin:
        return _read_stdin_json_object()
    if not inline:
        return None
    parsed = json.loads(inline)
    if not isinstance(parsed, dict):
        raise ValueError("--sample-vars-json 必须是 JSON 对象")
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "inspect":
        _emit(inspect_ws_project(args.project_dir))
        return 0
    if args.command == "validate":
        report = validate_ws_project(args.project_dir)
        _emit(report)
        return 0 if report.get("ok") else 1
    sample_vars = _parse_sample_vars(args)
    sample_frames = _build_synthetic_frames(args.project_dir, args.page) if args.synthetic_frames else None
    _emit(
        render_project_preview(
            args.project_dir,
            args.out,
            sample_vars=sample_vars,
            sample_frames=sample_frames,
            page_index=args.page,
            dark=bool(args.dark),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
