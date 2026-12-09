"""Zero-Qt ``InputCommitGuard`` unit tests + runner-window integration (offscreen).

The guard was extracted out of ``WsRunnerWindow`` so the operator-commit policy (canvas
epoch, teardown/apply nesting, per-widget dirty keys) is testable as plain Python.  The
first two tests below prove the module really is Qt-free (AST + fresh subprocess), the
rest exercise the state machine directly, and the last one drives a real
``WsRunnerWindow`` through project / station / close lifecycle changes.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from ir_test_runner.input_commit_guard import InputCommitGuard


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "src" / "ir_test_runner" / "input_commit_guard.py"

#: Modules a zero-Qt state machine must never pull in (directly or transitively).
FORBIDDEN_ROOTS = (
    "PySide6",
    "PyQt5",
    "PyQt6",
    "silx",
    "matplotlib",
    "numpy",
    "ir_test_designer",
    "ir_test_runner",
)

#: At runtime the guard's own parent package is of course imported; nothing heavier may be.
FORBIDDEN_RUNTIME = (
    "PySide6",
    "PyQt5",
    "PyQt6",
    "silx",
    "matplotlib",
    "numpy",
    "ir_test_designer",
    "ir_test_runner.ws_runner_window",
    "ir_test_runner.ws_runner_dialogs",
    "ir_test_runner.direct_hardware",
    "ir_test_runner.detector_profile",
)


# ---------------------------------------------------------------- zero-Qt proof
def test_guard_module_is_pure_stdlib_by_ast() -> None:
    """AST audit: only stdlib imports, no Qt / silx / runner / designer imports."""
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported, "the module must import something"
    assert imported <= {"__future__", "contextlib", "typing"}, imported
    assert not imported & set(FORBIDDEN_ROOTS), imported & set(FORBIDDEN_ROOTS)


def test_guard_import_pulls_no_qt_into_a_fresh_interpreter() -> None:
    """Isolated subprocess: importing the guard loads no Qt / silx / numpy / designer."""
    probe = (
        "import sys\n"
        "import ir_test_runner.input_commit_guard as m\n"
        f"forbidden = {FORBIDDEN_RUNTIME!r}\n"
        "loaded = [name for name in forbidden if name in sys.modules]\n"
        "print('|'.join(loaded))\n"
        "print('guard' if 'ir_test_runner.input_commit_guard' in sys.modules else 'missing')\n"
        "print(m.InputCommitGuard().ui_generation)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == "", f"forbidden modules already imported: {lines[0]}"
    assert lines[1] == "guard"
    assert lines[2] == "0"


# ------------------------------------------------------------ guard: dirty/commit
def test_user_edit_commits_exactly_once() -> None:
    """Enter consumes the edit; the focus loss that follows must not double-fire."""
    guard = InputCommitGuard()
    key = id(object())
    assert guard.is_dirty(key) is False

    guard.mark_user_edited(key)
    assert guard.is_dirty(key) is True

    kwargs = dict(generation=guard.ui_generation, key=key, requires_dirty=True,
                  is_visible=True, is_bound=True)
    assert guard.consume_commit(**kwargs) is True
    assert guard.is_dirty(key) is False
    assert guard.consume_commit(**kwargs) is False, "blur after Enter must not re-fire"


def test_consume_without_dirty_requirement_does_not_need_an_edit() -> None:
    """Combo/checkbox/slider commits pass ``requires_dirty=False``."""
    guard = InputCommitGuard()
    key = "combo-1"
    assert guard.consume_commit(
        generation=guard.ui_generation, key=key, requires_dirty=False,
        is_visible=True, is_bound=True,
    ) is True
    assert guard.is_dirty(key) is False


def test_clean_and_clear_dirty_helpers() -> None:
    guard = InputCommitGuard()
    first, second = "w1", "w2"
    guard.mark_user_edited(first)
    guard.mark_user_edited(second)
    assert guard.dirty_keys() == frozenset({first, second})

    guard.mark_clean(first)
    assert guard.is_dirty(first) is False and guard.is_dirty(second) is True

    guard.clear_dirty()
    assert guard.dirty_keys() == frozenset()


# ------------------------------------------------- programmatic apply suppression
def test_applying_values_scope_ignores_edits_and_is_nesting_safe() -> None:
    guard = InputCommitGuard()
    key = "spin"
    assert guard.applying_values is False

    with guard.applying_values_scope():
        assert guard.applying_values is True
        guard.mark_user_edited(key)
        assert guard.is_dirty(key) is False
        assert guard.applying_depth == 1
        with guard.applying_values_scope():
            assert guard.applying_depth == 2
            guard.mark_user_edited(key)
            assert guard.is_dirty(key) is False
        assert guard.applying_depth == 1
        assert guard.applying_values is True
        guard.mark_user_edited(key)
        assert guard.is_dirty(key) is False

    assert guard.applying_values is False
    guard.mark_user_edited(key)
    assert guard.is_dirty(key) is True


def test_applying_values_scope_restores_depth_on_exception() -> None:
    guard = InputCommitGuard()
    with pytest.raises(RuntimeError):
        with guard.applying_values_scope():
            with guard.applying_values_scope():
                raise RuntimeError("boom")
    assert guard.applying_values is False
    assert guard.applying_depth == 0


# -------------------------------------------------------------- teardown/closing
def test_tearing_down_scope_blocks_commits_and_is_nesting_safe() -> None:
    guard = InputCommitGuard()
    key = "spin"
    guard.mark_user_edited(key)
    kwargs = dict(generation=guard.ui_generation, key=key, requires_dirty=True,
                  is_visible=True, is_bound=True)

    with guard.tearing_down_scope():
        assert guard.tearing_down is True
        assert guard.tearing_down_depth == 1
        guard.mark_user_edited("ignored")
        assert guard.is_dirty("ignored") is False
        assert guard.consume_commit(**kwargs) is False
        with guard.tearing_down_scope():
            assert guard.tearing_down_depth == 2
            assert guard.consume_commit(**kwargs) is False
        assert guard.tearing_down_depth == 1
        assert guard.tearing_down is True
        assert guard.consume_commit(**kwargs) is False

    assert guard.tearing_down is False
    assert guard.tearing_down_depth == 0
    # The pending edit survived the blocked teardown attempts and now commits.
    assert guard.consume_commit(**kwargs) is True


def test_explicit_enter_exit_teardown_matches_the_scope() -> None:
    guard = InputCommitGuard()
    guard.enter_teardown()
    guard.enter_teardown()
    assert guard.tearing_down_depth == 2
    guard.exit_teardown()
    assert guard.tearing_down is True and guard.tearing_down_depth == 1
    guard.exit_teardown()
    assert guard.tearing_down is False
    guard.exit_teardown()  # never drops below zero
    assert guard.tearing_down_depth == 0


def test_set_closing_is_permanent_and_blocks_commits() -> None:
    guard = InputCommitGuard()
    key = "spin"
    guard.mark_user_edited(key)
    kwargs = dict(generation=guard.ui_generation, key=key, requires_dirty=True,
                  is_visible=True, is_bound=True)

    guard.set_closing()
    assert guard.closing is True
    assert guard.tearing_down is True
    assert guard.consume_commit(**kwargs) is False
    assert guard.is_dirty(key) is True, "a blocked commit must not consume the edit"

    with guard.tearing_down_scope():
        pass
    # Leaving a scope never clears the permanent closing state.
    assert guard.tearing_down is True


# ---------------------------------------------------------------- canvas epochs
def test_begin_and_rollback_canvas_rebuild() -> None:
    guard = InputCommitGuard()
    key = "spin"
    live_generation = guard.ui_generation
    guard.mark_user_edited(key)
    kwargs = dict(generation=live_generation, key=key, requires_dirty=True,
                  is_visible=True, is_bound=True)
    assert guard.consume_commit(**kwargs) is True

    # A rebuild invalidates the old epoch: live widgets can no longer commit.
    guard.mark_user_edited(key)
    previous = guard.begin_canvas_rebuild()
    assert previous == live_generation
    assert guard.ui_generation == live_generation + 1
    assert guard.consume_commit(**kwargs) is False
    assert guard.is_dirty(key) is True

    # A failed build rolls the epoch back: the still-live widget keeps working.
    guard.rollback_canvas_rebuild(previous)
    assert guard.ui_generation == live_generation
    assert guard.consume_commit(**kwargs) is True

    # A successful rebuild keeps the new epoch for widgets wired at build time.
    guard.begin_canvas_rebuild()
    new_generation = guard.ui_generation
    guard.mark_user_edited("new-widget")
    assert guard.consume_commit(
        generation=new_generation, key="new-widget", requires_dirty=True,
        is_visible=True, is_bound=True,
    ) is True
    assert guard.consume_commit(**kwargs) is False


def test_stale_generation_blocks_without_consuming_the_edit() -> None:
    guard = InputCommitGuard()
    key = "spin"
    guard.mark_user_edited(key)
    current = guard.ui_generation
    guard.begin_canvas_rebuild()

    assert guard.consume_commit(
        generation=current, key=key, requires_dirty=True, is_visible=True, is_bound=True,
    ) is False
    assert guard.is_dirty(key) is True


# --------------------------------------------------- visibility / binding guards
def test_invisible_or_unbound_widget_is_blocked_without_side_effects() -> None:
    guard = InputCommitGuard()
    target, unrelated = "spin", "other"
    guard.mark_user_edited(target)
    guard.mark_user_edited(unrelated)

    base = dict(generation=guard.ui_generation, key=target, requires_dirty=True)
    assert guard.consume_commit(is_visible=False, is_bound=True, **base) is False
    assert guard.consume_commit(is_visible=True, is_bound=False, **base) is False
    assert guard.consume_commit(is_visible=False, is_bound=False, **base) is False

    # Neither the target nor an unrelated widget lost its pending edit.
    assert guard.is_dirty(target) is True
    assert guard.is_dirty(unrelated) is True
    assert guard.consume_commit(is_visible=True, is_bound=True, **base) is True
    assert guard.is_dirty(target) is False
    assert guard.is_dirty(unrelated) is True


def test_consume_commit_is_blocked_while_applying_values() -> None:
    """P1-4: a widget disabled by linkage emits ``editingFinished`` *during* ``_apply_values``."""
    guard = InputCommitGuard()
    key = "spin"
    guard.mark_user_edited(key)
    kwargs = dict(generation=guard.ui_generation, key=key, requires_dirty=True,
                  is_visible=True, is_bound=True)

    with guard.applying_values_scope():
        assert guard.consume_commit(**kwargs) is False
        assert guard.is_dirty(key) is True, "a blocked programmatic commit keeps the edit"
        with guard.applying_values_scope():
            assert guard.consume_commit(**kwargs) is False
        assert guard.is_dirty(key) is True

    # Once the snapshot pass finished, the pending operator edit commits normally.
    assert guard.consume_commit(**kwargs) is True
    assert guard.is_dirty(key) is False


# ------------------------------------------- 6.2astra P1-4 window reproduction
def _linkage_guard_project() -> object:
    """Checkbox linkage gate + one committed spin box bound to ``gain``."""
    from ir_test_designer.core.project import (
        FlowNodeSpec,
        FlowSpec,
        PageSpec,
        ParamSpec,
        ProjectSpec,
        WidgetSpec,
    )

    return ProjectSpec(
        project_id="proj_linkage_guard",
        name="联动与提交",
        pages=[
            PageSpec(
                id="page_cc",
                title="CC 控制",
                widgets=[
                    WidgetSpec(
                        id="w_in",
                        kind="number_input",
                        title="增益",
                        x=16,
                        y=12,
                        w=240,
                        h=36,
                        props={
                            "min_val": 0,
                            "max_val": 100,
                            "value": 25,
                            "on_commit": True,
                        },
                        bind={"param_id": "prm_gain", "flow_id": "flow_apply"},
                    ),
                    WidgetSpec(
                        id="w_gate",
                        kind="checkbox",
                        title="使能",
                        x=16,
                        y=60,
                        w=240,
                        h=32,
                        props={
                            "checked": True,
                            "linkage": {
                                "when_true_enable": ["w_in"],
                                "when_true_disable": [],
                            },
                        },
                        bind={"param": "gate"},
                    ),
                ],
            )
        ],
        flows=[
            FlowSpec(
                id="flow_apply",
                name="下发增益",
                nodes=[
                    FlowNodeSpec(
                        id="n_wait", module_id="flow.countdown", name="等待", params={"duration_ms": 1}
                    )
                ],
            )
        ],
        parameters=[
            ParamSpec(id="prm_gain", name="gain", type="int", default=25),
            ParamSpec(id="prm_gate", name="gate", type="bool", default=True),
        ],
    )


def test_apply_values_linkage_disable_cannot_fire_a_commit() -> None:
    """P1-4: edit 25 -> 26, then a snapshot disables the widget via linkage -> 0 dispatches."""
    from PySide6.QtWidgets import QApplication, QSpinBox

    from ir_test_runner.ws_runner_window import WsRunnerWindow

    app = QApplication.instance() or QApplication([])
    window = WsRunnerWindow(_linkage_guard_project(), simulation=True)
    dispatched: list[str] = []
    window._dispatch_flow = lambda flow_id, title="": dispatched.append(flow_id)  # type: ignore[method-assign]
    try:
        window.show()
        app.processEvents()
        spin = next(item.widget for item in window.bound_widgets if item.spec.id == "w_in")
        assert isinstance(spin, QSpinBox)
        spin.setFocus()
        app.processEvents()
        assert spin.hasFocus() is True

        spin.setValue(26)  # operator edit: pending commit
        assert window._commit_guard.is_dirty(id(spin)) is True
        assert spin.isEnabled() is True

        # The snapshot renders the gate checkbox False -> linkage disables the focused spin
        # box, and Qt emits ``editingFinished`` while the guard is still applying values.
        applied_flags: list[bool] = []
        spin.editingFinished.connect(lambda: applied_flags.append(window._commit_guard.applying_values))
        window._apply_values({"gate": False})
        app.processEvents()

        assert spin.isEnabled() is False
        assert applied_flags, "the linkage disable must have emitted editingFinished"
        assert applied_flags[0] is True, "the signal arrived during the snapshot pass"
        assert dispatched == [], "a programmatic linkage disable must never commit"
        # The pending edit was not consumed: it is still the operator's value.
        assert window._commit_guard.is_dirty(id(spin)) is True

        # The same widget still commits normally once the snapshot pass is over.
        spin.setEnabled(True)
        spin.setFocus()
        app.processEvents()
        spin.setValue(27)
        spin.editingFinished.emit()
        assert dispatched == ["flow_apply"]
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------- 6.2astra P1-3 window reproduction
def _bind_alias_project() -> object:
    """Button bound with ``bind.flow`` + two inputs bound with ``bind.param`` (id / name)."""
    from ir_test_designer.core.project import (
        FlowNodeSpec,
        FlowSpec,
        PageSpec,
        ParamSpec,
        ProjectSpec,
        WidgetSpec,
    )

    return ProjectSpec(
        project_id="proj_bind_alias",
        name="绑定别名",
        pages=[
            PageSpec(
                id="page_cc",
                title="绑定别名",
                widgets=[
                    WidgetSpec(
                        id="w_btn",
                        kind="button",
                        title="应用",
                        x=16,
                        y=12,
                        w=200,
                        h=36,
                        bind={"flow": "f1"},
                    ),
                    WidgetSpec(
                        id="w_num_id",
                        kind="number_input",
                        title="参数id绑定",
                        x=16,
                        y=60,
                        w=200,
                        h=36,
                        props={"min_val": 0, "max_val": 1000, "value": 0},
                        bind={"param": "prm"},
                    ),
                    WidgetSpec(
                        id="w_num_name",
                        kind="number_input",
                        title="参数名绑定",
                        x=240,
                        y=60,
                        w=200,
                        h=36,
                        props={"min_val": 0, "max_val": 1000, "value": 0},
                        bind={"param": "gain"},
                    ),
                ],
            )
        ],
        flows=[
            FlowSpec(
                id="f1",
                name="应用参数",
                nodes=[
                    FlowNodeSpec(
                        id="n_wait", module_id="flow.countdown", name="等待", params={"duration_ms": 1}
                    )
                ],
            )
        ],
        parameters=[ParamSpec(id="prm", name="gain", type="int", default=42)],
    )


def test_bind_flow_and_bind_param_aliases_drive_the_canvas() -> None:
    """P1-3: ``bind.flow`` dispatches and ``bind.param`` (id or name) reads the parameter."""
    from PySide6.QtWidgets import QApplication, QPushButton, QSpinBox

    from ir_test_runner.ws_runner_window import WsRunnerWindow

    app = QApplication.instance() or QApplication([])
    window = WsRunnerWindow(_bind_alias_project(), simulation=True)
    dispatched: list[str] = []
    window._dispatch_flow = lambda flow_id, title="": dispatched.append(flow_id)  # type: ignore[method-assign]
    try:
        window.show()
        app.processEvents()

        button = next(item.widget for item in window.bound_widgets if item.spec.id == "w_btn")
        assert isinstance(button, QPushButton)
        button.click()
        assert dispatched == ["f1"], "bind.flow must dispatch on click"

        by_id = next(item.widget for item in window.bound_widgets if item.spec.id == "w_num_id")
        by_name = next(item.widget for item in window.bound_widgets if item.spec.id == "w_num_name")
        assert isinstance(by_id, QSpinBox) and isinstance(by_name, QSpinBox)
        # Initial value population resolves bind.param by parameter id *and* by name.
        assert by_id.value() == 42
        assert by_name.value() == 42

        # Snapshot keyed by the parameter id and by its name both reach the widgets.
        window._apply_values({"prm": 81})
        assert (by_id.value(), by_name.value()) == (81, 81)
        window._apply_values({"gain": 90})
        assert (by_id.value(), by_name.value()) == (90, 90)

        # Editing the alias-bound input publishes into the parameter's runtime variable.
        by_id.setValue(91)
        assert window.session.runtime_vars["gain"] == 91
    finally:
        window.close()
        QApplication.processEvents()


# ------------------------------------------------------- WsRunnerWindow integration
class _MiniProjectFactory:
    """Build tiny projects with one ``on_commit`` spin box bound to ``flow_apply``."""

    @staticmethod
    def build(project_id: str) -> object:
        from ir_test_designer.core.project import (
            FlowNodeSpec,
            FlowSpec,
            PageSpec,
            ParamSpec,
            ProjectSpec,
            WidgetSpec,
        )

        return ProjectSpec(
            project_id=project_id,
            name=f"工程 {project_id}",
            pages=[
                PageSpec(
                    id="page_cc",
                    title="CC 控制",
                    widgets=[
                        WidgetSpec(
                            id="w_in",
                            kind="number_input",
                            title="增益",
                            x=16,
                            y=12,
                            w=240,
                            h=36,
                            props={
                                "min_val": 0,
                                "max_val": 20000,
                                "step": 100,
                                "value": 5000,
                                "on_commit": True,
                            },
                            bind={"param_id": "prm_gain", "flow_id": "flow_apply"},
                        )
                    ],
                )
            ],
            flows=[
                FlowSpec(
                    id="flow_apply",
                    name="下发增益",
                    nodes=[
                        FlowNodeSpec(
                            id="n_wait",
                            module_id="flow.countdown",
                            name="等待",
                            params={"duration_ms": 1},
                        )
                    ],
                )
            ],
            parameters=[ParamSpec(id="prm_gain", name="gain", type="int", default=5000)],
        )


def test_runner_window_delegates_canvas_lifecycle_to_the_guard() -> None:
    """Offscreen window: guard instance drives set_project / station switch / close."""
    from PySide6.QtWidgets import QApplication, QSpinBox

    from ir_test_runner.ws_runner_window import WsRunnerWindow

    app = QApplication.instance() or QApplication([])
    project_a = _MiniProjectFactory.build("proj_a")
    project_b = _MiniProjectFactory.build("proj_b")
    window = WsRunnerWindow(project_a, simulation=True)
    dispatched: list[str] = []
    window._dispatch_flow = lambda flow_id, title="": dispatched.append(flow_id)  # type: ignore[method-assign]
    try:
        window.show()
        app.processEvents()
        guard = window._commit_guard
        assert isinstance(guard, InputCommitGuard)
        assert window._ui_generation == guard.ui_generation
        assert window._tearing_down_ui is False

        def _spin() -> QSpinBox:
            return next(item.widget for item in window.bound_widgets if item.spec.id == "w_in")

        spin = _spin()
        spin.setFocus()
        app.processEvents()
        spin.setValue(4100)
        spin.editingFinished.emit()
        assert dispatched == ["flow_apply"]
        assert guard.dirty_keys() == frozenset()

        # Station switch bumps the *project* epoch only: the live widget keeps committing.
        generation_before_station = guard.ui_generation
        window.set_station_path(None)
        app.processEvents()
        assert guard.ui_generation == generation_before_station
        assert guard.tearing_down is False
        spin.setValue(4200)
        spin.editingFinished.emit()
        assert dispatched == ["flow_apply", "flow_apply"]

        # A rejected set_project rolls the canvas epoch back: the widget stays functional.
        bad_project = type(project_a)(
            project_id="proj_bad",
            name="损坏工程",
            pages=[
                type(project_a.pages[0])(
                    id="page_bad",
                    title="坏页",
                    widgets=[
                        type(project_a.pages[0].widgets[0])(
                            id="w_bad",
                            kind="number_input",
                            title="非法控件",
                            props={"min_val": "not_a_number"},
                        )
                    ],
                )
            ],
        )
        assert window.set_project(bad_project) is False
        app.processEvents()
        assert guard.ui_generation == generation_before_station
        assert guard.tearing_down is False
        spin.setValue(4300)
        spin.editingFinished.emit()
        assert len(dispatched) == 3

        # A successful set_project advances the epoch exactly once; old widget is dead.
        assert window.set_project(project_b) is True
        app.processEvents()
        assert guard.ui_generation == generation_before_station + 1
        assert guard.tearing_down is False
        spin.setValue(4400)
        spin.editingFinished.emit()
        assert len(dispatched) == 3, "the previous canvas must not commit after a rebuild"

        new_spin = _spin()
        new_spin.setValue(4500)
        new_spin.editingFinished.emit()
        assert len(dispatched) == 4

        # closeEvent marks the canvas permanently closing: no commit survives it.
        window.close()
        app.processEvents()
        assert guard.closing is True
        assert guard.tearing_down is True
        new_spin.setValue(4600)
        new_spin.editingFinished.emit()
        assert len(dispatched) == 4
    finally:
        window.close()
        app.processEvents()
