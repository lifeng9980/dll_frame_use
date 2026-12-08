"""Zero-Qt ``RunnerPresenter`` tests: queue preemption, FPS throttle, watchdog, trace scalars."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest

from ir_test_designer.core.project import FlowNodeSpec, FlowSpec
from ir_test_runner.context import ExecutionTraceItem
from ir_test_runner.runner_presenter import (
    ACTION_PREEMPT,
    ACTION_QUEUE,
    ACTION_START,
    ERROR_HOLD_S,
    FPS_WINDOW_FRAMES,
    STREAM_NO_SIGNAL,
    STREAM_STOPPED,
    STREAM_STREAMING,
    STREAM_WAITING,
    TEXT_REFRESH_INTERVAL_S,
    TITLE_OPENED,
    TITLE_STOPPED,
    TITLE_UNOPENED,
    WATCHDOG_TIMEOUT_S,
    RunnerPresenter,
    StreamViewState,
    scalar_sample,
    variable_candidates,
)

PRESENTER_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "ir_test_runner" / "runner_presenter.py"
)
FORBIDDEN_IMPORT_ROOTS = ("PySide6", "silx", "ir_test_designer.gui")


# -- helpers ----------------------------------------------------------------
def make_node(
    node_id: str,
    module_id: str,
    *,
    params: dict | None = None,
    children: list[FlowNodeSpec] | None = None,
) -> FlowNodeSpec:
    return FlowNodeSpec(
        id=node_id,
        module_id=module_id,
        name=module_id,
        params=dict(params or {}),
        children=list(children or []),
    )


def make_flow(flow_id: str, *nodes: FlowNodeSpec, name: str = "") -> FlowSpec:
    return FlowSpec(id=flow_id, name=name or flow_id, nodes=list(nodes))


def make_trace_item(node_id: str, outputs: dict, ordinal: int = 0) -> ExecutionTraceItem:
    return ExecutionTraceItem(
        ordinal=ordinal,
        node_id=node_id,
        module_id="m",
        name=node_id,
        status="COMPLETED",
        attempt_id="attempt-1",
        params={},
        outputs=dict(outputs),
    )


def power_read_node() -> FlowNodeSpec:
    return make_node(
        "n_power",
        "power.read",
        params={
            "_output_to_vars": {
                "voltage_v": "detector_voltage",
                "current_a": "detector_current",
                "output_enabled": "detector_on",
            }
        },
    )


def dmm_read_node() -> FlowNodeSpec:
    return make_node("n_dmm", "dmm.read", params={"_output_to_vars": {"value": "dmm_value"}})


# -- zero-Qt guarantee -------------------------------------------------------
def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def test_presenter_source_has_no_qt_imports() -> None:
    modules = _imported_modules(PRESENTER_PATH)
    assert modules, "expected the presenter module to declare explicit imports"
    offenders = [
        module
        for module in modules
        if any(module == root or module.startswith(f"{root}.") for root in FORBIDDEN_IMPORT_ROOTS)
    ]
    assert offenders == [], f"forbidden Qt imports in runner_presenter.py: {offenders}"


def test_presenter_module_defines_expected_public_api() -> None:
    tree = ast.parse(PRESENTER_PATH.read_text(encoding="utf-8"))
    class_names = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    assert {"RunnerPresenter", "StreamViewState"} <= class_names
    methods = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in {"enqueue_flow", "extract_new_scalars"}
    }
    assert methods == {"enqueue_flow", "extract_new_scalars"}


def test_presenter_imports_without_loading_qt() -> None:
    code = (
        "import sys\n"
        "import ir_test_runner.runner_presenter as presenter\n"
        "banned = [name for name in ('PySide6', 'silx', 'ir_test_designer.gui') if name in sys.modules]\n"
        "print(presenter.RunnerPresenter.__name__, banned)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(PRESENTER_PATH.parents[2] / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    env.pop("QT_QPA_PLATFORM", None)
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(PRESENTER_PATH.parents[2]),
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "RunnerPresenter []"


# -- flow queue & urgent safety preemption -----------------------------------
def test_power_off_flow_is_urgent() -> None:
    flow = make_flow("f_power_off", make_node("n1", "power.set_output", params={"enabled": False}))
    assert RunnerPresenter.is_urgent_safety_flow(flow) is True


def test_capture_stop_flow_is_urgent() -> None:
    flow = make_flow("f_stop", make_node("n1", "capture.stop"))
    assert RunnerPresenter.is_urgent_safety_flow(flow) is True


def test_power_on_and_normal_flows_are_not_urgent() -> None:
    power_on = make_flow("f_on", make_node("n1", "power.set_output", params={"enabled": True}))
    capture = make_flow("f_open", make_node("n1", "capture.open"), make_node("n2", "delay.sleep"))
    assert RunnerPresenter.is_urgent_safety_flow(power_on) is False
    assert RunnerPresenter.is_urgent_safety_flow(capture) is False


def test_nested_urgent_node_is_detected() -> None:
    inner = make_node("n_inner", "capture.stop")
    branch = make_node("n_branch", "flow.if", children=[inner])
    flow = make_flow("f_nested", branch)
    assert RunnerPresenter.is_urgent_safety_flow(flow) is True


def test_normal_flow_queues_while_running() -> None:
    presenter = RunnerPresenter()
    flow = make_flow("f_sample", make_node("n1", "capture.grab"))
    action, queue = presenter.enqueue_flow(flow, running=True)
    assert action == ACTION_QUEUE
    assert queue == ["f_sample"]
    action, queue = presenter.enqueue_flow(make_flow("f_measure"), running=True)
    assert action == ACTION_QUEUE
    assert queue == ["f_sample", "f_measure"]
    assert presenter.queue_snapshot() == ["f_sample", "f_measure"]


def test_flow_starts_immediately_when_idle() -> None:
    presenter = RunnerPresenter()
    action, queue = presenter.enqueue_flow(make_flow("f_first"), running=False)
    assert action == ACTION_START
    assert queue == ["f_first"]
    assert presenter.pop_next_flow() == "f_first"
    assert presenter.pop_next_flow() is None


def test_urgent_flow_preempts_running_loop_and_drops_queue() -> None:
    presenter = RunnerPresenter()
    presenter.enqueue_flow(make_flow("f_sample"), running=True)
    presenter.enqueue_flow(make_flow("f_measure"), running=True)

    urgent = make_flow("f_stop", make_node("n1", "capture.stop"))
    action, queue = presenter.enqueue_flow(urgent, running=True)

    assert action == ACTION_PREEMPT
    assert queue == ["f_stop"]
    assert presenter.queue_snapshot() == ["f_stop"]
    assert presenter.pop_next_flow() == "f_stop"


def test_urgent_flow_while_idle_just_starts() -> None:
    presenter = RunnerPresenter()
    urgent = make_flow("f_stop", make_node("n1", "capture.stop"))
    action, queue = presenter.enqueue_flow(urgent, running=False)
    assert action == ACTION_START
    assert queue == ["f_stop"]


def test_queue_snapshot_is_a_copy_and_clear_queue_empties_it() -> None:
    presenter = RunnerPresenter()
    presenter.enqueue_flow(make_flow("f_a"), running=True)
    snapshot = presenter.queue_snapshot()
    snapshot.append("mutated")
    assert presenter.queue_snapshot() == ["f_a"]
    presenter.clear_queue()
    assert presenter.queue_snapshot() == []
    assert presenter.pop_next_flow() is None


# -- live frame FPS ----------------------------------------------------------
def test_single_frame_reports_zero_fps() -> None:
    presenter = RunnerPresenter()
    state = presenter.on_frame_received(640, 512, running=False, now=100.0)
    assert isinstance(state, StreamViewState)
    assert state.stream_state == STREAM_STREAMING
    assert state.fps == 0.0
    assert state.frame_count == 1
    assert state.width == 640
    assert state.height == 512
    assert "-- FPS" in state.plot2d_title
    assert "第 1 帧" in state.plot2d_title


def test_fps_uses_60_frame_sliding_window() -> None:
    presenter = RunnerPresenter()
    t0 = 1000.0
    for index in range(FPS_WINDOW_FRAMES + 1):
        state = presenter.on_frame_received(320, 256, running=False, now=t0 + index * 0.01)
    # Frames 1..60 are dropped once frame 61 arrives: 59 intervals of 0.01 s -> 100 FPS.
    assert state.fps == pytest.approx(100.0, rel=1e-9)
    assert state.frame_count == FPS_WINDOW_FRAMES + 1


def test_fps_window_drops_old_fast_frames() -> None:
    presenter = RunnerPresenter()
    moment = 0.0
    for _ in range(FPS_WINDOW_FRAMES):
        presenter.on_frame_received(64, 64, running=False, now=moment)
        moment += 0.001  # bursts that would dominate an unbounded window
    for _ in range(FPS_WINDOW_FRAMES):
        presenter.on_frame_received(64, 64, running=False, now=moment)
        moment += 0.02
    # Last 60 frames are spaced 20 ms apart -> 59 / 1.18 s == 50 FPS exactly.
    assert presenter.current_state().fps == pytest.approx(50.0, rel=1e-9)


def test_fps_requires_a_measurable_span() -> None:
    presenter = RunnerPresenter()
    for _ in range(5):
        state = presenter.on_frame_received(32, 32, running=False, now=10.0)  # zero span
    assert state.fps == 0.0
    state = presenter.on_frame_received(32, 32, running=False, now=10.08)
    assert state.fps == pytest.approx((5) / 0.08, rel=1e-9)


# -- 4 Hz text throttle ------------------------------------------------------
def test_first_two_frames_emit_text_immediately() -> None:
    presenter = RunnerPresenter()
    first = presenter.on_frame_received(
        320, 256, running=True, running_flow_name="采样", now=100.0
    )
    second = presenter.on_frame_received(
        320, 256, running=True, running_flow_name="采样", now=100.005
    )
    assert "第 1 帧" in first.plot2d_title
    assert first.status_text is not None
    assert first.status_text.startswith("执行中：采样")
    assert "第 2 帧" in second.plot2d_title
    assert second.status_text is not None


def test_rapid_frames_within_throttle_window_suppress_relayout() -> None:
    presenter = RunnerPresenter()
    first = presenter.on_frame_received(320, 256, running=True, now=100.0)
    second = presenter.on_frame_received(320, 256, running=True, now=100.005)
    suppressed = presenter.on_frame_received(320, 256, running=True, now=100.02)
    also_suppressed = presenter.on_frame_received(320, 256, running=True, now=100.24)

    assert "第 1 帧" in first.plot2d_title
    assert "第 2 帧" in second.plot2d_title
    assert suppressed.frame_count == 3
    assert suppressed.status_text is None
    # No relayout: the throttled frame keeps the last emitted title text.
    assert suppressed.plot2d_title == second.plot2d_title
    assert also_suppressed.frame_count == 4
    assert also_suppressed.status_text is None
    assert also_suppressed.plot2d_title == suppressed.plot2d_title

    emitted_again = presenter.on_frame_received(320, 256, running=True, now=100.26)
    assert emitted_again.frame_count == 5
    assert "第 5 帧" in emitted_again.plot2d_title
    assert emitted_again.status_text is not None
    assert emitted_again.fps == pytest.approx(4 / (100.26 - 100.0), rel=1e-9)


def test_stream_state_transition_emits_text_immediately() -> None:
    presenter = RunnerPresenter()
    presenter.on_frame_received(320, 256, running=False, now=100.0)
    presenter.on_frame_received(320, 256, running=False, now=100.01)
    presenter.on_stream_stopped()
    assert presenter.current_state().stream_state == STREAM_STOPPED

    opened = presenter.on_stream_opened(now=101.0)
    assert opened.stream_state == STREAM_WAITING
    assert opened.plot2d_title == TITLE_OPENED

    transition = presenter.on_frame_received(320, 256, running=False, now=101.01)
    assert transition.stream_state == STREAM_STREAMING
    assert "第 1 帧" in transition.plot2d_title
    assert transition.status_text is not None
    assert transition.status_text.startswith("运行中")


def test_throttle_interval_constant_is_four_hz() -> None:
    assert TEXT_REFRESH_INTERVAL_S == pytest.approx(0.25)


# -- stream watchdog ---------------------------------------------------------
def test_watchdog_keeps_state_while_frames_keep_arriving() -> None:
    presenter = RunnerPresenter()
    presenter.on_frame_received(320, 256, running=False, now=100.0)
    assert presenter.check_watchdog(live_view_on=True, detector_on=True, now=100.5) is None
    assert presenter.current_state().stream_state == STREAM_STREAMING


def test_watchdog_reports_no_signal_after_timeout_when_detector_off() -> None:
    presenter = RunnerPresenter()
    presenter.on_frame_received(320, 256, running=False, now=100.0)

    state = presenter.check_watchdog(live_view_on=True, detector_on=False, now=100.0 + WATCHDOG_TIMEOUT_S + 0.01)

    assert state is not None
    assert state.stream_state == STREAM_NO_SIGNAL
    assert state.fps == 0.0
    assert state.plot2d_title == "FX3 实时图像（探测器未上电）"
    assert state.status_text == "实时取流已开 · 探测器未上电"


@pytest.mark.parametrize("detector_on", [True, None, "unknown"])
def test_watchdog_uses_generic_reason_for_unknown_power_state(detector_on) -> None:
    presenter = RunnerPresenter()
    presenter.on_frame_received(320, 256, running=False, now=50.0)
    state = presenter.check_watchdog(live_view_on=True, detector_on=detector_on, now=50.7)
    assert state is not None
    assert state.plot2d_title == "FX3 实时图像（等待出图 / 无信号）"
    assert state.status_text == "实时取流已开 · 等待出图 / 无信号"


def test_watchdog_treats_explicit_zero_as_powered_off() -> None:
    presenter = RunnerPresenter()
    presenter.on_frame_received(320, 256, running=False, now=10.0)
    state = presenter.check_watchdog(live_view_on=True, detector_on=0, now=10.7)
    assert state is not None
    assert state.plot2d_title.endswith("（探测器未上电）")


def test_watchdog_is_a_noop_when_live_view_is_off() -> None:
    presenter = RunnerPresenter()
    presenter.on_stream_opened(now=10.0)
    assert presenter.check_watchdog(live_view_on=False, now=20.0) is None
    assert presenter.current_state().stream_state == STREAM_WAITING


def test_watchdog_fires_only_once_per_transition() -> None:
    presenter = RunnerPresenter()
    presenter.on_stream_opened(now=10.0)
    first = presenter.check_watchdog(live_view_on=True, now=10.05)
    assert first is not None and first.stream_state == STREAM_NO_SIGNAL
    assert presenter.check_watchdog(live_view_on=True, now=10.5) is None
    assert presenter.check_watchdog(live_view_on=True, now=60.0) is None


def test_watchdog_title_updates_but_status_respects_error_hold() -> None:
    presenter = RunnerPresenter()
    presenter.record_status("失败：电源异常", error=True, now=100.0)
    presenter.on_frame_received(320, 256, running=True, now=100.1)
    state = presenter.check_watchdog(live_view_on=True, detector_on=False, now=101.0)
    assert state is not None
    assert state.stream_state == STREAM_NO_SIGNAL
    assert state.plot2d_title == "FX3 实时图像（探测器未上电）"
    assert state.status_text is None
    assert presenter.can_override_status(101.0) is False


# -- status hold -------------------------------------------------------------
def test_error_status_is_protected_for_six_seconds() -> None:
    presenter = RunnerPresenter()
    presenter.record_status("失败：采集超时", error=True, now=100.0)
    assert presenter.status_text == "失败：采集超时"
    assert presenter.status_is_error is True
    assert presenter.can_override_status(100.0) is False
    assert presenter.can_override_status(100.0 + ERROR_HOLD_S - 0.001) is False
    assert presenter.can_override_status(100.0 + ERROR_HOLD_S) is True


def test_non_error_hold_expires_exactly_at_its_deadline() -> None:
    presenter = RunnerPresenter()
    presenter.record_status("完成：流程（3 步）", hold_s=2.5, now=10.0)
    assert presenter.status_is_error is False
    assert presenter.can_override_status(12.499) is False
    assert presenter.can_override_status(12.5) is True


def test_plain_status_does_not_extend_an_active_hold() -> None:
    presenter = RunnerPresenter()
    presenter.record_status("完成：流程", hold_s=2.5, now=10.0)
    presenter.record_status("排队中：采样…", now=10.1)
    assert presenter.can_override_status(12.499) is False
    assert presenter.status_text == "排队中：采样…"


def test_live_frame_respects_error_hold_then_recovers() -> None:
    presenter = RunnerPresenter()
    presenter.record_status("失败：探测器未上电", error=True, now=100.0)

    during = presenter.on_frame_received(640, 512, running=False, now=102.0)
    assert during.status_text is None
    assert "第 1 帧" in during.plot2d_title  # titles still refresh

    after = presenter.on_frame_received(640, 512, running=False, now=106.0)
    assert after.status_text is not None
    assert after.status_text.startswith("运行中")


# -- stream lifecycle snapshots ---------------------------------------------
def test_initial_state_is_stopped_and_unopened() -> None:
    state = RunnerPresenter().current_state()
    assert state.stream_state == STREAM_STOPPED
    assert state.plot2d_title == TITLE_UNOPENED
    assert state.status_text is None
    assert (state.frame_count, state.fps, state.width, state.height) == (0, 0.0, 0, 0)


def test_stream_stopped_resets_counters_and_title() -> None:
    presenter = RunnerPresenter()
    presenter.on_frame_received(320, 256, running=False, now=1.0)
    presenter.on_frame_received(320, 256, running=False, now=1.02)
    state = presenter.on_stream_stopped()
    assert state.stream_state == STREAM_STOPPED
    assert state.frame_count == 0
    assert state.fps == 0.0
    assert state.plot2d_title == TITLE_STOPPED
    assert state.status_text is None
    # A following open waits for frames again and restarts the frame counter.
    opened = presenter.on_stream_opened(now=2.0)
    assert opened.stream_state == STREAM_WAITING
    assert opened.plot2d_title == TITLE_OPENED
    assert presenter.on_frame_received(320, 256, running=False, now=2.5).frame_count == 1


# -- exact trace scalar extraction -----------------------------------------
def test_scalar_sample_filters_non_scalar_and_non_finite_values() -> None:
    assert scalar_sample(1) == 1.0
    assert scalar_sample(2.5) == pytest.approx(2.5)
    assert scalar_sample(True) is None
    assert scalar_sample(False) is None
    assert scalar_sample(float("nan")) is None
    assert scalar_sample(float("inf")) is None
    assert scalar_sample(None) is None
    assert scalar_sample("1.5") is None
    assert scalar_sample([1.0, 2.0]) is None
    assert scalar_sample(()) is None
    assert scalar_sample({"value": 1.0}) is None


def test_scalar_sample_handles_numpy_scalars_and_arrays() -> None:
    np = pytest.importorskip("numpy")
    assert scalar_sample(np.float32(1.25)) == pytest.approx(1.25)
    assert scalar_sample(np.array(3.5)) == pytest.approx(3.5)
    assert scalar_sample(np.array([1.0, 2.0])) is None
    assert scalar_sample(np.array([[1.0, 2.0]])) is None


def test_variable_candidates_normalises_binding_prefixes() -> None:
    assert variable_candidates("vars.detector_voltage") == ("vars.detector_voltage", "detector_voltage")
    assert variable_candidates("detector_voltage") == ("detector_voltage",)
    assert variable_candidates("$dmm_value") == ("$dmm_value", "dmm_value")
    assert variable_candidates("ctx.a.b")[0] == "ctx.a.b"
    assert "b" in variable_candidates("ctx.a.b")
    assert variable_candidates("  ") == ()


def test_extract_new_scalars_maps_outputs_to_bound_widgets() -> None:
    presenter = RunnerPresenter()
    nodes = {"n_power": power_read_node(), "n_dmm": dmm_read_node()}
    bound = {
        "w_volt": "vars.detector_voltage",
        "w_cur": "detector_current",
        "w_dmm": "$dmm_value",
    }
    trace = [
        make_trace_item(
            "n_power", {"voltage_v": 12.0, "current_a": 0.5, "output_enabled": True}
        )
    ]
    samples = presenter.extract_new_scalars(trace, nodes, bound)
    assert samples == {"w_volt": [12.0], "w_cur": [0.5]}


def test_extract_new_scalars_incremental_polls_are_exact_and_duplicate_free() -> None:
    presenter = RunnerPresenter()
    nodes = {"n_power": power_read_node(), "n_dmm": dmm_read_node()}
    bound = {"w_volt": "detector_voltage", "w_dmm": "dmm_value"}
    trace: list[ExecutionTraceItem] = []
    collected: dict[str, list[float]] = {"w_volt": [], "w_dmm": []}

    def poll() -> dict[str, list[float]]:
        samples = presenter.extract_new_scalars(trace, nodes, bound)
        for widget_id, values in samples.items():
            collected[widget_id].extend(values)
        return samples

    assert poll() == {}

    trace.append(make_trace_item("n_power", {"voltage_v": 11.9}))
    trace.append(make_trace_item("n_dmm", {"value": 3.3}))
    assert poll() == {"w_volt": [11.9], "w_dmm": [3.3]}

    # Same trace polled again: nothing is re-consumed.
    assert poll() == {}
    assert poll() == {}

    trace.append(make_trace_item("n_power", {"voltage_v": 12.0}))
    trace.append(make_trace_item("n_power", {"voltage_v": float("nan")}))
    trace.append(make_trace_item("n_dmm", {"value": True}))
    trace.append(make_trace_item("n_power", {"voltage_v": 12.1}))
    assert poll() == {"w_volt": [12.0, 12.1]}

    assert collected == {"w_volt": [11.9, 12.0, 12.1], "w_dmm": [3.3]}


def test_extract_new_scalars_ignores_sequences_unknown_nodes_and_empty_outputs() -> None:
    presenter = RunnerPresenter()
    nodes = {"n_power": power_read_node(), "n_noise": make_node("n_noise", "delay.sleep")}
    bound = {"w_volt": "detector_voltage", "w_noise": "noise"}
    trace = [
        make_trace_item("n_missing", {"voltage_v": 1.0}),
        make_trace_item("n_noise", {"noise": 1.0}),
        make_trace_item("n_power", {"voltage_v": [1.0, 2.0, 3.0]}),
        make_trace_item("n_power", {}),
        make_trace_item("n_power", {"voltage_v": float("inf")}),
    ]
    assert presenter.extract_new_scalars(trace, nodes, bound) == {}
    assert presenter.extract_new_scalars([], nodes, bound) == {}


def test_extract_new_scalars_one_sample_per_widget_per_step() -> None:
    presenter = RunnerPresenter()
    node = make_node(
        "n_multi",
        "power.read",
        params={"_output_to_vars": {"voltage_v": "value", "current_a": "value"}},
    )
    bound = {"w_value": "value"}
    trace = [make_trace_item("n_multi", {"voltage_v": 1.0, "current_a": 9.0})]
    samples = presenter.extract_new_scalars(trace, {"n_multi": node}, bound)
    # Two output ports bound to the same variable collapse to exactly one point per step
    # (the later mapping wins), never two samples for the same widget.
    assert samples == {"w_value": [9.0]}


def test_reset_trace_cursor_replays_the_whole_trace() -> None:
    presenter = RunnerPresenter()
    nodes = {"n_power": power_read_node()}
    bound = {"w_volt": "detector_voltage"}
    trace = [
        make_trace_item("n_power", {"voltage_v": 12.0}),
        make_trace_item("n_power", {"voltage_v": 12.5}),
    ]
    assert presenter.extract_new_scalars(trace, nodes, bound) == {"w_volt": [12.0, 12.5]}
    assert presenter.extract_new_scalars(trace, nodes, bound) == {}
    presenter.reset_trace_cursor()
    assert presenter.extract_new_scalars(trace, nodes, bound) == {"w_volt": [12.0, 12.5]}


def test_extract_new_scalars_tolerates_a_replaced_shorter_trace() -> None:
    presenter = RunnerPresenter()
    nodes = {"n_power": power_read_node()}
    bound = {"w_volt": "detector_voltage"}
    long_trace = [
        make_trace_item("n_power", {"voltage_v": 1.0}),
        make_trace_item("n_power", {"voltage_v": 2.0}),
        make_trace_item("n_power", {"voltage_v": 3.0}),
    ]
    assert presenter.extract_new_scalars(long_trace, nodes, bound) == {"w_volt": [1.0, 2.0, 3.0]}

    shorter = [make_trace_item("n_power", {"voltage_v": 9.0})]
    assert presenter.extract_new_scalars(shorter, nodes, bound) == {}
    shorter.append(make_trace_item("n_power", {"voltage_v": 9.5}))
    assert presenter.extract_new_scalars(shorter, nodes, bound) == {"w_volt": [9.5]}
