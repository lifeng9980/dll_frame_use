"""Pure-Python widget kind contracts and registry (zero Qt imports)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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
    category: str  # 容器与基础 | 输入与操作 | 状态与结果 | 科学图表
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
        self._kinds[spec.kind] = spec

    def has(self, kind: str) -> bool:
        return kind in self._kinds

    def get(self, kind: str) -> WidgetKindSpec:
        if kind not in self._kinds:
            raise KeyError(f"未注册控件类型: {kind}")
        return self._kinds[kind]

    def list_all(self) -> list[WidgetKindSpec]:
        return list(self._kinds.values())

    def list_by_category(self) -> dict[str, list[WidgetKindSpec]]:
        grouped: dict[str, list[WidgetKindSpec]] = {}
        for spec in self._kinds.values():
            grouped.setdefault(spec.category, []).append(spec)
        return grouped


def create_default_widget_registry() -> WidgetRegistry:
    """Create the default 12-kind widget registry."""
    reg = WidgetRegistry()
    common_title = WidgetPropDef("title", "显示文本", "基础属性", "str", "")
    source_prop = WidgetPropDef("source", "数据源", "数据绑定", "source_ref", "")
    param_prop = WidgetPropDef("param_id", "绑定参数", "数据绑定", "param_ref", "")

    specs = (
        WidgetKindSpec(
            kind="group_box",
            display_name="分组框",
            category="容器与基础",
            default_size=(280, 200),
            is_container=True,
            properties=(common_title,),
        ),
        WidgetKindSpec(
            kind="label",
            display_name="标签",
            category="容器与基础",
            default_size=(140, 36),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="button",
            display_name="按钮",
            category="输入与操作",
            default_size=(160, 42),
            properties=(
                common_title,
                WidgetPropDef("flow_id", "绑定流程", "动作", "flow_ref", ""),
                WidgetPropDef("command", "绑定模块", "动作", "cmd_ref", ""),
            ),
        ),
        WidgetKindSpec(
            kind="number_input",
            display_name="数字框",
            category="输入与操作",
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
            kind="text_input",
            display_name="编辑框",
            category="输入与操作",
            default_size=(180, 40),
            properties=(common_title, param_prop),
        ),
        WidgetKindSpec(
            kind="combo",
            display_name="下拉框",
            category="输入与操作",
            default_size=(160, 40),
            properties=(
                common_title,
                param_prop,
                WidgetPropDef("items", "选项列表", "外观", "str", "选项 1,选项 2"),
            ),
        ),
        WidgetKindSpec(
            kind="checkbox",
            display_name="复选框",
            category="输入与操作",
            default_size=(140, 36),
            properties=(common_title, param_prop),
        ),
        WidgetKindSpec(
            kind="status_led",
            display_name="状态灯",
            category="状态与结果",
            default_size=(140, 42),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="kpi",
            display_name="KPI 卡片",
            category="状态与结果",
            default_size=(150, 64),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="log",
            display_name="日志框",
            category="状态与结果",
            default_size=(320, 140),
            properties=(common_title,),
        ),
        WidgetKindSpec(
            kind="plot1d",
            display_name="一维曲线",
            category="科学图表",
            default_size=(420, 240),
            properties=(common_title, source_prop),
        ),
        WidgetKindSpec(
            kind="plot2d",
            display_name="二维图像",
            category="科学图表",
            default_size=(460, 300),
            properties=(common_title, source_prop),
        ),
    )
    for spec in specs:
        reg.register(spec)
    return reg
