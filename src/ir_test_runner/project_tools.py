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

Revision and locking are the Designer's own: :func:`project_revision` delegates to
``ir_test_designer.core.project.project_revision`` (hashing ``project.json`` **and** every
external ``scripts/*.py``) and :func:`edit_ws_project` commits under
``ir_test_designer.core.project.project_write_lock``, so MCP, CLI, Designer and any other
editor serialise on one lock and one revision number.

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

from contextlib import AbstractContextManager
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import uuid
from typing import Any, Iterable, Iterator, Mapping

from ir_test_designer.core.modules import ModuleSpec
from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    KNOWN_WIDGET_BIND_KEYS,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
    canonical_bind_flow,
    canonical_bind_param,
    load_project_snapshot,
    normalize_widget_bind,
    project_revision as _core_project_revision,
    project_write_lock as _core_project_write_lock,
    resolve_project_script_path,
    save_project,
)
from ir_test_designer.core.validation import (
    ValidationIssue,
    find_references,
    validate_project,
)
from ir_test_runner.direct_hardware import create_runner_registry
from ir_test_runner.script_tester import test_ws_script, validate_script_source

__all__ = [
    "DMM_MODE_UNITS",
    "GATE_ACTIONS",
    "CONTAINER_KINDS",
    "inspect_detector_profile",
    "project_revision",
    "inspect_ws_project",
    "validate_ws_project",
    "edit_ws_project",
    "render_project_preview",
    "test_ws_script",
    "validate_script_source",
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
# Runner-owned preview values are populated by the live-frame pump, not by a project flow.
LIVE_FRAME_METRIC_SOURCES = frozenset(
    {
        "live_mean_dn",
        "live_p05_dn",
        "live_p95_dn",
        "live_delta_dn",
        "live_saturation_ratio",
        "live_frame_no",
        "live_frame_age_ms",
        "live_stat_scope",
        "live_stream_status",
        "live_response_note",
    }
)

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
    param_id = canonical_bind_param(widget.bind)
    if param_id:
        for name in (parameter_names.get(param_id), param_id):
            if name and name not in candidates:
                candidates.append(name)
    source = candidates[0] if candidates else ""
    if source:
        data["source"] = source
    # Schema-contract view of the binding: canonical aliases + any typo'd key.
    data["bind_normalized"] = normalize_widget_bind(widget.bind)
    data["bind_flow"] = canonical_bind_flow(widget.bind)
    data["bind_param"] = param_id
    unknown = sorted(
        str(key) for key in (widget.bind or {}) if str(key) not in KNOWN_WIDGET_BIND_KEYS
    )
    if unknown:
        data["bind_unknown_keys"] = unknown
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
def _read_project_snapshot(root: Path) -> tuple[str, ProjectSpec]:
    """Return ``(revision, project)`` from one atomic ``load_project_snapshot`` call.

    Delegating to :func:`ir_test_designer.core.project.load_project_snapshot` makes the
    MCP tools see exactly what the Designer sees:

    * the revision hashes **both** ``project.json`` and every external ``scripts/*.py``
      file the manifest references, so touching a script bumps the revision immediately;
    * an on-disk manifest that still carries inline script ``content`` is rejected with
      ``ValueError`` instead of silently shadowing the real ``scripts/*.py`` file;
    * hash and model come from the same bytes, so they can never describe two states.
    """
    project, revision = load_project_snapshot(root)
    return revision, project


def _locked_project_snapshot(root: Path) -> tuple[str, ProjectSpec]:
    """Read a consistent ``(revision, project)`` snapshot under the shared project lock.

    ``load_project_snapshot`` acquires the same cross-process lock the Designer and
    :func:`edit_ws_project` use, so a writer can never be mid-``os.replace`` while the
    snapshot is taken.
    """
    return _read_project_snapshot(root)


def inspect_ws_project(project_dir: Path | str) -> dict[str, Any]:
    """Return a structured description of a project directory (never imports Qt)."""
    root = Path(project_dir).resolve()
    revision, project = _locked_project_snapshot(root)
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
        "revision": revision,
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
    """Validate a project directory: static contracts + layout diagnostics (no Qt).

    The model comes from :func:`load_project_snapshot`, i.e. one locked read of
    ``project.json`` **and** every external script.  An in-flight ``edit_ws_project`` commit
    (new script already on disk, new manifest not yet replaced) can never be validated as a
    mixed old-manifest + new-script state.
    """
    root = Path(project_dir).resolve()
    try:
        project, _revision = load_project_snapshot(root)
    except Exception as exc:  # missing/unreadable manifest: report, never raise
        return {
            "ok": False,
            "errors": [f"[project] {root.name}: 无法读取工程: {exc}"],
            "warnings": [],
            "summary": {"project_dir": str(root)},
        }
    return _validate_project_model(project, root)


# --------------------------------------------------- detector CC profile (0x52)
def _strip_jsonc_comments(text: str) -> str:
    """Drop ``//`` / ``/* */`` comments outside string literals (JSONC -> JSON)."""
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    escape = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < length:
            nxt = text[index + 1]
            if nxt == "/":
                index += 2
                while index < length and text[index] not in "\r\n":
                    index += 1
                continue
            if nxt == "*":
                index += 2
                while index + 1 < length and not (text[index] == "*" and text[index + 1] == "/"):
                    index += 1
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before ``}`` / ``]`` outside string literals."""
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    escape = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and text[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < length and text[lookahead] in "}]":
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _parse_jsonc(text: str) -> Any:
    """Parse a JSONC document (comments + trailing commas allowed)."""
    cleaned = _strip_trailing_commas(_strip_jsonc_comments(text))
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"探测器配置 JSONC 解析失败: {exc}") from exc


def _detector_profile_model() -> Any | None:
    """Optional ``ir_test_runner.detector_profile.DetectorConfigProfile`` (may be absent).

    Only a missing model (``ImportError``) may fall back to the local JSONC parser: a
    ``ValueError`` from the model itself (invalid profile) must always propagate, never be
    masked by a looser second parser.
    """
    try:
        from ir_test_runner.detector_profile import DetectorConfigProfile  # noqa: PLC0415
    except ImportError:  # profile model not shipped on this branch/install
        return None
    return DetectorConfigProfile


def _bits_text(value: Any) -> str:
    """Normalize a bit-string / integer / hex value into a plain ``0101`` string."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return format(max(value, 0), "b")
    text = str(value).strip().lower()
    if not text:
        return ""
    if text.startswith("0b"):
        text = text[2:]
    elif text.startswith("0x"):
        try:
            return format(int(text, 16), "b")
        except ValueError:
            return ""
    if re.fullmatch(r"[01]+", text):
        return text
    try:
        return format(max(int(text), 0), "b")
    except ValueError:
        return ""


def _as_int(value: Any) -> int | None:
    """Finite integer or ``None`` (booleans are never treated as numbers)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip(), 0)
    except (TypeError, ValueError):
        return None


