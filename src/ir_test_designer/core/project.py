"""Pure-Python project document model and atomic persistence for WS-Designer."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Iterable, Iterator, Mapping
from uuid import uuid4


SCHEMA_VERSION = 1

#: Every ``bind`` key a widget may legitimately carry across the shipped repository.
#:
#: Audited from ``examples/**/project.json``, ``examples/production-studio/layout.json``,
#: ``tests/`` widget literals and every ``bind`` read in ``src/`` (designer + runner):
#:
#: * canonical / legacy reference aliases: ``flow`` / ``flow_id``, ``param`` / ``param_id``,
#:   ``command`` (module id), ``source`` (runtime variable);
#: * resource / measurement metadata: ``resource_id``, ``channel``, ``role``, ``unit``,
#:   ``format``, ``field_id``, ``feature``;
#: * chart hints: ``series``, ``columns``, ``x_source``, ``y_source``, ``x``, ``y``;
#: * command arguments: ``args``.
#:
#: A key outside this set is a typo (``paramm``, ``flow_idd``, ``paramID`` …) that would
#: otherwise bind nothing while the project still "validates": it must fail loudly.
KNOWN_WIDGET_BIND_KEYS: frozenset[str] = frozenset(
    {
        "flow",
        "flow_id",
        "param",
        "param_id",
        "command",
        "source",
        "resource_id",
        "channel",
        "role",
        "unit",
        "format",
        "field_id",
        "feature",
        "series",
        "columns",
        "x_source",
        "y_source",
        "x",
        "y",
        "args",
    }
)


def _bind_mapping(bind: Any) -> Mapping[str, Any]:
    """``bind`` as a read-only mapping (junk from an agent patch never raises)."""
    return bind if isinstance(bind, Mapping) else {}


def _bind_text(value: Any) -> str:
    """Trimmed text of one ``bind`` value (``None``/containers yield ``""``)."""
    if value is None or isinstance(value, (dict, list, tuple, set, frozenset)):
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def _resolve_param_target(
    value: Any, by_id: Mapping[str, str], by_name: Mapping[str, str]
) -> str:
    """Canonical ``ParamSpec.id`` for a ``bind.param``/``param_id`` value (or ``""``)."""
    text = _bind_text(value)
    if not text:
        return ""
    return by_id.get(text) or by_name.get(text) or ""


def canonical_bind_param(bind: Mapping[str, Any] | None) -> str:
    """Parameter a widget binds to, resolving both accepted aliases.

    Precedence mirrors the live runtime (``ws_runner_window._binding_var``): the legacy
    ``param_id`` wins over ``param`` so design-time validation can never disagree with the
    value the runner actually writes into ``runtime_vars``.
    """
    source = _bind_mapping(bind)
    return _bind_text(source.get("param_id")) or _bind_text(source.get("param"))


def canonical_bind_flow(bind: Mapping[str, Any] | None) -> str:
    """Flow a widget dispatches, resolving both accepted aliases.

    Precedence mirrors the live runtime (``ws_runner_window``): ``flow`` wins over the
    legacy ``flow_id``.
    """
    source = _bind_mapping(bind)
    return _bind_text(source.get("flow")) or _bind_text(source.get("flow_id"))


def normalize_widget_bind(bind: Mapping[str, Any] | None) -> dict[str, Any]:
    """Canonical, JSON-safe copy of a widget ``bind`` map.

    Aliases collapse onto the canonical names (``flow`` / ``param``) using the runtime
    precedence, blank values are dropped, and unknown keys are preserved verbatim —
    normalization never hides a typo, it only gives callers one shape to compare against.
    This helper is **not** applied by :meth:`WidgetSpec.to_dict` / ``from_dict``: the stored
    document keeps its original keys so ``project_revision`` digests stay stable.
    """
    source = _bind_mapping(bind)
    normalized: dict[str, Any] = {}
    for key, value in source.items():
        name = str(key)
        if name in ("flow", "flow_id", "param", "param_id"):
            continue
        if value is None:
            continue
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            normalized[name] = text
            continue
        normalized[name] = value
    flow = canonical_bind_flow(source)
    if flow:
        normalized["flow"] = flow
    param = canonical_bind_param(source)
    if param:
        normalized["param"] = param
    return normalized


def widget_bind_problems(project: ProjectSpec) -> list[tuple[str, str]]:
    """Strict ``bind`` contract violations as ``(widget_id, message)`` pairs.

    Covers the three silent-typo classes the schema contract must reject:
    an unknown ``bind`` key, an alias pair that resolves to two different targets, and a
    dangling ``flow`` / ``flow_id`` / ``param`` / ``param_id`` reference. A parameter may be
    referenced by ``ParamSpec.id`` **or** its display ``name`` (shipped projects use both),
    so an alias pair is compared **after** resolution: ``param="gain"`` +
    ``param_id="prm_gain"`` pointing at the same parameter is not a conflict.
    """
    flow_targets = {flow.id for flow in (*project.flows, *project.subflows)}
    param_ids = {param.id: param.id for param in project.parameters}
    param_names = {
        param.name: param.id for param in project.parameters if param.name
    }
    problems: list[tuple[str, str]] = []
    for page in project.pages:
        for widget in page.widgets:
            bind = widget.bind or {}
            for key in sorted(str(key) for key in bind):
                if key not in KNOWN_WIDGET_BIND_KEYS:
                    problems.append((widget.id, f"控件 {widget.id} 包含未知绑定键: {key}"))

            # -- flow aliases (``flow`` wins at runtime, ids only) --------------
            flow_aliases = {
                alias: _bind_text(bind.get(alias))
                for alias in ("flow", "flow_id")
                if _bind_text(bind.get(alias))
            }
            if len({target for target in flow_aliases.values()}) > 1:
                problems.append(
                    (
                        widget.id,
                        f"控件 {widget.id} 的 bind.flow 与 bind.flow_id 指向不同流程: "
                        f"{' / '.join(sorted(set(flow_aliases.values())))}",
                    )
                )
            for target in flow_aliases.values():
                if target not in flow_targets:
                    problems.append((widget.id, f"控件绑定了不存在的流程: {target}"))

            # -- parameter aliases (resolved to a canonical ParamSpec.id first) --
            param_aliases = {
                alias: _bind_text(bind.get(alias))
                for alias in ("param", "param_id")
                if _bind_text(bind.get(alias))
            }
            resolved = {
                alias: _resolve_param_target(target, param_ids, param_names)
                for alias, target in param_aliases.items()
            }
            resolved_ids = {value for value in resolved.values() if value}
            if len(resolved_ids) > 1:
                problems.append(
                    (
                        widget.id,
                        f"控件 {widget.id} 的 bind.param 与 bind.param_id 指向不同参数: "
                        f"{' / '.join(sorted(alias for alias in param_aliases.values()))}",
                    )
                )
            for alias, target in param_aliases.items():
                if not resolved[alias]:
                    # Same-parameter aliases resolve to one id; only unknown ones dangle.
                    problems.append((widget.id, f"控件绑定了不存在的工程参数: {target}"))
    return problems


DEFAULT_SCRIPT_TEMPLATE = '''"""Custom Python extension node for WS-Designer."""


def run(ctx, inputs, params):
    """Entry point called by the execution engine.

    Args:
        ctx: Execution context (log, progress, is_stopped).
        inputs: Dict of resolved upstream inputs.
        params: Dict of node parameters.

    Returns:
        Dict of output values.
    """
    return {"ok": True}
'''


def new_id(prefix: str) -> str:
    """Generate a short, readable, stable identifier."""
    return f"{prefix}_{uuid4().hex[:8]}"


def _resolve_script_path(root: Path, rel_path: str) -> Path:
    rel = Path(rel_path)
    if rel.is_absolute():
        raise ValueError(f"脚本路径必须为相对路径: {rel_path}")
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"脚本路径不得越出工程目录: {rel_path}") from exc
    return target


def resolve_project_script_path(project_dir: Path | str, rel_path: str) -> Path:
    """Resolve one script path, guaranteeing it stays strictly inside ``scripts/``.

    Every write path of a project document funnels through this single guard so an
    agent-supplied ``script.path`` can never:

    * be absolute (``C:\\x.py``, ``/etc/x.py``) or drive-relative (``C:x.py``);
    * climb out with ``..`` (``../evil.py``, ``scripts/../../evil.py``) — the resolved
      target is compared against the resolved ``<project_dir>/scripts`` folder, which
      also catches symlink / directory-junction escapes;
    * point at anything that is not a ``.py`` file (``project.json``, ``scripts/notes.txt``).

    Raises :class:`ValueError` with an operator-readable Chinese message.
    """
    root = Path(project_dir).resolve()
    text = str(rel_path or "").strip()
    if not text:
        raise ValueError("脚本路径不能为空")
    rel = Path(text)
    if rel.is_absolute() or rel.drive:
        raise ValueError(f"脚本路径必须为相对路径: {text}")
    if ".." in rel.parts:
        raise ValueError(f"脚本路径不得包含 '..': {text}")
    scripts_root = (root / "scripts").resolve()
    target = (root / rel).resolve()
    # ``scripts/`` itself may be a symlink / Windows directory junction that points outside
    # the project.  Checking ``target`` against ``scripts_root`` alone would then happily
    # write **outside** the project, so both the scripts folder and the final target must be
    # inside the resolved project root (``is_relative_to`` is case-insensitive on Windows).
    if not scripts_root.is_relative_to(root):
        raise ValueError(
            f"工程 scripts/ 目录不得为指向工程外部的链接（符号链接/目录联接）: {scripts_root}"
        )
    if not target.is_relative_to(root):
        raise ValueError(f"脚本路径必须位于工程目录内: {text}")
    if os.path.normcase(str(target)) == os.path.normcase(str(root / "project.json")):
        raise ValueError(f"脚本路径不得覆盖工程清单 project.json: {text}")
    if target == scripts_root:
        raise ValueError(f"脚本路径必须指向 .py 文件: {text}")
    if not target.is_relative_to(scripts_root):
        raise ValueError(f"脚本路径必须位于工程 scripts/ 目录内: {text}")
    if target.suffix.lower() != ".py":
        raise ValueError(f"脚本路径必须以 .py 结尾: {text}")
    return target


def plan_script_targets(
    project: ProjectSpec, project_dir: Path | str
) -> list[tuple[ScriptSpec, Path]]:
    """Validate **every** script path of a candidate project; return ``(script, target)``.

    Runs before anything is staged so a single bad path (escape, non-``.py``, directory
    target) aborts the whole save with the previous files untouched.  Paths are
    deduplicated case-insensitively (``os.path.normcase``) because ``scripts/A.py`` and
    ``scripts/a.py`` are the *same* file on Windows and would otherwise silently clobber
    each other, leaving two manifest entries describing one file.
    """
    root = Path(project_dir).resolve()
    targets: list[tuple[ScriptSpec, Path]] = []
    seen: dict[str, ScriptSpec] = {}
    for scr in project.scripts:
        target = resolve_project_script_path(root, scr.path)
        key = os.path.normcase(str(target))
        previous = seen.get(key)
        if previous is not None:
            raise ValueError(
                f"重复的脚本路径: {scr.path}（与 {previous.path} 大小写不敏感冲突）"
            )
        seen[key] = scr
        if target.exists() and not target.is_file():
            raise ValueError(f"脚本目标不是常规文件: {scr.path}")
        targets.append((scr, target))
    return targets


def _selected_script_ids(
    project: ProjectSpec,
    only_script_ids: Iterable[str] | None,
    write_scripts: bool,
) -> set[str] | None:
    """Which scripts this save writes: ``None`` = all, ``set()`` = none."""
    if only_script_ids is None:
        return None if write_scripts else set()
    if isinstance(only_script_ids, (str, bytes)):
        raise ValueError("only_script_ids 必须是脚本 ID 的可迭代对象（不能是字符串）")
    requested = {str(item).strip() for item in only_script_ids if str(item).strip()}
    known = {scr.id for scr in project.scripts}
    unknown = sorted(requested - known)
    if unknown:
        raise ValueError(f"only_script_ids 包含未在工程中声明的脚本: {unknown}")
    return requested


def _plan_script_removals(
    project_dir: Path | str, delete_script_paths: Iterable[str] | None
) -> list[Path]:
    """Resolve every path scheduled for deletion through the same ``scripts/`` guard."""
    if not delete_script_paths:
        return []
    if isinstance(delete_script_paths, (str, bytes)):
        raise ValueError("delete_script_paths 必须是相对路径的可迭代对象（不能是字符串）")
    root = Path(project_dir).resolve()
    planned: list[Path] = []
    seen: set[str] = set()
    for raw in delete_script_paths:
        target = resolve_project_script_path(root, str(raw))
        key = os.path.normcase(str(target))
        if key in seen:
            continue
        seen.add(key)
        if target.exists() and not target.is_file():
            raise ValueError(f"待删除的脚本目标不是常规文件: {raw}")
        planned.append(target)
    return planned


def _reject_unknown_fields(data: Any, allowed: frozenset[str], path: str) -> None:
    """Fail loudly when a project manifest object carries unknown/typo keys."""
    if not isinstance(data, Mapping) or not all(isinstance(k, str) for k in data):
        raise ValueError(f"{path} 必须为 JSON 对象")
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"{path} 包含未知字段: {', '.join(unknown)}")


_WIDGET_FIELDS = frozenset({"id", "kind", "title", "x", "y", "w", "h", "parent_id", "props", "bind"})
_PAGE_FIELDS = frozenset({"id", "title", "widgets", "layout_mode"})
_FLOW_NODE_FIELDS = frozenset({"id", "module_id", "name", "params", "execution", "result", "children"})
_FLOW_FIELDS = frozenset({"id", "name", "group", "nodes"})
_SCRIPT_FIELDS = frozenset({"id", "name", "path", "entry", "content"})
_RESOURCE_FIELDS = frozenset({"id", "name", "kind", "role", "params", "config"})
_PARAM_FIELDS = frozenset({"id", "name", "type", "default", "unit", "description"})
_DUT_PROFILE_FIELDS = frozenset({"name", "detector", "config_path", "notes"})
_PROJECT_FIELDS = frozenset(
    {
        "project_id",
        "name",
        "schema_version",
        "description",
        "pages",
        "flows",
        "subflows",
        "scripts",
        "resources",
        "parameters",
        "dut_profile",
    }
)


@dataclass
class WidgetSpec:
    id: str
    kind: str
    title: str
    x: int = 24
    y: int = 24
    w: int = 160
    h: int = 44
    parent_id: str = ""
    props: dict[str, Any] = field(default_factory=dict)
    bind: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WidgetSpec:
        _reject_unknown_fields(data, _WIDGET_FIELDS, "widget")
        return cls(
            id=str(data.get("id") or new_id("w")),
            kind=str(data.get("kind") or "label"),
            title=str(data.get("title") or ""),
            x=int(data.get("x", 24)),
            y=int(data.get("y", 24)),
            w=int(data.get("w", 160)),
            h=int(data.get("h", 44)),
            parent_id=str(data.get("parent_id") or ""),
            props=dict(data.get("props") or {}),
            bind=dict(data.get("bind") or {}),
        )


@dataclass
class PageSpec:
    id: str
    title: str
    widgets: list[WidgetSpec] = field(default_factory=list)
    layout_mode: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PageSpec:
        _reject_unknown_fields(data, _PAGE_FIELDS, "page")
        return cls(
            id=str(data.get("id") or new_id("page")),
            title=str(data.get("title") or "未命名页面"),
            widgets=[WidgetSpec.from_dict(w) for w in (data.get("widgets") or [])],
            layout_mode=str(data.get("layout_mode") or ""),
        )


@dataclass
class FlowNodeSpec:
    id: str
    module_id: str
    name: str
    params: dict[str, Any] = field(default_factory=dict)
    execution: str = "on_prev_success"  # on_prev_success | always | on_prev_fail
    result: str = "self"  # self | force_pass | invert
    children: list[FlowNodeSpec] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlowNodeSpec:
        _reject_unknown_fields(data, _FLOW_NODE_FIELDS, "flow.node")
        return cls(
            id=str(data.get("id") or new_id("node")),
            module_id=str(data.get("module_id") or ""),
            name=str(data.get("name") or ""),
            params=dict(data.get("params") or {}),
            execution=str(data.get("execution") or "on_prev_success"),
            result=str(data.get("result") or "self"),
            children=[cls.from_dict(c) for c in (data.get("children") or [])],
        )


@dataclass
class FlowSpec:
    id: str
    name: str
    group: str = "默认分组"
    nodes: list[FlowNodeSpec] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlowSpec:
        _reject_unknown_fields(data, _FLOW_FIELDS, "flow")
        return cls(
            id=str(data.get("id") or new_id("flow")),
            name=str(data.get("name") or "未命名流程"),
            group=str(data.get("group") or "默认分组"),
            nodes=[FlowNodeSpec.from_dict(n) for n in (data.get("nodes") or [])],
        )


@dataclass
class ScriptSpec:
    id: str
    name: str
    path: str
    entry: str = "run"
    content: str = DEFAULT_SCRIPT_TEMPLATE

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, base_dir: Path | None = None) -> ScriptSpec:
        _reject_unknown_fields(data, _SCRIPT_FIELDS, "script")
        rel_path = str(data.get("path") or f"scripts/{data.get('id', 'script')}.py")
        if base_dir is not None and "content" in data:
            raise ValueError(
                f"工程清单脚本项不应包含内联 content（请写入外部文件）: {rel_path}"
            )
        content = data.get("content")
        if content is None and base_dir is not None:
            candidate = _resolve_script_path(base_dir.resolve(), rel_path)
            if not candidate.is_file():
                raise FileNotFoundError(f"未找到工程脚本文件: {candidate}")
            content = candidate.read_text(encoding="utf-8")
        return cls(
            id=str(data.get("id") or new_id("scr")),
            name=str(data.get("name") or "脚本"),
            path=rel_path,
            entry=str(data.get("entry") or "run"),
            content=DEFAULT_SCRIPT_TEMPLATE if content is None else str(content),
        )


@dataclass
class ResourceSpec:
    id: str
    name: str
    kind: str  # power_supply | blackbody | detector | camera | dmm
    role: str = ""
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResourceSpec:
        _reject_unknown_fields(data, _RESOURCE_FIELDS, "resource")
        raw_params = data.get("params")
        if raw_params is None:
            raw_params = data.get("config")
        return cls(
            id=str(data.get("id") or new_id("res")),
            name=str(data.get("name") or "未命名资源"),
            kind=str(data.get("kind") or "power_supply"),
            role=str(data.get("role") or ""),
            params=dict(raw_params or {}),
        )


@dataclass
class ParamSpec:
    id: str
    name: str
    type: str = "float"  # str | int | float | bool
    default: Any = 0.0
    unit: str = ""
    description: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ParamSpec:
        _reject_unknown_fields(data, _PARAM_FIELDS, "parameter")
        return cls(
            id=str(data.get("id") or new_id("prm")),
            name=str(data.get("name") or "param"),
            type=str(data.get("type") or "float"),
            default=data.get("default", 0.0),
            unit=str(data.get("unit") or ""),
            description=str(data.get("description") or ""),
        )


@dataclass
class DutProfileSpec:
    name: str = "default_dut"
    detector: str = "TC002A"
    config_path: str = ""
    notes: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DutProfileSpec:
        _reject_unknown_fields(data, _DUT_PROFILE_FIELDS, "dut_profile")
        return cls(
            name=str(data.get("name") or "default_dut"),
            detector=str(data.get("detector") or "TC002A"),
            config_path=str(data.get("config_path") or ""),
            notes=str(data.get("notes") or ""),
        )


@dataclass
class ProjectSpec:
    project_id: str
    name: str
    schema_version: int = SCHEMA_VERSION
    description: str = ""
    pages: list[PageSpec] = field(default_factory=list)
    flows: list[FlowSpec] = field(default_factory=list)
    subflows: list[FlowSpec] = field(default_factory=list)
    scripts: list[ScriptSpec] = field(default_factory=list)
    resources: list[ResourceSpec] = field(default_factory=list)
    parameters: list[ParamSpec] = field(default_factory=list)
    dut_profile: DutProfileSpec = field(default_factory=DutProfileSpec)

    def to_manifest_dict(self) -> dict[str, Any]:
        """Serialize project manifest (scripts store relative path, not inline body)."""
        data = asdict(self)
        for scr in data.get("scripts", []):
            scr.pop("content", None)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, base_dir: Path | None = None) -> ProjectSpec:
        _reject_unknown_fields(data, _PROJECT_FIELDS, "project")
        if "schema_version" in data:
            raw_ver = data["schema_version"]
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver != SCHEMA_VERSION:
                raise ValueError(f"不支持的工程 schema_version: {raw_ver!r}")
            ver = raw_ver
        else:
            ver = SCHEMA_VERSION
        return cls(
            project_id=str(data.get("project_id") or new_id("proj")),
            name=str(data.get("name") or "未命名工程"),
            schema_version=ver,
            description=str(data.get("description") or ""),
            pages=[PageSpec.from_dict(p) for p in (data.get("pages") or [])],
            flows=[FlowSpec.from_dict(f) for f in (data.get("flows") or [])],
            subflows=[FlowSpec.from_dict(sf) for sf in (data.get("subflows") or [])],
            scripts=[ScriptSpec.from_dict(s, base_dir=base_dir) for s in (data.get("scripts") or [])],
            resources=[ResourceSpec.from_dict(r) for r in (data.get("resources") or [])],
            parameters=[ParamSpec.from_dict(p) for p in (data.get("parameters") or [])],
            dut_profile=DutProfileSpec.from_dict(data.get("dut_profile") or {}),
        )


def new_default_project(name: str = "红外测试工程") -> ProjectSpec:
    """Create a minimal, valid starter project ready for editing in Designer."""
    flow_id = "flow_main"
    return ProjectSpec(
        project_id=new_id("proj"),
        name=name,
        description="最小 WS-1000 风格测试工程模板",
        pages=[
            PageSpec(
                id="page_main",
                title="主操作页",
                widgets=[
                    WidgetSpec(
                        id="w_btn_run",
                        kind="button",
                        title="运行主流程",
                        x=24,
                        y=24,
                        w=160,
                        h=42,
                        bind={"flow_id": flow_id},
                    ),
                    WidgetSpec(
                        id="w_led_status",
                        kind="status_led",
                        title="工位状态",
                        x=204,
                        y=24,
                        w=140,
                        h=42,
                    ),
                    WidgetSpec(
                        id="w_kpi_mean",
                        kind="kpi",
                        title="Mean DN",
                        x=364,
                        y=24,
                        w=150,
                        h=64,
                        bind={"source": "analysis.mean_dn"},
                    ),
                    WidgetSpec(
                        id="w_plot_raw",
                        kind="plot2d",
                        title="实时图像",
                        x=24,
                        y=104,
                        w=480,
                        h=320,
                        bind={"source": "capture.latest_raw"},
                    ),
                ],
            )
        ],
        flows=[
            FlowSpec(
                id=flow_id,
                name="主测试流程",
                group="默认分组",
                nodes=[
                    FlowNodeSpec(
                        id="n_init",
                        module_id="detector.init",
                        name="探测器初始化",
                        params={"integration_us": 5000, "frame_hz": 50},
                    ),
                    FlowNodeSpec(
                        id="n_acq",
                        module_id="capture.acquire",
                        name="采集一批 RAW",
                        params={"frames": 100, "discard": 12},
                    ),
                    FlowNodeSpec(
                        id="n_calc",
                        module_id="analysis.noise3d",
                        name="Noise3D 评价",
                    ),
                ],
            )
        ],
        subflows=[],
        scripts=[
            ScriptSpec(
                id="scr_custom",
                name="自定义计算",
                path="scripts/custom_calc.py",
                entry="run",
                content=DEFAULT_SCRIPT_TEMPLATE,
            )
        ],
        resources=[
            ResourceSpec(id="res_det_pwr", name="探测器电源", kind="power_supply", role="detector_power"),
            ResourceSpec(id="res_det", name="探测器串口", kind="detector", role="detector_ctrl"),
            ResourceSpec(id="res_cam", name="FX3 采集卡", kind="camera", role="capture_source"),
        ],
        parameters=[
            ParamSpec(id="prm_tint", name="integration_us", type="int", default=5000, unit="us", description="积分时间"),
        ],
        dut_profile=DutProfileSpec(name="tc002a_default", detector="TC002A"),
    )


def save_project(
    project: ProjectSpec,
    project_dir: Path | str,
    *,
    write_scripts: bool = True,
    only_script_ids: Iterable[str] | None = None,
    delete_script_paths: Iterable[str] | None = None,
) -> Path:
    """Atomically save project.json (and optionally relative script files) under project_dir.

    ``write_scripts=True`` (default) rewrites **every** declared script file, exactly like
    before.  ``write_scripts=False`` writes only ``project.json``.

    Incremental commit (MCP / Designer edits):

    * ``only_script_ids=<ids>`` stages and ``os.replace``s *only* ``project.json`` plus the
      scripts with those ids.  Every other ``scripts/*.py`` keeps its exact bytes — including
      CRLF/LF line endings — because it is never opened for writing, so an agent patch of
      one script can never rewrite (or silently reformat) its siblings.
    * ``delete_script_paths=<rel paths>`` moves those script files to rollbackable backups
      before any replace and only deletes them once every replace succeeded — a failed
      commit restores both the manifest and every script file.

    Safety:

    * every script path of the **entire candidate project** is validated up front by
      :func:`plan_script_targets` (relative, ``.py``, strictly inside ``scripts/``, no
      symlink/junction escape, case-insensitive dedupe), so one bad path aborts the save
      before a single byte is staged;
    * if any ``os.replace`` fails, every already-replaced file is rolled back from its
      backup; **if a rollback itself fails the backup file is deliberately kept on disk**
      and its path is reported in the raised error, so data is never deleted.
    """
    root = Path(project_dir).resolve()
    # Validate the whole candidate project before staging anything (fail fast, no writes).
    all_targets = plan_script_targets(project, root)
    selected = _selected_script_ids(project, only_script_ids, write_scripts)
    script_targets = [
        (scr, target)
        for scr, target in all_targets
        if selected is None or scr.id in selected
    ]
    removals = _plan_script_removals(root, delete_script_paths)
    write_keys = {os.path.normcase(str(target)) for _scr, target in script_targets}
    for removal in removals:
        if os.path.normcase(str(removal)) in write_keys:
            raise ValueError(f"同一脚本路径不能同时写入与删除: {removal.name}")

    manifest_path = root / "project.json"
    if manifest_path.exists() and not manifest_path.is_file():
        raise ValueError(f"工程清单目标不是常规文件: {manifest_path}")

    root.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    staged: list[tuple[Path, Path]] = []
    records: list[tuple[Path, Path | None]] = []
    preserved: set[str] = set()
    payload = json.dumps(project.to_manifest_dict(), ensure_ascii=False, indent=2)

    try:
        # Deletions are moved into rollbackable backups **before** anything is replaced, so a
        # later failure can restore them.  Only the ``finally`` cleanup (runs after a fully
        # successful commit) unlinks those backups for real — a failed commit never leaves a
        # manifest that dropped a script while the script file is gone.
        for removal in removals:
            if not removal.exists():
                continue
            backup = removal.with_name(f".{removal.name}.{token}.bak")
            os.replace(removal, backup)
            records.append((removal, backup))

        for scr, target in script_targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_scr = target.with_name(f".{target.name}.{token}.tmp")
            # Byte-exact write: ``write_text`` translates ``\n`` to ``\r\n`` on Windows and
            # would turn an existing CRLF body into ``\r\r\n`` (a SyntaxError for line
            # continuations such as ``x = 1 + \\\r\n 2``).
            tmp_scr.write_bytes(scr.content.encode("utf-8"))
            staged.append((tmp_scr, target))

        tmp_manifest = root / f".project.json.{token}.tmp"
        tmp_manifest.write_text(payload, encoding="utf-8")
        staged.append((tmp_manifest, manifest_path))

        for tmp_path, target in staged:
            backup: Path | None = None
            if target.exists():
                backup = target.with_name(f".{target.name}.{token}.bak")
                os.replace(target, backup)
            # Recorded *before* the replace so a failed replace still restores the backup.
            records.append((target, backup))
            os.replace(tmp_path, target)
    except BaseException as exc:
        failures: list[str] = []
        for target, backup in reversed(records):
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                elif backup.exists():
                    os.replace(backup, target)
            except Exception as restore_exc:  # noqa: BLE001 - every restore failure matters
                if backup is not None:
                    # Never delete evidence: the only copy of the previous bytes lives here.
                    preserved.add(str(backup))
                failures.append(
                    f"恢复 {target.name} 失败（备份 {backup if backup is not None else '<无>'}）: "
                    f"{type(restore_exc).__name__}: {restore_exc}"
                )
        if failures:
            kept = ", ".join(sorted(preserved)) if preserved else "（无备份可保留）"
            raise RuntimeError(
                f"保存工程失败且回滚不完整：{'；'.join(failures)}。已保留备份文件: {kept}"
            ) from exc
        raise
    finally:
        for tmp_path, _target in staged:
            tmp_path.unlink(missing_ok=True)
        for _target, backup in records:
            if backup is not None and str(backup) not in preserved:
                backup.unlink(missing_ok=True)

    return manifest_path


def load_project(project_dir: Path | str) -> ProjectSpec:
    """Load project.json and its relative scripts from project_dir."""
    root = Path(project_dir).resolve()
    manifest_path = root / "project.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到工程清单: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    project = ProjectSpec.from_dict(data, base_dir=root)
    setattr(project, "_source_dir", str(root))
    return project


_INPROC_LOCKS_GUARD = threading.Lock()
_INPROC_LOCKS: dict[str, threading.RLock] = {}


def _get_inproc_lock(key: str) -> threading.RLock:
    with _INPROC_LOCKS_GUARD:
        lock = _INPROC_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _INPROC_LOCKS[key] = lock
        return lock


@contextmanager
def project_write_lock(project_dir: Path | str, timeout_s: float = 10.0) -> Iterator[None]:
    """Cross-thread and cross-process exclusive lock for reading/writing a project.

    The lock file is placed under ``%TEMP%/ws1000-project-locks/`` so read-only
    inspection never mutates the project directory.
    """
    root = Path(project_dir).resolve()
    key = os.path.normcase(str(root))
    inproc = _get_inproc_lock(key)
    lock_dir = Path(tempfile.gettempdir()) / "ws1000-project-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32] + ".lock"
    lock_path = lock_dir / lock_name

    with inproc:
        fh = open(lock_path, "a+b")
        try:
            deadline = time.monotonic() + max(0.1, float(timeout_s))
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.tell() == 0 and lock_path.stat().st_size == 0:
                    fh.write(b"0")
                    fh.flush()
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"等待工程写入锁超时: {root}")
                        time.sleep(0.02)
                try:
                    yield
                finally:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"等待工程写入锁超时: {root}")
                        time.sleep(0.02)
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            fh.close()


def _manifest_script_rel_path(entry: dict[str, Any]) -> str:
    return str(entry.get("path") or f"scripts/{entry.get('id', 'script')}.py")


def project_revision(
    project_dir: Path | str,
    *,
    manifest_bytes: bytes | None = None,
    script_contents: dict[str, bytes | None] | None = None,
) -> str:
    """Compute a deterministic SHA-256 revision covering project.json and external scripts."""
    root = Path(project_dir).resolve()
    manifest_path = root / "project.json"
    if manifest_bytes is None:
        if not manifest_path.is_file():
            return ""
        manifest_bytes = manifest_path.read_bytes()

    h = hashlib.sha256()
    h.update(b"manifest\0")
    h.update(manifest_bytes)

    try:
        data = json.loads(manifest_bytes.decode("utf-8-sig"))
    except Exception:
        data = {}

    raw_scripts = data.get("scripts") if isinstance(data, dict) else None
    if isinstance(raw_scripts, list):
        rel_paths: list[str] = []
        for entry in raw_scripts:
            if isinstance(entry, dict):
                rel_paths.append(_manifest_script_rel_path(entry))
        for rel in sorted(set(rel_paths)):
            h.update(b"\0script\0")
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            if script_contents is not None and rel in script_contents:
                cached = script_contents[rel]
                if cached is None:
                    h.update(b"missing\0")
                else:
                    h.update(b"file\0")
                    h.update(cached)
                continue
            try:
                target = _resolve_script_path(root, rel)
                if target.is_file():
                    h.update(b"file\0")
                    h.update(target.read_bytes())
                else:
                    h.update(b"missing\0")
            except Exception:
                h.update(b"invalid\0")

    return h.hexdigest()


def read_project_bytes(project_dir: Path | str) -> tuple[bytes, dict[str, bytes]]:
    """Read the manifest **and** every referenced script as raw bytes under the project lock.

    This is the single locked read primitive behind :func:`load_project_snapshot` and
    ``ir_test_runner.snapshot.load_snapshot``: the manifest bytes and the script bytes are
    taken while holding :func:`project_write_lock`, so a reader can never observe the
    half-committed state (new script on disk + old manifest, or the reverse).

    Raises :class:`FileNotFoundError` for a missing manifest/script and :class:`ValueError`
    when the manifest still carries inline script ``content`` (which must live in the file).
    """
    root = Path(project_dir).resolve()
    manifest_path = root / "project.json"
    with project_write_lock(root):
        if not manifest_path.is_file():
            raise FileNotFoundError(f"未找到工程清单: {manifest_path}")
        raw = manifest_path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))
        script_bytes: dict[str, bytes] = {}
        if isinstance(data, dict) and isinstance(data.get("scripts"), list):
            for entry in data["scripts"]:
                if not isinstance(entry, dict):
                    continue
                rel = _manifest_script_rel_path(entry)
                if "content" in entry:
                    raise ValueError(
                        f"工程清单脚本项不应包含内联 content（请写入外部文件）: {rel}"
                    )
                if rel in script_bytes:
                    continue
                target = _resolve_script_path(root, rel)
                if not target.is_file():
                    raise FileNotFoundError(f"未找到工程脚本文件: {target}")
                script_bytes[rel] = target.read_bytes()
    return raw, script_bytes


def load_project_snapshot(project_dir: Path | str) -> tuple[ProjectSpec, str]:
    """Atomically load a ProjectSpec and its matching revision under the project lock."""
    root = Path(project_dir).resolve()
    raw, script_bytes = read_project_bytes(root)
    data = json.loads(raw.decode("utf-8-sig"))
    # Build ProjectSpec from manifest without re-reading scripts from disk so the
    # in-memory script bodies and the computed revision are guaranteed identical.
    project = ProjectSpec.from_dict(data, base_dir=None)
    for scr in project.scripts:
        cached = script_bytes.get(scr.path)
        if cached is not None:
            scr.content = cached.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    rev = project_revision(root, manifest_bytes=raw, script_contents=script_bytes)
    setattr(project, "_source_dir", str(root))
    return project, rev
