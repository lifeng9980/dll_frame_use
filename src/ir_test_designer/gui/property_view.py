"""Grouped, contract-driven QTreeWidget property editor with multi-select <混合> & safe mixed edits."""
from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
from typing import Any, Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QUndoStack
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QHeaderView,
    QLineEdit,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from ir_test_designer.core.modules import ModuleRegistry
from ir_test_designer.core.project import ProjectSpec, WidgetSpec
from ir_test_designer.core.widgets import WidgetPropDef, WidgetRegistry, create_default_widget_registry
from ir_test_designer.gui.undo_commands import PropertyChangedCmd


MIXED_TEXT = "<混合>"
FPA_METADATA_GROUP = "FPA 工程元数据"
SOURCE_SUMMARY_GROUP = "数据源解析"
SOURCE_SUMMARY_KEY = "source_summary"
LINKAGE_GROUP = "联动配置"

#: WS-1000 §2.6 ``QPropertyView`` metrics: pane minimum size and first column width.
PROPERTY_VIEW_MIN_SIZE = (300, 200)
PROPERTY_LABEL_COLUMN_WIDTH = 150

#: Group titles shown by the inspector, in WS-1000 display order (§2.6).
GROUP_BASIC = "基础属性"
GROUP_GEOMETRY = "坐标大小"
GROUP_APPEARANCE = "外观与行为"
GROUP_BINDING = "数据绑定"

#: Canonical top-level order; anything unexpected is appended in creation order.
GROUP_ORDER: tuple[str, ...] = (
    GROUP_BASIC,
    GROUP_GEOMETRY,
    GROUP_APPEARANCE,
    GROUP_BINDING,
    FPA_METADATA_GROUP,
    SOURCE_SUMMARY_GROUP,
    LINKAGE_GROUP,
)

#: Widget-registry group name -> WS-1000 属性编辑器 group name.
GROUP_ALIASES: dict[str, str] = {
    "几何位置": GROUP_GEOMETRY,
    "外观": GROUP_APPEARANCE,
    "动作": GROUP_BINDING,
    GROUP_BASIC: GROUP_BASIC,
    GROUP_GEOMETRY: GROUP_GEOMETRY,
    GROUP_APPEARANCE: GROUP_APPEARANCE,
    GROUP_BINDING: GROUP_BINDING,
    FPA_METADATA_GROUP: FPA_METADATA_GROUP,
    LINKAGE_GROUP: LINKAGE_GROUP,
}


def group_label(name: str) -> str:
    """Map a property-definition group onto the WS-1000 属性编辑器 group title."""
    return GROUP_ALIASES.get(name, name)