def _normalize_command(value: Any) -> str:
    """Render a CC command byte as ``0x52`` (upper-case hex, one byte)."""
    number = _as_int(value)
    if number is None:
        text = str(value if value not in (None, "") else "0x52").strip()
        try:
            number = int(text, 16)
        except ValueError as exc:
            raise ValueError(f"无法解析 CC 命令码: {value!r}") from exc
    if not 0 <= number <= 0xFF:
        raise ValueError(f"CC 命令码必须是单字节: {value!r}")
    return f"0x{number:02X}"


def _field_int(bits: str) -> int:
    """Field integer value (bit *k* = ``bits[k]``, i.e. LSB-first like the CC driver)."""
    if not bits or not re.fullmatch(r"[01]+", bits):
        return 0
    return int(bits[::-1], 2)


def _profile_bit_string(value: Any, width: int, label: str) -> str:
    """Validate a ``char[0] -> start_bit`` bit string exactly like ``DetectorConfigProfile``."""
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是长度为 {width} 的位串")
    text = value.strip().replace(" ", "").replace("_", "")
    if len(text) != width:
        raise ValueError(f"{label} 必须正好包含 {width} 位（当前 {len(text)} 位）")
    if set(text) - {"0", "1"}:
        raise ValueError(f"{label} 只能包含 '0' 和 '1'")
    return text


