"""Headless unit tests for core/conditions.py and ir_test_runner (zero Qt)."""
from __future__ import annotations

from pathlib import Path

import pytest

from ir_test_designer.core.conditions import (
    ConditionGroup,
    ConditionItem,
    eval_condition_expr,
    eval_condition_group,
    validate_condition_expr,
)
from ir_test_designer.core.project import FlowNodeSpec, FlowSpec, ScriptSpec, new_default_project, save_project
from ir_test_runner.__main__ import main as runner_main
from ir_test_runner.context import RunContext
from ir_test_runner.engine import RunnerEngine, RunnerState
from ir_test_runner.snapshot import load_snapshot


def test_conditions_ast_whitelist_and_group_eval() -> None:
    grp = ConditionGroup(
        logic="and",
        items=[
            ConditionItem("${mean_dn}", ">", 3000),
            ConditionItem("${mode}", "in", ["A", "B"]),
        ],
    )
    assert eval_condition_group(grp, {"mean_dn": 3250, "mode": "A"}) is True
    assert eval_condition_group(grp, {"mean_dn": 2500, "mode": "A"}) is False

    assert eval_condition_expr("prev_ok == True and mean_dn > 100", {"prev_ok": True, "mean_dn": 200}) is True
    assert validate_condition_expr("__import__('os').system('echo 1')") is not None
    with pytest.raises(ValueError):
        eval_condition_expr("__import__('os').system('echo 1')", {})


def test_runner_no_qt_import() -> None:
    import ir_test_designer.core.conditions as c
    import ir_test_runner.context as ctx
    import ir_test_runner.engine as eng
    import ir_test_runner.snapshot as snap

    for mod in (c, ctx, eng, snap):
        text = Path(mod.__file__).read_text(encoding="utf-8")
        assert "PySide6" not in text
        assert "silx" not in text


def test_runner_loop_branch_subflow_script_and_headless_cli(tmp_path: Path) -> None:
    proj = new_default_project("Runner 测试工程")
    proj.subflows.append(
        FlowSpec(
            id="sf_acq",
            name="子流程采算",
            nodes=[
                FlowNodeSpec(id="n_sf1", module_id="capture.acquire", name="采集", params={"frames": 20, "discard": 2}),
                FlowNodeSpec(id="n_sf2", module_id="analysis.noise3d", name="评价"),
            ],
        )
    )
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="n_loop",
            module_id="flow.loop",
            name="循环2次",
            params={"mode": "count", "count": 2, "var_name": "idx"},
            children=[FlowNodeSpec(id="n_call_sf", module_id="flow.subflow", name="调子流程", params={"subflow_id": "sf_acq"})],
        ),
        FlowNodeSpec(
            id="n_br",
            module_id="flow.branch",
            name="判据分支",
            params={"condition": "mean_dn > 3000"},
            children=[
                FlowNodeSpec(
                    id="n_then",
                    module_id="flow.branch.then",
                    name="THEN",
                    children=[FlowNodeSpec(id="n_scr", module_id="script.python", name="脚本", params={"script_id": "scr_custom"})],
                ),
                FlowNodeSpec(id="n_else", module_id="flow.branch.else", name="ELSE", children=[]),
            ],
        ),
    ]
    save_project(proj, tmp_path)
    snap = load_snapshot(tmp_path)
    assert snap.verify_digests() is True

    report = RunnerEngine().run(snap)
    assert report.state == RunnerState.COMPLETED
    assert report.vars["mean_dn"] == 3250.5
    assert report.vars["ok"] is True
    assert runner_main(["--headless", str(tmp_path)]) == 0


def test_runner_late_callback_and_cancel_cleanup() -> None:
    proj = new_default_project("取消与迟到回调")
    proj.flows[0].nodes.append(
        FlowNodeSpec(id="n_cleanup", module_id="power.set_output", name="保电检查", execution="always", params={"enabled": True})
    )
    ctx = RunContext()
    ctx.request_cancel()
    assert ctx.accept_callback("wrong_run", "att_1") is False

    report = RunnerEngine().run(proj, ctx=ctx)
    assert report.state == RunnerState.CANCELLED
    # Normal nodes skipped, but execution="always" cleanup node still ran
    statuses = {t.node_id: t.status for t in report.trace}
    assert statuses["n_init"] == "SKIPPED"
    assert statuses["n_cleanup"] == "COMPLETED"


