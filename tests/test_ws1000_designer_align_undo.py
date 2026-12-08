"""WS-1000 1:1 Designer alignment toolbar, undo/redo & canvas shortcuts (offscreen).

Covers ``tmp/ws1000-ui-blueprint.md`` §2.3–2.5: the 11 ``FormManager.Same.*``
alignment/sizing operations, the undo/redo facade, the clipboard/keyboard layer
(``Ctrl+C/X/V``, ``Del``, ``Ctrl+A``, ``Ctrl+Arrow``) and the ``QActionToolBar``
icons exposed by ``IrTestDesignerWindow``.
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeyEvent, QUndoStack
from PySide6.QtWidgets import QApplication, QFrame, QToolButton

from ir_test_designer.core.project import PageSpec, WidgetSpec
from ir_test_designer.gui.canvas_view import PageCanvasView
from ir_test_designer.gui.main_window import IrTestDesignerWindow, QActionToolBar


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _geom(canvas: PageCanvasView, widget_id: str) -> tuple[int, int, int, int]:
    rect = canvas._items[widget_id].geometry()
    return (rect.x(), rect.y(), rect.width(), rect.height())


def _edge_widgets() -> list[WidgetSpec]:
    """Primary A + B/C used by the 6 edge/centre and 3 same-size checks."""
    return [
        WidgetSpec(id="w_a", kind="button", title="A", x=40, y=32, w=120, h=40),
        WidgetSpec(id="w_b", kind="button", title="B", x=200, y=96, w=64, h=64),
        WidgetSpec(id="w_c", kind="button", title="C", x=360, y=200, w=80, h=24),
    ]


def _spacing_widgets() -> list[WidgetSpec]:
    """Three same-size widgets so equal-gap and equal-pitch agree exactly."""
    return [
        WidgetSpec(id="w_a", kind="button", title="A", x=40, y=32, w=80, h=40),
        WidgetSpec(id="w_b", kind="button", title="B", x=160, y=96, w=80, h=40),
        WidgetSpec(id="w_c", kind="button", title="C", x=400, y=200, w=80, h=40),
    ]


def _canvas(widgets: list[WidgetSpec]) -> tuple[PageCanvasView, PageSpec, QUndoStack]:
    _app()
    stack = QUndoStack()
    canvas = PageCanvasView(stack)
    canvas.resize(1280, 800)
    page = PageSpec(id="page_align", title="对齐页", widgets=widgets)
    canvas.set_page(page)
    stack.clear()
    return canvas, page, stack


#: operation -> expected ``(x, y, w, h)`` for (A, B, C) from :func:`_edge_widgets`.
EDGE_CASES: dict[str, tuple[tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]]] = {
    # 左对齐：以主选 A 的左边缘 40 对齐
    "align_left": ((40, 32, 120, 40), (40, 96, 64, 64), (40, 200, 80, 24)),
    # 垂直居中：A 的垂直中心 cy=(32+71)//2=51
    "align_v_center": ((40, 31, 120, 40), (200, 19, 64, 64), (360, 39, 80, 24)),
    # 右对齐：A 的右边缘 right=159
    "align_right": ((40, 32, 120, 40), (96, 96, 64, 64), (80, 200, 80, 24)),
    # 上对齐：A 的顶边 top=32
    "align_top": ((40, 32, 120, 40), (200, 32, 64, 64), (360, 32, 80, 24)),
    # 水平居中：A 的水平中心 cx=(40+159)//2=99
    "align_h_center": ((39, 32, 120, 40), (67, 96, 64, 64), (59, 200, 80, 24)),
    # 下对齐：A 的底边 bottom=71
    "align_bottom": ((40, 32, 120, 40), (200, 8, 64, 64), (360, 48, 80, 24)),
    # 相同宽度 / 相同高度 / 相同大小
    "same_width": ((40, 32, 120, 40), (200, 96, 120, 64), (360, 200, 120, 24)),
    "same_height": ((40, 32, 120, 40), (200, 96, 64, 40), (360, 200, 80, 40)),
    "same_geometry": ((40, 32, 120, 40), (200, 96, 120, 40), (360, 200, 120, 40)),
}

#: spacing operation -> expected ``(x, y, w, h)`` for (A, B, C) from :func:`_spacing_widgets`.
SPACING_CASES: dict[str, tuple[tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]]] = {
    # 横向等间隔：首尾固定，间隙 = (400 - (40+80) - 80) / 2 = 100 -> B.x = 220
    "distribute_h_spaced": ((40, 32, 80, 40), (220, 96, 80, 40), (400, 200, 80, 40)),
    # 纵向等间隔：首尾固定，间隙 = (200 - (32+40) - 40) / 2 = 44 -> B.y = 116
    "distribute_v_spaced": ((40, 32, 80, 40), (160, 116, 80, 40), (400, 200, 80, 40)),
}


def test_all_eleven_alignment_operations_produce_exact_geometry() -> None:
    _app()
    for op_name, expected in EDGE_CASES.items():
        canvas, _page, _stack = _canvas(_edge_widgets())
        canvas.select_widgets({"w_a", "w_b", "w_c"}, primary="w_a")
        assert getattr(canvas, op_name)() is True, op_name
        assert _geom(canvas, "w_a") == expected[0], op_name
        assert _geom(canvas, "w_b") == expected[1], op_name
        assert _geom(canvas, "w_c") == expected[2], op_name

    for op_name, expected in SPACING_CASES.items():
        canvas, _page, _stack = _canvas(_spacing_widgets())
        canvas.select_widgets({"w_a", "w_b", "w_c"}, primary="w_a")
        assert getattr(canvas, op_name)() is True, op_name
        assert _geom(canvas, "w_a") == expected[0], op_name
        assert _geom(canvas, "w_b") == expected[1], op_name
        assert _geom(canvas, "w_c") == expected[2], op_name


def test_alignment_requires_two_widgets_and_spacing_requires_three() -> None:
    _app()
    canvas, _page, _stack = _canvas(_spacing_widgets())

    canvas.select_widget("w_a")
    assert canvas.align_left() is False
    assert canvas.align_v_center() is False
    assert canvas.align_right() is False
    assert canvas.align_top() is False
    assert canvas.align_h_center() is False
    assert canvas.align_bottom() is False
    assert canvas.same_width() is False
    assert canvas.same_height() is False
    assert canvas.same_geometry() is False
    assert canvas.distribute_v_spaced() is False
    assert canvas.distribute_h_spaced() is False

    canvas.select_widgets({"w_a", "w_b"}, primary="w_a")
    assert canvas.align_left() is True
    canvas.select_widgets({"w_a", "w_b"}, primary="w_a")
    assert canvas.distribute_h_spaced() is False
    assert canvas.distribute_v_spaced() is False


def test_undo_restores_and_redo_reapplies_exact_geometry() -> None:
    _app()
    canvas, _page, _stack = _canvas(_edge_widgets())
    canvas.select_widgets({"w_a", "w_b", "w_c"}, primary="w_a")
    before = {wid: _geom(canvas, wid) for wid in ("w_a", "w_b", "w_c")}
    assert canvas.can_undo() is False
    assert canvas.can_redo() is False

    assert canvas.align_right() is True
    after = {wid: _geom(canvas, wid) for wid in ("w_a", "w_b", "w_c")}
    assert after != before
    assert canvas.can_undo() is True
    assert canvas.can_redo() is False

    assert canvas.undo() is True
    assert {wid: _geom(canvas, wid) for wid in ("w_a", "w_b", "w_c")} == before
    assert canvas.can_undo() is False
    assert canvas.can_redo() is True

    assert canvas.redo() is True
    assert {wid: _geom(canvas, wid) for wid in ("w_a", "w_b", "w_c")} == after
    assert canvas.undo() is True
    assert canvas.undo() is False  # stack exhausted


def test_copy_cut_paste_select_all_delete_and_context_menu() -> None:
    _app()
    canvas, page, _stack = _canvas(_edge_widgets())
    canvas.select_widget("w_a")

    copied = canvas.copy_selected()
    assert len(copied) == 1 and copied[0]["id"] == "w_a"
    pasted = canvas.paste_clipboard()
    assert len(pasted) == 1
    assert pasted[0].id != "w_a"
    assert (pasted[0].x, pasted[0].y) == (40 + 16, 32 + 16)
    assert canvas.selected_widget_ids() == [pasted[0].id]
    assert canvas.undo() is True
    assert len(page.widgets) == 3

    # 剪切：复制 + 删除（可撤销）
    canvas.select_widget("w_b")
    assert len(canvas.cut_selected()) == 1
    assert all(w.id != "w_b" for w in page.widgets)
    assert canvas.undo() is True
    assert any(w.id == "w_b" for w in page.widgets)
    assert canvas.redo() is True

    # 全选 + 删除 + 撤销
    canvas.select_all()
    assert set(canvas.selected_widget_ids()) == {"w_a", "w_c"}
    assert len(canvas.selected_widget_ids()) == 2
    assert canvas.delete_selected() is True
    assert page.widgets == []
    assert canvas.undo() is True
    assert {w.id for w in page.widgets} == {"w_a", "w_c"}

    menu = canvas._build_context_menu(QPoint(5, 5))
    texts = [action.text() for action in menu.actions()]
    for label in ("复制 (Ctrl+C)", "剪切 (Ctrl+X)", "粘贴 (Ctrl+V)", "删除 (Del)", "全选 (Ctrl+A)"):
        assert label in texts

    shortcuts = {action.shortcut().toString() for action in canvas._shortcut_actions}
    assert {"Ctrl+C", "Ctrl+X", "Ctrl+V", "Ctrl+A", "Del"} <= shortcuts

    # Synthetic key events exercise the same clipboard path as real shortcuts.
    canvas.select_widget("w_a")
    QApplication.sendEvent(canvas, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier))
    assert canvas.clipboard_data()[0]["id"] == "w_a"
    count = len(page.widgets)
    QApplication.sendEvent(canvas, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier))
    assert len(page.widgets) == count + 1
    QApplication.sendEvent(canvas, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier))
    assert len(canvas.selected_widget_ids()) == len(page.widgets)
    QApplication.sendEvent(canvas, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier))
    assert page.widgets == []


def test_nudge_selected_and_ctrl_arrow_keyboard_shortcut() -> None:
    _app()
    canvas, _page, _stack = _canvas(_edge_widgets())
    canvas.select_widget("w_a")

    assert canvas.nudge_selected(8, 0) is True
    assert _geom(canvas, "w_a") == (48, 32, 120, 40)
    assert canvas.undo() is True
    assert _geom(canvas, "w_a") == (40, 32, 120, 40)

    # Ctrl+Left/Right/Up/Down nudge the selection by 1px; Shift raises it to GRID_SIZE.
    event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.ControlModifier)
    QApplication.sendEvent(canvas, event)
    assert _geom(canvas, "w_a") == (39, 32, 120, 40)

    event = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_Down,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    QApplication.sendEvent(canvas, event)
    assert _geom(canvas, "w_a") == (39, 40, 120, 40)


def test_main_window_exposes_alignment_toolbar_with_non_null_icons() -> None:
    _app()
    win = IrTestDesignerWindow()
    try:
        toolbar = win.action_toolbar
        assert isinstance(toolbar, QActionToolBar)
        assert toolbar.objectName() == "QActionToolBar"

        assert len(win.align_actions) == 11
        assert [act.text() for act in win.align_actions] == [
            "左对齐",
            "垂直居中",
            "右对齐",
            "上对齐",
            "水平居中",
            "下对齐",
            "纵向等间隔对齐",
            "横向等间隔对齐",
            "相同宽度",
            "相同高度",
            "相同大小",
        ]

        # 撤销/重做 + 11 个对齐动作，全部带非空图标（shared/ 原版素材）。
        for act in (win.act_undo, win.act_redo, *win.align_actions):
            icon = act.icon()
            assert icon is not None and not icon.isNull(), act.text()
        assert "Ctrl+Z" in [seq.toString() for seq in win.act_undo.shortcuts()]
        assert "Ctrl+Y" in [seq.toString() for seq in win.act_redo.shortcuts()]

        # 工具条承载 13 个 24x24 图标按钮 + 1 条分隔线。
        assert len(toolbar.findChildren(QToolButton)) == 13
        assert len(toolbar.findChildren(QFrame)) >= 1
        for button in toolbar.findChildren(QToolButton):
            assert button.size().width() == 24 and button.size().height() == 24

        # 画布使用 WS-1000 视图（多选 + 剪贴板 + 撤销门面）。
        assert isinstance(win.canvas, PageCanvasView)
        assert hasattr(win.canvas, "selected_widget_ids")
        assert win.project is not None
    finally:
        win.dirty = False
        win.close()
