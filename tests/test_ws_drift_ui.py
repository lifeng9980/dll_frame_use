"""Offscreen regression for the drift/flicker long-run UI entries.

Covers the three UI contracts the drift-flicker example depends on:

* ``props.drift_action`` pause / resume / stop operate on the **live** ``RunContext``
  cooperative pause (the same ``ctx.wait_while_paused()`` boundary the drift sampling
  nodes honour), never on a queued flow that could only run after the long run ended;
* ``props.drift_action = note`` appends operator notes to ``drift_notes`` (export input);
* ``recipe_polarity`` + ``recipe_polarity_locked`` pin the single pixel-invert owner and
  keep the switch disabled until the recipe is cleared (unknown tokens stay locked).

No hardware, no station profile, no visible window: everything runs offscreen with the
simulated session and a temporary in-memory project script.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLineEdit

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ParamSpec,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
)
from ir_test_runner.engine import RunnerState
from ir_test_runner.ws_runner_window import (
    DRIFT_ACTIONS,
    WsRunnerWindow,
    recipe_polarity,
)

PAUSE_SCRIPT = '''
"""Test probe: one long-run slot loop honouring the cooperative pause boundary."""

def run(ctx, inputs, params):
    ctx.set_var("drift_state", "running")
    ctx.set_var("drift_budget_s", 60)
    for slot in range(400):
        # The real drift sampling node pauses here, between device operations.
        if not ctx.wait_while_paused():
            return {"cancelled": True}
        ctx.set_var("drift_state", "running")
        ctx.set_var("drift_slot_index", slot)
        ctx.set_var("drift_elapsed_s", float(slot) * 0.1)
        if not ctx.wait_ms(10):
            return {"cancelled": True}
    ctx.set_var("drift_state", "finished")
    return {"finished": True}
'''


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _wait_until(predicate, *, timeout_s: float = 10.0, message: str) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(message)


def _slot_project() -> ProjectSpec:
    return ProjectSpec(
        project_id="proj_drift_ui",
        name="漂移长测 UI",
        parameters=[
            ParamSpec(id="p_note", name="long_run_note", type="str", default=""),
            ParamSpec(id="p_pol", name="recipe_polarity", type="str", default="normal"),
            ParamSpec(id="p_lock", name="recipe_polarity_locked", type="bool", default=False),
        ],
        pages=[
            PageSpec(
                id="page_long",
                title="长测监控",
                widgets=[
                    WidgetSpec(
                        id="w_note",
                        kind="text_input",
                        title="备注",
                        x=16,
                        y=16,
                        w=320,
                        h=36,
                        bind={"param_id": "p_note"},
                        props={"drift_note_input": True},
                    ),
                    WidgetSpec(
                        id="w_btn_pause",
                        kind="button",
                        title="暂停",
                        x=16,
                        y=64,
                        w=120,
                        h=40,
                        props={"drift_action": "pause"},
                    ),
                    WidgetSpec(
                        id="w_btn_resume",
                        kind="button",
                        title="继续",
                        x=144,
                        y=64,
                        w=120,
                        h=40,
                        props={"drift_action": "resume"},
                    ),
                    WidgetSpec(
                        id="w_btn_stop",
                        kind="button",
                        title="停止",
                        x=272,
                        y=64,
                        w=120,
                        h=40,
                        props={"drift_action": "stop"},
                    ),
                    WidgetSpec(
                        id="w_btn_note",
                        kind="button",
                        title="记录备注",
                        x=400,
                        y=64,
                        w=120,
                        h=40,
                        props={"drift_action": "note", "drift_note_source": "w_note"},
                    ),
                ],
            )
        ],
        flows=[
            FlowSpec(
                id="flow_long",
                name="长测采样",
                nodes=[
                    FlowNodeSpec(
                        id="n_long_probe",
                        module_id="script.python",
                        name="长测槽循环",
                        params={"script_id": "scr_pause_probe"},
                    )
                ],
            )
        ],
        scripts=[
            ScriptSpec(
                id="scr_pause_probe",
                name="长测探针",
                path="scripts/pause_probe.py",
                content=PAUSE_SCRIPT,
            )
        ],
    )


def _widget_record(window: WsRunnerWindow, widget_id: str):
    return next(record for record in window.bound_widgets if record.spec.id == widget_id)


def _click(window: WsRunnerWindow, widget_id: str) -> None:
    _widget_record(window, widget_id).widget.click()


def test_drift_actions_are_declared() -> None:
    assert DRIFT_ACTIONS == ("pause", "resume", "stop", "note")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("inverted", True),
        ("INVERT", True),
        ("反转", True),
        ("normal", False),
        ("raw", False),
        ("正相", False),
        (True, True),
        (False, False),
    ],
)
def test_recipe_polarity_tokens(value, expected) -> None:
    assert recipe_polarity(value) is expected


def test_recipe_polarity_token_is_unknown() -> None:
    assert recipe_polarity("polarity-2") is None
    assert recipe_polarity(None) is None


def test_pause_resume_stop_and_note_act_on_the_live_long_run_context() -> None:
    app = _app()
    window = WsRunnerWindow(_slot_project(), simulation=True)
    try:
        window.show()
        app.processEvents()

        _click(window, "w_btn_pause")  # nothing running: a hint, never a crash/queue
        assert "未在运行" in window.status_label.toolTip()

        window.run_flow("flow_long")
        _wait_until(
            lambda: window._ctx is not None
            and isinstance(window._ctx.get_var("drift_slot_index"), int)
            and window._ctx.get_var("drift_slot_index") >= 2,
            message="长测流程未开始推进槽位",
        )
        ctx = window._ctx
        assert ctx is not None

        # --- pause: requested immediately, active only at the next safe boundary
        _click(window, "w_btn_pause")
        assert ctx.pause_state().requested is True
        _wait_until(lambda: ctx.is_paused, message="槽循环未在安全边界进入暂停")
        window._poll_live_values()
        app.processEvents()
        assert "长测已暂停" in window.status_label.toolTip()
        paused_slot = ctx.get_var("drift_slot_index")

        # a second pause is idempotent (never stacks / never resumes)
        _click(window, "w_btn_pause")
        assert ctx.pause_state().requested is True

        # --- note: appended to drift_notes (the CSV/HTML export input)
        note_edit = _widget_record(window, "w_note").widget
        assert isinstance(note_edit, QLineEdit)
        note_edit.setText("第 3 槽像元闪烁，记录待复核")
        # Regression: the 100 ms poll must not wipe an operator-edited input with the
        # stale run-start parameter value.
        window._poll_live_values()
        window._poll_live_values()
        assert note_edit.text() == "第 3 槽像元闪烁，记录待复核"
        _click(window, "w_btn_note")
        notes = ctx.get_var("drift_note_requests")
        assert isinstance(notes, list) and notes, "备注未写入 drift_note_requests"
        assert notes[-1]["text"] == "第 3 槽像元闪烁，记录待复核"
        assert notes[-1]["elapsed_s"] is not None

        # --- resume: keeps the same run alive
        _click(window, "w_btn_resume")
        assert ctx.pause_state().requested is False
        _wait_until(
            lambda: ctx.get_var("drift_slot_index") > paused_slot,
            message="继续后槽位未推进",
        )

        # --- stop: cooperative cancel; the run ends CANCELLED, no fabricated completion
        _click(window, "w_btn_stop")
        assert ctx.get_var("drift_state") in (None, "running", "stopped")
        assert window.wait_for_idle(10000), "停止后流程未结束"
        report = window.last_report
        assert report is not None
        assert report.state == RunnerState.CANCELLED, (report.state, report.error)
    finally:
        window.close()
        app.processEvents()


def test_recipe_polarity_lock_pins_and_unlocks_the_switch() -> None:
    app = _app()
    window = WsRunnerWindow(_slot_project(), simulation=True)
    try:
        check = window.pixel_invert_check
        assert check.isEnabled() is True
        assert window.session.pixels_inverted is True  # station/session default (no recipe lock)

        window._apply_values(
            {"recipe_polarity": "normal", "recipe_polarity_locked": True}
        )
        assert check.isEnabled() is False
        assert check.isChecked() is False
        assert window.session.pixels_inverted is False
        assert "配方已锁定" in check.toolTip()

        # an unknown token keeps the switch locked (fail-safe, never guesses a polarity)
        window._apply_values(
            {"recipe_polarity": "polarity-2", "recipe_polarity_locked": True}
        )
        assert check.isEnabled() is False
        assert "无法解析" in check.toolTip()

        # clearing the recipe releases the lock; the run lock is a separate concern
        window._apply_values({"recipe_polarity_locked": False})
        assert check.isEnabled() is True
        assert "配方已锁定" not in check.toolTip()
    finally:
        window.close()
        app.processEvents()


def test_bad_station_profile_keeps_the_previous_session(tmp_path) -> None:
    """Strict real mode raises on a bad profile; the window must keep the live session."""
    app = _app()
    window = WsRunnerWindow(_slot_project(), simulation=True)
    try:
        previous = window.session
        window.set_station_path(tmp_path / "missing_station.json")
        assert window.session is previous, "坏工位配置不得替换/销毁当前会话"
        assert "工位配置加载失败" in window.status_label.toolTip()
        assert window.session.load_error in (None, "")
    finally:
        window.close()
        app.processEvents()
