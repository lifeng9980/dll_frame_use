"""Regression tests for the upgraded 控件箱 (toolbox) and modern widget factory.

Covers the WS-1000 style two-group toolbox (``基础控件`` / ``高级控件``) plus the
modern-painted widgets: toggle switch, status LED, variant buttons, slider, radio,
table and the silx histogram.
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QRadioButton, QSlider, QTableWidget

from ir_test_designer.core.project import WidgetSpec
from ir_test_designer.core.widgets import (
    ADVANCED_CATEGORY,
    BASIC_CATEGORY,
    PALETTE_CATEGORIES,
    create_default_widget_registry,
    normalize_kind,
)
from ir_test_designer.gui.main_window import WidgetBoxTree
from ir_test_designer.gui.widget_factory import (
    BUTTON_VARIANTS,
    ModernStatusLed,
    ModernToggleSwitch,
    ValueSlider,
    create_widget_instance,
)

NEW_KINDS = ("switch", "radio", "slider", "table", "histogram")
LEGACY_KINDS = (
    "group_box",
    "label",
    "button",
    "checkbox",
    "text_input",
    "log",
    "combo",
    "number_input",
    "status_led",
    "kpi",
    "plot1d",
    "plot2d",
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _spec(kind: str, title: str = "", **props) -> WidgetSpec:
    return WidgetSpec(id=f"w_{kind}", kind=kind, title=title or kind, w=200, h=64, props=dict(props))


def _paints(widget) -> None:
    """Render offscreen and assert the widget produced a real pixmap."""
    _app()
    widget.resize(220, 72)
    widget.show()
    pixmap = widget.grab()
    assert not pixmap.isNull()
    assert pixmap.width() > 0 and pixmap.height() > 0
    widget.close()


# --------------------------------------------------------------------- registry
def test_registry_keeps_all_kinds_and_two_toolbox_groups() -> None:
    reg = create_default_widget_registry()
    kinds = [spec.kind for spec in reg.list_all()]

    for kind in LEGACY_KINDS + NEW_KINDS:
        assert reg.has(kind), f"{kind} 未注册"
        assert kind in kinds
    # 既有 12 种 + 新增 5 种 = 17 种，且顺序按控件箱分组排列
    assert len(kinds) == 17
    assert kinds[: len([k for k in kinds if reg.get(k).category == BASIC_CATEGORY])] == [
        spec.kind for spec in reg.list_all() if spec.category == BASIC_CATEGORY
    ]

    grouped = reg.list_by_category()
    assert list(grouped) == list(PALETTE_CATEGORIES) == [BASIC_CATEGORY, ADVANCED_CATEGORY]
    assert [s.kind for s in grouped[BASIC_CATEGORY]] == [
        "group_box",
        "label",
        "switch",
        "button",
        "radio",
        "checkbox",
        "text_input",
        "log",
        "combo",
        "number_input",
        "slider",
        "table",
        "status_led",
    ]
    assert [s.kind for s in grouped[ADVANCED_CATEGORY]] == ["plot1d", "plot2d", "histogram", "kpi"]


def test_registry_display_names_and_legacy_aliases() -> None:
    reg = create_default_widget_registry()
    names = {spec.kind: spec.display_name for spec in reg.list_all()}
    assert names["switch"] == "开关"
    assert names["radio"] == "单选框"
    assert names["slider"] == "滑动条"
    assert names["table"] == "表格视图"
    assert names["histogram"] == "直方图"
    assert names["status_led"] == "状态灯"

    # 备选拼写折叠到既有 kind，不会在控件箱里出现重复条目
    assert normalize_kind("check_box") == "checkbox"
    assert normalize_kind("line_edit") == "text_input"
    assert normalize_kind("log_view") == "log"
    assert normalize_kind("combo_box") == "combo"
    assert normalize_kind("spin_box") == "number_input"
    assert reg.get("check_box").kind == "checkbox"
    assert reg.get("spin_box").kind == "number_input"


def test_button_and_switch_props() -> None:
    reg = create_default_widget_registry()
    button_props = {p.key: p for p in reg.get("button").properties}
    variant = button_props["variant"]
    assert variant.type == "enum"
    assert variant.label == "按钮风格"
    assert variant.default == "primary"
    assert variant.choices == ("primary", "success", "danger", "default")

    switch_props = {p.key: p for p in reg.get("switch").properties}
    assert switch_props["checked"].type == "bool"
    assert switch_props["checked"].default is False
    assert switch_props["flow_id"].type == "flow_ref"
    assert switch_props["param_id"].type == "param_ref"

    slider_props = {p.key: p for p in reg.get("slider").properties}
    assert slider_props["max_val"].default == 100


# ---------------------------------------------------------------------- factory
@pytest.mark.parametrize("kind", NEW_KINDS)
def test_new_kinds_instantiate_and_paint_in_both_modes(kind: str) -> None:
    _app()
    for design_mode in (True, False):
        widget = create_widget_instance(_spec(kind, "测试"), None, design_mode=design_mode)
        assert widget is not None
        _paints(widget)


@pytest.mark.parametrize("kind", LEGACY_KINDS)
def test_legacy_kinds_still_instantiate_and_paint(kind: str) -> None:
    _app()
    widget = create_widget_instance(_spec(kind, "旧控件"), None, design_mode=True)
    _paints(widget)


def test_factory_accepts_legacy_kind_aliases() -> None:
    _app()
    widget = create_widget_instance(_spec("check_box", "启用"), None, design_mode=True)
    assert type(widget).__name__ == "QCheckBox"
    # 别名不会退回成裸 QLabel
    assert widget.__class__.__name__ != "QLabel"


def test_modern_toggle_switch_toggles_and_paints() -> None:
    _app()
    switch = create_widget_instance(_spec("switch", "激光使能", checked=True), None, design_mode=True)
    assert isinstance(switch, ModernToggleSwitch)
    assert switch.isChecked() is True
    assert switch.text() == "激光使能"

    events: list[bool] = []
    switch.toggled.connect(events.append)
    switch.click()
    assert switch.isChecked() is False
    assert events == [False]
    switch.setChecked(True)
    assert switch.isChecked() is True
    assert events == [False, True]

    assert switch.sizeHint().width() >= ModernToggleSwitch.TRACK_WIDTH
    _paints(switch)

    off = ModernToggleSwitch("关闭", checked=False, on_color="blue")
    assert off.isChecked() is False
    assert off.on_color() == "blue"
    _paints(off)


def test_modern_status_led_updates_state_and_paints() -> None:
    _app()
    led = create_widget_instance(_spec("status_led", "探测器电源"), None, design_mode=True)
    assert isinstance(led, ModernStatusLed)
    assert led.state().name() == "#10b981"  # 默认 on
    assert led.is_on() is True

    led.set_state(False)
    assert led.state().name() == "#ef4444"
    assert led.is_on() is False

    led.set_state(True)  # Runner 传 bool 的兼容路径
    assert led.state().name() == "#10b981"

    led.set_state("amber")
    assert led.state().name() == "#f59e0b"
    led.set_state("#2563eb")
    assert led.state().name() == "#2563eb"
    led.set_state("idle")
    assert led.state().name() == "#94a3b8"
    led.set_state(None)
    assert led.state().name() == "#94a3b8"

    led.setText("探测器电源 正常")
    assert led.text() == "探测器电源 正常"
    _paints(led)


def test_status_led_keeps_runner_label_contract() -> None:
    """Runner 只认 ``QLabel`` + ``setText``：现代 LED 必须保留该契约。"""
    _app()
    led = create_widget_instance(_spec("status_led", "探测器电源"), None, design_mode=False)
    assert isinstance(led, QLabel)
    assert isinstance(led, ModernStatusLed)

    # Runner 的 _render_value 分支：样式表 + "● 标题 值" 文案
    led.setStyleSheet("background:#ecfdf5; color:#047857; border:1px solid #6ee7b7; border-radius:4px;")
    led.setText("● 探测器电源 是")
    assert led.text() == "探测器电源 是"
    assert led.state().name() == "#10b981"

    led.setText("● 探测器电源 否")
    assert led.state().name() == "#ef4444"
    _paints(led)


@pytest.mark.parametrize("variant", ["primary", "success", "danger", "default"])
def test_button_variant_styles(variant: str) -> None:
    _app()
    button = create_widget_instance(_spec("button", "上电", variant=variant), None, design_mode=True)
    assert isinstance(button, QPushButton)
    base = BUTTON_VARIANTS[variant][0]
    assert base in button.styleSheet()
    assert "border-radius" in button.styleSheet()
    assert "hover" in button.styleSheet()
    assert "pressed" in button.styleSheet()
    _paints(button)


def test_button_variant_falls_back_to_primary() -> None:
    _app()
    button = create_widget_instance(_spec("button", "未知风格", variant="unknown"), None, design_mode=True)
    assert BUTTON_VARIANTS["primary"][0] in button.styleSheet()


def test_slider_has_live_value_readout() -> None:
    _app()
    slider = create_widget_instance(_spec("slider", "功率设定", value=40, max_val=100), None, design_mode=True)
    assert isinstance(slider, ValueSlider)
    assert isinstance(slider.slider, QSlider)
    assert slider.value() == 40
    assert slider.readout is not None and slider.readout.text() == "40"

    seen: list[int] = []
    slider.valueChanged.connect(seen.append)
    slider.setValue(75)
    assert slider.value() == 75
    assert slider.readout.text() == "75"
    assert seen == [75]
    _paints(slider)


def test_radio_button_renders() -> None:
    _app()
    radio = create_widget_instance(_spec("radio", "连续模式", checked=True), None, design_mode=True)
    assert isinstance(radio, QRadioButton)
    assert radio.isChecked() is True
    _paints(radio)


def test_table_preview_is_read_only_in_design_mode() -> None:
    _app()
    table = create_widget_instance(_spec("table", "监测表"), None, design_mode=True)
    assert isinstance(table, QTableWidget)
    assert (table.rowCount(), table.columnCount()) == (3, 3)
    assert [table.horizontalHeaderItem(c).text() for c in range(3)] == ["参数", "数值", "单位"]
    assert table.editTriggers() == QTableWidget.EditTrigger.NoEditTriggers
    assert table.item(0, 0).text() == "功率"
    _paints(table)

    runtime = create_widget_instance(_spec("table", "监测表"), None, design_mode=False)
    assert runtime.editTriggers() != QTableWidget.EditTrigger.NoEditTriggers
    runtime.close()


def test_histogram_uses_design_card_then_silx_in_runtime() -> None:
    _app()
    card = create_widget_instance(_spec("histogram", "灰度直方图"), None, design_mode=True)
    assert type(card).__name__ == "_ChartPreview"
    assert "直方图" in card.tag_label.text()
    assert card.bars is not None
    _paints(card)

    runtime = create_widget_instance(_spec("histogram", "灰度直方图"), None, design_mode=False)
    # silx 的直方图宿主就是 Plot1D（addHistogram/getHistogram）
    assert hasattr(runtime, "addHistogram")
    runtime.close()


# ------------------------------------------------------------------ widget box
def test_widget_box_shows_two_expanded_groups_with_all_entries() -> None:
    _app()
    reg = create_default_widget_registry()
    tree = WidgetBoxTree(reg)

    assert tree.group_titles() == [BASIC_CATEGORY, ADVANCED_CATEGORY]
    assert tree.iconSize().width() == 24

    for index in (0, 1):
        header = tree.topLevelItem(index)
        assert header.isExpanded() is True
        assert header.childCount() > 0
        assert header.data(0, WidgetBoxTree.GROUP_ROLE) == tree.group_titles()[index]

    kinds = [item.data(0, Qt.ItemDataRole.UserRole)[0] for item in tree.entries()]
    assert kinds == [spec.kind for spec in reg.list_all()]
    for item in tree.entries():
        assert not item.icon(0).isNull()
        assert item.text(0)

    # 兼容旧断言：扁平条目数（分组标题对其透明）
    assert tree.topLevelItemCount() == len(reg.list_all())
    tree.close()


def test_widget_box_drag_payload_and_double_click_add() -> None:
    _app()
    tree = WidgetBoxTree(create_default_widget_registry())
    added: list[tuple[str, str, int, int]] = []
    tree.widget_activated.connect(lambda *args: added.append(args))

    # 两个分组里的每个条目都能双击添加
    for item in tree.entries():
        tree._on_double_click(item, 0)
    assert len(added) == len(tree.entries())
    assert {kind for kind, *_ in added} == {item.data(0, Qt.ItemDataRole.UserRole)[0] for item in tree.entries()}

    # 分组标题不是控件条目：没有拖拽载荷，双击也不添加
    header = tree.topLevelItem(0)
    assert tree.item_mime(header) is None
    tree._on_double_click(header, 0)
    assert len(added) == len(tree.entries())

    switch_item = tree.find_entry("switch")
    assert switch_item is not None
    payload = json.loads(bytes(tree.item_mime(switch_item).data("application/x-ir-widget")).decode("utf-8"))
    assert payload == {"kind": "switch", "title": "开关", "w": 130, "h": 34}
    tree.close()
