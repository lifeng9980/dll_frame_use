"""PySide6 GUI tests for ir_test_designer (offscreen-safe, zero duplicate names)."""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPointF, QRect, Qt
from PySide6.QtGui import QDropEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QFileDialog, QGroupBox, QMessageBox

from ir_test_designer.__main__ import main as designer_main
from ir_test_designer.core.project import PageSpec, WidgetSpec
from ir_test_designer.core.widgets import WidgetKindSpec, create_default_widget_registry
from ir_test_designer.gui.canvas import WIDGET_MIME
from ir_test_designer.gui.main_window import IrTestDesignerWindow
from ir_test_designer.gui.snap_engine import compute_snap
from ir_test_designer.gui.widget_factory import create_widget_instance
from ir_test_runner.__main__ import main as runner_main


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_smoke_entrypoints() -> None:
    assert designer_main(["--smoke"]) == 0
    assert runner_main(["--smoke"]) == 0


def test_canvas_add_undo_redo_and_save_reopen(tmp_path: Path) -> None:
    _app()
    win = IrTestDesignerWindow()
    assert QKeySequence(QKeySequence.StandardKey.Undo) in win.act_undo.shortcuts()
    assert QKeySequence(QKeySequence.StandardKey.Redo) in win.act_redo.shortcuts()
    initial_count = len(win.project.pages[0].widgets)

    spec = win.canvas.add_widget("button", "新按钮")
    assert spec is not None
    assert len(win.project.pages[0].widgets) == initial_count + 1

    win.undo_stack.undo()
    assert len(win.project.pages[0].widgets) == initial_count

    win.undo_stack.redo()
    assert len(win.project.pages[0].widgets) == initial_count + 1

    win.project_dir = tmp_path
    win.save_current_project()
    assert not win.dirty

    win2 = IrTestDesignerWindow()
    win2.open_project(tmp_path)
    assert len(win2.project.pages[0].widgets) == initial_count + 1
    win.close()
    win2.close()


