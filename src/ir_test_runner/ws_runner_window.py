"""WS-1000 style pure-canvas runner window (1:1 ``UcsRunner`` layout, zero chrome).

The window renders every ``PageSpec`` of the published project as a page of a
``CustomTabWidget`` (mutually exclusive ``QPushButton`` tabs inside ``#tabBar``) and runs
the flow bound to any clicked canvas button immediately in a background thread through
``RunnerEngine`` + ``DirectHardwareSession``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any

try:
    import matplotlib
    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    matplotlib.rcParams["axes.unicode_minus"] = False
except Exception:
    pass

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import ProjectSpec, WidgetSpec
from ir_test_designer.gui.widget_factory import create_widget_instance
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import (
    DirectHardwareSession,
    create_runner_registry,
    discover_local_station,
    node_output_to_vars,
)
from ir_test_runner.engine import RunReport, RunnerEngine, RunnerState
from ir_test_runner.snapshot import snapshot_from_project

try:  # ``np`` only formats live values; the window works without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


WINDOW_WIDTH = 1073
WINDOW_HEIGHT = 796
TITLE_BAR_HEIGHT = 40
TAB_MIN_WIDTH = 960
TAB_MIN_HEIGHT = 600
POLL_INTERVAL_MS = 40
PLOT_HISTORY_LIMIT = 600

RUNNER_FALLBACK_QSS = """
#UcsRunnerClass, #centralWidget, #contentWidget { background-color: #252630; }
#titleBar { background-color: #1B1C22; border-bottom: 1px solid #15161C; }
#titleBar QLabel { color: #D0D0D1; font-family: "Microsoft YaHei"; }
#titleLabel { font-weight: 600; font-size: 11pt; }
#statusLabel { color: #ABACAE; }
#stationLabel { color: #ABACAE; }
#icoLabel { color: #6877D4; font-weight: 700; }
#tabWidget { background-color: #252630; }
#tabBar { background-color: #252630; }
#tabBar > QPushButton {
    color: #ABACAE;
    border: none;
    border-radius: 0;
    background: transparent;
    padding: 8px 22px;
    border-bottom: 2px solid transparent;
}
#tabBar > QPushButton:hover {
    color: #D0D0D1;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 rgba(104, 119, 212, 0.1), stop:1 rgba(104, 119, 212, 0));
    border-bottom: 2px solid #6877D4;
}
#tabBar > QPushButton:checked {
    color: #D0D0D1;
    background: #3F404B;
    border-bottom: 2px solid #6877D4;
}
#tabBar > QPushButton:unchecked { border-bottom: 1px solid black; }
#contentFrame { background-color: #FFFFFF; border: 1px solid #15161C; }
#pageScroll { border: none; background-color: #252630; }
#stopBtn {
    color: #D0D0D1;
    background: #3F404B;
    border: 1px solid #6877D4;
    border-radius: 3px;
    padding: 4px 16px;
}
#stopBtn:hover { background: #4A4B58; }
#stopBtn:disabled { color: #6E6F76; border-color: #3F404B; background: #2B2C35; }
#switchStationBtn {
    color: #D0D0D1;
    background: transparent;
    border: 1px solid #55565F;
    border-radius: 3px;
    padding: 4px 10px;
}
#switchStationBtn:hover { border-color: #6877D4; color: #FFFFFF; }
#minBtn, #maxBtn, #closeBtn {
    color: #ABACAE;
    background: transparent;
    border: none;
    font-size: 10pt;
}
#minBtn:hover, #maxBtn:hover { color: #D0D0D1; background: #3F404B; }
#closeBtn:hover { color: #FFFFFF; background: #C4123B; }
"""

_MISSING = object()


def load_runner_theme(dark: bool = False) -> str:
    """Load the shared WS-1000 runner QSS, keeping a self-contained fallback."""
    try:
        from ir_test_designer.gui.ws_theme import load_runner_qss

        qss = load_runner_qss(dark)
        if isinstance(qss, str) and qss.strip():
            return RUNNER_FALLBACK_QSS + "\n" + qss
    except Exception:
        pass
    return RUNNER_FALLBACK_QSS


def load_runner_icon(name: str) -> QIcon | None:
    """Load a themed icon when ``ws_theme`` provides one; otherwise return ``None``."""
    try:
        from ir_test_designer.gui.ws_theme import ws_icon

        icon = ws_icon(name)
        if isinstance(icon, QIcon) and not icon.isNull():
            return icon
    except Exception:
        pass
    return None


def format_value(value: Any) -> str:
    """Format a runtime value for compact KPI / label / LED display."""
    if value is None:
        return "--"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return f"{float(value):g}"
    if hasattr(value, "tolist") and not isinstance(value, (str, bytes)):
        return format_value(value.tolist())
    if isinstance(value, (list, tuple)):
        items = list(value)
        if not items:
            return "--"
        if isinstance(items[0], (list, tuple)):
            return f"{len(items)} 行"
        if len(items) <= 6:
            return ", ".join(format_value(item) for item in items)
        return f"{len(items)} 点"
    return str(value)


def scalar_value(value: Any) -> Any:
    """Reduce sequences to their first numeric element for a scalar KPI."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if hasattr(value, "tolist") and not isinstance(value, str):
        return scalar_value(value.tolist())
    if isinstance(value, (list, tuple)) and value:
        return scalar_value(value[0])
    return _MISSING


