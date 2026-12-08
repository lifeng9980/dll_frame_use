"""WS-1000 multi-project solution tests: ``SolutionSpec`` core + Designer integration."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import new_default_project, save_project
from ir_test_designer.core.solution import DEFAULT_RESOURCES, SolutionSpec, create_blank_project
from ir_test_designer.gui.main_window import IrTestDesignerWindow


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _close(win: IrTestDesignerWindow) -> None:
    win._dirty_projects.clear()
    win.close()


# --------------------------------------------------------------------------- core

def test_solution_create_blank_project_seeds_one_page_flow_and_six_resources() -> None:
    first = new_default_project("工程一")
    solution = SolutionSpec(name="产线解决方案", projects=[first], active_project_id=first.project_id)
    assert solution.active_project() is first

    blank = solution.create_blank_project("工程二")

    assert solution.active_project() is blank
    assert solution.active_project_id == blank.project_id
    assert [p.project_id for p in solution.projects] == [first.project_id, blank.project_id]
    assert blank.name == "工程二"
    assert [page.title for page in blank.pages] == ["主操作页"]
    assert len(blank.pages[0].widgets) == 0
    assert [flow.name for flow in blank.flows] == ["主流程"]
    assert len(blank.flows[0].nodes) == 0
    assert [(res.name, res.kind) for res in blank.resources] == list(DEFAULT_RESOURCES)
    assert len({res.id for res in blank.resources}) == 6
    # 每个工程拥有独立对象，互不共享
    assert blank.pages is not first.pages


def test_solution_add_set_active_remove_and_dir_binding(tmp_path: Path) -> None:
    first = new_default_project("工程一")
    solution = SolutionSpec(projects=[first])

    third = new_default_project("工程三")
    assert solution.add_project(third, tmp_path) is third
    assert solution.active_project() is third
    assert solution.get_project(third.project_id) is third
    assert solution.get_project("missing") is None
    assert solution.project_dir(third.project_id) == tmp_path.resolve()
    assert solution.project_by_dir(tmp_path) is third

    assert solution.set_active(first.project_id) is first
    assert solution.active_project() is first
    with pytest.raises(KeyError):
        solution.set_active("missing")

    # 重复 id 视为替换，不产生重复条目
    replacement = create_blank_project("工程三")
    replacement.project_id = third.project_id
    solution.add_project(replacement)
    assert [p.project_id for p in solution.projects].count(third.project_id) == 1
    assert solution.get_project(third.project_id) is replacement

    solution.remove_project(third.project_id)
    assert solution.get_project(third.project_id) is None
    assert third.project_id not in solution.project_dirs
    assert solution.active_project() is first

    solution.remove_project("missing")  # 未知工程为空操作
    assert len(solution.projects) == 1


def test_blank_project_factory_is_independent_of_solution_state() -> None:
    one = create_blank_project("A")
    two = create_blank_project("B")
    assert one.project_id != two.project_id
    assert one.pages[0].id != two.pages[0].id
    assert one.flows[0].id != two.flows[0].id


# --------------------------------------------------------------------------- GUI

def test_window_boots_with_single_project_solution() -> None:
    _app()
    win = IrTestDesignerWindow()
    assert isinstance(win.solution, SolutionSpec)
    assert len(win.solution.projects) == 1
    assert win.solution.active_project() is win.project
    assert win.project_combo.count() == 1
    assert win.project_combo.currentData() == win.project.project_id
    assert win.project_dir is None
    assert win.dirty is False
    _close(win)


def test_new_project_adds_combo_entry_and_fresh_canvas_and_keeps_both_edits() -> None:
    _app()
    win = IrTestDesignerWindow()
    first = win.project
    first_page_before = len(first.pages[0].widgets)

    # 工程一里放一个控件（未保存编辑必须跨工程切换保留）
    win.canvas.add_widget("label", "工程一标签")
    assert len(first.pages[0].widgets) == first_page_before + 1
    first_page_id = first.pages[0].id
    assert win.dirty is True

    win.dirty = False
    win.new_project()

    second = win.project
    assert second is not first
    assert len(win.solution.projects) == 2
    assert win.solution.active_project() is second
    assert win.project_combo.count() == 2
    assert win.project_combo.currentData() == second.project_id
    assert win.project_combo.itemText(0) == first.name

    # 新工程 = 全新画布页
    assert win.page_tabs.count() == 1
    assert win.page_tabs.currentWidget().property("page_id") == second.pages[0].id
    assert second.pages[0].id != first_page_id
    assert win.canvas.page_id == second.pages[0].id
    assert len(second.pages[0].widgets) == 0
    assert win.inspector._page_id == second.pages[0].id

    win.canvas.add_widget("button", "工程二按钮")
    assert len(second.pages[0].widgets) == 1
    assert len(first.pages[0].widgets) == first_page_before + 1  # 工程一不受影响

    # 切回工程一：画布页签/控件/标题都回到工程一
    win.project_combo.setCurrentIndex(win.project_combo.findData(first.project_id))
    assert win.project is first
    assert win.solution.active_project_id == first.project_id
    assert win.page_tabs.count() == len(first.pages)
    assert win.canvas.page_id == first_page_id
    assert len(first.pages[0].widgets) == first_page_before + 1
    assert first.pages[0].widgets[-1].title == "工程一标签"

    # 再切回工程二：工程二自己的编辑仍在
    win.project_combo.setCurrentIndex(win.project_combo.findData(second.project_id))
    assert win.project is second
    assert win.canvas.page_id == second.pages[0].id
    assert [w.title for w in second.pages[0].widgets] == ["工程二按钮"]
    _close(win)


def test_switching_projects_scopes_dirty_state_and_undo_stack() -> None:
    _app()
    win = IrTestDesignerWindow()
    first = win.project
    win.dirty = False
    win.new_project()
    second = win.project
    assert win.dirty is False

    win.canvas.add_widget("kpi", "工程二指标")
    assert win.dirty is True
    assert win.undo_stack.count() >= 1

    win.project_combo.setCurrentIndex(win.project_combo.findData(first.project_id))
    assert win.dirty is False  # 工程一无未保存更改
    assert win.undo_stack.count() == 0

    win.project_combo.setCurrentIndex(win.project_combo.findData(second.project_id))
    assert win.dirty is True  # 工程二仍未保存
    assert second.pages[0].widgets[-1].title == "工程二指标"
    _close(win)


def test_open_project_adds_second_project_and_reopen_switches(tmp_path: Path) -> None:
    _app()
    win = IrTestDesignerWindow()
    first = win.project

    external = new_default_project("外部工程")
    save_project(external, tmp_path)

    loaded = win.open_project(tmp_path)
    assert loaded.name == "外部工程"
    assert len(win.solution.projects) == 2
    assert win.project is loaded
    assert win.project_combo.count() == 2
    assert win.project_combo.currentData() == loaded.project_id
    assert win.solution.project_dir(loaded.project_id) == tmp_path.resolve()
    assert win.project_dir == tmp_path.resolve()
    assert win.windowTitle() == "外部工程"

    # 重复打开同一目录：切换而不新增条目，工程一仍在解决方案中
    again = win.open_project(tmp_path)
    assert again is loaded
    assert len(win.solution.projects) == 2
    assert win.solution.get_project(first.project_id) is first

    win.project_combo.setCurrentIndex(win.project_combo.findData(first.project_id))
    assert win.project is first
    assert win.project_dir is None
    _close(win)


def test_config_page_solution_sync_prefers_set_solution(monkeypatch) -> None:
    _app()
    from ir_test_designer.gui.ws_config_page import WsConfigPage

    pushed: list[SolutionSpec] = []
    monkeypatch.setattr(WsConfigPage, "set_solution", lambda self, solution: pushed.append(solution), raising=False)

    win = IrTestDesignerWindow()
    assert pushed and pushed[-1] is win.solution

    win.dirty = False
    win.new_project()
    assert len(pushed[-1].projects) == 2
    assert pushed[-1] is win.solution
    assert win.project is win.solution.projects[-1]
    _close(win)


def test_config_page_new_project_signal_adds_project() -> None:
    _app()
    win = IrTestDesignerWindow()
    signal = getattr(win.config_page, "new_project_requested", None)
    if signal is None:  # pragma: no cover - 并行改动尚未落地
        pytest.skip("ws_config_page 尚无 new_project_requested 信号")
    win.dirty = False
    signal.emit()
    assert len(win.solution.projects) == 2
    assert win.project is win.solution.projects[-1]
    _close(win)


def test_config_page_project_selected_signal_switches_project() -> None:
    _app()
    win = IrTestDesignerWindow()
    signal = getattr(win.config_page, "project_selected", None)
    if signal is None:  # pragma: no cover - 并行改动尚未落地
        pytest.skip("ws_config_page 尚无 project_selected 信号")
    first = win.project
    win.dirty = False
    win.new_project()
    assert win.project is not first

    signal.emit(first.project_id)
    assert win.project is first
    assert win.project_combo.currentData() == first.project_id
    _close(win)