def test_palette_drop_and_multi_page_tabs_reorder_close() -> None:
    _app()
    win = IrTestDesignerWindow()
    assert win.page_tabs.count() == 1

    win.project.pages.append(PageSpec(id="page_nuc", title="NUC"))
    win._rebuild_page_tabs(select_page_id="page_nuc")
    assert win.page_tabs.count() == 2
    assert win.page_tabs.tabText(1) == "NUC"

    # Drop widget onto active canvas at (101, 83) -> snapped to (104, 80)
    mime = QMimeData()
    mime.setData(WIDGET_MIME, json.dumps({"kind": "button", "title": "校正", "w": 120, "h": 36}).encode("utf-8"))
    ev = QDropEvent(QPointF(101, 83), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    win.canvas.dropEvent(ev)
    assert ev.isAccepted()
    assert len(win.project.pages[1].widgets) == 1
    assert (win.project.pages[1].widgets[0].x, win.project.pages[1].widgets[0].y) == (104, 80)

    # Reorder tabs and close by page_id (G3)
    win.page_tabs.tabBar().moveTab(1, 0)
    assert [p.id for p in win.project.pages] == ["page_nuc", "page_main"]
    win._on_page_tab_close(0)
    assert [p.id for p in win.project.pages] == ["page_main"]
    win.dirty = False
    win.close()


def test_canvas_multi_select_align_and_batch_delete() -> None:
    _app()
    win = IrTestDesignerWindow()
    w1 = win.canvas.add_widget("button", "B1", x=40, y=40)
    w2 = win.canvas.add_widget("button", "B2", x=120, y=100)
    assert w1 is not None and w2 is not None

    win.canvas.select_widgets({w1.id, w2.id}, primary=w1.id)
    assert win.canvas.align_selected("left")
    assert win.canvas._items[w1.id].spec.x == 40
    assert win.canvas._items[w2.id].spec.x == 40

    win.undo_stack.undo()
    assert win.canvas._items[w2.id].spec.x == 120

    assert win.canvas.delete_selected()
    assert all(w.id not in {w1.id, w2.id} for w in win.project.pages[0].widgets)
    win.undo_stack.undo()
    assert any(w.id == w1.id for w in win.project.pages[0].widgets)
    assert any(w.id == w2.id for w in win.project.pages[0].widgets)
    win.dirty = False
    win.close()


def test_canvas_copy_paste_nudge_z_order_and_popup_preview() -> None:
    _app()
    win = IrTestDesignerWindow()
    w1 = win.canvas.add_widget("button", "B1", x=40, y=40)
    assert w1 is not None
    win.canvas.select_widget(w1.id)

    assert win.canvas.nudge_selected(8, 0)
    assert win.canvas._items[w1.id].spec.x == 48
    win.undo_stack.undo()
    assert win.canvas._items[w1.id].spec.x == 40

    win._copy_selected_widgets()
    before = len(win.project.pages[0].widgets)
    win._paste_widgets()
    assert len(win.project.pages[0].widgets) == before + 1
    pasted = win.project.pages[0].widgets[-1]
    assert pasted.id != w1.id
    assert (pasted.x, pasted.y) == (56, 56)

    # Z-order is undoable (G5)
    win.canvas.select_widget(w1.id)
    win.canvas.bring_to_front()
    assert win.project.pages[0].widgets[-1].id == w1.id
    win.canvas.send_to_back()
    assert win.project.pages[0].widgets[0].id == w1.id
    win.undo_stack.undo()
    assert win.project.pages[0].widgets[-1].id == w1.id

    dlg = win.open_preview_dialog()
    assert dlg.isVisible()
    assert dlg.tabs.count() == len(win.project.pages)
    dlg.close()
    win.dirty = False
    win.close()


def test_inspector_property_undo_cross_page_and_mixed_text_guard() -> None:
    _app()
    win = IrTestDesignerWindow()
    btn = win.project.pages[0].widgets[0]
    orig_x = btn.x

    win.canvas.select_widget(btn.id)
    win.undo_stack.clear()

    win.inspector._commit("x", orig_x + 10)
    win.inspector._commit("x", orig_x + 20)
    win.inspector._commit("x", orig_x + 30)
    assert btn.x == orig_x + 30
    assert win.undo_stack.count() == 1

    # Switch to a second page, rebuild tabs, then undo across pages (G4 / V10)
    win.project.pages.append(PageSpec(id="page_2", title="P2"))
    win._rebuild_page_tabs(select_page_id="page_2")
    win.undo_stack.undo()
    assert btn.x == orig_x
    win.undo_stack.redo()
    assert btn.x == orig_x + 30

    # Multi-select <混合> QLineEdit unmodified Enter does not wipe titles (V1)
    win._select_page_tab("page_main")
    w2 = win.canvas.add_widget("button", "OtherTitle", x=200, y=200)
    assert w2 is not None
    win.canvas.select_widgets({btn.id, w2.id}, primary=btn.id)
    title_ed = win.inspector._editors["title"]
    assert title_ed.placeholderText() == "<混合>"
    title_ed.editingFinished.emit()
    assert btn.title == "运行主流程" and w2.title == "OtherTitle"

    # SpinBox <混合> batch edit and undo
    assert win.inspector._editors["x"].specialValueText() == "<混合>"
    win.inspector._commit("x", 88)
    assert btn.x == 88 and win.canvas._items[w2.id].spec.x == 88
    win.undo_stack.undo()
    assert btn.x == orig_x + 30

    # Bound widget delete confirmation
    win.canvas.select_widget(btn.id)
    assert not win.canvas.delete_selected(confirm_bound=lambda _ws: False)
    assert any(w.id == btn.id for w in win.project.pages[0].widgets)
    assert win.canvas.delete_selected(confirm_bound=lambda _ws: True)
    assert all(w.id != btn.id for w in win.project.pages[0].widgets)
    win.undo_stack.undo()
    assert any(w.id == btn.id for w in win.project.pages[0].widgets)
    win.dirty = False
    win.close()


def test_group_box_nudge_paste_delete_overlay_and_esc() -> None:
    _app()
    snap = compute_snap(QRect(103, 52, 80, 40), [QRect(100, 120, 80, 40)], grid_step=8, threshold=6)
    assert snap.dx == -3
    assert any(g.orientation == "vertical" and g.pos == 100 for g in snap.guides)
    assert compute_snap(QRect(103, 52, 80, 40), [QRect(100, 120, 80, 40)], disable_snap=True).dx == 0

    win = IrTestDesignerWindow()
    gb = win.canvas.add_widget("group_box", "容器", w=260, h=180, x=300, y=200)
    assert gb is not None
    child = win.canvas.add_widget("label", "内部标签", w=100, h=32, x=320, y=240)
    assert child is not None
    child_live = win.canvas._items[child.id].spec
    assert child_live.parent_id == gb.id

    # Overlay is masked to 8 handle rects so center clicks pass through (V3)
    win.canvas.select_widget(child.id)
    ov = win.canvas._overlays[child.id]
    assert len(ov._handles) == 8
    assert ov.is_primary is True
    assert not ov.mask().contains(ov.rect().center())

    # Nudge group_box moves child visually too (G1)
    win.canvas.select_widget(gb.id)
    assert win.canvas.nudge_selected(16, 8)
    assert win.canvas._items[child.id].x() == 336
    assert win.canvas._items[child.id].y() == 248

    # Copy child alone -> paste clears parent_id & uses canvas coords (G1)
    win.canvas.select_widget(child.id)
    copied = win.canvas.copy_selected()
    pasted = win.canvas.paste_widgets(copied, offset=16)
    assert pasted[0].parent_id == ""

    # Delete group_box unparents surviving child to canvas coords, undo restores parent_id (G2)
    win.canvas.select_widget(gb.id)
    assert win.canvas.delete_selected()
    assert child_live.parent_id == ""
    win.undo_stack.undo()
    assert child_live.parent_id == gb.id

    # Esc cancels active drag without pushing to undo stack
    undo_before = win.undo_stack.count()
    win.canvas._state = "DRAGGING"
    win.canvas._orig_rects = {child.id: win.canvas._items[child.id].geometry()}
    win.canvas._items[child.id].move(500, 500)
    assert win.canvas._cancel_active_operation() is True
    assert win.undo_stack.count() == undo_before
    win.dirty = False
    win.close()


def test_open_missing_project_shows_warning_instead_of_crashing(tmp_path: Path, monkeypatch) -> None:
    _app()
    win = IrTestDesignerWindow()
    warned: list[str] = []
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, msg: warned.append(msg))
    win.open_project_dialog()
    assert len(warned) == 1
    assert "project.json" in warned[0]
    win.close()


