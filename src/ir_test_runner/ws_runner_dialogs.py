"""WS-1000 1:1 运行器对话框：调试指令（``CmdDebugDlg``）与关于（``AboutDlg``）。

两个对话框都按 ``tmp/ws1000-ui-blueprint.md`` §5.4 的 ``wsrunner_zh.qm`` 原文复刻：

* ``CmdDebugDlg``：``指令`` / ``指令名称`` / ``时间`` / ``（发送）`` / ``（接收）`` /
  ``发送`` / ``清除`` / ``导出`` / ``长度不合法。``；
* ``AboutDlg``：``上位机软件版本：`` / ``运行器版本：`` / ``软件开源声明``。

对话框只通过 ``session`` 的鸭子类型接口与硬件交互：没有真实传输通道（仿真模式，或
session 未提供 ``send_raw_command`` 一类的原始通道方法）时，发送指令仍会在日志中留下
一条明确的 ``[接收]`` 仿真/诊断回执，绝不因为没有硬件而抛异常。

此外还包含 ``SelectProjDlg`` / ``LoginDlg``，以及从 ``shared.dll`` ``ProcessDebugDlg``
反编译结果重新实现的流程调试面板 :class:`ProcessDebugDlg`（``流程调试``，上下文菜单
``添加断点`` / ``删除断点``，``单步调试模式`` / ``下一步`` / ``继续运行``，节点状态
``执行中`` / ``成功`` / ``失败`` / ``不执行``，变量表 ``变量`` / ``类型`` / ``值``）。
调试面板本身不执行流程：它只是 :class:`ir_test_runner.debug_controller.DebugController`
的 Qt 视图，后者的回调在 worker 线程触发，因此全部经 Qt Signal 排队回到 GUI 主线程。
"""
from __future__ import annotations

import csv
from pathlib import Path
import re
import time
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import FlowNodeSpec, ProjectSpec
from ir_test_runner.debug_controller import (
    EVENT_PAUSED,
    EVENT_STATE,
    EVENT_VARS,
    STATE_FAILED,
    STATE_PENDING,
    DebugController,
    normalize_state,
)

__all__ = [
    "AboutDlg",
    "CmdDebugDlg",
    "DEBUG_BREAKPOINT_PREFIX",
    "DEBUG_MENU_ADD_BREAKPOINT",
    "DEBUG_MENU_REMOVE_BREAKPOINT",
    "DEBUG_STEP_HEADERS",
    "DEBUG_VAR_HEADERS",
    "DIRECTION_RECV",
    "DIRECTION_SEND",
    "LOG_HEADERS",
    "LoginDlg",
    "PROTOCOL_ITEMS",
    "ProcessDebugDlg",
    "SelectProjDlg",
    "discover_example_projects",
    "format_debug_value",
]

#: ``SelectProjDlg`` 缺省工程的发现根目录（仓库内 ``examples/`` 示例工程）。
EXAMPLE_PROJECTS_DIR: Path = Path(__file__).resolve().parents[2] / "examples"


def discover_example_projects(root: Path | str | None = None) -> list[Path]:
    """Return every ``examples/*/`` folder that holds a ``project.json`` (sorted).

    Only repository-relative discovery is used, so no machine specific path is
    ever baked into the source.  A missing directory simply yields an empty list.
    """
    base = Path(root) if root is not None else EXAMPLE_PROJECTS_DIR
    try:
        if not base.is_dir():
            return []
        return sorted(
            (child for child in base.iterdir() if (child / "project.json").is_file()),
            key=lambda path: path.name.lower(),
        )
    except OSError:  # pragma: no cover - defensive only
        return []


#: 目标/协议下拉项（WS-1000 Runner 的 串口 / TCP / VISA 通道）。
PROTOCOL_ITEMS: tuple[str, ...] = ("串口", "TCP", "VISA")

#: 日志表 4 列（``Time`` / ``(send)/(recv)`` / ``Command Name`` / 内容）。
LOG_HEADERS: tuple[str, ...] = ("时间", "方向", "指令名称/目标", "内容")

DIRECTION_SEND = "[发送]"
DIRECTION_RECV = "[接收]"

#: 没有真实原始通道时使用的诊断文案（中文，且明确说明未下发硬件）。
SIMULATED_RECV_PREFIX = "仿真/诊断：未连接真实传输通道，指令未下发硬件"

#: session 上可能存在的原始通道方法名（鸭子类型，按优先级探测）。
_RAW_SEND_ATTRS: tuple[str, ...] = (
    "send_raw_command",
    "send_debug_command",
    "debug_send",
    "transact",
    "query",
)

#: ``ProcessDebugDlg`` 步骤树两列（``wsrunner_zh.qm``：步骤 / 状态）。
DEBUG_STEP_HEADERS: tuple[str, str] = ("步骤", "状态")

#: ``ProcessDebugDlg`` 变量表三列（``wsrunner_zh.qm``：变量 / 类型 / 值）。
DEBUG_VAR_HEADERS: tuple[str, str, str] = ("变量", "类型", "值")

#: 断点节点在步骤树的视觉前缀（“● ”）。
DEBUG_BREAKPOINT_PREFIX = "● "

#: 步骤树右键菜单文案。
DEBUG_MENU_ADD_BREAKPOINT = "添加断点"
DEBUG_MENU_REMOVE_BREAKPOINT = "删除断点"

#: 变量表中字符串/集合类值的最大展示长度。
_DEBUG_VALUE_LIMIT = 120