def _group_profile_fields(raw_fields: Any, *, byte_length: int | None = None) -> list[dict[str, Any]]:
    """Group ``config_data.fields`` entries (one logical field may span several segments).

    Accepts the detector profile schema (``start_bit`` / ``bit_length`` / ``value``) and the
    simpler summary schema (``total_bits`` / ``segments`` / ``current_bits``).

    The profile schema is validated as strictly as ``DetectorConfigProfile.from_dict`` so
    the fallback can never accept a document the model rejects: every segment must fit the
    ``byte_length`` blob, bit strings must be exact, bit ranges must not overlap, and both
    fields and their segments are ordered by ``start_bit`` (which is what makes
    ``current_bits`` / ``current_int`` match the model byte-for-byte).
    """
    if isinstance(raw_fields, dict):
        raw_fields = list(raw_fields.values())
    if not isinstance(raw_fields, (list, tuple)):
        return []
    grouped: dict[str, dict[str, Any]] = {}
    first_seen: dict[str, int] = {}
    occupied: dict[int, str] = {}
    limit = byte_length * 8 if isinstance(byte_length, int) and byte_length > 0 else None

    for index, raw in enumerate(raw_fields):
        if isinstance(raw, str):
            raw = {"id": raw}
        if not isinstance(raw, dict):
            continue
        field_id = str(
            raw.get("id") or raw.get("field_id") or raw.get("key") or raw.get("name") or ""
        ).strip()
        if not field_id:
            continue
        if field_id not in grouped:
            grouped[field_id] = {
                "id": field_id,
                "name": str(raw.get("name") or raw.get("label") or field_id),
                "segments": [],
                "parts": [],
                "explicit_int": None,
                "declared_bits": "",
            }
            first_seen[field_id] = index
        entry = grouped[field_id]
        explicit_int = _as_int(raw.get("current_int", raw.get("int", raw.get("value_int"))))
        if explicit_int is not None and entry["explicit_int"] is None:
            entry["explicit_int"] = explicit_int

        start = _as_int(raw.get("start_bit"))
        length = _as_int(raw.get("bit_length"))
        if start is not None and length is not None:
            start, length = int(start), int(length)
            if start < 0 or length < 1:
                raise ValueError(f"字段 {field_id} 的 start_bit/bit_length 非法: {start}/{length}")
            if limit is not None and (start >= limit or start + length > limit):
                raise ValueError(
                    f"字段 {field_id} 超出 {byte_length} 字节配置范围: bit [{start}, {start + length})"
                )
            bits = _profile_bit_string(
                raw.get("value") if raw.get("value") is not None else raw.get("bits"),
                length,
                f"字段 {field_id} 的 value",
            )
            for offset in range(length):
                absolute = start + offset
                owner = occupied.get(absolute)
                if owner is not None:
                    raise ValueError(f"字段 {field_id} 在 bit {absolute} 与字段 {owner} 重叠")
                occupied[absolute] = field_id
            entry["segments"].append((start, length))
            entry["parts"].append((start, bits))
            continue

        # Simple summary schema: an explicit total_bits/segments/current_bits triple.
        explicit_segments = raw.get("segments")
        segments: list[tuple[int, int]] = []
        segment_bits: list[tuple[int, str]] = []
        if isinstance(explicit_segments, (list, tuple)):
            for item in explicit_segments:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    seg_start = _as_int(item[0])
                    seg_len = _as_int(item[1])
                    if seg_start is not None and seg_len:
                        segments.append((int(seg_start), int(seg_len)))
                    continue
                if isinstance(item, dict):
                    seg_start = _as_int(item.get("start_bit"))
                    seg_len = _as_int(item.get("bit_length"))
                    if seg_start is not None and seg_len:
                        segments.append((int(seg_start), int(seg_len)))
                        segment_bits.append(
                            (int(seg_start), _bits_text(item.get("bits", item.get("value"))))
                        )
                    continue
                if isinstance(item, str) and item.strip():
                    segments.append((len(segments), len(item.strip())))
                    segment_bits.append((len(segments) - 1, _bits_text(item)))
        current_bits = _bits_text(
            raw.get("current_bits")
            if raw.get("current_bits") is not None
            else raw.get("bits", raw.get("value_bits", raw.get("current")))
        )
        if current_bits and not entry["declared_bits"]:
            entry["declared_bits"] = current_bits
        explicit_total = _as_int(raw.get("total_bits"))
        if segments:
            entry["segments"].extend(segments)
            entry["parts"].extend(segment_bits)
        elif explicit_total:
            entry["segments"].append((0, int(explicit_total)))
            if current_bits:
                entry["parts"].append((0, current_bits.rjust(int(explicit_total), "0")))
            # No bit evidence at all (only ``total_bits`` + ``current_int``): keep the
            # explicit integer instead of padding zeros that would overwrite it.
        elif current_bits:
            entry["segments"].append((0, len(current_bits)))
            entry["parts"].append((0, current_bits))

    order = sorted(
        grouped,
        key=lambda fid: (
            min((segment[0] for segment in grouped[fid]["segments"]), default=0),
            first_seen[fid],
        ),
    )
    fields: list[dict[str, Any]] = []
    for field_id in order:
        entry = grouped[field_id]
        segments = sorted(entry["segments"], key=lambda segment: segment[0])
        parts = sorted(entry["parts"], key=lambda part: part[0])
        bits = "".join(part[1] for part in parts) or entry["declared_bits"]
        total_bits = sum(length for _start, length in segments) or len(bits)
        explicit_int = entry.get("explicit_int")
        if entry["parts"] or bits:
            # Bit evidence (segments / explicit bit-string) always wins: it is exact.
            current_int = _field_int(bits)
        elif explicit_int is not None:
            # Summary-only entry: the explicit integer is the truth, and its LSB-first
            # bits are derived from it (never the other way round).
            current_int = int(explicit_int)
            if total_bits:
                if not 0 <= current_int < (1 << int(total_bits)):
                    raise ValueError(
                        f"字段 {field_id} 的 current_int={current_int} 超出 {total_bits} 位无符号范围"
                    )
                bits = "".join(
                    "1" if (current_int >> k) & 1 else "0" for k in range(int(total_bits))
                )
        else:
            current_int = 0
        fields.append(
            {
                "id": field_id,
                "name": entry["name"],
                "total_bits": int(total_bits),
                "segments": [[int(start), int(length)] for start, length in segments],
                "current_bits": bits,
                "current_int": current_int,
            }
        )
    return fields


def _summary_from_profile_object(profile: Any) -> dict[str, Any] | None:
    """Build the summary from a ``DetectorConfigProfile``-like object (``None`` if unusable)."""
    reader = getattr(profile, "list_fields", None)
    if not callable(reader):
        return None
    try:
        listed = reader()
    except Exception:
        return None
    if not isinstance(listed, (list, tuple)):
        return None
    fields: list[dict[str, Any]] = []
    for entry in listed:
        if not isinstance(entry, dict):
            return None
        segments: list[list[int]] = []
        for item in entry.get("segments") or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                segments.append([int(item[0]), int(item[1])])
        fields.append(
            {
                "id": str(entry.get("id") or ""),
                "name": str(entry.get("name") or entry.get("id") or ""),
                "total_bits": int(entry.get("total_bits") or 0),
                "segments": segments,
                "current_bits": str(entry.get("current_bits") or ""),
                "current_int": int(entry.get("current_int") or 0),
            }
        )
    mode = str(
        getattr(profile, "integration_time_mode", getattr(profile, "integration_mode", "")) or ""
    ).strip().lower()
    integration_ids = [str(item) for item in getattr(profile, "integration_field_ids", ()) or ()]
    blank_ids = [str(item) for item in getattr(profile, "blank_field_ids", ()) or ()]
    return _finish_profile_summary(
        detector_id=str(getattr(profile, "detector_id", "") or ""),
        detector_name=str(getattr(profile, "detector_name", "") or ""),
        revision=str(getattr(profile, "revision", "") or ""),
        schema_version=_as_int(getattr(profile, "schema_version", 1)),
        mode=mode,
        integration_ids=integration_ids,
        blank_ids=blank_ids,
        command=getattr(profile, "command", 0x52),
        byte_length=_as_int(getattr(profile, "byte_length", 0)),
        fields=fields,
    )


