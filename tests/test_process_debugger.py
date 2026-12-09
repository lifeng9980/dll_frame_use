"""Tests for the Wave-3 interactive step/breakpoint debugger.

Covered here:

* ``ir_test_runner.debug_controller`` is **zero Qt** (AST + subprocess proof) and its
  breakpoint / single-step / cancel protocol never wedges a worker thread;
* ``ProcessDebugDlg`` (``流程调试``) renders the nested flow step tree, edits breakpoints
  through the context menu, mirrors worker-thread callbacks onto the GUI thread via Qt
  signals, formats the ``变量 | 类型 | 值`` table (including NumPy shapes) and drives the
  controller from ``单步调试模式`` / ``下一步`` / ``继续运行``.

Everything runs offscreen: no hardware, no visible window, no station profile.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import FlowNodeSpec, FlowSpec, ProjectSpec
from ir_test_runner.debug_controller import (
    PAUSE_BREAKPOINT,
    PAUSE_SINGLE_STEP,
    STATE_EXECUTING,
    STATE_FAILED,
    STATE_PENDING,
    STATE_SKIPPED,
    STATE_SUCCEEDED,
    DebugController,
    normalize_state,
)
from ir_test_runner.ws_runner_dialogs import (
    DEBUG_BREAKPOINT_PREFIX,
    DEBUG_MENU_ADD_BREAKPOINT,
    DEBUG_MENU_REMOVE_BREAKPOINT,
    DEBUG_STEP_HEADERS,
    DEBUG_VAR_HEADERS,
    ProcessDebugDlg,
    format_debug_value,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTROLLER_PATH = REPO_ROOT / "src" / "ir_test_runner" / "debug_controller.py"


# --------------------------------------------------------------------------- helpers
def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _pump(app: QApplication, predicate, timeout_s: float = 5.0) -> bool:
    """Process Qt events until ``predicate()`` is true (offscreen-safe waiting)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _node(node_id: str, module_id: str, name: str, children: list[FlowNodeSpec] | None = None) -> FlowNodeSpec:
    return FlowNodeSpec(id=node_id, module_id=module_id, name=name, children=list(children or []))


def _debug_project() -> ProjectSpec:
    """Two flows; the first has a nested container node with one child."""
    return ProjectSpec(
        project_id="proj_process_debug",
        name="流程调试测试工程",
        flows=[
            FlowSpec(
                id="flow_room_check",
                name="产测准备",
                nodes=[
                    _node("n_prepare", "flow.manual_gate", "人工确认"),
                    _node(
                        "n_capture",
                        "capture.acquire_batch",
                        "采集",
                        [_node("n_child_stats", "analysis.frame_stats", "帧统计")],
                    ),
                    _node("n_report", "file.export_fpa_report", "导出报告"),
                ],
            ),
            FlowSpec(
                id="flow_kb_nuc",
                name="Kb/NUC 标定",
                nodes=[_node("n_nuc", "analysis.kb_nuc", "Kb/NUC 计算")],
            ),
        ],
        subflows=[],
    )


def _run_worker(
    controller: DebugController,
    nodes: list[FlowNodeSpec],
    *,
    flow_id: str = "flow_room_check",
    result: dict | None = None,
) -> dict:
    """Mimic the runner worker: ``on_before_node`` gate, then ``on_after_node`` report."""
    outcome = result if result is not None else {}
    executed: list[str] = []
    outcome["executed"] = executed
    outcome["aborted"] = False
    for node in nodes:
        snapshot = {"step": node.id, "image": np.zeros((4, 5), dtype=np.uint16)}
        if not controller.on_before_node(flow_id, node.id, node.name, snapshot):
            outcome["aborted"] = True
            return outcome
        executed.append(node.id)
        controller.on_after_node(flow_id, node.id, "成功", {**snapshot, "done": node.id})
    return outcome


def _start_worker(
    controller: DebugController,
    nodes: list[FlowNodeSpec],
    *,
    flow_id: str = "flow_room_check",
) -> tuple[threading.Thread, dict]:
    outcome: dict = {}
    thread = threading.Thread(
        target=_run_worker,
        args=(controller, nodes),
        kwargs={"flow_id": flow_id, "result": outcome},
        daemon=True,
    )
    thread.start()
    return thread, outcome


