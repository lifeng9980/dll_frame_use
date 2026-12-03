"""Shared PySide6/silx widget rendering factory for Designer and Runner."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import WidgetSpec


def create_widget_instance(spec: WidgetSpec, parent: QWidget, *, design_mode: bool = True) -> QWidget:
    """Instantiate a PySide6 (or lazy silx) widget for a WidgetSpec."""
    kind = spec.kind
    title = spec.title or kind
    if kind == "group_box":
        gb = QGroupBox(title, parent)
        gb.setStyleSheet(
            "QGroupBox { border: 1px solid #94a3b8; border-radius: 6px; margin-top: 8px; padding-top: 8px; font-weight: 600; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }"
        )
        return gb
    if kind == "button":
        w = QPushButton(title, parent)
        w.setStyleSheet("background:#2563eb; color:white; border-radius:4px; font-weight:600;")
        return w
    if kind == "number_input":
        w = QSpinBox(parent)
        props = spec.props or {}
        w.setRange(int(props.get("min_val", -1_000_000)), int(props.get("max_val", 1_000_000)))
        w.setSingleStep(max(1, int(props.get("step", 1))))
        w.setValue(int(props.get("value", 0)))
        return w
    if kind == "text_input":
        w = QLineEdit(parent)
        w.setPlaceholderText(title)
        return w
    if kind == "combo":
        w = QComboBox(parent)
        raw_items = (spec.props or {}).get("items") or ["选项 1", "选项 2"]
        if isinstance(raw_items, str):
            items = [s.strip() for s in raw_items.split(",") if s.strip()]
        else:
            items = [str(x) for x in raw_items]
        w.addItems(items or ["选项 1", "选项 2"])
        return w
    if kind == "checkbox":
        return QCheckBox(title, parent)
    if kind == "status_led":
        lbl = QLabel(f"● {title}", parent)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet(
            "background:#ecfdf5; color:#047857; border:1px solid #6ee7b7; border-radius:4px; font-weight:600;"
        )
        return lbl
    if kind == "kpi":
        box = QFrame(parent)
        box.setStyleSheet("background:#f8fafc; border:1px solid #cbd5e1; border-radius:6px;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 6, 8, 6)
        t = QLabel(title, box)
        t.setStyleSheet("color:#64748b; font-size:9pt; border:none;")
        v = QLabel("--", box)
        v.setStyleSheet("color:#0f172a; font-size:12pt; font-weight:700; border:none;")
        lay.addWidget(t)
        lay.addWidget(v)
        return box
    if kind == "log":
        te = QPlainTextEdit(parent)
        te.setReadOnly(True)
        te.setPlaceholderText(title)
        return te
    if kind in ("plot1d", "plot2d"):
        if not design_mode:
            try:
                if kind == "plot1d":
                    from silx.gui.plot import Plot1D

                    return Plot1D(parent, backend="matplotlib")
                from silx.gui.plot import Plot2D

                return Plot2D(parent, backend="matplotlib")
            except Exception:
                pass
        src = str((spec.bind or {}).get("source") or "未绑定数据源")
        tag = "一维曲线 Plot1D" if kind == "plot1d" else "二维图像 Plot2D"
        lbl = QLabel(f"[{tag}]\n{title}\n数据源: {src}", parent)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet("background:#0f172a; color:#cbd5e1; border:1px solid #334155; border-radius:4px;")
        return lbl
    return QLabel(title, parent)
