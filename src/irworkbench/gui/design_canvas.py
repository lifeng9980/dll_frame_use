"""WS-1000-inspired visual drag-and-drop canvas with Design/Run mode switching."""

from __future__ import annotations

import os
from typing import Any

import matplotlib
import numpy as np
from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QRubberBand,
    QVBoxLayout,
    QWidget,
)
from silx.gui.colors import Colormap
from silx.gui.plot import Plot1D, Plot2D

matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
matplotlib.rcParams["axes.unicode_minus"] = False

GRID_STEP = 10


def _make_plot2d() -> Plot2D:
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return Plot2D(backend="matplotlib")
    try:
        return Plot2D(backend="gl")
    except Exception:
        return Plot2D(backend="matplotlib")


def _make_plot1d() -> Plot1D:
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return Plot1D(backend="matplotlib")
    try:
        return Plot1D(backend="gl")
    except Exception:
        return Plot1D(backend="matplotlib")


def _snap(val: int, step: int = GRID_STEP) -> int:
    return max(0, round(val / step) * step)


class CanvasItem(QFrame):
    """One draggable, resizable widget hosted on DesignCanvas."""

    selected = Signal(object)
    remove_requested = Signal(object)
    geometry_changed = Signal(object)
    action_triggered = Signal(object)

    def __init__(self, spec: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec: dict[str, Any] = {
            "id": spec.get("id", "item"),
            "kind": spec.get("kind", "button"),
            "title": spec.get("title", "控件"),
            "x": int(spec.get("x", 20)),
            "y": int(spec.get("y", 20)),
            "w": int(spec.get("w", 200)),
            "h": int(spec.get("h", 60)),
            "bind": dict(spec.get("bind") or {}),
        }
        self._design_mode = True
        self._is_selected = False
        self._drag_origin: QPoint | None = None
        self._resize_origin: QPoint | None = None
        self._start_geo = (0, 0, 0, 0)
        self._ghost_rect: QRect | None = None
        self._rubber_band: QRubberBand | None = None
        self._last_image: np.ndarray | None = None

        self.setGeometry(self.spec["x"], self.spec["y"], self.spec["w"], self.spec["h"])
        self._build_ui()
        self._apply_chrome()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)

        # Design-mode drag header
        self.header = QWidget(self)
        self.header.setFixedHeight(22)
        self.header.setCursor(Qt.CursorShape.SizeAllCursor)
        h_lay = QHBoxLayout(self.header)
        h_lay.setContentsMargins(6, 0, 4, 0)
        self.hdr_label = QLabel(f"{self.spec['kind']} · {self.spec['title']}")
        self.hdr_label.setStyleSheet("font-size:11px; font-weight:700; border:none; background:transparent;")
        self.btn_del = QPushButton("×")
        self.btn_del.setFixedSize(18, 18)
        self.btn_del.setStyleSheet("border:none; background:transparent; font-weight:800; color:#dc2626;")
        self.btn_del.clicked.connect(lambda: self.remove_requested.emit(self))
        h_lay.addWidget(self.hdr_label, 1)
        h_lay.addWidget(self.btn_del)
        lay.addWidget(self.header)

        # Inner real widget
        kind = self.spec["kind"]
        self.inner_widget: QWidget
        if kind == "button":
            btn = QPushButton(self.spec["title"], self)
            btn.setStyleSheet("font-weight:700; font-size:13px; background:#0369a1; color:#fff; border-radius:5px;")
            btn.clicked.connect(lambda: self.action_triggered.emit(self))
            self.inner_widget = btn
            lay.addWidget(btn, 1)
        elif kind == "plot2d":
            wrap = QWidget(self)
            w_lay = QVBoxLayout(wrap)
            w_lay.setContentsMargins(0, 0, 0, 0)
            w_lay.setSpacing(2)
            bar = QHBoxLayout()
            self.p2d_title = QLabel(self.spec["title"])
            self.p2d_title.setStyleSheet("font-weight:700; color:#0369a1; border:none;")
            btn_auto = QPushButton("Auto 拉伸")
            btn_m5 = QPushButton("Mean ± 5%")
            btn_auto.clicked.connect(lambda: self.apply_levels(mean5=False))
            btn_m5.clicked.connect(lambda: self.apply_levels(mean5=True))
            bar.addWidget(self.p2d_title)
            bar.addStretch(1)
            bar.addWidget(btn_auto)
            bar.addWidget(btn_m5)
            w_lay.addLayout(bar)
            self.plot2d = _make_plot2d()
            self.plot2d.setDefaultColormap(Colormap(name="inferno", normalization="linear"))
            w_lay.addWidget(self.plot2d, 1)
            self.inner_widget = wrap
            lay.addWidget(wrap, 1)
        elif kind == "plot1d":
            self.plot1d = _make_plot1d()
            self.plot1d.setGraphTitle(self.spec["title"])
            self.inner_widget = self.plot1d
            lay.addWidget(self.plot1d, 1)
        elif kind == "kpi":
            box = QWidget(self)
            b_lay = QVBoxLayout(box)
            b_lay.setContentsMargins(8, 4, 8, 4)
            self.kpi_title = QLabel(self.spec["title"])
            self.kpi_title.setStyleSheet("font-size:11px; color:#475569; font-weight:700; border:none;")
            self.kpi_val = QLabel("--")
            self.kpi_val.setStyleSheet("font-size:20px; font-weight:800; color:#0f172a; font-family:Consolas; border:none;")
            b_lay.addWidget(self.kpi_title)
            b_lay.addWidget(self.kpi_val, 1)
            self.inner_widget = box
            lay.addWidget(box, 1)
        else:  # log
            txt = QPlainTextEdit(self)
            txt.setReadOnly(True)
            self.log_box = txt
            self.inner_widget = txt
            lay.addWidget(txt, 1)

        # Bottom-right resize handle (used by non-button containers)
        self.resize_bar = QWidget(self)
        self.resize_bar.setFixedHeight(10)
        rb_lay = QHBoxLayout(self.resize_bar)
        rb_lay.setContentsMargins(0, 0, 2, 0)
        rb_lay.addStretch(1)
        self.grip = QLabel("◢")
        self.grip.setFixedSize(12, 10)
        self.grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.grip.setStyleSheet("font-size:10px; color:#0369a1; border:none; background:transparent;")
        rb_lay.addWidget(self.grip)
        lay.addWidget(self.resize_bar)

        # Compact floating overlays for button items in Design Mode (WYSIWYG size)
        self.btn_del_overlay = QPushButton("×", self)
        self.btn_del_overlay.setFixedSize(16, 16)
        self.btn_del_overlay.setStyleSheet(
            "QPushButton { background:#ffffff; color:#dc2626; border:1px solid #cbd5e1; "
            "border-radius:8px; font-size:11px; font-weight:800; padding:0; }"
            "QPushButton:hover { background:#fee2e2; }"
        )
        self.btn_del_overlay.clicked.connect(lambda: self.remove_requested.emit(self))
        self.btn_del_overlay.hide()

        self.grip_overlay = QLabel("◢", self)
        self.grip_overlay.setFixedSize(12, 12)
        self.grip_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.grip_overlay.setStyleSheet("font-size:10px; color:#ffffff; border:none; background:transparent;")
        self.grip_overlay.hide()
        self._position_button_overlays()

    def _position_button_overlays(self) -> None:
        if hasattr(self, "btn_del_overlay"):
            self.btn_del_overlay.move(max(0, self.width() - 18), 2)
            self.btn_del_overlay.raise_()
        if hasattr(self, "grip_overlay"):
            self.grip_overlay.move(max(0, self.width() - 14), max(0, self.height() - 14))
            self.grip_overlay.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_button_overlays()

    def _button_colors(self) -> tuple[str, str]:
        bind = self.spec.get("bind") or {}
        act = str(bind.get("action", ""))
        if act in ("station_cooler_off", "station_detector_off") or (
            act == "station_custom_power" and bind.get("enabled") is False
        ):
            return "#dc2626", "#b91c1c"
        if act in ("station_cooler_on", "station_detector_on") or (
            act == "station_custom_power" and bind.get("enabled") is True
        ):
            return "#0f766e", "#0d9488"
        if act in ("stop", "capture_stop_preview"):
            return "#475569", "#334155"
        if act in ("capture_start_preview", "capture_acquire_batch"):
            return "#2563eb", "#1d4ed8"
        return "#0369a1", "#0284c7"

    def _apply_chrome(self) -> None:
        is_btn = self.spec.get("kind") == "button"
        if is_btn:
            self.header.setVisible(False)
            self.resize_bar.setVisible(False)
            self.inner_widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._design_mode)
            self.btn_del_overlay.setVisible(self._design_mode)
            self.grip_overlay.setVisible(self._design_mode)
            self.setCursor(Qt.CursorShape.SizeAllCursor if self._design_mode else Qt.CursorShape.ArrowCursor)
            bg, hover = self._button_colors()
            if isinstance(self.inner_widget, QPushButton):
                self.inner_widget.setStyleSheet(
                    f"QPushButton {{ font-weight:700; font-size:12px; background:{bg}; color:#ffffff; "
                    f"border:none; border-radius:5px; padding:4px 8px; }}"
                    f"QPushButton:hover {{ background:{hover}; }}"
                )
            if self._design_mode:
                border_col = "#0369a1" if self._is_selected else "#64748b"
                border_w = "2px" if self._is_selected else "1.5px"
                self.setStyleSheet(f"CanvasItem {{ background:transparent; border:{border_w} dashed {border_col}; border-radius:6px; }}")
            else:
                self.setStyleSheet("CanvasItem { background:transparent; border:none; }")
            self._position_button_overlays()
            return

        self.header.setVisible(self._design_mode)
        self.resize_bar.setVisible(self._design_mode)
        if self._design_mode:
            border_col = "#0369a1" if self._is_selected else "#94a3b8"
            hdr_bg = "#0369a1" if self._is_selected else "#e0f2fe"
            hdr_fg = "#ffffff" if self._is_selected else "#0369a1"
            self.setStyleSheet(f"CanvasItem {{ background:#ffffff; border:2px solid {border_col}; border-radius:6px; }}")
            self.header.setStyleSheet(f"background:{hdr_bg}; border-radius:3px;")
            self.hdr_label.setStyleSheet(f"font-size:11px; font-weight:700; color:{hdr_fg}; border:none; background:transparent;")
        else:
            self.setStyleSheet("CanvasItem { background:#ffffff; border:1.5px solid #cbd5e1; border-radius:6px; }")

    def set_design_mode(self, enabled: bool) -> None:
        self._design_mode = enabled
        self._apply_chrome()

    def set_selected(self, selected: bool) -> None:
        self._is_selected = selected
        self._apply_chrome()

    def sync_from_spec(self) -> None:
        self.setGeometry(self.spec["x"], self.spec["y"], self.spec["w"], self.spec["h"])
        self.hdr_label.setText(f"{self.spec['kind']} · {self.spec['title']}")
        kind = self.spec["kind"]
        if kind == "button" and isinstance(self.inner_widget, QPushButton):
            self.inner_widget.setText(self.spec["title"])
            self._apply_chrome()
        elif kind == "plot2d" and hasattr(self, "p2d_title"):
            self.p2d_title.setText(self.spec["title"])
        elif kind == "plot1d" and hasattr(self, "plot1d"):
            self.plot1d.setGraphTitle(self.spec["title"])
        elif kind == "kpi" and hasattr(self, "kpi_title"):
            self.kpi_title.setText(self.spec["title"])

    def apply_levels(self, *, mean5: bool) -> None:
        if not hasattr(self, "plot2d") or self._last_image is None:
            return
        if mean5:
            m = float(np.mean(self._last_image))
            cm = Colormap(name="inferno", vmin=m * 0.95, vmax=m * 1.05)
        else:
            cm = Colormap(name="inferno", vmin=None, vmax=None)
        self.plot2d.setDefaultColormap(cm)
        self.plot2d.addImage(self._last_image, legend="live_frame", resetzoom=False)

    def update_image(self, img: np.ndarray) -> None:
        if hasattr(self, "plot2d"):
            self._last_image = np.asarray(img)
            self.plot2d.addImage(self._last_image, legend="live_frame", resetzoom=False)

    def mousePressEvent(self, event) -> None:
        if self._design_mode and event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self)
            pos = event.position().toPoint()
            is_btn = self.spec.get("kind") == "button"
            if pos.y() >= self.height() - 16 and pos.x() >= self.width() - 20:
                self._resize_origin = event.globalPosition().toPoint()
                self._start_geo = (self.x(), self.y(), self.width(), self.height())
            elif is_btn or pos.y() <= 26:
                self._drag_origin = event.globalPosition().toPoint()
                self._start_geo = (self.x(), self.y(), self.width(), self.height())
            if (self._drag_origin is not None or self._resize_origin is not None) and self.parentWidget() is not None:
                self._rubber_band = QRubberBand(QRubberBand.Shape.Rectangle, self.parentWidget())
                self._ghost_rect = QRect(*self._start_geo)
                self._rubber_band.setGeometry(self._ghost_rect)
                self._rubber_band.show()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._design_mode and event.buttons() & Qt.MouseButton.LeftButton and self._rubber_band is not None:
            gp = event.globalPosition().toPoint()
            if self._drag_origin is not None:
                dx = gp.x() - self._drag_origin.x()
                dy = gp.y() - self._drag_origin.y()
                nx = _snap(self._start_geo[0] + dx)
                ny = _snap(self._start_geo[1] + dy)
                self._ghost_rect = QRect(nx, ny, self._start_geo[2], self._start_geo[3])
                self._rubber_band.setGeometry(self._ghost_rect)
            elif self._resize_origin is not None:
                dx = gp.x() - self._resize_origin.x()
                dy = gp.y() - self._resize_origin.y()
                nw = max(100, _snap(self._start_geo[2] + dx))
                nh = max(40, _snap(self._start_geo[3] + dy))
                self._ghost_rect = QRect(self._start_geo[0], self._start_geo[1], nw, nh)
                self._rubber_band.setGeometry(self._ghost_rect)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._rubber_band is not None:
            self._rubber_band.hide()
            self._rubber_band.deleteLater()
            self._rubber_band = None
            if self._ghost_rect is not None:
                self.setGeometry(self._ghost_rect)
                self.spec["x"] = self._ghost_rect.x()
                self.spec["y"] = self._ghost_rect.y()
                self.spec["w"] = self._ghost_rect.width()
                self.spec["h"] = self._ghost_rect.height()
                self.geometry_changed.emit(self)
                self._ghost_rect = None
        self._drag_origin = None
        self._resize_origin = None
        super().mouseReleaseEvent(event)