# --------------------------------------------------------------------------- zero Qt
def test_debug_controller_has_no_qt_imports_by_ast() -> None:
    tree = ast.parse(CONTROLLER_PATH.read_text(encoding="utf-8"))
    banned = ("PySide6", "silx", "PyQt", "ir_test_designer.gui", "ir_test_runner.ws_runner")
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            offenders.extend(alias.name for alias in node.names if alias.name.startswith(banned))
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith(banned):
                offenders.append(node.module)
    assert offenders == [], f"debug_controller.py 不得导入 Qt/GUI: {offenders}"


def test_debug_controller_import_is_zero_qt() -> None:
    code = (
        "import sys, ir_test_runner.debug_controller as dc; "
        "bad = [m for m in sys.modules if m.startswith(('PySide6', 'silx', 'ir_test_designer.gui'))]; "
        "assert not bad, bad; "
        "c = dc.DebugController(); c.add_breakpoint('n1'); "
        "assert c.has_breakpoint('n1') and c.list_breakpoints() == {'n1'}"
    )
    env = dict(os.environ)
    env.pop("QT_QPA_PLATFORM", None)
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(REPO_ROOT),
        env=env,
    )
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------- controller
def test_breakpoint_crud_and_single_step_property() -> None:
    controller = DebugController()
    assert controller.single_step is False
    controller.set_single_step(True)
    assert controller.single_step is True
    controller.single_step = False  # property setter
    assert controller.single_step is False

    assert controller.list_breakpoints() == set()
    controller.add_breakpoint("n_a")
    controller.add_breakpoint("n_a")  # idempotent
    controller.add_breakpoint("   ")  # ignored
    assert controller.list_breakpoints() == {"n_a"}
    assert controller.has_breakpoint("n_a") is True
    assert controller.toggle_breakpoint("n_a") is False
    assert controller.has_breakpoint("n_a") is False
    assert controller.toggle_breakpoint("n_b") is True
    controller.remove_breakpoint("n_b")
    controller.remove_breakpoint("never_set")  # safe
    controller.add_breakpoint("n_c")
    controller.clear_breakpoints()
    assert controller.list_breakpoints() == set()


def test_controller_breakpoint_step_then_continue_to_completion() -> None:
    controller = DebugController()
    nodes = _debug_project().flows[0].nodes
    controller.add_breakpoint("n_prepare")
    controller.set_single_step(True)

    events: list[tuple[str, dict]] = []
    controller.add_listener(lambda kind, payload: events.append((kind, dict(payload))))

    thread, outcome = _start_worker(controller, nodes)
    try:
        assert controller.wait_until_paused(10), "worker 未在断点处暂停"
        assert controller.is_paused is True
        assert controller.pause_reason == PAUSE_BREAKPOINT
        assert controller.current_node_id == "n_prepare"
        assert controller.current_node_name == "人工确认"
        assert outcome["executed"] == []
        # 执行中 must be reported before the pause.
        assert any(
            kind == "state" and payload["node_id"] == "n_prepare" and payload["state"] == STATE_EXECUTING
            for kind, payload in events
        )
        assert any(kind == "paused" and payload["paused"] and payload["reason"] == PAUSE_BREAKPOINT for kind, payload in events)

        # 下一步 releases exactly one node; single-step pauses again before the next one.
        assert controller.step_next() is True
        assert controller.wait_until_paused(10), "单步未在下一节点暂停"
        assert controller.single_step is True, "step_next 不得关闭单步模式"
        assert controller.pause_reason == PAUSE_SINGLE_STEP
        assert controller.current_node_id == "n_capture"
        assert outcome["executed"] == ["n_prepare"]

        # 继续运行 turns single-step off and runs the rest to completion.
        assert controller.continue_run() is True
        thread.join(10)
        assert not thread.is_alive(), "continue_run 后 worker 仍未结束"
    finally:
        if thread.is_alive():
            controller.cancel()
            thread.join(5)

    assert outcome["aborted"] is False
    assert outcome["executed"] == ["n_prepare", "n_capture", "n_report"]
    assert controller.is_paused is False
    assert controller.single_step is False
    assert any(
        kind == "state" and payload["node_id"] == "n_report" and payload["state"] == STATE_SUCCEEDED
        for kind, payload in events
    )


