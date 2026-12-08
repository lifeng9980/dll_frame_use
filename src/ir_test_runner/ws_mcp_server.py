"""Thin local stdio MCP server for WS-1000 IR Test Platform (zero Qt at import).

Exposes 5 cohesive tools shared by Codex, Pi, and other MCP clients:
- ``list_ws_modules``        — query all registered Runner/Designer modules & schemas
- ``inspect_ws_project``     — inspect pages, widgets, resolved DMM modes/units, flows, params
- ``validate_ws_project``    — static validation + binding + layout overlap checks
- ``render_ws_preview``      — offscreen background PNG render with optional sample data
- ``apply_ws_project_edits`` — atomic file-level widget/parameter edits gated by validation

Decoupling rule: this module binds ONLY to the declarative ``ProjectSpec`` model and the
``project_tools`` facade; UI rendering optimizations (LiveImageCanvas, OpenGL, triple buffer)
stay completely transparent to MCP callers.

Run via stdio:
    <venv-python> -m ir_test_runner.ws_mcp_server
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

from ir_test_designer.core.project import WidgetSpec, load_project, save_project
from ir_test_runner.direct_hardware import create_runner_registry
from ir_test_runner.project_tools import (
    inspect_ws_project as _inspect_ws_project,
    render_project_preview as _render_project_preview,
    validate_ws_project as _validate_ws_project,
)

__all__ = [
    "apply_ws_project_edits",
    "build_mcp_server",
    "inspect_ws_project",
    "list_ws_modules",
    "main",
    "render_ws_preview",
    "validate_ws_project",
]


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
    """Inspect a WS-1000 project directory (pages, widgets, resolved DMM modes/units, flows)."""
    return _inspect_ws_project(Path(project_dir))


def validate_ws_project(project_dir: str) -> dict[str, Any]:
    """Validate project schema, widget flow/source bindings, and layout bounds/overlaps."""
    return _validate_ws_project(Path(project_dir))


def render_ws_preview(
    project_dir: str,
    output_png: str,
    page_index: int = 0,
    dark: bool = False,
    sample_vars_json: str = "",
    include_synthetic_frames: bool = False,
) -> dict[str, Any]:
    """Render a project page offscreen to a PNG file without occupying the desktop screen."""
    sample_vars: dict[str, Any] | None = None
    if sample_vars_json.strip():
        parsed = json.loads(sample_vars_json)
        if not isinstance(parsed, dict):
            raise ValueError("sample_vars_json 必须是 JSON 对象")
        sample_vars = parsed

    sample_frames: dict[str, Any] | None = None
    if include_synthetic_frames:
        import numpy as np

        report = _inspect_ws_project(Path(project_dir))
        pages = report.get("pages") or []
        if 0 <= page_index < len(pages):
            frames: dict[str, Any] = {}
            yy, xx = np.mgrid[0:64, 0:80]
            base = (12000 + yy * 25 + xx * 15).astype(np.uint16)
            for idx, widget in enumerate(pages[page_index].get("widgets") or []):
                if widget.get("kind") == "plot2d":
                    source = str((widget.get("bind") or {}).get("source") or "").strip()
                    key = source or str(widget.get("id"))
                    frames[key] = (base + idx * 1500).astype(np.uint16)
            sample_frames = frames or None

    return _render_project_preview(
        Path(project_dir),
        Path(output_png),
        sample_vars=sample_vars,
        sample_frames=sample_frames,
        page_index=int(page_index),
        dark=bool(dark),
    )


def apply_ws_project_edits(project_dir: str, operations_json: str) -> dict[str, Any]:
    """Atomically apply structured edits to ``project.json`` and reject invalid results.

    Supported operations (JSON array of objects):
    - ``{"op": "add_widget", "page_id": "...", "widget": {id, kind, title, x, y, w, h, props?, bind?}}``
    - ``{"op": "update_widget", "widget_id": "...", "patch": {title?, x?, y?, w?, h?, props?, bind?}}``
    - ``{"op": "remove_widget", "widget_id": "..."}``
    - ``{"op": "update_parameter", "name": "...", "default": <value>}``
    """
    ops = json.loads(operations_json)
    if not isinstance(ops, list) or not ops:
        raise ValueError("operations_json 必须是非空 JSON 数组")

    root = Path(project_dir)
    project = load_project(root)
    candidate = deepcopy(project)

    applied: list[str] = []
    for raw_op in ops:
        if not isinstance(raw_op, dict) or "op" not in raw_op:
            raise ValueError(f"无效操作项: {raw_op!r}")
        kind = str(raw_op["op"]).strip()
        if kind == "add_widget":
            page_id = str(raw_op.get("page_id") or (candidate.pages[0].id if candidate.pages else "")).strip()
            page = next((p for p in candidate.pages if p.id == page_id), None)
            if page is None:
                raise ValueError(f"未找到页面: {page_id}")
            w_data = raw_op.get("widget")
            if not isinstance(w_data, dict):
                raise ValueError("add_widget 缺少 widget 对象")
            spec = WidgetSpec(**w_data)
            if any(w.id == spec.id for p in candidate.pages for w in p.widgets):
                raise ValueError(f"控件 ID 已存在: {spec.id}")
            page.widgets.append(spec)
            applied.append(f"add_widget:{spec.id}")
        elif kind == "update_widget":
            wid = str(raw_op.get("widget_id") or "").strip()
            patch = raw_op.get("patch")
            if not wid or not isinstance(patch, dict):
                raise ValueError("update_widget 需要 widget_id 和 patch 对象")
            target = next((w for p in candidate.pages for w in p.widgets if w.id == wid), None)
            if target is None:
                raise ValueError(f"未找到控件: {wid}")
            for field in ("title", "x", "y", "w", "h", "parent_id"):
                if field in patch:
                    setattr(target, field, patch[field])
            if isinstance(patch.get("props"), dict):
                target.props = {**(target.props or {}), **patch["props"]}
            if isinstance(patch.get("bind"), dict):
                target.bind = {**(target.bind or {}), **patch["bind"]}
            applied.append(f"update_widget:{wid}")
        elif kind == "remove_widget":
            wid = str(raw_op.get("widget_id") or "").strip()
            removed = False
            for page in candidate.pages:
                before = len(page.widgets)
                page.widgets = [w for w in page.widgets if w.id != wid]
                if len(page.widgets) < before:
                    removed = True
                    break
            if not removed:
                raise ValueError(f"未找到待删除控件: {wid}")
            applied.append(f"remove_widget:{wid}")
        elif kind == "update_parameter":
            pname = str(raw_op.get("name") or "").strip()
            param = next((p for p in candidate.parameters if p.name == pname), None)
            if param is None:
                raise ValueError(f"未找到工程参数: {pname}")
            if "default" not in raw_op:
                raise ValueError("update_parameter 缺少 default 字段")
            param.default = raw_op["default"]
            applied.append(f"update_parameter:{pname}")
        else:
            raise ValueError(f"不支持的操作类型: {kind}")

    # Validate in a temporary sibling snapshot before overwriting disk.
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(prefix="ws_mcp_val_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        save_project(candidate, tmp_path)
        validation = _validate_ws_project(tmp_path)

    if not validation["ok"]:
        return {
            "saved": False,
            "applied": applied,
            "validation": validation,
            "reason": "校验未通过，未写入磁盘",
        }

    save_project(candidate, root)
    return {
        "saved": True,
        "applied": applied,
        "validation": validation,
    }


def build_mcp_server() -> Any:
    """Construct the ``MCPServer`` instance (supports ``mcp`` 2.x)."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        name="ws1000-ir-platform",
        instructions=(
            "WS-1000 IR Test Platform MCP server: inspect projects/modules, validate layouts "
            "and bindings, apply atomic validated edits, and render offscreen PNG previews."
        ),
    )
    server.tool()(list_ws_modules)
    server.tool()(inspect_ws_project)
    server.tool()(validate_ws_project)
    server.tool()(render_ws_preview)
    server.tool()(apply_ws_project_edits)
    return server


def main() -> None:
    """Start the local stdio MCP server."""
    build_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
