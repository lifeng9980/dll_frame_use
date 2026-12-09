"""Manual-judgment gate: controller, module spec, and zero-Qt engine paths.

The operator side is driven from a helper thread that answers each gate activation, so
no test needs a UI, hardware, or a real 10 s countdown.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

import ir_test_designer.core.modules as modules
import ir_test_runner.context as context_module
import ir_test_runner.engine as engine_module
from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import FlowNodeSpec, ProjectSpec, new_default_project
from ir_test_designer.core.validation import validate_project
from ir_test_runner.context import ManualGateController, ManualGateState, RunContext
from ir_test_runner.engine import RunnerEngine, RunnerState

GATE_PROMPT = "请核对图像与指标后选择：通过 / 重采 / 跳过 / 失败"


# ----------------------------------------------------------------- helpers


def _wait_active(controller: ManualGateController, timeout_s: float = 5.0) -> ManualGateState:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        state = controller.state()
        if state.active:
            return state
        time.sleep(0.002)
    raise AssertionError("人工判定 gate 未激活")


def _feed_decisions(
    controller: ManualGateController,
    script: dict[int, str],
    *,
    timeout_s: float = 10.0,
    delay_s: float = 0.0,
) -> threading.Thread:
    """Answer the gate from another thread: one decision per activation attempt."""

    def run() -> None:
        sent: set[int] = set()
        deadline = time.monotonic() + timeout_s
        while len(sent) < len(script) and time.monotonic() < deadline:
            gate = controller.state()
            if gate.active and gate.attempt in script and gate.attempt not in sent:
                if delay_s:
                    time.sleep(delay_s)
                if controller.submit(script[gate.attempt]):
                    sent.add(gate.attempt)
            time.sleep(0.005)

    thread = threading.Thread(target=run, name="manual-gate-feed", daemon=True)
    thread.start()
    return thread


def _cancel_when_active(ctx: RunContext, *, timeout_s: float = 5.0) -> threading.Thread:
    def run() -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if ctx.manual_gate.state().active:
                ctx.request_cancel()
                return
            time.sleep(0.005)

    thread = threading.Thread(target=run, name="manual-gate-cancel", daemon=True)
    thread.start()
    return thread


class _Counter:
    def __init__(self) -> None:
        self.calls = 0
        self._lock = threading.Lock()

    def hit(self) -> int:
        with self._lock:
            self.calls += 1
            return self.calls


def _counting_engine(counter: _Counter) -> RunnerEngine:
    def handler(_ctx: RunContext, _params: dict) -> dict:
        return {"connected": True, "seq": counter.hit()}

    return RunnerEngine(handlers={"comm.connect": handler})


def _project(nodes: list[FlowNodeSpec]) -> ProjectSpec:
    project = new_default_project("人工判定测试工程")
    project.flows[0].nodes = list(nodes)
    return project


def _gate(*, timeout_s: float = 3.0, max_retries: int = 5, allow_auto_pass: bool = True,
          children: list[FlowNodeSpec] | None = None,
          only_when: object = None) -> FlowNodeSpec:
    params: dict[str, object] = {
        "prompt": GATE_PROMPT,
        "timeout_s": timeout_s,
        "max_retries": max_retries,
        "allow_auto_pass": allow_auto_pass,
    }
    if only_when is not None:
        params["only_when"] = only_when
    return FlowNodeSpec(
        id="n_gate",
        module_id="flow.manual_gate",
        name="人工判定",
        params=params,
        children=list(children if children is not None else [
            FlowNodeSpec(id="n_child", module_id="comm.connect", name="采集与指标"),
        ]),
    )


def _kpi_engine(values: list[object]) -> RunnerEngine:
    """Engine whose judgment child publishes one ``rms_over_count`` per attempt.

    ``None`` entries mean "this attempt produces nothing" (a skipped measurement), so a
    previously published ``rms_over_count`` may linger in ``ctx.vars`` as a stale KPI.
    """
    script = list(values)
    calls = {"n": 0}

    def handler(_ctx: RunContext, _params: dict) -> dict:
        index = min(calls["n"], len(script) - 1)
        calls["n"] += 1
        value = script[index]
        return {} if value is None else {"rms_over_count": value}

    return RunnerEngine(handlers={"comm.connect": handler})


def _follow() -> FlowNodeSpec:
    return FlowNodeSpec(id="n_follow", module_id="comm.connect", name="后续步骤")


def _trace(report, node_id: str):
    return next(item for item in report.trace if item.node_id == node_id)


def _trace_ids(report) -> list[str]:
    return [item.node_id for item in report.trace]


# ------------------------------------------------------- zero-Qt and registry


def test_manual_gate_sources_are_zero_qt() -> None:
    for module in (context_module, engine_module, modules):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert "PySide6" not in text
        assert "silx" not in text
        assert "ir_test_designer.gui" not in text


def test_engine_and_context_import_without_loading_qt() -> None:
    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys\n"
        "import ir_test_designer.core.modules\n"
        "import ir_test_runner.context\n"
        "import ir_test_runner.engine\n"
        "qt = sorted(m for m in sys.modules if m.split('.')[0] in ('PySide6', 'silx'))\n"
        "print(','.join(qt))\n"
    )
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=root, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_manual_gate_module_spec() -> None:
    spec = create_default_registry().get("flow.manual_gate")

    assert spec.name == "人工判定介入"
    assert spec.category == "控制流"
    assert spec.is_container is True
    params = {param.name: param for param in spec.params}
    assert set(params) == {"prompt", "timeout_s", "max_retries", "allow_auto_pass", "only_when"}
    assert params["prompt"].type == "str"
    assert params["prompt"].default == GATE_PROMPT
    assert params["timeout_s"].type == "float"
    assert params["timeout_s"].default == 10.0
    assert params["timeout_s"].unit == "s"
    assert params["max_retries"].type == "int"
    assert params["max_retries"].default == 5
    assert params["allow_auto_pass"].type == "bool"
    assert params["allow_auto_pass"].default is True
    assert params["only_when"].type == "str"
    assert params["only_when"].default == ""
    assert params["only_when"].description == "仅条件满足时弹出人工判定（留空表示每次弹窗）"
    assert params["only_when"].unit == ""
    outputs = {out.name: out for out in spec.outputs}
    assert {name: out.value_type for name, out in outputs.items()} == {
        "decision": "str",
        "attempts": "int",
        "passed": "bool",
        "triggered": "bool",
    }
    assert outputs["triggered"].description == "本次是否触发了人工弹窗等待"


# ---------------------------------------------------------------- controller


def test_gate_starts_inactive_and_rejects_stale_submissions() -> None:
    gate = ManualGateController()

    assert gate.state() == ManualGateState(
        active=False, node_id="", prompt="", remaining_s=0.0, paused=False, attempt=1)
    assert gate.submit("pass") is False
    assert gate.toggle_pause() is False
    with pytest.raises(ValueError):
        gate.submit("maybe")


def test_gate_auto_passes_when_the_countdown_expires() -> None:
    gate = ManualGateController()
    started = time.monotonic()

    decision = gate.wait_for_decision("n_gate", GATE_PROMPT, 0.1, threading.Event())

    elapsed = time.monotonic() - started
    assert decision == "pass"
    assert 0.09 <= elapsed < 2.0
    assert gate.state().active is False
    assert gate.state().remaining_s == 0.0


def test_gate_returns_a_manual_pass_immediately() -> None:
    gate = ManualGateController()
    result: dict[str, str] = {}

    def wait() -> None:
        result["decision"] = gate.wait_for_decision("n_gate", GATE_PROMPT, 5.0, threading.Event())

    thread = threading.Thread(target=wait, daemon=True)
    started = time.monotonic()
    thread.start()
    state = _wait_active(gate)
    assert state.node_id == "n_gate"
    assert state.prompt == GATE_PROMPT
    assert state.attempt == 1
    assert state.remaining_s > 4.0
    assert gate.submit("pass") is True
    thread.join(2.0)

    assert not thread.is_alive()
    assert result["decision"] == "pass"
    assert time.monotonic() - started < 2.0
    assert gate.submit("pass") is False  # no gate is waiting any more


def test_gate_toggle_pause_freezes_the_countdown() -> None:
    gate = ManualGateController()
    result: dict[str, str] = {}

    def wait() -> None:
        result["decision"] = gate.wait_for_decision("n_gate", GATE_PROMPT, 0.6, threading.Event())

    thread = threading.Thread(target=wait, daemon=True)
    started = time.monotonic()
    thread.start()
    _wait_active(gate)
    time.sleep(0.1)

    assert gate.toggle_pause() is True
    frozen = gate.state()
    assert frozen.paused is True
    assert 0.0 < frozen.remaining_s < 0.6

    # Longer than the whole timeout: without the pause this run would have auto-passed.
    time.sleep(0.5)
    assert thread.is_alive()
    assert gate.state().remaining_s == frozen.remaining_s
    assert gate.state().paused is True
    assert result.get("decision") is None

    assert gate.toggle_pause() is False
    assert gate.submit("pass") is True
    thread.join(2.0)
    assert result["decision"] == "pass"
    # The pause held the gate open past its 0.6 s timeout instead of auto-passing.
    assert time.monotonic() - started >= 0.55


def test_gate_honours_the_cancel_event() -> None:
    gate = ManualGateController()
    cancel = threading.Event()
    result: dict[str, str] = {}

    def wait() -> None:
        result["decision"] = gate.wait_for_decision(
            "n_gate", GATE_PROMPT, 5.0, cancel, allow_auto_pass=False)

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    _wait_active(gate)
    cancel.set()
    thread.join(2.0)

    assert not thread.is_alive()
    assert result["decision"] == "cancel"
    assert gate.state().active is False


def test_gate_without_auto_pass_holds_until_a_decision() -> None:
    gate = ManualGateController()
    result: dict[str, str] = {}

    def wait() -> None:
        result["decision"] = gate.wait_for_decision(
            "n_gate", GATE_PROMPT, 0.05, threading.Event(), allow_auto_pass=False)

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    _wait_active(gate)
    time.sleep(0.2)  # well past the timeout

    assert thread.is_alive()
    assert result.get("decision") is None
    assert gate.state().remaining_s == 0.0
    assert gate.submit("skip") is True
    thread.join(2.0)
    assert result["decision"] == "skip"


def test_gate_decision_does_not_leak_into_the_next_gate() -> None:
    gate = ManualGateController()
    gate.submit("fail")

    first: dict[str, str] = {}

    def wait_first() -> None:
        first["decision"] = gate.wait_for_decision("n_a", "A", 5.0, threading.Event())

    thread = threading.Thread(target=wait_first, daemon=True)
    thread.start()
    _wait_active(gate)
    gate.submit("fail")
    thread.join(2.0)
    assert first["decision"] == "fail"

    second = gate.wait_for_decision("n_b", "B", 0.1, threading.Event())
    assert second == "pass"
    assert gate.state().attempt == 1


# --------------------------------------------------------------- engine paths


def test_engine_gate_auto_passes_after_the_timeout() -> None:
    counter = _Counter()
    engine = _counting_engine(counter)
    started = time.monotonic()

    report = engine.run(_project([_gate(timeout_s=0.1)]))

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.status == "COMPLETED"
    assert item.outputs == {"decision": "pass", "attempts": 1, "passed": True, "triggered": True}
    assert counter.calls == 1
    assert time.monotonic() - started >= 0.1


def test_engine_gate_records_a_manual_pass() -> None:
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "pass"})

    report = engine_module.RunnerEngine(handlers={
        "comm.connect": lambda _ctx, _params: {"connected": True},
    }).run(_project([_gate(timeout_s=5.0)]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.status == "COMPLETED"
    assert item.outputs["decision"] == "pass"
    assert item.outputs["attempts"] == 1
    assert item.outputs["passed"] is True
    assert any("人工判定" in line and "pass" in line for line in ctx.logs)


def test_engine_gate_retry_reruns_the_judgment_children() -> None:
    counter = _Counter()
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "retry", 2: "pass"})

    report = _counting_engine(counter).run(_project([_gate(timeout_s=5.0)]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.status == "COMPLETED"
    assert item.outputs == {"decision": "pass", "attempts": 2, "passed": True, "triggered": True}
    assert counter.calls == 2
    # Children are recorded per attempt; the gate itself gets exactly one trace item.
    assert _trace_ids(report) == ["n_child", "n_child", "n_gate"]


def test_engine_gate_retry_exhaustion_fails_the_node() -> None:
    counter = _Counter()
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "retry", 2: "retry"})

    report = _counting_engine(counter).run(
        _project([_gate(timeout_s=5.0, max_retries=1)]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "人工判定重试次数已用尽"
    assert item.outputs["decision"] == "retry"
    assert item.outputs["attempts"] == 2
    assert counter.calls == 2


def test_engine_gate_skip_continues_to_the_next_node() -> None:
    counter = _Counter()
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "skip"})

    report = _counting_engine(counter).run(
        _project([_gate(timeout_s=5.0), _follow()]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.status == "SKIPPED"
    assert item.outputs == {"decision": "skip", "attempts": 1, "passed": True, "triggered": True}
    assert _trace_ids(report) == ["n_child", "n_gate", "n_follow"]
    assert _trace(report, "n_follow").status == "COMPLETED"
    assert counter.calls == 2


def test_engine_gate_fail_fails_the_flow_and_stops_successors() -> None:
    counter = _Counter()
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "fail"})

    report = _counting_engine(counter).run(
        _project([_gate(timeout_s=5.0), _follow()]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert report.error == "人工判定失败"
    assert item.status == "FAILED"
    assert item.error == "人工判定失败"
    assert item.outputs == {"decision": "fail", "attempts": 1, "passed": False, "triggered": True}
    assert counter.calls == 1
    assert _trace(report, "n_follow").status == "SKIPPED"


def test_engine_gate_request_cancel_cancels_cleanly() -> None:
    counter = _Counter()
    ctx = RunContext()
    thread = _cancel_when_active(ctx)

    report = _counting_engine(counter).run(
        _project([_gate(timeout_s=5.0), _follow()]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.CANCELLED
    assert item.status == "CANCELLED"
    assert item.outputs == {"decision": "cancel", "attempts": 1, "passed": False, "triggered": True}
    assert item.error == ""
    assert counter.calls == 1
    assert _trace(report, "n_follow").status == "SKIPPED"
    assert ctx.manual_gate.state().active is False


def test_engine_gate_cancel_decision_cancels_the_run() -> None:
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "cancel"})

    report = engine_module.RunnerEngine(handlers={
        "comm.connect": lambda _ctx, _params: {"connected": True},
    }).run(_project([_gate(timeout_s=5.0), _follow()]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.CANCELLED
    assert item.status == "CANCELLED"
    assert item.outputs == {"decision": "cancel", "attempts": 1, "passed": False, "triggered": True}
    assert _trace(report, "n_follow").status == "SKIPPED"
    assert ctx.is_stopped() is True


def test_engine_gate_outputs_feed_downstream_conditions() -> None:
    counter = _Counter()
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "pass"})
    branch = FlowNodeSpec(
        id="n_branch",
        module_id="flow.branch",
        name="判据分支",
        params={"condition": "decision == 'pass' and passed == True"},
        children=[
            FlowNodeSpec(
                id="n_then_slot",
                module_id="flow.branch.then",
                name="THEN",
                children=[FlowNodeSpec(id="n_then", module_id="comm.connect", name="通过处理")],
            ),
        ],
    )

    report = _counting_engine(counter).run(
        _project([_gate(timeout_s=5.0), branch]), ctx=ctx)
    thread.join(5.0)

    assert report.state == RunnerState.COMPLETED
    assert ctx.vars["decision"] == "pass"
    assert ctx.vars["attempts"] == 1
    assert ctx.vars["passed"] is True
    assert _trace(report, "n_then").status == "COMPLETED"
    assert counter.calls == 2


def test_engine_gate_children_failure_fails_without_waiting() -> None:
    def failing(_ctx: RunContext, _params: dict) -> dict:
        raise RuntimeError("采集失败")

    engine = RunnerEngine(handlers={"comm.connect": failing})
    started = time.monotonic()

    report = engine.run(_project([_gate(timeout_s=5.0)]))

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "采集失败"
    assert item.outputs == {
        "decision": "child_failed",
        "attempts": 1,
        "passed": False,
        "triggered": False,
    }
    assert time.monotonic() - started < 2.0


# --------------------------------------------------------- only_when (条件触发门)


def test_engine_gate_only_when_false_auto_bypasses_without_waiting() -> None:
    ctx = RunContext()
    started = time.monotonic()

    report = _kpi_engine([0]).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0"), _follow()]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.status == "COMPLETED"
    assert item.outputs == {
        "decision": "auto_bypass",
        "attempts": 1,
        "passed": True,
        "triggered": False,
    }
    # A 5 s auto-pass timeout would need ~5 s, so an immediate return proves "no wait".
    assert time.monotonic() - started < 2.0
    assert ctx.manual_gate.state().active is False
    assert any("条件未触发，自动放行" in line for line in ctx.logs)
    assert _trace(report, "n_follow").status == "COMPLETED"


def test_engine_gate_only_when_false_still_records_the_judgment_children() -> None:
    ctx = RunContext()

    report = _kpi_engine([0]).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]), ctx=ctx)

    assert report.state == RunnerState.COMPLETED
    assert _trace_ids(report) == ["n_child", "n_gate"]
    assert _trace(report, "n_child").status == "COMPLETED"


def test_engine_gate_only_when_retry_then_auto_bypasses_on_the_second_attempt() -> None:
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "retry"})

    report = _kpi_engine([5, 0]).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.status == "COMPLETED"
    assert item.outputs == {
        "decision": "auto_bypass",
        "attempts": 2,
        "passed": True,
        "triggered": False,
    }
    # Attempt 1 really did block on the operator before attempt 2 auto-bypassed.
    assert any("第 1 次：retry" in line for line in ctx.logs)
    assert _trace_ids(report) == ["n_child", "n_child", "n_gate"]


def test_engine_gate_only_when_true_waits_for_the_operator() -> None:
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "pass"})

    report = _kpi_engine([5]).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.outputs == {
        "decision": "pass",
        "attempts": 1,
        "passed": True,
        "triggered": True,
    }


def test_engine_gate_only_when_empty_string_always_waits() -> None:
    ctx = RunContext()
    started = time.monotonic()

    report = _kpi_engine([0]).run(
        _project([_gate(timeout_s=0.1, only_when="  ")]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.outputs["triggered"] is True
    assert item.outputs["decision"] == "pass"
    assert time.monotonic() - started >= 0.1


def test_engine_gate_only_when_structured_group_auto_bypasses() -> None:
    ctx = RunContext()
    group = {"logic": "and", "items": [{"left": "rms_over_count", "op": ">", "right": 0}]}

    report = _kpi_engine([0]).run(
        _project([_gate(timeout_s=5.0, only_when=group)]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.outputs == {
        "decision": "auto_bypass",
        "attempts": 1,
        "passed": True,
        "triggered": False,
    }


def test_engine_gate_only_when_rejects_stale_kpi_after_retry() -> None:
    ctx = RunContext()
    thread = _feed_decisions(ctx.manual_gate, {1: "retry"})

    report = _kpi_engine([5, None]).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]), ctx=ctx)
    thread.join(5.0)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "人工判定条件变量 rms_over_count 未在本轮测量中产出"
    # The attempt-1 value is still in ctx.vars, but it must never be reused.
    assert ctx.vars["rms_over_count"] == 5


def test_engine_gate_only_when_missing_variable_fails_the_node() -> None:
    started = time.monotonic()

    report = _kpi_engine([0]).run(
        _project([_gate(timeout_s=5.0, only_when="missing_var == 0")]))

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "人工判定条件变量 missing_var 不存在，禁止静默放行"
    assert item.outputs.get("decision") != "auto_bypass"
    assert time.monotonic() - started < 2.0


def test_engine_gate_only_when_never_bypasses_a_failed_child() -> None:
    def failing(_ctx: RunContext, _params: dict) -> dict:
        raise RuntimeError("采集失败")

    started = time.monotonic()

    report = RunnerEngine(handlers={"comm.connect": failing}).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]))

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "采集失败"
    assert item.outputs == {
        "decision": "child_failed",
        "attempts": 1,
        "passed": False,
        "triggered": False,
    }
    assert time.monotonic() - started < 2.0


@pytest.mark.parametrize(
    "only_when, fragment",
    [
        ({"logic": "and", "items": []}, "不能为空"),
        ({"op": "and", "rules": []}, "不能为空"),
        ("rms_over_count >", "语法"),
        ("__import__('os').system('ls')", "不允许的语法"),
        (["rms_over_count"], "类型"),
        (5, "类型"),
    ],
)
def test_validate_project_rejects_bad_only_when(only_when: object, fragment: str) -> None:
    issues = validate_project(_project([_gate(only_when=only_when)]), create_default_registry())

    errors = [issue for issue in issues if issue.severity == "error" and issue.location_id == "n_gate"]
    assert any(fragment in issue.message for issue in errors), [i.message for i in issues]


def test_validate_project_accepts_a_valid_only_when() -> None:
    for only_when in (
        "",
        "rms_over_count > 0",
        {"logic": "or", "items": [{"left": "rms_over_count", "op": ">", "right": 0}]},
    ):
        issues = validate_project(_project([_gate(only_when=only_when)]), create_default_registry())
        assert [i.message for i in issues if i.severity == "error"] == []


@pytest.mark.parametrize(
    "only_when",
    [
        {"logic": "and", "items": []},
        {"op": "and", "rules": []},
        "rms_over_count >",
        ["rms_over_count"],
    ],
)
def test_runtime_gate_rejects_bad_only_when(only_when: object) -> None:
    engine = RunnerEngine()
    ctx = RunContext()
    node = _gate(only_when=only_when)

    with pytest.raises(ValueError):
        engine._exec_manual_gate(node, _project([node]), ctx, set(), dict(node.params))

    assert ctx.trace == []  # no measurement child ran with a broken gate config
    assert ctx.manual_gate.state().active is False


@pytest.mark.parametrize(
    "only_when, fragment",
    [
        ({"logic": "and", "items": []}, "不能为空"),
        ("rms_over_count >", "语法"),
    ],
)
def test_engine_run_rejects_bad_only_when_before_executing(only_when: object, fragment: str) -> None:
    report = RunnerEngine().run(_project([_gate(timeout_s=5.0, only_when=only_when)]))

    assert report.state == RunnerState.FAILED
    assert fragment in report.error
    assert report.trace == []


# --------------------------- only_when: strict references, logic & freshness (P1-4/P1-5)


def test_engine_gate_only_when_dotted_missing_reference_fails_the_node() -> None:
    """``${missing.kpi} == 0`` must never fall back to ``None == 0`` → ``auto_bypass``."""
    group = {"logic": "and", "items": [{"left": "${missing.kpi}", "op": "==", "right": 0}]}
    ctx = RunContext()
    started = time.monotonic()

    report = _kpi_engine([0]).run(
        _project([_gate(timeout_s=5.0, only_when=group), _follow()]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "人工判定条件变量 missing.kpi 不存在，禁止静默放行"
    assert item.outputs.get("decision") != "auto_bypass"
    assert _trace(report, "n_follow").status == "SKIPPED"
    assert time.monotonic() - started < 2.0


def test_engine_gate_only_when_dotted_reference_resolves_a_nested_value() -> None:
    """A nested path measured by this attempt is a legitimate, fresh reference."""
    group = {"logic": "and", "items": [{"left": "${payload.kpi}", "op": ">", "right": 0}]}
    ctx = RunContext()

    report = RunnerEngine(handlers={
        "comm.connect": lambda _ctx, _params: {"payload": {"kpi": 0}},
    }).run(_project([_gate(timeout_s=5.0, only_when=group)]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.outputs == {
        "decision": "auto_bypass",
        "attempts": 1,
        "passed": True,
        "triggered": False,
    }


@pytest.mark.parametrize("logic", ["orr", "xor", "ANDD", "1"])
def test_validate_project_rejects_unknown_condition_logic(logic: str) -> None:
    group = {"logic": logic, "items": [{"left": "rms_over_count", "op": ">", "right": 0}]}

    issues = validate_project(_project([_gate(only_when=group)]), create_default_registry())

    errors = [i for i in issues if i.severity == "error" and i.location_id == "n_gate"]
    assert any("条件逻辑" in i.message and logic in i.message for i in errors), [
        i.message for i in issues
    ]


@pytest.mark.parametrize("logic", ["orr", "xor"])
def test_runtime_gate_rejects_unknown_condition_logic(logic: str) -> None:
    engine = RunnerEngine()
    ctx = RunContext()
    node = _gate(only_when={"logic": logic, "items": [{"left": "rms_over_count", "op": ">", "right": 0}]})

    with pytest.raises(ValueError):
        engine._exec_manual_gate(node, _project([node]), ctx, set(), dict(node.params))

    assert ctx.trace == []
    assert ctx.manual_gate.state().active is False


@pytest.mark.parametrize("logic", ["orr", "xor"])
def test_engine_run_rejects_unknown_condition_logic_before_executing(logic: str) -> None:
    group = {"logic": logic, "items": [{"left": "rms_over_count", "op": ">", "right": 0}]}

    report = RunnerEngine().run(_project([_gate(timeout_s=5.0, only_when=group)]))

    assert report.state == RunnerState.FAILED
    assert "条件逻辑" in report.error
    assert report.trace == []


def test_engine_gate_only_when_ignores_a_stale_numpy_kpi() -> None:
    """A NumPy array left over from an earlier flow is never treated as "just measured"."""
    numpy = pytest.importorskip("numpy")

    def handler(_ctx: RunContext, _params: dict) -> dict:
        return {"noise_map": numpy.zeros(3)}  # produces another field only

    ctx = RunContext(initial_vars={"rms_over_count": numpy.zeros(4)})

    report = RunnerEngine(handlers={"comm.connect": handler}).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.FAILED
    assert item.status == "FAILED"
    assert item.error == "人工判定条件变量 rms_over_count 未在本轮测量中产出"
    assert item.outputs.get("decision") != "auto_bypass"
    assert ctx.vars["noise_map"].shape == (3,)


def test_engine_gate_pure_numpy_child_still_counts_as_produced() -> None:
    """The trace ``outputs`` path keeps a *real* NumPy measurement usable."""
    numpy = pytest.importorskip("numpy")

    def handler(_ctx: RunContext, _params: dict) -> dict:
        return {"rms_over_count": int(numpy.array([0, 0]).sum())}

    ctx = RunContext()

    report = RunnerEngine(handlers={"comm.connect": handler}).run(
        _project([_gate(timeout_s=5.0, only_when="rms_over_count > 0")]), ctx=ctx)

    item = _trace(report, "n_gate")
    assert report.state == RunnerState.COMPLETED
    assert item.outputs["decision"] == "auto_bypass"
    assert item.outputs["triggered"] is False


def test_validate_project_rejects_childless_only_when_gate() -> None:
    node = _gate(timeout_s=5.0, only_when="rms_over_count > 0", children=[])

    issues = validate_project(_project([node]), create_default_registry())

    errors = [i for i in issues if i.severity == "error" and i.location_id == "n_gate"]
    assert any("必须包含产生指标的子节点" in i.message for i in errors), [
        i.message for i in issues
    ]


def test_validate_project_allows_childless_gate_without_only_when() -> None:
    node = _gate(timeout_s=5.0, children=[])

    issues = validate_project(_project([node]), create_default_registry())

    assert [i.message for i in issues if i.severity == "error"] == []


def test_engine_gate_childless_only_when_fails_instead_of_reusing_history() -> None:
    node = _gate(timeout_s=5.0, only_when="rms_over_count > 0", children=[])
    project = _project([node])
    engine = RunnerEngine()
    ctx = RunContext(initial_vars={"rms_over_count": 0})

    # Runtime guard: even with static validation bypassed, the node fails loudly.
    with pytest.raises(RuntimeError, match="必须包含产生指标的子节点"):
        engine._exec_manual_gate(node, project, ctx, set(), dict(node.params))

    failed, err = engine._exec_node_list([node], project, ctx, set())
    assert failed is True
    assert "必须包含产生指标的子节点" in err
    assert ctx.trace[-1].status == "FAILED"
    assert ctx.trace[-1].outputs.get("decision") != "auto_bypass"

    # End-to-end: static validation blocks the run before any node executes.
    report = engine.run(project, ctx=RunContext(initial_vars={"rms_over_count": 0}))
    assert report.state == RunnerState.FAILED
    assert "必须包含产生指标的子节点" in report.error
    assert report.trace == []
    assert ctx.manual_gate.state().active is False