def test_cancel_runs_always_cleanup_nested_under_skipped_container() -> None:
    proj = new_default_project("嵌套取消收尾")
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="n_loop",
            module_id="flow.loop",
            name="循环容器",
            children=[
                FlowNodeSpec(
                    id="n_nested_cleanup",
                    module_id="power.set_output",
                    name="嵌套收尾",
                    execution="always",
                    params={"enabled": True},
                )
            ],
        )
    ]
    ctx = RunContext()
    ctx.request_cancel()

    report = RunnerEngine().run(proj, ctx=ctx)

    assert report.state == RunnerState.CANCELLED
    assert [(item.node_id, item.status) for item in report.trace] == [
        ("n_loop", "SKIPPED"),
        ("n_nested_cleanup", "COMPLETED"),
    ]


def test_cancelled_node_discards_outputs_returned_after_cancel() -> None:
    proj = new_default_project("取消后的迟到输出")
    proj.flows[0].nodes = [FlowNodeSpec(id="n_capture", module_id="capture.acquire", name="采集")]

    def cancel_then_return(ctx: RunContext, _params: dict) -> dict:
        ctx.request_cancel()
        return {"late_value": 42}

    report = RunnerEngine(handlers={"capture.acquire": cancel_then_return}).run(proj)

    assert report.state == RunnerState.CANCELLED
    assert "late_value" not in report.vars
    assert [(item.node_id, item.status, item.outputs) for item in report.trace] == [
        ("n_capture", "CANCELLED", {}),
    ]


def test_cancel_cleanup_preserves_nested_source_order() -> None:
    proj = new_default_project("取消收尾顺序")
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="outer",
            module_id="flow.loop",
            name="外层容器",
            children=[
                FlowNodeSpec(id="first", module_id="power.set_output", name="first", execution="always", params={"marker": "first"}),
                FlowNodeSpec(
                    id="inner",
                    module_id="flow.loop",
                    name="内层容器",
                    children=[
                        FlowNodeSpec(id="second", module_id="power.set_output", name="second", execution="always", params={"marker": "second"})
                    ],
                ),
                FlowNodeSpec(id="third", module_id="power.set_output", name="third", execution="always", params={"marker": "third"}),
            ],
        )
    ]
    seen: list[str] = []

    def record(_ctx: RunContext, params: dict) -> dict:
        seen.append(str(params["marker"]))
        return {}

    ctx = RunContext()
    ctx.request_cancel()
    RunnerEngine(handlers={"power.set_output": record}).run(proj, ctx=ctx)

    assert seen == ["first", "second", "third"]


def test_nested_cancel_cleanup_failure_is_reported() -> None:
    proj = new_default_project("取消收尾失败")
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="outer",
            module_id="flow.loop",
            name="容器",
            children=[
                FlowNodeSpec(id="cleanup", module_id="power.set_output", name="收尾", execution="always")
            ],
        )
    ]

    def fail_cleanup(_ctx: RunContext, _params: dict) -> dict:
        raise RuntimeError("cleanup failed")

    ctx = RunContext()
    ctx.request_cancel()
    report = RunnerEngine(handlers={"power.set_output": fail_cleanup}).run(proj, ctx=ctx)

    assert report.state == RunnerState.CANCELLED
    assert report.error == "cleanup failed"
    assert [(item.node_id, item.status) for item in report.trace] == [
        ("outer", "SKIPPED"),
        ("cleanup", "FAILED"),
    ]


def test_always_node_that_triggers_cancel_cannot_publish_outputs() -> None:
    proj = new_default_project("always 节点中途取消")
    proj.flows[0].nodes = [
        FlowNodeSpec(id="cleanup", module_id="power.set_output", name="收尾", execution="always")
    ]

    def cancel_then_return(ctx: RunContext, _params: dict) -> dict:
        ctx.request_cancel()
        return {"late_value": 7}

    report = RunnerEngine(handlers={"power.set_output": cancel_then_return}).run(proj)

    assert report.state == RunnerState.CANCELLED
    assert "late_value" not in report.vars
    assert [(item.node_id, item.status, item.outputs) for item in report.trace] == [
        ("cleanup", "CANCELLED", {}),
    ]