def _nested_prop(props: Mapping[str, Any], key: str) -> Any:
    """Read a dotted ``props`` path such as ``linkage.when_true_enable``."""
    node: Any = props
    for part in key.split("."):
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def _linkage_text(value: Any) -> str:
    """Render a linkage target rule as the comma-separated text the editor shows."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set, frozenset)):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    return str(value)


#: DMM mode -> (resolved mode, unit). Mirrors ``ir_test_runner.project_tools.DMM_MODE_UNITS``
#: so the inspector can label a bound source without importing the runner package into the
#: Designer GUI; agreement between the two tables is guarded by a test.
_DMM_MODE_UNITS: dict[str, tuple[str, str]] = {
    "any": ("dcv", "V"),
    "dcv": ("dcv", "V"),
    "dci": ("dci", "A"),
    "res": ("res", "ohm"),
    "diode": ("diode", "V"),
}

#: FPA/DMM engineering metadata edited here even though the base widget contract does not
#: declare it: (property definition, widget kinds allowed to own it).
_FPA_METADATA_DEFS: tuple[tuple[WidgetPropDef, frozenset[str]], ...] = (
    (
        WidgetPropDef("test_entry", "列入测试流程", FPA_METADATA_GROUP, "bool", False),
        frozenset({"button"}),
    ),
    (
        WidgetPropDef("unit", "单位", FPA_METADATA_GROUP, "str", ""),
        frozenset({"kpi", "plot1d", "number_input"}),
    ),
    (
        WidgetPropDef(
            "gate_action",
            "人工判定动作",
            FPA_METADATA_GROUP,
            "enum",
            "",
            ("", "pass", "retry", "skip", "fail", "toggle_pause", "cancel"),
        ),
        frozenset({"button"}),
    ),
    (
        WidgetPropDef(
            "telemetry_action",
            "后台遥测动作",
            FPA_METADATA_GROUP,
            "enum",
            "",
            ("", "toggle_all", "toggle_power", "toggle_dmm", "start_all", "stop_all"),
        ),
        frozenset({"button"}),
    ),
    (
        WidgetPropDef(
            "run_control",
            "运行控制动作",
            FPA_METADATA_GROUP,
            "enum",
            "",
            ("", "pause", "resume", "stop", "note"),
        ),
        frozenset({"button"}),
    ),
    (
        # Opt-in commit dispatch: only input widgets that own a ``bind.flow`` can commit.
        WidgetPropDef("on_commit", "提交时触发流程", FPA_METADATA_GROUP, "bool", False),
        frozenset({"number_input", "combo", "checkbox", "radio", "slider"}),
    ),
)

#: Opt-in XY / PTC curve fields for ``plot1d``: when both are set, the widget draws the
#: ``list[dict]`` payload 1:1 (real X vs. real Y) instead of a scalar history. The quantile
#: band and companion curves are optional and appended last so the property order is stable.
_PLOT1D_XY_DEFS: tuple[tuple[WidgetPropDef, frozenset[str]], ...] = (
    (WidgetPropDef("x_field", "X 字段", FPA_METADATA_GROUP, "str", ""), frozenset({"plot1d"})),
    (WidgetPropDef("y_field", "Y 字段", FPA_METADATA_GROUP, "str", ""), frozenset({"plot1d"})),
    (WidgetPropDef("x_label", "X 轴标签", FPA_METADATA_GROUP, "str", ""), frozenset({"plot1d"})),
    (WidgetPropDef("y_label", "Y 轴标签", FPA_METADATA_GROUP, "str", ""), frozenset({"plot1d"})),
    (
        WidgetPropDef("band_low_field", "分位带下限字段", FPA_METADATA_GROUP, "str", ""),
        frozenset({"plot1d"}),
    ),
    (
        WidgetPropDef("band_high_field", "分位带上限字段", FPA_METADATA_GROUP, "str", ""),
        frozenset({"plot1d"}),
    ),
    (
        WidgetPropDef("extra_y_fields", "附加曲线字段", FPA_METADATA_GROUP, "str", ""),
        frozenset({"plot1d"}),
    ),
)

#: WS-1000 ``LinkageEditorDlg`` rules exposed on boolean/selection widgets. The keys are
#: dotted so they land under ``props.linkage`` while the inspector keeps one flat row each.
_LINKAGE_DEFS: tuple[tuple[WidgetPropDef, frozenset[str]], ...] = (
    (
        WidgetPropDef(
            "linkage.when_true_enable",
            "开时启用控件",
            LINKAGE_GROUP,
            "str",
            "",
        ),
        frozenset({"checkbox", "radio", "combo"}),
    ),
    (
        WidgetPropDef(
            "linkage.when_true_disable",
            "开时禁用控件",
            LINKAGE_GROUP,
            "str",
            "",
        ),
        frozenset({"checkbox", "radio", "combo"}),
    ),
)


class PropertyTreeView(QTreeWidget):
    """2-column grouped property tree (属性 | 值) supporting single & multi-widget editing."""

    widget_changed = Signal(str)

    def __init__(
        self,
        module_registry: ModuleRegistry,
        widget_registry: WidgetRegistry | None = None,
        undo_stack: QUndoStack | None = None,
        parent: QWidget | None = None,
        *,
        apply_props_fn: Callable[[str, list[tuple[str, dict[str, Any]]]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._mod_reg = module_registry
        self._w_reg = widget_registry or create_default_widget_registry()
        self._undo = undo_stack or QUndoStack(self)
        self._apply_props_fn = apply_props_fn or self._local_apply_props
        self._project: ProjectSpec | None = None
        self._page_id: str = ""
        self._targets: list[WidgetSpec] = []
        self._syncing = False
        self._editors: dict[str, QWidget] = {}

        self.setColumnCount(2)
        # WS-1000 §2.6 ``QPropertyListView``: 表头 ``属性 | 值``，首列固定 150px。
        self.setHeaderLabels(["属性", "值"])
        header = self.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(True)
        self.setColumnWidth(0, PROPERTY_LABEL_COLUMN_WIDTH)
        self.setAlternatingRowColors(True)
        self.setMinimumSize(*PROPERTY_VIEW_MIN_SIZE)

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        if self._targets:
            # The resolved data-source summary depends on the project's flows.
            self._rebuild()

    def inspect_widgets(self, specs: list[WidgetSpec], *, page_id: str = "") -> None:
        if page_id:
            self._page_id = page_id
        self._targets = list(specs)
        self._rebuild()

    def inspect_widget(self, spec: WidgetSpec | None, *, page_id: str = "") -> None:
        self.inspect_widgets([spec] if spec is not None else [], page_id=page_id)

    def _get_prop_value(self, spec: WidgetSpec, key: str) -> Any:
        if key in ("id", "kind", "title", "x", "y", "w", "h", "parent_id"):
            return getattr(spec, key)
        if key in ("flow_id", "command", "param_id", "source"):
            return (spec.bind or {}).get(key, "")
        if key.startswith("linkage."):
            return _linkage_text(_nested_prop(spec.props or {}, key))
        return (spec.props or {}).get(key)

    def _set_prop_snapshot(self, spec: WidgetSpec, key: str, val: Any) -> dict[str, Any]:
        if key in ("title", "x", "y", "w", "h", "parent_id"):
            return {key: val}
        if key in ("flow_id", "command", "param_id", "source"):
            nb = deepcopy(spec.bind or {})
            if val:
                nb[key] = val
            else:
                nb.pop(key, None)
            return {"bind": nb}
        if key.startswith("linkage."):
            np = deepcopy(spec.props or {})
            raw_linkage = np.get("linkage")
            linkage = deepcopy(raw_linkage) if isinstance(raw_linkage, dict) else {}
            sub_key = key.split(".", 1)[1]
            if val in (None, "", [], (), {}):
                linkage.pop(sub_key, None)
            else:
                linkage[sub_key] = val
            if linkage:
                np["linkage"] = linkage
            else:
                np.pop("linkage", None)
            return {"props": np}
        np = deepcopy(spec.props or {})
        np[key] = val
        return {"props": np}

    def _current_snapshot_for_key(self, spec: WidgetSpec, key: str) -> dict[str, Any]:
        if key in ("title", "x", "y", "w", "h", "parent_id"):
            return {key: getattr(spec, key)}
        if key in ("flow_id", "command", "param_id", "source"):
            return {"bind": deepcopy(spec.bind or {})}
        return {"props": deepcopy(spec.props or {})}

    def _common_prop_defs(self) -> list[WidgetPropDef]:
        base = [
            WidgetPropDef("id", "唯一标识", "基础属性", "readonly"),
            WidgetPropDef("kind", "控件类型", "基础属性", "readonly"),
            WidgetPropDef("parent_id", "所属容器", "基础属性", "readonly"),
            WidgetPropDef("x", "X", GROUP_GEOMETRY, "int", 0),
            WidgetPropDef("y", "Y", GROUP_GEOMETRY, "int", 0),
            WidgetPropDef("w", "宽度", GROUP_GEOMETRY, "int", 160),
            WidgetPropDef("h", "高度", GROUP_GEOMETRY, "int", 44),
        ]
        if not self._targets:
            return []
        sets: list[dict[str, WidgetPropDef]] = []
        for t in self._targets:
            if self._w_reg.has(t.kind):
                sets.append({p.key: p for p in self._w_reg.get(t.kind).properties})
            else:
                sets.append({"title": WidgetPropDef("title", "显示文本", "基础属性", "str", "")})
        common_keys = list(sets[0].keys())
        for s in sets[1:]:
            common_keys = [k for k in common_keys if k in s]
        extra = [sets[0][k] for k in common_keys]
        kinds = {t.kind for t in self._targets}
        extra.extend(pdef for pdef, owners in _FPA_METADATA_DEFS if kinds <= owners)
        extra.extend(pdef for pdef, owners in _LINKAGE_DEFS if kinds <= owners)
        # Appended last on purpose: the pre-existing property order stays untouched.
        extra.extend(pdef for pdef, owners in _PLOT1D_XY_DEFS if kinds <= owners)
        return base + extra

    def _make_group(self, name: str) -> QTreeWidgetItem:
        """Create a WS-1000 group header row (灰色标题、不可选中、默认展开)."""
        item = QTreeWidgetItem([name, ""])
        item.setBackground(0, QColor("#e2e8f0"))
        item.setBackground(1, QColor("#e2e8f0"))
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        self.addTopLevelItem(item)
        item.setExpanded(True)
        return item

    @staticmethod
    def _group_rank(name: str) -> tuple[int, str]:
        """Sort key placing the WS-1000 groups first, in blueprint order."""
        try:
            return (GROUP_ORDER.index(name), "")
        except ValueError:
            return (len(GROUP_ORDER), name)

    def group_titles(self) -> list[str]:
        """Return the visible group titles in display order (top-level rows)."""
        return [self.topLevelItem(i).text(0) for i in range(self.topLevelItemCount())]

    def _rebuild(self) -> None:
        self._syncing = True
        self.clear()
        self._editors.clear()
        if not self._targets:
            self._syncing = False
            return

        # 1) 属性定义 -> WS-1000 分组（基础属性 / 坐标大小 / 外观与行为 / 数据绑定 / …）
        grouped: dict[str, list[WidgetPropDef]] = {}
        for pdef in self._common_prop_defs():
            grouped.setdefault(group_label(pdef.group), []).append(pdef)

        summary = self._source_summary()
        if summary:
            grouped.setdefault(SOURCE_SUMMARY_GROUP, [])

        # 2) 按 WS-1000 顺序建组与行（编辑器只创建一次，避免重建抖动）
        for name in sorted(grouped, key=self._group_rank):
            grp = self._make_group(name)
            for pdef in grouped[name]:
                vals = [self._get_prop_value(t, pdef.key) for t in self._targets]
                is_mixed = len({repr(v) for v in vals}) > 1
                val = None if is_mixed else vals[0]

                row = QTreeWidgetItem([pdef.label, ""])
                grp.addChild(row)
                editor = self._make_editor(pdef, val, is_mixed)
                self.setItemWidget(row, 1, editor)
                self._editors[pdef.key] = editor

            if name == SOURCE_SUMMARY_GROUP and summary:
                row = QTreeWidgetItem(["解析结果", ""])
                grp.addChild(row)
                label = QLineEdit(summary, self)
                label.setReadOnly(True)
                label.setObjectName("fpaSourceSummary")
                label.setToolTip(summary)
                self.setItemWidget(row, 1, label)
                self._editors[SOURCE_SUMMARY_KEY] = label

        self._syncing = False

    def _make_editor(self, pdef: WidgetPropDef, val: Any, is_mixed: bool) -> QWidget:
        if pdef.type == "readonly":
            le = QLineEdit(MIXED_TEXT if is_mixed else str(val or ""), self)
            le.setReadOnly(True)
            return le
        if pdef.type == "int":
            sp = QSpinBox(self)
            lo = 40 if pdef.key == "w" else (24 if pdef.key == "h" else -1_000_000)
            sentinel = lo - 1
            sp.setRange(sentinel if is_mixed else lo, 1_000_000)
            if is_mixed:
                sp.setSpecialValueText(MIXED_TEXT)
                sp.setValue(sentinel)
            else:
                sp.setValue(int(val if val is not None else (pdef.default or 0)))

            def _on_spin(v: int, k: str = pdef.key, s: int = sentinel, mixed: bool = is_mixed) -> None:
                if mixed and v == s:
                    return
                self._commit(k, v)

            sp.valueChanged.connect(_on_spin)
            return sp
        if pdef.type == "float":
            dsp = QDoubleSpinBox(self)
            dsp.setRange(-1e9, 1e9)
            dsp.setDecimals(4)
            dsp.setValue(float(val if val is not None else (pdef.default or 0.0)))
            dsp.valueChanged.connect(lambda v, k=pdef.key: self._commit(k, v))
            return dsp
        if pdef.type == "enum" and pdef.choices:
            cb = QComboBox(self)
            if is_mixed:
                cb.addItem(MIXED_TEXT, "__MIXED__")
            for ch in pdef.choices:
                cb.addItem(str(ch), ch)
            empty_index = cb.findData("")
            if empty_index >= 0:
                cb.setItemText(empty_index, "无")
            if not is_mixed:
                cb.setCurrentIndex(max(0, cb.findData(val if val is not None else pdef.default)))

            def _on_enum(_i: int, c: QComboBox = cb, k: str = pdef.key) -> None:
                if c.currentData() != "__MIXED__":
                    self._commit(k, c.currentData())

            cb.currentIndexChanged.connect(_on_enum)
            return cb
        if pdef.type in ("flow_ref", "cmd_ref", "param_ref"):
            cb = QComboBox(self)
            cb.addItem(MIXED_TEXT if is_mixed else "(无)", "__MIXED__" if is_mixed else "")
            if is_mixed:
                cb.addItem("(无)", "")
            if pdef.type == "flow_ref" and self._project is not None:
                for f in self._project.flows:
                    cb.addItem(f"{f.name} ({f.id})", f.id)
            elif pdef.type == "cmd_ref":
                for m in self._mod_reg.list_manual():
                    cb.addItem(f"{m.name} ({m.module_id})", m.module_id)
            elif pdef.type == "param_ref" and self._project is not None:
                for p in self._project.parameters:
                    cb.addItem(f"{p.name} ({p.id})", p.id)
            if not is_mixed:
                idx = cb.findData(val or "")
                cb.setCurrentIndex(max(0, idx))

            def _on_combo(_i: int, c: QComboBox = cb, k: str = pdef.key) -> None:
                data = c.currentData()
                if data == "__MIXED__":
                    return
                self._commit(k, data)

            cb.currentIndexChanged.connect(_on_combo)
            return cb
        if pdef.type == "bool":
            chk = QCheckBox(self)
            if not is_mixed:
                chk.setChecked(bool(val))
            chk.toggled.connect(lambda v, k=pdef.key: self._commit(k, v))
            return chk
        le = QLineEdit("" if is_mixed else str(val or ""), self)
        if is_mixed:
            le.setPlaceholderText(MIXED_TEXT)

        def _on_text(e: QLineEdit = le, k: str = pdef.key, mixed: bool = is_mixed) -> None:
            if mixed and not e.isModified():
                return
            self._commit(k, e.text().strip())

        le.editingFinished.connect(_on_text)
        return le

    # ---------------------------------------------------- FPA/DMM metadata resolution

    @staticmethod
    def _source_candidates(widget: WidgetSpec) -> list[str]:
        """Runtime variable names a widget may resolve to (``bind.source`` first)."""
        raw = (widget.bind or {}).get("source") or (widget.props or {}).get("source")
        text = str(raw or "").strip()
        if not text:
            return []
        names = [text]
        for prefix in ("vars.", "var.", "ctx.", "$"):
            if text.startswith(prefix):
                stripped = text[len(prefix):].strip()
                if stripped and stripped not in names:
                    names.append(stripped)
        if "." in text:
            for part in (text.split(".", 1)[1], text.rsplit(".", 1)[1]):
                part = part.strip()
                if part and part not in names:
                    names.append(part)
        return names

    def _dmm_variables(self) -> dict[str, dict[str, str]]:
        """Map runtime variable -> DMM mode/unit discovered from the project's flows."""
        project = self._project
        if project is None:
            return {}

        def walk(nodes):
            for node in nodes:
                yield node
                yield from walk(node.children or [])

        found: dict[str, dict[str, str]] = {}
        for flow in (*project.flows, *project.subflows):
            for node in walk(flow.nodes):
                if node.module_id != "dmm.read":
                    continue
                params = node.params or {}
                mode = str(params.get("mode") or "dcv").strip().lower() or "dcv"
                normalized, unit = _DMM_MODE_UNITS.get(mode, _DMM_MODE_UNITS["dcv"])
                names: list[str] = []
                mapping = params.get("_output_to_vars")
                if isinstance(mapping, dict):
                    for key in ("value", "voltage_v", "current_a"):
                        name = str(mapping.get(key) or "").strip()
                        if name and name not in names:
                            names.append(name)
                into_var = str(params.get("into_var") or "").strip()
                if into_var and into_var not in names:
                    names.append(into_var)
                for name in names:
                    found.setdefault(name, {"mode": normalized, "unit": unit})
        return found

    def _source_summary(self) -> str:
        """Read-only summary of the bound data source and its resolved DMM mode."""
        summaries: list[str] = []
        dmm: dict[str, dict[str, str]] | None = None
        for target in self._targets:
            candidates = self._source_candidates(target)
            if not candidates:
                continue
            if dmm is None:
                dmm = self._dmm_variables()
            source = candidates[0]
            contract = next((dmm[name] for name in candidates if name in dmm), None)
            if contract is not None:
                text = f"数据源: {source} · DMM 档位: {contract['mode']} ({contract['unit']})"
            elif self._project is None:
                text = f"数据源: {source} · DMM 档位: 无法解析（属性检查器未绑定工程）"
            else:
                text = f"数据源: {source} · DMM 档位: 未解析（流程中没有写入该变量的 dmm.read 节点）"
            if text not in summaries:
                summaries.append(text)
        return " / ".join(summaries)

    def _local_apply_props(self, _page_id: str, updates: list[tuple[str, dict[str, Any]]]) -> None:
        by_id = {t.id: t for t in self._targets}
        for wid, snap in updates:
            spec = by_id.get(wid)
            if spec is not None:
                for k, v in snap.items():
                    setattr(spec, k, deepcopy(v))
                self.widget_changed.emit(wid)
        fw = QApplication.focusWidget()
        if fw is not None and any(fw is ed or ed.isAncestorOf(fw) for ed in self._editors.values()):
            return
        self._rebuild()

    def _commit(self, key: str, new_val: Any) -> None:
        if self._syncing or not self._targets:
            return
        if key == "w":
            new_val = max(40, int(new_val))
        elif key == "h":
            new_val = max(24, int(new_val))
        changes: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for t in self._targets:
            before = self._current_snapshot_for_key(t, key)
            after = self._set_prop_snapshot(t, key, new_val)
            if before != after:
                changes.append((t.id, before, after))
        if changes:
            self._undo.push(
                PropertyChangedCmd(self._page_id, changes, self._apply_props_fn, prop_key=key, text=f"修改属性 {key}")
            )