def test_cancel_unblocks_paused_worker_without_deadlock() -> None:
    controller = DebugController()
    controller.add_breakpoint("n_first")
    events: list[tuple[str, dict]] = []
    controller.add_listener(lambda kind, payload: events.append((kind, dict(payload))))

    thread, outcome = _start_worker(controller, [_node("n_first", "m1", "第一步"), _node("n_second", "m2", "第二步")])
    try:
        assert controller.wait_until_paused(10)
        assert controller.is_paused is True
        assert outcome["executed"] == []

        controller.cancel()
        thread.join(5)
        assert not thread.is_alive(), "cancel 未能释放阻塞的 worker（死锁）"
    finally:
        if thread.is_alive():  # pragma: no cover - only on a real deadlock
            controller.cancel()
            thread.join(5)

    assert controller.is_cancelled is True
    assert outcome["aborted"] is True
    assert outcome["executed"] == []
    assert controller.is_paused is False
    # Nothing is reported as 成功 because the node never ran.
    assert not any(kind == "state" and payload["state"] == STATE_SUCCEEDED for kind, payload in events)

    # A cancelled controller refuses new nodes immediately (no pause, no blocking).
    started = time.monotonic()
    assert controller.on_before_node("flow", "n_first", "第一步", {}) is False
    assert time.monotonic() - started < 1.0

    # reset() clears cancellation but keeps breakpoints and single-step mode.
    controller.set_single_step(True)
    controller.reset()
    assert controller.is_cancelled is False
    assert controller.is_paused is False
    assert controller.single_step is True
    assert controller.list_breakpoints() == {"n_first"}


def test_listener_errors_never_wedge_the_worker() -> None:
    controller = DebugController()

    def _boom(_kind: str, _payload: dict) -> None:
        raise RuntimeError("listener 故意抛错")

    controller.add_listener(_boom)
    assert controller.on_before_node("flow", "n1", "第一步", {"a": 1}) is True
    controller.on_after_node("flow", "n1", "success", {"a": 2})
    assert controller.current_vars == {"a": 2}
    controller.remove_listener(_boom)
    assert controller.listener_count() == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("success", STATE_SUCCEEDED),
        ("FAILED", STATE_FAILED),
        ("skipped", STATE_SKIPPED),
        ("running", STATE_EXECUTING),
        ("", STATE_PENDING),
        ("成功", STATE_SUCCEEDED),
        ("不执行", STATE_SKIPPED),
        ("自定义状态", "自定义状态"),
    ),
)
def test_normalize_state_aliases(raw: str, expected: str) -> None:
    assert normalize_state(raw) == expected


# --------------------------------------------------------------------------- dialog
def test_process_debug_dlg_builds_flow_tabs_and_nested_tree() -> None:
    _app()
    project = _debug_project()
    controller = DebugController()
    dialog = ProcessDebugDlg(project, controller)
    try:
        assert dialog.objectName() == "ProcessDebugDlg"
        assert dialog.windowTitle() == "流程调试"
        assert dialog.minimumSize().width() == 760
        assert dialog.minimumSize().height() == 480

        assert dialog.flow_tabs.count() == len(project.flows)
        assert [dialog.flow_tabs.tabText(index) for index in range(dialog.flow_tabs.count())] == ["产测准备", "Kb/NUC 标定"]
        assert dialog.single_step_check.text() == "单步调试模式"
        assert dialog.next_step_btn.text() == "下一步"
        assert dialog.continue_btn.text() == "继续运行"

        tree = dialog.flow_tree_for("flow_room_check")
        assert tree is not None
        assert tree.columnCount() == len(DEBUG_STEP_HEADERS) == 2
        assert [tree.headerItem().text(index) for index in range(2)] == ["步骤", "状态"]
        assert tree.topLevelItemCount() == 3
        assert tree.topLevelItem(0).text(0) == "人工确认"
        assert tree.topLevelItem(0).text(1) == STATE_PENDING

        capture = tree.topLevelItem(1)
        assert capture.text(0) == "采集"
        assert capture.childCount() == 1
        assert capture.child(0).text(0) == "帧统计"
        assert capture.child(0).text(1) == STATE_PENDING

        assert set(dialog.node_ids()) == {"n_prepare", "n_capture", "n_child_stats", "n_report", "n_nuc"}
        assert dialog.var_table.columnCount() == len(DEBUG_VAR_HEADERS) == 3
        assert [dialog.var_table.horizontalHeaderItem(i).text() for i in range(3)] == ["变量", "类型", "值"]
        assert dialog.var_table.rowCount() == 0
    finally:
        dialog.close()


