"""Standalone, GUI-independent project tooling APIs for WS-1000 / FPA test projects.

Three callable entry points, shaped so a thin stdio MCP wrapper can expose them as tools:

``inspect_ws_project(project_dir)``
    Structured project description: pages / widgets / flows / subflows / resources /
    parameters / registered module catalog, plus the DMM measurement mode+unit that every
    DMM-bound widget actually resolves to (discovered from the project's own flows).

``validate_ws_project(project_dir)``
    ``ir_test_designer.core.validation.validate_project`` plus layout diagnostics
    (dangling ``flow_id`` / ``props.on_flow_id`` / ``props.off_flow_id`` references,
    overlapping sibling widgets, negative coordinates, non-positive widget sizes).

``render_project_preview(project_dir, output_png, ...)``
    Offscreen PNG snapshot of the *published* runner UI (``WsRunnerWindow``) with
    synthetic sample variables / 2D frames so a headless agent can "see" a project.

Design rules
------------
* **Zero Qt on import.** Importing this module must never import ``PySide6`` or ``silx``;
  the Qt runner window is imported lazily inside :func:`render_project_preview` only.
  The inspect/validate APIs therefore stay usable from a plain headless Python process.
* **Portable by construction.** Nothing here writes machine paths, COM ports or
  instrument addresses into a project; every value comes from the project document.
* **Read-only.** Inspect/validate never touch the project directory; the preview only
  writes the requested PNG (atomically) and nothing else.
"""
from __future__ import annotations

import os
from pathlib import Path
import uuid
from typing import Any, Iterable, Iterator

from ir_test_designer.core.modules import ModuleSpec
from ir_test_designer.core.project import (
    FlowNodeSpec,
    ProjectSpec,
    WidgetSpec,
    load_project,
)
from ir_test_designer.core.validation import ValidationIssue, validate_project
from ir_test_runner.direct_hardware import create_runner_registry

__all__ = [
    "DMM_MODE_UNITS",
    "GATE_ACTIONS",
    "CONTAINER_KINDS",
    "inspect_ws_project",
    "validate_ws_project",
    "render_project_preview",
]

#: ``dmm.read`` mode -> (normalised mode, measurement unit) — mirrors the runner contract.
DMM_MODE_UNITS: dict[str, tuple[str, str]] = {
    "any": ("dcv", "V"),
    "dcv": ("dcv", "V"),
    "dci": ("dci", "A"),
    "res": ("res", "ohm"),
    "diode": ("diode", "V"),
}

#: Manual-gate actions a production page may declare through ``props.gate_action``.
#: ``cancel`` stops the active run instead of answering the pending gate.
GATE_ACTIONS: tuple[str, ...] = ("pass", "retry", "skip", "fail", "toggle_pause", "cancel")

#: Widget kinds that hold siblings instead of drawing content (skipped by overlap checks).
CONTAINER_KINDS: tuple[str, ...] = ("group_box",)

#: Kept alive for the whole process: Qt aborts when the application object is collected.
_QAPP: Any = None


# --------------------------------------------------------------------------- helpers
def _iter_nodes(nodes: Iterable[FlowNodeSpec]) -> Iterator[FlowNodeSpec]:
    """Yield every node depth-first, including container children."""
    for node in nodes:
        yield node
        yield from _iter_nodes(node.children)


def _node_dict(node: FlowNodeSpec) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": node.id,
        "module_id": node.module_id,
        "name": node.name,
        "params": dict(node.params or {}),
        "execution": node.execution,
        "result": node.result,
    }
    if node.children:
        data["children"] = [_node_dict(child) for child in node.children]
    return data


def _flow_dict(flow) -> dict[str, Any]:
    return {
        "id": flow.id,
        "name": flow.name,
        "group": flow.group,
        "nodes": [_node_dict(node) for node in flow.nodes],
    }


def _module_dict(spec: ModuleSpec) -> dict[str, Any]:
    return {
        "module_id": spec.module_id,
        "name": spec.name,
        "category": spec.category,
        "description": spec.description,
        "is_container": bool(spec.is_container),
        "allow_manual": bool(spec.allow_manual),
        "required_resource_kind": spec.required_resource_kind,
        "params": [
            {
                "name": param.name,
                "type": param.type,
                "default": param.default,
                "unit": param.unit,
                "choices": list(param.choices),
                "description": param.description,
            }
            for param in spec.params
        ],
    }


def _text(value: Any) -> str:
    return str(value or "").strip()


