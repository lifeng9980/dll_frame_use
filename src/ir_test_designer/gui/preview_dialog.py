"""Qt Designer-style standalone popup preview window (Ctrl+R)."""
from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QDialog, QPushButton, QScrollArea, QTabWidget, QVBoxLayout, QWidget

from ir_test_designer.core.project import ProjectSpec, WidgetSpec
from ir_test_designer.core.responsive_layout import (
    compute_page_base_size,
    compute_responsive_geometries,
)
from ir_test_designer.gui.flow_panel import FlowPanel
from ir_test_designer.gui.widget_factory import create_widget_instance
from ir_test_designer.gui.ws_theme import load_runner_qss


class _PreviewPageSurface(QWidget):
    """Responsive preview container matching ``WsRunnerWindow`` layout scaling."""

    def __init__(self, specs: list[WidgetSpec], base_width: int, base_height: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._specs = list(specs)
        self.base_width = int(base_width)
        self.base_height = int(base_height)
        self._widgets_by_id: dict[str, QWidget] = {}
        self.setObjectName("contentFrame")
        self.setMinimumSize(self.base_width, self.base_height)

    def register_widget(self, widget_id: str, widget: QWidget) -> None:
        self._widgets_by_id[widget_id] = widget

    def apply_responsive_layout(self) -> None:
        if not self._widgets_by_id:
            return
        geoms = compute_responsive_geometries(
            self._specs,
            base_width=self.base_width,
            base_height=self.base_height,
            target_width=self.width(),
            target_height=self.height(),
        )
        for wid, (nx, ny, nw, nh) in geoms.items():
            widget = self._widgets_by_id.get(wid)
            if widget is not None:
                widget.setGeometry(nx, ny, nw, nh)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.apply_responsive_layout()


class PreviewDialog(QDialog):
    """Popup run-mode preview of all pages in a ProjectSpec (no design chrome)."""

    def __init__(self, project: ProjectSpec, parent: QWidget | None = None, *, initial_page_id: str | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"运行预览 - {project.name}")
        self.resize(1024, 680)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        self.tabs = QTabWidget(self)
        self.tabs.setStyleSheet(load_runner_qss(dark=False))
        lay.addWidget(self.tabs, 1)

        self._deferred_plots: list[tuple[_PreviewPageSurface, QWidget, WidgetSpec, QWidget]] = []
        self._widget_locations: dict[str, tuple[int, QScrollArea, QWidget]] = {}
        self.flow_panel: FlowPanel | None = None
        target_idx = 0
        for page in project.pages:
            base_w, base_h = compute_page_base_size(page.widgets)
            surface = _PreviewPageSurface(list(page.widgets), base_w, base_h, self.tabs)
            scroll = QScrollArea(self.tabs)
            scroll.setObjectName("previewScroll")
            scroll.setWidgetResizable(True)
            scroll.setWidget(surface)
            page_index = self.tabs.addTab(scroll, page.title)

            containers: dict[str, QWidget] = {}
            ordered = sorted(page.widgets, key=lambda s: 0 if s.kind == "group_box" else 1)
            for spec in ordered:
                host_parent = containers.get(spec.parent_id, surface) if spec.parent_id else surface
                is_plot = spec.kind in ("plot1d", "plot2d")
                w = create_widget_instance(spec, host_parent, design_mode=is_plot)
                w.setGeometry(spec.x, spec.y, spec.w, spec.h)
                surface.register_widget(spec.id, w)
                if isinstance(w, QPushButton):
                    self._widget_locations[spec.id] = (page_index, scroll, w)
                if spec.kind == "group_box":
                    containers[spec.id] = w
                    w.lower()
                if isinstance(w, QPushButton) and parent is not None and hasattr(parent, "append_log"):
                    bind = spec.bind or {}
                    target = bind.get("flow_id") or bind.get("command") or spec.title
                    w.clicked.connect(lambda _c=False, t=target: parent.append_log(f"[PREVIEW] 触发按钮: {t}"))
                w.show()
                if is_plot:
                    self._deferred_plots.append((surface, host_parent, spec, w))

            surface.apply_responsive_layout()
            if initial_page_id and page.id == initial_page_id:
                target_idx = page_index

        flow_panel = FlowPanel(project, self.tabs)
        if flow_panel.entries:
            flow_panel.navigate.connect(self._locate_test_entry)
            self.tabs.addTab(flow_panel, "测试流程")
            self.flow_panel = flow_panel
        else:
            flow_panel.deleteLater()

        # Preview is locate-only: QDialog must not treat Enter as clicking an
        # auto-default push button (which could trigger a preview action).
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)

        if self.tabs.count() > 0:
            self.tabs.setCurrentIndex(target_idx)
        if self._deferred_plots:
            QTimer.singleShot(20, self._upgrade_plots)

    def _locate_test_entry(self, widget_id: str) -> None:
        location = self._widget_locations.get(widget_id)
        if location is None:
            return
        page_index, scroll, widget = location
        self.tabs.setCurrentIndex(page_index)
        scroll.ensureWidgetVisible(widget)
        widget.setFocus(Qt.FocusReason.OtherFocusReason)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.ignore()
            return
        super().keyPressEvent(event)

    def _upgrade_plots(self) -> None:
        if not self.isVisible():
            return
        touched: set[_PreviewPageSurface] = set()
        for surface, host_parent, spec, placeholder in self._deferred_plots:
            real_plot = create_widget_instance(spec, host_parent, design_mode=False)
            real_plot.setGeometry(placeholder.geometry())
            surface.register_widget(spec.id, real_plot)
            real_plot.show()
            placeholder.deleteLater()
            touched.add(surface)
        for surface in touched:
            surface.apply_responsive_layout()
        self._deferred_plots.clear()