def test_process_debug_dlg_toggles_breakpoints_via_helper_and_menu() -> None:
    _app()
    controller = DebugController()
    dialog = ProcessDebugDlg(_debug_project(), controller)
    try:
        # helper toggle
        assert dialog.toggle_breakpoint("n_child_stats") is True
        assert controller.has_breakpoint("n_child_stats") is True
        assert dialog.is_breakpoint_marked("n_child_stats") is True
        assert dialog.item_for("n_child_stats").text(0) == f"{DEBUG_BREAKPOINT_PREFIX}帧统计"
        assert dialog.toggle_breakpoint("n_child_stats") is False
        assert dialog.is_breakpoint_marked("n_child_stats") is False
        assert dialog.item_for("n_child_stats").text(0) == "帧统计"

        # context menu (built without popping a modal menu on the offscreen desktop)
        menu = dialog.build_context_menu("n_capture", dialog.flow_tabs)
        actions = {action.text(): action for action in menu.actions()}
        assert set(actions) == {DEBUG_MENU_ADD_BREAKPOINT, DEBUG_MENU_REMOVE_BREAKPOINT}
        assert actions[DEBUG_MENU_ADD_BREAKPOINT].isEnabled() is True
        assert actions[DEBUG_MENU_REMOVE_BREAKPOINT].isEnabled() is False

        actions[DEBUG_MENU_ADD_BREAKPOINT].trigger()
        assert controller.has_breakpoint("n_capture") is True
        assert dialog.is_breakpoint_marked("n_capture") is True

        menu2 = dialog.build_context_menu("n_capture", dialog.flow_tabs)
        actions2 = {action.text(): action for action in menu2.actions()}
        assert actions2[DEBUG_MENU_ADD_BREAKPOINT].isEnabled() is False
        assert actions2[DEBUG_MENU_REMOVE_BREAKPOINT].isEnabled() is True
        actions2[DEBUG_MENU_REMOVE_BREAKPOINT].trigger()
        assert controller.has_breakpoint("n_capture") is False
        assert dialog.is_breakpoint_marked("n_capture") is False

        # an unknown node id is a no-op (never raises)
        assert dialog.toggle_breakpoint("does_not_exist") is False
        assert dialog.set_node_state("does_not_exist", STATE_SUCCEEDED) is False
    finally:
        dialog.close()


def test_process_debug_dlg_receives_worker_thread_updates() -> None:
    app = _app()
    project = _debug_project()
    controller = DebugController()
    dialog = ProcessDebugDlg(project, controller)
    nodes = project.flows[0].nodes
    assert dialog.toggle_breakpoint("n_prepare") is True
    assert dialog.is_breakpoint_marked("n_prepare") is True
    thread, outcome = _start_worker(controller, nodes)
    try:
        assert controller.wait_until_paused(10), "worker 未在断点处暂停"
        assert _pump(app, lambda: dialog.node_state("n_prepare") == STATE_EXECUTING), dialog.node_state("n_prepare")
        assert _pump(app, lambda: dialog.status_label.text() == PAUSE_BREAKPOINT), dialog.status_label.text()

        # live variable table (worker thread -> Qt queued signal)
        assert _pump(app, lambda: dialog.var_table.rowCount() >= 2), dialog.var_rows
        rows = {row[0]: row for row in dialog.var_rows}
        assert rows["step"] == ("step", "string", "n_prepare")
        assert rows["image"][0] == "image"
        assert rows["image"][1] == "ndarray"
        assert rows["image"][2] == "shape=(4, 5) dtype=uint16"

        # 下一步 from the dialog releases the controller and the run completes.
        dialog.next_step_btn.click()
        thread.join(10)
        assert not thread.is_alive()
        assert outcome["executed"] == ["n_prepare", "n_capture", "n_report"]
        assert _pump(app, lambda: dialog.node_state("n_report") == STATE_SUCCEEDED), dialog.node_state("n_report")
        assert dialog.is_breakpoint_marked("n_prepare") is True
    finally:
        if thread.is_alive():  # pragma: no cover - only on a real deadlock
            controller.cancel()
            thread.join(5)
        dialog.close()