def test_cancelled_script_cannot_mutate_existing_context_vars() -> None:
    proj = new_default_project("脚本取消回滚")
    proj.scripts[0].content = (
        "def run(ctx, inputs, params):\n"
        "    ctx.vars['stable'] = 'mutated'\n"
        "    ctx.request_cancel()\n"
        "    return {'late_value': 9}\n"
    )
    proj.flows[0].nodes = [
        FlowNodeSpec(id="script", module_id="script.python", name="脚本", params={"script_id": "scr_custom"})
    ]
    ctx = RunContext({"stable": "original"})

    report = RunnerEngine().run(proj, ctx=ctx)

    assert report.state == RunnerState.CANCELLED
    assert report.vars == {"stable": "original"}
    assert report.trace[0].status == "CANCELLED"
    assert report.trace[0].outputs == {}


def test_cancel_cleanup_only_runs_selected_branch() -> None:
    proj = new_default_project("取消分支收尾")
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="branch",
            module_id="flow.branch",
            name="分支",
            params={"condition": "True"},
            children=[
                FlowNodeSpec(
                    id="then_slot",
                    module_id="flow.branch.then",
                    name="THEN",
                    children=[
                        FlowNodeSpec(id="then_cleanup", module_id="power.set_output", name="then", execution="always", params={"marker": "then"})
                    ],
                ),
                FlowNodeSpec(
                    id="else_slot",
                    module_id="flow.branch.else",
                    name="ELSE",
                    children=[
                        FlowNodeSpec(id="else_cleanup", module_id="power.set_output", name="else", execution="always", params={"marker": "else"})
                    ],
                ),
            ],
        )
    ]
    seen: list[str] = []

    def record(_ctx: RunContext, params: dict) -> dict:
        seen.append(str(params["marker"]))
        return {}

    ctx = RunContext()
    ctx.request_cancel()
    RunnerEngine(handlers={"power.set_output": record}).run(proj, ctx=ctx)

    assert seen == ["then"]


def test_always_loop_stops_after_current_iteration_on_cancel() -> None:
    proj = new_default_project("always 循环取消")
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="loop",
            module_id="flow.loop",
            name="循环",
            execution="always",
            params={"count": 2, "var_name": "i"},
            children=[FlowNodeSpec(id="capture", module_id="capture.acquire", name="采集", execution="always")],
        )
    ]
    seen: list[int] = []

    def cancel_first(ctx: RunContext, _params: dict) -> dict:
        seen.append(int(ctx.vars["i"]))
        if ctx.vars["i"] == 0:
            ctx.request_cancel()
        return {}

    report = RunnerEngine(handlers={"capture.acquire": cancel_first}).run(proj)

    assert report.state == RunnerState.CANCELLED
    assert seen == [0]
    assert report.vars["i"] == 0


@pytest.mark.parametrize("execution", ["on_prev_success", "always"])
def test_loop_cancelled_before_body_runs_nested_cleanup(execution: str) -> None:
    proj = new_default_project("循环启动前取消")
    proj.flows[0].nodes = [
        FlowNodeSpec(
            id="loop",
            module_id="flow.loop",
            name="循环",
            execution=execution,
            params={"count": 2},
            children=[
                FlowNodeSpec(id="cleanup", module_id="power.set_output", name="收尾", execution="always")
            ],
        )
    ]
    ctx = RunContext()
    if execution == "always":
        ctx.request_cancel()

    class CancellingResolverEngine(RunnerEngine):
        def _resolve_params(self, params: dict, run_ctx: RunContext) -> dict:
            resolved = super()._resolve_params(params, run_ctx)
            run_ctx.request_cancel()
            return resolved

    report = CancellingResolverEngine().run(proj, ctx=ctx)

    assert report.state == RunnerState.CANCELLED
    assert [(item.node_id, item.status) for item in report.trace] == [
        ("cleanup", "COMPLETED"),
        ("loop", "CANCELLED" if execution == "on_prev_success" else "COMPLETED"),
    ]


