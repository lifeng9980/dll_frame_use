"""Headless flow execution state machine for ir_test_runner (zero Qt)."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
import time
from typing import Any
from uuid import uuid4

from ir_test_designer.core.conditions import eval_condition_expr
from ir_test_designer.core.modules import ModuleRegistry, create_default_registry
from ir_test_designer.core.project import FlowNodeSpec, FlowSpec, ProjectSpec
from ir_test_designer.core.validation import validate_project
from ir_test_runner.context import ExecutionTraceItem, NodeHandler, RunContext, default_simulated_handlers
from ir_test_runner.snapshot import RunSnapshot, snapshot_from_project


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


class RunnerEngine:
    """Headless flow executor supporting loops, branches, subflows, scripts & cooperative cancel."""

    def __init__(
        self,
        *,
        registry: ModuleRegistry | None = None,
        handlers: dict[str, NodeHandler] | None = None,
    ) -> None:
        self.registry = registry or create_default_registry()
        self.handlers = dict(default_simulated_handlers())
        if handlers:
            self.handlers.update(handlers)
        self.state = RunnerState.IDLE

    def _resolve_params(self, params: dict[str, Any], ctx: RunContext) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for k, v in (params or {}).items():
            if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
                var_name = v[2:-1].strip()
                resolved[k] = deepcopy(ctx.vars.get(var_name, v))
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
            matched = eval_condition_expr(
                str(params.get("condition") or "True"),
                {**ctx.vars, "prev_ok": ctx.prev_ok},
            )
            target_slot = "flow.branch.then" if matched else "flow.branch.else"
            slot = next((child for child in node.children if child.module_id == target_slot), None)
            selected = slot.children if slot is not None else (
                [child for child in node.children if child.module_id not in ("flow.branch.then", "flow.branch.else")]
                if matched
                else []
            )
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

        Returns ``(raw_ok, error, outputs, status_override)``. Only "skip" and "cancel"
        need a status override; pass/fail flow through the normal success mapping so the
        node's ``result`` mode keeps working like any other node.
        """
        prompt = str(params.get("prompt") or "")
        timeout_s = max(0.0, float(params.get("timeout_s", 10.0)))
        max_retries = max(0, int(params.get("max_retries", 5)))
        allow_auto_pass = bool(params.get("allow_auto_pass", True))
        cancelled_outputs = {"decision": "cancel", "attempts": 0, "passed": False}
        attempt = 0
        while True:
            attempt += 1
            if ctx.is_stopped():
                return True, "", dict(cancelled_outputs, attempts=attempt), "CANCELLED"
            child_fail, child_err = self._exec_node_list(node.children, project, ctx, subflow_stack)
            if ctx.is_stopped():
                return True, "", dict(cancelled_outputs, attempts=attempt), "CANCELLED"
            if child_fail:
                return (
                    False,
                    child_err or "人工判定前的子步骤失败",
                    {"decision": "fail", "attempts": attempt, "passed": False},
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

    def _exec_script(self, project: ProjectSpec, script_id: str, ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        scr = next((s for s in project.scripts if s.id == script_id), None)
        if scr is None:
            raise KeyError(f"未找到脚本: {script_id}")
        ns: dict[str, Any] = {}
        exec(compile(scr.content.removeprefix("\ufeff"), scr.path, "exec"), ns)
        fn = ns.get(scr.entry)
        if not callable(fn):
            raise RuntimeError(f"脚本 {scr.path} 缺少可调用入口 {scr.entry}()")
        res = fn(ctx, deepcopy(ctx.vars), params)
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
            stopped_at_gate = ctx.is_stopped()
            if stopped_at_gate and self.state == RunnerState.RUNNING:
                self.state = RunnerState.CANCELLING

            if not self._should_run(node, ctx):
                ctx.trace.append(
                    ExecutionTraceItem(
                        ordinal=len(ctx.trace) + 1,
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
            t0 = time.perf_counter()
            vars_before = deepcopy(ctx.vars)
            params = self._resolve_params(node.params, ctx)
            trace_params = deepcopy(params)
            outputs: dict[str, Any] = {}
            err_msg = ""
            raw_ok = True
            gate_status = ""
            stopped_before_dispatch = ctx.is_stopped()
            cleanup_mode = stopped_at_gate and node.execution == "always"
            cancelled_before_dispatch = stopped_before_dispatch and not cleanup_mode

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
                        for item in seq:
                            if ctx.is_stopped():
                                break
                            ctx.vars[var_name] = item
                            child_fail, child_err = self._exec_node_list(node.children, project, ctx, subflow_stack)
                            if child_fail:
                                raw_ok = False
                                if not err_msg:
                                    err_msg = child_err
                elif not cancelled_before_dispatch and node.module_id == "flow.branch":
                    cond_str = str(params.get("condition") or "True")
                    env = {**ctx.vars, "prev_ok": ctx.prev_ok}
                    matched = eval_condition_expr(cond_str, env)
                    outputs["branch_taken"] = "then" if matched else "else"
                    target_slot = "flow.branch.then" if matched else "flow.branch.else"
                    slot_node = next((c for c in node.children if c.module_id == target_slot), None)
                    if slot_node is not None:
                        child_fail, child_err = self._exec_node_list(slot_node.children, project, ctx, subflow_stack)
                        if child_fail:
                            raw_ok = False
                            err_msg = child_err
                    elif matched:
                        non_slots = [c for c in node.children if c.module_id not in ("flow.branch.then", "flow.branch.else")]
                        child_fail, child_err = self._exec_node_list(non_slots, project, ctx, subflow_stack)
                        if child_fail:
                            raw_ok = False
                            err_msg = child_err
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
            except Exception as exc:
                raw_ok = False
                err_msg = str(exc)
            finally:
                ctx.active_attempt_id = ""

            cancelled_during_node = not stopped_at_gate and ctx.is_stopped()
            if cancelled_during_node and node.module_id != "flow.manual_gate":
                outputs = {}
                if node.module_id == "script.python" or node.module_id in self.handlers:
                    ctx.vars.clear()
                    ctx.vars.update(vars_before)

            trace_outputs = deepcopy(outputs)
            for k, v in outputs.items():
                ctx.vars[k] = deepcopy(v)

            if node.result == "force_pass":
                effective_ok = True
            elif node.result == "invert":
                effective_ok = not raw_ok
            else:
                effective_ok = raw_ok

            ctx.prev_ok = effective_ok
            if not effective_ok:
                unabsorbed_failure = True
                if not first_err:
                    first_err = err_msg

            status = gate_status or (
                "CANCELLED" if cancelled_during_node else ("COMPLETED" if raw_ok else "FAILED")
            )
            ctx.trace.append(
                ExecutionTraceItem(
                    ordinal=len(ctx.trace) + 1,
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

        if ctx is not None and ctx.is_finalized:
            self.state = RunnerState.FAILED
            return RunReport(
                run_id=ctx.run_id,
                flow_id=flow.id,
                state=RunnerState.FAILED,
                trace=[],
                vars=deepcopy(ctx.vars),
                error="运行上下文已经终结，不能复用",
            )

        if ctx is None:
            init_vars = {p.name: p.default for p in project.parameters}
            ctx = RunContext(initial_vars=init_vars)

        self.state = RunnerState.RUNNING
        unabsorbed_failure, first_err = self._exec_node_list(flow.nodes, project, ctx, set())
        ctx.finalize()

        if ctx.is_stopped():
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
            vars=deepcopy(ctx.vars),
            error=first_err,
        )
