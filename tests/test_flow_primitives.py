"""Structured flow primitives: ``flow.gateway`` / ``flow.exit_loop`` / ``flow.parallel``.

Covers the WS-1000 ``ProcessGateway`` + ``ExitLoop`` + ``ProcessThreadPool`` +
``ProcessVarFuncCfgWidget`` re-framing in pure Python (zero Qt):

* multi-way gateway: first matching ``flow.branch`` child wins, ``default`` fallback last;
* ``flow.exit_loop``: conditional/unconditional early exit of the **nearest** loop only,
  normal ``COMPLETED`` state, safe no-op outside a loop;
* ``flow.parallel``: real thread-pool concurrency, thread-safe ``ctx.vars``/``ctx.trace``
  writes, deterministic failure propagation;
* system built-in variables ``$start_time`` / ``$elapsed_s`` / ``$step_name`` / ``$step_ok``.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import time

import pytest

from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import FlowNodeSpec, ProjectSpec, new_default_project
from ir_test_runner.context import RunContext
from ir_test_runner.engine import (
    PARALLEL_MAX_WORKERS_CAP,
    SYSTEM_VAR_ELAPSED_S,
    SYSTEM_VAR_NAMES,
    SYSTEM_VAR_START_TIME,
    SYSTEM_VAR_STEP_NAME,
    SYSTEM_VAR_STEP_OK,
    RunnerEngine,
    RunnerState,
)

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

#: Sources that must stay 100% Qt-free (AST-checked below).
ZERO_QT_SOURCES = (
    SRC / "ir_test_designer" / "core" / "modules.py",
    SRC / "ir_test_runner" / "context.py",
    SRC / "ir_test_runner" / "engine.py",
)

FORBIDDEN_MODULE_ROOTS = {"PySide6", "silx", "shiboken6"}
FORBIDDEN_MODULE_PREFIXES = ("ir_test_designer.gui",)

START_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


# --------------------------------------------------------------------- helpers


def _imported_modules(path: Path) -> set[str]:
    """Every absolute module name imported by ``path`` (AST, no execution)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module and not node.level:
                modules.add(node.module)
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _string_constants(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _project(nodes: list[FlowNodeSpec], script_body: str | None = None) -> ProjectSpec:
    """Minimal single-flow project with the default script swapped for a probe."""
    project = new_default_project("流程原语测试工程")
    project.flows[0].nodes = nodes
    if script_body is not None:
        project.scripts[0].content = script_body
    return project


def _counter_script(name: str = "hits") -> str:
    """Script node body: bump ``name`` in ``ctx.vars`` and return it as an output."""
    return (
        "def run(ctx, inputs, params):\n"
        f"    value = int(ctx.get_var({name!r}, 0)) + 1\n"
        f"    ctx.set_var({name!r}, value)\n"
        f"    return {{{name!r}: value}}\n"
    )


def _script_node(node_id: str, name: str, *, module: str = "script.python") -> FlowNodeSpec:
    return FlowNodeSpec(id=node_id, module_id=module, name=name, params={"script_id": "scr_custom"})


def _branch(node_id: str, name: str, condition: object, children: list[FlowNodeSpec], **extra: object) -> FlowNodeSpec:
    params: dict[str, object] = {"condition": condition}
    params.update(extra)
    return FlowNodeSpec(id=node_id, module_id="flow.branch", name=name, params=params, children=children)


def _statuses(report) -> dict[str, str]:
    return {item.node_id: item.status for item in report.trace}


def _trace_ids(report) -> list[str]:
    return [item.node_id for item in report.trace]


# ------------------------------------------------------------- zero-Qt (AST)


@pytest.mark.parametrize("path", ZERO_QT_SOURCES, ids=lambda p: p.name)
def test_flow_primitive_sources_are_zero_qt(path: Path) -> None:
    """AST-level guard: no Qt import anywhere in the 3 owned sources (incl. lazy ones)."""
    assert path.is_file(), path
    modules = _imported_modules(path)
    for module in modules:
        root = module.split(".")[0]
        assert root not in FORBIDDEN_MODULE_ROOTS, f"{path.name} 引入了 Qt 模块: {module}"
        assert not module.startswith(FORBIDDEN_MODULE_PREFIXES), f"{path.name} 引入了界面层: {module}"

    # 字符串里也不得夹带 Qt 模块名（防止 importlib 动态导入绕过 AST 检查）。
    for literal in _string_constants(path):
        assert not literal.startswith(tuple(FORBIDDEN_MODULE_ROOTS)), f"{path.name} 内出现 Qt 字符串: {literal!r}"
        assert not literal.startswith(FORBIDDEN_MODULE_PREFIXES), f"{path.name} 内出现界面层字符串: {literal!r}"


def test_control_flow_modules_are_registered_as_containers() -> None:
    """Registry contract for the three new primitives (Designer + validation share it)."""
    registry = create_default_registry()

    gateway = registry.get("flow.gateway")
    assert gateway.name == "多路条件网关"
    assert gateway.category == "控制流"
    assert gateway.is_container is True
    assert gateway.allow_manual is False

    exit_loop = registry.get("flow.exit_loop")
    assert exit_loop.name == "跳出循环"
    assert exit_loop.category == "控制流"
    assert exit_loop.is_container is False
    assert {param.name for param in exit_loop.params} == {"condition"}
    assert {port.name for port in exit_loop.outputs} == {"exited"}

    parallel = registry.get("flow.parallel")
    assert parallel.name == "并发分支"
    assert parallel.category == "控制流"
    assert parallel.is_container is True
    params = {param.name: param for param in parallel.params}
    assert params["max_workers"].type == "int"
    assert params["max_workers"].default == 8
    assert {port.name for port in parallel.outputs} == {"branches", "completed", "failed"}

    # ``flow.subflow`` is referenced by the engine/validation, so it must stay registered.
    assert registry.has("flow.subflow") is True


# ------------------------------------------------------------------- gateway


def test_gateway_runs_only_the_first_matching_branch() -> None:
    """3-way gateway with ``depth > 100 / > 50 / > 10`` picks the 2nd branch only."""
    gateway = FlowNodeSpec(
        id="n_gw",
        module_id="flow.gateway",
        name="多路网关",
        children=[
            _branch("n_gw_b1", "分支1", "depth > 100", [_script_node("n_b1", "B1")]),
            _branch("n_gw_b2", "分支2", "depth > 50", [_script_node("n_b2", "B2")]),
            _branch("n_gw_b3", "分支3", "depth > 10", [_script_node("n_b3", "B3")]),
        ],
    )
    ctx = RunContext({"depth": 55})
    report = RunnerEngine().run(_project([gateway], _counter_script("picked")), ctx=ctx)

    assert report.state == RunnerState.COMPLETED
    # 只有网关与命中分支的子节点进入轨迹（未命中的分支完全不执行）；
    # 容器节点的轨迹在所有子节点之后（与 flow.loop / flow.branch 一致）。
    assert _trace_ids(report) == ["n_b2", "n_gw"]
    assert _statuses(report) == {"n_gw": "COMPLETED", "n_b2": "COMPLETED"}
    assert report.vars["picked"] == 1
    gateway_trace = report.trace[-1]
    assert gateway_trace.outputs["branch_index"] == 1
    assert gateway_trace.outputs["branch_id"] == "n_gw_b2"
    assert gateway_trace.outputs["branches"] == 3


@pytest.mark.parametrize(
    "fallback_condition",
    [
        "True",  # explicit ``default=True`` marker (also valid for static validation)
        {"logic": "and", "items": []},  # structured condition with no items == empty
        "",
    ],
    ids=["default-flag", "empty-structured", "empty-string"],
)
def test_gateway_default_branch_fires_only_when_nothing_matches(fallback_condition: object) -> None:
    """No conditional branch matches → the default/empty branch is the fallback."""
    gateway = FlowNodeSpec(
        id="n_gw",
        module_id="flow.gateway",
        name="多路网关",
        children=[
            _branch("n_gw_b1", "分支1", "depth > 1000", [_script_node("n_b1", "B1")]),
            _branch("n_gw_b2", "分支2", "depth > 2000", [_script_node("n_b2", "B2")]),
            _branch("n_gw_default", "兜底分支", fallback_condition, [_script_node("n_def", "DEFAULT")], default=True),
        ],
    )
    project = _project([gateway], _counter_script("picked"))
    ctx = RunContext({"depth": 5})
    if fallback_condition == "":
        # 静态校验（不受本 wave 管辖）要求 flow.branch 带非空条件，空条件语义只走引擎契约。
        engine = RunnerEngine()
        failed, err = engine._exec_node_list(  # noqa: SLF001 - 直接验证引擎的兜底语义
            project.flows[0].nodes, project, ctx, set()
        )
        assert failed is False and err == ""
        assert _trace_ids_from_ctx(ctx) == ["n_def", "n_gw"]
        assert ctx.get_var("picked") == 1
        return

    report = RunnerEngine().run(project, ctx=ctx)
    assert report.state == RunnerState.COMPLETED
    assert _trace_ids(report) == ["n_def", "n_gw"]
    assert report.vars["picked"] == 1
    assert report.trace[-1].outputs["branch_index"] == 2
    assert report.trace[-1].outputs["branch_id"] == "n_gw_default"


def _trace_ids_from_ctx(ctx: RunContext) -> list[str]:
    return [item.node_id for item in ctx.trace]


def test_gateway_without_any_matching_branch_is_a_clean_no_op() -> None:
    gateway = FlowNodeSpec(
        id="n_gw",
        module_id="flow.gateway",
        name="空网关",
        children=[_branch("n_gw_b1", "分支1", "depth > 1000", [_script_node("n_b1", "B1")])],
    )
    report = RunnerEngine().run(_project([gateway]), ctx=RunContext({"depth": 1}))

    assert report.state == RunnerState.COMPLETED
    assert _trace_ids(report) == ["n_gw"]
    assert report.trace[0].outputs["branch_index"] == -1
    assert report.trace[0].outputs["branch_id"] == ""


# ----------------------------------------------------------------- exit_loop


def test_exit_loop_breaks_conditionally_at_the_third_iteration() -> None:
    """10-iteration loop + ``condition`` ``i >= 2`` stops after 3 body runs, COMPLETED."""
    loop = FlowNodeSpec(
        id="n_loop",
        module_id="flow.loop",
        name="循环10次",
        params={"mode": "count", "count": 10, "var_name": "i"},
        children=[
            _script_node("n_body", "循环体"),
            FlowNodeSpec(
                id="n_exit",
                module_id="flow.exit_loop",
                name="第3次跳出",
                params={"condition": "i >= 2"},
            ),
        ],
    )
    report = RunnerEngine().run(_project([loop], _counter_script("hits")))

    assert report.state == RunnerState.COMPLETED
    assert report.vars["hits"] == 3
    assert report.vars["i"] == 2
    assert _statuses(report)["n_exit"] == "COMPLETED"
    assert report.trace[-1].node_id == "n_loop"
    loop_trace = report.trace[-1]
    assert loop_trace.outputs["exited_early"] is True
    assert loop_trace.outputs["exit_node"] == "n_exit"
    # 轨迹里只有一个循环节点（不是 boot 失败的重入）
    assert _trace_ids(report).count("n_loop") == 1
    assert _trace_ids(report).count("n_exit") == 3


def test_exit_loop_condition_false_keeps_looping() -> None:
    loop = FlowNodeSpec(
        id="n_loop",
        module_id="flow.loop",
        name="循环3次",
        params={"count": 3, "var_name": "i"},
        children=[
            _script_node("n_body", "循环体"),
            FlowNodeSpec(id="n_exit", module_id="flow.exit_loop", name="不跳出", params={"condition": "i >= 99"}),
        ],
    )
    report = RunnerEngine().run(_project([loop], _counter_script("hits")))

    assert report.state == RunnerState.COMPLETED
    assert report.vars["hits"] == 3
    assert report.vars["i"] == 2
    assert all(item.outputs.get("exited") is False for item in report.trace if item.node_id == "n_exit")


def test_exit_loop_only_leaves_the_innermost_loop() -> None:
    """A nested ``exit_loop`` must end the inner loop only (outer keeps all 3 rounds)."""
    inner = FlowNodeSpec(
        id="n_inner",
        module_id="flow.loop",
        name="内层循环",
        params={"count": 5, "var_name": "j"},
        children=[
            _script_node("n_inner_body", "内层体"),
            FlowNodeSpec(id="n_inner_exit", module_id="flow.exit_loop", name="跳出内层"),
        ],
    )
    outer = FlowNodeSpec(
        id="n_outer",
        module_id="flow.loop",
        name="外层循环",
        params={"count": 3, "var_name": "i"},
        children=[inner, _script_node("n_outer_body", "外层体")],
    )
    script = (
        "def run(ctx, inputs, params):\n"
        "    body = params.get('tag') or 'hits'\n"
        "    value = int(ctx.get_var(body, 0)) + 1\n"
        "    ctx.set_var(body, value)\n"
        "    return {body: value}\n"
    )
    inner.children[0] = FlowNodeSpec(
        id="n_inner_body", module_id="script.python", name="内层体",
        params={"script_id": "scr_custom", "tag": "inner_hits"},
    )
    outer.children[1] = FlowNodeSpec(
        id="n_outer_body", module_id="script.python", name="外层体",
        params={"script_id": "scr_custom", "tag": "outer_hits"},
    )

    report = RunnerEngine().run(_project([outer], script))

    assert report.state == RunnerState.COMPLETED
    # 内层每次外层循环只跑 1 次（第 1 轮就被 exit_loop 结束）
    assert report.vars["inner_hits"] == 3
    assert report.vars["outer_hits"] == 3
    assert report.vars["j"] == 0
    assert report.vars["i"] == 2


def test_exit_loop_outside_a_loop_is_a_safe_no_op() -> None:
    nodes = [
        FlowNodeSpec(id="n_wait", module_id="flow.countdown", name="等待", params={"duration_ms": 1}),
        FlowNodeSpec(id="n_exit", module_id="flow.exit_loop", name="孤立跳出"),
        FlowNodeSpec(id="n_wait2", module_id="flow.countdown", name="等待2", params={"duration_ms": 1}),
    ]
    report = RunnerEngine().run(_project(nodes))

    assert report.state == RunnerState.COMPLETED
    assert report.error == ""
    assert _trace_ids(report) == ["n_wait", "n_exit", "n_wait2"]
    assert _statuses(report)["n_exit"] == "COMPLETED"
    assert report.trace[1].outputs == {"exited": False}
    assert report.vars["exited"] is False


# ------------------------------------------------------------------ parallel


def _slow_handler(seen: list[tuple[str, str, float]] | None = None):
    """``flow.countdown`` replacement that really sleeps and writes one var."""

    def handler(ctx: RunContext, params: dict) -> dict:
        var = str(params.get("var") or "")
        value = params.get("value")
        if seen is not None:
            seen.append((var, str(value), time.perf_counter()))
        time.sleep(max(0.0, float(params.get("duration_ms", 80)) / 1000.0))
        ctx.set_var(var, value)
        return {var: value}

    return handler


def test_parallel_runs_branches_concurrently_and_writes_vars_cleanly() -> None:
    """Two 80 ms branches finish in < 140 ms (real threads) and keep both vars."""
    parallel = FlowNodeSpec(
        id="n_par",
        module_id="flow.parallel",
        name="并发采集",
        params={"max_workers": 2},
        children=[
            _branch(
                "n_par_b1",
                "分支A",
                "True",
                [
                    FlowNodeSpec(
                        id="n_slow_a", module_id="flow.countdown", name="慢A",
                        params={"duration_ms": 80, "var": "parallel_a", "value": "A"},
                    )
                ],
            ),
            _branch(
                "n_par_b2",
                "分支B",
                "True",
                [
                    FlowNodeSpec(
                        id="n_slow_b", module_id="flow.countdown", name="慢B",
                        params={"duration_ms": 80, "var": "parallel_b", "value": "B"},
                    )
                ],
            ),
        ],
    )
    ctx = RunContext()
    started = time.perf_counter()
    report = RunnerEngine(handlers={"flow.countdown": _slow_handler()}).run(
        _project([parallel]), ctx=ctx
    )
    elapsed = time.perf_counter() - started

    assert report.state == RunnerState.COMPLETED
    assert elapsed < 0.14, f"并发分支未真正并行: {elapsed:.3f}s"
    assert report.vars["parallel_a"] == "A"
    assert report.vars["parallel_b"] == "B"
    assert ctx.get_var("parallel_a") == "A" and ctx.get_var("parallel_b") == "B"
    par_trace = next(item for item in report.trace if item.node_id == "n_par")
    assert par_trace.outputs == {"branches": 2, "completed": 2, "failed": 0}
    assert {"n_slow_a", "n_slow_b"} <= set(_trace_ids(report))
    # 线程安全：轨迹序号唯一且连续，日志行数完整
    ordinals = [item.ordinal for item in report.trace]
    assert ordinals == list(range(1, len(ordinals) + 1))
    assert len(report.trace) == 5


def test_parallel_error_marks_the_flow_failed_deterministically() -> None:
    def boom(_ctx: RunContext, params: dict) -> dict:
        time.sleep(max(0.0, float(params.get("duration_ms", 20)) / 1000.0))
        raise RuntimeError("并发分支故障")

    parallel = FlowNodeSpec(
        id="n_par",
        module_id="flow.parallel",
        name="并发故障",
        children=[
            FlowNodeSpec(
                id="n_ok", module_id="flow.countdown", name="正常分支",
                params={"duration_ms": 20, "var": "ok_branch", "value": 1},
            ),
            FlowNodeSpec(id="n_bad", module_id="detector.init", name="失败分支", params={"duration_ms": 20}),
        ],
    )
    report = RunnerEngine(
        handlers={"flow.countdown": _slow_handler(), "detector.init": boom}
    ).run(_project([parallel]))

    assert report.state == RunnerState.FAILED
    assert "并发分支故障" in report.error
    par_trace = next(item for item in report.trace if item.node_id == "n_par")
    assert par_trace.status == "FAILED"
    assert par_trace.outputs == {"branches": 2, "completed": 1, "failed": 1}
    # 正常分支没有被异常打断（仍然完成了自己的写入）
    assert report.vars["ok_branch"] == 1


def test_parallel_caps_max_workers_and_handles_empty_children() -> None:
    """``max_workers`` is clamped to ``min(8, len(children))``; no children = clean no-op."""
    import threading

    used_threads: set[str] = set()
    guard = threading.Lock()

    def record_worker(_ctx: RunContext, _params: dict) -> dict:
        with guard:
            used_threads.add(threading.current_thread().name)
        time.sleep(0.02)
        return {"worker": True}

    def _parallel(node_id: str, count: int) -> FlowNodeSpec:
        return FlowNodeSpec(
            id=node_id,
            module_id="flow.parallel",
            name=f"并发{count}",
            params={"max_workers": 99},  # 远超硬上限 8
            children=[
                FlowNodeSpec(id=f"{node_id}_c{i}", module_id="flow.countdown", name=f"分支{i}", params={"duration_ms": 20})
                for i in range(count)
            ],
        )

    # 3 个分支：请求 99 个线程被压到 3（=分支数），且确实用了线程池。
    three = RunnerEngine(handlers={"flow.countdown": record_worker}).run(_project([_parallel("n_par3", 3)]))
    assert three.state == RunnerState.COMPLETED
    three_trace = next(item for item in three.trace if item.node_id == "n_par3")
    assert three_trace.outputs == {"branches": 3, "completed": 3, "failed": 0}
    assert len(used_threads) == 3
    assert all(name.startswith("ws-parallel") for name in used_threads)

    # 12 个分支：仍被硬上限 8 限制。
    used_threads.clear()
    twelve = RunnerEngine(handlers={"flow.countdown": record_worker}).run(_project([_parallel("n_par12", 12)]))
    assert twelve.state == RunnerState.COMPLETED
    twelve_trace = next(item for item in twelve.trace if item.node_id == "n_par12")
    assert twelve_trace.outputs == {"branches": 12, "completed": 12, "failed": 0}
    assert 0 < len(used_threads) <= PARALLEL_MAX_WORKERS_CAP

    empty = FlowNodeSpec(id="n_par_empty", module_id="flow.parallel", name="空并发", children=[])
    empty_report = RunnerEngine().run(_project([empty]))
    assert empty_report.state == RunnerState.COMPLETED
    assert empty_report.trace[0].outputs == {"branches": 0, "completed": 0, "failed": 0}


# -------------------------------------------------------- system built-in vars


def test_system_variables_are_maintained_during_the_run() -> None:
    """````$start_time`` / ``$elapsed_s`` / ``$step_name`` / ``$step_ok`` stay accurate."""
    seen: list[tuple[object, object, object]] = []

    def probe(ctx: RunContext, _params: dict) -> dict:
        seen.append((ctx.get_var(SYSTEM_VAR_STEP_NAME), ctx.get_var(SYSTEM_VAR_STEP_OK), ctx.get_var(SYSTEM_VAR_ELAPSED_S)))
        return {"probe_ok": True}

    def fail(_ctx: RunContext, _params: dict) -> dict:
        raise RuntimeError("故意失败")

    nodes = [
        FlowNodeSpec(id="n_fail", module_id="detector.init", name="失败步骤"),
        FlowNodeSpec(id="n_probe", module_id="flow.countdown", name="探针步骤", execution="always"),
    ]
    ctx = RunContext()
    report = RunnerEngine(handlers={"detector.init": fail, "flow.countdown": probe}).run(
        _project(nodes), ctx=ctx
    )

    assert report.state == RunnerState.FAILED
    assert report.error == "故意失败"

    # 步骤开始前：$step_name 指向当前步骤，$step_ok 仍是上一步的结果（False）
    assert len(seen) == 1
    step_name, step_ok, elapsed_at_probe = seen[0]
    assert step_name == "探针步骤"
    assert step_ok is False
    assert isinstance(elapsed_at_probe, float) and elapsed_at_probe >= 0.0

    start_time = ctx.get_var(SYSTEM_VAR_START_TIME)
    assert isinstance(start_time, str) and START_TIME_RE.match(start_time), start_time
    elapsed = ctx.get_var(SYSTEM_VAR_ELAPSED_S)
    assert isinstance(elapsed, float) and elapsed >= 0.0
    # 最后一步（探针）成功 → $step_ok 回到 True
    assert ctx.get_var(SYSTEM_VAR_STEP_OK) is True
    assert ctx.get_var(SYSTEM_VAR_STEP_NAME) == "探针步骤"

    # 报告把系统变量单独暴露，同时 ``vars`` 保持用户数据（向后兼容）
    assert set(report.system_vars) == set(SYSTEM_VAR_NAMES)
    assert report.system_vars[SYSTEM_VAR_STEP_OK] is True
    assert START_TIME_RE.match(report.system_vars[SYSTEM_VAR_START_TIME])
    assert report.system_vars[SYSTEM_VAR_ELAPSED_S] >= 0.0
    assert not any(name.startswith("$") for name in report.vars)
    assert report.vars["probe_ok"] is True
    assert ctx.get_var("probe_ok") is True


def test_system_step_ok_is_false_after_the_last_step_fails() -> None:
    def fail(_ctx: RunContext, _params: dict) -> dict:
        raise RuntimeError("末步失败")

    ctx = RunContext()
    report = RunnerEngine(handlers={"detector.init": fail}).run(
        _project([FlowNodeSpec(id="n_fail", module_id="detector.init", name="末步")]), ctx=ctx
    )

    assert report.state == RunnerState.FAILED
    assert ctx.get_var(SYSTEM_VAR_STEP_OK) is False
    assert ctx.get_var(SYSTEM_VAR_STEP_NAME) == "末步"
    assert report.system_vars[SYSTEM_VAR_STEP_OK] is False


def test_context_helpers_are_thread_safe_and_keep_vars_a_plain_dict() -> None:
    """Concurrent writers must not lose updates (RLock-guarded helpers)."""
    import threading

    ctx = RunContext({"seed": 1})
    assert isinstance(ctx.vars, dict)
    ctx.set_var("a", 1)
    assert ctx.get_var("a") == 1
    assert ctx.get_var("missing", "fallback") == "fallback"
    ctx.update_vars({"b": 2, "c": 3})
    assert ctx.user_vars() == {"seed": 1, "a": 1, "b": 2, "c": 3}
    ctx.replace_vars({"only": True})
    assert ctx.vars == {"only": True}
    ctx.update_vars({"$start_time": "2026-01-01 00:00:00"})
    assert ctx.system_vars() == {"$start_time": "2026-01-01 00:00:00"}
    assert ctx.user_vars() == {"only": True}
    assert ctx.is_system_var("$elapsed_s") is True
    assert ctx.is_system_var("elapsed_s") is False

    def worker(index: int) -> None:
        for step in range(50):
            ctx.set_var(f"k{index}_{step}", step)
            ctx.log(f"w{index}-{step}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert len([k for k in ctx.vars if k.startswith("k")]) == 8 * 50
    assert len(ctx.logs) == 8 * 50
    ctx.log("tail")
    assert ctx.logs[-1] == "tail" and len(ctx.logs) == 8 * 50 + 1
