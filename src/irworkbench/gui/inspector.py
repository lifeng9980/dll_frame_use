"""Registry-driven PropertyInspector for DesignCanvas items."""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QWidget,
)

from ..runtime import CommandRegistry, ParamSpec
from .design_canvas import CanvasItem


class PropertyInspector(QGroupBox):
    """Dynamically generated property and command/data binding inspector."""

    item_changed = Signal(object)

    def __init__(
        self,
        command_registry: CommandRegistry,
        *,
        on_edit_script: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("选中控件属性与能力绑定", parent)
        self.setFixedWidth(300)
        self._registry = command_registry
        self._on_edit_script = on_edit_script
        self._item: CanvasItem | None = None
        self._syncing = False
        self._param_widgets: dict[str, tuple[ParamSpec, QWidget]] = {}
        self._dirty_params: set[str] = set()

        self._form = QFormLayout(self)
        self.ed_title = QLineEdit()
        self.sp_x = QSpinBox(); self.sp_x.setRange(0, 4000); self.sp_x.setSingleStep(10)
        self.sp_y = QSpinBox(); self.sp_y.setRange(0, 4000); self.sp_y.setSingleStep(10)
        self.sp_w = QSpinBox(); self.sp_w.setRange(80, 4000); self.sp_w.setSingleStep(10)
        self.sp_h = QSpinBox(); self.sp_h.setRange(40, 4000); self.sp_h.setSingleStep(10)

        self.cmb_command = QComboBox()
        self.refresh_commands()

        self.ed_source = QLineEdit()
        self.btn_edit_script = QPushButton("📝 打开脚本编辑器…")
        if self._on_edit_script is not None:
            self.btn_edit_script.clicked.connect(self._on_edit_script)

        self._form.addRow("标题:", self.ed_title)
        self._form.addRow("X:", self.sp_x)
        self._form.addRow("Y:", self.sp_y)
        self._form.addRow("宽 W:", self.sp_w)
        self._form.addRow("高 H:", self.sp_h)
        self._form.addRow("绑定命令:", self.cmb_command)
        self._form.addRow("数据源 ID:", self.ed_source)
        self._form.addRow("Python 脚本:", self.btn_edit_script)

        self._args_container = QWidget(self)
        self._args_form = QFormLayout(self._args_container)
        self._args_form.setContentsMargins(0, 4, 0, 0)
        self._form.addRow(self._args_container)

        self.ed_title.editingFinished.connect(self._apply)
        self.ed_source.editingFinished.connect(self._apply)
        for sp in (self.sp_x, self.sp_y, self.sp_w, self.sp_h):
            sp.valueChanged.connect(self._apply)
        self.cmb_command.currentIndexChanged.connect(self._on_command_changed)
        self.setEnabled(False)

    def refresh_commands(self) -> None:
        current = self.cmb_command.currentData()
        self.cmb_command.blockSignals(True)
        self.cmb_command.clear()
        for spec in self._registry.list_commands():
            self.cmb_command.addItem(f"{spec.title} ({spec.command_id})", spec.command_id)
        if current is not None:
            idx = self.cmb_command.findData(current)
            if idx >= 0:
                self.cmb_command.setCurrentIndex(idx)
        self.cmb_command.blockSignals(False)

    def sync_geometry(self, item: CanvasItem) -> None:
        if item is not self._item:
            return
        self._syncing = True
        try:
            self.sp_x.setValue(item.x())
            self.sp_y.setValue(item.y())
            self.sp_w.setValue(item.width())
            self.sp_h.setValue(item.height())
        finally:
            self._syncing = False

    def set_item(self, item: CanvasItem | None) -> None:
        self._item = item
        self._syncing = True
        try:
            self.setEnabled(item is not None)
            if item is None:
                self._clear_param_editors()
                return
            self.refresh_commands()
            self.ed_title.setText(item.spec["title"])
            self.sp_x.setValue(item.x())
            self.sp_y.setValue(item.y())
            self.sp_w.setValue(item.width())
            self.sp_h.setValue(item.height())

            kind = item.spec["kind"]
            bind = item.spec.get("bind") or {}
            is_btn = kind == "button"
            is_src = kind in ("plot2d", "kpi")
            self.cmb_command.setVisible(is_btn)
            self._args_container.setVisible(is_btn)
            self.ed_source.setVisible(is_src)

            if is_btn:
                cmd_id = str(bind.get("command") or "")
                idx = self.cmb_command.findData(cmd_id)
                if idx >= 0:
                    self.cmb_command.setCurrentIndex(idx)
                else:
                    cmd_id = str(self.cmb_command.currentData() or "")
                self._rebuild_param_editors(cmd_id, dict(bind.get("args") or {}))
                self.btn_edit_script.setVisible(cmd_id == "python.script")
            else:
                self._clear_param_editors()
                self.btn_edit_script.setVisible(False)
                if is_src:
                    self.ed_source.setText(str(bind.get("source") or ""))
        finally:
            self._syncing = False

    def _clear_param_editors(self) -> None:
        self._param_widgets.clear()
        self._dirty_params.clear()
        while self._args_form.rowCount() > 0:
            self._args_form.removeRow(0)

    def _on_param_edited(self, name: str) -> None:
        if not self._syncing:
            self._dirty_params.add(name)
        self._apply()

    def _rebuild_param_editors(self, cmd_id: str, args: dict[str, Any]) -> None:
        self._clear_param_editors()
        if not cmd_id:
            return
        try:
            spec = self._registry.get(cmd_id)
        except Exception:
            return
        for p in spec.params:
            val = args.get(p.name, p.default)
            w: QWidget
            if p.choices:
                cb = QComboBox()
                for c in p.choices:
                    cb.addItem(str(c), c)
                idx = cb.findData(val)
                if idx >= 0:
                    cb.setCurrentIndex(idx)
                cb.currentIndexChanged.connect(lambda _i=0, n=p.name: self._on_param_edited(n))
                w = cb
            elif p.type == "bool":
                chk = QCheckBox()
                chk.setChecked(bool(val))
                chk.toggled.connect(lambda _v=False, n=p.name: self._on_param_edited(n))
                w = chk
            elif p.type == "int":
                sp = QSpinBox()
                sp.setRange(-1_000_000_000, 1_000_000_000)
                sp.setValue(int(val) if val is not None else 0)
                sp.valueChanged.connect(lambda _v=0, n=p.name: self._on_param_edited(n))
                w = sp
            elif p.type == "float":
                dsp = QDoubleSpinBox()
                dsp.setRange(-1e9, 1e9)
                dsp.setDecimals(6)
                dsp.setValue(float(val) if val is not None else 0.0)
                dsp.valueChanged.connect(lambda _v=0.0, n=p.name: self._on_param_edited(n))
                w = dsp
            else:
                le = QLineEdit("" if val is None else str(val))
                le.editingFinished.connect(lambda n=p.name: self._on_param_edited(n))
                w = le
            label = f"{p.name} ({p.unit}):" if p.unit else f"{p.name}:"
            self._args_form.addRow(label, w)
            self._param_widgets[p.name] = (p, w)

    def _read_param_args(self, existing_args: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = dict(existing_args or {})
        for name, (p, w) in self._param_widgets.items():
            if name not in self._dirty_params and name in out:
                continue
            if isinstance(w, QComboBox):
                out[name] = w.currentData()
            elif isinstance(w, QCheckBox):
                out[name] = w.isChecked()
            elif isinstance(w, (QSpinBox, QDoubleSpinBox)):
                out[name] = w.value()
            elif isinstance(w, QLineEdit):
                out[name] = w.text()
        return out

    def _on_command_changed(self) -> None:
        if self._syncing or self._item is None or self._item.spec["kind"] != "button":
            return
        cmd_id = str(self.cmb_command.currentData() or "")
        self._syncing = True
        try:
            self._rebuild_param_editors(cmd_id, {})
            self.btn_edit_script.setVisible(cmd_id == "python.script")
        finally:
            self._syncing = False
        self._apply(command_switched=True)

    def _apply(self, *, command_switched: bool = False) -> None:
        if self._syncing or self._item is None:
            return
        item = self._item
        item.spec["title"] = self.ed_title.text()
        item.spec["x"], item.spec["y"] = self.sp_x.value(), self.sp_y.value()
        item.spec["w"], item.spec["h"] = self.sp_w.value(), self.sp_h.value()
        kind = item.spec["kind"]
        if kind == "button":
            cmd_id = str(self.cmb_command.currentData() or "")
            existing = {} if command_switched else dict((item.spec.get("bind") or {}).get("args") or {})
            if command_switched:
                self._dirty_params.update(self._param_widgets.keys())
            item.spec["bind"] = {"command": cmd_id, "args": self._read_param_args(existing)}
        elif kind in ("plot2d", "kpi"):
            bind = dict(item.spec.get("bind") or {})
            bind["source"] = self.ed_source.text().strip()
            item.spec["bind"] = bind
        item.sync_from_spec()
        self.item_changed.emit(item)