def _finish_profile_summary(
    *,
    detector_id: str,
    detector_name: str,
    revision: str,
    schema_version: int | None,
    mode: str,
    integration_ids: list[str],
    blank_ids: list[str],
    command: Any,
    byte_length: int | None,
    fields: list[dict[str, Any]],
) -> dict[str, Any]:
    """Shared tail: integration-mode inference, blank fields, byte length and command."""
    if schema_version != 1:
        raise ValueError(f"不支持的探测器配置 schema_version: {schema_version!r}")
    if mode not in ("default", "fields"):
        mode = "default"
    if not blank_ids:
        blank_ids = [
            field["id"]
            for field in fields
            if not field["current_bits"] or set(field["current_bits"]) <= {"0"}
        ]
    total_bits = sum(int(field["total_bits"]) for field in fields)
    if byte_length is None or byte_length <= 0:
        byte_length = math.ceil(total_bits / 8) if total_bits > 0 else 0
    return {
        "ok": True,
        "detector_id": detector_id,
        "detector_name": detector_name,
        "revision": revision,
        "integration_mode": mode,
        "integration_field_ids": integration_ids,
        "blank_field_ids": blank_ids,
        "command": _normalize_command(command),
        "byte_length": int(byte_length),
        "fields": fields,
    }


def inspect_detector_profile(profile_path: str | Path) -> dict[str, Any]:
    """Read-only summary of a detector ``0x52`` CC configuration profile (``.jsonc``).

    Returns the detector identity plus every ``config_data.fields`` entry (grouped across
    non-contiguous segments) with its ``id`` / ``name`` / ``total_bits`` / ``segments`` /
    ``current_bits`` / ``current_int``, the ``integration_mode`` (``default`` vs
    ``fields``), the integration/blank field ids, the CC ``command`` and the payload
    ``byte_length``.  An agent can therefore inspect a profile *before* editing
    ``project.json`` or a station file.

    The optional ``ir_test_runner.detector_profile.DetectorConfigProfile`` model is used
    when it is importable; otherwise a self-contained JSONC parser produces the identical
    summary (so this tool works on branches/installs without the profile model).

    Raises :class:`FileNotFoundError` for a missing file and :class:`ValueError` for a
    malformed / unsupported document (the MCP wrapper turns both into ``ok=False``).
    """
    path = Path(profile_path)
    if not path.is_file():
        raise FileNotFoundError(f"探测器配置文件不存在: {path}")
    text = path.read_text(encoding="utf-8-sig")

    factory = _detector_profile_model()
    if factory is not None:
        # Only a missing model (``ImportError``) may fall back to the local parser.  A
        # ``ValueError`` / ``FileNotFoundError`` / ``OSError`` raised by the model is the
        # authoritative answer and must propagate unchanged.
        loader = getattr(factory, "from_jsonc_file", None)
        profile = loader(path) if callable(loader) else None
        if profile is None:
            text_loader = getattr(factory, "from_jsonc_text", None)
            if callable(text_loader):
                profile = text_loader(text)
        if profile is not None:
            summary = _summary_from_profile_object(profile)
            if summary is not None:
                return {"ok": True, "profile_path": str(path), **summary}

    document = _parse_jsonc(text)
    if not isinstance(document, dict):
        raise ValueError("探测器配置根节点必须是 JSON 对象")
    schema_version = _as_int(document.get("schema_version", 1))
    if schema_version != 1:
        raise ValueError(f"不支持的探测器配置 schema_version: {document.get('schema_version')!r}")

    detector_node = document.get("detector")
    detector: dict[str, Any] = dict(detector_node) if isinstance(detector_node, dict) else {}
    config_node = document.get("config_data")
    config: dict[str, Any] = dict(config_node) if isinstance(config_node, dict) else document
    if isinstance(config_node, dict):
        raw_fields = config.get("fields")
        if not isinstance(raw_fields, (list, tuple)) or not raw_fields:
            raise ValueError("config_data.fields 必须是非空数组")
    integration_node = document.get("integration_time_config")
    integration: dict[str, Any] = (
        dict(integration_node) if isinstance(integration_node, dict) else {}
    )

    def _first_text(*values: Any) -> str:
        for value in values:
            text_value = str(value or "").strip()
            if text_value:
                return text_value
        return ""

    def _id_list(*values: Any) -> list[str]:
        for value in values:
            if isinstance(value, (list, tuple)):
                return [str(item).strip() for item in value if str(item).strip()]
        return []

    byte_length_hint = _as_int(config.get("byte_length", config.get("payload_bytes")))
    fields = _group_profile_fields(config.get("fields"), byte_length=byte_length_hint)
    command = _normalize_command(config.get("command", config.get("cmd_hex", "0x52")))
    if command != "0x52":
        # The only configuration blob command; same strictness as DetectorConfigProfile.
        raise ValueError(f"config_data.command 必须是 0x52（配置块命令），当前 {command}")
    summary = _finish_profile_summary(
        detector_id=_first_text(
            detector.get("id"), document.get("detector_id"), document.get("detector")
        ),
        detector_name=_first_text(
            detector.get("name"), document.get("detector_name"), document.get("name")
        ),
        revision=_first_text(
            detector.get("revision"), document.get("revision"), document.get("rev")
        ),
        schema_version=schema_version,
        mode=str(
            integration.get("mode")
            or integration.get("integration_mode")
            or config.get("integration_mode")
            or ""
        ).strip().lower(),
        integration_ids=_id_list(
            integration.get("integration_field_ids"),
            integration.get("integration_fields"),
            config.get("integration_field_ids"),
        ),
        blank_ids=_id_list(
            integration.get("blank_field_ids"),
            integration.get("blank_fields"),
            config.get("blank_field_ids"),
        ),
        command=command,
        byte_length=byte_length_hint,
        fields=fields,
    )
    return {"ok": True, "profile_path": str(path), **summary}