def test_custom_widget_kind_appears_in_palette_and_factory() -> None:
    _app()
    wreg = create_default_widget_registry()
    wreg.register(WidgetKindSpec(kind="slider", display_name="滑动条", category="输入与操作", default_size=(180, 36)))
    win = IrTestDesignerWindow(widget_registry=wreg)

    names = [
        win.palette_tree.topLevelItem(i).child(j).text(0)
        for i in range(win.palette_tree.topLevelItemCount())
        for j in range(win.palette_tree.topLevelItem(i).childCount())
    ]
    assert "滑动条" in names

    gb_widget = create_widget_instance(WidgetSpec(id="g1", kind="group_box", title="参数组"), win, design_mode=True)
    assert isinstance(gb_widget, QGroupBox)
    win.close()


def test_flow_editor_add_branch_wrap_and_undo() -> None:
    _app()
    win = IrTestDesignerWindow()
    before = len(win.project.flows[0].nodes)

    branch = win.flow_editor.add_module("flow.branch", mode="after")
    assert branch is not None
    assert len(win.project.flows[0].nodes) == before + 1
    assert [c.module_id for c in branch.children] == ["flow.branch.then", "flow.branch.else"]

    win.flow_editor.duplicate_selected()
    assert len(win.project.flows[0].nodes) == before + 2

    win.undo_stack.undo()
    assert len(win.project.flows[0].nodes) == before + 1

    win.flow_editor.wrap_selected_in_loop()
    assert win.project.flows[0].nodes[-1].module_id == "flow.loop"

    win.project.pages[0].widgets[0].bind["flow_id"] = "nonexistent_flow"
    issues = win.run_validation()
    assert len(issues) >= 1
    win._on_issue_double_clicked(0, 0)
    assert win.center_tabs.currentIndex() == 0
    assert win.canvas.selected_id == win.project.pages[0].widgets[0].id
    win.dirty = False
    win.close()