#: 失败状态在变量表/步骤树中的提示色（红）。
_DEBUG_FAILED_COLOR = "#c62828"


class CmdDebugDlg(QDialog):
    """1:1 WS-1000 调试指令弹窗：发送指令并记录 ``[发送]`` / ``[接收]`` 日志。

    ``session`` 可以是 :class:`ir_test_runner.direct_hardware.DirectHardwareSession`，
    也可以是任何提供 ``send_raw_command(command)`` 的对象，或 ``None``（纯诊断）。
    """

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CmdDebugDlgClass")
        self.setWindowTitle("调试指令")
        self.resize(760, 460)
        self.session = session
        #: 已记录日志行 ``(时间, 方向, 指令名称/目标, 内容)``，与表格逐行镜像。
        self.log_rows: list[tuple[str, str, str, str]] = []
        self._build_ui()

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        target_row = QHBoxLayout()
        target_row.setSpacing(6)
        target_caption = QLabel("目标", self)
        target_caption.setObjectName("cmdTargetLabel")
        self.target_combo = QComboBox(self)
        self.target_combo.setObjectName("cmdTargetCombo")
        self.target_combo.addItems(list(PROTOCOL_ITEMS))
        self.target_combo.setMinimumWidth(110)
        self.name_edit = QLineEdit(self)
        self.name_edit.setObjectName("cmdNameEdit")
        self.name_edit.setPlaceholderText("指令名称（可选）")
        target_row.addWidget(target_caption)
        target_row.addWidget(self.target_combo)
        target_row.addWidget(self.name_edit, 1)
        root.addLayout(target_row)

        command_row = QHBoxLayout()
        command_row.setSpacing(6)
        self.command_edit = QLineEdit(self)
        self.command_edit.setObjectName("cmdCommandEdit")
        self.command_edit.setPlaceholderText("指令")
        self.command_edit.returnPressed.connect(self.send_command)
        self.hex_check = QCheckBox("HEX", self)
        self.hex_check.setObjectName("cmdHexCheck")
        self.hex_check.setToolTip("按十六进制发送（空格分隔的字节）")
        command_row.addWidget(QLabel("指令", self))
        command_row.addWidget(self.command_edit, 1)
        command_row.addWidget(self.hex_check)
        root.addLayout(command_row)

        button_row = QHBoxLayout()
        button_row.setSpacing(6)
        self.send_btn = QPushButton("发送", self)
        self.send_btn.setObjectName("cmdSendBtn")
        self.send_btn.clicked.connect(self.send_command)
        self.clear_btn = QPushButton("清除", self)
        self.clear_btn.setObjectName("cmdClearBtn")
        self.clear_btn.clicked.connect(self.clear_log)
        self.export_btn = QPushButton("导出", self)
        self.export_btn.setObjectName("cmdExportBtn")
        self.export_btn.clicked.connect(self._on_export_clicked)
        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("cmdHintLabel")
        button_row.addWidget(self.send_btn)
        button_row.addWidget(self.clear_btn)
        button_row.addWidget(self.export_btn)
        button_row.addWidget(self.hint_label, 1)
        root.addLayout(button_row)

        self.log_table = QTableWidget(0, len(LOG_HEADERS), self)
        self.log_table.setObjectName("cmdLogTable")
        self.log_table.setHorizontalHeaderLabels(list(LOG_HEADERS))
        self.log_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.log_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.log_table.setAlternatingRowColors(True)
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.log_table, 1)

        self._sync_state()

    def _sync_state(self) -> None:
        """Reflect the session transport state in the hint line (never raises)."""
        session = self.session
        if session is None:
            self._set_hint("未绑定运行会话：发送仅记录诊断日志。")
            return
        if bool(getattr(session, "is_simulation", True)):
            self._set_hint("仿真模式：指令不会下发硬件，接收回执为诊断信息。")
            return
        if self._raw_sender() is None:
            self._set_hint("无原始传输通道：接收回执为诊断信息。")
            return
        self._set_hint("已连接真实传输通道。")

    def _set_hint(self, text: str) -> None:
        self.hint_label.setText(text)
        self.hint_label.setToolTip(text)

    # -- transport ---------------------------------------------------------
    def _raw_sender(self):
        """Return a callable raw-transport sender from ``session``, or ``None``."""
        session = self.session
        if session is None:
            return None
        for attr in _RAW_SEND_ATTRS:
            sender = getattr(session, attr, None)
            if callable(sender):
                return sender
        return None

    def _payload(self, text: str) -> str:
        """Normalise the command text; raise ``ValueError('长度不合法。')`` for bad HEX."""
        if not self.hex_check.isChecked():
            return text
        cleaned = re.sub(r"0[xX]|[\s,;:]", "", text)
        if not cleaned or len(cleaned) % 2 or not re.fullmatch(r"[0-9A-Fa-f]+", cleaned):
            raise ValueError("长度不合法。")
        return " ".join(cleaned[index : index + 2].upper() for index in range(0, len(cleaned), 2))

    def _transmit(self, payload: str, target: str) -> str:
        """Send ``payload`` and return the reply text (simulated diagnostic when absent)."""
        session = self.session
        sender = self._raw_sender()
        if session is None or bool(getattr(session, "is_simulation", True)) or sender is None:
            byte_len = len(payload.replace(" ", "").encode("utf-8"))
            return f"{SIMULATED_RECV_PREFIX}（{target}，{byte_len} 字节）。"
        try:
            result = sender(payload)
        except TypeError:
            try:
                result = sender(payload=payload)
            except Exception as exc:  # pragma: no cover - defensive only
                return f"错误：{exc}"
        except Exception as exc:  # a dead link must never crash the dialog
            return f"错误：{exc}"
        if result is None:
            return "（无返回数据）"
        return str(result)

    # -- logging -----------------------------------------------------------
    @staticmethod
    def _stamp() -> str:
        return time.strftime("%H:%M:%S")

    def _append_row(self, direction: str, label: str, content: str, *, stamp: str | None = None) -> None:
        row = (stamp or self._stamp(), direction, label, content)
        self.log_rows.append(row)
        index = self.log_table.rowCount()
        self.log_table.insertRow(index)
        for column, text in enumerate(row):
            item = QTableWidgetItem(str(text))
            if column == 0:
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.log_table.setItem(index, column, item)
        self.log_table.scrollToBottom()

    def _label_for(self, name: str, target: str) -> str:
        return f"{name} · {target}" if name else target

    def send_command(self) -> bool:
        """Send the command in the input box and record both log directions."""
        text = self.command_edit.text()
        if not text.strip():
            self._set_hint("请输入发送指令。")
            return False
        target = self.target_combo.currentText()
        try:
            payload = self._payload(text)
        except ValueError as exc:
            self._set_hint(str(exc))
            return False
        name = self.name_edit.text().strip() or payload[:32]
        label = self._label_for(name, target)
        self._append_row(DIRECTION_SEND, label, payload)
        reply = self._transmit(payload, target)
        self._append_row(DIRECTION_RECV, label, reply)
        self._set_hint("已记录发送/接收日志。")
        return True

    def clear_log(self) -> None:
        """Clear the log table (WS-1000 ``清除``)."""
        self.log_rows.clear()
        self.log_table.setRowCount(0)
        self._set_hint("日志已清除。")

    # -- export ------------------------------------------------------------
    def log_records(self) -> list[tuple[str, str, str, str]]:
        """Return the recorded log rows (used by export and tests)."""
        return list(self.log_rows)

    def export_log(self, path: Path | str) -> Path:
        """Write the log table to ``path`` (CSV when ``.csv``, otherwise TXT)."""
        target = Path(path)
        if target.parent and not target.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
        rows = self.log_records()
        if target.suffix.lower() == ".csv":
            with target.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(list(LOG_HEADERS))
                writer.writerows(rows)
        else:
            lines = ["\t".join(LOG_HEADERS)]
            lines.extend("\t".join(cell for cell in row) for row in rows)
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._set_hint(f"导出成功。{target.name}")
        return target

    def _on_export_clicked(self) -> None:  # pragma: no cover - modal file dialog
        path, _selected = QFileDialog.getSaveFileName(
            self,
            "导出调试日志",
            str(Path.cwd() / "cmd_debug_log.csv"),
            "CSV (*.csv);;文本 (*.txt)",
        )
        if not path:
            return
        try:
            self.export_log(path)
        except Exception as exc:
            self._set_hint(f"保存文件失败。{exc}")