class CustomTabWidget(QWidget):
    """``UcsRunner`` page tabs: a ``#tabBar`` of mutually exclusive ``QPushButton`` tabs."""

    current_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("tabWidget")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.tab_bar = QWidget(self)
        self.tab_bar.setObjectName("tabBar")
        self.tab_bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.pages = QStackedWidget(self)
        self.pages.setObjectName("contentStack")

        self._bar_layout = QHBoxLayout(self.tab_bar)
        self._bar_layout.setContentsMargins(0, 0, 0, 0)
        self._bar_layout.setSpacing(0)
        self._bar_layout.addStretch(1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._group.idClicked.connect(self.set_current_index)

        outer.addWidget(self.tab_bar)
        outer.addWidget(self.pages, 1)

    def add_page(self, title: str, page_widget: QWidget) -> QPushButton:
        index = self.pages.addWidget(page_widget)
        button = QPushButton(title, self.tab_bar)
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setChecked(index == 0)
        self._group.addButton(button, index)
        self._bar_layout.insertWidget(self._bar_layout.count() - 1, button)
        return button

    def set_current_index(self, index: int) -> None:
        if 0 <= index < self.pages.count():
            self.pages.setCurrentIndex(index)
            button = self._group.button(index)
            if button is not None and not button.isChecked():
                button.setChecked(True)
            self.current_changed.emit(index)

    def current_index(self) -> int:
        return self.pages.currentIndex()

    def tab_buttons(self) -> list[QPushButton]:
        return [button for button in self._group.buttons()]

    def tab_titles(self) -> list[str]:
        ordered = sorted(self._group.buttons(), key=lambda b: self._group.id(b))
        return [button.text() for button in ordered]


@dataclass
class BoundWidget:
    """One rendered canvas widget plus its live-update bookkeeping."""

    page_index: int
    spec: WidgetSpec
    widget: QWidget
    value_label: QLabel | None = None
    history: list[float] = field(default_factory=list)
    last_render: str = ""


class FlowWorker(QObject):
    """Runs one flow on a background ``QThread`` (the GUI thread never blocks)."""

    finished = Signal(object)

    def __init__(
        self,
        engine: RunnerEngine,
        project: ProjectSpec,
        flow_id: str,
        ctx: RunContext,
    ) -> None:
        super().__init__()
        self._engine = engine
        self._project = project
        self._flow_id = flow_id
        self._ctx = ctx

    def run(self) -> None:
        try:
            report = self._engine.run(
                snapshot_from_project(self._project), flow_id=self._flow_id, ctx=self._ctx
            )
        except Exception as exc:  # never let a worker exception escape the thread
            report = RunReport(
                run_id=self._ctx.run_id,
                flow_id=self._flow_id,
                state=RunnerState.FAILED,
                trace=[],
                vars=dict(self._ctx.vars),
                error=str(exc),
            )
        self.finished.emit(report)


class WsRunnerWindow(QWidget):
    """Pure-canvas operator runner: title bar + ``#tabBar`` pages + live KPIs/plots."""

    flow_finished = Signal(object)

    def __init__(
        self,
        project: ProjectSpec,
        station_path: Path | str | None = None,
        parent: QWidget | None = None,
        *,
        simulation: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("UcsRunnerClass")
        self.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.setWindowTitle(f"{project.name} - IR 测试运行器")
        self.project = project
        self.session = DirectHardwareSession(station_path, simulation=simulation)
        self.session.map_project_resources(project)
        self.registry = create_runner_registry()

        self.bound_widgets: list[BoundWidget] = []
        self._param_names = {param.id: param.name for param in project.parameters}
        self._queue: list[str] = []
        self._running = False
        self._thread: QThread | None = None
        self._worker: FlowWorker | None = None
        self._ctx: RunContext | None = None
        self.last_report: RunReport | None = None
        self.last_reports: list[RunReport] = []

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll_live_values)

        self.setStyleSheet(load_runner_theme(dark=False))
        self._build_ui()
        self._apply_values(self._initial_values())

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(0)
        root.addWidget(self._build_title_bar())

        content = QWidget(self)
        content.setObjectName("contentWidget")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(12, 9, 12, 9)
        content_layout.setSpacing(3)

        self.tab_widget = CustomTabWidget(content)
        content_layout.addWidget(self.tab_widget, 1)
        root.addWidget(content, 1)

        for index, page in enumerate(self.project.pages):
            surface = self._build_page_surface(page, index)
            self.tab_widget.add_page(page.title, surface)
        if self.tab_widget.pages.count() == 0:
            hint = QLabel("工程没有页面，请在 Designer 中组态页面后重新发布。", self)
            hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.tab_widget.add_page("工程页面", hint)

    def _build_title_bar(self) -> QWidget:
        bar = QWidget(self)
        bar.setObjectName("titleBar")
        bar.setFixedHeight(TITLE_BAR_HEIGHT)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(9, 0, 5, 0)
        layout.setSpacing(6)

        self.ico_label = QLabel(bar)
        self.ico_label.setObjectName("icoLabel")
        icon = load_runner_icon("runner/favicon.ico") or load_runner_icon("designer/run.png")
        if icon is not None:
            self.ico_label.setPixmap(icon.pixmap(22, 22))
        else:
            self.ico_label.setText("IR")

        self.title_label = QLabel(self.project.name, bar)
        self.title_label.setObjectName("titleLabel")
        layout.addWidget(self.ico_label)
        layout.addWidget(self.title_label)
        layout.addStretch(1)

        self.station_label = QLabel(self.session.describe(), bar)
        self.station_label.setObjectName("stationLabel")
        self.switch_station_btn = QPushButton("切换工位", bar)
        self.switch_station_btn.setObjectName("switchStationBtn")
        self.switch_station_btn.setToolTip("自动查找本机 station.local.json，或手动选择工位配置")
        self.switch_station_btn.clicked.connect(self.switch_station)
        self.stop_btn = QPushButton("停止", bar)
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_run)
        self.status_label = QLabel("就绪", bar)
        self.status_label.setObjectName("statusLabel")
        self.status_label.setMinimumWidth(140)

        layout.addWidget(self.station_label)
        layout.addWidget(self.switch_station_btn)
        layout.addWidget(self.stop_btn)
        layout.addWidget(self.status_label)

        for object_name, text, slot in (
            ("minBtn", "—", self.showMinimized),
            ("maxBtn", "□", self._toggle_maximized),
            ("closeBtn", "✕", self.close),
        ):
            button = QPushButton(text, bar)
            button.setObjectName(object_name)
            button.setFixedSize(30, 30)
            button.clicked.connect(slot)
            layout.addWidget(button)
        return bar

    def _toggle_maximized(self) -> None:
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def _build_page_surface(self, page, page_index: int) -> QWidget:
        surface = QWidget()
        surface.setObjectName("contentFrame")
        width = max(TAB_MIN_WIDTH, max((w.x + w.w for w in page.widgets), default=0) + 24)
        height = max(TAB_MIN_HEIGHT, max((w.y + w.h for w in page.widgets), default=0) + 24)
        surface.setMinimumSize(width, height)

        containers: dict[str, QWidget] = {}
        for spec in sorted(page.widgets, key=lambda w: 0 if w.kind == "group_box" else 1):
            host = containers.get(spec.parent_id, surface) if spec.parent_id else surface
            widget = create_widget_instance(spec, host, design_mode=False)
            widget.setGeometry(spec.x, spec.y, spec.w, spec.h)
            if spec.kind == "group_box":
                containers[spec.id] = widget
                widget.lower()
            widget.show()

            record = BoundWidget(page_index=page_index, spec=spec, widget=widget)
            if spec.kind == "kpi":
                labels = widget.findChildren(QLabel)
                record.value_label = labels[-1] if labels else None
            if isinstance(widget, QPushButton):
                widget.clicked.connect(lambda _checked=False, s=spec: self._on_canvas_button(s))
            self.bound_widgets.append(record)

        scroll = QScrollArea(self.tab_widget.pages)
        scroll.setObjectName("pageScroll")
        scroll.setWidgetResizable(True)
        scroll.setWidget(surface)
        return scroll

    # -- station -----------------------------------------------------------
    def switch_station(self) -> None:
        """Prefer the auto-discovered local ``station.local.json``, else ask for a file."""
        if self._running:
            self._set_status("正在执行，停止后再切换工位")
            return
        discovered = discover_local_station()
        if discovered is not None:
            self.set_station_path(discovered)
            return
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择工位配置",
            str(Path.cwd()),
            "工位配置 (*.json *.jsonc);;所有文件 (*.*)",
        )
        if path:
            self.set_station_path(Path(path))

    def set_station_path(self, station_path: Path | str | None) -> None:
        """Reload device bindings from a station profile (or return to simulation)."""
        if self._running:
            self._set_status("正在执行，停止后再切换工位")
            return
        self.session.close()
        self.session = DirectHardwareSession(station_path)
        self.session.map_project_resources(self.project)
        if hasattr(self, "station_label"):
            self.station_label.setText(self.session.describe())
        notice = self.session.load_error or "工位配置已加载"
        self._set_status(notice)
        self._apply_values(self._initial_values())

    # -- flow dispatch -----------------------------------------------------
    def _on_canvas_button(self, spec: WidgetSpec) -> None:
        flow_id = str((spec.bind or {}).get("flow_id") or "").strip()
        title = spec.title or spec.id
        if not flow_id:
            self._set_status(f"按钮「{title}」未绑定流程", error=True)
            return
        flow = next((f for f in self.project.flows if f.id == flow_id), None)
        if flow is None:
            self._set_status(f"按钮「{title}」绑定的流程不存在：{flow_id}", error=True)
            return
        self._queue.append(flow_id)
        if not self._running:
            self._start_next_run()
        else:
            self._set_status(f"排队中：{flow.name}…")

    def run_flow(self, flow_id: str) -> None:
        """Public entry point used by canvas buttons and tests."""
        for flow in self.project.flows:
            if flow.id == flow_id:
                self._on_canvas_button(WidgetSpec(id="direct", kind="button", title=flow.name, bind={"flow_id": flow_id}))
                return
        self._set_status(f"未找到流程：{flow_id}", error=True)

    def _start_next_run(self) -> None:
        if self._running:
            return
        if not self._queue:
            self._set_status("就绪")
            self.stop_btn.setEnabled(False)
            return
        flow_id = self._queue.pop(0)
        flow = next((f for f in self.project.flows if f.id == flow_id), None)
        if flow is None:
            self._set_status(f"未找到流程：{flow_id}", error=True)
            self._start_next_run()
            return

        self._ctx = RunContext(initial_vars={param.name: param.default for param in self.project.parameters})
        engine = RunnerEngine(registry=self.registry, handlers=self.session.handlers())
        self._running = True
        self.stop_btn.setEnabled(True)
        self._set_status(f"执行中：{flow.name}…")
        self._poll_timer.start()

        self._thread = QThread(self)
        self._worker = FlowWorker(engine, self.project, flow_id, self._ctx)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._on_run_finished)
        self._thread.finished.connect(self._thread.deleteLater)
        self._thread.start()

    def _on_run_finished(self, report: RunReport) -> None:
        self._poll_timer.stop()
        self.last_report = report
        self.last_reports.append(report)
        flow = next((f for f in self.project.flows if f.id == report.flow_id), None)
        flow_name = flow.name if flow is not None else report.flow_id
        if report.state == RunnerState.COMPLETED:
            self._set_status(f"完成：{flow_name}（{len(report.trace)} 步）")
        elif report.state == RunnerState.CANCELLED:
            self._set_status(f"已停止：{flow_name}")
        else:
            self._set_status(f"失败：{report.error or report.state.value}", error=True)

        self._apply_values(self._values_from_report(report))

        thread = self._thread
        self._thread = None
        self._worker = None
        self._ctx = None
        self._running = False
        self.stop_btn.setEnabled(False)
        if thread is not None:
            thread.quit()
            thread.wait(3000)
        self.flow_finished.emit(report)
        if self._queue:
            self._start_next_run()

    def stop_run(self) -> None:
        """Request cooperative cancellation of the active flow."""
        if self._ctx is not None:
            self._ctx.request_cancel()
            self._set_status("正在停止…")

    def wait_for_idle(self, timeout_ms: int = 15000) -> bool:
        """Process GUI events until no flow is queued/running (test + shutdown helper)."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        app = QApplication.instance()
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if not self._running and self._thread is None and not self._queue:
                if app is not None:
                    app.processEvents()
                return True
            time.sleep(0.004)
        return False

    @property
    def is_running(self) -> bool:
        return self._running

    # -- live values -------------------------------------------------------
    def _initial_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {param.name: param.default for param in self.project.parameters}
        values.update(self.session.runtime_vars)
        return values

    def _values_from_report(self, report: RunReport) -> dict[str, Any]:
        values: dict[str, Any] = {param.name: param.default for param in self.project.parameters}
        values.update(report.vars)
        nodes = {
            node.id: node
            for flow in (*self.project.flows, *self.project.subflows)
            for node in _iter_nodes(flow.nodes)
        }
        for item in report.trace:
            node = nodes.get(item.node_id)
            if node is None:
                continue
            for key, variable in node_output_to_vars(node).items():
                if key in item.outputs:
                    values[variable] = item.outputs[key]
                    # Keep the per-session runtime vars in sync for attribute-style bindings.
                    self.session.runtime_vars[variable] = item.outputs[key]
        values.update(self.session.runtime_vars)
        return values

    def _poll_live_values(self) -> None:
        values: dict[str, Any] = {param.name: param.default for param in self.project.parameters}
        values.update(self.session.runtime_vars)
        if self._ctx is not None:
            values.update(self._ctx.vars)
        self._apply_values(values)

    def _apply_values(self, values: dict[str, Any]) -> None:
        for record in self.bound_widgets:
            value = self._value_for(record.spec, values)
            if value is _MISSING:
                continue
            rendered = repr(value)
            if rendered == record.last_render:
                continue
            record.last_render = rendered
            self._render_value(record, value)

    def _value_for(self, spec: WidgetSpec, values: dict[str, Any]) -> Any:
        bind = spec.bind or {}
        source = str(bind.get("source") or "").strip()
        if source:
            value = self._resolve_source(source, values)
            if value is not _MISSING:
                return value
        param_id = str(bind.get("param_id") or "").strip()
        if param_id:
            name = self._param_names.get(param_id, param_id)
            return self._resolve_source(name, values)
        return _MISSING

    def _resolve_source(self, source: str, values: dict[str, Any]) -> Any:
        candidates = [source]
        for prefix in ("vars.", "var.", "ctx.", "$"):
            if source.startswith(prefix):
                candidates.append(source[len(prefix):])
        if "." in source:
            candidates.append(source.split(".", 1)[1])
            candidates.append(source.rsplit(".", 1)[1])
        for candidate in candidates:
            if not candidate:
                continue
            if candidate in values:
                return values[candidate]
            if "." in candidate:
                node: Any = values
                found = True
                for part in candidate.split("."):
                    if isinstance(node, dict) and part in node:
                        node = node[part]
                    elif hasattr(node, part):
                        node = getattr(node, part)
                    else:
                        found = False
                        break
                if found:
                    return node
        return _MISSING

    def _render_value(self, record: BoundWidget, value: Any) -> None:
        kind = record.spec.kind
        title = record.spec.title or ""
        widget = record.widget
        if kind == "kpi":
            if record.value_label is not None:
                record.value_label.setText(format_value(value))
            return
        if kind == "label":
            if isinstance(widget, QLabel):
                text = format_value(value)
                widget.setText(f"{title}：{text}" if title else text)
            return
        if kind == "status_led":
            if isinstance(widget, QLabel):
                text = format_value(value)
                widget.setText(f"● {title} {text}".strip())
                ok = scalar_value(value)
                good = bool(ok) if ok is not _MISSING else False
                if good:
                    widget.setStyleSheet(
                        "background:#ecfdf5; color:#047857; border:1px solid #6ee7b7;"
                        " border-radius:4px; font-weight:600;"
                    )
                else:
                    widget.setStyleSheet(
                        "background:#fef2f2; color:#b91c1c; border:1px solid #fca5a5;"
                        " border-radius:4px; font-weight:600;"
                    )
            return
        if kind in ("plot1d", "plot2d"):
            self._render_plot(record, value)

    def _render_plot(self, record: BoundWidget, value: Any) -> None:
        widget = record.widget
        title = record.spec.title or "数值"
        if hasattr(widget, "addCurve"):
            try:
                y: list[float]
                if isinstance(value, (list, tuple)) and value and not isinstance(value[0], (list, tuple)):
                    y = [float(item) for item in value]
                    x = list(range(len(y)))
                else:
                    scalar = scalar_value(value)
                    if scalar is _MISSING:
                        return
                    if not record.history or record.history[-1] != float(scalar):
                        record.history.append(float(scalar))
                    if len(record.history) > PLOT_HISTORY_LIMIT:
                        record.history = record.history[-PLOT_HISTORY_LIMIT:]
                    y = list(record.history)
                    x = list(range(len(y)))
                widget.clear()
                widget.addCurve(x, y, legend=title, color="#6877D4")
                widget.setGraphXLabel("采样点")
                widget.setGraphYLabel(title)
                return
            except Exception:
                return
        if hasattr(widget, "addImage") and np is not None:
            try:
                array = np.asarray(value, dtype="float32")
                if array.ndim == 2:
                    widget.addImage(array)
                    return
            except Exception:
                return
        if isinstance(widget, QLabel):
            source = str((record.spec.bind or {}).get("source") or "")
            widget.setText(f"[{record.spec.kind}] {title}\n数据源: {source}\n当前: {format_value(value)}")

    # -- status ------------------------------------------------------------
    def _set_status(self, text: str, *, error: bool = False) -> None:
        label = getattr(self, "status_label", None)
        if label is None:
            return
        label.setText(text)
        label.setToolTip(text)
        if error:
            label.setStyleSheet("color:#F87171;")
        else:
            label.setStyleSheet("")

    # -- lifecycle ---------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._running or self._thread is not None:
            self.stop_run()
            self.wait_for_idle(3000)
        self.session.close()
        super().closeEvent(event)


def _iter_nodes(nodes):
    for node in nodes:
        yield node
        yield from _iter_nodes(node.children)