def _validate_project_model(
    project: ProjectSpec,
    root: Path,
    *,
    pending_script_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Validate an in-memory project model, resolving script paths against ``root``.

    Splitting the model checks out of :func:`validate_ws_project` lets callers validate a
    candidate project that is **not** on disk yet (``edit_ws_project``) while still
    checking its scripts against the real project root, so editing a project that owns
    external ``scripts/*.py`` files no longer requires copying those files to a temp dir.

    ``pending_script_paths`` declares scripts that this same atomic batch is about to write
    (``upsert_script``).  They are treated as present, which is exactly what makes
    ``upsert_script`` + ``add_flow`` + ``add_widget`` validatable in **one** atomic call
    without touching disk first.
    """
    registry = create_runner_registry()
    issues = validate_project(project, registry)
    errors = [_format_issue(issue) for issue in issues if issue.severity == "error"]
    warnings = [_format_issue(issue) for issue in issues if issue.severity == "warning"]

    flow_ids = {flow.id for flow in project.flows}
    declared_vars = _declared_variables(project)

    resolved_root = Path(root).resolve()
    pending_keys: set[str] = set()
    for raw in pending_script_paths or ():
        candidate = Path(str(raw))
        target = (
            candidate.resolve()
            if candidate.is_absolute()
            else resolve_project_script_path(resolved_root, str(raw))
        )
        pending_keys.add(os.path.normcase(str(target)))

    for script in project.scripts:
        rel = Path(script.path)
        if rel.is_absolute() or ".." in rel.parts:
            errors.append(f"[script] {script.id}: 脚本路径必须为工程内相对路径: {script.path}")
            continue
        target = resolved_root / rel
        if os.path.normcase(str(target.resolve())) in pending_keys:
            continue  # written by this very batch, validated from memory
        if not target.is_file():
            errors.append(f"[script] {script.id}: 工程内缺少脚本文件: {script.path}")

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
            raw_source = _text((widget.bind or {}).get("source"))
            if raw_source:
                norm = _strip_source_prefix(raw_source)
                if norm and norm not in declared_vars and norm not in LIVE_FRAME_METRIC_SOURCES:
                    warnings.append(
                        f"[binding] {widget.id}: 数据源 '{raw_source}' 未在工程流程输出或参数中声明（若为动态脚本来源可忽略）"
                    )
            siblings.setdefault(widget.parent_id, []).append(widget)

        for group in siblings.values():
            drawable = [widget for widget in group if widget.kind not in CONTAINER_KINDS]
            for left_index in range(len(drawable)):
                for right_index in range(left_index + 1, len(drawable)):
                    first, second = drawable[left_index], drawable[right_index]
                    if _rect_overlaps(first, second):
                        warnings.append(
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

    Always force ``QT_QPA_PLATFORM=offscreen`` so inheriting ``windows`` from a parent
    desktop shell can never pop a visible window during background preview rendering.
    """
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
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


def _paint_sample_frames(
    window: Any,
    sample_frames: dict[str, Any] | None,
    page_index: int = 0,
) -> list[str]:
    """Paint ``sample_frames`` into the active page's ``plot2d`` widgets.

    Matching is scoped to ``page_index`` so two pages that bind a ``plot2d`` to the same
    source (e.g. ``live``) never steal each other's frame: widget ids are tried first,
    then the page-scoped source candidates.  Returns the rendered widget ids.
    """
    frames = {str(key): value for key, value in (sample_frames or {}).items()}
    if not frames:
        return []
    records = [
        record
        for record in window.bound_widgets
        if record.spec.kind == "plot2d"
        and int(getattr(record, "page_index", page_index)) == int(page_index)
    ]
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


def _validate_preview_output_path(output_png: Path, project_root: Path) -> Path:
    """Guard preview writes against clobbering project files or non-PNG targets."""
    if not output_png.name:
        raise ValueError("output_png 必须包含文件名")
    if output_png.suffix.lower() != ".png":
        raise ValueError(f"预览输出必须是 .png 文件，拒绝写入: {output_png.name}")
    resolved_target = output_png.resolve()
    resolved_root = project_root.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError:
        return resolved_target
    raise ValueError(f"禁止将预览图写入工程目录内部（防止覆盖工程文件）: {output_png}")


def _atomic_save_png(pixmap: Any, output_png: Path, *, project_root: Path | None = None) -> None:
    """Save ``pixmap`` as PNG via a temp file in the target folder, then ``os.replace``."""
    if project_root is not None:
        output_png = _validate_preview_output_path(output_png, project_root)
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
    # One locked snapshot: the preview must never mix an old manifest with a new script.
    project, _revision = load_project_snapshot(root)
    target = _validate_preview_output_path(Path(output_png).expanduser(), root)

    app = _ensure_qapp()
    _align_qtawesome_binding()
    from ir_test_runner.ws_runner_window import WsRunnerWindow, load_runner_theme

    window = WsRunnerWindow(project, simulation=True)
    try:
        if dark and not getattr(window, "_dark_theme", False):
            window.toggle_theme()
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

        rendered_plot2d = _paint_sample_frames(window, sample_frames, int(page_index))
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


# --------------------------------------------------------------------------- revision & shared edit
_ALLOWED_WIDGET_PATCH_KEYS: frozenset[str] = frozenset(
    {"title", "x", "y", "w", "h", "parent_id", "props", "bind"}
)
_ALLOWED_WIDGET_CREATE_KEYS: frozenset[str] = frozenset(
    {"id", "kind", "title", "x", "y", "w", "h", "parent_id", "props", "bind"}
)
_BUILTIN_RUNTIME_VARS: frozenset[str] = frozenset(
    {
        "live",
        "live_frame",
        "live_view_on",
        "detector_on",
        "cooler_on",
        "detector_voltage",
        "cooler_voltage",
        "last_module",
    }
)
#: Fields an ``upsert_script`` entry may carry (content travels as a sibling key).
_ALLOWED_SCRIPT_KEYS: frozenset[str] = frozenset({"id", "name", "path", "entry"})
#: Fields an ``add_flow`` entry may carry; nested nodes are parsed recursively.
_ALLOWED_FLOW_KEYS: frozenset[str] = frozenset({"id", "name", "group", "nodes"})
#: Fields an ``update_flow`` patch may carry.
_ALLOWED_FLOW_PATCH_KEYS: frozenset[str] = frozenset({"name", "nodes"})
#: Fields one ``FlowNodeSpec`` (including nested children) may carry.
_ALLOWED_FLOW_NODE_KEYS: frozenset[str] = frozenset(
    {"id", "module_id", "name", "params", "execution", "result", "children"}
)


def project_revision(project_dir: Path | str, *, manifest_bytes: bytes | None = None) -> str:
    """Return the Designer-compatible SHA-256 revision of a project directory.

    Delegates to :func:`ir_test_designer.core.project.project_revision`, so MCP and the
    Designer report byte-identical revisions: the hash covers ``project.json`` **and**
    every external ``scripts/*.py`` file it references.  Editing a script therefore
    changes the revision immediately, even when ``project.json`` itself is unchanged.
    """
    return _core_project_revision(project_dir, manifest_bytes=manifest_bytes)


def _strip_source_prefix(source: str) -> str:
    value = str(source or "").strip()
    for prefix in ("vars.", "var.", "ctx.", "$"):
        if value.startswith(prefix):
            value = value[len(prefix) :].strip()
    return value


def _declared_variables(project: ProjectSpec) -> set[str]:
    """Collect every variable name declared by parameters or flow node output mappings."""
    declared: set[str] = set(_BUILTIN_RUNTIME_VARS)
    for param in project.parameters:
        if param.name:
            declared.add(param.name)
    for flow in (*project.flows, *project.subflows):
        for node in _iter_nodes(flow.nodes):
            params = node.params or {}
            mapping = params.get("_output_to_vars")
            if isinstance(mapping, dict):
                for target in mapping.values():
                    name = _text(target)
                    if name:
                        declared.add(name)
            into_var = _text(params.get("into_var"))
            if into_var:
                declared.add(into_var)
            var_name = _text(params.get("var_name"))
            if var_name:
                declared.add(var_name)
    return declared


def _project_write_lock(
    project_dir: Path | str, timeout_s: float = 10.0
) -> AbstractContextManager[None]:
    """Return the Designer's shared cross-process project lock.

    Delegating to :func:`ir_test_designer.core.project.project_write_lock` guarantees the
    Designer, this module, the MCP server and any external editor serialise on the *same*
    lock handle (same in-process RLock and same lock file) instead of two disjoint locks
    that could each believe they own the project.
    """
    return _core_project_write_lock(project_dir, timeout_s=timeout_s)


def _unknown_fields(mapping: Mapping[str, Any], allowed: frozenset[str], *, op: str) -> None:
    """Reject typo'd keys instead of silently dropping them."""
    unknown = sorted(set(mapping) - set(allowed))
    if unknown:
        raise ValueError(f"{op} 包含未知字段 {unknown}（允许: {sorted(allowed)}）")


def _flow_node_from_dict(data: Any, *, location: str) -> FlowNodeSpec:
    """Strict recursive parser for one flow node (unknown fields rejected, ids mandatory)."""
    if not isinstance(data, dict):
        raise ValueError(f"{location} 必须是对象")
    _unknown_fields(data, _ALLOWED_FLOW_NODE_KEYS, op=location)
    node_id = _text(data.get("id"))
    if not node_id:
        raise ValueError(f"{location} 缺少 id")
    module_id = _text(data.get("module_id"))
    if not module_id:
        raise ValueError(f"{location} 缺少 module_id")
    params = data.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError(f"{location}.params 必须是对象")
    children_data = data.get("children")
    if children_data is None:
        children_data = []
    if not isinstance(children_data, list):
        raise ValueError(f"{location}.children 必须是数组")
    return FlowNodeSpec(
        id=node_id,
        module_id=module_id,
        name=str(data.get("name") or ""),
        params=dict(params),
        execution=_text(data.get("execution")) or "on_prev_success",
        result=_text(data.get("result")) or "self",
        children=[
            _flow_node_from_dict(child, location=f"{location}.children[{index}]")
            for index, child in enumerate(children_data)
        ],
    )


def _flow_from_dict(data: Any, *, op: str) -> FlowSpec:
    """Strict parser for a new flow (``add_flow``), including nested nodes."""
    if not isinstance(data, dict):
        raise ValueError(f"{op} 缺少 flow 对象")
    _unknown_fields(data, _ALLOWED_FLOW_KEYS, op=op)
    flow_id = _text(data.get("id"))
    if not flow_id:
        raise ValueError(f"{op}.flow 缺少 id")
    nodes_data = data.get("nodes")
    if nodes_data is None:
        nodes_data = []
    if not isinstance(nodes_data, list):
        raise ValueError(f"{op}.flow.nodes 必须是数组")
    return FlowSpec(
        id=flow_id,
        name=str(data.get("name") or "未命名流程"),
        group=str(data.get("group") or "默认分组"),
        nodes=[
            _flow_node_from_dict(node, location=f"{op}.flow.nodes[{index}]")
            for index, node in enumerate(nodes_data)
        ],
    )


def _script_path_key(root: Path, rel_path: str) -> str:
    """Case-insensitive identity of a script path (Windows-safe collision detection)."""
    return os.path.normcase(str(resolve_project_script_path(root, rel_path)))


def edit_ws_project(
    project_dir: Path | str,
    operations: list[dict[str, Any]],
    *,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Atomically apply structured edits to ``project.json`` with optimistic-lock revision guard.

    Shared by MCP, CLI, and external tools so concurrent editors (e.g. Codex + Pi) never
    silently overwrite each other or rewrite untouched ``scripts/*.py`` files.

    Supported operations (all validated against the **final candidate graph** before a byte
    is written, so a single batch may create a script, the flow that calls it and the button
    that starts the flow):

    * ``add_widget`` / ``update_widget`` / ``remove_widget`` / ``update_parameter``;
    * ``upsert_script`` — ``{"op", "script": {id, name, path, entry}, "content",
      "allow_overwrite_untracked"}``: pre-flight ``ast`` syntax + zero-Qt + top-level
      ``def <entry>`` guard, ``scripts/*.py`` path confinement, and a refusal to silently
      overwrite an untracked orphan file left on disk by an earlier ``delete_file=false``;
    * ``delete_script`` — ``{"op", "script_id", "delete_file"}``: refused while any flow or
      subflow node still references the script;
    * ``add_flow`` — ``{"op", "flow": {...}}``: rejects a duplicate flow id and parses nested
      ``FlowNodeSpec`` children with unknown-field rejection;
    * ``update_flow`` — ``{"op", "flow_id", "patch": {"name"?, "nodes"?}}``.

    The baseline ``(revision, model)`` comes from the Designer's own atomic snapshot, so the
    revision hashes ``project.json`` **and** external scripts.  Mutation + validation + save
    run under the Designer's shared cross-process lock, and the revision is re-checked right
    before the commit: any write that landed in between yields ``conflict=True`` with nothing
    written.  The commit writes only ``project.json`` plus the scripts this batch touched
    (``save_project(only_script_ids=…)``), and the returned ``revision`` is recomputed from
    the bytes now on disk.
    """
    if not isinstance(operations, list) or not operations:
        raise ValueError("operations 必须是非空列表")

    root = Path(project_dir).resolve()
    # The baseline revision + model come from one core snapshot (which locks internally),
    # so they always describe the same manifest *and* external script state.
    base_rev, project = _read_project_snapshot(root)
    if expected_revision is not None and str(expected_revision).strip():
        expected = str(expected_revision).strip()
        if base_rev != expected:
            return {
                "saved": False,
                "conflict": True,
                "expected_revision": expected,
                "current_revision": base_rev,
                "applied": [],
                "reason": "工程在读取后已被其他写入方修改，请重新 inspect 后基于最新修订号重试",
            }

    # The cross-process lock is not reentrant, so it is taken only for the commit phase
    # (mutation + validation + save).  Re-checking the revision here turns any write that
    # landed between the snapshot and this commit into a conflict instead of a lost edit.
    with _project_write_lock(root):
        current_rev = project_revision(root)
        if current_rev != base_rev:
            return {
                "saved": False,
                "conflict": True,
                "expected_revision": base_rev,
                "current_revision": current_rev,
                "applied": [],
                "reason": "工程在读取后已被其他写入方修改，请重新 inspect 后基于最新修订号重试",
            }

        candidate = deepcopy(project)
        applied: list[str] = []
        touched_script_ids: list[str] = []
        pending_script_paths: list[str] = []
        deleted_script_paths: list[str] = []
        baseline_script_keys = {
            _script_path_key(root, script.path) for script in project.scripts
        }

        for raw_op in operations:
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
                unknown = sorted(set(w_data) - _ALLOWED_WIDGET_CREATE_KEYS)
                if unknown:
                    raise ValueError(
                        f"add_widget 包含未知字段 {unknown}（允许: {sorted(_ALLOWED_WIDGET_CREATE_KEYS)}）"
                    )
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
                unknown = sorted(set(patch) - _ALLOWED_WIDGET_PATCH_KEYS)
                if unknown:
                    raise ValueError(
                        f"update_widget 包含未知字段 {unknown}（允许: {sorted(_ALLOWED_WIDGET_PATCH_KEYS)}）"
                    )
                target = next((w for p in candidate.pages for w in p.widgets if w.id == wid), None)
                if target is None:
                    raise ValueError(f"未找到控件: {wid}")
                for field in ("title", "x", "y", "w", "h", "parent_id"):
                    if field in patch:
                        setattr(target, field, patch[field])
                if "props" in patch:
                    if not isinstance(patch["props"], dict):
                        raise ValueError("update_widget.patch.props 必须是对象")
                    target.props = {**(target.props or {}), **patch["props"]}
                if "bind" in patch:
                    if not isinstance(patch["bind"], dict):
                        raise ValueError("update_widget.patch.bind 必须是对象")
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
            elif kind == "upsert_script":
                script_data = raw_op.get("script")
                if not isinstance(script_data, dict):
                    raise ValueError("upsert_script 缺少 script 对象")
                _unknown_fields(script_data, _ALLOWED_SCRIPT_KEYS, op="upsert_script")
                script_id = _text(script_data.get("id"))
                if not script_id:
                    raise ValueError("upsert_script.script 缺少 id")
                rel_path = _text(script_data.get("path")) or f"scripts/{script_id}.py"
                target_path = resolve_project_script_path(root, rel_path)
                if target_path.exists() and not target_path.is_file():
                    raise ValueError(f"脚本目标不是常规文件: {rel_path}")
                content = raw_op.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError(f"upsert_script 缺少 content 文本: {script_id}")
                script_entry = _text(script_data.get("entry")) or "run"
                # Pre-flight contract: valid syntax, zero Qt, top-level ``def <entry>``.
                validate_script_source(content, script_entry)
                target_key = os.path.normcase(str(target_path))
                for other in candidate.scripts:
                    if other.id == script_id:
                        continue
                    if _script_path_key(root, other.path) == target_key:
                        raise ValueError(
                            f"重复的脚本路径（大小写不敏感冲突）: {rel_path} 已被 {other.id} 使用"
                        )
                allow_overwrite = raw_op.get("allow_overwrite_untracked") is True
                if (
                    target_path.exists()
                    and target_key not in baseline_script_keys
                    and not allow_overwrite
                ):
                    raise ValueError(
                        f"目标脚本文件已存在但未被工程清单跟踪（无主文件），默认拒绝静默覆盖: "
                        f"{rel_path}；如确认覆盖请显式传 allow_overwrite_untracked=true"
                    )
                existing = next(
                    (item for item in candidate.scripts if item.id == script_id), None
                )
                if existing is None:
                    candidate.scripts.append(
                        ScriptSpec(
                            id=script_id,
                            name=_text(script_data.get("name")) or script_id,
                            path=rel_path,
                            entry=script_entry,
                            content=content,
                        )
                    )
                else:
                    existing.name = _text(script_data.get("name")) or existing.name
                    existing.path = rel_path
                    existing.entry = script_entry
                    existing.content = content
                if script_id not in touched_script_ids:
                    touched_script_ids.append(script_id)
                if rel_path not in pending_script_paths:
                    pending_script_paths.append(rel_path)
                applied.append(f"upsert_script:{script_id}")
            elif kind == "delete_script":
                script_id = _text(raw_op.get("script_id"))
                if not script_id:
                    raise ValueError("delete_script 需要 script_id")
                script = next(
                    (item for item in candidate.scripts if item.id == script_id), None
                )
                if script is None:
                    raise ValueError(f"未找到待删除脚本: {script_id}")
                references = find_references(candidate, "script", script_id)
                if references:
                    detail = "；".join(
                        f"{ref_kind}:{ref_id}" for ref_kind, ref_id, _desc in references
                    )
                    raise ValueError(
                        f"脚本仍被流程引用，禁止删除: {script_id}（{detail}）"
                    )
                remove_file = raw_op.get("delete_file") is True
                script_path = script.path
                candidate.scripts = [
                    item for item in candidate.scripts if item.id != script_id
                ]
                if remove_file:
                    remaining_keys = {
                        _script_path_key(root, other.path) for other in candidate.scripts
                    }
                    if _script_path_key(root, script_path) not in remaining_keys:
                        deleted_script_paths.append(script_path)
                if script_id in touched_script_ids:
                    touched_script_ids.remove(script_id)
                applied.append(f"delete_script:{script_id}")
            elif kind == "add_flow":
                flow = _flow_from_dict(raw_op.get("flow"), op="add_flow")
                existing_ids = {item.id for item in (*candidate.flows, *candidate.subflows)}
                if flow.id in existing_ids:
                    raise ValueError(f"流程 ID 已存在: {flow.id}")
                candidate.flows.append(flow)
                applied.append(f"add_flow:{flow.id}")
            elif kind == "update_flow":
                flow_id = _text(raw_op.get("flow_id"))
                patch = raw_op.get("patch")
                if not flow_id or not isinstance(patch, dict):
                    raise ValueError("update_flow 需要 flow_id 和 patch 对象")
                _unknown_fields(patch, _ALLOWED_FLOW_PATCH_KEYS, op="update_flow")
                flow = next((item for item in candidate.flows if item.id == flow_id), None)
                if flow is None:
                    raise ValueError(f"未找到流程: {flow_id}")
                if "name" in patch:
                    flow.name = str(patch.get("name") or flow.name)
                if "nodes" in patch:
                    nodes_data = patch.get("nodes")
                    if not isinstance(nodes_data, list):
                        raise ValueError("update_flow.patch.nodes 必须是数组")
                    flow.nodes = [
                        _flow_node_from_dict(node, location=f"update_flow.nodes[{index}]")
                        for index, node in enumerate(nodes_data)
                    ]
                applied.append(f"update_flow:{flow_id}")
            else:
                raise ValueError(f"不支持的操作类型: {kind}")

        # Validate the in-memory candidate against the real root so external scripts
        # referenced by the manifest resolve there; scripts created by this batch are
        # validated from memory (``pending_script_paths``), nothing is copied or written yet.
        validation = _validate_project_model(
            candidate, root, pending_script_paths=pending_script_paths
        )

        if not validation["ok"]:
            return {
                "saved": False,
                "conflict": False,
                "revision": current_rev,
                "applied": applied,
                "validation": validation,
                "reason": "校验未通过，未写入磁盘",
            }

        save_project(
            candidate,
            root,
            only_script_ids=touched_script_ids,
            delete_script_paths=deleted_script_paths or None,
        )
        new_rev = project_revision(root)
        return {
            "saved": True,
            "conflict": False,
            "previous_revision": current_rev,
            "revision": new_rev,
            "applied": applied,
            "scripts_written": list(touched_script_ids),
            "script_files_deleted": list(deleted_script_paths),
            "validation": validation,
        }
