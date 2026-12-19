"""Headless flow execution state machine for ir_test_runner (zero Qt).

Supports the WS-1000 structured flow primitives on top of loops/branches/subflows:

* ``flow.gateway``  (多路条件网关) — first matching ``flow.branch`` child wins;
* ``flow.exit_loop`` (跳出循环) — clean early exit of the nearest enclosing loop;
* ``flow.parallel`` (并发分支) — ``ThreadPoolExecutor`` fan-out of direct children;

plus the ``ProcessVarFuncCfgWidget`` system built-in variables (``$start_time``,
``$elapsed_s``, ``$step_name``, ``$step_ok``) maintained in ``ctx.vars``.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
import ast
from pathlib import Path
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from ir_test_designer.core.conditions import (
    ConditionGroup,
    eval_condition_expr,
    eval_condition_group,
    validate_condition_expr,
)
from ir_test_designer.core.modules import ModuleRegistry, create_default_registry
from ir_test_designer.core.project import FlowNodeSpec, FlowSpec, ProjectSpec
from ir_test_designer.core.validation import validate_project
from ir_test_runner.context import (
    CriticalFaultError,
    ExecutionTraceItem,
    NodeHandler,
    PauseState,
    RunContext,
    default_simulated_handlers,
)
from ir_test_runner.snapshot import RunSnapshot, snapshot_from_project


#: WS-1000 ``ProcessVarFuncCfgWidget`` system built-in variables (reserved ``$`` namespace).
SYSTEM_VAR_START_TIME = "$start_time"
SYSTEM_VAR_ELAPSED_S = "$elapsed_s"
SYSTEM_VAR_STEP_NAME = "$step_name"
SYSTEM_VAR_STEP_OK = "$step_ok"
SYSTEM_VAR_NAMES: tuple[str, ...] = (
    SYSTEM_VAR_START_TIME,
    SYSTEM_VAR_ELAPSED_S,
    SYSTEM_VAR_STEP_NAME,
    SYSTEM_VAR_STEP_OK,
)

#: ``flow.parallel`` hard caps: requested workers and thread-pool size.
PARALLEL_DEFAULT_WORKERS = 8
PARALLEL_MAX_WORKERS_CAP = 8

#: Branch aliases understood by ``flow.gateway`` / ``flow.branch`` children.
BRANCH_SLOT_MODULES = ("flow.branch.then", "flow.branch.else")

#: Python literal names that never denote a user variable inside a condition expression.
_CONDITION_LITERAL_NAMES: frozenset[str] = frozenset({"True", "False", "None"})

#: Comparison operators accepted inside a structured ``ConditionGroup``.
_CONDITION_GROUP_OPS: tuple[str, ...] = ("==", "!=", "<", "<=", ">", ">=", "in", "contains")


#: Sentinel for "this variable reference does not exist" (never ``None``!).
_MISSING: Any = object()


def _var_ref_path(value: Any) -> str:
    """Resolve one condition operand into a variable path (``""`` for literals).

    ``"${missing.kpi}"`` / ``"missing.kpi"`` both yield the dotted path ``"missing.kpi"``;
    non-identifier text and Python literals (``True``/``False``/``None``) yield ``""``.
    """
    text = str(value if value is not None else "").strip()
    if text.startswith("${") and text.endswith("}"):
        text = text[2:-1].strip()
    parts = text.split(".")
    if not text or any(not part.isidentifier() for part in parts):
        return ""
    if len(parts) == 1 and parts[0] in _CONDITION_LITERAL_NAMES:
        return ""
    return text


def _ref_root(ref: str) -> str:
    """Root variable name of a (possibly dotted) reference."""
    return ref.split(".", 1)[0]


def _resolve_var_ref(vars_map: Mapping[str, Any], ref: str) -> Any:
    """Resolve ``ref`` (``a`` / ``a.b.c``) against ``vars_map``; ``_MISSING`` if absent.

    A dotted reference is accepted either as a literal top-level key (``"a.b"`` set as one
    variable) or as a nested path (``vars_map["a"]["b"]``). Nothing ever defaults to
    ``None``, so a missing KPI can never be mistaken for a real value.
    """
    if ref in vars_map:
        return vars_map[ref]
    parts = ref.split(".")
    current: Any = vars_map.get(parts[0], _MISSING)
    for part in parts[1:]:
        if current is _MISSING:
            return _MISSING
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return _MISSING
    return current


def gate_condition_var_names(raw: Any) -> list[str]:
    """Variable names read by a ``flow.manual_gate`` ``only_when`` condition.

    Accepts the two shipped condition shapes: an AST-whitelisted string expression (names
    from ``ast.Name``, Python ``True``/``False``/``None`` excluded) and a structured
    ``ConditionGroup`` mapping (``left`` / ``field`` / ``var`` operands plus ``${var}``
    right-hand references, dotted paths preserved). ``None`` / empty text carries no
    condition and yields ``[]``.

    Raises:
        ValueError: empty structured group, unknown ``logic`` word, invalid syntax, or
            unsupported type. An empty group would evaluate to ``True`` and an unknown
            logic word used to silently mean ``"and"``, so both are always rejected here.
    """
    if raw is None:
        return []
    names: list[str] = []

    def _add(name: str) -> None:
        if name and name not in names:
            names.append(name)

    if isinstance(raw, dict):
        group = ConditionGroup.from_dict(raw)
        if not group.items:
            raise ValueError("人工判定 only_when 结构化条件不能为空（空条件组会恒为真）")
        for item in group.items:
            if item.op not in _CONDITION_GROUP_OPS:
                raise ValueError(f"不支持的比较运算符: {item.op}")
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            for key in ("left", "field", "var"):
                _add(_var_ref_path(item.get(key)))
            right = item.get("right")
            if isinstance(right, str) and right.strip().startswith("${"):
                _add(_var_ref_path(right))
        return names
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        err = validate_condition_expr(text)
        if err is not None:
            raise ValueError(err)
        for node in ast.walk(ast.parse(text, mode="eval")):
            if isinstance(node, ast.Name) and node.id not in _CONDITION_LITERAL_NAMES:
                _add(node.id)
        return names
    raise ValueError(f"人工判定 only_when 类型必须为字符串或结构化条件组，实际为 {type(raw).__name__}")


def gate_condition_is_empty(raw: Any) -> bool:
    """``True`` when ``only_when`` means "wait on every attempt" (no condition)."""
    if raw is None:
        return True
    if isinstance(raw, str):
        return not raw.strip()
    return False


def format_start_time() -> str:
    """``$start_time`` value format: ``YYYY-MM-DD HH:MM:SS`` (local wall clock)."""
    return time.strftime("%Y-%m-%d %H:%M:%S")


class _ExitLoopSignal(BaseException):
    """Internal control signal raised by ``flow.exit_loop`` (never a failure).

    Derives from ``BaseException`` on purpose: every per-node handler in the engine
    catches ``Exception`` to turn errors into ``FAILED`` trace entries, and an early loop
    exit must pass through those untouched until the owning ``flow.loop`` consumes it.
    """

    def __init__(self, node_id: str = "", node_name: str = "") -> None:
        super().__init__(f"退出循环: {node_name or node_id}")
        self.node_id = node_id
        self.node_name = node_name


class RunnerState(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    CANCELLING = "CANCELLING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


@dataclass
class RunReport:
    run_id: str
    flow_id: str
    state: RunnerState
    trace: list[ExecutionTraceItem]
    vars: dict[str, Any]
    error: str = ""
    #: Reserved WS-1000 system variables (``$start_time`` / ``$elapsed_s`` / ...).
    #: ``vars`` keeps carrying user data only, so existing callers stay compatible.
    system_vars: dict[str, Any] = field(default_factory=dict)


class RunnerEngine:
    """Headless flow executor supporting loops, branches, subflows, scripts & cooperative cancel."""

    def __init__(
        self,
        *,
        registry: ModuleRegistry | None = None,
        handlers: dict[str, NodeHandler] | None = None,
        debug_controller: Any | None = None,
        project_dir: Path | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.registry = registry or create_default_registry()
        self.handlers = dict(default_simulated_handlers())
        if handlers:
            self.handlers.update(handlers)
        self.debug_controller = debug_controller
        self.project_dir: Path | None = Path(project_dir).resolve() if project_dir else None
        #: Injectable monotonic clock (elapsed variables, waits); ``time.monotonic`` default.
        self.clock: Callable[[], float] = clock or time.monotonic
        self._active_flow_id: str = ""
        self.state = RunnerState.IDLE
        #: Context of the active/last run (pause/cancel API delegates to it).
        self._ctx: RunContext | None = None
        #: Clock value at flow start (``$elapsed_s`` source); ``None`` before a run.
        self._run_start_mono: float | None = None
        #: Clock of the active run (the caller's ``ctx.clock`` wins over ``engine.clock``).
        self._run_clock: Callable[[], float] = self.clock
        #: Per-thread ``flow.loop`` nesting depth (``flow.exit_loop`` only breaks its own loop).
        self._local = threading.local()

    # ------------------------------------------------------------------ 暂停/取消 API
    @property
    def context(self) -> RunContext | None:
        """Context of the active/last run (``None`` before the first run)."""
        return self._ctx

    def request_pause(self, reason: str = "") -> bool:
        """Ask the active run to pause at the next safe node/iteration boundary."""
        ctx = self._ctx
        return bool(ctx is not None and ctx.request_pause(reason))

    def resume(self) -> bool:
        """Release a pending/active cooperative pause on the active run."""
        ctx = self._ctx
        return bool(ctx is not None and ctx.resume())

    def pause_state(self) -> PauseState:
        """Thread-safe pause snapshot (``requested=False`` when there is no run)."""
        ctx = self._ctx
        return ctx.pause_state() if ctx is not None else PauseState()

    def request_cancel(self) -> None:
        """Cancel the active run; cancellation always wins over a pending pause."""
        ctx = self._ctx
        if ctx is not None:
            ctx.request_cancel()

    # ------------------------------------------------------------------ 系统变量
    def _elapsed_s(self) -> float:
        """Seconds since flow start, rounded for ``$elapsed_s`` (``0.0`` outside a run)."""
        start = self._run_start_mono
        if start is None:
            return 0.0
        return round(max(0.0, self._run_clock() - start), 4)

    def _mark_step_start(self, ctx: RunContext, node: FlowNodeSpec) -> None:
        """Publish ``$step_name`` / ``$elapsed_s`` before a node dispatches."""
        ctx.update_vars(
            {
                SYSTEM_VAR_STEP_NAME: node.name or node.id,
                SYSTEM_VAR_ELAPSED_S: self._elapsed_s(),
            }
        )

    def _mark_step_end(self, ctx: RunContext, ok: bool) -> None:
        """Publish ``$step_ok`` / ``$elapsed_s`` after a node finished."""
        ctx.update_vars({SYSTEM_VAR_STEP_OK: bool(ok), SYSTEM_VAR_ELAPSED_S: self._elapsed_s()})

    # ------------------------------------------------------------------ 循环深度
    @property
    def _loop_depth(self) -> int:
        return int(getattr(self._local, "loop_depth", 0))

    def _push_loop(self) -> None:
        self._local.loop_depth = self._loop_depth + 1

    def _pop_loop(self) -> None:
        self._local.loop_depth = max(0, self._loop_depth - 1)

    # ------------------------------------------------------------------ 条件求值
    def _condition_env(self, ctx: RunContext) -> dict[str, Any]:
        """Thread-safe shallow view of ``ctx.vars`` plus ``prev_ok`` for condition eval."""
        with ctx.lock:
            env = dict(ctx.vars)
        env["prev_ok"] = ctx.prev_ok
        return env

    def _eval_condition(
        self,
        raw: Any,
        ctx: RunContext,
        *,
        env: dict[str, Any] | None = None,
    ) -> bool:
        """Evaluate a branch condition: structured ``ConditionGroup`` dict or AST string.

        An empty/absent condition has no truth value of its own and is reported as
        ``True`` (callers decide whether that means "fallback"). ``env`` overrides the
        default ``ctx.vars`` scope (used by ``flow.manual_gate`` to inject strictly
        resolved ``only_when`` references, including dotted paths).
        """
        scope = self._condition_env(ctx) if env is None else env
        if isinstance(raw, dict):
            return bool(eval_condition_group(ConditionGroup.from_dict(raw), scope))
        text = str(raw or "").strip()
        if not text:
            return True
        return bool(eval_condition_expr(text, scope))

    @staticmethod
    def _is_fallback_condition(raw: Any) -> bool:
        """A branch with no expression (or ``default=True``) is a gateway fallback."""
        if isinstance(raw, dict):
            return not (raw.get("items") or [])
        return not str(raw or "").strip()

    def _branch_selected_children(
        self,
        branch: FlowNodeSpec,
        ctx: RunContext,
        params: dict[str, Any],
    ) -> list[FlowNodeSpec]:
        """Children of one ``flow.branch`` that its own condition selects."""
        matched = self._eval_condition(params.get("condition"), ctx)
        target_slot = BRANCH_SLOT_MODULES[0] if matched else BRANCH_SLOT_MODULES[1]
        slot = next((child for child in branch.children if child.module_id == target_slot), None)
        if slot is not None:
            return list(slot.children)
        if not matched:
            return []
        return [child for child in branch.children if child.module_id not in BRANCH_SLOT_MODULES]

    def _resolve_params(self, params: dict[str, Any], ctx: RunContext) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for k, v in (params or {}).items():
            if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
                var_name = v[2:-1].strip()
                resolved[k] = deepcopy(ctx.get_var(var_name, v))
            else:
                resolved[k] = deepcopy(v)
        return resolved

    def _should_run(self, node: FlowNodeSpec, ctx: RunContext) -> bool:
        if ctx.is_stopped():
            return node.execution == "always"
        if node.execution == "always":
            return True
        if node.execution == "on_prev_fail":
            return not ctx.prev_ok
        return ctx.prev_ok

    def _exec_cancel_cleanup(
        self,
        nodes: list[FlowNodeSpec],
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
    ) -> tuple[bool, str]:
        """Run nested ``always`` cleanup nodes hidden below skipped containers."""
        any_failure = False
        first_err = ""
        for node in nodes:
            if node.execution == "always":
                failed, err = self._exec_node_list([node], project, ctx, subflow_stack)
            elif node.children or node.module_id == "flow.branch":
                failed, err = self._exec_cancel_cleanup_for_container(node, project, ctx, subflow_stack)
            else:
                failed, err = False, ""
            if failed:
                any_failure = True
                if not first_err:
                    first_err = err
        return any_failure, first_err

    def _exec_cancel_cleanup_for_container(
        self,
        node: FlowNodeSpec,
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
    ) -> tuple[bool, str]:
        """Run only cleanup children that are semantically reachable from a container."""
        if node.module_id != "flow.branch":
            return self._exec_cancel_cleanup(node.children, project, ctx, subflow_stack)
        try:
            params = self._resolve_params(node.params, ctx)
            selected = self._branch_selected_children(node, ctx, params)
            return self._exec_cancel_cleanup(selected, project, ctx, subflow_stack)
        except Exception as exc:
            return True, str(exc)

    def _exec_manual_gate(
        self,
        node: FlowNodeSpec,
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
        params: dict[str, Any],
    ) -> tuple[bool, str, dict[str, Any], str]:
        """Run the judgment children, then wait for the operator decision.

        Per-attempt order is strict and non-negotiable:

        1. snapshot ``ctx.vars`` / ``ctx.trace`` and run ``node.children``;
        2. a stop request wins over everything else (``CANCELLED``, ``triggered=False``);
        3. a failed child always fails the node (never bypassed by ``only_when``);
        4. a non-empty ``only_when`` must reference variables that exist **and** were
           produced by this very attempt (a ``retry`` may not reuse a stale KPI, a gate
           without judgment children may not reuse history);
        5. ``only_when`` false ⇒ ``auto_bypass`` without waiting;
        6. otherwise wait for ``pass`` / ``retry`` / ``skip`` / ``fail`` / ``cancel``.

        Returns ``(raw_ok, error, outputs, status_override)``. Only "skip" and "cancel"
        need a status override; pass/fail flow through the normal success mapping so the
        node's ``result`` mode keeps working like any other node.
        """
        prompt = str(params.get("prompt") or "")
        timeout_s = max(0.0, float(params.get("timeout_s", 10.0)))
        max_retries = max(0, int(params.get("max_retries", 5)))
        allow_auto_pass = bool(params.get("allow_auto_pass", True))
        raw_only_when = params.get("only_when")
        # Config errors (bad syntax / empty group / unknown logic / wrong type) fail the
        # node up front, before any measurement child runs.
        condition_names = gate_condition_var_names(raw_only_when)
        only_when_active = not gate_condition_is_empty(raw_only_when)
        if only_when_active and not node.children:
            raise RuntimeError(
                "带 only_when 条件的 flow.manual_gate 必须包含产生指标的子节点，禁止沿用历史变量静默放行"
            )
        cancelled_outputs = {"decision": "cancel", "attempts": 0, "passed": False, "triggered": False}
        attempt = 0
        while True:
            attempt += 1
            if ctx.is_stopped():
                return True, "", dict(cancelled_outputs, attempts=attempt), "CANCELLED"
            # Shallow view: value identity must survive the attempt (no deepcopy, no ``!=``).
            vars_before = self._var_refs(ctx)
            trace_len_before = self._trace_len(ctx)
            child_fail, child_err = self._exec_node_list(node.children, project, ctx, subflow_stack)
            if ctx.is_stopped():
                return True, "", dict(cancelled_outputs, attempts=attempt), "CANCELLED"
            if child_fail:
                return (
                    False,
                    child_err or "人工判定子节点执行失败",
                    {"decision": "child_failed", "attempts": attempt, "passed": False, "triggered": False},
                    "",
                )
            if only_when_active:
                produced = self._attempt_produced_vars(ctx, trace_len_before, vars_before)
                scope = self._gate_condition_env(ctx, condition_names, produced)
                if not self._eval_condition(raw_only_when, ctx, env=scope):
                    ctx.log(f"人工判定 {node.name} 条件未触发，自动放行")
                    return (
                        True,
                        "",
                        {"decision": "auto_bypass", "attempts": attempt, "passed": True, "triggered": False},
                        "",
                    )
            decision = ctx.manual_gate.wait_for_decision(
                node.id,
                prompt,
                timeout_s,
                ctx.cancel_event,
                attempt=attempt,
                allow_auto_pass=allow_auto_pass,
            )
            ctx.log(f"人工判定 {node.name} 第 {attempt} 次：{decision}")
            outputs = {
                "decision": decision,
                "attempts": attempt,
                "passed": decision in ("pass", "skip"),
                "triggered": True,
            }
            if decision == "retry":
                if attempt > max_retries:
                    return False, "人工判定重试次数已用尽", outputs, ""
                continue
            if decision == "pass":
                return True, "", outputs, ""
            if decision == "skip":
                return True, "", outputs, "SKIPPED"
            if decision == "fail":
                return False, "人工判定失败", outputs, ""
            ctx.request_cancel()
            return True, "", outputs, "CANCELLED"

    @staticmethod
    def _trace_len(ctx: RunContext) -> int:
        """Thread-safe ``len(ctx.trace)`` marker used to bound one attempt."""
        with ctx.lock:
            return len(ctx.trace)

    @staticmethod
    def _var_refs(ctx: RunContext) -> dict[str, Any]:
        """Shallow ``ctx.vars`` view: value identity survives the attempt (no deepcopy)."""
        with ctx.lock:
            return dict(ctx.vars)

    @staticmethod
    def _attempt_produced_vars(
        ctx: RunContext,
        trace_len_before: int,
        vars_before: dict[str, Any],
    ) -> set[str]:
        """Variable keys produced/updated by the children of *this* attempt only.

        Three **comparison-free** signals are merged: the ``outputs`` keys of every trace
        entry appended since ``trace_len_before`` (so a re-published identical value still
        counts), keys newly added to ``ctx.vars``, and value object-identity changes.
        ``vars_before`` is a *shallow* view and no ``!=`` comparison is ever made, so a
        NumPy array (or any other non-scalar) can neither raise nor be mistaken for a
        freshly measured variable.
        """
        with ctx.lock:
            new_items = list(ctx.trace[max(0, trace_len_before) :])
            vars_after = dict(ctx.vars)
        produced: set[str] = {str(key) for item in new_items for key in item.outputs}
        for key, actual in vars_after.items():
            name = str(key)
            if name in produced:
                continue
            if name not in vars_before or actual is not vars_before[name]:
                produced.add(name)
        return produced

    def _gate_condition_env(
        self,
        ctx: RunContext,
        refs: list[str],
        produced: set[str],
    ) -> dict[str, Any]:
        """Evaluation scope for ``only_when`` with every reference strictly resolved.

        A reference such as ``${missing.kpi}`` is resolved against ``ctx.vars`` either as a
        literal top-level key or as a nested path (``ctx.vars["missing"]["kpi"]``). Missing
        paths and variables that this attempt did not produce raise instead of letting
        ``None == 0`` evaluate to ``False`` and silently auto-bypass the operator gate.
        """
        scope = self._condition_env(ctx)
        with ctx.lock:
            vars_map = dict(ctx.vars)
        for ref in refs:
            value = _resolve_var_ref(vars_map, ref)
            if value is _MISSING:
                raise RuntimeError(f"人工判定条件变量 {ref} 不存在，禁止静默放行")
            root = _ref_root(ref)
            # Freshness may be reported under the root name (whole object re-published) or
            # under the literal dotted key (``{"a.b": 0}`` published as one variable).
            if not ({root, ref} & produced):
                raise RuntimeError(f"人工判定条件变量 {ref} 未在本轮测量中产出")
            scope[ref] = value
        return scope

    def _run_children_ok(
        self,
        nodes: list[FlowNodeSpec],
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
    ) -> tuple[bool, str]:
        """Run ``nodes`` and normalize the engine's ``(failure, error)`` into ``(ok, error)``."""
        failed, err = self._exec_node_list(nodes, project, ctx, subflow_stack)
        return (not failed), err

    def _exec_gateway(
        self,
        node: FlowNodeSpec,
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
        outputs: dict[str, Any],
    ) -> tuple[bool, str]:
        """``flow.gateway``: run the children of the first matching child branch.

        Children are evaluated in document order. A ``flow.branch`` child participates as a
        conditional candidate; when it carries ``params.default=True`` (or an empty/absent
        condition) it only runs if no earlier conditional branch matched. A non-branch child
        is an unconditional candidate. No match at all is a clean, successful no-op.
        """
        fallback: tuple[int, FlowNodeSpec] | None = None
        chosen: tuple[int, FlowNodeSpec] | None = None
        label = node.name or node.id
        for index, child in enumerate(node.children):
            if ctx.is_stopped():
                break
            if child.module_id == "flow.branch":
                branch_params = self._resolve_params(child.params, ctx)
                if bool(branch_params.get("default")) or self._is_fallback_condition(branch_params.get("condition")):
                    if fallback is None:
                        fallback = (index, child)
                    continue
                if self._eval_condition(branch_params.get("condition"), ctx):
                    chosen = (index, child)
                    break
            else:
                chosen = (index, child)
                break
        if chosen is None:
            chosen = fallback
        outputs.update(
            {
                "gateway": label,
                "branch_index": -1 if chosen is None else chosen[0],
                "branch_id": "" if chosen is None else chosen[1].id,
                "branches": len(node.children),
            }
        )
        if chosen is None:
            ctx.log(f"网关 {label}：无匹配分支，跳过")
            return True, ""

        index, child = chosen
        ctx.log(f"网关 {label}：命中第 {index + 1} 个分支（{child.name or child.id}）")
        if child.module_id == "flow.branch":
            branch_params = self._resolve_params(child.params, ctx)
            targets = self._branch_selected_children(child, ctx, branch_params)
            return self._run_children_ok(targets, project, ctx, subflow_stack)
        return self._run_children_ok([child], project, ctx, subflow_stack)

    def _should_exit_loop(self, params: dict[str, Any], ctx: RunContext) -> bool:
        """``flow.exit_loop`` fires unconditionally when no condition is configured."""
        raw = params.get("condition")
        if self._is_fallback_condition(raw):
            return True
        return self._eval_condition(raw, ctx)

    def _exec_parallel(
        self,
        node: FlowNodeSpec,
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
        params: dict[str, Any],
        outputs: dict[str, Any],
    ) -> tuple[bool, str]:
        """``flow.parallel``: run every direct child concurrently on a bounded thread pool.

        All children are submitted up front so the wall-clock cost is the slowest branch,
        not the sum. Results are collected in document order so the reported failure is
        deterministic. A ``_ExitLoopSignal`` raised in a worker thread cannot break the
        caller's loop, so it degrades to a clean no-op for that branch.
        """
        children = list(node.children)
        if not children:
            outputs.update({"branches": 0, "completed": 0, "failed": 0})
            return True, ""
        try:
            requested = int(params.get("max_workers", PARALLEL_DEFAULT_WORKERS) or PARALLEL_DEFAULT_WORKERS)
        except (TypeError, ValueError):
            requested = PARALLEL_DEFAULT_WORKERS
        max_workers = min(PARALLEL_MAX_WORKERS_CAP, max(1, requested), max(1, len(children)))
        prev_ok_before = ctx.prev_ok
        base_vars = ctx.snapshot_vars()
        branch_contexts: list[RunContext] = []
        results: list[tuple[bool, str]] = []
        pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ws-parallel")
        try:
            futures = []
            for child in children:
                # Per-branch isolated RunContext: shares stop_event, lock, trace & logs
                # with parent, while isolating prev_ok, $step_*, and branch-local loop vars.
                branch_ctx = RunContext(
                    initial_vars=deepcopy(base_vars),
                    run_id=ctx.run_id,
                    clock=ctx.clock,
                    control_owner=ctx,
                    pause_enabled=False,
                )
                branch_ctx._lock = ctx._lock
                branch_ctx._cancel_event = ctx._cancel_event
                branch_ctx.manual_gate = ctx.manual_gate
                branch_ctx.trace = ctx.trace
                branch_ctx.logs = ctx.logs
                branch_ctx.prev_ok = prev_ok_before
                branch_contexts.append(branch_ctx)
                futures.append(
                    pool.submit(self._exec_parallel_child, child, project, branch_ctx, set(subflow_stack))
                )
            for future in futures:
                try:
                    failed, err = future.result()
                    results.append((not failed, err))
                except _ExitLoopSignal:
                    results.append((True, ""))
                except BaseException as exc:  # noqa: BLE001 - 子线程异常必须转成节点失败
                    results.append((False, str(exc) or exc.__class__.__name__))
        finally:
            pool.shutdown(wait=True)

        # Deterministic fan-in merge in document order: only merge user vars written/changed
        # by each branch (system vars like $step_name/$step_ok remain owned by the parent).
        merged_delta: dict[str, Any] = {}
        for branch_ctx in branch_contexts:
            branch_vars = branch_ctx.snapshot_vars()
            for key, value in branch_vars.items():
                if key.startswith("$"):
                    continue
                if key not in base_vars or base_vars[key] != value:
                    merged_delta[key] = value
        if merged_delta:
            ctx.update_vars(merged_delta)

        failures = [(index, err) for index, (ok, err) in enumerate(results) if not ok]
        outputs.update(
            {
                "branches": len(children),
                "completed": len(children) - len(failures),
                "failed": len(failures),
            }
        )
        ctx.prev_ok = not failures and prev_ok_before
        if failures:
            first_index, first_err = failures[0]
            name = children[first_index].name or children[first_index].id
            ctx.log(f"并发分支 {node.name or node.id}：{len(failures)} 个分支失败，首个为 {name}")
            return False, first_err or f"并发分支失败: {name}"
        ctx.log(f"并发分支 {node.name or node.id}：{len(children)} 个分支全部完成（max_workers={max_workers}）")
        return True, ""

    def _exec_parallel_child(
        self,
        child: FlowNodeSpec,
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
    ) -> tuple[bool, str]:
        """Run one direct ``flow.parallel`` child as an independent single-node sequence."""
        return self._exec_node_list([child], project, ctx, subflow_stack)

    def _exec_script_isolated(
        self,
        scr: Any,
        inputs: dict[str, Any],
        params: dict[str, Any],
        ctx: RunContext,
        *,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Run a trusted pure-compute script in a fresh ``python -I -B -X utf8`` child.

        Provides crash/hang/timeout/cancel isolation (no hardware handles, no Qt).
        This is **not** an OS-level security sandbox; inputs/params must be JSON-safe.
        """
        import json
        import subprocess
        import sys
        import tempfile
        import time

        bootstrap = r"""
import json, sys, traceback
payload = json.load(sys.stdin)
ns = {}
exec(compile(payload["code"], payload["filename"], "exec"), ns)
fn = ns.get(payload["entry"])
if not callable(fn):
    raise RuntimeError(f"脚本缺少可调用入口 {payload['entry']}()")
class _IsoCtx:
    def __init__(self, vars_dict):
        self.vars = dict(vars_dict)
    def get_var(self, k, default=None):
        return self.vars.get(k, default)
    def set_var(self, k, v):
        self.vars[k] = v
    def is_stopped(self):
        return False
    def log(self, _msg):
        pass
    def progress(self, *_a, **_kw):
        pass
result = fn(_IsoCtx(payload["inputs"]), payload["inputs"], payload["params"])
out = result if isinstance(result, dict) else {"result": result}
with open(payload["result_path"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True, "outputs": out}, fh, ensure_ascii=False)
"""

        def _jsonable(value: Any) -> Any:
            if value is None or isinstance(value, (bool, int, float, str)):
                return value
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, dict):
                return {str(k): _jsonable(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [_jsonable(v) for v in value]
            tolist = getattr(value, "tolist", None)
            if callable(tolist):
                try:
                    return _jsonable(tolist())
                except Exception:
                    pass
            item = getattr(value, "item", None)
            if callable(item):
                try:
                    return _jsonable(item())
                except Exception:
                    pass
            return str(value)

        with tempfile.TemporaryDirectory(prefix="ws_iso_script_") as tmp_dir:
            res_path = Path(tmp_dir) / "result.json"
            payload = {
                "code": scr.content.removeprefix("\ufeff"),
                "filename": scr.path,
                "entry": scr.entry,
                "inputs": _jsonable(inputs),
                "params": _jsonable(params),
                "result_path": str(res_path),
            }
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=tmp_dir,
                text=True,
                encoding="utf-8",
            )
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(payload, ensure_ascii=False))
            proc.stdin.close()
            deadline = time.monotonic() + max(0.1, float(timeout_s))
            while proc.poll() is None:
                if ctx.is_stopped():
                    proc.kill()
                    proc.wait(timeout=2.0)
                    raise RuntimeError(f"隔离脚本 {scr.path} 已按取消请求终止")
                if time.monotonic() >= deadline:
                    proc.kill()
                    proc.wait(timeout=2.0)
                    raise TimeoutError(f"隔离脚本 {scr.path} 执行超时（>{timeout_s:g}s）")
                time.sleep(0.01)
            stderr_text = proc.stderr.read() if proc.stderr is not None else ""
            if proc.returncode != 0:
                detail = stderr_text.strip().splitlines()[-1] if stderr_text.strip() else f"exit={proc.returncode}"
                raise RuntimeError(f"隔离脚本 {scr.path} 执行失败：{detail}")
            if not res_path.is_file():
                raise RuntimeError(f"隔离脚本 {scr.path} 未写出结果文件")
            data = json.loads(res_path.read_text(encoding="utf-8"))
            outputs = data.get("outputs")
            return dict(outputs) if isinstance(outputs, dict) else {"result": outputs}

    def _exec_script(self, project: ProjectSpec, script_id: str, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        scr = next((s for s in project.scripts if s.id == script_id), None)
        if scr is None:
            raise KeyError(f"未找到脚本: {script_id}")
        raw_base = (
            self.project_dir
            or getattr(project, "_source_dir", None)
            or ctx.get_var("$project_dir")
        )
        base_dir = Path(raw_base).resolve() if raw_base else None
        inputs = ctx.snapshot_vars()
        if base_dir is not None and not inputs.get("$project_dir"):
            inputs["$project_dir"] = str(base_dir)
        exec_mode = str(params.get("execution_mode") or "in_process").strip().lower()
        if exec_mode == "isolated":
            timeout_raw = params.get("timeout_s", 10.0)
            try:
                timeout_s = float(timeout_raw)
            except (TypeError, ValueError):
                timeout_s = 10.0
            return self._exec_script_isolated(scr, inputs, params, ctx, timeout_s=timeout_s)
        ns: dict[str, Any] = {}
        filename = scr.path
        if base_dir is not None:
            script_file = (base_dir / scr.path).resolve()
            ns["__file__"] = str(script_file)
            filename = str(script_file)
        exec(compile(scr.content.removeprefix("\ufeff"), filename, "exec"), ns)
        fn = ns.get(scr.entry)
        if not callable(fn):
            raise RuntimeError(f"脚本 {scr.path} 缺少可调用入口 {scr.entry}()")
        res = fn(ctx, inputs, params)
        return dict(res) if isinstance(res, dict) else {"result": res}

    def _exec_node_list(
        self,
        nodes: list[FlowNodeSpec],
        project: ProjectSpec,
        ctx: RunContext,
        subflow_stack: set[str],
    ) -> tuple[bool, str]:
        """Execute a sequence of nodes; return (unabsorbed_failure, first_error)."""
        unabsorbed_failure = False
        first_err = ""
        for node in nodes:
            # Safe boundary: cooperative pause parks here, never in the middle of a node.
            # A cancel request releases the pause immediately (cancel wins).
            ctx.wait_while_paused()
            stopped_at_gate = ctx.is_stopped()
            if stopped_at_gate and self.state == RunnerState.RUNNING:
                self.state = RunnerState.CANCELLING

            if not self._should_run(node, ctx):
                ctx.append_trace(
                    ExecutionTraceItem(
                        ordinal=0,
                        node_id=node.id,
                        module_id=node.module_id,
                        name=node.name,
                        status="SKIPPED",
                        attempt_id="",
                        params={},
                        outputs={},
                    )
                )
                if ctx.is_stopped() and (node.children or node.module_id == "flow.branch"):
                    cleanup_fail, cleanup_err = self._exec_cancel_cleanup([node], project, ctx, subflow_stack)
                    if cleanup_fail:
                        unabsorbed_failure = True
                        if not first_err:
                            first_err = cleanup_err
                continue

            attempt_id = f"att_{uuid4().hex[:8]}"
            ctx.active_attempt_id = attempt_id
            ctx.clear_commit_marker()
            t0 = time.perf_counter()
            vars_before = ctx.snapshot_vars()
            self._mark_step_start(ctx, node)
            params = self._resolve_params(node.params, ctx)
            trace_params = deepcopy(params)
            outputs: dict[str, Any] = {}
            err_msg = ""
            raw_ok = True
            gate_status = ""
            exit_signal: _ExitLoopSignal | None = None
            stopped_before_dispatch = ctx.is_stopped()
            cleanup_mode = stopped_at_gate and node.execution == "always"
            cancelled_before_dispatch = stopped_before_dispatch and not cleanup_mode
            if self.debug_controller is not None and not cancelled_before_dispatch:
                proceed = self.debug_controller.on_before_node(
                    self._active_flow_id,
                    node.id,
                    node.name or node.id,
                    ctx.snapshot_vars(),
                )
                if not proceed:
                    ctx.request_cancel()
                    cancelled_before_dispatch = True

            try:
                if cancelled_before_dispatch:
                    if node.children or node.module_id == "flow.branch":
                        child_fail, child_err = self._exec_cancel_cleanup_for_container(
                            node, project, ctx, subflow_stack
                        )
                        if child_fail:
                            raw_ok = False
                            err_msg = child_err
                elif node.module_id == "flow.loop":
                    mode = str(params.get("mode", "count"))
                    var_name = str(params.get("var_name") or "i")
                    if mode == "count":
                        seq: list[Any] = list(range(max(0, int(params.get("count", 1)))))
                    else:
                        seq = list(params.get("items") or [])
                    if ctx.is_stopped():
                        child_fail, child_err = self._exec_cancel_cleanup_for_container(
                            node, project, ctx, subflow_stack
                        )
                        if child_fail:
                            raw_ok = False
                            err_msg = child_err
                    else:
                        self._push_loop()
                        try:
                            for item in seq:
                                if not ctx.wait_while_paused() or ctx.is_stopped():
                                    break
                                ctx.set_var(var_name, item)
                                try:
                                    child_fail, child_err = self._exec_node_list(
                                        node.children, project, ctx, subflow_stack
                                    )
                                except _ExitLoopSignal as signal:
                                    # ``flow.exit_loop``: clean early exit of *this* loop only.
                                    outputs["exited_early"] = True
                                    outputs["exit_node"] = signal.node_id
                                    ctx.log(f"循环 {node.name or node.id}：由 {signal.node_name or signal.node_id} 提前结束")
                                    child_fail, child_err = False, ""
                                    break
                                if child_fail:
                                    raw_ok = False
                                    if not err_msg:
                                        err_msg = child_err
                        finally:
                            self._pop_loop()
                elif not cancelled_before_dispatch and node.module_id == "flow.branch":
                    outputs["branch_taken"] = (
                        "then" if self._eval_condition(params.get("condition"), ctx) else "else"
                    )
                    targets = self._branch_selected_children(node, ctx, params)
                    child_fail, child_err = self._exec_node_list(targets, project, ctx, subflow_stack)
                    if child_fail:
                        raw_ok = False
                        err_msg = child_err
                elif not cancelled_before_dispatch and node.module_id == "flow.gateway":
                    raw_ok, err_msg = self._exec_gateway(node, project, ctx, subflow_stack, outputs)
                elif not cancelled_before_dispatch and node.module_id == "flow.parallel":
                    raw_ok, err_msg = self._exec_parallel(node, project, ctx, subflow_stack, params, outputs)
                elif not cancelled_before_dispatch and node.module_id == "flow.exit_loop":
                    # Outside any loop this is a documented clean no-op.
                    exits = self._loop_depth > 0 and self._should_exit_loop(params, ctx)
                    outputs["exited"] = bool(exits)
                    if exits:
                        exit_signal = _ExitLoopSignal(node.id, node.name)
                elif not cancelled_before_dispatch and node.module_id in ("flow.branch.then", "flow.branch.else"):
                    child_fail, child_err = self._exec_node_list(node.children, project, ctx, subflow_stack)
                    if child_fail:
                        raw_ok = False
                        err_msg = child_err
                elif not cancelled_before_dispatch and node.module_id == "flow.subflow":
                    sfid = str(params.get("subflow_id") or "")
                    if sfid in subflow_stack:
                        raise RuntimeError(f"检测到子流程递归: {sfid}")
                    sf = next((s for s in project.subflows if s.id == sfid), None)
                    if sf is None:
                        raise KeyError(f"未找到子流程: {sfid}")
                    subflow_stack.add(sfid)
                    try:
                        child_fail, child_err = self._exec_node_list(sf.nodes, project, ctx, subflow_stack)
                        if child_fail:
                            raw_ok = False
                            err_msg = child_err
                    finally:
                        subflow_stack.discard(sfid)
                elif not cancelled_before_dispatch and node.module_id == "flow.manual_gate":
                    raw_ok, err_msg, outputs, gate_status = self._exec_manual_gate(
                        node, project, ctx, subflow_stack, params
                    )
                elif not cancelled_before_dispatch and node.module_id == "script.python":
                    outputs = self._exec_script(project, str(params.get("script_id") or ""), ctx, params)
                elif not cancelled_before_dispatch and node.module_id in self.handlers:
                    outputs = self.handlers[node.module_id](ctx, params)
                elif not cancelled_before_dispatch:
                    raise KeyError(f"未注册执行器: {node.module_id}")
            except CriticalFaultError as exc:
                # Safety-critical fault: record it, stop the run, keep ``always`` cleanup.
                raw_ok = False
                err_msg = str(exc) or "关键故障"
                ctx.stop_critical(err_msg)
            except Exception as exc:
                raw_ok = False
                err_msg = str(exc)
            finally:
                ctx.active_attempt_id = ""

            critical_fault = ctx.is_critical_fault
            cancelled_during_node = not stopped_at_gate and ctx.is_stopped() and not critical_fault
            if (
                cancelled_during_node
                and node.module_id != "flow.manual_gate"
                and not ctx.has_committed
            ):
                outputs = {}
                if node.module_id == "script.python" or node.module_id in self.handlers:
                    ctx.replace_vars(vars_before)

            trace_outputs = deepcopy(outputs)
            ctx.update_vars({k: deepcopy(v) for k, v in outputs.items()})

            if node.result == "force_pass":
                effective_ok = True
            elif node.result == "invert":
                effective_ok = not raw_ok
            else:
                effective_ok = raw_ok

            ctx.prev_ok = effective_ok
            self._mark_step_end(ctx, bool(effective_ok))
            if not effective_ok:
                unabsorbed_failure = True
                if not first_err:
                    first_err = err_msg

            status = gate_status or (
                "CANCELLED" if cancelled_during_node else ("COMPLETED" if raw_ok else "FAILED")
            )
            ctx.append_trace(
                ExecutionTraceItem(
                    ordinal=0,
                    node_id=node.id,
                    module_id=node.module_id,
                    name=node.name,
                    status=status,
                    attempt_id=attempt_id,
                    params=trace_params,
                    outputs=trace_outputs,
                    error=err_msg,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            )
            if self.debug_controller is not None:
                dbg_state = (
                    "成功"
                    if status == "COMPLETED"
                    else ("失败" if status == "FAILED" else "不执行")
                )
                self.debug_controller.on_after_node(
                    self._active_flow_id,
                    node.id,
                    dbg_state,
                    ctx.snapshot_vars(),
                )
            if exit_signal is not None:
                # Raised *after* the trace entry so ``flow.exit_loop`` is fully auditable.
                raise exit_signal
        return unabsorbed_failure, first_err

    def run(
        self,
        source: RunSnapshot | ProjectSpec,
        *,
        flow_id: str | None = None,
        ctx: RunContext | None = None,
    ) -> RunReport:
        snapshot = source if isinstance(source, RunSnapshot) else snapshot_from_project(source)
        if not snapshot.verify_digests():
            self.state = RunnerState.FAILED
            return RunReport(run_id="", flow_id=flow_id or "", state=RunnerState.FAILED, trace=[], vars={}, error="快照摘要校验失败")

        project = snapshot.project
        # Script ``__file__`` / ``$project_dir`` anchor: explicit engine dir wins, then the
        # caller-supplied ProjectSpec source dir, then the snapshot root (``load_snapshot(dir)``
        # and the runner's ``FlowWorker`` both hand us snapshots), so exports never drift with
        # the launch ``cwd``.
        source_dir = (
            self.project_dir
            or getattr(source, "_source_dir", None)
            or getattr(source, "source_dir", None)
            or getattr(source, "root_dir", None)
            or (getattr(source.project, "_source_dir", None) if isinstance(source, RunSnapshot) else None)
        )
        if source_dir:
            setattr(project, "_source_dir", str(Path(source_dir).resolve()))
        errors = [i for i in validate_project(project, self.registry) if i.severity == "error"]
        if errors:
            self.state = RunnerState.FAILED
            return RunReport(run_id="", flow_id=flow_id or "", state=RunnerState.FAILED, trace=[], vars={}, error=errors[0].message)

        flow: FlowSpec | None = (
            next((f for f in project.flows if f.id == flow_id), None)
            if flow_id
            else (project.flows[0] if project.flows else None)
        )
        if flow is None:
            self.state = RunnerState.FAILED
            return RunReport(run_id="", flow_id=flow_id or "", state=RunnerState.FAILED, trace=[], vars={}, error="未找到目标流程")

        self._active_flow_id = flow.id

        if ctx is not None and ctx.is_finalized:
            self.state = RunnerState.FAILED
            return RunReport(
                run_id=ctx.run_id,
                flow_id=flow.id,
                state=RunnerState.FAILED,
                trace=[],
                vars=ctx.user_vars(),
                error="运行上下文已经终结，不能复用",
                system_vars=ctx.system_vars(),
            )

        if ctx is None:
            init_vars = {p.name: p.default for p in project.parameters}
            ctx = RunContext(initial_vars=init_vars, clock=self.clock)
        self._ctx = ctx

        # WS-1000 ``ProcessVarFuncCfgWidget`` system built-in variables (live in ``ctx.vars``).
        self._run_clock = ctx.clock
        self._run_start_mono = self._run_clock()
        ctx.update_vars(
            {
                SYSTEM_VAR_START_TIME: format_start_time(),
                SYSTEM_VAR_ELAPSED_S: 0.0,
                SYSTEM_VAR_STEP_NAME: "",
                SYSTEM_VAR_STEP_OK: True,
            }
        )
        self.state = RunnerState.RUNNING
        try:
            unabsorbed_failure, first_err = self._exec_node_list(flow.nodes, project, ctx, set())
        except _ExitLoopSignal:
            # ``flow.exit_loop`` outside any loop is a no-op; never let it fail the run.
            unabsorbed_failure, first_err = False, ""
        finally:
            ctx.update_vars({SYSTEM_VAR_ELAPSED_S: self._elapsed_s()})
        ctx.finalize()

        if ctx.is_critical_fault:
            # A critical fault is a FAILED run even though it also stopped dispatching.
            self.state = RunnerState.FAILED
        elif ctx.is_stopped():
            self.state = RunnerState.CANCELLED
        elif unabsorbed_failure:
            self.state = RunnerState.FAILED
        else:
            self.state = RunnerState.COMPLETED

        return RunReport(
            run_id=ctx.run_id,
            flow_id=flow.id,
            state=self.state,
            trace=deepcopy(ctx.trace),
            # ``vars`` stays user data only (backward compatible); ``$`` system variables
            # travel in ``system_vars`` / stay available on ``ctx.vars``.
            vars=ctx.user_vars(),
            error=ctx.critical_fault or first_err,
            system_vars=ctx.system_vars(),
        )