def _truncate_debug_value(text: str) -> str:
    """Shorten a long textual value for the variable table (the tooltip keeps the rest)."""
    if len(text) <= _DEBUG_VALUE_LIMIT:
        return text
    return text[: _DEBUG_VALUE_LIMIT - 1] + "…"


def format_debug_value(value: Any) -> tuple[str, str]:
    """Return ``(类型, 值)`` for one runtime variable of the debug variable table.

    ``int`` / ``float`` / ``string`` / ``bool`` keep the ``wsrunner_zh.qm`` names, NumPy
    arrays are summarised as ``shape=(…) dtype=…`` so a 64×80 frame never gets stringified
    into the table, and NumPy scalars are unwrapped to their Python twin.  NumPy itself is
    never imported: arrays/scalars are recognised by duck typing.
    """
    if value is None:
        return "none", "None"
    if isinstance(value, bool):
        return "bool", "True" if value else "False"
    shape = getattr(value, "shape", None)
    dtype = getattr(value, "dtype", None)
    if shape is not None and dtype is not None and type(value).__name__ == "ndarray":
        dims = tuple(int(size) for size in shape)
        return "ndarray", f"shape={dims} dtype={dtype}"
    item = getattr(value, "item", None)
    if type(value).__module__.split(".", 1)[0] == "numpy" and callable(item):
        try:  # NumPy scalar (np.int64 / np.float32 / np.bool_ …) -> Python scalar
            return format_debug_value(item())
        except Exception:  # pragma: no cover - defensive only
            pass
    if isinstance(value, int):
        return "int", str(value)
    if isinstance(value, float):
        return "float", f"{value:.6g}"
    if isinstance(value, str):
        return "string", _truncate_debug_value(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return type(value).__name__, _truncate_debug_value(repr(value))
    if isinstance(value, dict):
        return "dict", _truncate_debug_value(repr(value))
    return (type(value).__name__ or "object"), _truncate_debug_value(str(value))


class ProcessDebugDlg(QDialog):
    """1:1 WS-1000 ``ProcessDebugDlg``（``流程调试``）：交互式断点 / 单步调试面板。

    对话框自己不执行流程：:class:`ir_test_runner.debug_controller.DebugController` 由
    运行器 worker 线程驱动，本类只是它的 Qt 视图：

    * 左侧：``project.flows`` 每个流程一个 Tab，内部 ``QTreeWidget`` 展示嵌套
      :class:`~ir_test_designer.core.project.FlowNodeSpec` 层级，列为 ``步骤`` / ``状态``，
      默认状态 ``待执行``；右键菜单 ``添加断点`` / ``删除断点``，断点节点带 ``● `` 前缀；
    * 顶部：``单步调试模式`` / ``下一步`` / ``继续运行`` 直接调用 controller，
      ``status_label`` 显示当前暂停/运行状态；
    * 右侧：``变量`` / ``类型`` / ``值`` 只读表，实时展示 worker 上报的变量快照。

    controller 的回调运行在 worker 线程，因此一律通过 Qt Signal 排队回 GUI 主线程，
    绝不在工作线程上直接操作任何 QWidget。
    """

    #: worker 线程 -> GUI 主线程：``flow_id, node_id, node_name, state``。
    _node_state_sig = Signal(str, str, str, str)
    #: worker 线程 -> GUI 主线程：变量快照 ``dict``。
    _vars_sig = Signal(object)
    #: worker 线程 -> GUI 主线程：``paused, reason``。
    _paused_sig = Signal(bool, str)

    def __init__(
        self,
        project: ProjectSpec,
        controller: DebugController,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ProcessDebugDlg")
        self.setWindowTitle("流程调试")
        self.setMinimumSize(760, 480)
        self.resize(760, 480)
        self.project = project
        self.controller = controller
        #: ``flow_id -> QTreeWidget``（每个流程一棵步骤树）。
        self.flow_trees: dict[str, QTreeWidget] = {}
        #: ``node_id -> [QTreeWidgetItem, …]``（同一个节点可能出现在多棵树上）。
        self._tree_items: dict[str, list[QTreeWidgetItem]] = {}
        #: 最近一次刷新的变量表行 ``(变量, 类型, 值)``。
        self.var_rows: list[tuple[str, str, str]] = []
        self._listener_attached = False
        self._build_ui()
        self._wire_signals()
        self.attach_controller()
        self.refresh_breakpoints()
        self.update_vars({})

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.single_step_check = QCheckBox("单步调试模式", self)
        self.single_step_check.setObjectName("debugSingleStepCheck")
        self.single_step_check.setToolTip("勾选后每个节点执行前都会暂停")
        self.next_step_btn = QPushButton("下一步", self)
        self.next_step_btn.setObjectName("debugNextStepBtn")
        self.next_step_btn.setToolTip("释放当前暂停，执行完一个节点后再次暂停")
        self.continue_btn = QPushButton("继续运行", self)
        self.continue_btn.setObjectName("debugContinueBtn")
        self.continue_btn.setToolTip("关闭单步模式并继续运行到下一个断点")
        self.status_label = QLabel(STATE_PENDING, self)
        self.status_label.setObjectName("debugStatusLabel")
        top_row.addWidget(self.single_step_check)
        top_row.addWidget(self.next_step_btn)
        top_row.addWidget(self.continue_btn)
        top_row.addWidget(self.status_label, 1)
        root.addLayout(top_row)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setObjectName("debugSplitter")

        self.flow_tabs = QTabWidget(self)
        self.flow_tabs.setObjectName("debugFlowTabs")
        self._build_flow_trees()
        self.splitter.addWidget(self.flow_tabs)

        self.var_table = QTableWidget(0, len(DEBUG_VAR_HEADERS), self)
        self.var_table.setObjectName("debugVarTable")
        self.var_table.setHorizontalHeaderLabels(list(DEBUG_VAR_HEADERS))
        self.var_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.var_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.var_table.setAlternatingRowColors(True)
        self.var_table.verticalHeader().setVisible(False)
        self.var_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.splitter.addWidget(self.var_table)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        root.addWidget(self.splitter, 1)

    def _build_flow_trees(self) -> None:
        """Create one step tree tab per ``project.flows`` entry (nested node hierarchy)."""
        for flow in getattr(self.project, "flows", []) or []:
            tree = QTreeWidget(self.flow_tabs)
            tree.setObjectName(f"debugFlowTree_{flow.id}")
            tree.setColumnCount(len(DEBUG_STEP_HEADERS))
            tree.setHeaderLabels(list(DEBUG_STEP_HEADERS))
            tree.setAlternatingRowColors(True)
            tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tree.customContextMenuRequested.connect(
                lambda pos, target=tree: self._on_tree_context_menu(target, pos)
            )
            self._populate_tree(tree, getattr(flow, "nodes", []) or [], None)
            tree.expandAll()
            self.flow_tabs.addTab(tree, str(getattr(flow, "name", "") or flow.id))
            self.flow_trees[str(flow.id)] = tree

    def _populate_tree(
        self,
        tree: QTreeWidget,
        nodes: list[FlowNodeSpec],
        parent_item: QTreeWidgetItem | None,
    ) -> None:
        for node in nodes:
            item = QTreeWidgetItem([str(getattr(node, "name", "") or node.module_id), STATE_PENDING])
            if parent_item is None:
                tree.addTopLevelItem(item)
            else:
                parent_item.addChild(item)
            item.setData(0, Qt.ItemDataRole.UserRole, str(node.id))
            item.setToolTip(0, f"{node.id} · {node.module_id}")
            self._tree_items.setdefault(str(node.id), []).append(item)
            self._populate_tree(tree, list(getattr(node, "children", []) or []), item)

    def _wire_signals(self) -> None:
        """Connect UI actions to the controller and bridge signals onto the GUI thread."""
        self.single_step_check.toggled.connect(self._on_single_step_toggled)
        self.next_step_btn.clicked.connect(self._on_next_step_clicked)
        self.continue_btn.clicked.connect(self._on_continue_clicked)
        self._node_state_sig.connect(self._apply_node_state)
        self._vars_sig.connect(self._apply_vars)
        self._paused_sig.connect(self._apply_paused)

    # -- controller bridge -------------------------------------------------
    def attach_controller(self) -> None:
        """Subscribe to ``controller`` events (idempotent)."""
        if self._listener_attached:
            return
        self.controller.add_listener(self._on_debug_event)
        self._listener_attached = True

    def detach_controller(self) -> None:
        """Unsubscribe from ``controller`` events (idempotent, safe after close)."""
        if not self._listener_attached:
            return
        self.controller.remove_listener(self._on_debug_event)
        self._listener_attached = False

    def _on_debug_event(self, kind: str, payload: dict[str, Any]) -> None:
        """Worker-thread entry point: only emit signals (Qt queues them to the GUI thread)."""
        if kind == EVENT_STATE:
            self._node_state_sig.emit(
                str(payload.get("flow_id") or ""),
                str(payload.get("node_id") or ""),
                str(payload.get("node_name") or ""),
                str(payload.get("state") or ""),
            )
        elif kind == EVENT_VARS:
            self._vars_sig.emit(dict(payload.get("vars") or {}))
        elif kind == EVENT_PAUSED:
            self._paused_sig.emit(bool(payload.get("paused")), str(payload.get("reason") or ""))

    # -- GUI-thread slots --------------------------------------------------
    def _apply_node_state(self, flow_id: str, node_id: str, node_name: str, state: str) -> None:
        """Reflect one node state from the worker onto the step tree."""
        self.set_node_state(node_id, state)
        label = node_name or node_id
        self._set_status(f"{label}：{normalize_state(state)}")

    def _apply_vars(self, vars_snapshot: object) -> None:
        """Refill the ``变量 | 类型 | 值`` table from a worker variable snapshot."""
        self.update_vars(vars_snapshot if isinstance(vars_snapshot, dict) else {})

    def _apply_paused(self, paused: bool, reason: str) -> None:
        """Show the pause/resume state in the status line."""
        self._set_status(reason if paused else "运行中")

    # -- operator actions --------------------------------------------------
    def _on_single_step_toggled(self, checked: bool) -> None:
        self.controller.set_single_step(bool(checked))
        self._set_status("单步调试模式" if checked else "连续运行")

    def _on_next_step_clicked(self) -> None:
        self.controller.step_next()

    def _on_continue_clicked(self) -> None:
        self.controller.continue_run()
        if self.single_step_check.isChecked():
            # ``continue_run`` disables single-step inside the controller: mirror it here.
            self.single_step_check.blockSignals(True)
            self.single_step_check.setChecked(False)
            self.single_step_check.blockSignals(False)

    # -- breakpoints -------------------------------------------------------
    def node_ids(self) -> list[str]:
        """Return every node id shown in the step trees (stable order)."""
        return list(self._tree_items)

    def flow_tree_for(self, flow_id: str) -> QTreeWidget | None:
        """Return the step tree of ``flow_id`` (``None`` when the flow is not shown)."""
        return self.flow_trees.get(str(flow_id or ""))

    def item_for(self, node_id: str) -> QTreeWidgetItem | None:
        """Return the first tree item of ``node_id`` (``None`` when unknown)."""
        items = self._tree_items.get(str(node_id or "").strip()) or []
        return items[0] if items else None

    def node_state(self, node_id: str) -> str:
        """Return the current ``状态`` column text of ``node_id`` (empty when unknown)."""
        item = self.item_for(node_id)
        return item.text(1) if item is not None else ""

    def set_node_state(self, node_id: str, state: str) -> bool:
        """Set the ``状态`` column of ``node_id`` on every tree item; ``False`` if absent."""
        key = str(node_id or "").strip()
        items = self._tree_items.get(key) or []
        if not items:
            return False
        text = normalize_state(state)
        for item in items:
            item.setText(1, text)
            if text == STATE_FAILED:
                item.setForeground(1, QBrush(QColor(_DEBUG_FAILED_COLOR)))
            else:
                item.setData(1, Qt.ItemDataRole.ForegroundRole, None)
        return True

    def is_breakpoint_marked(self, node_id: str) -> bool:
        """Return whether the tree visually marks ``node_id`` as a breakpoint."""
        item = self.item_for(node_id)
        return bool(item is not None and item.text(0).startswith(DEBUG_BREAKPOINT_PREFIX))

    def _apply_breakpoint_marker(self, item: QTreeWidgetItem, enabled: bool) -> None:
        base = item.text(0)
        if base.startswith(DEBUG_BREAKPOINT_PREFIX):
            base = base[len(DEBUG_BREAKPOINT_PREFIX) :]
        item.setText(0, f"{DEBUG_BREAKPOINT_PREFIX}{base}" if enabled else base)
        if enabled:
            item.setForeground(0, QBrush(QColor(_DEBUG_FAILED_COLOR)))
        else:
            item.setData(0, Qt.ItemDataRole.ForegroundRole, None)

    def refresh_breakpoints(self) -> None:
        """Re-sync every tree marker with ``controller.list_breakpoints()``."""
        breakpoints = self.controller.list_breakpoints() if self.controller is not None else set()
        for node_id, items in self._tree_items.items():
            for item in items:
                self._apply_breakpoint_marker(item, node_id in breakpoints)

    def toggle_breakpoint(self, node_id: str) -> bool:
        """Flip a breakpoint through the controller and refresh the markers.

        Unknown node ids (not present in any step tree) are ignored so a stray id can
        never arm a breakpoint the operator cannot see.
        """
        key = str(node_id or "").strip()
        if not key or key not in self._tree_items:
            return False
        enabled = self.controller.toggle_breakpoint(key)
        self.refresh_breakpoints()
        self._set_status(f"{'已添加' if enabled else '已删除'}断点：{key}")
        return enabled

    def set_breakpoint(self, node_id: str, enabled: bool) -> None:
        """Add or remove one breakpoint and refresh the tree markers (unknown ids ignored)."""
        key = str(node_id or "").strip()
        if not key or key not in self._tree_items:
            return
        if enabled:
            self.controller.add_breakpoint(key)
        else:
            self.controller.remove_breakpoint(key)
        self.refresh_breakpoints()
        self._set_status(f"{'已添加' if enabled else '已删除'}断点：{key}")

    def build_context_menu(self, node_id: str, parent: QWidget | None = None) -> QMenu:
        """Build the ``添加断点`` / ``删除断点`` context menu for ``node_id``.

        Exposed separately from the popup handler so tests (and future shortcuts) can drive
        the actions without opening a modal menu on an offscreen desktop.
        """
        key = str(node_id or "").strip()
        known = bool(key) and key in self._tree_items
        menu = QMenu(parent if parent is not None else self)
        menu.setObjectName("debugBreakpointMenu")
        add_action = menu.addAction(DEBUG_MENU_ADD_BREAKPOINT)
        add_action.setObjectName("debugAddBreakpointAction")
        add_action.triggered.connect(lambda _checked=False, target=key: self.set_breakpoint(target, True))
        remove_action = menu.addAction(DEBUG_MENU_REMOVE_BREAKPOINT)
        remove_action.setObjectName("debugRemoveBreakpointAction")
        remove_action.triggered.connect(
            lambda _checked=False, target=key: self.set_breakpoint(target, False)
        )
        has_breakpoint = known and self.controller.has_breakpoint(key)
        add_action.setEnabled(known and not has_breakpoint)
        remove_action.setEnabled(has_breakpoint)
        return menu

    def _on_tree_context_menu(self, tree: QTreeWidget, pos) -> None:
        """Show the breakpoint menu for the item under ``pos`` (right-click)."""
        item = tree.itemAt(pos)
        if item is None:
            return
        node_id = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
        if not node_id:
            return
        menu = self.build_context_menu(node_id, tree)
        menu.exec(tree.viewport().mapToGlobal(pos))

    # -- variable table ----------------------------------------------------
    def update_vars(self, vars_snapshot: dict[str, Any] | None) -> list[tuple[str, str, str]]:
        """Refill the ``变量 | 类型 | 值`` table and return the rendered rows."""
        snapshot = vars_snapshot if isinstance(vars_snapshot, dict) else {}
        rows: list[tuple[str, str, str]] = []
        for name in sorted(snapshot, key=lambda key: str(key).lower()):
            type_text, value_text = format_debug_value(snapshot[name])
            rows.append((str(name), type_text, value_text))
        self.var_rows = rows
        self.var_table.setRowCount(len(rows))
        for row, (name, type_text, value_text) in enumerate(rows):
            for column, text in enumerate((name, type_text, value_text)):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.var_table.setItem(row, column, item)
        return rows

    def var_row_for(self, name: str) -> tuple[str, str, str] | None:
        """Return the rendered ``(变量, 类型, 值)`` row of ``name`` (``None`` when absent)."""
        key = str(name)
        return next((row for row in self.var_rows if row[0] == key), None)

    # -- housekeeping ------------------------------------------------------
    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(text)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        """Stop receiving worker callbacks, and never leave the worker parked.

        Closing the panel while the worker sits on a breakpoint releases it via
        :meth:`DebugController.continue_run` (the run finishes instead of hanging); an
        explicit abort stays the caller's job through :meth:`DebugController.cancel`.
        """
        self.detach_controller()
        if self.controller.is_paused:
            self.controller.continue_run()
        super().closeEvent(event)


class AboutDlg(QDialog):
    """1:1 WS-1000 关于弹窗：上位机/运行器版本与开源声明。"""

    #: 开源声明正文（与 WS-1000 ``软件开源声明`` 位置一致）。
    OPEN_SOURCE_TEXT = (
        "本软件基于以下开源项目构建，遵循其各自的许可协议：\n"
        "  · Qt for Python (PySide6) — GNU LGPL v3\n"
        "  · silx — MIT License\n"
        "  · NumPy — BSD 3-Clause License\n"
        "  · matplotlib — PSF-based matplotlib License\n"
        "源代码与许可全文随安装包提供；如需要请向供应商索取。"
    )

    def __init__(self, project_name: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AboutDlgClass")
        self.setWindowTitle("关于")
        self.resize(460, 320)
        self.project_name = project_name or ""
        self.host_version = _module_version("ir_test_designer")
        self.runner_version = _module_version("ir_test_runner")
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(8)

        self.title_label = QLabel(self.project_name or "IR 测试平台 · WS-1000 Runner", self)
        self.title_label.setObjectName("aboutTitleLabel")
        self.title_label.setStyleSheet("font-weight: 700; font-size: 12pt;")
        root.addWidget(self.title_label)

        self.host_version_label = QLabel(f"上位机软件版本：{self.host_version}", self)
        self.host_version_label.setObjectName("aboutHostVersionLabel")
        root.addWidget(self.host_version_label)

        self.runner_version_label = QLabel(f"运行器版本：{self.runner_version}", self)
        self.runner_version_label.setObjectName("aboutRunnerVersionLabel")
        root.addWidget(self.runner_version_label)

        statement_caption = QLabel("软件开源声明", self)
        statement_caption.setObjectName("aboutOpenSourceCaption")
        statement_caption.setStyleSheet("font-weight: 600;")
        root.addWidget(statement_caption)

        self.license_label = QPlainTextEdit(self)
        self.license_label.setObjectName("aboutOpenSourceText")
        self.license_label.setReadOnly(True)
        self.license_label.setPlainText(self.OPEN_SOURCE_TEXT)
        root.addWidget(self.license_label, 1)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.ok_btn = QPushButton("确定", self)
        self.ok_btn.setObjectName("aboutOkBtn")
        self.ok_btn.clicked.connect(self.accept)
        button_row.addWidget(self.ok_btn)
        root.addLayout(button_row)

    def license_text(self) -> str:
        """Return the open-source statement body (convenience for tests)."""
        return self.license_label.toPlainText()


class SelectProjDlg(QDialog):
    """1:1 WS-1000 工程选择弹窗：列出候选工程目录，可浏览并按 确定 载入。

    原文自 ``wsrunner_zh.qm`` 的 ``SelectProjDlg`` 上下文：``工程选择`` / ``工程``。
    列表项是包含 ``project.json`` 的目录；``selected_project()`` 返回操作员选中的目录，
    由调用方（:class:`ir_test_runner.ws_runner_window.WsRunnerWindow`）负责真正载入。
    """

    def __init__(
        self,
        current_dir: Path | str | None = None,
        recent: list[Path | str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SelectProjDlg")
        self.setWindowTitle("工程选择")
        self.resize(520, 420)
        #: 候选工程目录（去重后保持插入顺序）。
        self.project_paths: list[Path] = []
        self._build_ui()
        if current_dir is not None:
            self.add_project(current_dir)
        for item in recent or ():
            self.add_project(item)
        if not self.project_paths:
            for item in discover_example_projects():
                self.add_project(item)
        if self.project_list.count():
            self.project_list.setCurrentRow(0)
            self._sync_selection()

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        caption_row = QHBoxLayout()
        caption_row.setSpacing(6)
        caption = QLabel("工程", self)
        caption.setObjectName("projCaptionLabel")
        self.path_edit = QLineEdit(self)
        self.path_edit.setObjectName("projPathEdit")
        self.path_edit.setPlaceholderText("工程目录（含 project.json）")
        #: A typed path wins over the highlighted row, so editing clears that row.
        self.path_edit.textEdited.connect(lambda _text: self._on_path_edited())
        self.browse_btn = QPushButton("浏览…", self)
        self.browse_btn.setObjectName("projBrowseBtn")
        self.browse_btn.setToolTip("选择包含 project.json 的工程目录")
        self.browse_btn.clicked.connect(self._on_browse_clicked)
        caption_row.addWidget(caption)
        caption_row.addWidget(self.path_edit, 1)
        caption_row.addWidget(self.browse_btn)
        root.addLayout(caption_row)

        self.project_list = QListWidget(self)
        self.project_list.setObjectName("projList")
        self.project_list.setAlternatingRowColors(True)
        self.project_list.currentRowChanged.connect(lambda _row: self._sync_selection())
        self.project_list.itemDoubleClicked.connect(lambda _item: self.accept())
        root.addWidget(self.project_list, 1)

        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("projHintLabel")
        root.addWidget(self.hint_label)

        button_row = QHBoxLayout()
        button_row.setSpacing(6)
        button_row.addStretch(1)
        self.ok_btn = QPushButton("确定", self)
        self.ok_btn.setObjectName("projOkBtn")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setObjectName("projCancelBtn")
        self.cancel_btn.clicked.connect(self.reject)
        button_row.addWidget(self.ok_btn)
        button_row.addWidget(self.cancel_btn)
        root.addLayout(button_row)

    # -- candidate list ----------------------------------------------------
    def add_project(self, project_dir: Path | str) -> bool:
        """Append ``project_dir`` to the candidate list (duplicates are ignored)."""
        try:
            path = Path(project_dir)
        except (TypeError, ValueError):  # pragma: no cover - defensive only
            return False
        resolved = path if path.is_absolute() else (Path.cwd() / path)
        if resolved in self.project_paths:
            return False
        self.project_paths.append(resolved)
        label = f"{resolved.name}  ·  {resolved.as_posix()}"
        item = QListWidgetItem(label, self.project_list)
        item.setData(Qt.ItemDataRole.UserRole, str(resolved))
        item.setToolTip(str(resolved))
        if not (resolved / "project.json").is_file():
            item.setToolTip(f"工程不存在。{resolved}")
        return True

    def set_project_paths(self, paths: list[Path | str]) -> None:
        """Replace the candidate list with ``paths`` (used by tests and callers)."""
        self.project_paths.clear()
        self.project_list.clear()
        for path in paths:
            self.add_project(path)
        if self.project_list.count():
            self.project_list.setCurrentRow(0)

    def _sync_selection(self) -> None:
        """Mirror the highlighted row into ``path_edit`` (a typed path stays untouched)."""
        item = self.project_list.currentItem()
        stored = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if stored:
            selected: Path | None = Path(str(stored))
        else:
            text = self.path_edit.text().strip()
            selected = Path(text) if text else None
        target = str(selected) if selected is not None else ""
        if self.path_edit.text() != target:
            self.path_edit.setText(target)
        if selected is not None and not (selected / "project.json").is_file():
            self._set_hint(f"工程不存在。{selected}")
        else:
            self._set_hint("")

    def _on_path_edited(self) -> None:
        """Typing a custom directory drops the row highlight so the text is authoritative."""
        if self.project_list.currentRow() >= 0:
            self.project_list.setCurrentRow(-1)
        else:
            self._sync_selection()

    def _set_hint(self, text: str) -> None:
        self.hint_label.setText(text)
        self.hint_label.setToolTip(text)

    def selected_project(self) -> Path | None:
        """Return the selected project directory, else the typed-in path, else ``None``.

        A non-empty ``path_edit`` wins whenever the list has no row selected or the
        typed path differs from that row, so a hand-entered directory is never
        silently replaced by the highlighted candidate.
        """
        item = self.project_list.currentItem()
        stored: Path | None = None
        if item is not None:
            raw = item.data(Qt.ItemDataRole.UserRole)
            if raw:
                stored = Path(str(raw))
        text = self.path_edit.text().strip()
        typed = Path(text) if text else None
        if typed is not None and (stored is None or typed != stored):
            return typed
        if stored is not None:
            return stored
        return typed

    def _on_browse_clicked(self) -> None:
        start = self.selected_project()
        start_dir = str(start if start is not None and start.is_dir() else Path.cwd())
        chosen = QFileDialog.getExistingDirectory(self, "选择工程目录", start_dir)
        if not chosen:
            return
        chosen_path = _resolved_dir(Path(chosen))
        row = next(
            (
                index
                for index, existing in enumerate(self.project_paths)
                if _resolved_dir(existing) == chosen_path
            ),
            None,
        )
        if row is None:
            self.add_project(chosen)
            row = self.project_list.count() - 1
        # Select the real row of the chosen directory, never blindly the last row.
        self.project_list.setCurrentRow(row)
        self._sync_selection()

    def accept(self) -> None:  # noqa: D102 - Qt API
        selected = self.selected_project()
        if selected is None or not (selected / "project.json").is_file():
            self._set_hint("工程不存在。")
            return
        super().accept()


class LoginDlg(QDialog):
    """1:1 WS-1000 登录弹窗（``LoginDlg`` 上下文：``登录`` / ``密码：``）。

    没有配置期望密码时只校验非空（``密码不能为空。``）；配置后密码不符提示
    ``密码错误。``。对话框本身不持有任何凭据，只把输入交给调用方判断。
    """

    def __init__(
        self,
        expected_password: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("LoginDlg")
        self.setWindowTitle("登录")
        self.resize(340, 160)
        self.expected_password = expected_password or ""
        self.authenticated = False
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        password_row = QHBoxLayout()
        password_row.setSpacing(6)
        caption = QLabel("密码：", self)
        caption.setObjectName("loginCaptionLabel")
        self.password_edit = QLineEdit(self)
        self.password_edit.setObjectName("loginPasswordEdit")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("密码：")
        self.password_edit.returnPressed.connect(self.accept)
        password_row.addWidget(caption)
        password_row.addWidget(self.password_edit, 1)
        root.addLayout(password_row)

        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("loginHintLabel")
        root.addWidget(self.hint_label)
        root.addStretch(1)

        button_row = QHBoxLayout()
        button_row.setSpacing(6)
        button_row.addStretch(1)
        self.ok_btn = QPushButton("确定", self)
        self.ok_btn.setObjectName("loginOkBtn")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setObjectName("loginCancelBtn")
        self.cancel_btn.clicked.connect(self.reject)
        button_row.addWidget(self.ok_btn)
        button_row.addWidget(self.cancel_btn)
        root.addLayout(button_row)

    def password(self) -> str:
        """Return the typed password (never logged)."""
        return self.password_edit.text()

    def set_expected_password(self, password: str | None) -> None:
        """Set the password ``accept`` must match (``None``/empty = non-empty only)."""
        self.expected_password = password or ""

    def accept(self) -> None:  # noqa: D102 - Qt API
        raw = self.password()
        if not raw.strip():
            self._set_hint("密码不能为空。")
            return
        if self.expected_password and raw != self.expected_password:
            self._set_hint("密码错误。")
            return
        self.authenticated = True
        self._set_hint("")
        super().accept()

    def _set_hint(self, text: str) -> None:
        self.hint_label.setText(text)
        self.hint_label.setToolTip(text)


def _resolved_dir(path: Path) -> Path:
    """Absolute, symlink-free comparison key for candidate directories."""
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - defensive only
        return path.absolute()


def _module_version(module_name: str) -> str:
    """Read ``__version__`` from a package without importing its Qt GUI modules."""
    try:
        module = __import__(module_name)
    except Exception:  # pragma: no cover - defensive only
        return "0.0.0"
    return str(getattr(module, "__version__", "0.0.0"))