class DesignCanvas(QWidget):
    """Grid canvas hosting freely positioned and resizable CanvasItems."""

    selection_changed = Signal(object)
    geometry_changed = Signal(object)
    action_triggered = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(720, 560)
        self._design_mode = True
        self.items: list[CanvasItem] = []
        self.selected_item: CanvasItem | None = None

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#f1f5f9"))
        if self._design_mode:
            pen = QPen(QColor("#cbd5e1"), 1)
            painter.setPen(pen)
            for x in range(0, self.width(), 20):
                for y in range(0, self.height(), 20):
                    painter.drawPoint(x, y)

    def add_item(self, spec: dict[str, Any]) -> CanvasItem:
        item = CanvasItem(spec, self)
        item.set_design_mode(self._design_mode)
        item.selected.connect(self._on_select)
        item.remove_requested.connect(self.remove_item)
        item.geometry_changed.connect(self.geometry_changed.emit)
        item.action_triggered.connect(self.action_triggered.emit)
        item.show()
        self.items.append(item)
        self._on_select(item)
        return item

    def remove_item(self, item: CanvasItem) -> None:
        if item in self.items:
            self.items.remove(item)
            if self.selected_item is item:
                self.selected_item = None
                self.selection_changed.emit(None)
            item.deleteLater()

    def _on_select(self, target: CanvasItem) -> None:
        self.selected_item = target
        for it in self.items:
            it.set_selected(it is target)
        self.selection_changed.emit(target)

    def set_design_mode(self, enabled: bool) -> None:
        self._design_mode = enabled
        for it in self.items:
            it.set_design_mode(enabled)
        self.update()

    def export_layout(self) -> list[dict[str, Any]]:
        return [
            {
                "id": it.spec["id"],
                "kind": it.spec["kind"],
                "title": it.spec["title"],
                "x": it.x(),
                "y": it.y(),
                "w": it.width(),
                "h": it.height(),
                "bind": dict(it.spec.get("bind") or {}),
            }
            for it in self.items
        ]

    def load_layout(self, specs: list[dict[str, Any]]) -> None:
        for it in list(self.items):
            self.remove_item(it)
        for sp in specs:
            self.add_item(sp)