def _source_candidates(widget: WidgetSpec) -> list[str]:
    """Candidate runtime-variable names a widget may resolve to (``bind`` then ``props``)."""
    keys: list[str] = []
    props = widget.props or {}
    bind = widget.bind or {}
    for raw in (bind.get("source"), props.get("source")):
        text = _text(raw)
        if not text or text in keys:
            continue
        keys.append(text)
        for prefix in ("vars.", "var.", "ctx.", "$"):
            if text.startswith(prefix):
                stripped = text[len(prefix):].strip()
                if stripped and stripped not in keys:
                    keys.append(stripped)
        if "." in text:
            for part in (text.split(".", 1)[1], text.rsplit(".", 1)[1]):
                part = part.strip()
                if part and part not in keys:
                    keys.append(part)
    return keys


def _dmm_variables(project: ProjectSpec) -> dict[str, dict[str, Any]]:
    """Map runtime variable name -> DMM measurement contract discovered from the flows."""
    found: dict[str, dict[str, Any]] = {}
    for flow in (*project.flows, *project.subflows):
        for node in _iter_nodes(flow.nodes):
            if node.module_id != "dmm.read":
                continue
            params = node.params or {}
            mode = _text(params.get("mode")).lower() or "dcv"
            normalized, unit = DMM_MODE_UNITS.get(mode, DMM_MODE_UNITS["dcv"])
            mapping = params.get("_output_to_vars")
            names: list[str] = []
            if isinstance(mapping, dict):
                for key in ("value", "voltage_v", "current_a"):
                    name = _text(mapping.get(key))
                    if name and name not in names:
                        names.append(name)
            into_var = _text(params.get("into_var"))
            if into_var and into_var not in names:
                names.append(into_var)
            contract = {
                "mode": normalized,
                "unit": unit,
                "node_id": node.id,
                "flow_id": flow.id,
                "flow_name": flow.name,
                "resource_id": _text(params.get("resource_id")),
            }
            for name in names:
                found.setdefault(name, dict(contract))
    return found


def _parameter_names(project: ProjectSpec) -> dict[str, str]:
    return {param.id: param.name for param in project.parameters}


def _widget_dict(
    widget: WidgetSpec,
    *,
    dmm_variables: dict[str, dict[str, Any]],
    parameter_names: dict[str, str],
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": widget.id,
        "kind": widget.kind,
        "title": widget.title,
        "x": widget.x,
        "y": widget.y,
        "w": widget.w,
        "h": widget.h,
        "parent_id": widget.parent_id,
        "props": dict(widget.props or {}),
        "bind": dict(widget.bind or {}),
    }
    candidates = _source_candidates(widget)
    param_id = _text((widget.bind or {}).get("param_id"))
    if param_id:
        for name in (parameter_names.get(param_id), param_id):
            if name and name not in candidates:
                candidates.append(name)
    source = candidates[0] if candidates else ""
    if source:
        data["source"] = source
    for candidate in candidates:
        contract = dmm_variables.get(candidate)
        if contract is not None:
            data["dmm"] = {"variable": candidate, **contract}
            break
    return data


def _format_issue(issue: ValidationIssue) -> str:
    return f"[{issue.location_kind}] {issue.location_id}: {issue.message}"


def _rect_overlaps(a: WidgetSpec, b: WidgetSpec) -> bool:
    left = max(a.x, b.x)
    top = max(a.y, b.y)
    right = min(a.x + a.w, b.x + b.w)
    bottom = min(a.y + a.h, b.y + b.h)
    return right > left and bottom > top


