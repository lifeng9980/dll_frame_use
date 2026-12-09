"""Thin local stdio MCP server for WS-1000 IR Test Platform (zero Qt at import).

Exposes 6 cohesive tools shared by Codex, Pi, and other MCP clients:
- ``list_ws_modules``        — query all registered Runner/Designer modules & schemas
- ``inspect_ws_project``     — inspect pages, widgets, resolved DMM modes/units, flows, revision
- ``inspect_detector_profile`` — read-only summary of a detector ``0x52`` CC ``.jsonc`` profile
- ``validate_ws_project``    — static validation + binding + layout checks
- ``render_ws_preview``      — isolated offscreen subprocess PNG render in a dedicated preview dir
- ``apply_ws_project_edits`` — atomic revision-checked edits delegating to ``project_tools.edit_ws_project``

Safety & concurrency guarantees:
1. ``render_ws_preview`` writes ONLY into a dedicated temp preview folder (never touches
   project files) and runs in a short-lived child process with ``QT_QPA_PLATFORM=offscreen``
   forced, so concurrent MCP worker-thread calls never violate Qt's main-thread affinity or
   pop a window on the desktop. Sample variables are streamed to that child over stdin
   (``--sample-vars-stdin``), so a 60KB+ curve payload never hits Windows' ~32KB
   command-line limit (``WinError 206``).
2. ``apply_ws_project_edits`` accepts ``expected_revision`` (from ``inspect_ws_project``)
   and executes inside a cross-process lock without rewriting untouched ``scripts/*.py``.

Run via stdio:
    <venv-python> -m ir_test_runner.ws_mcp_server
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import uuid

from ir_test_runner.direct_hardware import create_runner_registry
from ir_test_runner.project_tools import (
    edit_ws_project as _edit_ws_project,
    inspect_detector_profile as _inspect_detector_profile,
    inspect_ws_project as _inspect_ws_project,
    validate_ws_project as _validate_ws_project,
)

__all__ = [
    "apply_ws_project_edits",
    "build_mcp_server",
    "inspect_detector_profile",
    "inspect_ws_project",
    "list_ws_modules",
    "main",
    "render_ws_preview",
    "validate_ws_project",
]


def _preview_dir() -> Path:
    root = Path(tempfile.gettempdir()) / "ws1000-mcp-previews"
    root.mkdir(parents=True, exist_ok=True)
    return root


def list_ws_modules() -> dict[str, Any]:
    """Return every registered WS-1000 module (id, name, category, params, outputs)."""
    registry = create_runner_registry()
    modules: list[dict[str, Any]] = []
    for spec in registry.list_all():
        modules.append(
            {
                "module_id": spec.module_id,
                "name": spec.name,
                "category": spec.category,
                "description": spec.description,
                "params": [
                    {
                        "name": p.name,
                        "type": p.type,
                        "default": p.default,
                        "unit": p.unit,
                        "description": p.description,
                        "choices": list(p.choices),
                    }
                    for p in spec.params
                ],
                "outputs": [
                    {"name": o.name, "type": getattr(o, "dtype", getattr(o, "type", "")), "unit": o.unit}
                    for o in spec.outputs
                ],
            }
        )
    return {"count": len(modules), "modules": modules}


def inspect_ws_project(project_dir: str) -> dict[str, Any]:
    """Inspect a WS-1000 project directory (pages, widgets, DMM modes/units, flows, revision)."""
    return _inspect_ws_project(Path(project_dir))


def validate_ws_project(project_dir: str) -> dict[str, Any]:
    """Validate project schema, widget flow/source bindings, and layout bounds/overlaps."""
    return _validate_ws_project(Path(project_dir))


def inspect_detector_profile(profile_path: str) -> dict[str, Any]:
    """Read-only summary of a detector ``0x52`` CC profile (``.jsonc``).

    Lists every ``config_data.fields`` entry (``id`` / ``name`` / ``total_bits`` /
    ``current_bits`` / ``current_int``) plus ``integration_mode`` (``default`` vs
    ``fields``), so an agent can inspect a profile before editing a project or station.
    Never raises: a missing/malformed profile returns ``{"ok": False, "error": ...}``.
    """
    try:
        return _inspect_detector_profile(Path(profile_path))
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def render_ws_preview(
    project_dir: str,
    page_index: int = 0,
    dark: bool = False,
    sample_vars_json: str = "",
    include_synthetic_frames: bool = False,
) -> dict[str, Any]:
    """Render a project page in an isolated offscreen subprocess into a dedicated preview folder.

    Callers never supply an arbitrary disk target path, preventing accidental overwrites of
    ``project.json`` or scripts, and each call runs Qt on its own child process main thread.
    ``sample_vars_json`` is validated here and forwarded through the child's stdin, which
    keeps large sample payloads clear of the Windows command-line length limit.
    """
    root = Path(project_dir).resolve()
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in root.name) or "project"
    out_png = _preview_dir() / f"{safe_stem}_p{int(page_index)}_{uuid.uuid4().hex[:10]}.png"

    cmd = [
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "ir_test_runner.project_tools_cli",
        "preview",
        str(root),
        "--out",
        str(out_png),
        "--page",
        str(int(page_index)),
    ]
    if dark:
        cmd.append("--dark")
    payload = ""
    if sample_vars_json.strip():
        # Validate JSON upfront before spawning child process.
        parsed = json.loads(sample_vars_json)
        if not isinstance(parsed, dict):
            raise ValueError("sample_vars_json 必须是 JSON 对象")
        # Stream the payload over stdin: Windows caps a command line at ~32KB, so a
        # 60KB+ curve list passed as argv fails with WinError 206.
        cmd.append("--sample-vars-stdin")
        payload = json.dumps(parsed, ensure_ascii=False)
    if include_synthetic_frames:
        cmd.append("--synthetic-frames")

    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    # Always feed stdin (empty string when unused) so the child never inherits and
    # drains the MCP stdio protocol pipe.
    proc = subprocess.run(
        cmd,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"离屏预览子进程渲染失败: {detail}")
    return json.loads(proc.stdout)


def apply_ws_project_edits(
    project_dir: str,
    operations_json: str,
    expected_revision: str = "",
) -> dict[str, Any]:
    """Atomically apply structured edits via shared ``project_tools.edit_ws_project``.

    Pass ``expected_revision`` (returned by ``inspect_ws_project``) so concurrent edits from
    another agent return ``saved=False, conflict=True`` instead of silently overwriting disk.
    """
    ops = json.loads(operations_json)
    return _edit_ws_project(
        Path(project_dir),
        ops,
        expected_revision=expected_revision.strip() or None,
    )


def build_mcp_server() -> Any:
    """Construct the ``MCPServer`` instance (supports ``mcp`` 2.x)."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        name="ws1000-ir-platform",
        instructions=(
            "WS-1000 IR Test Platform MCP server: inspect projects/modules/detector 0x52 "
            "profiles (with revision), validate layouts and bindings, apply revision-checked "
            "atomic edits, and render isolated offscreen PNG previews."
        ),
    )
    server.tool()(list_ws_modules)
    server.tool()(inspect_ws_project)
    server.tool()(inspect_detector_profile)
    server.tool()(validate_ws_project)
    server.tool()(render_ws_preview)
    server.tool()(apply_ws_project_edits)
    return server


def main() -> None:
    """Start the local stdio MCP server."""
    build_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
