from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QPainter, QPolygonF
from PySide6.QtWidgets import (
    QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ir_test_designer.core.project import canonical_bind_flow
from ir_test_designer.gui.widget_factory import button_style


_STATUS = {"COMPLETED": "已完成", "FAILED": "失败", "SKIPPED": "已跳过", "CANCELLED": "已停止"}
_DECISION = {"auto_bypass": "条件未触发", "pass": "判定通过", "skip": "人工跳过", "fail": "人工拒绝"}


class _FlowTreeWidget(QTreeWidget):
    """QTreeWidget with crisp disclosure triangles independent of Runner Common.qss."""

    def drawBranches(self, painter: QPainter, rect, index) -> None:  # noqa: N802 - Qt override
        super().drawBranches(painter, rect, index)
        if not self.model().hasChildren(index) or rect.width() < 8 or rect.height() < 8:
            return
        indent = min(rect.width(), max(12, self.indentation()))
        cx = rect.right() - indent / 2.0 + 1.0
        cy = rect.top() + rect.height() / 2.0
        size = 4.0
        if self.isExpanded(index):
            triangle = QPolygonF([
                QPointF(cx - size, cy - size * 0.55),
                QPointF(cx + size, cy - size * 0.55),
                QPointF(cx, cy + size * 0.75),
            ])
        else:
            triangle = QPolygonF([
                QPointF(cx - size * 0.55, cy - size),
                QPointF(cx + size * 0.75, cy),
                QPointF(cx - size * 0.55, cy + size),
            ])
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.palette().text())
        painter.drawPolygon(triangle)
        painter.restore()


class FlowPanel(QWidget):
    navigate = Signal(str)

    def __init__(self, project, parent):
        super().__init__(parent)
        self.setObjectName("contentFrame")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.entries = {}
        self.active = None
        self.waiting_gate = None
        self.cursor = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.summary = QLabel("选择流程查看步骤，进入操作页后按原按钮启动。", self)
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet("background: transparent;")
        self.summary.setMinimumWidth(0)
        self.summary.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.open_page = QPushButton("进入操作页", self)
        self.open_page.setProperty("wsVariant", "primary")
        self.open_page.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_page.setMinimumHeight(28)
        self.open_page.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.open_page.setStyleSheet(button_style("primary"))
        self.open_page.clicked.connect(self._navigate)
        row.addWidget(self.summary, 1)
        row.addWidget(self.open_page, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(row)
        self.tree = _FlowTreeWidget(self)
        self.tree.setHeaderLabels(["测试流程与步骤", "最近执行状态", "操作页"])
        self.tree.setAlternatingRowColors(True)
        self.tree.setIndentation(20)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(1, 160)
        self.tree.setColumnWidth(2, 180)
        layout.addWidget(self.tree)
        flows = {flow.id: flow for flow in project.flows}
        for page in project.pages:
            for widget in page.widgets:
                props = widget.props or {}
                if widget.kind != "button" or props.get("test_entry") is not True:
                    continue
                if any(props.get(k) for k in ("run_control", "gate_action", "telemetry_action", "drift_action")):
                    continue
                flow = flows.get(canonical_bind_flow(widget.bind))
                if flow is None or flow.id in self.entries:
                    continue
                root = QTreeWidgetItem(self.tree, [flow.name, "未执行", page.title])
                root.setData(0, Qt.ItemDataRole.UserRole, widget.id)
                font = root.font(0)
                font.setBold(True)
                root.setFont(0, font)
                nodes = {}
                self._add_steps(root, flow.nodes, nodes)
                self.entries[flow.id] = root, nodes
        if self.entries:
            first = self.tree.topLevelItem(0)
            self.tree.setCurrentItem(first)
            first.setExpanded(True)
        self.tree.itemActivated.connect(self._navigate)

    def _add_steps(self, parent, steps, nodes):
        for step in steps:
            item = QTreeWidgetItem(parent, [step.name or step.module_id, "—"])
            nodes[step.id] = item
            self._add_steps(item, step.children, nodes)

    def _navigate(self):
        item = self.tree.currentItem()
        if item is None or not self.open_page.isEnabled():
            return
        while item.parent() is not None:
            item = item.parent()
        self.navigate.emit(item.data(0, Qt.ItemDataRole.UserRole))

    def reset(self):
        self.summary.setText("选择流程查看步骤，进入操作页后按原按钮启动。")
        for root, nodes in self.entries.values():
            root.setText(1, "未执行")
            for item in nodes.values():
                item.setText(1, "—")
                item.setToolTip(1, "")

    def begin(self, flow):
        self.open_page.setEnabled(False)
        self.summary.setText(f"执行中 · {flow.name}")
        self.active = self.entries.get(flow.id)
        self.cursor = 0
        if self.active:
            root, nodes = self.active
            self.tree.setCurrentItem(root)
            root.setExpanded(True)
            root.setText(1, "执行中")
            for item in nodes.values():
                item.setText(1, "—")
                item.setToolTip(1, "")

    def _consume(self, items):
        if self.waiting_gate is not None:
            item, previous_status = self.waiting_gate
            item.setText(1, previous_status)
            self.waiting_gate = None
        _, nodes = self.active
        for event in items:
            item = nodes.get(event.node_id)
            if item is None:
                continue
            status = _STATUS.get(event.status, event.status)
            if event.module_id == "flow.manual_gate":
                status = _DECISION.get(event.outputs.get("decision"), status)
            item.setText(1, status)
            item.setToolTip(1, event.error)

    def poll(self, ctx):
        if not self.active:
            return
        with ctx.lock:
            items = ctx.trace[self.cursor:]
            self.cursor = len(ctx.trace)
        self._consume(items)
        root, nodes = self.active
        pause = ctx.pause_state()
        gate = ctx.manual_gate.state()
        status = "执行中"
        detail = f"已记录 {self.cursor} 条步骤结果"
        if ctx.is_stopped():
            status = "正在收尾"
        elif pause.active:
            status = "已暂停"
        elif gate.active:
            status = "等待人工判定"
            detail = f"点击「{root.text(2)}」页签返回判定"
            item = nodes.get(gate.node_id)
            if item is not None:
                self.waiting_gate = item, item.text(1)
                item.setText(1, status)
        elif pause.requested:
            status = "等待暂停"
        root.setText(1, status)
        self.summary.setText(f"{root.text(0)} · {status} · {detail}")

    def finish(self, report):
        status = _STATUS.get(report.state.value, report.state.value)
        if self.active:
            self._consume(report.trace[self.cursor:])
            root, _ = self.active
            root.setText(1, status)
            self.summary.setText(f"{root.text(0)} · {status} · {len(report.trace)} 条步骤结果")
        else:
            self.summary.setText("选择流程后进入操作页。")
        self.active = None