# --------------------------------------------------------------------------- inspect
def inspect_ws_project(project_dir: Path | str) -> dict[str, Any]:
    """Return a structured description of a project directory (never imports Qt)."""
    root = Path(project_dir).resolve()
    project = load_project(root)
    registry = create_runner_registry()
    dmm_variables = _dmm_variables(project)
    parameter_names = _parameter_names(project)

    pages: list[dict[str, Any]] = []
    for index, page in enumerate(project.pages):
        widgets = [
            _widget_dict(widget, dmm_variables=dmm_variables, parameter_names=parameter_names)
            for widget in page.widgets
        ]
        pages.append(
            {
                "index": index,
                "id": page.id,
                "title": page.title,
                "widget_count": len(widgets),
                "widgets": widgets,
            }
        )

    dmm_bindings = [
        {
            "page_id": page["id"],
            "widget_id": widget["id"],
            "title": widget["title"],
            "variable": widget["dmm"]["variable"],
            "mode": widget["dmm"]["mode"],
            "unit": widget["dmm"]["unit"],
        }
        for page in pages
        for widget in page["widgets"]
        if "dmm" in widget
    ]

    return {
        "project_dir": str(root),
        "project_id": project.project_id,
        "name": project.name,
        "schema_version": project.schema_version,
        "description": project.description,
        "dut_profile": {
            "name": project.dut_profile.name,
            "detector": project.dut_profile.detector,
            "config_path": project.dut_profile.config_path,
        },
        "pages": pages,
        "flows": [_flow_dict(flow) for flow in project.flows],
        "subflows": [_flow_dict(flow) for flow in project.subflows],
        "scripts": [
            {"id": script.id, "name": script.name, "path": script.path, "entry": script.entry}
            for script in project.scripts
        ],
        "resources": [
            {
                "id": resource.id,
                "name": resource.name,
                "kind": resource.kind,
                "role": resource.role,
                "params": dict(resource.params or {}),
            }
            for resource in project.resources
        ],
        "parameters": [
            {
                "id": parameter.id,
                "name": parameter.name,
                "type": parameter.type,
                "default": parameter.default,
                "unit": parameter.unit,
                "description": parameter.description,
            }
            for parameter in project.parameters
        ],
        "modules": [_module_dict(spec) for spec in registry.list_all()],
        "module_ids": [spec.module_id for spec in registry.list_all()],
        "dmm_variables": dmm_variables,
        "dmm_bindings": dmm_bindings,
    }


# --------------------------------------------------------------------------- validate
def validate_ws_project(project_dir: Path | str) -> dict[str, Any]:
    """Validate a project directory: static contracts + layout diagnostics (no Qt)."""
    root = Path(project_dir).resolve()
    try:
        project = load_project(root)
    except Exception as exc:  # missing/unreadable manifest: report, never raise
        return {
            "ok": False,
            "errors": [f"[project] {root.name}: 无法读取工程: {exc}"],
            "warnings": [],
            "summary": {"project_dir": str(root)},
        }

    registry = create_runner_registry()
    issues = validate_project(project, registry)
    errors = [_format_issue(issue) for issue in issues if issue.severity == "error"]
    warnings = [_format_issue(issue) for issue in issues if issue.severity == "warning"]

    flow_ids = {flow.id for flow in project.flows}

    for page in project.pages:
        siblings: dict[str, list[WidgetSpec]] = {}
        for widget in page.widgets:
            if widget.w <= 0 or widget.h <= 0:
                errors.append(
                    f"[layout] {widget.id}: 控件尺寸必须为正数（当前 {widget.w}x{widget.h}）"
                )
            if widget.x < 0 or widget.y < 0:
                errors.append(
                    f"[layout] {widget.id}: 控件坐标不得为负（当前 {widget.x},{widget.y}）"
                )
            props = widget.props or {}
            for key in ("on_flow_id", "off_flow_id"):
                target = _text(props.get(key))
                if target and target not in flow_ids:
                    errors.append(
                        f"[layout] {widget.id}: 控件 props.{key} 绑定了不存在的流程: {target}"
                    )
            gate_action = _text(props.get("gate_action"))
            if gate_action and gate_action not in GATE_ACTIONS:
                warnings.append(
                    f"[layout] {widget.id}: 未知的人工门控动作 props.gate_action="
                    f"{gate_action}（支持 {'/'.join(GATE_ACTIONS)}）"
                )
            siblings.setdefault(widget.parent_id, []).append(widget)

        for group in siblings.values():
            drawable = [widget for widget in group if widget.kind not in CONTAINER_KINDS]
            for left_index in range(len(drawable)):
                for right_index in range(left_index + 1, len(drawable)):
                    first, second = drawable[left_index], drawable[right_index]
                    if _rect_overlaps(first, second):
                        errors.append(
                            f"[layout] {page.id}: 控件 {first.id} 与 {second.id} 区域重叠"
                        )

    seen: set[str] = set()
    unique_errors: list[str] = []
    for message in errors:
        if message not in seen:
            seen.add(message)
            unique_errors.append(message)
    seen_warnings: set[str] = set()
    unique_warnings: list[str] = []
    for message in warnings:
        if message not in seen_warnings:
            seen_warnings.add(message)
            unique_warnings.append(message)

    summary = {
        "project_dir": str(root),
        "project_id": project.project_id,
        "name": project.name,
        "pages": len(project.pages),
        "widgets": sum(len(page.widgets) for page in project.pages),
        "flows": len(project.flows),
        "subflows": len(project.subflows),
        "scripts": len(project.scripts),
        "resources": len(project.resources),
        "parameters": len(project.parameters),
        "modules": len(registry.list_all()),
        "dmm_variables": len(_dmm_variables(project)),
        "errors": len(unique_errors),
        "warnings": len(unique_warnings),
    }
    return {
        "ok": not unique_errors,
        "errors": unique_errors,
        "warnings": unique_warnings,
        "summary": summary,
    }