def test_process_debug_dlg_single_step_and_continue_buttons() -> None:
    app = _app()
    project = _debug_project()
    controller = DebugController()
    dialog = ProcessDebugDlg(project, controller)
    nodes = project.flows[1].nodes + [_node("n_extra", "m2", "附加步骤")]
    # Arm single-step *before* the worker starts so the very first node pauses.
    dialog.single_step_check.setChecked(True)
    assert controller.single_step is True
    thread, outcome = _start_worker(controller, nodes, flow_id="flow_kb_nuc")
    try:
        assert _pump(app, lambda: controller.wait_until_paused(0.0)), "单步模式未暂停"

        assert controller.pause_reason == PAUSE_SINGLE_STEP
        assert _pump(app, lambda: dialog.status_label.text() == PAUSE_SINGLE_STEP), dialog.status_label.text()
        assert outcome["executed"] == []

        # 下一步 advances exactly one node and pauses again.
        dialog.next_step_btn.click()
        assert _pump(app, lambda: outcome["executed"] == ["n_nuc"]), outcome["executed"]
        assert _pump(app, lambda: controller.is_paused and controller.current_node_id == "n_extra")
        assert _pump(app, lambda: dialog.node_state("n_nuc") == STATE_SUCCEEDED), dialog.node_state("n_nuc")

        # 继续运行 disables single-step (mirrored on the checkbox) and finishes the run.
        dialog.continue_btn.click()
        thread.join(10)
        assert not thread.is_alive()
        assert controller.single_step is False
        assert dialog.single_step_check.isChecked() is False
        assert outcome["executed"] == ["n_nuc", "n_extra"]
    finally:
        if thread.is_alive():  # pragma: no cover - only on a real deadlock
            controller.cancel()
            thread.join(5)
        dialog.close()


def test_process_debug_dlg_close_releases_paused_worker() -> None:
    _app()
    project = _debug_project()
    controller = DebugController()
    dialog = ProcessDebugDlg(project, controller)
    controller.set_single_step(True)
    thread, outcome = _start_worker(controller, project.flows[0].nodes)
    try:
        assert controller.wait_until_paused(10), "worker 未在单步模式下暂停"
        assert controller.is_paused is True

        dialog.close()  # closing the panel must never wedge the worker
        thread.join(10)
        assert not thread.is_alive(), "关闭调试面板后 worker 仍被阻塞（死锁）"
        assert outcome["aborted"] is False
        assert outcome["executed"] == ["n_prepare", "n_capture", "n_report"]
        assert controller.listener_count() == 0
    finally:
        if thread.is_alive():  # pragma: no cover - only on a real deadlock
            controller.cancel()
            thread.join(5)
        dialog.close()


def test_process_debug_dlg_var_table_formatting_and_detach() -> None:
    _app()
    controller = DebugController()
    dialog = ProcessDebugDlg(_debug_project(), controller)
    try:
        rows = dialog.update_vars(
            {
                "count": 42,
                "ratio": 0.5,
                "name": "通道 A",
                "enabled": True,
                "frame": np.zeros((64, 80), dtype=np.float32),
                "empty": None,
            }
        )
        assert [row[0] for row in rows] == sorted(["count", "ratio", "name", "enabled", "frame", "empty"], key=str.lower)
        assert dialog.var_row_for("count") == ("count", "int", "42")
        assert dialog.var_row_for("ratio") == ("ratio", "float", "0.5")
        assert dialog.var_row_for("name") == ("name", "string", "通道 A")
        assert dialog.var_row_for("enabled") == ("enabled", "bool", "True")
        assert dialog.var_row_for("frame") == ("frame", "ndarray", "shape=(64, 80) dtype=float32")
        assert dialog.var_row_for("empty") == ("empty", "none", "None")
        assert dialog.var_table.rowCount() == 6
        assert dialog.var_table.item(0, 0) is not None

        assert format_debug_value(np.int64(7)) == ("int", "7")
        assert format_debug_value(np.float32(0.25)) == ("float", "0.25")
        assert format_debug_value(np.bool_(True)) == ("bool", "True")
        assert format_debug_value("x" * 400)[1].endswith("…")

        assert controller.listener_count() == 1
        dialog.close()
        assert controller.listener_count() == 0, "关闭对话框必须注销 worker 回调"
    finally:
        dialog.close()