@pytest.mark.parametrize("execution", ["on_prev_success", "always"])
def test_cancel_between_selection_and_dispatch_skips_handler(execution: str) -> None:
    proj = new_default_project("调度前取消")
    proj.flows[0].nodes = [
        FlowNodeSpec(id="capture", module_id="capture.acquire", name="采集", execution=execution)
    ]
    called = False

    def handler(_ctx: RunContext, _params: dict) -> dict:
        nonlocal called
        called = True
        return {"late_value": 11}

    class CancellingResolverEngine(RunnerEngine):
        def _resolve_params(self, params: dict, ctx: RunContext) -> dict:
            resolved = super()._resolve_params(params, ctx)
            ctx.request_cancel()
            return resolved

    report = CancellingResolverEngine(handlers={"capture.acquire": handler}).run(proj)

    assert report.state == RunnerState.CANCELLED
    assert called is False
    assert "late_value" not in report.vars
    assert [(item.node_id, item.status) for item in report.trace] == [("capture", "CANCELLED")]


def test_cancel_after_run_gate_does_not_dispatch_normal_handler() -> None:
    proj = new_default_project("运行门后取消")
    proj.flows[0].nodes = [FlowNodeSpec(id="capture", module_id="capture.acquire", name="采集")]
    called = False

    def handler(_ctx: RunContext, _params: dict) -> dict:
        nonlocal called
        called = True
        return {"late_value": 12}

    class CancellingGateEngine(RunnerEngine):
        def _should_run(self, node: FlowNodeSpec, ctx: RunContext) -> bool:
            selected = super()._should_run(node, ctx)
            ctx.request_cancel()
            return selected

    report = CancellingGateEngine(handlers={"capture.acquire": handler}).run(proj)

    assert report.state == RunnerState.CANCELLED
    assert called is False
    assert report.trace[0].status == "CANCELLED"
    assert report.trace[0].outputs == {}


def test_cancelled_script_cannot_retroactively_mutate_committed_trace_outputs() -> None:
    proj = new_default_project("trace 输出隔离")
    proj.scripts[0].content = (
        "def run(ctx, inputs, params):\n"
        "    ctx.vars['sample']['value'] = 'late'\n"
        "    ctx.request_cancel()\n"
        "    return {}\n"
    )
    proj.flows[0].nodes = [
        FlowNodeSpec(id="capture", module_id="capture.acquire", name="采集"),
        FlowNodeSpec(id="script", module_id="script.python", name="脚本", params={"script_id": "scr_custom"}),
    ]

    def capture(_ctx: RunContext, _params: dict) -> dict:
        return {"sample": {"value": "committed"}}

    report = RunnerEngine(handlers={"capture.acquire": capture}).run(proj)

    assert report.state == RunnerState.CANCELLED
    assert report.vars["sample"]["value"] == "committed"
    assert report.trace[0].outputs["sample"]["value"] == "committed"


def test_cancelled_script_cannot_retroactively_mutate_committed_trace_params() -> None:
    proj = new_default_project("trace 参数隔离")
    proj.scripts[0].content = (
        "def run(ctx, inputs, params):\n"
        "    inputs['sample']['value'] = 'late'\n"
        "    ctx.request_cancel()\n"
        "    return {}\n"
    )
    proj.flows[0].nodes = [
        FlowNodeSpec(id="capture", module_id="capture.acquire", name="采集"),
        FlowNodeSpec(
            id="consume",
            module_id="analysis.noise3d",
            name="消费",
            params={"value": "${sample}"},
        ),
        FlowNodeSpec(id="script", module_id="script.python", name="脚本", params={"script_id": "scr_custom"}),
    ]

    def capture(_ctx: RunContext, _params: dict) -> dict:
        return {"sample": {"value": "committed"}}

    report = RunnerEngine(handlers={"capture.acquire": capture}).run(proj)
    consume_trace = next(item for item in report.trace if item.node_id == "consume")

    assert report.state == RunnerState.CANCELLED
    assert report.vars["sample"]["value"] == "committed"
    assert consume_trace.params["value"]["value"] == "committed"


def test_finalized_run_context_cannot_be_reused_for_another_run() -> None:
    proj = new_default_project("上下文不可复用")
    ctx = RunContext()

    first = RunnerEngine().run(proj, ctx=ctx)
    first_trace_len = len(first.trace)
    second = RunnerEngine().run(proj, ctx=ctx)

    assert first.state == RunnerState.COMPLETED
    assert second.state == RunnerState.FAILED
    assert "不能复用" in second.error
    assert second.trace == []
    assert len(ctx.trace) == first_trace_len


