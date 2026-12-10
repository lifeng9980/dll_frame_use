"""Foundation control regressions (zero Qt).

Covers the runner foundation contract:

* injectable monotonic clock + immediate wakeup for cooperative waits;
* cooperative pause **only at safe boundaries** (node dispatch / loop iteration);
* cancellation always wins over a pending/active pause;
* a critical fault stops normal dispatch, keeps ``execution="always"`` safety cleanup,
  and reports the run as ``FAILED`` (never ``CANCELLED``).
"""
from __future__ import annotations

import threading
import time

from ir_test_designer.core.project import FlowNodeSpec, new_default_project
from ir_test_runner.context import CriticalFaultError, PauseState, RunContext
from ir_test_runner.engine import RunnerEngine, RunnerState


class ManualClock:
    """Deterministic injectable monotonic clock."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _project(nodes: list[FlowNodeSpec]):
    project = new_default_project("foundation-control")
    project.flows[0].nodes = nodes
    return project


def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not reached in time")


def test_wait_ms_uses_injected_clock_and_returns_on_wake() -> None:
    clock = ManualClock()
    ctx = RunContext(clock=clock)
    assert ctx.clock is clock and ctx.now() == 0.0

    result: dict[str, bool] = {}
    worker = threading.Thread(target=lambda: result.setdefault("ok", ctx.wait_ms(5 * 3600 * 1000)))
    worker.start()
    time.sleep(0.05)
    assert "ok" not in result  # still waiting on the (virtual) deadline

    clock.advance(5 * 3600)
    ctx.wake()
    worker.join(2)
    assert result["ok"] is True


def test_cancel_priority_over_pause() -> None:
    ctx = RunContext()
    assert ctx.request_pause("operator pause") is True
    assert ctx.pause_state() == PauseState(requested=True, active=False, reason="operator pause")

    result: dict[str, bool] = {}
    worker = threading.Thread(target=lambda: result.setdefault("ok", ctx.wait_while_paused()))
    worker.start()
    _wait_until(lambda: ctx.is_paused)
    assert "ok" not in result

    ctx.request_cancel()
    worker.join(2)
    assert result["ok"] is False  # cancellation wins, the node must not run
    assert ctx.is_paused is False


def test_engine_parks_at_safe_boundary_before_first_node() -> None:
    calls: list[str] = []

    def handler(_ctx: RunContext, params: dict) -> dict:
        calls.append(str(params.get("tag")))
        return {}

    engine = RunnerEngine(handlers={"flow.countdown": handler})
    project = _project([FlowNodeSpec(id="n1", module_id="flow.countdown", name="n1", params={"tag": "a"})])
    ctx = RunContext()
    assert ctx.request_pause("operator") is True
    report_holder: dict = {}
    worker = threading.Thread(
        target=lambda: report_holder.setdefault("report", engine.run(project, ctx=ctx))
    )
    worker.start()
    _wait_until(lambda: engine.pause_state().active)
    time.sleep(0.05)
    assert calls == []  # no node ran while parked

    assert engine.resume() is True
    worker.join(5)
    report = report_holder["report"]
    assert report.state is RunnerState.COMPLETED
    assert calls == ["a"]
    assert engine.pause_state() == PauseState()


def test_cancelling_a_paused_run_skips_the_node() -> None:
    calls: list[str] = []

    def handler(_ctx: RunContext, params: dict) -> dict:
        calls.append(str(params.get("tag")))
        return {}

    engine = RunnerEngine(handlers={"flow.countdown": handler})
    project = _project([FlowNodeSpec(id="n1", module_id="flow.countdown", name="n1")])
    ctx = RunContext()
    ctx.request_pause("operator")
    report_holder: dict = {}
    worker = threading.Thread(
        target=lambda: report_holder.setdefault("report", engine.run(project, ctx=ctx))
    )
    worker.start()
    _wait_until(lambda: engine.pause_state().active)
    engine.request_cancel()
    worker.join(5)
    assert calls == []
    assert report_holder["report"].state is RunnerState.CANCELLED


def test_loop_pauses_only_between_iterations() -> None:
    iterations: list[int] = []

    def handler(ctx: RunContext, _params: dict) -> dict:
        iterations.append(int(ctx.get_var("i")))
        if len(iterations) == 1:
            assert ctx.request_pause("between samples") is True
        return {}

    engine = RunnerEngine(handlers={"flow.countdown": handler})
    project = _project(
        [
            FlowNodeSpec(
                id="n_loop",
                module_id="flow.loop",
                name="采样循环",
                params={"mode": "count", "count": 3, "var_name": "i"},
                children=[FlowNodeSpec(id="n_sample", module_id="flow.countdown", name="采样")],
            )
        ]
    )
    report_holder: dict = {}
    worker = threading.Thread(target=lambda: report_holder.setdefault("report", engine.run(project)))
    worker.start()
    _wait_until(lambda: engine.pause_state().active)
    time.sleep(0.05)
    assert iterations == [0]  # the second iteration has not started

    engine.resume()
    worker.join(5)
    assert iterations == [0, 1, 2]
    assert report_holder["report"].state is RunnerState.COMPLETED


def test_critical_fault_stops_dispatch_but_runs_always_cleanup() -> None:
    calls: list[str] = []

    def fail(_ctx: RunContext, _params: dict) -> dict:
        raise CriticalFaultError("探测器断电失败")

    def record(_ctx: RunContext, params: dict) -> dict:
        calls.append(str(params.get("tag")))
        return {}

    engine = RunnerEngine(handlers={"capture.acquire": fail, "flow.countdown": record})
    project = _project(
        [
            FlowNodeSpec(id="n_fail", module_id="capture.acquire", name="关键步骤"),
            FlowNodeSpec(id="n_never", module_id="flow.countdown", name="后续测量", params={"tag": "never"}),
            FlowNodeSpec(
                id="n_cleanup",
                module_id="flow.countdown",
                name="安全清理",
                params={"tag": "cleanup"},
                execution="always",
            ),
        ]
    )
    report = engine.run(project)
    assert report.state is RunnerState.FAILED
    assert "探测器断电失败" in report.error
    assert calls == ["cleanup"]  # normal node skipped, always cleanup still ran

    statuses = {item.node_id: item.status for item in report.trace}
    assert statuses["n_fail"] == "FAILED"
    assert statuses["n_never"] == "SKIPPED"
    assert statuses["n_cleanup"] == "COMPLETED"


def test_idle_wait_acknowledges_pause_immediately_but_does_not_freeze_time() -> None:
    ctx = RunContext()
    result: dict[str, bool] = {}
    worker = threading.Thread(
        target=lambda: result.setdefault("ok", ctx.wait_ms(600000, pause_interrupt=True))
    )
    worker.start()
    time.sleep(0.05)
    assert ctx.request_pause("next slot") is True
    worker.join(2)
    assert result["ok"] is True  # idle wait returns at once instead of blocking the pause
    # The caller then parks at its own safe boundary; the clock keeps running.
    assert ctx.pause_state().requested is True and ctx.pause_state().active is False
    assert ctx.is_paused is False


def test_parallel_branches_finish_before_pause_is_acknowledged() -> None:
    started = threading.Event()
    release = threading.Event()
    finished: list[int] = []

    def device_op(_ctx: RunContext, params: dict) -> dict:
        started.set()
        assert release.wait(2), "parallel branch was never released"
        finished.append(int(params.get("branch")))
        return {}

    engine = RunnerEngine(handlers={"flow.countdown": device_op})
    project = _project(
        [
            FlowNodeSpec(
                id="n_par",
                module_id="flow.parallel",
                name="并发采集",
                children=[
                    FlowNodeSpec(
                        id=f"n_par_{i}",
                        module_id="flow.countdown",
                        name=f"分支{i}",
                        params={"branch": i},
                    )
                    for i in range(2)
                ],
            ),
            FlowNodeSpec(id="n_after", module_id="flow.countdown", name="收尾", params={"branch": 9}),
        ]
    )
    report_holder: dict = {}
    worker = threading.Thread(target=lambda: report_holder.setdefault("report", engine.run(project)))
    worker.start()
    assert started.wait(2)
    assert engine.request_pause("operator") is True
    time.sleep(0.1)
    # Branches must finish their device operation; the run is NOT reported as safely
    # paused while a parallel worker is still running.
    assert engine.pause_state().active is False
    release.set()
    _wait_until(lambda: engine.pause_state().active)
    assert sorted(finished) == [0, 1]
    engine.resume()
    worker.join(5)
    assert report_holder["report"].state is RunnerState.COMPLETED


def test_cancel_keeps_already_committed_rows_and_never_fabricates_missing_ones() -> None:
    def committed_then_cancel(ctx: RunContext, _params: dict) -> dict:
        ctx.mark_committed()  # rows are already durably committed by the handler
        ctx.request_cancel()
        return {"committed_rows": 3}

    def cancel_without_commit(ctx: RunContext, _params: dict) -> dict:
        ctx.request_cancel()
        return {"committed_rows": 3}

    project = _project([FlowNodeSpec(id="n_dr", module_id="capture.acquire", name="长测")])
    kept = RunnerEngine(handlers={"capture.acquire": committed_then_cancel}).run(project)
    assert kept.state is RunnerState.CANCELLED
    assert kept.trace[0].status == "CANCELLED"
    assert kept.trace[0].outputs == {"committed_rows": 3}
    assert kept.vars.get("committed_rows") == 3

    rolled_back = RunnerEngine(handlers={"capture.acquire": cancel_without_commit}).run(project)
    assert rolled_back.state is RunnerState.CANCELLED
    assert rolled_back.trace[0].outputs == {}
    assert "committed_rows" not in rolled_back.vars


def test_engine_elapsed_uses_the_injected_clock() -> None:
    clock = ManualClock()

    def handler(ctx: RunContext, _params: dict) -> dict:
        clock.advance(120.0)
        return {"elapsed_seen": ctx.now()}

    engine = RunnerEngine(handlers={"flow.countdown": handler}, clock=clock)
    project = _project([FlowNodeSpec(id="n1", module_id="flow.countdown", name="长测步骤")])
    report = engine.run(project)
    assert report.state is RunnerState.COMPLETED
    assert report.vars["elapsed_seen"] == 120.0
    assert report.system_vars["$elapsed_s"] >= 120.0
