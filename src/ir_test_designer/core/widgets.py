"""Pure-Python widget kind contracts and registry (zero Qt imports)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


#: Toolbox header shown first (WS-1000 控件箱「基础控件」).
BASIC_CATEGORY = "基础控件"
#: Toolbox header shown second (WS-1000 控件箱「高级控件」).
ADVANCED_CATEGORY = "高级控件"
#: Display order of the grouped toolbox headers.
PALETTE_CATEGORIES: tuple[str, str] = (BASIC_CATEGORY, ADVANCED_CATEGORY)

#: Alternative spellings accepted by registry lookups and by the widget factory.
#: They are aliases, not extra kinds, so the toolbox never shows duplicates.
KIND_ALIASES: dict[str, str] = {
    "check_box": "checkbox",
    "line_edit": "text_input",
    "log_view": "log",
    "combo_box": "combo",
    "spin_box": "number_input",
    "number": "number_input",
    "slider_bar": "slider",
}


def normalize_kind(kind: str) -> str:
    """Return the canonical kind id for ``kind`` (aliases collapse to canonical ids)."""
    return KIND_ALIASES.get(kind, kind)


@dataclass(frozen=True)
class WidgetPropDef:
    """Typed property definition for a widget kind."""

    key: str
    label: str
    group: str  # 基础属性 | 外观 | 数据绑定 | 动作
    type: str  # str | int | float | bool | enum | color | flow_ref | cmd_ref | param_ref | source_ref
    default: Any = None
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class WidgetKindSpec:
    """Declarative specification of a designer/runner widget kind."""

    kind: str
    display_name: str
    category: str  # 基础控件 | 高级控件
    default_size: tuple[int, int]
    is_container: bool = False
    properties: tuple[WidgetPropDef, ...] = ()


class WidgetRegistry:
    """Registry of widget kinds shared by Designer palette, inspector, and Runner."""

    def __init__(self) -> None:
        self._kinds: dict[str, WidgetKindSpec] = {}

    def register(self, spec: WidgetKindSpec) -> None:
        if not spec.kind:
            raise ValueError("WidgetKindSpec.kind 不能为空")
        self._kinds[normalize_kind(spec.kind)] = spec

    def has(self, kind: str) -> bool:
        return normalize_kind(kind) in self._kinds

    def get(self, kind: str) -> WidgetKindSpec:
        canonical = normalize_kind(kind)
        if canonical not in self._kinds:
            raise KeyError(f"未注册控件类型: {kind}")
        return self._kinds[canonical]

    def list_all(self) -> list[WidgetKindSpec]:
        return list(self._kinds.values())

    def list_by_category(self) -> dict[str, list[WidgetKindSpec]]:
        """Group specs by category, keeping the two WS-1000 toolbox groups first."""
        grouped: dict[str, list[WidgetKindSpec]] = {
            cat: [] for cat in PALETTE_CATEGORIES
        }
        for spec in self._kinds.values():
            grouped.setdefault(spec.category, []).append(spec)
        return {cat: specs for cat, specs in grouped.items() if specs}


def create_default_widget_registry() -> WidgetRegistry:
    """Create the default 17-kind widget registry (13 基础控件 + 4 高级控件)."""
    reg = WidgetRegistry()
    common_title = WidgetPropDef("title", "显示文本", "基础属性", "str", "")
    source_prop = WidgetPropDef("source", "数据源", "数据绑定", "source_ref", "")
    param_prop = WidgetPropDef("param_id", "绑定参数", "数据绑定", "param_ref", "")
    flow_prop = WidgetPropDef("flow_id", "绑定流程", "动作", "flow_ref", "")
    checked_prop = WidgetPropDef("checked", "默认选中", "基础属性", "bool", False)

    specs = (
        # ------------------------------------------------------------ 基础控件
        WidgetKindSpec(
            kind="group_box",
            display_name="分组框",
            category=BASIC_CATEGORY,
            default_size=(280, 200),
            is_container=True,
            properties=(common_title,),
        ),
        WidgetKindSpec(
            kind="label",
            display_name="标签",
            category=BASIC_CATEGORY,
            default_size=(140, 36),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="switch",
            display_name="开关",
            category=BASIC_CATEGORY,
            default_size=(130, 34),
            properties=(
                common_title,
                checked_prop,
                WidgetPropDef("on_color", "打开颜色", "外观", "enum", "green", ("green", "blue")),
                flow_prop,
                param_prop,
            ),
        ),
        WidgetKindSpec(
            kind="button",
            display_name="按钮",
            category=BASIC_CATEGORY,
            default_size=(160, 42),
            properties=(
                common_title,
                WidgetPropDef(
                    "variant",
                    "按钮风格",
                    "外观",
                    "enum",
                    "primary",
                    ("primary", "success", "danger", "default"),
                ),
                flow_prop,
                WidgetPropDef("command", "绑定模块", "动作", "cmd_ref", ""),
            ),
        ),
        WidgetKindSpec(
            kind="radio",
            display_name="单选框",
            category=BASIC_CATEGORY,
            default_size=(140, 32),
            properties=(common_title, checked_prop, param_prop),
        ),
        WidgetKindSpec(
            kind="checkbox",
            display_name="复选框",
            category=BASIC_CATEGORY,
            default_size=(140, 36),
            properties=(common_title, checked_prop, param_prop),
        ),
        WidgetKindSpec(
            kind="text_input",
            display_name="编辑框",
            category=BASIC_CATEGORY,
            default_size=(180, 40),
            properties=(common_title, param_prop),
        ),
        WidgetKindSpec(
            kind="log",
            display_name="多行编辑框",
            category=BASIC_CATEGORY,
            default_size=(320, 140),
            properties=(common_title,),
        ),
        WidgetKindSpec(
            kind="combo",
            display_name="下拉框",
            category=BASIC_CATEGORY,
            default_size=(160, 40),
            properties=(
                common_title,
                param_prop,
                WidgetPropDef("items", "选项列表", "外观", "str", "选项 1,选项 2"),
            ),
        ),
        WidgetKindSpec(
            kind="number_input",
            display_name="数字框",
            category=BASIC_CATEGORY,
            default_size=(160, 40),
            properties=(
                common_title,
                param_prop,
                WidgetPropDef("value", "默认值", "外观", "int", 0),
                WidgetPropDef("min_val", "最小值", "外观", "int", -1_000_000),
                WidgetPropDef("max_val", "最大值", "外观", "int", 1_000_000),
                WidgetPropDef("step", "步长", "外观", "int", 1),
            ),
        ),
        WidgetKindSpec(
            kind="slider",
            display_name="滑动条",
            category=BASIC_CATEGORY,
            default_size=(220, 36),
            properties=(
                common_title,
                param_prop,
                WidgetPropDef("value", "默认值", "外观", "int", 0),
                WidgetPropDef("min_val", "最小值", "外观", "int", 0),
                WidgetPropDef("max_val", "最大值", "外观", "int", 100),
                WidgetPropDef("step", "步长", "外观", "int", 1),
                WidgetPropDef("show_value", "显示数值", "外观", "bool", True),
            ),
        ),
        WidgetKindSpec(
            kind="table",
            display_name="表格视图",
            category=BASIC_CATEGORY,
            default_size=(340, 180),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="status_led",
            display_name="状态灯",
            category=BASIC_CATEGORY,
            default_size=(140, 42),
            properties=(
                common_title,
                source_prop,
                WidgetPropDef("state", "默认状态", "外观", "enum", "on", ("on", "off", "warn", "idle")),
            ),
        ),
        # ------------------------------------------------------------ 高级控件
        WidgetKindSpec(
            kind="plot1d",
            display_name="一维曲线",
            category=ADVANCED_CATEGORY,
            default_size=(420, 240),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="plot2d",
            display_name="二维图像",
            category=ADVANCED_CATEGORY,
            default_size=(460, 300),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="histogram",
            display_name="直方图",
            category=ADVANCED_CATEGORY,
            default_size=(420, 260),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="kpi",
            display_name="KPI 卡片",
            category=ADVANCED_CATEGORY,
            default_size=(150, 64),
            properties=(common_title, source_prop),
        ),
    )
    for spec in specs:
        reg.register(spec)
    return reg
