"""Static validation and reference analysis for WS-Designer projects (pure Python)."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from ir_test_designer.core.conditions import ConditionGroup, validate_condition_expr
from ir_test_designer.core.modules import ModuleRegistry
from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ProjectSpec,
    WidgetSpec,
    canonical_bind_flow,
    canonical_bind_param,
    widget_bind_problems,
)


@dataclass(frozen=True)
class ValidationIssue:
    severity: str  # error | warning
    location_kind: str  # page | widget | flow | subflow | node | script | resource | parameter | project
    location_id: str
    message: str
    parent_id: str = ""


def _iter_nodes(nodes: list[FlowNodeSpec]):
    for node in nodes:
        yield node
        yield from _iter_nodes(node.children)


#: Comparison operators accepted inside a structured ``ConditionGroup``.
_GROUP_OPS: tuple[str, ...] = ("==", "!=", "<", "<=", ">", ">=", "in", "contains")


def manual_gate_only_when_issues(raw: object, *, has_children: bool = True) -> list[str]:
    """Static issues for the ``only_when`` gate condition of ``flow.manual_gate``.

    ``None`` / empty text means "wait on every attempt" (no condition). A structured
    ``ConditionGroup`` without rules is rejected outright: an empty group evaluates to
    ``True``, which would silently turn a conditional gate into an unconditional one.
    Likewise an unknown ``logic`` word raises in :meth:`ConditionGroup.from_dict` instead
    of degrading to ``"and"``. A conditional gate without judgment children is rejected
    too, because it could only reuse a historical variable from an earlier flow.
    """
    problems = _only_when_condition_issues(raw)
    has_condition = raw is not None and not (isinstance(raw, str) and not raw.strip())
    if has_condition and not has_children:
        problems.append(
            "带 only_when 条件的 flow.manual_gate 必须包含产生指标的子节点（禁止沿用历史变量静默放行）"
        )
    return problems


def _only_when_condition_issues(raw: object) -> list[str]:
    """Syntax / structure issues of one ``only_when`` value (no child check)."""
    if raw is None:
        return []
    if isinstance(raw, dict):
        try:
            group = ConditionGroup.from_dict(raw)
        except Exception as exc:  # noqa: BLE001 - 任何异常都转为校验错误
            return [f"人工判定 only_when 结构化条件无效: {exc}"]
        if not group.items:
            return ["人工判定 only_when 结构化条件不能为空（空条件组会恒为真）"]
        problems: list[str] = []
        for item in group.items:
            if item.op not in _GROUP_OPS:
                problems.append(f"不支持的条件运算符: {item.op}")
            if not str(item.left or "").strip():
                problems.append("人工判定 only_when 条件缺少被比较的变量名")
        return problems
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        err = validate_condition_expr(text)
        return [f"人工判定 only_when {err}"] if err else []
    return [
        "人工判定 only_when 类型必须为字符串或结构化条件组，"
        f"实际为 {type(raw).__name__}"
    ]


def validate_project(project: ProjectSpec, registry: ModuleRegistry) -> list[ValidationIssue]:
    """Validate project structure, module references, and bindings."""
    issues: list[ValidationIssue] = []

    page_ids: set[str] = set()
    widget_ids: set[str] = set()
    subflow_ids = {sf.id for sf in project.subflows}
    script_ids = {s.id for s in project.scripts}
    resource_ids = {r.id for r in project.resources}
    resource_kinds = {r.kind for r in project.resources}

    # Check duplicate top-level IDs
    for kind, items in (
        ("flow", project.flows),
        ("subflow", project.subflows),
        ("script", project.scripts),
        ("resource", project.resources),
        ("parameter", project.parameters),
    ):
        seen: set[str] = set()
        for item in items:
            if item.id in seen:
                issues.append(ValidationIssue("error", kind, item.id, f"存在重复的 {kind} ID: {item.id}"))
            seen.add(item.id)

    # Pages and widgets
    for page in project.pages:
        if page.id in page_ids:
            issues.append(ValidationIssue("error", "page", page.id, f"存在重复的页面 ID: {page.id}"))
        page_ids.add(page.id)
        page_widgets = {w.id: w for w in page.widgets}
        for w in page.widgets:
            if w.id in widget_ids:
                issues.append(ValidationIssue("error", "widget", w.id, f"存在重复的控件 ID: {w.id}", parent_id=page.id))
            widget_ids.add(w.id)
            if w.parent_id:
                parent_w = page_widgets.get(w.parent_id)
                if parent_w is None or parent_w.kind != "group_box" or w.parent_id == w.id:
                    issues.append(
                        ValidationIssue("error", "widget", w.id, f"控件引用了无效的父容器: {w.parent_id}", parent_id=page.id)
                    )
            bind = w.bind or {}
            cmd = str(bind.get("command") or "").strip()
            if cmd and not registry.has(cmd):
                issues.append(ValidationIssue("error", "widget", w.id, f"控件绑定了未注册模块: {cmd}", parent_id=page.id))

    # Widget ``bind`` schema contract (unknown keys / ambiguous aliases / dangling
    # ``flow`` / ``flow_id`` / ``param`` / ``param_id``). One shared implementation keeps the
    # Designer validator and ``validate_ws_project`` in perfect agreement; ``parent_id`` is
    # kept so the issue list can still jump to the owning page.
    widget_pages = {widget.id: page.id for page in project.pages for widget in page.widgets}
    for widget_id, message in widget_bind_problems(project):
        issues.append(
            ValidationIssue(
                "error",
                "widget",
                widget_id,
                message,
                parent_id=widget_pages.get(widget_id, ""),
            )
        )

    # Scripts
    script_paths: dict[str, str] = {}
    for scr in project.scripts:
        p = Path(scr.path)
        if p.is_absolute() or ".." in p.parts:
            issues.append(ValidationIssue("error", "script", scr.id, f"脚本路径必须为工程内相对路径: {scr.path}"))
        normalized_path = os.path.normcase(os.path.normpath(str(p)))
        previous_id = script_paths.get(normalized_path)
        if previous_id is not None:
            issues.append(
                ValidationIssue(
                    "error",
                    "script",
                    scr.id,
                    f"存在重复的脚本路径: {scr.path}（已由 {previous_id} 使用）",
                )
            )
        else:
            script_paths[normalized_path] = scr.id
        if "def " + scr.entry not in scr.content:
            issues.append(ValidationIssue("warning", "script", scr.id, f"脚本中未找到入口函数 def {scr.entry}(...):"))

    # Flows & Subflows
    def _validate_flow(flow: FlowSpec, *, is_subflow: bool) -> None:
        loc_flow_kind = "subflow" if is_subflow else "flow"
        seen_nodes: set[str] = set()
        for node in _iter_nodes(flow.nodes):
            if node.id in seen_nodes:
                issues.append(ValidationIssue("error", "node", node.id, f"流程内存在重复节点 ID: {node.id}", parent_id=flow.id))
            seen_nodes.add(node.id)
            if not registry.has(node.module_id):
                issues.append(ValidationIssue("error", "node", node.id, f"节点引用了未注册模块: {node.module_id}", parent_id=flow.id))
                continue
            spec = registry.get(node.module_id)
            if spec.required_resource_kind:
                rid = str(node.params.get("resource_id") or "").strip()
                if rid and rid not in resource_ids:
                    issues.append(ValidationIssue("error", "node", node.id, f"节点引用了不存在的资源: {rid}", parent_id=flow.id))
                elif not rid and spec.required_resource_kind not in resource_kinds:
                    issues.append(
                        ValidationIssue(
                            "warning",
                            "node",
                            node.id,
                            f"工程未配置类型为 {spec.required_resource_kind} 的资源",
                            parent_id=flow.id,
                        )
                    )
            if node.module_id == "flow.subflow":
                sfid = str(node.params.get("subflow_id") or "").strip()
                if not sfid:
                    issues.append(ValidationIssue("error", "node", node.id, "子流程节点未指定 subflow_id", parent_id=flow.id))
                elif sfid not in subflow_ids:
                    issues.append(ValidationIssue("error", "node", node.id, f"引用的子流程不存在: {sfid}", parent_id=flow.id))
                elif is_subflow and sfid == flow.id:
                    issues.append(ValidationIssue("error", "node", node.id, f"禁止子流程递归调用自身: {sfid}", parent_id=flow.id))
            if node.module_id == "script.python":
                sid = str(node.params.get("script_id") or "").strip()
                if not sid:
                    issues.append(ValidationIssue("error", "node", node.id, "Python 脚本节点未指定 script_id", parent_id=flow.id))
                elif sid not in script_ids:
                    issues.append(ValidationIssue("error", "node", node.id, f"引用的脚本不存在: {sid}", parent_id=flow.id))
            if node.module_id == "flow.loop" and not node.children:
                issues.append(ValidationIssue("warning", "node", node.id, "循环容器当前没有子节点", parent_id=flow.id))
            if node.module_id == "flow.manual_gate":
                for message in manual_gate_only_when_issues(
                    node.params.get("only_when"), has_children=bool(node.children)
                ):
                    issues.append(ValidationIssue("error", "node", node.id, message, parent_id=flow.id))
            if node.module_id == "flow.branch":
                raw_cond = node.params.get("condition")
                if isinstance(raw_cond, dict):
                    try:
                        grp = ConditionGroup.from_dict(raw_cond)
                        for item in grp.items:
                            if item.op not in ("==", "!=", "<", "<=", ">", ">=", "in", "contains"):
                                issues.append(ValidationIssue("error", "node", node.id, f"不支持的条件运算符: {item.op}", parent_id=flow.id))
                    except Exception as exc:
                        issues.append(ValidationIssue("error", "node", node.id, f"结构化条件无效: {exc}", parent_id=flow.id))
                else:
                    cond_err = validate_condition_expr(str(raw_cond or ""))
                    if cond_err is not None:
                        issues.append(ValidationIssue("error", "node", node.id, cond_err, parent_id=flow.id))
                if not node.children:
                    issues.append(ValidationIssue("warning", "node", node.id, "条件分支当前没有子节点", parent_id=flow.id))

        if not flow.nodes:
            issues.append(ValidationIssue("warning", loc_flow_kind, flow.id, f"流程 '{flow.name}' 为空"))

    for f in project.flows:
        _validate_flow(f, is_subflow=False)
    for sf in project.subflows:
        _validate_flow(sf, is_subflow=True)

    return issues


def find_references(project: ProjectSpec, target_kind: str, target_id: str) -> list[tuple[str, str, str]]:
    """Find all references to a given target_kind ('flow'|'subflow'|'script'|'resource'|'parameter').

    Widget ``bind`` references resolve through the canonical aliases (``flow``/``flow_id``,
    ``param``/``param_id``), and a parameter may be referenced by id or display name, so
    delete-protection can never miss a widget the strict bind contract accepts.
    """
    refs: list[tuple[str, str, str]] = []
    param_by_name = {p.name: p.id for p in project.parameters if p.name}
    for page in project.pages:
        for w in page.widgets:
            bind = w.bind or {}
            if target_kind == "flow" and canonical_bind_flow(bind) == target_id:
                refs.append(("widget", w.id, f"页面 '{page.title}' 控件 '{w.title}'"))
            elif target_kind == "parameter":
                alias = canonical_bind_param(bind)
                if alias and (alias == target_id or param_by_name.get(alias) == target_id):
                    refs.append(("widget", w.id, f"页面 '{page.title}' 控件 '{w.title}'"))

    for flow in (*project.flows, *project.subflows):
        for node in _iter_nodes(flow.nodes):
            if target_kind == "subflow" and node.module_id == "flow.subflow" and node.params.get("subflow_id") == target_id:
                refs.append(("node", node.id, f"流程 '{flow.name}' 节点 '{node.name}'"))
            elif target_kind == "script" and node.module_id == "script.python" and node.params.get("script_id") == target_id:
                refs.append(("node", node.id, f"流程 '{flow.name}' 节点 '{node.name}'"))
            elif target_kind == "resource" and node.params.get("resource_id") == target_id:
                refs.append(("node", node.id, f"流程 '{flow.name}' 节点 '{node.name}'"))
    return refs


def find_widget_bindings(widget: WidgetSpec) -> list[str]:
    """Return human-readable descriptions of active bindings on a WidgetSpec."""
    bind = widget.bind or {}
    title = widget.title or widget.id
    items: list[str] = []
    flow = canonical_bind_flow(bind)
    if flow:
        items.append(f"{title} (流程: {flow})")
    command = str(bind.get("command") or "").strip()
    if command:
        items.append(f"{title} (模块: {command})")
    param = canonical_bind_param(bind)
    if param:
        items.append(f"{title} (参数: {param})")
    source = str(bind.get("source") or "").strip()
    if source:
        items.append(f"{title} (数据源: {source})")
    return items


def find_page_bindings(page: PageSpec) -> list[str]:
    """Return all active widget binding descriptions on a PageSpec."""
    items: list[str] = []
    for w in page.widgets:
        items.extend(find_widget_bindings(w))
    return items


def is_id_unique(project: ProjectSpec, kind: str, candidate_id: str) -> bool:
    """Check whether candidate_id is unused within its scope ('page'|'widget'|'flow'|'subflow'|'script'|'resource'|'parameter')."""
    if kind == "page":
        return all(p.id != candidate_id for p in project.pages)
    if kind == "widget":
        return all(w.id != candidate_id for p in project.pages for w in p.widgets)
    collections = {
        "flow": project.flows,
        "subflow": project.subflows,
        "script": project.scripts,
        "resource": project.resources,
        "parameter": project.parameters,
    }
    return all(obj.id != candidate_id for obj in collections.get(kind, ()))
