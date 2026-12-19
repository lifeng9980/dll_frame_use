"""3-pane WS-1000-style structured step-tree flow editor with QUndoStack."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.modules import ModuleRegistry, ParamDef
from ir_test_designer.core.project import FlowNodeSpec, FlowSpec, ProjectSpec, new_id


EXECUTION_LABELS: tuple[tuple[str, str], ...] = (
    ("on_prev_success", "前置流程单元成功则执行"),
    ("always", "总是执行"),
    ("on_prev_fail", "前置流程单元失败则执行"),
)
EXECUTION_TO_CN = dict(EXECUTION_LABELS)

RESULT_LABELS: tuple[tuple[str, str], ...] = (
    ("self", "操作本身"),
    ("force_pass", "强制成功"),
    ("invert", "结果取反"),
)
RESULT_TO_CN = dict(RESULT_LABELS)

SLOT_MODULES = {"flow.branch.then", "flow.branch.else"}


def format_params_summary(node: FlowNodeSpec) -> str:
    """Return a concise single-line parameter summary for the tree column."""
    if not node.params:
        return ""
    parts = [f"{k}={v}" for k, v in node.params.items()]
    text = ", ".join(parts)
    return text if len(text) <= 48 else text[:45] + "..."


class _FlowNodesCmd(QUndoCommand):
    """Undoable snapshot command for structural or property edits on a FlowSpec."""

    def __init__(
        self,
        editor: FlowEditor,
        flow: FlowSpec,
        before: list[FlowNodeSpec],
        after: list[FlowNodeSpec],
        text: str,
        select_id: str | None = None,
        before_select_id: str | None = None,
    ) -> None:
        super().__init__(text)
        self._editor = editor
        self._flow = flow
        self._before = before
        self._after = after
        self._select_id = select_id
        self._before_select_id = before_select_id

    def redo(self) -> None:
        self._flow.nodes = deepcopy(self._after)
        self._editor._after_undo_redo(self._flow, self._select_id)

    def undo(self) -> None:
        self._flow.nodes = deepcopy(self._before)
        self._editor._after_undo_redo(self._flow, self._before_select_id)


class FlowEditor(QWidget):
    """3-pane WS-1000-style flow orchestrator: Palette | Step Tree | Inline Inspector."""

    node_selected = Signal(object)  # FlowNodeSpec | None
    flow_modified = Signal()
    back_requested = Signal()

    def __init__(
        self,
        registry: ModuleRegistry,
        undo_stack: QUndoStack | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._registry = registry
        self._undo = undo_stack or QUndoStack(self)
        self._project: ProjectSpec | None = None
        self._flow: FlowSpec | None = None
        self._item_to_node: dict[int, tuple[FlowNodeSpec, list[FlowNodeSpec]]] = {}
        self._syncing_props = False
        self._current_node: FlowNodeSpec | None = None
        self._param_widgets: dict[str, tuple[ParamDef, QComboBox, QWidget]] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        root.addWidget(splitter, 1)

        # ---- Left Pane: Categorized Module Palette ----
        left = QWidget(splitter)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(2, 2, 2, 2)
        left_lay.addWidget(QLabel("单元库 (双击插入)", left))
        self.ed_search = QLineEdit(left)
        self.ed_search.setPlaceholderText("搜索模块名称/ID...")
        left_lay.addWidget(self.ed_search)
        self.palette_tree = QTreeWidget(left)
        self.palette_tree.setHeaderHidden(True)
        left_lay.addWidget(self.palette_tree, 1)
        left.setMinimumWidth(190)
        splitter.addWidget(left)

        # ---- Center Pane: Toolbar + Step Tree ----
        center = QWidget(splitter)
        center_lay = QVBoxLayout(center)
        center_lay.setContentsMargins(2, 2, 2, 2)

        bar = QHBoxLayout()
        self.btn_back_canvas = QPushButton("← 返回画布", center)
        self.btn_back_canvas.setToolTip("切回界面设计三栏画布工作区")
        self.flow_combo = QComboBox(center)
        self.flow_combo.setMinimumWidth(220)
        self.flow_combo.setToolTip("直接切换当前编辑的工程流程")
        self.lbl_title = QLabel("未选择流程", center)
        self.lbl_title.setStyleSheet("font-weight:700; color:#0f172a;")
        self.btn_add_after = QPushButton("+ 插入后方", center)
        self.btn_add_child = QPushButton("+ 插入内部", center)
        self.btn_dup = QPushButton("复制", center)
        self.btn_wrap_loop = QPushButton("包裹循环", center)
        self.btn_up = QPushButton("上移", center)
        self.btn_down = QPushButton("下移", center)
        self.btn_del = QPushButton("删除", center)

        bar.addWidget(self.btn_back_canvas)
        bar.addWidget(self.flow_combo)
        bar.addWidget(self.lbl_title)
        bar.addStretch(1)
        for b in (
            self.btn_add_after,
            self.btn_add_child,
            self.btn_dup,
            self.btn_wrap_loop,
            self.btn_up,
            self.btn_down,
            self.btn_del,
        ):
            bar.addWidget(b)
        center_lay.addLayout(bar)

        self.tree = QTreeWidget(center)
        self.tree.setHeaderLabels(["步骤名称", "模块", "参数摘要", "执行条件", "结果规则"])
        self.tree.setColumnWidth(0, 210)
        self.tree.setColumnWidth(1, 130)
        self.tree.setColumnWidth(2, 210)
        self.tree.setColumnWidth(3, 150)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        center_lay.addWidget(self.tree, 1)
        splitter.addWidget(center)

        # ---- Right Pane: Inline WS-1000-style Property Panel ----
        right_scroll = QScrollArea(splitter)
        right_scroll.setWidgetResizable(True)
        right_scroll.setMinimumWidth(260)
        right_box = QWidget(right_scroll)
        right_lay = QVBoxLayout(right_box)
        right_lay.setContentsMargins(6, 6, 6, 6)
        right_scroll.setWidget(right_box)

        self.lbl_prop_empty = QLabel("选中流程步骤后编辑属性", right_box)
        self.lbl_prop_empty.setStyleSheet("color:#64748b;")
        right_lay.addWidget(self.lbl_prop_empty)

        self.grp_basic = QGroupBox("基础属性", right_box)
        bf = QFormLayout(self.grp_basic)
        self.ed_name = QLineEdit(self.grp_basic)
        self.ed_mod = QLineEdit(self.grp_basic)
        self.ed_mod.setReadOnly(True)
        self.ed_nid = QLineEdit(self.grp_basic)
        self.ed_nid.setReadOnly(True)
        bf.addRow("名称:", self.ed_name)
        bf.addRow("模块:", self.ed_mod)
        bf.addRow("节点 ID:", self.ed_nid)
        right_lay.addWidget(self.grp_basic)

        self.grp_params = QGroupBox("参数配置 (支持常量或工程变量)", right_box)
        self._params_form = QFormLayout(self.grp_params)
        right_lay.addWidget(self.grp_params)

        self.grp_action = QGroupBox("动作", right_box)
        af = QFormLayout(self.grp_action)
        self.cmb_exec = QComboBox(self.grp_action)
        for code, label in EXECUTION_LABELS:
            self.cmb_exec.addItem(label, code)
        self.cmb_res = QComboBox(self.grp_action)
        for code, label in RESULT_LABELS:
            self.cmb_res.addItem(label, code)
        af.addRow("执行:", self.cmb_exec)
        af.addRow("结果:", self.cmb_res)
        right_lay.addWidget(self.grp_action)
        right_lay.addStretch(1)
        splitter.addWidget(right_scroll)

        splitter.setSizes([210, 620, 290])

        # Wiring
        self._rebuild_palette()
        self.ed_search.textChanged.connect(self._rebuild_palette)
        self.palette_tree.itemDoubleClicked.connect(self._on_palette_double_click)
        self.tree.currentItemChanged.connect(self._on_current_changed)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)

        self.btn_back_canvas.clicked.connect(self.back_requested.emit)
        self.flow_combo.currentIndexChanged.connect(self._on_flow_combo_changed)
        self.btn_add_after.clicked.connect(lambda: self.add_selected_module(mode="after"))
        self.btn_add_child.clicked.connect(lambda: self.add_selected_module(mode="child"))
        self.btn_dup.clicked.connect(self.duplicate_selected)
        self.btn_wrap_loop.clicked.connect(self.wrap_selected_in_loop)
        self.btn_up.clicked.connect(lambda: self.move_selected(-1))
        self.btn_down.clicked.connect(lambda: self.move_selected(1))
        self.btn_del.clicked.connect(self.delete_selected)

        self.ed_name.editingFinished.connect(self._commit_inline_props)
        self.cmb_exec.currentIndexChanged.connect(self._commit_inline_props)
        self.cmb_res.currentIndexChanged.connect(self._commit_inline_props)

        self._show_inline_props(None)

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        self._refresh_flow_combo()
        self._show_inline_props(self._current_node)

    def set_flow(self, flow: FlowSpec | None) -> None:
        self._flow = flow
        self.lbl_title.setText(f"流程: {flow.name} ({flow.id})" if flow else "未选择流程")
        self._sync_flow_combo_selection()
        self.rebuild()

    def _refresh_flow_combo(self) -> None:
        self.flow_combo.blockSignals(True)
        self.flow_combo.clear()
        if self._project is not None:
            for f in self._project.flows:
                self.flow_combo.addItem(f"{f.name} ({f.id})", f.id)
            for sf in self._project.subflows:
                self.flow_combo.addItem(f"[子] {sf.name} ({sf.id})", sf.id)
        self.flow_combo.blockSignals(False)
        has_items = self.flow_combo.count() > 0
        self.flow_combo.setVisible(has_items)
        self.lbl_title.setVisible(not has_items)
        self._sync_flow_combo_selection()

    def _sync_flow_combo_selection(self) -> None:
        if self._flow is None:
            return
        idx = self.flow_combo.findData(self._flow.id)
        if idx >= 0 and self.flow_combo.currentIndex() != idx:
            self.flow_combo.blockSignals(True)
            self.flow_combo.setCurrentIndex(idx)
            self.flow_combo.blockSignals(False)

    def _on_flow_combo_changed(self, index: int) -> None:
        if self._project is None or index < 0:
            return
        fid = str(self.flow_combo.itemData(index) or "")
        target = next(
            (f for f in (*self._project.flows, *self._project.subflows) if f.id == fid),
            None,
        )
        if target is not None and target is not self._flow:
            self.set_flow(target)

    def _icon_for_category(self, category: str) -> QIcon:
        style = QApplication.style()
        mapping = {
            "控制流": QStyle.StandardPixmap.SP_ArrowForward,
            "电源": QStyle.StandardPixmap.SP_DialogApplyButton,
            "探测器": QStyle.StandardPixmap.SP_ComputerIcon,
            "黑体": QStyle.StandardPixmap.SP_DriveHDIcon,
            "采集": QStyle.StandardPixmap.SP_MediaPlay,
            "分析": QStyle.StandardPixmap.SP_FileDialogDetailedView,
            "扩展": QStyle.StandardPixmap.SP_FileIcon,
        }
        return style.standardIcon(mapping.get(category, QStyle.StandardPixmap.SP_FileIcon))

    def _rebuild_palette(self) -> None:
        flt = self.ed_search.text().strip().lower()
        self.palette_tree.clear()
        by_cat: dict[str, list[Any]] = {}
        for spec in self._registry.list_all():
            if spec.module_id in SLOT_MODULES:
                continue
            if flt and flt not in spec.name.lower() and flt not in spec.module_id.lower() and flt not in spec.category.lower():
                continue
            by_cat.setdefault(spec.category, []).append(spec)
        for cat, specs in by_cat.items():
            cat_item = QTreeWidgetItem([cat])
            cat_item.setIcon(0, self._icon_for_category(cat))
            for spec in specs:
                ch = QTreeWidgetItem([f"{spec.name} ({spec.module_id})"])
                ch.setData(0, Qt.ItemDataRole.UserRole, spec.module_id)
                ch.setToolTip(0, spec.description)
                cat_item.addChild(ch)
            self.palette_tree.addTopLevelItem(cat_item)
            cat_item.setExpanded(True)

    def _selected_palette_module_id(self) -> str:
        cur = self.palette_tree.currentItem()
        if cur is not None:
            mid = cur.data(0, Qt.ItemDataRole.UserRole)
            if mid:
                return str(mid)
        for spec in self._registry.list_all():
            if spec.module_id not in SLOT_MODULES:
                return spec.module_id
        return ""

    def _on_palette_double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        mid = item.data(0, Qt.ItemDataRole.UserRole)
        if not mid:
            return
        cur_node = self._current_node
        if cur_node is not None and cur_node.module_id in SLOT_MODULES:
            self.add_module(str(mid), mode="child")
        else:
            self.add_module(str(mid), mode="after")

    def _make_node(self, module_id: str) -> FlowNodeSpec:
        spec = self._registry.get(module_id)
        defaults = {p.name: p.default for p in spec.params if p.default is not None}
        children: list[FlowNodeSpec] = []
        if module_id == "flow.branch":
            children = [
                FlowNodeSpec(id=new_id("n"), module_id="flow.branch.then", name="THEN (成立)"),
                FlowNodeSpec(id=new_id("n"), module_id="flow.branch.else", name="ELSE (否则)"),
            ]
        return FlowNodeSpec(id=new_id("n"), module_id=spec.module_id, name=spec.name, params=defaults, children=children)

    def _push_mutation(self, before: list[FlowNodeSpec], text: str, select_id: str | None) -> None:
        if self._flow is None:
            return
        after = deepcopy(self._flow.nodes)
        prev_sel = self._current_node.id if self._current_node is not None else None
        self._undo.push(_FlowNodesCmd(self, self._flow, before, after, text, select_id=select_id, before_select_id=prev_sel))

    def _after_undo_redo(self, flow: FlowSpec, select_id: str | None) -> None:
        if self._flow is flow:
            self.rebuild(select_node_id=select_id)
        self.flow_modified.emit()

    def add_selected_module(self, *, mode: str = "after") -> None:
        mid = self._selected_palette_module_id()
        if mid:
            self.add_module(mid, mode=mode)

    def add_module(self, module_id: str, *, mode: str = "after") -> FlowNodeSpec | None:
        if self._flow is None or not self._registry.has(module_id):
            return None
        before = deepcopy(self._flow.nodes)
        node = self._make_node(module_id)

        cur = self.tree.currentItem()
        if cur is not None and id(cur) in self._item_to_node:
            sel_node, container = self._item_to_node[id(cur)]
            is_container = self._registry.has(sel_node.module_id) and self._registry.get(sel_node.module_id).is_container
            if mode == "child" and is_container:
                if sel_node.module_id == "flow.branch" and sel_node.children:
                    sel_node.children[0].children.append(node)
                else:
                    sel_node.children.append(node)
            elif mode == "before" and sel_node.module_id not in SLOT_MODULES:
                container.insert(container.index(sel_node), node)
            elif mode == "after" and sel_node.module_id not in SLOT_MODULES:
                container.insert(container.index(sel_node) + 1, node)
            elif sel_node.module_id in SLOT_MODULES:
                sel_node.children.append(node)
            else:
                self._flow.nodes.append(node)
        else:
            self._flow.nodes.append(node)

        self._push_mutation(before, f"添加步骤 {node.name}", node.id)
        return node

    def duplicate_selected(self) -> None:
        if self._flow is None:
            return
        cur = self.tree.currentItem()
        if cur is None or id(cur) not in self._item_to_node:
            return
        node, container = self._item_to_node[id(cur)]
        if node.module_id in SLOT_MODULES:
            return
        before = deepcopy(self._flow.nodes)
        cloned = self._clone_with_new_ids(node)
        container.insert(container.index(node) + 1, cloned)
        self._push_mutation(before, f"复制步骤 {node.name}", cloned.id)

    def _clone_with_new_ids(self, node: FlowNodeSpec) -> FlowNodeSpec:
        copy_node = deepcopy(node)
        copy_node.id = new_id("n")
        copy_node.children = [self._clone_with_new_ids(c) for c in copy_node.children]
        return copy_node

    def wrap_selected_in_loop(self) -> None:
        if self._flow is None:
            return
        cur = self.tree.currentItem()
        if cur is None or id(cur) not in self._item_to_node:
            return
        node, container = self._item_to_node[id(cur)]
        if node.module_id in SLOT_MODULES:
            return
        before = deepcopy(self._flow.nodes)
        idx = container.index(node)
        loop_node = self._make_node("flow.loop")
        container[idx] = loop_node
        loop_node.children.append(node)
        self._push_mutation(before, f"用循环包裹 {node.name}", loop_node.id)

    def move_selected(self, delta: int) -> None:
        if self._flow is None:
            return
        cur = self.tree.currentItem()
        if cur is None or id(cur) not in self._item_to_node:
            return
        node, container = self._item_to_node[id(cur)]
        if node.module_id in SLOT_MODULES:
            return
        idx = container.index(node)
        new_idx = idx + delta
        if 0 <= new_idx < len(container):
            before = deepcopy(self._flow.nodes)
            container[idx], container[new_idx] = container[new_idx], container[idx]
            self._push_mutation(before, f"移动步骤 {node.name}", node.id)

    def delete_selected(self) -> None:
        if self._flow is None:
            return
        cur = self.tree.currentItem()
        if cur is None or id(cur) not in self._item_to_node:
            return
        node, container = self._item_to_node[id(cur)]
        if node.module_id in SLOT_MODULES:
            return
        before = deepcopy(self._flow.nodes)
        container.remove(node)
        self._push_mutation(before, f"删除步骤 {node.name}", None)

    def _show_context_menu(self, pos) -> None:
        menu = QMenu(self)
        mid = self._selected_palette_module_id()
        act_before = QAction("在上方插入当前单元", menu)
        act_after = QAction("在下方插入当前单元", menu)
        act_child = QAction("插入到内部", menu)
        act_dup = QAction("复制节点", menu)
        act_wrap = QAction("用循环包裹", menu)
        act_up = QAction("上移", menu)
        act_down = QAction("下移", menu)
        act_del = QAction("删除", menu)

        is_cont = bool(
            self._current_node
            and self._registry.has(self._current_node.module_id)
            and self._registry.get(self._current_node.module_id).is_container
        )
        act_child.setEnabled(is_cont)
        is_slot = bool(self._current_node and self._current_node.module_id in SLOT_MODULES)
        for act in (act_before, act_after, act_dup, act_wrap, act_up, act_down, act_del):
            act.setEnabled(not is_slot and self._current_node is not None)

        act_before.triggered.connect(lambda: self.add_module(mid, mode="before"))
        act_after.triggered.connect(lambda: self.add_module(mid, mode="after"))
        act_child.triggered.connect(lambda: self.add_module(mid, mode="child"))
        act_dup.triggered.connect(self.duplicate_selected)
        act_wrap.triggered.connect(self.wrap_selected_in_loop)
        act_up.triggered.connect(lambda: self.move_selected(-1))
        act_down.triggered.connect(lambda: self.move_selected(1))
        act_del.triggered.connect(self.delete_selected)

        menu.addActions([act_before, act_after, act_child])
        menu.addSeparator()
        menu.addActions([act_dup, act_wrap, act_up, act_down])
        menu.addSeparator()
        menu.addAction(act_del)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def rebuild(self, select_node_id: str | None = None) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        self._item_to_node.clear()
        target_item: QTreeWidgetItem | None = None

        def _populate(nodes: list[FlowNodeSpec], parent_item: QTreeWidgetItem | None) -> None:
            nonlocal target_item
            for node in nodes:
                cat = self._registry.get(node.module_id).category if self._registry.has(node.module_id) else "扩展"
                item = QTreeWidgetItem([
                    node.name,
                    node.module_id,
                    format_params_summary(node),
                    EXECUTION_TO_CN.get(node.execution, node.execution),
                    RESULT_TO_CN.get(node.result, node.result),
                ])
                item.setData(0, Qt.ItemDataRole.UserRole, node.id)
                item.setIcon(0, self._icon_for_category(cat))
                if node.module_id in SLOT_MODULES:
                    item.setForeground(0, QColor("#1d4ed8"))
                if parent_item is None:
                    self.tree.addTopLevelItem(item)
                else:
                    parent_item.addChild(item)
                self._item_to_node[id(item)] = (node, nodes)
                if select_node_id and node.id == select_node_id:
                    target_item = item
                _populate(node.children, item)
                item.setExpanded(True)

        if self._flow is not None:
            _populate(self._flow.nodes, None)
        self.tree.blockSignals(False)
        if target_item is not None:
            self.tree.setCurrentItem(target_item)
        else:
            self._current_node = None
            self._show_inline_props(None)
            self.node_selected.emit(None)

    def select_node(self, node_id: str) -> None:
        it = self._find_item(node_id)
        if it is not None:
            self.tree.setCurrentItem(it)

    def _find_item(self, node_id: str) -> QTreeWidgetItem | None:
        def _walk(item: QTreeWidgetItem) -> QTreeWidgetItem | None:
            if item.data(0, Qt.ItemDataRole.UserRole) == node_id:
                return item
            for i in range(item.childCount()):
                found = _walk(item.child(i))
                if found is not None:
                    return found
            return None

        for i in range(self.tree.topLevelItemCount()):
            found = _walk(self.tree.topLevelItem(i))
            if found is not None:
                return found
        return None

    def _on_current_changed(self, current: QTreeWidgetItem | None, _prev: QTreeWidgetItem | None) -> None:
        if current is None or id(current) not in self._item_to_node:
            self._current_node = None
            self._show_inline_props(None)
            self.node_selected.emit(None)
            return
        node, _ = self._item_to_node[id(current)]
        self._current_node = node
        self._show_inline_props(node)
        self.node_selected.emit(node)

    def _show_inline_props(self, node: FlowNodeSpec | None) -> None:
        self._syncing_props = True
        if node is None:
            self.lbl_prop_empty.setVisible(True)
            self.grp_basic.setVisible(False)
            self.grp_params.setVisible(False)
            self.grp_action.setVisible(False)
            self._syncing_props = False
            return

        self.lbl_prop_empty.setVisible(False)
        self.grp_basic.setVisible(True)
        self.grp_action.setVisible(node.module_id not in SLOT_MODULES)
        self.ed_name.setText(node.name)
        self.ed_mod.setText(node.module_id)
        self.ed_nid.setText(node.id)
        self.cmb_exec.setCurrentIndex(max(0, self.cmb_exec.findData(node.execution)))
        self.cmb_res.setCurrentIndex(max(0, self.cmb_res.findData(node.result)))

        self._param_widgets.clear()
        while self._params_form.rowCount() > 0:
            self._params_form.removeRow(0)

        spec = self._registry.get(node.module_id) if self._registry.has(node.module_id) else None
        if spec is None or not spec.params:
            self.grp_params.setVisible(False)
        else:
            self.grp_params.setVisible(True)
            param_names = [p.name for p in (self._project.parameters if self._project else [])]
            for p in spec.params:
                raw_val = node.params.get(p.name, p.default)
                is_var = isinstance(raw_val, str) and raw_val.startswith("${") and raw_val.endswith("}")

                row_w = QWidget(self.grp_params)
                row_l = QHBoxLayout(row_w)
                row_l.setContentsMargins(0, 0, 0, 0)

                mode_cb = QComboBox(row_w)
                mode_cb.addItem("常量", "const")
                mode_cb.addItem("变量", "var")
                mode_cb.setFixedWidth(58)
                mode_cb.setCurrentIndex(1 if is_var else 0)

                val_w: QWidget
                if is_var:
                    cb = QComboBox(row_w)
                    cb.setEditable(True)
                    for pn in param_names:
                        cb.addItem(f"${{{pn}}}", f"${{{pn}}}")
                    cb.setCurrentText(str(raw_val))
                    cb.currentTextChanged.connect(self._commit_inline_props)
                    val_w = cb
                elif p.choices:
                    cb = QComboBox(row_w)
                    for ch in p.choices:
                        cb.addItem(str(ch), ch)
                    idx = cb.findData(raw_val)
                    if idx >= 0:
                        cb.setCurrentIndex(idx)
                    cb.currentIndexChanged.connect(self._commit_inline_props)
                    val_w = cb
                elif p.type == "bool":
                    chk = QCheckBox(row_w)
                    chk.setChecked(bool(raw_val))
                    chk.toggled.connect(self._commit_inline_props)
                    val_w = chk
                elif p.type == "int":
                    sp = QSpinBox(row_w)
                    sp.setRange(-1_000_000_000, 1_000_000_000)
                    sp.setValue(int(raw_val) if raw_val is not None else 0)
                    sp.valueChanged.connect(self._commit_inline_props)
                    val_w = sp
                elif p.type == "float":
                    dsp = QDoubleSpinBox(row_w)
                    dsp.setRange(-1e9, 1e9)
                    dsp.setDecimals(4)
                    dsp.setValue(float(raw_val) if raw_val is not None else 0.0)
                    dsp.valueChanged.connect(self._commit_inline_props)
                    val_w = dsp
                else:
                    le = QLineEdit("" if raw_val is None else str(raw_val), row_w)
                    le.editingFinished.connect(self._commit_inline_props)
                    val_w = le

                mode_cb.currentIndexChanged.connect(
                    lambda _idx, pn=p.name, mcb=mode_cb: self._toggle_param_mode(pn, mcb.currentData())
                )
                row_l.addWidget(mode_cb)
                row_l.addWidget(val_w, 1)
                lbl = f"{p.name} ({p.unit}):" if p.unit else f"{p.name}:"
                self._params_form.addRow(lbl, row_w)
                self._param_widgets[p.name] = (p, mode_cb, val_w)

        self._syncing_props = False

    def _toggle_param_mode(self, param_name: str, mode: str) -> None:
        if self._syncing_props or self._current_node is None or self._flow is None:
            return
        before = deepcopy(self._flow.nodes)
        if mode == "var":
            first_prm = self._project.parameters[0].name if (self._project and self._project.parameters) else "var"
            self._current_node.params[param_name] = f"${{{first_prm}}}"
        else:
            spec = self._registry.get(self._current_node.module_id)
            default_val = next((p.default for p in spec.params if p.name == param_name), "")
            self._current_node.params[param_name] = default_val
        self._push_mutation(before, f"切换参数模式 {param_name}", self._current_node.id)

    def _commit_inline_props(self) -> None:
        if self._syncing_props or self._current_node is None or self._flow is None:
            return
        node = self._current_node
        before = deepcopy(self._flow.nodes)
        node.name = self.ed_name.text().strip() or node.module_id
        node.execution = str(self.cmb_exec.currentData() or "on_prev_success")
        node.result = str(self.cmb_res.currentData() or "self")
        for pname, (_pdef, mode_cb, w) in self._param_widgets.items():
            if mode_cb.currentData() == "var" and isinstance(w, QComboBox):
                node.params[pname] = w.currentText().strip()
            elif isinstance(w, QComboBox):
                node.params[pname] = w.currentData()
            elif isinstance(w, QCheckBox):
                node.params[pname] = w.isChecked()
            elif isinstance(w, (QSpinBox, QDoubleSpinBox)):
                node.params[pname] = w.value()
            elif isinstance(w, QLineEdit):
                node.params[pname] = w.text().strip()
        if before == self._flow.nodes:
            return
        self._push_mutation(before, f"修改步骤属性 {node.name}", node.id)