def test_reframe_interrogate_fixes_regression(monkeypatch) -> None:
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QPushButton
    from ir_test_designer.gui.preview_dialog import PreviewDialog
    from ir_test_designer.gui.selection_overlay import HandlePos

    _app()
    win = IrTestDesignerWindow()

    # 1. PreviewDialog parents group_box children properly
    gb = win.canvas.add_widget("group_box", "G", w=240, h=160, x=100, y=100)
    ch = win.canvas.add_widget("button", "Child", w=100, h=32, x=120, y=140)
    assert gb is not None and ch is not None
    dlg = PreviewDialog(win.project)
    surf = dlg.tabs.widget(0).widget()
    child_btn = next(b for b in surf.findChildren(QPushButton) if b.text() == "Child")
    assert isinstance(child_btn.parentWidget(), QGroupBox)
    assert child_btn.geometry().getRect() == (24, 48, 100, 32)
    dlg.close()

    # 2. Dragging group_box over another group_box keeps children & undo restores exact local coords
    gb2 = win.canvas.add_widget("group_box", "G2", w=240, h=160, x=400, y=100)
    assert gb2 is not None
    win.canvas._on_item_pressed(gb.id, False, QPoint(110, 110))
    win.canvas._on_item_moved(QPoint(410, 110))
    win.canvas._on_item_released()
    ch_live = win.canvas._items[ch.id].spec
    assert ch_live.parent_id == gb.id
    win.undo_stack.undo()
    assert (ch_live.x, ch_live.y) == (24, 48)

    # 3. Resize snaps to 8px grid
    win.canvas._on_handle_pressed(ch.id, HandlePos.RIGHT, QPoint(220, 156))
    win.canvas._on_handle_moved(QPoint(223, 156))
    win.canvas._on_handle_released()
    assert ch_live.w % 8 == 0

    # 4. PageMutationCmd undo/redo & dirty closeEvent cancel
    win.project.pages.append(PageSpec(id="pg_extra", title="Extra"))
    win._rebuild_page_tabs()
    win._delete_page_by_id("pg_extra")
    assert all(p.id != "pg_extra" for p in win.project.pages)
    win.undo_stack.undo()
    assert any(p.id == "pg_extra" for p in win.project.pages)

    # 5. number_input negative min_val & combo items
    num = win.canvas.add_widget("number_input", "Num")
    assert num is not None
    win.canvas.select_widget(num.id)
    win.inspector._editors["min_val"].setValue(-250)
    assert win.canvas._items[num.id].spec.props["min_val"] == -250

    # 6. dirty closeEvent prompts and honors Cancel
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Cancel)
    ev = QCloseEvent()
    win.closeEvent(ev)
    assert not ev.isAccepted()

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Discard)
    win.close()


def test_hidden_flow_editor_does_not_widen_design_page() -> None:
    app = _app()
    window = IrTestDesignerWindow()
    stack = window.flow_editor.parentWidget()
    stack.setCurrentIndex(0)
    app.processEvents()
    before = stack.minimumSizeHint().width()
    window.flow_editor.setMinimumWidth(before + 500)
    app.processEvents()
    assert stack.minimumSizeHint().width() == before
    stack.setCurrentWidget(window.flow_editor)
    assert stack.minimumSizeHint().width() >= before + 500
    window.close()