# --------------------------------------------------------------------------- preview
def _prepare_offscreen_env() -> None:
    """Force the offscreen QPA platform and give Qt a usable font folder.

    The Windows ``offscreen`` platform loads fonts from ``QT_QPA_FONTDIR`` only, so a
    snapshot taken without it silently drops every CJK glyph.  The folder comes from
    ``%WINDIR%`` (never a hardcoded machine path) and is only set when it exists.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    platform = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    if platform not in ("", "offscreen", "minimal"):
        return
    if os.environ.get("QT_QPA_FONTDIR"):
        return
    fonts_root = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if not fonts_root:
        return
    fonts_dir = Path(fonts_root) / "Fonts"
    if fonts_dir.is_dir():
        os.environ["QT_QPA_FONTDIR"] = str(fonts_dir)


def _align_qtawesome_binding() -> bool:
    """Keep silx plot toolbars working when ``qtawesome`` bound to a foreign Qt binding.

    silx draws its plot toolbars through ``qtawesome``, which follows whichever binding
    ``qtpy`` saw first.  A host process that imported ``qtpy``/PyQt5 earlier (test runners,
    napari, Spyder…) then makes ``qtawesome.icon()`` return PyQt5 ``QIcon`` objects, and
    *every* silx plot constructor raises ``TypeError`` — the preview degrades to a static
    placeholder with no 1D curve.  Detecting that mismatch and returning plain PySide6
    icons keeps the plots real; toolbar glyphs are cosmetic, curves and images are not.

    Returns ``True`` when the repair was applied.
    """
    try:
        import qtawesome
        import qtpy
    except Exception:  # qtpy/qtawesome absent: silx took another path already
        return False
    if getattr(qtpy, "API_NAME", "") == "PySide6":
        return False
    from PySide6.QtGui import QIcon

    def _guarded_icon(*_args: Any, **_kwargs: Any) -> Any:
        return QIcon()

    qtawesome.icon = _guarded_icon
    return True


def _ensure_qapp() -> Any:
    """Create (once) or reuse the process-wide offscreen ``QApplication``."""
    global _QAPP
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QAPP = app
    return app


def _paint_frame(window: Any, record: Any, frame: Any) -> bool:
    """Push a 2D frame straight into one ``plot2d`` widget (raw canvas or silx)."""
    import numpy as np

    array = np.asarray(frame)
    if array.ndim != 2 or array.size == 0:
        return False
    widget = record.widget
    submit_raw = getattr(widget, "submit_raw_frame", None)
    if callable(submit_raw):
        submit_raw(array, invert_uint16=False, legend="live")
        record.image_ready = True
        return True
    add_image = getattr(widget, "addImage", None)
    if callable(add_image):
        try:
            add_image(array, legend="live", replace=True, resetzoom=True)
        except TypeError:  # pragma: no cover - older silx without resetzoom
            add_image(array, legend="live", replace=True)
        record.image_ready = True
        return True
    return False


def _paint_sample_frames(window: Any, sample_frames: dict[str, Any] | None) -> list[str]:
    """Paint ``sample_frames`` into matching ``plot2d`` widgets; return rendered widget ids."""
    frames = {str(key): value for key, value in (sample_frames or {}).items()}
    if not frames:
        return []
    records = [record for record in window.bound_widgets if record.spec.kind == "plot2d"]
    rendered: list[str] = []
    used: set[str] = set()
    for record in records:
        keys = [record.spec.id, *_source_candidates(record.spec)]
        matched = next((key for key in keys if key in frames and key not in used), None)
        if matched is None:
            continue
        if _paint_frame(window, record, frames[matched]):
            used.add(matched)
            rendered.append(record.spec.id)

    leftovers = [key for key in frames if key not in used]
    if len(leftovers) == 1:
        pending = [record for record in records if record.spec.id not in rendered]
        if len(pending) == 1 and _paint_frame(window, pending[0], frames[leftovers[0]]):
            rendered.append(pending[0].spec.id)
    return rendered


def _render_sample_curves(window: Any) -> list[str]:
    """Render every ``plot1d`` widget from the injected runtime values; return rendered ids."""
    import ir_test_runner.ws_runner_window as runner_window

    values = window._initial_values()
    rendered: list[str] = []
    for record in window.bound_widgets:
        spec = record.spec
        if spec.kind != "plot1d":
            continue
        value = window._value_for(spec, values)
        if value is runner_window._MISSING:
            continue
        try:
            window._render_plot(record, value)
        except Exception:  # pragma: no cover - a malformed sample value is not fatal
            continue
        widget = record.widget
        get_curve = getattr(widget, "getCurve", None)
        if callable(get_curve):
            title = spec.title or "数值"
            curve = None
            for call in (
                lambda: get_curve(title),
                lambda: get_curve(legend=title),
                lambda: get_curve(),
            ):
                try:
                    curve = call()
                except Exception:
                    curve = None
                if curve is not None:
                    break
            if curve is None:
                continue
        elif not hasattr(widget, "addCurve"):
            continue  # a static preview label, not a real curve host
        rendered.append(spec.id)
    return rendered


def _fit_window_to_page(window: Any, app: Any) -> None:
    """Grow the runner window until the active page fits (previews must not be clipped)."""
    stack = getattr(window.tab_widget, "pages", None)
    if stack is None:
        return
    scroll = stack.currentWidget()
    surface = scroll.widget() if hasattr(scroll, "widget") else None
    viewport = scroll.viewport() if hasattr(scroll, "viewport") else None
    if surface is None or viewport is None:
        return
    app.processEvents()
    needed = surface.minimumSize()
    chrome_width = window.width() - viewport.width()
    chrome_height = window.height() - viewport.height()
    target_width = max(window.width(), needed.width() + chrome_width)
    target_height = max(window.height(), needed.height() + chrome_height)
    if target_width != window.width() or target_height != window.height():
        window.resize(target_width, target_height)
        app.processEvents()


def _atomic_save_png(pixmap: Any, output_png: Path) -> None:
    """Save ``pixmap`` as PNG via a temp file in the target folder, then ``os.replace``."""
    output_png.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    temp_path = output_png.parent / f".{output_png.name}.{token}.tmp"
    try:
        if not pixmap.save(str(temp_path), "PNG"):
            raise RuntimeError(f"预览 PNG 保存失败: {output_png}")
        os.replace(temp_path, output_png)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def render_project_preview(
    project_dir: Path | str,
    output_png: Path | str,
    *,
    sample_vars: dict[str, Any] | None = None,
    sample_frames: dict[str, Any] | None = None,
    page_index: int = 0,
    dark: bool = False,
) -> dict[str, Any]:
    """Render the published runner UI offscreen to ``output_png`` and report what rendered.

    ``sample_vars`` are injected into ``window.session.runtime_vars`` before the widgets are
    refreshed (KPI cards, LEDs, plot1d curves…).  ``sample_frames`` maps a ``plot2d`` widget
    id or its ``bind.source`` name to a 2D ``numpy`` array painted straight into that widget.
    """
    _prepare_offscreen_env()
    root = Path(project_dir).resolve()
    project = load_project(root)
    target = Path(output_png).expanduser()
    if not target.name:
        raise ValueError("output_png 必须包含文件名")

    app = _ensure_qapp()
    _align_qtawesome_binding()
    from ir_test_runner.ws_runner_window import WsRunnerWindow, load_runner_theme

    window = WsRunnerWindow(project, simulation=True)
    try:
        if dark:
            window.setStyleSheet(load_runner_theme(dark=True))
        # The preview is a deterministic snapshot: stop the live poll timers first.
        for timer_name in ("_poll_timer", "_frame_timer"):
            timer = getattr(window, timer_name, None)
            stop = getattr(timer, "stop", None)
            if callable(stop):
                stop()

        window.tab_widget.set_current_index(max(0, int(page_index)))

        values = {str(key): value for key, value in (sample_vars or {}).items()}
        window.session.runtime_vars.update(values)
        window._apply_values(window._initial_values())

        rendered_plot2d = _paint_sample_frames(window, sample_frames)
        rendered_plot1d = _render_sample_curves(window)

        window.show()
        for _ in range(3):
            app.processEvents()
        _fit_window_to_page(window, app)
        for _ in range(3):
            app.processEvents()

        pixmap = window.grab()
        if pixmap.isNull():
            raise RuntimeError("窗口抓取失败：得到空 QPixmap")
        _atomic_save_png(pixmap, target)
        width = int(pixmap.width())
        height = int(pixmap.height())
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()

    return {
        "png_path": str(target),
        "width": width,
        "height": height,
        "bytes": int(target.stat().st_size),
        "rendered_plot2d": rendered_plot2d,
        "rendered_plot1d": rendered_plot1d,
    }