def test_runner_rejects_in_memory_project_with_duplicate_script_paths() -> None:
    proj = new_default_project("重复脚本路径运行")
    proj.scripts.append(
        ScriptSpec(id="scr_duplicate", name="重复", path=proj.scripts[0].path, content="def run(*args):\n    return {}\n")
    )

    report = RunnerEngine().run(proj)

    assert report.state == RunnerState.FAILED
    assert "重复的脚本路径" in report.error


def test_snapshot_with_utf8_bom_verifies_frozen_raw_bytes(tmp_path: Path) -> None:
    save_project(new_default_project("BOM 快照"), tmp_path)
    manifest = tmp_path / "project.json"
    manifest.write_bytes(b"\xef\xbb\xbf" + manifest.read_bytes())

    snapshot = load_snapshot(tmp_path)

    assert snapshot.project.name == "BOM 快照"
    assert snapshot.verify_digests() is True


def test_script_with_utf8_bom_executes_from_frozen_snapshot(tmp_path: Path) -> None:
    proj = new_default_project("BOM 脚本")
    proj.flows[0].nodes = [
        FlowNodeSpec(id="script", module_id="script.python", name="脚本", params={"script_id": "scr_custom"})
    ]
    save_project(proj, tmp_path)
    script_path = tmp_path / proj.scripts[0].path
    script_path.write_bytes(b"\xef\xbb\xbf" + script_path.read_bytes())

    snapshot = load_snapshot(tmp_path)
    report = RunnerEngine().run(snapshot)

    assert snapshot.verify_digests() is True
    assert report.state == RunnerState.COMPLETED
    assert report.vars["ok"] is True


def test_runner_adversarial_regressions_and_conditions() -> None:
    # C1: AST evaluator blocks non-primitive objects in env
    class Probe:
        def __contains__(self, _x: object) -> bool:
            return True

    with pytest.raises(ValueError):
        eval_condition_expr("1 in probe", {"probe": Probe()})

    # C2: literal string right operand is not shadowed by env variable
    grp = ConditionGroup(items=[ConditionItem("mode", "==", "auto")])
    assert eval_condition_group(grp, {"mode": "auto", "auto": "manual"}) is True

    # R1 & R2 & R5: nested failure, invert failure, preflight failure state
    def fail_handler(_ctx, _params):
        raise RuntimeError("boom")

    proj_nested = new_default_project("NestedFail")
    proj_nested.flows[0].nodes = [
        FlowNodeSpec(
            id="p_loop",
            module_id="flow.loop",
            name="loop",
            params={"count": 1},
            children=[FlowNodeSpec(id="c1", module_id="analysis.noise3d", name="c1")],
        )
    ]
    eng = RunnerEngine(handlers={"analysis.noise3d": fail_handler})
    rep1 = eng.run(proj_nested)
    assert rep1.state == RunnerState.FAILED
    assert eng.run(proj_nested, flow_id="missing").state == RunnerState.FAILED

    proj_inv = new_default_project("InvertFail")
    proj_inv.flows[0].nodes = [FlowNodeSpec(id="inv", module_id="flow.countdown", name="inv", result="invert", params={"duration_ms": 0})]
    assert RunnerEngine().run(proj_inv).state == RunnerState.FAILED

    # V6: loop list mode assigns actual items
    proj_list = new_default_project("ListLoop")
    seen_items: list[object] = []
    proj_list.flows[0].nodes = [
        FlowNodeSpec(
            id="lp",
            module_id="flow.loop",
            name="lp",
            params={"mode": "list", "items": ["A", "B"], "var_name": "item"},
            children=[FlowNodeSpec(id="cap", module_id="capture.acquire", name="cap", params={"frames": 1})],
        )
    ]

    def cap_handler(ctx, _params):
        seen_items.append(ctx.vars.get("item"))
        return {}

    assert RunnerEngine(handlers={"capture.acquire": cap_handler}).run(proj_list).state == RunnerState.COMPLETED
    assert seen_items == ["A", "B"]
