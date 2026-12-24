"""WS-1000 1:1 pixel-level parity: 控件箱 / 画布 / 属性编辑器 / 主题（offscreen）.

Covers ``tmp/ws1000-ui-blueprint.md``:

* §2.2 ``QWidgetBoxView`` — ``minimumSize(200, 200)`` + ``StyledBar("控件箱")`` +
  24x24 真实素材图标 / 交替行底色 / ``NoFrame`` / ``PerPixel`` 滚动；
* §2.3 ``QFormWidgetView`` — ``Ctrl+C/X/V`` / ``Del`` / ``Ctrl+A`` / ``Ctrl+Arrow``（可撤销）；
* §2.4 ``QActionToolBar`` — 撤销/重做 + 11 对齐的**原版**图标文件名（16x16 素材 1:1 渲染）；
* §2.5 ``QDesignerFormHost`` — 双击就地 ``QLineEdit`` 文本编辑，提交进撤销栈；
* §2.6 ``QPropertyView`` — ``minimumSize(300, 200)`` + ``属性 | 值`` + ``setColumnWidth(0, 150)``
  + WS-1000 分组顺序（保留 FPA 元数据与数据源解析）；
* 主题导出向后兼容与「零缺失资源」QSS。
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtCore import QEvent, QPointF, Qt, qInstallMessageHandler
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QFrame, QLineEdit, QToolButton, QWidget

from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import (
    ScriptSpec,
    WidgetSpec,
    load_project,
    new_default_project,
    save_project,
)
from ir_test_designer.core.project import project_revision as core_project_revision
from ir_test_designer.core.project import project_write_lock as core_project_write_lock
from ir_test_designer.gui import ws_theme
from ir_test_designer.gui.canvas_view import (
    INLINE_EDITOR_QSS,
    NUDGE_SHORTCUTS,
    PageCanvasView,
)
from ir_test_designer.gui.main_window import (
    ALIGN_ACTIONS,
    PROPERTY_VIEW_MIN_SIZE,
    TOOLBAR_ICON_SIZE,
    WIDGET_BOX_MIN_SIZE,
    WS_TOOLBAR_ICONS,
    IrTestDesignerWindow,
    QActionToolBar,
    QPropertyView,
    QWidgetBoxView,
    _widget_box_icon,
    project_revision,
    ws_toolbar_icon,
)
from ir_test_designer.gui.property_view import (
    GROUP_BASIC,
    GROUP_BINDING,
    GROUP_GEOMETRY,
    GROUP_ORDER,
    FPA_METADATA_GROUP,
    SOURCE_SUMMARY_GROUP,
    SOURCE_SUMMARY_KEY,
    PropertyTreeView,
)

ROOT = Path(__file__).resolve().parents[1]
FPA_PROJECT = ROOT / "examples" / "ws1000-fpa-production"

#: §2.4 exact icon filenames shipped by ``shared.dll`` for every toolbar action.
EXPECTED_TOOLBAR_ICONS = {
    "undo": "undo.png",
    "redo": "redo.png",
    "left": "left.png",
    "center_v": "v-center.png",
    "right": "right.png",
    "top": "top.png",
    "center_h": "h-center.png",
    "bottom": "bottom.png",
    "distribute_v": "v-same-spaced.png",
    "distribute_h": "h-same-spaced.png",
    "same_width": "same-width.png",
    "same_height": "same-height.png",
    "same_size": "same-rect.png",
}


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _double_click(widget) -> None:
    event = QMouseEvent(
        QEvent.Type.MouseButtonDblClick,
        QPointF(8, 8),
        QPointF(8, 8),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, event)


def _canvas(widgets: list[WidgetSpec]) -> tuple[PageCanvasView, list[WidgetSpec]]:
    from PySide6.QtGui import QUndoStack

    from ir_test_designer.core.project import PageSpec

    _app()
    stack = QUndoStack()
    canvas = PageCanvasView(stack)
    canvas.resize(1000, 700)
    page = PageSpec(id="page_parity", title="一致性", widgets=widgets)
    canvas.set_page(page)
    canvas.show()
    stack.clear()
    return canvas, page.widgets


# --------------------------------------------------------------------- §2.2 控件箱


def test_widget_box_view_matches_qwidgetboxview_metrics() -> None:
    _app()
    win = IrTestDesignerWindow()
    try:
        assert isinstance(win.widget_box_view, QWidgetBoxView)
        assert win.widget_box_view.objectName() == "QWidgetBoxView"
        assert WIDGET_BOX_MIN_SIZE == (200, 200)
        assert win.widget_box_view.minimumSize().width() == 200
        assert win.widget_box_view.minimumSize().height() == 200

        # StyledBar("控件箱") + WidgetBoxTreeWidget（§2.2 控件树度量）
        assert win.widget_box_view.styled_bar.objectName() == "StyledBar"
        assert win.widget_box_view.title() == "控件箱"
        tree = win.widget_box
        assert tree.objectName() == "WidgetBoxTreeWidget"
        assert tree.iconSize().width() == 24 and tree.iconSize().height() == 24
        assert tree.alternatingRowColors() is True
        assert tree.frameShape() == QFrame.Shape.NoFrame
        assert tree.verticalScrollMode() == tree.verticalScrollMode().ScrollPerPixel
        assert tree.isHeaderHidden() is True
        assert tree.textElideMode() == Qt.TextElideMode.ElideMiddle
        assert tree.rootIsDecorated() is True
        assert tree.dragEnabled() is True
    finally:
        win.dirty = False
        win.close()


def test_widget_box_entries_use_extracted_ws1000_icons() -> None:
    _app()
    win = IrTestDesignerWindow()
    try:
        entries = win.widget_box.entries()
        assert entries
        for item in entries:
            icon = item.icon(0)
            assert not icon.isNull(), item.text(0)
            assert icon.availableSizes(), item.text(0)
        # 原版素材映射：button -> shared/pushbutton.png（同一像素数据，无矢量替换）
        expected = ws_theme.ws_icon("shared/pushbutton.png")
        actual = _widget_box_icon("button", 24)
        assert not expected.isNull()
        assert actual.pixmap(24, 24).toImage() == expected.pixmap(24, 24).toImage()
        # group_box / label / checkbox 同样来自 shared.dll 素材
        for kind, asset in (
            ("group_box", "shared/groupbox.png"),
            ("label", "shared/label.png"),
            ("checkbox", "shared/checkbox.png"),
        ):
            expected = ws_theme.ws_icon(asset)
            assert not expected.isNull(), asset
            assert _widget_box_icon(kind, 24).pixmap(24, 24).toImage() == expected.pixmap(24, 24).toImage(), kind
    finally:
        win.dirty = False
        win.close()


# ----------------------------------------------------------------- §2.3/§2.4 工具条


def test_action_toolbar_wires_exact_ws1000_icon_files() -> None:
    _app()
    assert WS_TOOLBAR_ICONS == EXPECTED_TOOLBAR_ICONS
    win = IrTestDesignerWindow()
    try:
        toolbar = win.action_toolbar
        assert isinstance(toolbar, QActionToolBar)
        assert toolbar.objectName() == "QActionToolBar"

        # 13 个动作按 §2.4 顺序：撤销/重做 + 11 对齐
        assert [act.text() for act in win.align_actions] == [label for _m, label, _t in ALIGN_ACTIONS]
        assert len(win.align_actions) == 11
        assert [spec[0] for spec in ALIGN_ACTIONS] == [
            "left",
            "center_v",
            "right",
            "top",
            "center_h",
            "bottom",
            "distribute_v",
            "distribute_h",
            "same_width",
            "same_height",
            "same_size",
        ]

        # 每个动作的图标 == 原版 16x16 素材（逐像素相同），不存在空图标
        for key, filename in WS_TOOLBAR_ICONS.items():
            reference = ws_theme.ws_icon(filename)
            assert not reference.isNull(), filename
            icon = ws_toolbar_icon(key)
            assert not icon.isNull(), key
            assert icon.pixmap(TOOLBAR_ICON_SIZE, TOOLBAR_ICON_SIZE).toImage() == reference.pixmap(
                TOOLBAR_ICON_SIZE, TOOLBAR_ICON_SIZE
            ).toImage(), key

        assert TOOLBAR_ICON_SIZE == 16
        undo_icon = win.act_undo.icon()
        redo_icon = win.act_redo.icon()
        assert undo_icon.pixmap(16, 16).toImage() == ws_theme.ws_icon("undo.png").pixmap(16, 16).toImage()
        assert redo_icon.pixmap(16, 16).toImage() == ws_theme.ws_icon("redo.png").pixmap(16, 16).toImage()

        # 24x24 按钮 + 16x16 图标（素材原生尺寸，无横向放大模糊）
        buttons = toolbar.findChildren(QToolButton)
        assert len(buttons) == 13
        for button in buttons:
            assert (button.width(), button.height()) == (24, 24)
            assert (button.iconSize().width(), button.iconSize().height()) == (16, 16)
    finally:
        win.dirty = False
        win.close()


def test_canvas_exposes_all_formmanager_shortcuts() -> None:
    _app()
    win = IrTestDesignerWindow()
    try:
        sequences = {action.shortcut().toString() for action in win.canvas._shortcut_actions}
        assert {"Ctrl+C", "Ctrl+X", "Ctrl+V", "Ctrl+A", "Del"} <= sequences
        assert {sequence for sequence, _dx, _dy in NUDGE_SHORTCUTS} <= sequences
        assert [sequence for sequence, _dx, _dy in NUDGE_SHORTCUTS] == [
            "Ctrl+Left",
            "Ctrl+Right",
            "Ctrl+Up",
            "Ctrl+Down",
        ]
    finally:
        win.dirty = False
        win.close()


def test_nudge_shortcut_moves_one_pixel_and_undoes() -> None:
    _app()
    canvas, widgets = _canvas([WidgetSpec(id="w_a", kind="button", title="A", x=40, y=32, w=120, h=40)])
    canvas.select_widget("w_a")  # Ctrl+Arrow 仅在画布自身持焦时生效
    canvas.setFocus()

    for key, expected in (
        (Qt.Key.Key_Left, (39, 32)),
        (Qt.Key.Key_Right, (40, 32)),
        (Qt.Key.Key_Up, (40, 31)),
        (Qt.Key.Key_Down, (40, 32)),
    ):
        event = _key_event(key, Qt.KeyboardModifier.ControlModifier)
        QApplication.sendEvent(canvas, event)
        rect = canvas._items["w_a"].geometry()
        assert (rect.x(), rect.y()) == expected, key

    assert canvas.nudge_selected(-1, 0) is True
    assert canvas.undo_stack.count() == 1
    assert canvas.undo() is True
    rect = canvas._items["w_a"].geometry()
    assert (rect.x(), rect.y()) == (40, 32)
    assert widgets[0].x == 40


def _key_event(key, modifiers) -> "object":
    from PySide6.QtGui import QKeyEvent

    return QKeyEvent(QEvent.Type.KeyPress, key, modifiers)


# --------------------------------------------------------------------- §2.5 画布


def test_double_click_opens_inline_editor_and_commits_through_undo() -> None:
    _app()
    win = IrTestDesignerWindow()
    win.show()
    _app().processEvents()
    try:
        widget = win.project.pages[0].widgets[0]
        canvas = win.canvas
        win.undo_stack.clear()

        assert isinstance(canvas.inline_editor, QLineEdit)
        assert canvas.inline_editor.isHidden() is True
        assert canvas.inline_editor.styleSheet() == INLINE_EDITOR_QSS
        assert INLINE_EDITOR_QSS == "QLineEdit{border-width:0;border-style:outset}"

        _double_click(canvas._items[widget.id])
        assert canvas.inline_target == widget.id
        assert canvas.inline_editor.isVisible() is True
        assert canvas.inline_editor.text() == widget.title
        assert canvas.inline_editor.geometry().width() <= widget.w
        assert canvas.inline_editor.geometry().width() > 0

        # 编辑期间画布剪贴板快捷键停用，否则会抢走 Ctrl+A/Ctrl+V 等文本按键
        clipboard_actions = [
            action
            for action in canvas._shortcut_actions
            if action.shortcutContext() == Qt.ShortcutContext.WidgetWithChildrenShortcut
        ]
        assert clipboard_actions and all(action.isEnabled() is False for action in clipboard_actions)

        canvas.inline_editor.setText("就地编辑文本")
        canvas.inline_editor.returnPressed.emit()
        assert widget.title == "就地编辑文本"
        assert canvas.inline_editor.isHidden() is True
        assert all(action.isEnabled() is True for action in clipboard_actions)
        assert win.undo_stack.count() == 1
        assert win.inspector._editors["title"].text() == "就地编辑文本"

        win.undo_stack.undo()
        assert widget.title == "运行主流程"
        win.undo_stack.redo()
        assert widget.title == "就地编辑文本"
    finally:
        win.dirty = False
        win.close()


def test_inline_editor_handles_every_text_kind_and_skips_others() -> None:
    _app()
    editable = ["button", "label", "group_box", "checkbox", "radio", "kpi"]
    others = ["number_input", "combo", "text_input", "log", "table", "switch", "plot1d"]
    widgets = [
        WidgetSpec(id=f"w_{kind}", kind=kind, title=f"{kind} 文本", x=20 + 10 * i, y=20, w=120, h=40)
        for i, kind in enumerate(editable + others)
    ]
    canvas, _specs = _canvas(widgets)

    for kind in editable:
        wid = f"w_{kind}"
        assert canvas.supports_inline_edit(wid) is True, kind
        assert canvas.begin_inline_edit(wid) is True, kind
        assert canvas.inline_editor.text() == f"{kind} 文本"
        canvas.inline_editor.setText(f"{kind} 已改")
        assert canvas.commit_inline_edit() is True, kind
        assert canvas._spec_by_id(wid).title == f"{kind} 已改"

    for kind in others:
        wid = f"w_{kind}"
        assert canvas.supports_inline_edit(wid) is False, kind
        assert canvas.begin_inline_edit(wid) is False, kind
    assert canvas.inline_editor.isHidden() is True


def test_inline_editor_escape_cancels_and_blank_is_ignored() -> None:
    _app()
    widgets = [WidgetSpec(id="w_a", kind="label", title="原标题", x=20, y=20, w=120, h=32)]
    canvas, _specs = _canvas(widgets)

    assert canvas.begin_inline_edit("w_a") is True
    canvas.inline_editor.setText("临时文本")
    QApplication.sendEvent(canvas, _key_event(Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    assert canvas.inline_target == ""
    assert canvas.inline_editor.isHidden() is True
    assert canvas._spec_by_id("w_a").title == "原标题"
    assert canvas.undo_stack.count() == 0

    assert canvas.begin_inline_edit("w_a") is True
    canvas.inline_editor.setText("   ")
    assert canvas.commit_inline_edit() is False
    assert canvas._spec_by_id("w_a").title == "原标题"
    assert canvas.undo_stack.count() == 0

    # 原文未改动时不产生撤销记录
    assert canvas.begin_inline_edit("w_a") is True
    assert canvas.commit_inline_edit() is False
    assert canvas.undo_stack.count() == 0


# ------------------------------------------------------------------ §2.6 属性编辑器


def _inspector(project=None) -> PropertyTreeView:
    _app()
    view = PropertyTreeView(create_default_registry())
    if project is not None:
        view.set_project(project)
    return view


def test_property_view_matches_qpropertyview_metrics_and_groups() -> None:
    _app()
    win = IrTestDesignerWindow()
    try:
        pane = win.property_view
        assert isinstance(pane, QPropertyView)
        assert pane.objectName() == "QPropertyView"
        assert PROPERTY_VIEW_MIN_SIZE == (300, 200)
        assert pane.minimumSize().width() == 300
        assert pane.minimumSize().height() == 200
        assert pane.title() == "属性编辑器"
        assert pane.styled_bar.objectName() == "StyledBar"
        assert pane.content is win.inspector

        tree = win.inspector
        assert [tree.headerItem().text(i) for i in range(tree.columnCount())] == ["属性", "值"]
        assert tree.columnWidth(0) == 150
        assert tree.alternatingRowColors() is True

        # 选中一个按钮后按 WS-1000 顺序分组
        widget = win.project.pages[0].widgets[0]
        win.canvas.select_widget(widget.id)
        titles = tree.group_titles()
        assert titles[:3] == [GROUP_BASIC, GROUP_GEOMETRY, "外观与行为"]
        assert titles == [GROUP_BASIC, GROUP_GEOMETRY, "外观与行为", GROUP_BINDING, FPA_METADATA_GROUP]
        assert GROUP_ORDER[:5] == (GROUP_BASIC, GROUP_GEOMETRY, "外观与行为", GROUP_BINDING, FPA_METADATA_GROUP)

        rows = {
            tree.topLevelItem(i).text(0): [
                tree.topLevelItem(i).child(j).text(0) for j in range(tree.topLevelItem(i).childCount())
            ]
            for i in range(tree.topLevelItemCount())
        }
        assert rows[GROUP_BASIC][:3] == ["唯一标识", "控件类型", "所属容器"]
        assert rows[GROUP_GEOMETRY] == ["X", "Y", "宽度", "高度"]
        assert rows[GROUP_BINDING] == ["绑定流程", "绑定模块"]
        assert rows[FPA_METADATA_GROUP] == ["列入测试流程", "人工判定动作", "后台遥测动作", "运行控制动作"]
        # 行为保留：混合值与编辑回写仍走原撤销栈
        assert tree._editors["title"].text() == widget.title
        assert tree._editors["gate_action"].currentData() == ""
    finally:
        win.dirty = False
        win.close()


def test_property_view_keeps_fpa_metadata_and_source_summary() -> None:
    project = load_project(FPA_PROJECT)
    view = _inspector(project)

    kpi = next(
        widget
        for page in project.pages
        for widget in page.widgets
        if widget.kind == "kpi" and (widget.bind or {}).get("source") == "dmm_voltage"
    )
    view.inspect_widget(kpi)
    # kpi 没有「外观与行为」属性：分组按定义存在与否出现，数据源解析永远在最后
    assert view.group_titles() == [
        GROUP_BASIC,
        GROUP_GEOMETRY,
        GROUP_BINDING,
        FPA_METADATA_GROUP,
        SOURCE_SUMMARY_GROUP,
    ]
    assert "unit" in view._editors
    summary = view._editors[SOURCE_SUMMARY_KEY]
    assert summary.isReadOnly()
    assert summary.text() == "数据源: dmm_voltage · DMM 档位: diode (V)"
    assert view._editors["unit"].text() == "V"

    # 数据绑定组仍承载绑定字段，FPA 动作组仍保留人工判定动作
    button = next(
        widget
        for page in project.pages
        for widget in page.widgets
        if widget.kind == "button" and (widget.props or {}).get("gate_action")
    )
    view.inspect_widget(button)
    assert view.group_titles() == [GROUP_BASIC, GROUP_GEOMETRY, "外观与行为", GROUP_BINDING, FPA_METADATA_GROUP]
    assert view._editors["gate_action"].currentData() == button.props["gate_action"]
    assert "unit" not in view._editors


# -------------------------------------------------------------------------- 主题


def test_theme_public_exports_are_backward_compatible() -> None:
    for name in (
        "ASSETS_DIR",
        "ICONS_DIR",
        "QSS_DIR",
        "load_designer_qss",
        "load_runner_qss",
        "ws_icon",
        "list_available_icons",
    ):
        assert hasattr(ws_theme, name), name
        assert name in ws_theme.__all__
    from pathlib import Path as _Path

    assert isinstance(ws_theme.ASSETS_DIR, _Path) and ws_theme.ASSETS_DIR.is_dir()
    assert ws_theme.ICONS_DIR.is_dir() and ws_theme.QSS_DIR.is_dir()
    assert ws_theme.list_available_icons()


@pytest.mark.parametrize("dark", [False, True])
def test_runner_qss_has_crisp_shell_sections(dark: bool) -> None:
    qss = ws_theme.load_runner_qss(dark=dark)
    for selector in ("#tabBar", "#titleBar", "#contentFrame", "#tabBar > QPushButton:checked"):
        assert selector in qss, (dark, selector)
    assert "#6877D4" in qss
    assert "url(:/" not in qss
    assert "qrc:/" not in qss
    if dark:
        assert "#212228" in qss
        assert qss != ws_theme.load_runner_qss(dark=False)


def test_designer_qss_polishes_styledbar_toolbar_and_splitter() -> None:
    qss = ws_theme.load_designer_qss()
    for fragment in (
        "#StyledBar",
        "QLabel#StyledBar",
        "#QActionToolBar",
        "#WidgetBoxTreeWidget",
        "#QPropertyView",
        "#TabBarEx",
        "NaviBar",
        "#404142",
        "QSplitter::handle",
        "alternate-background-color",
    ):
        assert fragment in qss, fragment
    assert "url(:/" not in qss
    assert "qrc:/" not in qss


def test_applying_both_sheets_emits_no_resource_warnings() -> None:
    _app()
    messages: list[str] = []
    previous = qInstallMessageHandler(lambda _mode, _ctx, message: messages.append(message))
    try:
        host = QWidget()
        missing_icon = ws_theme.ws_icon("definitely-not-a-real-icon.png")
        assert missing_icon.isNull()
        for sheet in (ws_theme.load_designer_qss(), ws_theme.load_runner_qss(), ws_theme.load_runner_qss(dark=True)):
            host.setStyleSheet(sheet)
            host.ensurePolished()
            host.style().unpolish(host)
            host.style().polish(host)
        win = IrTestDesignerWindow()
        win.show()
        _app().processEvents()
        win.dirty = False
        win.close()
        host.deleteLater()
    finally:
        qInstallMessageHandler(previous)

    offenders = [
        message
        for message in messages
        if "url(" in message or "Could not parse stylesheet" in message or "No such file" in message
    ]
    assert offenders == []


# ------------------------------------------------------- 回归：保存/冲突/可达性/快捷键


def test_inline_edit_is_committed_by_ctrl_s_without_unfocusing(tmp_path: Path) -> None:
    """双击就地编辑后不失焦直接 ``Ctrl+S``：新标题必须落盘（不再丢失最后一笔）。"""
    _app()
    win = IrTestDesignerWindow()
    win.show()
    _app().processEvents()
    try:
        win.project_dir = tmp_path
        win.save_current_project()
        assert win.dirty is False

        widget = win.project.pages[0].widgets[0]
        canvas = win.canvas
        assert canvas.supports_inline_edit(widget.id) is True

        _double_click(canvas._items[widget.id])
        assert canvas.inline_target == widget.id
        canvas.inline_editor.setText("Ctrl+S 提交的标题")
        # 关键点：不失焦、不回车，直接保存（等同于按下 Ctrl+S）
        win.save_current_project()

        assert canvas.inline_target == ""
        assert canvas.inline_editor.isHidden() is True
        assert widget.title == "Ctrl+S 提交的标题"
        assert win.dirty is False
        assert win.undo_stack.count() == 1

        reopened = load_project(tmp_path)
        assert reopened.pages[0].widgets[0].title == "Ctrl+S 提交的标题"
    finally:
        win.dirty = False
        win.close()


def test_external_mcp_edit_is_not_silently_overwritten(tmp_path: Path) -> None:
    """外部（MCP）改写 project.json 后，设计器默认拒绝静默覆盖。"""
    _app()
    win = IrTestDesignerWindow()
    try:
        win.project_dir = tmp_path
        win.save_current_project()
        assert win._loaded_revision == project_revision(tmp_path)

        # 模拟 MCP edit_ws_project：直接改磁盘上的工程清单
        external = load_project(tmp_path)
        external.pages[0].widgets[0].title = "MCP 外部标题"
        save_project(external, tmp_path)
        external_revision = project_revision(tmp_path)
        assert external_revision != win._loaded_revision

        # 设计器内另有一笔未保存修改
        widget = win.project.pages[0].widgets[0]
        widget.title = "设计器内标题"
        win._mark_dirty()

        asked: list[str] = []

        def _refuse(disk_revision: str) -> bool:
            asked.append(disk_revision)
            return False

        win._confirm_overwrite_on_conflict = _refuse  # type: ignore[method-assign]
        win.save_current_project()

        assert asked == [external_revision]
        assert project_revision(tmp_path) == external_revision
        assert load_project(tmp_path).pages[0].widgets[0].title == "MCP 外部标题"
        assert win.dirty is True

        # 明确确认后才覆盖，并刷新磁盘基线
        win._confirm_overwrite_on_conflict = lambda _rev: True  # type: ignore[method-assign]
        win.save_current_project()
        assert load_project(tmp_path).pages[0].widgets[0].title == "设计器内标题"
        assert win.dirty is False
        assert win._loaded_revision == project_revision(tmp_path)
    finally:
        win.dirty = False
        win.close()


def test_fpa_page_canvas_minimum_size_reaches_1024x680_widgets() -> None:
    """``1024×680`` FPA 页面的控件全部可滚动到达（min size >= 1056×712）。"""
    from PySide6.QtGui import QUndoStack

    from ir_test_designer.core.project import PageSpec

    _app()
    win = IrTestDesignerWindow()
    try:
        win.open_project(FPA_PROJECT)
        assert win.page_tabs.count() >= 1

        canvases: list[PageCanvasView] = []
        for index in range(win.page_tabs.count()):
            scroll = win.page_tabs.widget(index)
            canvas = scroll.widget()
            assert isinstance(canvas, PageCanvasView)
            canvases.append(canvas)
            page_id = scroll.property("page_id")
            max_right, max_bottom = canvas.canvas_content_bounds()
            # 最小尺寸 = max(960/640, 最右/最下控件 + 32)，控件永不落在滚动区之外
            assert canvas.minimumWidth() >= max(960, max_right + 32), page_id
            assert canvas.minimumHeight() >= max(640, max_bottom + 32), page_id
            assert canvas.minimumWidth() >= max_right, page_id
            assert canvas.minimumHeight() >= max_bottom, page_id

        # 生产页：最右/最下控件正好落在 1024×680 画布边缘
        production = next(c for c in canvases if c.page_id == "page_fpa_production")
        assert production.canvas_content_bounds() == (1024, 680)
        assert production.minimumSize().width() >= 1056
        assert production.minimumSize().height() >= 712

        # 空页面/小页面保持 WS-1000 默认下限 960×640
        empty = PageCanvasView(QUndoStack())
        try:
            assert (empty.minimumWidth(), empty.minimumHeight()) == (960, 640)
            empty.set_page(PageSpec(id="page_empty", title="空"))
            assert (empty.minimumWidth(), empty.minimumHeight()) == (960, 640)
            empty.set_page(
                PageSpec(
                    id="page_wide",
                    title="大页面",
                    widgets=[WidgetSpec(id="w_big", kind="label", title="B", x=1200, y=900, w=200, h=60)],
                )
            )
            assert empty.canvas_content_bounds() == (1400, 960)
            assert (empty.minimumWidth(), empty.minimumHeight()) == (1432, 992)
        finally:
            empty.deleteLater()
    finally:
        win.dirty = False
        win.close()


def test_design_mode_false_disables_shortcuts_and_blocks_edits() -> None:
    """``design_mode=False``（预览/发布）：编辑快捷键失效，变更槽位全部拒绝。"""
    canvas, widgets = _canvas([WidgetSpec(id="w_a", kind="button", title="A", x=40, y=32, w=120, h=40)])
    canvas.select_widget("w_a")

    canvas.set_design_mode(False)
    assert canvas._design_mode is False
    assert canvas._shortcut_actions
    assert all(action.isEnabled() is False for action in canvas._shortcut_actions)

    assert canvas.delete_selected() is False
    assert canvas.nudge_selected(1, 0) is False
    assert canvas.nudge_selected(0, 1) is False
    assert canvas.cut_selected() == []
    assert canvas.paste_clipboard() == []
    assert canvas.begin_inline_edit("w_a") is False
    assert canvas.inline_target == ""

    assert len(widgets) == 1
    rect = canvas._items["w_a"].geometry()
    assert (rect.x(), rect.y()) == (40, 32)
    assert canvas.undo_stack.count() == 0
    # 只读操作仍然可用
    assert canvas.copy_selected()

    canvas.set_design_mode(True)
    assert all(action.isEnabled() is True for action in canvas._shortcut_actions)
    assert canvas.nudge_selected(1, 0) is True
    assert canvas.undo_stack.count() == 1


# ------------------------------------------- 回归：多工程基线 / 锁内校验 / 另存为 / 预览模式


def _write_project(project_dir: Path, name: str, widget_title: str) -> object:
    """Create a real on-disk project (distinct ``project_id``) for multi-project tests."""
    project_dir.mkdir(parents=True, exist_ok=True)
    project = new_default_project(name)
    project.pages[0].widgets[0].title = widget_title
    save_project(project, project_dir)
    return project


def test_gui_reuses_core_revision_and_lock_apis() -> None:
    """GUI 不得自带 revision 实现：必须直接用 core 的（revision 覆盖外部脚本）。"""
    from ir_test_designer.gui import main_window as mw

    assert mw.project_revision is core_project_revision
    assert mw.project_write_lock is core_project_write_lock


def test_switching_back_to_an_open_project_keeps_its_own_revision(tmp_path: Path) -> None:
    """P1-1: A→B→A 不得把 A 的基线重新哈希成磁盘上的最新版本。"""
    _app()
    dir_a = tmp_path / "proj_a"
    dir_b = tmp_path / "proj_b"
    _write_project(dir_a, "工程A", "A0")
    _write_project(dir_b, "工程B", "B0")

    win = IrTestDesignerWindow()
    try:
        project_a = win.open_project(dir_a)
        a_id = project_a.project_id
        base_a = win._project_revisions[a_id]
        assert base_a and win._loaded_revision == base_a

        win.open_project(dir_b)
        assert win.project.project_id != a_id

        # 外部（MCP）改写 A 的清单：a0 -> a1
        external = load_project(dir_a)
        external.pages[0].widgets[0].title = "A1 外部标题"
        save_project(external, dir_a)
        a1 = project_revision(dir_a)
        assert a1 != base_a

        # 切回 A：只恢复内存里记录的 a0（绝不重新哈希磁盘）
        win.switch_active_project(a_id)
        assert win.project.project_id == a_id
        assert win._project_revisions[a_id] == base_a
        assert win._loaded_revision == base_a

        win.project.pages[0].widgets[0].title = "A 设计器标题"
        prompts: list[str] = []

        def _refuse(rev: str) -> bool:
            prompts.append(rev)
            return False

        win._confirm_overwrite_on_conflict = _refuse  # type: ignore[method-assign]
        assert win.save_current_project() is False

        assert prompts == [a1]
        assert project_revision(dir_a) == a1
        assert load_project(dir_a).pages[0].widgets[0].title == "A1 外部标题"
    finally:
        win.dirty = False
        win.close()


def test_save_holds_project_write_lock_across_check_and_write(tmp_path: Path, monkeypatch) -> None:
    """P1-2: [读磁盘 revision → 写入] 必须整体位于 ``project_write_lock`` 内。"""
    from ir_test_designer.gui import main_window as mw

    _app()
    win = IrTestDesignerWindow()
    try:
        win.project_dir = tmp_path
        assert win.save_current_project() is True

        events: list[tuple[str, Path]] = []

        @contextmanager
        def probe_lock(target, *args, **kwargs):
            events.append(("lock_enter", Path(target)))
            with core_project_write_lock(target, *args, **kwargs):
                yield
            events.append(("lock_exit", Path(target)))

        def probe_revision(target, **kwargs):
            events.append(("revision", Path(target)))
            return core_project_revision(target, **kwargs)

        def probe_save(project, target, **kwargs):
            events.append(("save", Path(target)))
            return save_project(project, target, **kwargs)

        monkeypatch.setattr(mw, "project_write_lock", probe_lock)
        monkeypatch.setattr(mw, "project_revision", probe_revision)
        monkeypatch.setattr(mw, "save_project", probe_save)

        win.project.pages[0].widgets[0].title = "锁内校验并写入"
        assert win.save_current_project() is True

        kinds = [kind for kind, _path in events]
        # 恰好一把锁；读 revision 与 save_project（含写后重取 revision）都在锁内
        assert kinds == ["lock_enter", "revision", "save", "revision", "lock_exit"]
        assert {path for _kind, path in events} == {tmp_path.resolve()}
        assert load_project(tmp_path).pages[0].widgets[0].title == "锁内校验并写入"
    finally:
        win.dirty = False
        win.close()


def test_external_script_edit_is_detected_even_when_manifest_is_unchanged(tmp_path: Path) -> None:
    """P1-3: 只改外部 ``scripts/*.py``（project.json 字节不变）也必须触发冲突。"""
    _app()
    project_dir = tmp_path / "proj_script"
    script_content = "def run(ctx, inputs, params):\n    return {'value': 1}\n"
    project = new_default_project("脚本工程")
    project.scripts = [
        ScriptSpec(id="scr_calc", name="自定义计算", path="scripts/custom_calc.py", content=script_content)
    ]
    save_project(project, project_dir)
    script_path = project_dir / "scripts" / "custom_calc.py"
    assert script_path.read_text(encoding="utf-8") == script_content

    win = IrTestDesignerWindow()
    try:
        win.open_project(project_dir)
        baseline = win._loaded_revision
        assert baseline
        manifest_before = (project_dir / "project.json").read_bytes()

        # 只改 .py：清单字节完全不变
        script_path.write_text(
            "def run(ctx, inputs, params):\n    # 外部 MCP 修改\n    return {'value': 2}\n",
            encoding="utf-8",
        )
        assert (project_dir / "project.json").read_bytes() == manifest_before
        external_revision = core_project_revision(project_dir)
        assert external_revision != baseline

        win.project.pages[0].widgets[0].title = "设计器内标题"
        win._mark_dirty()
        prompts: list[str] = []

        def _refuse(rev: str) -> bool:
            prompts.append(rev)
            return False

        win._confirm_overwrite_on_conflict = _refuse  # type: ignore[method-assign]
        assert win.save_current_project() is False

        assert prompts == [external_revision]
        assert "外部 MCP 修改" in script_path.read_text(encoding="utf-8")
        assert (project_dir / "project.json").read_bytes() == manifest_before
        assert win.dirty is True
    finally:
        win.dirty = False
        win.close()


def test_save_as_rejection_keeps_original_project_dir(tmp_path: Path, monkeypatch) -> None:
    """P2-2: 另存为到已存在的工程并拒绝覆盖 → 目录与磁盘内容都不变。"""
    from ir_test_designer.gui import main_window as mw

    _app()
    dir_a = tmp_path / "proj_a"
    dir_b = tmp_path / "proj_b"
    _write_project(dir_a, "工程A", "A0")
    _write_project(dir_b, "工程B", "B0")
    resolved_a = dir_a.resolve()
    resolved_b = dir_b.resolve()
    manifest_b_before = (resolved_b / "project.json").read_bytes()

    win = IrTestDesignerWindow()
    try:
        win.open_project(dir_a)
        assert win.project_dir == resolved_a
        monkeypatch.setattr(
            mw.QFileDialog,
            "getExistingDirectory",
            staticmethod(lambda *args, **kwargs: str(resolved_b)),
        )

        prompts: list[str] = []

        def _refuse(rev: str) -> bool:
            prompts.append(rev)
            return False

        win._confirm_overwrite_on_conflict = _refuse  # type: ignore[method-assign]
        win.project.pages[0].widgets[0].title = "A 新标题"
        win._mark_dirty()

        assert win.save_project_as_dialog() is False
        assert len(prompts) == 1
        assert win.project_dir == resolved_a
        assert win.config_page._project_dir == resolved_a
        assert (resolved_b / "project.json").read_bytes() == manifest_b_before
        assert load_project(resolved_b).pages[0].widgets[0].title == "B0"
        assert win.dirty is True

        # 确认覆盖后才真正切换目录并写入
        win._confirm_overwrite_on_conflict = lambda _rev: True  # type: ignore[method-assign]
        assert win.save_project_as_dialog() is True
        assert win.project_dir == resolved_b
        assert win.config_page._project_dir == resolved_b
        assert load_project(resolved_b).pages[0].widgets[0].title == "A 新标题"
        assert win._loaded_revision == core_project_revision(resolved_b)
        assert win.dirty is False
    finally:
        win.dirty = False
        win.close()


def test_save_as_into_the_same_dir_still_checks_the_revision(tmp_path: Path, monkeypatch) -> None:
    """另存为选回当前目录时不得绕过冲突检查（旧实现会重置基线后静默覆盖）。"""
    from ir_test_designer.gui import main_window as mw

    _app()
    project_dir = tmp_path / "proj_same"
    _write_project(project_dir, "同目录工程", "T0")
    resolved = project_dir.resolve()

    win = IrTestDesignerWindow()
    try:
        win.open_project(project_dir)
        base = win._loaded_revision
        assert base

        external = load_project(project_dir)
        external.pages[0].widgets[0].title = "T1 外部"
        save_project(external, project_dir)
        external_revision = core_project_revision(project_dir)
        assert external_revision != base

        monkeypatch.setattr(
            mw.QFileDialog,
            "getExistingDirectory",
            staticmethod(lambda *args, **kwargs: str(resolved)),
        )
        win.project.pages[0].widgets[0].title = "T2 设计器"
        win._mark_dirty()

        prompts: list[str] = []

        def _refuse(rev: str) -> bool:
            prompts.append(rev)
            return False

        win._confirm_overwrite_on_conflict = _refuse  # type: ignore[method-assign]
        assert win.save_project_as_dialog() is False
        assert prompts == [external_revision]
        assert win.project_dir == resolved
        assert load_project(project_dir).pages[0].widgets[0].title == "T1 外部"

        win._confirm_overwrite_on_conflict = lambda _rev: True  # type: ignore[method-assign]
        assert win.save_project_as_dialog() is True
        assert load_project(project_dir).pages[0].widgets[0].title == "T2 设计器"
    finally:
        win.dirty = False
        win.close()


def test_preview_mode_blocks_palette_insert_and_undo() -> None:
    """P2-3: ``design_mode=False`` 时控件箱激活与 ``Ctrl+Z`` 都不得改动工程。"""
    _app()
    win = IrTestDesignerWindow()
    try:
        win.show()
        _app().processEvents()
        canvas = win.canvas
        win.undo_stack.clear()

        # 设计模式下先做一笔可撤销操作
        assert canvas.add_widget("button", "可撤销控件") is not None
        count = len(win.project.pages[0].widgets)
        assert win.undo_stack.canUndo() is True
        win._sync_undo_actions()
        assert win.act_undo.isEnabled() is True

        canvas.set_design_mode(False)
        assert canvas.design_mode is False
        win._sync_undo_actions()
        assert win.act_undo.isEnabled() is False
        assert win.act_redo.isEnabled() is False

        # 控件箱双击/激活：不得插入控件
        win.widget_box.widget_activated.emit("button", "预览插入", 120, 40)
        assert len(win.project.pages[0].widgets) == count

        # 撤销动作：不得回退（既未删掉刚加的控件，也未推进 undo 栈）
        win.act_undo.trigger()
        assert len(win.project.pages[0].widgets) == count
        assert win.undo() is False
        assert win.undo_stack.index() == 1

        # 恢复设计模式后可正常撤销
        canvas.set_design_mode(True)
        win._sync_undo_actions()
        assert win.act_undo.isEnabled() is True
        win.act_undo.trigger()
        assert len(win.project.pages[0].widgets) == count - 1
        assert win.undo_stack.index() == 0
    finally:
        win.dirty = False
        win.close()


def test_designer_and_runner_controls_share_effective_rendered_appearance() -> None:
    """比较实际渲染主色，同时验证流程树跟随 Runner 切换深浅主题。"""
    from collections import Counter

    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QVBoxLayout

    from ir_test_designer.gui.flow_panel import FlowPanel
    from ir_test_designer.gui.widget_factory import create_widget_instance

    app = _app()

    def dominant_color(widget) -> int:
        app.processEvents()
        image = widget.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
        counts = Counter(pixel for pixel in image.constBits().cast("I") if pixel >> 24 == 255)
        assert counts, widget.objectName() or type(widget).__name__
        return counts.most_common(1)[0][0]

    def host(*, runner: bool = False, content_frame: bool = False) -> tuple[QWidget, QVBoxLayout]:
        container = QWidget()
        if content_frame:
            container.setObjectName("contentFrame")
        container.setStyleSheet(
            ws_theme.load_runner_qss(dark=False) if runner else ws_theme.load_designer_qss()
        )
        layout = QVBoxLayout(container)
        container.resize(480, 420)
        return container, layout

    table_spec = WidgetSpec(id="w_table_parity", kind="table", title="表格", w=300, h=200)
    button_spec = WidgetSpec(
        id="w_primary_parity", kind="button", title="运行", w=120, h=36, props={"variant": "primary"}
    )

    hosts: list[QWidget] = []
    try:
        design_host, design_layout = host()
        hosts.append(design_host)
        design_table = create_widget_instance(table_spec, design_host, design_mode=True)
        design_button = create_widget_instance(button_spec, design_host, design_mode=True)
        design_layout.addWidget(design_table)
        design_layout.addWidget(design_button)

        runner_host, runner_layout = host(runner=True, content_frame=True)
        hosts.append(runner_host)
        runtime_table = create_widget_instance(table_spec, runner_host, design_mode=False)
        runtime_button = create_widget_instance(button_spec, runner_host, design_mode=False)
        runner_layout.addWidget(runtime_table)
        runner_layout.addWidget(runtime_button)

        flow_host, flow_layout = host(runner=True)
        hosts.append(flow_host)
        flow_panel = FlowPanel(new_default_project("一致性"), flow_host)
        flow_layout.addWidget(flow_panel)

        for container in hosts:
            container.show()
        app.processEvents()

        design_header_color = dominant_color(design_table.horizontalHeader())
        runtime_header_color = dominant_color(runtime_table.horizontalHeader())
        flow_header_color = dominant_color(flow_panel.tree.header())
        design_button_color = dominant_color(design_button)
        runtime_button_color = dominant_color(runtime_button)
        flow_button_color = dominant_color(flow_panel.open_page)

        assert design_header_color == runtime_header_color == flow_header_color
        assert design_button_color == runtime_button_color == flow_button_color
        for header in (design_table.horizontalHeader(), runtime_table.horizontalHeader(), flow_panel.tree.header()):
            assert header.height() >= header.fontMetrics().height()

        for dark in (True, False):
            theme = ws_theme.load_runner_qss(dark=dark)
            runner_host.setStyleSheet(theme)
            flow_host.setStyleSheet(theme)
            header_color = dominant_color(runtime_table.horizontalHeader())
            assert dominant_color(flow_panel.tree.header()) == header_color
            assert (header_color != design_header_color) == dark
    finally:
        for container in hosts:
            container.close()
            container.deleteLater()