def test_preview_flow_panel_navigates_production_v2_without_executing() -> None:
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    from ir_test_designer.core.project import load_project

    app = _app()
    project_dir = Path(__file__).resolve().parents[1] / "examples" / "ws1000-fpa-production-v2"
    win = IrTestDesignerWindow()
    win.open_project(project_dir)
    logs: list[str] = []
    win.append_log = logs.append  # type: ignore[method-assign]
    dlg = None
    try:
        dlg = win.open_preview_dialog()
        dlg.show()
        app.processEvents()
        assert dlg.tabs.count() == len(win.project.pages) + 1
        assert dlg.tabs.tabText(dlg.tabs.count() - 1) == "测试流程"
        panel = dlg.flow_panel
        assert panel is not None and panel.entries

        root, _nodes = panel.entries["flow_room_conditional_gate"]
        target_id = root.data(0, Qt.ItemDataRole.UserRole)
        page_index, _scroll, target = dlg._widget_locations[target_id]
        assert isinstance(target, QPushButton)
        clicked: list[bool] = []
        target.clicked.connect(lambda: clicked.append(True))

        panel.tree.setCurrentItem(root)
        panel.open_page.click()
        app.processEvents()
        assert dlg.tabs.currentIndex() == page_index
        assert dlg.focusWidget() is target
        assert clicked == []
        assert logs == []
        assert root.text(1) == "未执行"

        # QDialog 默认 Enter 不得触发预览按钮，也不得关闭/接受对话框式执行。
        target.setFocus()
        app.processEvents()
        QTest.keyClick(target, Qt.Key.Key_Return)
        QTest.keyClick(dlg, Qt.Key.Key_Return)
        app.processEvents()
        assert clicked == []
        assert logs == []
        assert dlg.isVisible()
    finally:
        if dlg is not None:
            dlg.close()
        win.dirty = False
        win.close()


def test_preview_flow_panel_scrolls_to_distant_entry_on_normal_project() -> None:
    from ir_test_designer.core.project import new_default_project
    from ir_test_designer.gui.preview_dialog import PreviewDialog

    app = _app()
    project = new_default_project("普通工程远入口")
    project.pages.append(
        PageSpec(
            id="page_far",
            title="远页",
            widgets=[
                WidgetSpec(
                    id="w_far_entry",
                    kind="button",
                    title="远页入口",
                    x=20,
                    y=1400,
                    w=160,
                    h=40,
                    props={"test_entry": True},
                    bind={"flow_id": "flow_main"},
                )
            ],
        )
    )
    dlg = PreviewDialog(project)
    try:
        dlg.show()
        app.processEvents()
        assert dlg.tabs.count() == len(project.pages) + 1
        panel = dlg.flow_panel
        assert panel is not None
        root, _nodes = panel.entries["flow_main"]
        assert root.data(0, Qt.ItemDataRole.UserRole) == "w_far_entry"
        page_index, scroll, target = dlg._widget_locations["w_far_entry"]
        clicked: list[bool] = []
        target.clicked.connect(lambda: clicked.append(True))

        panel.tree.setCurrentItem(root)
        panel.open_page.click()
        app.processEvents()
        assert dlg.tabs.currentIndex() == page_index == 1
        assert dlg.focusWidget() is target
        assert scroll.verticalScrollBar().value() > 0
        visible_rect = QRect(target.mapTo(scroll.viewport(), target.rect().topLeft()), target.size())
        assert scroll.viewport().rect().intersects(visible_rect)
        assert clicked == []
    finally:
        dlg.close()


def test_preview_without_test_entry_keeps_original_page_count() -> None:
    from ir_test_designer.core.project import new_default_project
    from ir_test_designer.gui.preview_dialog import PreviewDialog

    _app()
    project = new_default_project("普通工程")
    assert not any(
        (widget.props or {}).get("test_entry") is True
        for page in project.pages
        for widget in page.widgets
    )
    dlg = PreviewDialog(project)
    try:
        dlg.show()
        _app().processEvents()
        assert dlg.tabs.count() == len(project.pages)
        assert [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())] == [
            page.title for page in project.pages
        ]
        assert dlg.flow_panel is None
        from ir_test_designer.core.responsive_layout import compute_page_base_size

        surface = dlg.tabs.widget(0).widget()
        assert (surface.base_width, surface.base_height) == compute_page_base_size(project.pages[0].widgets)
    finally:
        dlg.close()
