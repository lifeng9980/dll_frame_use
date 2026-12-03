"""Main PySide6 window for ir_test_designer (WS-1000-style 3-pane + bottom dock)."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QUndoStack
from PySide6.QtWidgets import (
    QApplication,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.modules import ModuleRegistry, create_default_registry
from ir_test_designer.core.widgets import WidgetRegistry, create_default_widget_registry
from ir_test_designer.core.project import (
    FlowSpec,
    PageSpec,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
    load_project,
    new_default_project,
    new_id,
    save_project,
)
from ir_test_designer.core.validation import ValidationIssue, find_page_bindings, find_references, validate_project
from ir_test_designer.gui.canvas import PageCanvas, WidgetPaletteTree
from ir_test_designer.gui.config_editor import ConfigEditor
from ir_test_designer.gui.flow_editor import FlowEditor
from ir_test_designer.gui.icons import alignment_icon
from ir_test_designer.gui.preview_dialog import PreviewDialog
from ir_test_designer.gui.property_view import PropertyTreeView
from ir_test_designer.gui.script_editor import ScriptEditor
from ir_test_designer.gui.undo_commands import PageMutationCmd


LIGHT_STYLE = """
QMainWindow, QWidget { background: #f8fafc; color: #0f172a; font-size: 9pt; }
QDockWidget::title { background: #e2e8f0; padding: 5px 8px; font-weight: 700; }
QToolBar { background: #ffffff; border-bottom: 1px solid #cbd5e1; spacing: 6px; padding: 4px; }
QTreeWidget, QListWidget, QTableWidget, QPlainTextEdit { background: #ffffff; border: 1px solid #cbd5e1; }
QPushButton { background: #ffffff; border: 1px solid #cbd5e1; border-radius: 4px; padding: 4px 10px; }
QPushButton:hover { background: #f1f5f9; }
QTabWidget::pane { border: 1px solid #cbd5e1; background: #ffffff; }
"""


class IrTestDesignerWindow(QMainWindow):
    """WS-1000-style Test Engineering Designer main window."""

    def __init__(
        self,
        *,
        project: ProjectSpec | None = None,
        registry: ModuleRegistry | None = None,
        widget_registry: WidgetRegistry | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.registry = registry or create_default_registry()
        self.widget_registry = widget_registry or create_default_widget_registry()
        self.project: ProjectSpec = project or new_default_project()
        self.project_dir: Path | None = None
        self.dirty = False
        self.undo_stack = QUndoStack(self)
        self.undo_stack.cleanChanged.connect(self._on_undo_clean_changed)
        self._clipboard_widgets: list[dict] = []
        self._issues: list[ValidationIssue] = []

        self.setWindowTitle("IR Test Designer (WS-1000 Style)")
        self.resize(1440, 900)
        self.setStyleSheet(LIGHT_STYLE)

        self._build_actions_and_menus()
        self._build_center_docs()
        self._build_docks()
        self._load_project_into_ui()

    def _build_actions_and_menus(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("文件")
        m_edit = mb.addMenu("编辑")
        m_proj = mb.addMenu("工程")

        self.act_new = QAction("新建工程", self)
        self.act_open = QAction("打开工程...", self)
        self.act_save = QAction("保存", self)
        self.act_save.setShortcut(QKeySequence.StandardKey.Save)
        self.act_save_as = QAction("另存为...", self)
        self.act_exit = QAction("退出", self)

        self.act_undo = self.undo_stack.createUndoAction(self, "撤销")
        self.act_undo.setShortcuts(QKeySequence.StandardKey.Undo)
        self.act_redo = self.undo_stack.createRedoAction(self, "重做")
        self.act_redo.setShortcuts(QKeySequence.StandardKey.Redo)
        self.act_cut = QAction("剪切控件", self)
        self.act_cut.setShortcut(QKeySequence.StandardKey.Cut)
        self.act_copy = QAction("复制控件", self)
        self.act_copy.setShortcut(QKeySequence.StandardKey.Copy)
        self.act_paste = QAction("粘贴控件", self)
        self.act_paste.setShortcut(QKeySequence.StandardKey.Paste)
        self.act_select_all = QAction("全选控件", self)
        self.act_select_all.setShortcut(QKeySequence.StandardKey.SelectAll)
        self.act_delete = QAction("删除选中控件", self)
        self.act_delete.setShortcuts([QKeySequence.StandardKey.Delete, QKeySequence("Backspace")])

        self.act_validate = QAction("校验工程", self)
        self.act_validate.setShortcut(QKeySequence("F5"))
        self.act_preview = QAction("预览窗口", self)
        self.act_preview.setShortcut(QKeySequence("Ctrl+R"))
        self.act_preview_mode = QAction("画布内预览", self)
        self.act_preview_mode.setCheckable(True)

        m_file.addActions([self.act_new, self.act_open, self.act_save, self.act_save_as])
        m_file.addSeparator()
        m_file.addAction(self.act_exit)

        m_edit.addActions([self.act_undo, self.act_redo])
        m_edit.addSeparator()
        m_edit.addActions([self.act_cut, self.act_copy, self.act_paste, self.act_select_all])
        m_edit.addSeparator()
        m_edit.addAction(self.act_delete)

        m_proj.addAction(self.act_validate)
        m_proj.addAction(self.act_preview)
        m_proj.addAction(self.act_preview_mode)

        tb = QToolBar("主工具栏", self)
        tb.setMovable(False)
        self.addToolBar(tb)
        tb.addActions([self.act_new, self.act_open, self.act_save])
        tb.addSeparator()
        tb.addActions([self.act_undo, self.act_redo])
        tb.addSeparator()
        tb.addAction(self.act_validate)
        tb.addAction(self.act_preview)
        tb.addSeparator()
        for label, mode, tip in (
            ("左对齐", "left", "以主选控件左边缘对齐"),
            ("水平居中", "center_h", "以主选控件水平中心对齐"),
            ("右对齐", "right", "以主选控件右边缘对齐"),
            ("顶对齐", "top", "以主选控件顶边对齐"),
            ("垂直居中", "center_v", "以主选控件垂直中心对齐"),
            ("底对齐", "bottom", "以主选控件底边对齐"),
            ("等宽", "same_width", "与主选控件等宽"),
            ("等高", "same_height", "与主选控件等高"),
            ("同大小", "same_size", "与主选控件等宽高"),
            ("水平等距", "distribute_h", "选中3个及以上控件时水平等间距分布"),
            ("垂直等距", "distribute_v", "选中3个及以上控件时垂直等间距分布"),
        ):
            act = QAction(alignment_icon(mode), label, self)
            act.setToolTip(tip)
            act.triggered.connect(lambda _checked=False, m=mode: self.canvas.align_selected(m))
            tb.addAction(act)
        act_front = QAction(alignment_icon("front"), "置顶", self)
        act_front.setToolTip("将选中控件置于最顶层")
        act_front.triggered.connect(lambda: self.canvas.bring_to_front())
        act_back = QAction(alignment_icon("back"), "置底", self)
        act_back.setToolTip("将选中控件置于最底层")
        act_back.triggered.connect(lambda: self.canvas.send_to_back())
        tb.addActions([act_front, act_back])

        self.act_new.triggered.connect(self.new_project)
        self.act_open.triggered.connect(self.open_project_dialog)
        self.act_save.triggered.connect(self.save_current_project)
        self.act_save_as.triggered.connect(self.save_project_as_dialog)
        self.act_exit.triggered.connect(self.close)
        self.act_cut.triggered.connect(self._cut_selected_widgets)
        self.act_copy.triggered.connect(self._copy_selected_widgets)
        self.act_paste.triggered.connect(self._paste_widgets)
        self.act_select_all.triggered.connect(self._select_all_widgets)
        self.act_delete.triggered.connect(self._delete_selected_widget)
        self.act_validate.triggered.connect(self.run_validation)
        self.act_preview.triggered.connect(self.open_preview_dialog)
        self.act_preview_mode.toggled.connect(self._set_preview_mode)

    @property
    def canvas(self) -> PageCanvas:
        scroll = self.page_tabs.currentWidget()
        if isinstance(scroll, QScrollArea) and isinstance(scroll.widget(), PageCanvas):
            return scroll.widget()
        return self._fallback_canvas

    def open_preview_dialog(self) -> PreviewDialog:
        cur_w = self.page_tabs.currentWidget()
        pid = cur_w.property("page_id") if cur_w is not None else None
        dlg = PreviewDialog(self.project, self, initial_page_id=pid)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dlg.show()
        self._last_preview_dialog = dlg
        return dlg

    def _set_preview_mode(self, preview: bool) -> None:
        for i in range(self.page_tabs.count()):
            scroll = self.page_tabs.widget(i)
            if isinstance(scroll, QScrollArea) and isinstance(scroll.widget(), PageCanvas):
                scroll.widget().set_design_mode(not preview)

    def _build_center_docs(self) -> None:
        self.center_tabs = QTabWidget(self)
        self.setCentralWidget(self.center_tabs)

        # Tab 0: UI Designer (Multi-Page Tabs)
        ui_page = QWidget(self)
        ui_lay = QHBoxLayout(ui_page)
        ui_lay.setContentsMargins(4, 4, 4, 4)

        self._fallback_canvas = PageCanvas(self.undo_stack, ui_page)
        self._fallback_canvas.hide()

        self.page_tabs = QTabWidget(ui_page)
        self.page_tabs.setTabsClosable(True)
        self.page_tabs.setMovable(True)
        self.btn_tab_add_page = QPushButton("+", self.page_tabs)
        self.btn_tab_add_page.setFixedSize(24, 22)
        self.btn_tab_add_page.setToolTip("新建页面")
        self.btn_tab_add_page.clicked.connect(self.add_page)
        self.page_tabs.setCornerWidget(self.btn_tab_add_page, Qt.Corner.TopRightCorner)
        self.page_tabs.tabCloseRequested.connect(self._on_page_tab_close)
        self.page_tabs.tabBarDoubleClicked.connect(self._on_page_tab_rename)
        self.page_tabs.tabBar().tabMoved.connect(self._on_page_tab_moved)
        self.page_tabs.currentChanged.connect(self._on_page_tab_changed)
        ui_lay.addWidget(self.page_tabs, 1)
        self.center_tabs.addTab(ui_page, "界面设计")

        # Tab 1: Flow Editor
        self.flow_editor = FlowEditor(self.registry, self.undo_stack, self)
        self.center_tabs.addTab(self.flow_editor, "流程编排")

        # Tab 2: Script Editor
        self.script_editor = ScriptEditor(self)
        self.center_tabs.addTab(self.script_editor, "Python 编辑")

        # Tab 3: Config Editor
        self.config_editor = ConfigEditor(self)
        self.center_tabs.addTab(self.config_editor, "工程配置")

    def _build_docks(self) -> None:
        # Left Dock: Project Navigation + Widget Palette Tabs
        dock_nav = QDockWidget("工程与控件", self)
        self.left_tabs = QTabWidget(dock_nav)

        nav_w = QWidget(self.left_tabs)
        nav_lay = QVBoxLayout(nav_w)
        nav_lay.setContentsMargins(4, 4, 4, 4)

        btn_row = QHBoxLayout()
        self.btn_add_page = QPushButton("+页", nav_w)
        self.btn_add_flow = QPushButton("+流", nav_w)
        self.btn_add_subflow = QPushButton("+子流", nav_w)
        self.btn_add_script = QPushButton("+脚本", nav_w)
        self.btn_del_nav = QPushButton("删", nav_w)
        for b in (self.btn_add_page, self.btn_add_flow, self.btn_add_subflow, self.btn_add_script, self.btn_del_nav):
            btn_row.addWidget(b)
        nav_lay.addLayout(btn_row)

        self.nav_tree = QTreeWidget(nav_w)
        self.nav_tree.setHeaderHidden(True)
        nav_lay.addWidget(self.nav_tree, 1)

        pal_w = QWidget(self.left_tabs)
        pal_lay = QVBoxLayout(pal_w)
        pal_lay.setContentsMargins(4, 4, 4, 4)
        pal_lay.addWidget(QLabel("拖拽到右侧画布或双击添加", pal_w))
        self.palette_tree = WidgetPaletteTree(self.widget_registry, pal_w)
        self.palette_tree.widget_activated.connect(self._on_palette_add)
        pal_lay.addWidget(self.palette_tree, 1)

        self.left_tabs.addTab(nav_w, "工程导航")
        self.left_tabs.addTab(pal_w, "控件框")
        dock_nav.setWidget(self.left_tabs)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock_nav)

        # Right Dock: Contract-driven Grouped Property Tree
        dock_insp = QDockWidget("属性检查器", self)
        self.inspector = PropertyTreeView(
            self.registry,
            self.widget_registry,
            self.undo_stack,
            dock_insp,
            apply_props_fn=self._cmd_apply_props,
        )
        dock_insp.setWidget(self.inspector)
        dock_insp.setMinimumWidth(300)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock_insp)

        # Bottom Dock: Problems & Logs
        dock_bot = QDockWidget("输出与问题", self)
        self.bot_tabs = QTabWidget(dock_bot)
        self.tbl_issues = QTableWidget(0, 4, self.bot_tabs)
        self.tbl_issues.setHorizontalHeaderLabels(["级别", "位置类型", "对象 ID", "说明"])
        self.tbl_issues.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tbl_issues.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.log_box = QPlainTextEdit(self.bot_tabs)
        self.log_box.setReadOnly(True)
        self.bot_tabs.addTab(self.tbl_issues, "问题 (0)")
        self.bot_tabs.addTab(self.log_box, "日志")
        dock_bot.setWidget(self.bot_tabs)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock_bot)

        # Wiring
        self.nav_tree.currentItemChanged.connect(self._on_nav_selected)
        self.btn_add_page.clicked.connect(self.add_page)
        self.btn_add_flow.clicked.connect(lambda: self.add_flow(is_subflow=False))
        self.btn_add_subflow.clicked.connect(lambda: self.add_flow(is_subflow=True))
        self.btn_add_script.clicked.connect(self.add_script)
        self.btn_del_nav.clicked.connect(self.delete_nav_selected)

        self.flow_editor.flow_modified.connect(self._mark_dirty)
        self.script_editor.script_modified.connect(self._mark_dirty)
        self.config_editor.config_modified.connect(self._mark_dirty)

        self.inspector.widget_changed.connect(lambda wid: self.canvas.refresh_widget(wid))
        self.tbl_issues.cellDoubleClicked.connect(self._on_issue_double_clicked)

    def _rebuild_page_tabs(self, select_page_id: str | None = None) -> None:
        self.page_tabs.blockSignals(True)
        while self.page_tabs.count() > 0:
            w = self.page_tabs.widget(0)
            self.page_tabs.removeTab(0)
            if w is not None:
                w.deleteLater()
        target_idx = 0
        preview = self.act_preview_mode.isChecked()
        for idx, page in enumerate(self.project.pages):
            canvas = PageCanvas(self.undo_stack, self.page_tabs, host=self)
            canvas.set_design_mode(not preview)
            canvas.set_page(page)
            canvas.selection_list_changed.connect(lambda sels, pid=page.id: self.inspector.inspect_widgets(sels, page_id=pid))
            canvas.page_modified.connect(self._mark_dirty)
            scroll = QScrollArea(self.page_tabs)
            scroll.setWidgetResizable(True)
            scroll.setWidget(canvas)
            scroll.setProperty("page_id", page.id)
            self.page_tabs.addTab(scroll, page.title)
            if select_page_id and page.id == select_page_id:
                target_idx = idx
        if self.page_tabs.count() > 0:
            self.page_tabs.setCurrentIndex(target_idx)
        self.page_tabs.blockSignals(False)
        self._on_page_tab_changed(self.page_tabs.currentIndex())

    def _find_page(self, page_id: str) -> PageSpec | None:
        return next((p for p in self.project.pages if p.id == page_id), None)

    def _find_canvas(self, page_id: str) -> PageCanvas | None:
        for i in range(self.page_tabs.count()):
            w = self.page_tabs.widget(i)
            if w is not None and w.property("page_id") == page_id and isinstance(w, QScrollArea):
                c = w.widget()
                if isinstance(c, PageCanvas):
                    return c
        return None

    def _cmd_insert_widget(self, page_id: str, spec: WidgetSpec, index: int | None) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        if canvas is not None:
            canvas._local_insert(page_id, spec, index)
        else:
            if index is None or index >= len(page.widgets):
                page.widgets.append(spec)
            else:
                page.widgets.insert(index, spec)
            self._mark_dirty()

    def _cmd_remove_widget(self, page_id: str, widget_id: str) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        if canvas is not None:
            canvas._local_remove(page_id, widget_id)
        else:
            page.widgets = [w for w in page.widgets if w.id != widget_id]
            self._mark_dirty()

    def _cmd_apply_rect(self, page_id: str, widget_id: str, rect) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        if canvas is not None:
            canvas._local_apply_rect(page_id, widget_id, rect)
            return
        spec = next((w for w in page.widgets if w.id == widget_id), None)
        if spec is not None:
            spec.x, spec.y, spec.w, spec.h = rect.x(), rect.y(), rect.width(), rect.height()
            self._mark_dirty()

    def _cmd_apply_reparent(self, page_id: str, widget_id: str, new_parent_id: str, abs_rect) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        if canvas is not None:
            canvas._local_apply_reparent(page_id, widget_id, new_parent_id, abs_rect)
            return
        spec = next((w for w in page.widgets if w.id == widget_id), None)
        if spec is not None:
            spec.parent_id = new_parent_id
            spec.x, spec.y, spec.w, spec.h = abs_rect.x(), abs_rect.y(), abs_rect.width(), abs_rect.height()
            self._mark_dirty()

    def _cmd_apply_order(self, page_id: str, order_ids: list[str]) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        if canvas is not None:
            canvas._local_apply_order(page_id, order_ids)
            return
        by_id = {w.id: w for w in page.widgets}
        page.widgets = [by_id[wid] for wid in order_ids if wid in by_id]
        self._mark_dirty()

    def _cmd_apply_props(self, page_id: str, updates: list[tuple[str, dict[str, Any]]]) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        by_id = {w.id: w for w in page.widgets}
        updated_ids: set[str] = set()
        for wid, snap in updates:
            spec = by_id.get(wid)
            if spec is None:
                continue
            for k, v in snap.items():
                setattr(spec, k, deepcopy(v))
            updated_ids.add(wid)
            if canvas is not None:
                canvas.refresh_widget(wid)
        self._mark_dirty()
        if canvas is not None and self.inspector._page_id == page_id and updated_ids & set(t.id for t in self.inspector._targets):
            fw = QApplication.focusWidget()
            if fw is None or not any(fw is ed or ed.isAncestorOf(fw) for ed in self.inspector._editors.values()):
                sels = [w for w in page.widgets if w.id in canvas.selected_ids]
                self.inspector.inspect_widgets(sels, page_id=page_id)

    def _select_page_tab(self, page_id: str) -> None:
        for i in range(self.page_tabs.count()):
            w = self.page_tabs.widget(i)
            if w is not None and w.property("page_id") == page_id:
                self.page_tabs.setCurrentIndex(i)
                return

    def _on_page_tab_changed(self, _index: int) -> None:
        if self.page_tabs.count() == 0:
            self.inspector.inspect_widgets([], page_id="")
            return
        c = self.canvas
        sels = [w for w in (c._page.widgets if c._page else []) if w.id in c.selected_ids]
        self.inspector.inspect_widgets(sels, page_id=c.page_id)

    def _tab_page(self, index: int) -> PageSpec | None:
        if not (0 <= index < self.page_tabs.count()):
            return None
        w = self.page_tabs.widget(index)
        pid = w.property("page_id") if w is not None else None
        return self._find_page(str(pid)) if pid else None

    def _on_page_tab_moved(self, _from_idx: int, _to_idx: int) -> None:
        before_pages = deepcopy(self.project.pages)
        ordered_ids = [
            str(self.page_tabs.widget(i).property("page_id"))
            for i in range(self.page_tabs.count())
            if self.page_tabs.widget(i) is not None and self.page_tabs.widget(i).property("page_id")
        ]
        by_id = {p.id: p for p in self.project.pages}
        after_pages = [by_id[pid] for pid in ordered_ids if pid in by_id]
        if [p.id for p in before_pages] == [p.id for p in after_pages]:
            return

        def _apply(pages: list[PageSpec]) -> None:
            self.project.pages = deepcopy(pages)
            self._rebuild_nav_tree()
            self._rebuild_page_tabs()
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(lambda: _apply(after_pages), lambda: _apply(before_pages), "调整页面顺序"))

    def _on_page_tab_rename(self, index: int) -> None:
        page = self._tab_page(index)
        if page is None:
            return
        old_title = page.title
        title, ok = QInputDialog.getText(self, "重命名页面", "页面名称:", text=old_title)
        if ok and title.strip() and title.strip() != old_title:
            new_title = title.strip()
            pid = page.id

            def _set_title(t: str) -> None:
                p = self._find_page(pid)
                if p is not None:
                    p.title = t
                    for i in range(self.page_tabs.count()):
                        w = self.page_tabs.widget(i)
                        if w is not None and w.property("page_id") == pid:
                            self.page_tabs.setTabText(i, t)
                            break
                    self._rebuild_nav_tree()
                    self._mark_dirty()

            self.undo_stack.push(PageMutationCmd(lambda: _set_title(new_title), lambda: _set_title(old_title), "重命名页面"))

    def _confirm_delete_page(self, page: PageSpec) -> bool:
        bindings = find_page_bindings(page)
        if not bindings:
            return True
        ans = QMessageBox.question(
            self,
            "确认删除",
            "页面已被绑定，确定删除吗？\n" + "\n".join(bindings),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _delete_page_by_id(self, page_id: str) -> None:
        if len(self.project.pages) <= 1:
            QMessageBox.information(self, "提示", "至少存在一个页面。")
            return
        idx = next((i for i, p in enumerate(self.project.pages) if p.id == page_id), -1)
        if idx < 0 or not self._confirm_delete_page(self.project.pages[idx]):
            return
        removed = deepcopy(self.project.pages[idx])

        def _redo() -> None:
            self.project.pages = [p for p in self.project.pages if p.id != page_id]
            self._rebuild_page_tabs()
            self._rebuild_nav_tree()
            self._mark_dirty()

        def _undo() -> None:
            self.project.pages.insert(min(idx, len(self.project.pages)), deepcopy(removed))
            self._rebuild_page_tabs(select_page_id=page_id)
            self._rebuild_nav_tree()
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(_redo, _undo, f"删除页面 {removed.title}"))

    def _on_page_tab_close(self, index: int) -> None:
        page = self._tab_page(index)
        if page is not None:
            self._delete_page_by_id(page.id)
        elif len(self.project.pages) <= 1:
            QMessageBox.information(self, "提示", "至少存在一个页面。")

    def _load_project_into_ui(self) -> None:
        self.undo_stack.clear()
        self.inspector.set_project(self.project)
        self.flow_editor.set_project(self.project)
        self.config_editor.set_project(self.project)
        self._rebuild_nav_tree()
        self._rebuild_page_tabs()
        self.flow_editor.set_flow(self.project.flows[0] if self.project.flows else None)
        self.script_editor.set_script(self.project.scripts[0] if self.project.scripts else None)
        self.undo_stack.setClean()
        self.dirty = False
        self._refresh_title()
        self.run_validation()

    def _rebuild_nav_tree(self) -> None:
        self.nav_tree.blockSignals(True)
        self.nav_tree.clear()

        def _add_group(title: str, kind: str, items: list, label_fn) -> None:
            root = QTreeWidgetItem([title])
            root.setData(0, Qt.ItemDataRole.UserRole, ("group", kind))
            for obj in items:
                child = QTreeWidgetItem([label_fn(obj)])
                child.setData(0, Qt.ItemDataRole.UserRole, (kind, obj.id))
                root.addChild(child)
            self.nav_tree.addTopLevelItem(root)
            root.setExpanded(True)

        _add_group("页面", "page", self.project.pages, lambda p: f"{p.title} ({p.id})")
        _add_group("流程", "flow", self.project.flows, lambda f: f"{f.name} ({f.id})")
        _add_group("子流程", "subflow", self.project.subflows, lambda sf: f"{sf.name} ({sf.id})")
        _add_group("Python 模块", "script", self.project.scripts, lambda s: f"{s.name} ({s.id})")

        cfg_root = QTreeWidgetItem(["工程配置"])
        for label, tab_idx in (("工位资源", 0), ("工程参数", 1), ("DUT 配置", 2)):
            it = QTreeWidgetItem([label])
            it.setData(0, Qt.ItemDataRole.UserRole, ("config", str(tab_idx)))
            cfg_root.addChild(it)
        self.nav_tree.addTopLevelItem(cfg_root)
        cfg_root.setExpanded(True)
        self.nav_tree.blockSignals(False)

    def _on_nav_selected(self, current: QTreeWidgetItem | None, _prev: QTreeWidgetItem | None) -> None:
        if current is None:
            return
        data = current.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        kind, ident = data
        if kind == "page":
            self._select_page_tab(ident)
            self.center_tabs.setCurrentIndex(0)
            return
        elif kind == "flow":
            for f in self.project.flows:
                if f.id == ident:
                    self.flow_editor.set_flow(f)
                    self.center_tabs.setCurrentIndex(1)
                    return
        elif kind == "subflow":
            for sf in self.project.subflows:
                if sf.id == ident:
                    self.flow_editor.set_flow(sf)
                    self.center_tabs.setCurrentIndex(1)
                    return
        elif kind == "script":
            for s in self.project.scripts:
                if s.id == ident:
                    self.script_editor.set_script(s)
                    self.center_tabs.setCurrentIndex(2)
                    return
        elif kind == "config":
            self.config_editor.select_tab(int(ident))
            self.center_tabs.setCurrentIndex(3)

    def _on_palette_add(self, kind: str, title: str, w: int, h: int) -> None:
        self.canvas.add_widget(kind, title, w=w, h=h)

    def _is_text_editing_focused(self) -> bool:
        from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit

        fw = QApplication.focusWidget()
        return isinstance(fw, (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox, QComboBox))

    def _copy_selected_widgets(self) -> None:
        if self.center_tabs.currentIndex() == 0 and not self._is_text_editing_focused():
            data = self.canvas.copy_selected()
            if data:
                self._clipboard_widgets = data

    def _cut_selected_widgets(self) -> None:
        if self.center_tabs.currentIndex() == 0 and not self._is_text_editing_focused():
            data = self.canvas.copy_selected()
            if data:
                self._clipboard_widgets = data
                self.canvas.delete_selected()

    def _paste_widgets(self) -> None:
        if self.center_tabs.currentIndex() == 0 and not self._is_text_editing_focused() and self._clipboard_widgets:
            self.canvas.paste_widgets(self._clipboard_widgets)

    def _select_all_widgets(self) -> None:
        if self.center_tabs.currentIndex() == 0 and not self._is_text_editing_focused():
            self.canvas.select_all()

    def _delete_selected_widget(self) -> None:
        if self.center_tabs.currentIndex() == 0 and not self._is_text_editing_focused():
            self.canvas.delete_selected()

    def add_page(self) -> None:
        title, ok = QInputDialog.getText(self, "新建页面", "页面名称:", text=f"页面 {len(self.project.pages) + 1}")
        if not ok or not title.strip():
            return
        page = PageSpec(id=new_id("page"), title=title.strip())

        def _redo() -> None:
            self.project.pages.append(deepcopy(page))
            self._rebuild_nav_tree()
            self._rebuild_page_tabs(select_page_id=page.id)
            self.center_tabs.setCurrentIndex(0)
            self._mark_dirty()

        def _undo() -> None:
            self.project.pages = [p for p in self.project.pages if p.id != page.id]
            self._rebuild_nav_tree()
            self._rebuild_page_tabs()
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(_redo, _undo, f"新建页面 {page.title}"))

    def add_flow(self, *, is_subflow: bool) -> None:
        label = "子流程" if is_subflow else "流程"
        name, ok = QInputDialog.getText(self, f"新建{label}", f"{label}名称:")
        if not ok or not name.strip():
            return
        flow = FlowSpec(id=new_id("sub" if is_subflow else "flow"), name=name.strip())
        (self.project.subflows if is_subflow else self.project.flows).append(flow)
        self._rebuild_nav_tree()
        self.flow_editor.set_flow(flow)
        self.center_tabs.setCurrentIndex(1)
        self._mark_dirty()

    def add_script(self) -> None:
        name, ok = QInputDialog.getText(self, "新建 Python 脚本", "脚本名称:", text="新脚本")
        if not ok or not name.strip():
            return
        sid = new_id("scr")
        scr = ScriptSpec(id=sid, name=name.strip(), path=f"scripts/{sid}.py")
        self.project.scripts.append(scr)
        self._rebuild_nav_tree()
        self.script_editor.set_script(scr)
        self.center_tabs.setCurrentIndex(2)
        self._mark_dirty()

    def delete_nav_selected(self) -> None:
        cur = self.nav_tree.currentItem()
        if cur is None:
            return
        data = cur.data(0, Qt.ItemDataRole.UserRole)
        if not data or data[0] in ("group", "config"):
            return
        kind, ident = data
        if kind == "page":
            self._delete_page_by_id(ident)
            return
        elif kind in ("flow", "subflow", "script"):
            refs = find_references(self.project, kind, ident)
            if refs:
                QMessageBox.warning(self, "无法删除", "该对象仍被以下位置引用:\n" + "\n".join(r[2] for r in refs))
                return
            if kind == "flow":
                self.project.flows = [f for f in self.project.flows if f.id != ident]
                self.flow_editor.set_flow(self.project.flows[0] if self.project.flows else None)
            elif kind == "subflow":
                self.project.subflows = [sf for sf in self.project.subflows if sf.id != ident]
                self.flow_editor.set_flow(self.project.flows[0] if self.project.flows else None)
            elif kind == "script":
                self.project.scripts = [s for s in self.project.scripts if s.id != ident]
                self.script_editor.set_script(self.project.scripts[0] if self.project.scripts else None)
        self._rebuild_nav_tree()
        self._mark_dirty()

    def run_validation(self) -> list[ValidationIssue]:
        self._issues = validate_project(self.project, self.registry)
        self.tbl_issues.setRowCount(0)
        for iss in self._issues:
            row = self.tbl_issues.rowCount()
            self.tbl_issues.insertRow(row)
            self.tbl_issues.setItem(row, 0, QTableWidgetItem(iss.severity.upper()))
            self.tbl_issues.setItem(row, 1, QTableWidgetItem(iss.location_kind))
            self.tbl_issues.setItem(row, 2, QTableWidgetItem(iss.location_id))
            self.tbl_issues.setItem(row, 3, QTableWidgetItem(iss.message))
        self.bot_tabs.setTabText(0, f"问题 ({len(self._issues)})")
        self.append_log(f"[VALIDATE] 发现 {len(self._issues)} 个问题")
        return self._issues

    def _on_issue_double_clicked(self, row: int, _col: int) -> None:
        if not (0 <= row < len(self._issues)):
            return
        iss = self._issues[row]
        if iss.location_kind == "widget":
            self._select_page_tab(iss.parent_id)
            self.canvas.select_widget(iss.location_id)
            self.center_tabs.setCurrentIndex(0)
            return
        elif iss.location_kind == "node":
            for f in (*self.project.flows, *self.project.subflows):
                if f.id == iss.parent_id:
                    self.flow_editor.set_flow(f)
                    self.flow_editor.select_node(iss.location_id)
                    self.center_tabs.setCurrentIndex(1)
                    return
        elif iss.location_kind == "script":
            for s in self.project.scripts:
                if s.id == iss.location_id:
                    self.script_editor.set_script(s)
                    self.center_tabs.setCurrentIndex(2)
                    return

    def _confirm_discard_dirty(self) -> bool:
        if not self.dirty:
            return True
        ans = QMessageBox.question(
            self,
            "未保存的更改",
            "当前工程有未保存的更改，是否先保存？",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if ans == QMessageBox.StandardButton.Cancel:
            return False
        if ans == QMessageBox.StandardButton.Save:
            self.save_current_project()
            return not self.dirty
        return True

    def closeEvent(self, event) -> None:
        if not self._confirm_discard_dirty():
            event.ignore()
            return
        super().closeEvent(event)

    def new_project(self) -> None:
        if not self._confirm_discard_dirty():
            return
        self.project = new_default_project()
        self.project_dir = None
        self._load_project_into_ui()
        self.append_log("[PROJECT] 已新建默认工程")

    def open_project_dialog(self) -> None:
        if not self._confirm_discard_dirty():
            return
        d = QFileDialog.getExistingDirectory(self, "打开工程目录")
        if d:
            try:
                self.open_project(Path(d))
            except Exception as exc:
                self.append_log(f"[ERROR] 打开工程失败: {exc}")
                QMessageBox.warning(self, "打开工程失败", f"无法打开工程目录:\n{d}\n\n原因: {exc}")

    def open_project(self, project_dir: Path | str) -> None:
        self.project = load_project(project_dir)
        self.project_dir = Path(project_dir).resolve()
        self._load_project_into_ui()
        self.append_log(f"[PROJECT] 已打开工程: {self.project_dir}")

    def save_current_project(self) -> None:
        if self.project_dir is None:
            self.save_project_as_dialog()
            return
        try:
            save_project(self.project, self.project_dir)
        except Exception as exc:
            self.append_log(f"[ERROR] 保存工程失败: {exc}")
            QMessageBox.warning(self, "保存工程失败", f"无法保存工程:\n{self.project_dir}\n\n原因: {exc}")
            return
        self.undo_stack.setClean()
        self.dirty = False
        self._refresh_title()
        self.append_log(f"[PROJECT] 已保存: {self.project_dir}")

    def save_project_as_dialog(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择工程保存目录")
        if not d:
            return
        self.project_dir = Path(d).resolve()
        self.save_current_project()

    def _on_undo_clean_changed(self, clean: bool) -> None:
        self.dirty = not clean
        self._refresh_title()

    def _mark_dirty(self) -> None:
        self.dirty = True
        self._refresh_title()

    def _refresh_title(self) -> None:
        star = "*" if self.dirty else ""
        loc = str(self.project_dir) if self.project_dir else "未保存"
        self.setWindowTitle(f"IR Test Designer - {self.project.name}{star} [{loc}]")

    def append_log(self, msg: str) -> None:
        self.log_box.appendPlainText(msg)
