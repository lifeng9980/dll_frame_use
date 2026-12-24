"""WS-1000 Creator 1:1 Designer shell: `UcsDesignerClass` replica on PySide6.

Blueprint evidence (``tmp/ws1000-ui-blueprint.md`` §1、§2、§6.1、§6.2):

* 根窗口 ``UcsDesigner : QMainWindow`` / objectName ``UcsDesignerClass`` / ``resize(1280, 720)``;
* 中央 ``QWidget#centralWidget`` + ``QHBoxLayout#horizontalLayout``(spacing 0, margins 0)
  -> 左 ``NaviBar``(36px) + ``QStackedWidget#pageStack``;
* 5 个顶级菜单 ``解决方案 / 工具 / 设置 / 帮助 / 辅助工具``；
* 工具栏仅图标 24px（本项目额外保留中文文本以便识别）；
* ``designer.dll`` 页 = ``MiniSplitter``[控件箱(200×200) | 画布(``TabBarEx`` + ``QActionToolBar``) | 属性编辑器(300×200)]，
  两个侧边栏分别由 ``QWidgetBoxView``（§2.2）与 ``QPropertyView``（§2.6）承载。

``NaviBar`` 两个模式：``配置``(``config.dll`` 页) 与 ``界面设计``(三栏画布工作区)。
运行按钮直接打开 ``ir_test_runner.ws_runner_window.WsRunnerWindow``，不做任何发布/预检阻塞。
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

from PySide6.QtCore import QMimeData, QSize, Qt, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QDrag, QIcon, QKeySequence, QUndoStack
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import (
    PageSpec,
    ProjectSpec,
    load_project_snapshot,
    new_id,
    project_revision,
    project_write_lock,
    save_project,
)
from ir_test_designer.core.solution import SolutionSpec
from ir_test_designer.core.validation import ValidationIssue, find_page_bindings, validate_project
from ir_test_designer.core.widgets import (
    PALETTE_CATEGORIES,
    WidgetRegistry,
    create_default_widget_registry,
)
from ir_test_designer.gui.canvas import WIDGET_MIME, WidgetPaletteTree
from ir_test_designer.gui.canvas_view import PageCanvas
from ir_test_designer.gui.flow_editor import FlowEditor
from ir_test_designer.gui.preview_dialog import PreviewDialog
from ir_test_designer.gui.property_view import PropertyTreeView
from ir_test_designer.gui.undo_commands import PageMutationCmd
from ir_test_designer.gui.ws_config_page import WsConfigPage, create_ws_module_registry, discover_station_config
from ir_test_designer.gui.ws_navi_bar import NaviBar, load_ws_icon


#: Fallback sheet, used until/unless ``ws_theme.load_designer_qss()`` is available.
#: NaviBar 片段与 WS-1000 ``UcsDesigner.qss`` 一致（§1.1）。
FALLBACK_STYLE = """
QMainWindow, QWidget { background: #f8fafc; color: #0f172a; font-size: 9pt; }
QSplitter::handle { background: #d7dde5; }
QToolBar { background: #ffffff; border-bottom: 1px solid #cbd5e1; spacing: 4px; padding: 3px; }
QToolBar QToolButton { padding: 2px 6px; border-radius: 3px; }
QToolBar QToolButton:hover { background: #e8eef7; }
QTreeWidget, QTableWidget, QPlainTextEdit, QLineEdit, QComboBox { background: #ffffff; border: 1px solid #cbd5e1; }
QPushButton { background: #ffffff; border: 1px solid #cbd5e1; border-radius: 4px; padding: 3px 10px; }
QPushButton:hover { background: #f1f5f9; }
QGroupBox { border: 1px solid #d7dde5; margin-top: 2px; padding-top: 6px; font-weight: 600; }
QStatusBar { background: #eef2f7; border-top: 1px solid #d7dde5; }
QLabel#StyledBar { font-weight: 700; }
NaviBar { background-color: #404142; }
NaviBtn { border: none; background-color: transparent; }
NaviBtn:hover { background-color: #ffffff; }
NaviBtn:checked { background-color: #ffffff; }
"""

#: 11 个对齐动作（§2.4 顺序）+ 对应画布模式。
ALIGN_ACTIONS: tuple[tuple[str, str, str], ...] = (
    ("left", "左对齐", "以主选控件左边缘对齐"),
    ("center_v", "垂直居中", "以主选控件垂直中心对齐"),
    ("right", "右对齐", "以主选控件右边缘对齐"),
    ("top", "上对齐", "以主选控件顶边对齐"),
    ("center_h", "水平居中", "以主选控件水平中心对齐"),
    ("bottom", "下对齐", "以主选控件底边对齐"),
    ("distribute_v", "纵向等间隔对齐", "选中 3 个及以上控件时纵向等间距分布"),
    ("distribute_h", "横向等间隔对齐", "选中 3 个及以上控件时横向等间距分布"),
    ("same_width", "相同宽度", "与主选控件等宽"),
    ("same_height", "相同高度", "与主选控件等高"),
    ("same_size", "相同大小", "与主选控件等宽高"),
)

#: ``QActionToolBar`` 图标：画布模式 -> WS-1000 shared.dll 原版素材名（§2.4）。
WS_TOOLBAR_ICONS: dict[str, str] = {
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

#: 控件箱面板度量（§2.2 ``QWidgetBoxView::minimumSize(200, 200)``）。
WIDGET_BOX_MIN_SIZE = (200, 200)

#: 属性编辑器面板度量（§2.6 ``QPropertyView::minimumSize(300, 200)``）。
PROPERTY_VIEW_MIN_SIZE = (300, 200)


# ``project_revision`` / ``project_write_lock`` / ``load_project_snapshot`` are imported from
# ``ir_test_designer.core.project`` (single source of truth: the revision also covers every
# referenced external ``scripts/*.py``) and re-exported here for the GUI/test surface.


def _ws_theme_icon(name: str, *, fallback: str = "", size: int = 24) -> QIcon:
    """Resolve a WS-1000 icon via ``ws_theme.ws_icon`` with a crisp fallback.

    ``name`` is the original ``:/images/<name>`` filename. When the extracted
    bundle does not carry it (or ``ws_theme`` is not importable yet) the vector
    fallback of :func:`ws_navi_bar.load_ws_icon` keeps the button readable, so a
    missing asset never renders an empty 24x24 hole.
    """
    try:  # 主题/素材模块可能尚未就绪，保持惰性导入
        from ir_test_designer.gui.ws_theme import ws_icon as _theme_icon
    except Exception:  # pragma: no cover - only when ws_theme is missing
        _theme_icon = None
    if _theme_icon is not None:
        try:
            icon = _theme_icon(name)
        except Exception:  # pragma: no cover - defensive
            icon = None
        if isinstance(icon, QIcon) and not icon.isNull():
            return icon
    return load_ws_icon(fallback or Path(name).stem, size, chip=False)


#: 对齐工具条图标尺寸：原版素材为 16x16，按 1:1 像素渲染（按钮仍为 24x24）。
TOOLBAR_ICON_SIZE = 16


def ws_toolbar_icon(key: str, size: int = TOOLBAR_ICON_SIZE) -> QIcon:
    """Return the exact WS-1000 §2.4 toolbar icon for ``key`` (``undo``/``left``/…)."""
    return _ws_theme_icon(WS_TOOLBAR_ICONS.get(key, f"{key}.png"), fallback=key, size=size)


class _WorkspaceStack(QStackedWidget):
    """Only the active editor contributes to the width of the workspace."""

    def minimumSizeHint(self) -> QSize:
        page = self.currentWidget()
        if page is None:
            return super().minimumSizeHint()
        return page.minimumSizeHint().expandedTo(page.minimumSize())

    def sizeHint(self) -> QSize:
        page = self.currentWidget()
        return page.sizeHint() if page is not None else super().sizeHint()


class QWidgetBoxView(QWidget):
    """WS-1000 `QWidgetBoxView` (控件箱, §2.2).

    ``minimumSize(200, 200)`` pane holding the 24px ``_StyledBar("控件箱")`` header
    above the flat ``WidgetBoxTreeWidget`` (24x24 icons, alternating rows, no frame,
    per-pixel scrolling).
    """

    def __init__(self, registry: WidgetRegistry | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QWidgetBoxView")
        self.setMinimumSize(*WIDGET_BOX_MIN_SIZE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.styled_bar = _StyledBar("控件箱", self)
        layout.addWidget(self.styled_bar, 0)
        self.tree = WidgetBoxTree(registry, self)
        self.tree.setMinimumWidth(180)
        layout.addWidget(self.tree, 1)

    def add_compat_palette(self, palette: QWidget) -> None:
        """Attach the legacy grouped palette (kept hidden for older call sites)."""
        palette.setParent(self)
        palette.hide()
        self.layout().addWidget(palette)

    def title(self) -> str:
        return self.styled_bar.title()


class QPropertyView(QWidget):
    """WS-1000 `QPropertyView` (属性编辑器, §2.6).

    ``minimumSize(300, 200)`` pane: ``_StyledBar("属性编辑器")`` + the two-column
    property tree (``属性 | 值``, first column 150px).
    """

    def __init__(self, content: QWidget | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QPropertyView")
        self.setMinimumSize(*PROPERTY_VIEW_MIN_SIZE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.styled_bar = _StyledBar("属性编辑器", self)
        layout.addWidget(self.styled_bar, 0)
        self.content: QWidget | None = None
        if content is not None:
            self.set_content(content)

    def set_content(self, content: QWidget) -> None:
        """Install the property tree below the pane header."""
        self.content = content
        content.setParent(self)
        self.layout().addWidget(content, 1)

    def title(self) -> str:
        return self.styled_bar.title()


class _StyledBar(QWidget):
    """WS-1000 `StyledBar`: thin pane header (24px) with a bold title."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("StyledBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(24)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(6, 0, 6, 0)
        self._layout.setSpacing(4)
        self._label = QLabel(title, self)
        self._label.setObjectName("StyledBar")
        font = self._label.font()
        font.setBold(True)
        self._label.setFont(font)
        self._layout.addWidget(self._label)
        self._layout.addStretch(1)

    def title(self) -> str:
        return self._label.text()

    def add_widget(self, widget: QWidget) -> None:
        self._layout.insertWidget(self._layout.count() - 1, widget)


class QActionToolBar(QWidget):
    """WS-1000 `QActionToolBar`: compact 24x24 icon-button strip (撤销/重做 + 11 对齐)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QActionToolBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(26)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(2, 1, 2, 1)
        self._layout.setSpacing(1)
        self._layout.addStretch(1)

    def add_action(self, action: QAction) -> QToolButton:
        button = QToolButton(self)
        button.setDefaultAction(action)
        button.setFixedSize(24, 24)
        button.setIconSize(QSize(TOOLBAR_ICON_SIZE, TOOLBAR_ICON_SIZE))
        button.setAutoRaise(True)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._layout.insertWidget(self._layout.count() - 1, button)
        return button

    def add_separator(self) -> None:
        line = QFrame(self)
        line.setFrameShape(QFrame.Shape.VLine)
        line.setFrameShadow(QFrame.Shadow.Plain)
        line.setFixedWidth(1)
        self._layout.insertWidget(self._layout.count() - 1, line)


class TabBarEx(QTabWidget):
    """WS-1000 `TabBarEx`: page tab strip above the canvas (closable + movable)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TabBarEx")
        self.setTabsClosable(True)
        self.setMovable(True)
        self.setDocumentMode(True)

    def add_page(self, widget: QWidget, title: str) -> int:
        return self.addTab(widget, title)

    def remove_page(self, index: int) -> QWidget | None:
        widget = self.widget(index)
        self.removeTab(index)
        return widget

    def set_tab_name(self, index: int, name: str) -> None:
        self.setTabText(index, name)

    def set_cur_tab(self, index: int) -> None:
        self.setCurrentIndex(index)


#: 控件箱图标：逻辑 kind -> ``ws_assets/icons/shared`` 素材名（先命中者优先）。
#: 新增控件（开关/单选框/滑动条/表格/直方图）在这里补上 WS-1000 的 24x24 素材，
#: 无需改动共享的 ``ws_navi_bar.load_ws_icon`` 别名表。
_WIDGET_BOX_ICONS: dict[str, tuple[str, ...]] = {
    "group_box": ("shared/groupbox",),
    "label": ("shared/label",),
    "switch": ("shared/switchbutton", "shared/switch-on"),
    "button": ("shared/pushbutton",),
    "radio": ("shared/radiobutton",),
    "checkbox": ("shared/checkbox",),
    "text_input": ("shared/lineedit",),
    "log": ("shared/plaintextedit", "shared/textedit"),
    "combo": ("shared/combobox",),
    "number_input": ("shared/spinbox",),
    "slider": ("shared/hslider", "shared/slideRail"),
    "table": ("shared/table",),
    "status_led": ("shared/indicationlamp",),
    "plot1d": ("shared/lineChart", "shared/outputchart"),
    "plot2d": ("shared/image", "shared/histogram"),
    "histogram": ("shared/histogram",),
    "kpi": ("shared/outputchart",),
}


def _widget_box_icon(kind: str, size: int = 24) -> QIcon:
    """Return the 24x24 控件箱 icon for ``kind`` (shared asset bundle, vector fallback)."""
    try:  # 主题/素材模块可能尚未就绪，保持惰性导入
        from ir_test_designer.gui.ws_theme import ws_icon as _theme_icon
    except Exception:  # pragma: no cover - only when ws_theme is missing
        _theme_icon = None
    if _theme_icon is not None:
        for key in _WIDGET_BOX_ICONS.get(kind, ()):
            try:
                icon = _theme_icon(key)
            except Exception:
                icon = None
            if isinstance(icon, QIcon) and not icon.isNull():
                return icon
    return load_ws_icon(kind, size, chip=False)


class WidgetBoxTree(QTreeWidget):
    """WS-1000 `WidgetBoxTreeWidget`: 两组可折叠灰色标题 + 24x24 图标条目。

    顶层两个分组标题为 ``基础控件`` 与 ``高级控件``（默认展开，与 WS-1000 控件箱
    截图一致）；每个叶子条目既能拖拽到画布（``startDrag``），也能双击添加
    （``widget_activated``）。
    """

    #: ``UserRole + 1`` marks a group header row (group title, no drag payload).
    GROUP_ROLE = int(Qt.ItemDataRole.UserRole) + 1

    widget_activated = Signal(str, str, int, int)

    def __init__(self, registry: WidgetRegistry | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("WidgetBoxTreeWidget")
        self._registry = registry or create_default_widget_registry()
        self.setIndentation(14)
        self.setRootIsDecorated(True)
        self.setHeaderHidden(True)
        self.setIconSize(QSize(24, 24))
        self.setAlternatingRowColors(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setUniformRowHeights(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.itemDoubleClicked.connect(self._on_double_click)
        self.rebuild()

    # ------------------------------------------------------------------ 构建
    def rebuild(self) -> None:
        self.clear()
        grouped = self._registry.list_by_category()
        categories = [cat for cat in PALETTE_CATEGORIES if cat in grouped]
        categories += [cat for cat in grouped if cat not in categories]
        if not categories:  # 空注册表也要显示两个 WS-1000 分组标题
            categories = list(PALETTE_CATEGORIES)

        for cat in categories:
            specs = grouped.get(cat, [])
            header = QTreeWidgetItem([cat])
            header.setData(0, self.GROUP_ROLE, cat)
            header.setFlags(Qt.ItemFlag.ItemIsEnabled)
            font = header.font(0)
            font.setBold(True)
            header.setFont(0, font)
            header.setForeground(0, QBrush(QColor("#475569")))
            header.setBackground(0, QBrush(QColor("#e5eaf1")))
            header.setToolTip(0, f"{cat} · {len(specs)} 个控件")
            self.addTopLevelItem(header)
            header.setFirstColumnSpanned(True)
            for spec in specs:
                width, height = spec.default_size
                item = QTreeWidgetItem([spec.display_name])
                item.setData(0, Qt.ItemDataRole.UserRole, (spec.kind, spec.display_name, width, height))
                item.setIcon(0, _widget_box_icon(spec.kind, 24))
                item.setToolTip(0, f"{spec.display_name}（{spec.kind}）· 拖拽或双击添加到画布")
                header.addChild(item)
            header.setExpanded(True)

    # ------------------------------------------------------------------ 查询
    def topLevelItemCount(self) -> int:  # noqa: N802 - Qt override, 兼容旧断言
        """Return the number of draggable entries (group headers are transparent)."""
        total = QTreeWidget.topLevelItemCount(self)
        entries = sum(self.topLevelItem(i).childCount() for i in range(total))
        return entries or total

    def group_titles(self) -> list[str]:
        """Return the visible group header titles in display order."""
        return [
            self.topLevelItem(i).text(0) for i in range(QTreeWidget.topLevelItemCount(self))
        ]

    def entries(self) -> list[QTreeWidgetItem]:
        """Return every draggable widget entry, across both groups."""
        return [
            self.topLevelItem(i).child(j)
            for i in range(QTreeWidget.topLevelItemCount(self))
            for j in range(self.topLevelItem(i).childCount())
        ]

    def find_entry(self, kind: str) -> QTreeWidgetItem | None:
        """Return the palette entry for ``kind`` (``None`` when not registered)."""
        for item in self.entries():
            data = item.data(0, Qt.ItemDataRole.UserRole)
            if data and data[0] == kind:
                return item
        return None

    def item_mime(self, item: QTreeWidgetItem | None) -> QMimeData | None:
        """Build the drag payload for a palette entry (``None`` for group headers)."""
        data = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        if not data:
            return None
        kind, title, width, height = data
        mime = QMimeData()
        mime.setData(WIDGET_MIME, json.dumps({"kind": kind, "title": title, "w": width, "h": height}).encode("utf-8"))
        return mime

    # ------------------------------------------------------------------ 交互
    def _on_double_click(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data:
            self.widget_activated.emit(*data)

    def startDrag(self, _supported_actions) -> None:  # noqa: N802 - Qt override
        mime = self.item_mime(self.currentItem())
        if mime is None:
            return
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


def _load_designer_qss() -> str:
    """Return the WS-1000 designer sheet, falling back to the local sheet."""
    try:  # pragma: no cover - depends on the theme worker's module
        from ir_test_designer.gui.ws_theme import load_designer_qss as _theme_qss
    except Exception:
        return FALLBACK_STYLE
    try:
        qss = _theme_qss()
    except Exception:
        return FALLBACK_STYLE
    return qss if isinstance(qss, str) and qss.strip() else FALLBACK_STYLE


class IrTestDesignerWindow(QMainWindow):
    """WS-1000 `UcsDesignerClass` replica: NaviBar + 配置页 / 三栏画布页."""

    def __init__(
        self,
        *,
        project: ProjectSpec | None = None,
        registry: Any | None = None,
        widget_registry: WidgetRegistry | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.registry = registry or create_ws_module_registry()
        self.widget_registry = widget_registry or create_default_widget_registry()
        # WS-1000 多工程解决方案：启动时只有一个工程（即当前工程）。
        self.solution: SolutionSpec = SolutionSpec.with_project(project)
        self._dirty_projects: set[str] = set()
        self._syncing_solution = False
        self._loading_project = False
        self.undo_stack = QUndoStack(self)
        self.undo_stack.cleanChanged.connect(self._on_undo_clean_changed)
        self._clipboard_widgets: list[dict] = []
        self._issues: list[ValidationIssue] = []
        self._log_lines: list[str] = []
        self._runner_window: Any = None
        self._last_preview_dialog: PreviewDialog | None = None
        #: 磁盘上 ``project.json`` 的 SHA-256 基线：保存前对比以检测外部（如 MCP）改动。
        self._loaded_revision: str | None = None
        #: 每个工程（``project.project_id``）的磁盘基线：切回已打开工程时绝不重新哈希磁盘。
        self._project_revisions: dict[str, str] = {}

        self.setObjectName("UcsDesignerClass")
        self.resize(1280, 720)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setWindowTitle(self.project.name)
        self.setStyleSheet(_load_designer_qss())

        self._build_actions()
        self._build_menus()
        self._build_toolbars()
        self._build_center()
        self._build_statusbar()
        self._load_project_into_ui()

    # ------------------------------------------------------------------ 解决方案视图
    @property
    def project(self) -> ProjectSpec:
        """当前激活工程（解决方案中被选中的那个）。"""
        return self.solution.active_project()

    @property
    def project_dir(self) -> Path | None:
        """当前激活工程的磁盘目录（未保存过则为 ``None``）。"""
        return self.solution.project_dir(self.solution.active_project_id)

    @project_dir.setter
    def project_dir(self, project_dir: Path | str | None) -> None:
        self.solution.set_project_dir(self.solution.active_project_id, project_dir)

    @property
    def dirty(self) -> bool:
        """当前激活工程是否存在未保存更改（按工程独立记账）。"""
        return self.solution.active_project_id in self._dirty_projects

    @dirty.setter
    def dirty(self, value: bool) -> None:
        if value:
            self._dirty_projects.add(self.solution.active_project_id)
        else:
            self._dirty_projects.discard(self.solution.active_project_id)

    # ------------------------------------------------------------------ 动作
    def _build_actions(self) -> None:
        self.act_new = QAction(load_ws_icon("new", 18, chip=False), "新建", self)
        self.act_open = QAction(load_ws_icon("open", 18, chip=False), "打开", self)
        self.act_save = QAction(load_ws_icon("save", 18, chip=False), "保存", self)
        self.act_save.setShortcut(QKeySequence.StandardKey.Save)
        self.act_save_as = QAction("另存为", self)
        self.act_close = QAction(load_ws_icon("close", 18, chip=False), "关闭", self)

        # 撤销/重做：Ctrl+Z / Ctrl+Y（§2.4 ``FormManager.Undo`` / ``FormManager.Redo``）
        # 不用 ``QUndoStack.createUndoAction``：它直接连到 ``stack.undo``，无法在预览
        # （``design_mode=False``）下拦截；改为显式槽位，由 :meth:`_sync_undo_actions` 维护
        # 文本/可用状态，保持原版行为（图标 + Ctrl+Z/Ctrl+Y + “撤销 <命令>”）。
        self.act_undo = QAction(ws_toolbar_icon("undo"), "撤销", self)
        self.act_undo.setShortcuts([QKeySequence(QKeySequence.StandardKey.Undo), QKeySequence("Ctrl+Z")])
        self.act_undo.triggered.connect(self.undo)
        self.act_redo = QAction(ws_toolbar_icon("redo"), "重做", self)
        self.act_redo.setShortcuts([QKeySequence(QKeySequence.StandardKey.Redo), QKeySequence("Ctrl+Y")])
        self.act_redo.triggered.connect(self.redo)
        self.undo_stack.canUndoChanged.connect(self._on_undo_stack_state_changed)
        self.undo_stack.canRedoChanged.connect(self._on_undo_stack_state_changed)
        self.undo_stack.undoTextChanged.connect(self._on_undo_stack_state_changed)
        self.undo_stack.redoTextChanged.connect(self._on_undo_stack_state_changed)
        self._sync_undo_actions()

        self.act_run = QAction(load_ws_icon("run", 18, chip=False), "运行 (WsRunner)", self)
        self.act_run.setToolTip("直接打开 Runner 窗口；不做发布/预检阻塞")
        self.act_preview = QAction(load_ws_icon("preview", 18, chip=False), "预览窗口", self)
        self.act_preview.setShortcut(QKeySequence("Ctrl+R"))
        self.act_quick_save = QAction("快捷保存", self)
        self.act_about = QAction("关于", self)
        self.act_version_log = QAction("版本更新日志", self)
        self.act_user_manual = QAction("使用手册", self)
        self.act_ini_dat = QAction("ini&dat转换工具", self)
        self.act_img_gray = QAction("图片转灰度文件工具", self)

        self.act_new.triggered.connect(self.new_project)
        self.act_open.triggered.connect(self.open_project_dialog)
        self.act_save.triggered.connect(self.save_current_project)
        self.act_save_as.triggered.connect(self.save_project_as_dialog)
        self.act_close.triggered.connect(self.close)
        self.act_run.triggered.connect(self.open_runner_window)
        self.act_preview.triggered.connect(self.open_preview_dialog)
        self.act_quick_save.triggered.connect(self.quick_save)
        self.act_about.triggered.connect(self._show_about)
        self.act_version_log.triggered.connect(
            lambda: QMessageBox.information(self, "版本更新日志", "WS-1000 Creator 1:1 界面复刻（clean_test_plt）。")
        )
        self.act_user_manual.triggered.connect(
            lambda: QMessageBox.information(self, "使用手册", "参见 docs/ws1000-designer-spec.md 与 docs/ws1000-runner-spec.md。")
        )
        self.act_ini_dat.triggered.connect(
            lambda: QMessageBox.information(self, "ini&dat转换工具", "当前阶段未实现该工具。")
        )
        self.act_img_gray.triggered.connect(
            lambda: QMessageBox.information(self, "图片转灰度文件工具", "当前阶段未实现该工具。")
        )

        # 选中态驱动：切回画布页方可对齐/撤销
        for act in (self.act_undo, self.act_redo):
            act.setShortcutContext(Qt.ShortcutContext.WindowShortcut)

    # ------------------------------------------------------------------ 撤销/重做槽位
    def _on_undo_stack_state_changed(self, *_args: Any) -> None:
        self._sync_undo_actions()

    def _sync_undo_actions(self) -> None:
        """Mirror ``QUndoStack`` state onto the undo/redo actions (gated by design mode)."""
        editable = self._all_canvases_editable()
        undo_text = self.undo_stack.undoText()
        redo_text = self.undo_stack.redoText()
        self.act_undo.setText(f"撤销 {undo_text}" if undo_text else "撤销")
        self.act_redo.setText(f"重做 {redo_text}" if redo_text else "重做")
        self.act_undo.setEnabled(editable and self.undo_stack.canUndo())
        self.act_redo.setEnabled(editable and self.undo_stack.canRedo())

    def _canvas_editable(self) -> bool:
        """``True`` when the active page canvas accepts edits (``design_mode`` on)."""
        tabs = getattr(self, "page_tabs", None)
        if tabs is None:
            fallback = getattr(self, "_fallback_canvas", None)
            return True if fallback is None else fallback.design_mode
        return self.canvas.design_mode

    def _all_canvases_editable(self) -> bool:
        """``True`` only when no page in the active project is locked in preview mode."""
        if getattr(self, "page_tabs", None) is None:
            return self._canvas_editable()
        canvases = self._iter_canvases()
        if not canvases:
            return self._canvas_editable()
        return all(c.design_mode for c in canvases)

    def undo(self) -> bool:
        """Window-level undo slot: blocked if any page is locked in preview mode."""
        if not self._all_canvases_editable() or not self.undo_stack.canUndo():
            return False
        self.undo_stack.undo()
        return True

    def redo(self) -> bool:
        """Window-level redo slot: blocked if any page is locked in preview mode."""
        if not self._all_canvases_editable() or not self.undo_stack.canRedo():
            return False
        self.undo_stack.redo()
        return True

    def _build_menus(self) -> None:
        bar = self.menuBar()
        bar.setObjectName("menuBar")

        self.menu_solution = bar.addMenu("解决方案")
        self.menu_solution.addActions([self.act_new, self.act_open])
        self.menu_solution.addActions([self.act_save, self.act_save_as])
        self.menu_solution.addAction(self.act_close)

        self.menu_tool = bar.addMenu("工具")
        self.menu_tool.addActions([self.act_run, self.act_preview])

        self.menu_set = bar.addMenu("设置")
        self.menu_set.addAction(self.act_quick_save)

        self.menu_help = bar.addMenu("帮助")
        self.menu_help.addActions([self.act_about, self.act_version_log, self.act_user_manual])

        self.menu_aux = bar.addMenu("辅助工具")
        self.menu_aux.addActions([self.act_ini_dat, self.act_img_gray])

    def _build_toolbars(self) -> None:
        toolbar = QToolBar("ToolBar.Project", self)
        toolbar.setObjectName("ToolBar.Project")
        toolbar.setMovable(False)
        toolbar.setIconSize(QSize(24, 24))
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, toolbar)
        toolbar.addActions([self.act_new, self.act_open, self.act_save])
        self._toolbar_undo_sep = toolbar.addSeparator()
        self._tb_act_undo = QAction(self.act_undo.icon(), self.act_undo.text(), self)
        self._tb_act_undo.setToolTip(self.act_undo.toolTip())
        self._tb_act_undo.setEnabled(self.act_undo.isEnabled())
        self._tb_act_undo.triggered.connect(self.act_undo.trigger)
        self.act_undo.changed.connect(
            lambda: self._tb_act_undo.setEnabled(self.act_undo.isEnabled())
        )
        self._tb_act_redo = QAction(self.act_redo.icon(), self.act_redo.text(), self)
        self._tb_act_redo.setToolTip(self.act_redo.toolTip())
        self._tb_act_redo.setEnabled(self.act_redo.isEnabled())
        self._tb_act_redo.triggered.connect(self.act_redo.trigger)
        self.act_redo.changed.connect(
            lambda: self._tb_act_redo.setEnabled(self.act_redo.isEnabled())
        )
        toolbar.addActions([self._tb_act_undo, self._tb_act_redo])
        toolbar.addSeparator()
        toolbar.addAction(self.act_run)
        self.toolbar = toolbar

    # ------------------------------------------------------------------ 中央区
    def _build_center(self) -> None:
        central = QWidget(self)
        central.setObjectName("centralWidget")
        layout = QHBoxLayout(central)
        layout.setObjectName("horizontalLayout")
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.navi_bar = NaviBar(central)
        self.navi_bar.add_item("配置", load_ws_icon("config"))
        self.navi_bar.add_item("界面设计", load_ws_icon("designer"))

        self.page_stack = QStackedWidget(central)
        self.page_stack.setObjectName("pageStack")
        self.page_stack.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.config_page = WsConfigPage(self.project, undo_stack=self.undo_stack, parent=self.page_stack)
        self.page_stack.addWidget(self.config_page)  # index 0: 配置
        self.center_tabs = self._build_designer_workspace(self.page_stack)
        self.page_stack.addWidget(self.center_tabs)  # index 1: 界面设计

        layout.addWidget(self.navi_bar, 0)
        layout.addWidget(self.page_stack, 1)
        self.setCentralWidget(central)

        self.navi_bar.item_clicked.connect(self.set_mode_page)
        # 配置页信号按需连接：``project_selected`` / ``set_solution`` 由并行改动的
        # ``ws_config_page`` 提供，缺失时保持单工程行为而不报错。
        for signal_name, slot in (
            ("modified", self._on_config_modified),
            ("save_requested", self.save_current_project),
            ("new_project_requested", self._on_config_new_project),
            ("import_project_requested", self.open_project_dialog),
            ("edit_flow_tree_requested", self._open_flow_tree_editor),
            ("project_selected", self._on_config_project_selected),
        ):
            signal = getattr(self.config_page, signal_name, None)
            if signal is not None and hasattr(signal, "connect"):
                signal.connect(slot)

        self.set_mode_page(1)

    def _build_designer_workspace(self, parent: QWidget) -> QStackedWidget:
        stack = _WorkspaceStack(parent)
        stack.currentChanged.connect(stack.updateGeometry)
        stack.currentChanged.connect(lambda _idx=0: self._sync_toolbar_undo_visibility())
        stack.setObjectName("centerTabs")

        workspace = QWidget(stack)
        workspace_lay = QHBoxLayout(workspace)
        workspace_lay.setContentsMargins(0, 0, 0, 0)
        workspace_lay.setSpacing(0)

        self._fallback_canvas = PageCanvas(self.undo_stack, workspace)
        self._fallback_canvas.hide()

        splitter = QSplitter(Qt.Orientation.Horizontal, workspace)
        splitter.setObjectName("MiniSplitter")
        splitter.setChildrenCollapsible(False)
        self.workspace_splitter = splitter

        # [0] 控件箱（designer.dll ``QWidgetBoxView``，§2.2）
        widget_box_view = QWidgetBoxView(self.widget_registry, splitter)
        self.widget_box_view = widget_box_view
        self.widget_box = widget_box_view.tree
        self.widget_box.widget_activated.connect(self._on_palette_add)
        # 分组式控件框（历史 API / 拖拽源），WS-1000 1:1 页只展示扁平列表
        self.palette_tree = WidgetPaletteTree(self.widget_registry, widget_box_view)
        self.palette_tree.widget_activated.connect(self._on_palette_add)
        widget_box_view.add_compat_palette(self.palette_tree)
        splitter.addWidget(widget_box_view)

        # [1] 画布
        canvas_pane = QWidget(splitter)
        canvas_lay = QVBoxLayout(canvas_pane)
        canvas_lay.setContentsMargins(0, 0, 0, 0)
        canvas_lay.setSpacing(0)

        canvas_bar = QWidget(canvas_pane)
        canvas_bar.setFixedHeight(28)
        bar_lay = QHBoxLayout(canvas_bar)
        bar_lay.setContentsMargins(5, 1, 5, 1)
        bar_lay.setSpacing(0)
        self.project_combo = QComboBox(canvas_bar)
        self.project_combo.setFixedWidth(150)
        self.project_combo.currentIndexChanged.connect(self._on_project_combo_activated)
        bar_lay.addWidget(self.project_combo)
        self.action_toolbar = QActionToolBar(canvas_bar)
        self.action_toolbar.add_action(self.act_undo)
        self.action_toolbar.add_action(self.act_redo)
        self.action_toolbar.add_separator()
        self.align_actions: list[QAction] = []
        for mode, label, tip in ALIGN_ACTIONS:
            act = QAction(ws_toolbar_icon(mode), label, self)
            act.setToolTip(tip)
            act.triggered.connect(lambda _checked=False, m=mode: self.canvas.align_selected(m))
            self.align_actions.append(act)
            self.action_toolbar.add_action(act)
        bar_lay.addWidget(self.action_toolbar, 1)
        self.btn_edit_bound_flow = QPushButton("编辑绑定流程 ↗", canvas_bar)
        self.btn_edit_bound_flow.setObjectName("editBoundFlowBtn")
        self.btn_edit_bound_flow.setFixedHeight(24)
        self.btn_edit_bound_flow.setEnabled(False)
        self.btn_edit_bound_flow.setToolTip("选中绑定了流程的按钮/开关后，一键跳转到该流程的编排树")
        self.btn_edit_bound_flow.clicked.connect(self.open_selected_widget_flow)
        bar_lay.addWidget(self.btn_edit_bound_flow)

        self.btn_wide_canvas = QPushButton("宽屏画布", canvas_bar)
        self.btn_wide_canvas.setObjectName("wideCanvasBtn")
        self.btn_wide_canvas.setCheckable(True)
        self.btn_wide_canvas.setFixedHeight(24)
        self.btn_wide_canvas.setToolTip("临时折叠左侧控件箱，为 1024/1536 px 宽页腾出完整水平编辑视口")
        self.btn_wide_canvas.toggled.connect(self.toggle_wide_canvas)
        bar_lay.addWidget(self.btn_wide_canvas)
        canvas_lay.addWidget(canvas_bar)

        self.page_tabs = TabBarEx(canvas_pane)
        self.page_tabs.tabCloseRequested.connect(self._on_page_tab_close)
        self.page_tabs.tabBarDoubleClicked.connect(self._on_page_tab_rename)
        self.page_tabs.tabBar().tabMoved.connect(self._on_page_tab_moved)
        self.page_tabs.currentChanged.connect(self._on_page_tab_changed)
        self.btn_tab_add_page = QPushButton("+", self.page_tabs)
        self.btn_tab_add_page.setFixedSize(24, 22)
        self.btn_tab_add_page.setToolTip("新建页面")
        self.btn_tab_add_page.clicked.connect(self.add_page)
        self.page_tabs.setCornerWidget(self.btn_tab_add_page, Qt.Corner.TopRightCorner)
        canvas_lay.addWidget(self.page_tabs, 1)
        splitter.addWidget(canvas_pane)

        # [2] 属性编辑器（designer.dll ``QPropertyView``，§2.6）
        # 先建 QPropertyView（直接以 splitter 为父对象），再把属性树作为其子控件，
        # 避免属性树先被 splitter 临时接管、再由 set_content 重新挂载。
        property_view = QPropertyView(parent=splitter)
        self.property_view = property_view
        self.inspector = PropertyTreeView(
            self.registry,
            self.widget_registry,
            self.undo_stack,
            property_view,
            apply_props_fn=self._cmd_apply_props,
        )
        property_view.set_content(self.inspector)
        self.inspector.widget_changed.connect(lambda wid: self.canvas.refresh_widget(wid))
        splitter.addWidget(property_view)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([220, 760, 300])
        workspace_lay.addWidget(splitter, 1)
        stack.addWidget(workspace)  # index 0: designer.dll 三栏画布页

        self.flow_editor = FlowEditor(self.registry, self.undo_stack, stack)
        self.flow_editor.flow_modified.connect(self._mark_dirty)
        self.flow_editor.back_requested.connect(lambda: self.center_tabs.setCurrentIndex(0))
        stack.addWidget(self.flow_editor)  # index 1: 流程树编辑器（配置页可跳转）
        return stack

    def _build_statusbar(self) -> None:
        bar = self.statusBar()
        bar.setObjectName("statusBar")
        self.status_label = QLabel("就绪", self)
        bar.addWidget(self.status_label, 1)
        self.issue_label = QPushButton("问题 0", self)
        self.issue_label.setObjectName("issueStatusBtn")
        self.issue_label.setFlat(True)
        self.issue_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.issue_label.setToolTip("点击查看静态检查结果并定位到对应控件/流程节点")
        self.issue_label.clicked.connect(self.show_issues_dialog)
        bar.addPermanentWidget(self.issue_label)

    def _sync_toolbar_undo_visibility(self) -> None:
        """Hide duplicate Undo/Redo buttons on ``ToolBar.Project`` while ``QActionToolBar`` is active."""
        toolbar = getattr(self, "toolbar", None)
        page_stack = getattr(self, "page_stack", None)
        center_tabs = getattr(self, "center_tabs", None)
        if toolbar is None or page_stack is None or center_tabs is None:
            return
        canvas_active = page_stack.currentIndex() == 1 and center_tabs.currentIndex() == 0
        show_in_top = not canvas_active
        sep = getattr(self, "_toolbar_undo_sep", None)
        if sep is not None:
            sep.setVisible(show_in_top)
        for act in (
            getattr(self, "_tb_act_undo", None),
            getattr(self, "_tb_act_redo", None),
        ):
            if act is not None:
                act.setVisible(show_in_top)

    # ------------------------------------------------------------------ 模式切换
    def set_mode_page(self, index: int) -> None:
        """`UcsDesigner::OnNaviItemClicked`: switch the stacked mode page."""
        if not (0 <= index < self.page_stack.count()):
            return
        self.page_stack.setCurrentIndex(index)
        self.navi_bar.set_current(index)
        if index == 1:
            self.center_tabs.setCurrentIndex(0)
            self.inspector.set_project(self.project)
            self.inspector._rebuild()
        elif index == 0:
            self.config_page.select_page(self.config_page.current_key)
        self._sync_toolbar_undo_visibility()

    def open_config_page(self, key: str) -> QWidget:
        page = self.config_page.select_page(key)
        self.set_mode_page(0)
        return page

    def _open_flow_tree_editor(self, flow_id: str = "") -> None:
        self.set_mode_page(1)
        self.center_tabs.setCurrentIndex(1)
        flows = list(self.project.flows) + list(self.project.subflows)
        target = next((f for f in flows if f.id == flow_id), None) if flow_id else None
        if target is None:
            target = self.project.flows[0] if self.project.flows else None
        self.flow_editor.set_project(self.project)
        self.flow_editor.set_flow(target)

    def _selected_widget_flow_id(self, selections: list[Any] | None = None) -> str:
        if selections is None:
            canvas = self.canvas
            page = canvas._page
            selections = [w for w in (page.widgets if page else []) if w.id in canvas.selected_ids]
        if len(selections) != 1:
            return ""
        spec = selections[0]
        bind = spec.bind or {}
        props = spec.props or {}
        return str(
            bind.get("flow_id")
            or bind.get("flow")
            or props.get("on_flow_id")
            or props.get("off_flow_id")
            or ""
        ).strip()

    def _sync_canvas_context_bar(self, selections: list[Any] | None = None) -> None:
        btn = getattr(self, "btn_edit_bound_flow", None)
        if btn is None:
            return
        fid = self._selected_widget_flow_id(selections)
        if not fid:
            btn.setEnabled(False)
            btn.setText("编辑绑定流程 ↗")
            return
        flow = next((f for f in (*self.project.flows, *self.project.subflows) if f.id == fid), None)
        label = flow.name if flow is not None else fid
        if len(label) > 14:
            label = label[:13] + "…"
        btn.setEnabled(True)
        btn.setText(f"编辑流程: {label} ↗")

    def open_selected_widget_flow(self) -> bool:
        fid = self._selected_widget_flow_id()
        if not fid:
            return False
        self._open_flow_tree_editor(fid)
        return True

    def toggle_wide_canvas(self, checked: bool) -> None:
        box = getattr(self, "widget_box_view", None)
        splitter = getattr(self, "workspace_splitter", None)
        if box is not None:
            box.setVisible(not bool(checked))
        if splitter is not None:
            total = max(900, splitter.width())
            if checked:
                splitter.setSizes([0, max(600, total - 300), 300])
            else:
                splitter.setSizes([220, max(480, total - 520), 300])

    def _on_config_modified(self) -> None:
        self._refresh_project_combo()
        self._mark_dirty()

    def _on_config_new_project(self) -> None:
        if self._syncing_solution:
            return
        self.new_project()

    def _on_config_project_selected(self, project_id: str) -> None:
        """配置页下发工程选择（``project_selected(str)``）。"""
        if self._syncing_solution or not project_id:
            return
        if str(project_id) == self.solution.active_project_id:
            return
        self.switch_active_project(str(project_id))

    def _on_project_combo_activated(self, index: int) -> None:
        """画布顶部工程下拉：在解决方案内的多个工程间切换。"""
        project_id = self.project_combo.itemData(index)
        if not project_id or str(project_id) == self.solution.active_project_id:
            return
        self.switch_active_project(str(project_id))

    def switch_active_project(self, project_id: str) -> bool:
        """切激活工程并重建画布/属性检查器/配置页（各工程内存编辑均保留）。"""
        try:
            project = self.solution.set_active(project_id)
        except KeyError:
            self.append_log(f"[SOLUTION] 未知工程: {project_id}")
            return False
        if self._syncing_solution:
            return True
        self._load_project_into_ui()
        self.append_log(f"[SOLUTION] 已切换到工程: {project.name}")
        return True

    def _refresh_project_combo(self) -> None:
        """下拉里展示解决方案内**全部**工程，选中当前激活工程。"""
        active_id = self.solution.active_project_id
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        active_index = 0
        for index, project in enumerate(self.solution.projects):
            self.project_combo.addItem(project.name, project.project_id)
            if project.project_id == active_id:
                active_index = index
        if self.project_combo.count() > 0:
            self.project_combo.setCurrentIndex(active_index)
        self.project_combo.blockSignals(False)

    def _sync_config_page(self) -> None:
        """把解决方案推给配置页：优先 ``set_solution``，否则回退单工程 ``set_project``。"""
        if self._syncing_solution:
            return
        self._syncing_solution = True
        try:
            setter = getattr(self.config_page, "set_solution", None)
            if callable(setter):
                try:
                    setter(self.solution)
                    return
                except TypeError:  # 并行改动尚未落地：旧签名回退
                    pass
            self.config_page.set_project(self.project)
        finally:
            self._syncing_solution = False

    # ------------------------------------------------------------------ 画布访问
    @property
    def canvas(self) -> PageCanvas:
        current = self.page_tabs.currentWidget()
        if isinstance(current, QScrollArea) and isinstance(current.widget(), PageCanvas):
            return current.widget()
        return self._fallback_canvas

    def open_preview_dialog(self) -> PreviewDialog:
        current = self.page_tabs.currentWidget()
        page_id = current.property("page_id") if current is not None else None
        dialog = PreviewDialog(self.project, self, initial_page_id=page_id)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.show()
        self._last_preview_dialog = dialog
        return dialog

    # ------------------------------------------------------------------ 页面页签
    def _rebuild_page_tabs(self, select_page_id: str | None = None) -> None:
        self.page_tabs.blockSignals(True)
        while self.page_tabs.count() > 0:
            widget = self.page_tabs.widget(0)
            self.page_tabs.removeTab(0)
            if widget is not None:
                widget.deleteLater()
        target = 0
        for idx, page in enumerate(self.project.pages):
            canvas = PageCanvas(self.undo_stack, self.page_tabs, host=self)
            canvas.set_page(page)
            canvas.selection_list_changed.connect(
                lambda sels, pid=page.id: self._on_canvas_selection_changed(sels, pid)
            )
            canvas.page_modified.connect(self._mark_dirty)
            canvas.design_mode_changed.connect(self._on_undo_stack_state_changed)
            scroll = QScrollArea(self.page_tabs)
            scroll.setWidgetResizable(True)
            scroll.setWidget(canvas)
            scroll.setProperty("page_id", page.id)
            self.page_tabs.add_page(scroll, page.title)
            if select_page_id and page.id == select_page_id:
                target = idx
        if self.page_tabs.count() > 0:
            self.page_tabs.set_cur_tab(target)
        self.page_tabs.blockSignals(False)
        self._on_page_tab_changed(self.page_tabs.currentIndex())

    def _find_page(self, page_id: str) -> PageSpec | None:
        return next((p for p in self.project.pages if p.id == page_id), None)

    def _find_canvas(self, page_id: str) -> PageCanvas | None:
        for i in range(self.page_tabs.count()):
            widget = self.page_tabs.widget(i)
            if widget is not None and widget.property("page_id") == page_id and isinstance(widget, QScrollArea):
                canvas = widget.widget()
                if isinstance(canvas, PageCanvas):
                    return canvas
        return None

    def _cmd_insert_widget(self, page_id: str, spec: Any, index: int | None) -> None:
        page = self._find_page(page_id)
        if page is None:
            return
        canvas = self._find_canvas(page_id)
        if canvas is not None and not getattr(canvas, "design_mode", True):
            # 预览/发布模式只读：即使是撤销栈回放也不得插入控件。
            return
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
        if canvas is not None and not getattr(canvas, "design_mode", True):
            # 预览/发布模式只读：即使是撤销栈回放也不得删除控件。
            return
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
        for widget_id, snapshot in updates:
            spec = by_id.get(widget_id)
            if spec is None:
                continue
            for key, value in snapshot.items():
                setattr(spec, key, deepcopy(value))
            updated_ids.add(widget_id)
            if canvas is not None:
                canvas.refresh_widget(widget_id)
        self._mark_dirty()
        if (
            canvas is not None
            and self.inspector._page_id == page_id
            and updated_ids & set(t.id for t in self.inspector._targets)
        ):
            focused = QApplication.focusWidget()
            if focused is None or not any(
                focused is editor or editor.isAncestorOf(focused) for editor in self.inspector._editors.values()
            ):
                selections = [w for w in page.widgets if w.id in canvas.selected_ids]
                self.inspector.inspect_widgets(selections, page_id=page_id)

    def _select_page_tab(self, page_id: str) -> None:
        for i in range(self.page_tabs.count()):
            widget = self.page_tabs.widget(i)
            if widget is not None and widget.property("page_id") == page_id:
                self.page_tabs.set_cur_tab(i)
                return

    def _on_canvas_selection_changed(self, selections: list[Any], page_id: str) -> None:
        self.inspector.inspect_widgets(selections, page_id=page_id)
        self._sync_canvas_context_bar(selections)

    def _on_page_tab_changed(self, _index: int) -> None:
        if self.page_tabs.count() == 0:
            self.inspector.inspect_widgets([], page_id="")
            self._sync_canvas_context_bar([])
            return
        canvas = self.canvas
        selections = [w for w in (canvas._page.widgets if canvas._page else []) if w.id in canvas.selected_ids]
        self.inspector.inspect_widgets(selections, page_id=canvas.page_id)
        self._sync_canvas_context_bar(selections)
        # 页面自己的 design_mode 决定撤销/重做与编辑槽位是否可用。
        self._sync_undo_actions()

    def _tab_page(self, index: int) -> PageSpec | None:
        if not (0 <= index < self.page_tabs.count()):
            return None
        widget = self.page_tabs.widget(index)
        page_id = widget.property("page_id") if widget is not None else None
        return self._find_page(str(page_id)) if page_id else None

    def _on_page_tab_moved(self, _from_idx: int, _to_idx: int) -> None:
        before_pages = deepcopy(self.project.pages)
        ordered_ids = [
            str(self.page_tabs.widget(i).property("page_id"))
            for i in range(self.page_tabs.count())
            if self.page_tabs.widget(i) is not None and self.page_tabs.widget(i).property("page_id")
        ]
        by_id = {p.id: p for p in self.project.pages}
        after_pages = [by_id[page_id] for page_id in ordered_ids if page_id in by_id]
        if [p.id for p in before_pages] == [p.id for p in after_pages]:
            return

        def _apply(pages: list[PageSpec]) -> None:
            self.project.pages = deepcopy(pages)
            self._rebuild_page_tabs()
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(lambda: _apply(after_pages), lambda: _apply(before_pages), "调整页面顺序"))

    def _on_page_tab_rename(self, index: int) -> None:
        page = self._tab_page(index)
        if page is None:
            return
        old_title = page.title
        title, ok = QInputDialog.getText(self, "重命名页面", "页面名称:", text=old_title)
        if not ok or not title.strip() or title.strip() == old_title:
            return
        new_title = title.strip()
        page_id = page.id

        def _set_title(text: str) -> None:
            target = self._find_page(page_id)
            if target is None:
                return
            target.title = text
            for i in range(self.page_tabs.count()):
                widget = self.page_tabs.widget(i)
                if widget is not None and widget.property("page_id") == page_id:
                    self.page_tabs.set_tab_name(i, text)
                    break
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(lambda: _set_title(new_title), lambda: _set_title(old_title), "重命名页面"))

    def _confirm_delete_page(self, page: PageSpec) -> bool:
        bindings = find_page_bindings(page)
        if not bindings:
            return True
        answer = QMessageBox.question(
            self,
            "确认删除",
            "页面已被绑定，确定删除吗？\n" + "\n".join(bindings),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _delete_page_by_id(self, page_id: str) -> None:
        if len(self.project.pages) <= 1:
            QMessageBox.information(self, "提示", "至少存在一个页面。")
            return
        index = next((i for i, p in enumerate(self.project.pages) if p.id == page_id), -1)
        if index < 0 or not self._confirm_delete_page(self.project.pages[index]):
            return
        removed = deepcopy(self.project.pages[index])

        def _redo() -> None:
            self.project.pages = [p for p in self.project.pages if p.id != page_id]
            self._rebuild_page_tabs()
            self._mark_dirty()

        def _undo() -> None:
            self.project.pages.insert(min(index, len(self.project.pages)), deepcopy(removed))
            self._rebuild_page_tabs(select_page_id=page_id)
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(_redo, _undo, f"删除页面 {removed.title}"))

    def _on_page_tab_close(self, index: int) -> None:
        page = self._tab_page(index)
        if page is not None:
            self._delete_page_by_id(page.id)
        elif len(self.project.pages) <= 1:
            QMessageBox.information(self, "提示", "至少存在一个页面。")

    def add_page(self) -> None:
        title, ok = QInputDialog.getText(self, "新建页面", "页面名称:", text=f"页面 {len(self.project.pages) + 1}")
        if not ok or not title.strip():
            return
        page = PageSpec(id=new_id("page"), title=title.strip())

        def _redo() -> None:
            self.project.pages.append(deepcopy(page))
            self._rebuild_page_tabs(select_page_id=page.id)
            self.set_mode_page(1)
            self.center_tabs.setCurrentIndex(0)
            self._mark_dirty()

        def _undo() -> None:
            self.project.pages = [p for p in self.project.pages if p.id != page.id]
            self._rebuild_page_tabs()
            self._mark_dirty()

        self.undo_stack.push(PageMutationCmd(_redo, _undo, f"新建页面 {page.title}"))

    # ------------------------------------------------------------------ 控件编辑
    def _on_palette_add(self, kind: str, title: str, width: int, height: int) -> None:
        # 预览（design_mode=False）下控件箱只读，双击/激活不得插入控件。
        if not self._canvas_editable():
            return
        self.canvas.add_widget(kind, title, w=width, h=height)

    def _is_text_editing_focused(self) -> bool:
        from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit

        focused = QApplication.focusWidget()
        return isinstance(focused, (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox, QComboBox))

    def _designer_active(self) -> bool:
        return self.center_tabs.currentIndex() == 0

    def _copy_selected_widgets(self) -> None:
        if self._designer_active() and not self._is_text_editing_focused():
            data = self.canvas.copy_selected()
            if data:
                self._clipboard_widgets = data

    def _cut_selected_widgets(self) -> None:
        if self._designer_active() and self._canvas_editable() and not self._is_text_editing_focused():
            data = self.canvas.copy_selected()
            if data:
                self._clipboard_widgets = data
                self.canvas.delete_selected()

    def _paste_widgets(self) -> None:
        if (
            self._designer_active()
            and self._canvas_editable()
            and not self._is_text_editing_focused()
            and self._clipboard_widgets
        ):
            self.canvas.paste_widgets(self._clipboard_widgets)

    def _select_all_widgets(self) -> None:
        if self._designer_active() and not self._is_text_editing_focused():
            self.canvas.select_all()

    def _delete_selected_widget(self) -> None:
        if self._designer_active() and self._canvas_editable() and not self._is_text_editing_focused():
            self.canvas.delete_selected()

    # ------------------------------------------------------------------ 工程生命周期
    def _iter_canvases(self) -> list[PageCanvas]:
        """Every live page canvas (all page tabs + the hidden fallback canvas)."""
        canvases: list[PageCanvas] = []
        for index in range(self.page_tabs.count()):
            widget = self.page_tabs.widget(index)
            canvas = widget.widget() if isinstance(widget, QScrollArea) else None
            if isinstance(canvas, PageCanvas) and canvas not in canvases:
                canvases.append(canvas)
        fallback = getattr(self, "_fallback_canvas", None)
        if isinstance(fallback, PageCanvas) and fallback not in canvases:
            canvases.append(fallback)
        return canvases

    def _commit_pending_inline_edits(self) -> None:
        """Flush in-progress in-place text edits before save / run / close.

        ``Ctrl+S`` / Run / Close do not blur the canvas inline ``QLineEdit`` (the shortcuts
        are window-scoped), so without this the freshly typed title would be lost. The
        commit goes through the undo stack like a ``returnPressed`` commit.
        """
        for canvas in self._iter_canvases():
            canvas.commit_inline_edit()

    def _load_project_into_ui(self, *, select_page_id: str | None = None) -> None:
        # 加载期间屏蔽 undo 栈的 clean 信号，否则会误清刚切回的工程未保存标记。
        self._loading_project = True
        try:
            self.undo_stack.clear()
            self.inspector.set_project(self.project)
            self._sync_config_page()
            self.config_page.set_project_dir(self.project_dir)
            self._refresh_project_combo()
            self._rebuild_page_tabs(select_page_id)
            self.flow_editor.set_project(self.project)
            self.flow_editor.set_flow(self.project.flows[0] if self.project.flows else None)
            self.undo_stack.setClean()
        finally:
            self._loading_project = False
        # 切回已打开工程时只能恢复它自己的基线，绝不重新哈希磁盘。
        # （否则 A→B→A 会把 A 的基线偷偷重置成磁盘上的新版本，丢失外部修改检测。）
        self._loaded_revision = self._project_revisions.get(self.project.project_id, "")
        self._sync_undo_actions()
        self._refresh_title()
        self.run_validation()

    def run_validation(self) -> list[ValidationIssue]:
        self._issues = validate_project(self.project, self.registry)
        errors = sum(1 for issue in self._issues if issue.severity == "error")
        self.issue_label.setText(f"问题 {len(self._issues)}")
        self.status_label.setText(f"{self.project.name} · 错误 {errors} / 共 {len(self._issues)} 条静态检查结果")
        self.append_log(f"[VALIDATE] 发现 {len(self._issues)} 个问题")
        return self._issues

    def show_issues_dialog(self) -> QDialog:
        """Open a compact static-validation dialog; double-clicking jumps to the widget/node."""
        self.run_validation()
        dlg = QDialog(self)
        dlg.setObjectName("ValidationIssuesDialog")
        dlg.setWindowTitle(f"工程静态检查结果（共 {len(self._issues)} 条）")
        dlg.resize(680, 340)
        lay = QVBoxLayout(dlg)
        if not self._issues:
            ok_lbl = QLabel("当前工程静态检查全部通过（0 错误 / 0 警告）。", dlg)
            ok_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(ok_lbl, 1)
        else:
            tbl = QTableWidget(len(self._issues), 3, dlg)
            tbl.setHorizontalHeaderLabels(["级别", "位置", "说明（双击定位）"])
            tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            tbl.verticalHeader().setVisible(False)
            for row, iss in enumerate(self._issues):
                tbl.setItem(row, 0, QTableWidgetItem("错误" if iss.severity == "error" else "警告"))
                tbl.setItem(row, 1, QTableWidgetItem(f"{iss.location_kind}:{iss.location_id}"))
                tbl.setItem(row, 2, QTableWidgetItem(iss.message))
            tbl.cellDoubleClicked.connect(
                lambda r, c: (self._on_issue_double_clicked(r, c), dlg.accept())
            )
            lay.addWidget(tbl, 1)
        close_btn = QPushButton("关闭", dlg)
        close_btn.clicked.connect(dlg.accept)
        lay.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignRight)
        dlg.show()
        self._last_issues_dialog = dlg
        return dlg

    def _on_issue_double_clicked(self, row: int, _column: int) -> None:
        if not (0 <= row < len(self._issues)):
            return
        issue = self._issues[row]
        if issue.location_kind == "widget":
            self.set_mode_page(1)
            self.center_tabs.setCurrentIndex(0)
            self._select_page_tab(issue.parent_id)
            self.canvas.select_widget(issue.location_id)
            return
        if issue.location_kind == "node":
            for flow in (*self.project.flows, *self.project.subflows):
                if flow.id == issue.parent_id:
                    self.set_mode_page(1)
                    self.center_tabs.setCurrentIndex(1)
                    self.flow_editor.set_flow(flow)
                    self.flow_editor.select_node(issue.location_id)
                    return
        if issue.location_kind == "script":
            self.open_config_page("scripts")
            script = next((s for s in self.project.scripts if s.id == issue.location_id), None)
            if script is not None:
                self.config_page.scripts_page.set_script(script)

    def _confirm_discard_dirty(self) -> bool:
        self._commit_pending_inline_edits()
        if not self.dirty:
            return True
        answer = QMessageBox.question(
            self,
            "未保存的更改",
            "当前工程有未保存的更改，是否先保存？",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save:
            self.save_current_project()
            return not self.dirty
        return True

    def closeEvent(self, event) -> None:
        # 关闭前先把就地编辑中的文本入栈，否则未失焦的标题会被遗弃。
        self._commit_pending_inline_edits()
        if not self._confirm_discard_dirty():
            event.ignore()
            return
        super().closeEvent(event)

    def new_project(self) -> ProjectSpec:
        """新建空白工程并加入当前解决方案（不丢弃已打开的其余工程）。"""
        if not self._confirm_discard_dirty():
            return self.project
        project = self.solution.create_blank_project(self._next_project_name())
        self.solution.set_project_dir(project.project_id, None)
        self._load_project_into_ui()
        self.set_mode_page(1)
        self.center_tabs.setCurrentIndex(0)
        self.append_log(f"[SOLUTION] 已新建工程: {project.name}")
        return project

    def _next_project_name(self) -> str:
        existing = {p.name for p in self.solution.projects}
        index = len(self.solution.projects) + 1
        while f"工程{index}" in existing:
            index += 1
        return f"工程{index}"

    def open_project_dialog(self) -> None:
        if not self._confirm_discard_dirty():
            return
        folder = QFileDialog.getExistingDirectory(self, "打开工程目录")
        if not folder:
            return
        try:
            self.open_project(Path(folder))
        except Exception as exc:
            self.append_log(f"[ERROR] 打开工程失败: {exc}")
            QMessageBox.warning(self, "打开工程失败", f"无法打开工程目录:\n{folder}\n\n原因: {exc}")

    def open_project(self, project_dir: Path | str) -> ProjectSpec:
        """打开工程目录：已打开则切到它，否则加载并加入解决方案。"""
        root = Path(project_dir).resolve()
        already = self.solution.project_by_dir(root)
        if already is not None:
            self.solution.set_active(already.project_id)
            if not self._syncing_solution:
                self._load_project_into_ui()
            self.append_log(f"[PROJECT] 已切换到已打开工程: {root}")
            return already
        # 清单与基线 revision 来自同一把锁的同一快照，避免“读清单后、算哈希前”被改。
        project, revision = load_project_snapshot(root)
        self.solution.add_project(project, root)
        self._project_revisions[project.project_id] = revision
        self._load_project_into_ui()
        self.append_log(f"[PROJECT] 已打开工程: {root}")
        return project

    def _confirm_overwrite_on_conflict(self, disk_revision: str) -> bool:
        """Ask before overwriting a ``project.json`` that changed on disk behind our back.

        Defaults to an interactive ``QMessageBox``; tests (and other headless hosts)
        override this hook to answer without a dialog. Returning ``False`` aborts the save
        so an external edit (e.g. via the MCP ``edit_ws_project`` tool) is never silently
        clobbered.
        """
        answer = QMessageBox.question(
            self,
            "工程已被外部修改",
            "磁盘上的工程清单/脚本已被外部修改（例如 MCP 工具或其他进程写入），"
            "或目标目录已存在同名工程。\n"
            f"目录：{self.project_dir}\n"
            f"磁盘 revision：{(disk_revision or '-')[:12]}\n\n"
            "继续保存将覆盖磁盘上的这些更改。是否仍然保存？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _save_project_locked(self, target_dir: Path) -> tuple[str, Exception | None]:
        """Write the project while ``project_write_lock(target_dir)`` is already held.

        Returns ``(written_revision, error)`` and never opens a modal dialog: the caller
        handles UI after the lock has been released (a modal dialog would otherwise stall
        every MCP/CLI writer while a human thinks).
        """
        try:
            save_project(self.project, target_dir)
            return project_revision(target_dir), None
        except Exception as exc:  # noqa: BLE001 - 由调用方统一提示
            return "", exc

    def _apply_saved_state(self, target_dir: Path, revision: str) -> None:
        """Refresh both revision baselines after a successful write."""
        self._loaded_revision = revision
        self._project_revisions[self.project.project_id] = revision
        self.undo_stack.setClean()
        self.dirty = False
        self._sync_undo_actions()
        self._refresh_title()
        self.append_log(f"[PROJECT] 已保存: {target_dir}")

    def save_current_project(
        self,
        *,
        require_new_target: bool = False,
        confirmed_revision: str = "",
    ) -> bool:
        """Save the active project; ``True`` only when the file was actually written.

        ``[check revision -> write]`` happens inside ``project_write_lock`` so a concurrent
        MCP/CLI writer cannot slip between the check and the write (TOCTOU). The conflict
        dialog is shown *outside* the lock; after user confirmation the lock is re-acquired
        and the revision is re-checked so a newer ``v2`` commit during the dialog is never
        silently overwritten.
        """
        # 输入框未失焦时 Ctrl+S 也要先提交就地编辑，否则新标题写不进去。
        self._commit_pending_inline_edits()
        if self.project_dir is None:
            return self.save_project_as_dialog()

        target_dir = Path(self.project_dir).resolve()
        expected_revision = self._loaded_revision or ""
        confirmed = confirmed_revision
        revision = ""
        error: Exception | None = None

        while True:
            conflict_revision = ""
            with project_write_lock(target_dir):
                disk_revision = project_revision(target_dir)
                needs_confirm = False
                if disk_revision and disk_revision != confirmed:
                    if require_new_target and not expected_revision:
                        needs_confirm = True
                    elif expected_revision and disk_revision != expected_revision:
                        needs_confirm = True
                if needs_confirm:
                    conflict_revision = disk_revision
                else:
                    revision, error = self._save_project_locked(target_dir)

            if not conflict_revision:
                break
            # 锁已释放（不要在持有文件锁时弹模态框）。
            if not self._confirm_overwrite_on_conflict(conflict_revision):
                self.append_log(f"[PROJECT] 磁盘上的工程已被外部修改，已取消保存: {target_dir}")
                return False
            confirmed = conflict_revision

        if error is not None:
            self.append_log(f"[ERROR] 保存工程失败: {error}")
            QMessageBox.warning(self, "保存工程失败", f"无法保存工程:\n{target_dir}\n\n原因: {error}")
            return False
        if not revision:
            return False
        self._apply_saved_state(target_dir, revision)
        return True

    def save_project_as_dialog(self) -> bool:
        """Save the active project into another directory (``True`` on success).

        目录与基线**只在写入成功后**才切换；拒绝覆盖已有工程或写入失败时，
        ``project_dir`` 仍然指向原来的目录。
        """
        self._commit_pending_inline_edits()
        folder = QFileDialog.getExistingDirectory(self, "选择工程保存目录")
        if not folder:
            return False
        target_dir = Path(folder).resolve()
        old_dir = self.project_dir
        old_revision = self._loaded_revision
        old_project_revision = self._project_revisions.get(self.project.project_id)
        same_dir = old_dir is not None and Path(old_dir).resolve() == target_dir

        succeeded = False
        try:
            if not same_dir:
                self.project_dir = target_dir
                # 目标目录作为新目标：若锁内发现已存在 project.json，必须弹窗确认覆盖。
                self._loaded_revision = ""
                self.config_page.set_project_dir(target_dir)
            succeeded = self.save_current_project(require_new_target=not same_dir)
            return succeeded
        finally:
            if not succeeded:
                # 失败/取消/锁超时异常 → 强制回滚目录绑定与基线，避免“另存为”把工程指向被拒绝的目录。
                self.project_dir = old_dir
                self._loaded_revision = old_revision
                if old_project_revision is None:
                    self._project_revisions.pop(self.project.project_id, None)
                else:
                    self._project_revisions[self.project.project_id] = old_project_revision
                self.config_page.set_project_dir(old_dir)

    def quick_save(self) -> bool:
        return self.save_current_project()

    def _on_undo_clean_changed(self, clean: bool) -> None:
        if self._loading_project:
            return
        self.dirty = not clean
        self._refresh_title()

    def _mark_dirty(self) -> None:
        self.dirty = True
        self._refresh_title()

    def _refresh_title(self) -> None:
        star = "*" if self.dirty else ""
        self.setWindowTitle(f"{self.project.name}{star}")

    def append_log(self, message: str) -> None:
        self._log_lines.append(message)
        del self._log_lines[:-400]
        bar = self.statusBar()
        if bar is not None:
            bar.showMessage(message, 5000)

    # ------------------------------------------------------------------ 运行
    def open_runner_window(self) -> Any:
        """直接打开 Runner 窗口：零发布/预检阻塞。"""
        # 运行前同样先提交就地编辑，保证 Runner 拿到的是界面上看到的文本。
        self._commit_pending_inline_edits()
        try:
            from ir_test_runner.ws_runner_window import WsRunnerWindow
        except Exception as exc:
            message = f"未找到 Runner 窗口模块 ir_test_runner.ws_runner_window：{exc}"
            self.append_log(f"[RUN] {message}")
            QMessageBox.warning(self, "运行器不可用", message)
            return None

        station_path = self.config_page.station_path
        if station_path is None:
            # 未打开过“通信配置”时也自动发现本机 station.local.json（无硬编码路径）。
            station_path = discover_station_config(self.project_dir, Path.cwd())
        try:
            window = WsRunnerWindow(
                self.project, station_path=station_path, project_dir=self.project_dir, parent=None
            )
        except RuntimeError as exc:
            QMessageBox.warning(self, "无法启动运行器", str(exc))
            return None
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        window.show()
        self._runner_window = window
        self.append_log(f"[RUN] 已打开 Runner 窗口（工位配置={station_path or '未提供'}）")
        return window

    def _show_about(self) -> None:
        QMessageBox.information(
            self,
            "关于",
            "IR Test Designer — WS-1000 Creator 1:1 界面复刻\n"
            "solution/设计器壳层: NaviBar + 配置页 + 三栏画布页\n"
            "运行器: ir_test_runner（无 Qt 引擎 + WsRunner 窗口）",
        )
