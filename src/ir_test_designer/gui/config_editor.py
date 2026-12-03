"""Project configuration editors: Resources, Parameters, and DUT Profile."""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import ParamSpec, ProjectSpec, ResourceSpec, new_id
from ir_test_designer.core.validation import find_references


class ConfigEditor(QWidget):
    """Editor for station resources, project parameters, and DUT profile."""

    config_modified = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project: ProjectSpec | None = None
        self._syncing = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        self.tabs = QTabWidget(self)
        lay.addWidget(self.tabs, 1)

        # Resources tab
        res_tab = QWidget(self)
        res_lay = QVBoxLayout(res_tab)
        res_bar = QHBoxLayout()
        self.btn_add_res = QPushButton("+ 添加资源", res_tab)
        self.btn_del_res = QPushButton("删除选中资源", res_tab)
        res_bar.addWidget(self.btn_add_res)
        res_bar.addWidget(self.btn_del_res)
        res_bar.addStretch(1)
        res_lay.addLayout(res_bar)
        self.tbl_res = QTableWidget(0, 4, res_tab)
        self.tbl_res.setHorizontalHeaderLabels(["资源 ID", "名称", "类型 (kind)", "业务角色 (role)"])
        self.tbl_res.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        res_lay.addWidget(self.tbl_res, 1)
        self.tabs.addTab(res_tab, "工位资源")

        # Parameters tab
        prm_tab = QWidget(self)
        prm_lay = QVBoxLayout(prm_tab)
        prm_bar = QHBoxLayout()
        self.btn_add_prm = QPushButton("+ 添加参数", prm_tab)
        self.btn_del_prm = QPushButton("删除选中参数", prm_tab)
        prm_bar.addWidget(self.btn_add_prm)
        prm_bar.addWidget(self.btn_del_prm)
        prm_bar.addStretch(1)
        prm_lay.addLayout(prm_bar)
        self.tbl_prm = QTableWidget(0, 5, prm_tab)
        self.tbl_prm.setHorizontalHeaderLabels(["参数 ID", "名称", "类型", "默认值", "单位"])
        self.tbl_prm.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        prm_lay.addWidget(self.tbl_prm, 1)
        self.tabs.addTab(prm_tab, "工程参数")

        # DUT Profile tab
        dut_tab = QWidget(self)
        dut_form = QFormLayout(dut_tab)
        self.ed_dut_name = QLineEdit(dut_tab)
        self.ed_dut_detector = QLineEdit(dut_tab)
        self.ed_dut_config = QLineEdit(dut_tab)
        dut_form.addRow("Profile 名称:", self.ed_dut_name)
        dut_form.addRow("探测器型号:", self.ed_dut_detector)
        dut_form.addRow("配置文件路径:", self.ed_dut_config)
        self.tabs.addTab(dut_tab, "DUT 配置")

        self.btn_add_res.clicked.connect(self._add_resource)
        self.btn_del_res.clicked.connect(self._delete_resource)
        self.tbl_res.itemChanged.connect(self._on_res_edited)

        self.btn_add_prm.clicked.connect(self._add_param)
        self.btn_del_prm.clicked.connect(self._delete_param)
        self.tbl_prm.itemChanged.connect(self._on_prm_edited)

        self.ed_dut_name.editingFinished.connect(self._on_dut_edited)
        self.ed_dut_detector.editingFinished.connect(self._on_dut_edited)
        self.ed_dut_config.editingFinished.connect(self._on_dut_edited)

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        self.refresh()

    def select_tab(self, index: int) -> None:
        self.tabs.setCurrentIndex(index)

    def refresh(self) -> None:
        self._syncing = True
        self.tbl_res.setRowCount(0)
        self.tbl_prm.setRowCount(0)
        if self._project is not None:
            for r in self._project.resources:
                row = self.tbl_res.rowCount()
                self.tbl_res.insertRow(row)
                self.tbl_res.setItem(row, 0, QTableWidgetItem(r.id))
                self.tbl_res.setItem(row, 1, QTableWidgetItem(r.name))
                self.tbl_res.setItem(row, 2, QTableWidgetItem(r.kind))
                self.tbl_res.setItem(row, 3, QTableWidgetItem(r.role))
            for p in self._project.parameters:
                row = self.tbl_prm.rowCount()
                self.tbl_prm.insertRow(row)
                self.tbl_prm.setItem(row, 0, QTableWidgetItem(p.id))
                self.tbl_prm.setItem(row, 1, QTableWidgetItem(p.name))
                self.tbl_prm.setItem(row, 2, QTableWidgetItem(p.type))
                self.tbl_prm.setItem(row, 3, QTableWidgetItem(str(p.default)))
                self.tbl_prm.setItem(row, 4, QTableWidgetItem(p.unit))
            self.ed_dut_name.setText(self._project.dut_profile.name)
            self.ed_dut_detector.setText(self._project.dut_profile.detector)
            self.ed_dut_config.setText(self._project.dut_profile.config_path)
        self._syncing = False

    def _add_resource(self) -> None:
        if self._project is None:
            return
        self._project.resources.append(ResourceSpec(id=new_id("res"), name="新资源", kind="power_supply", role=""))
        self.refresh()
        self.config_modified.emit()

    def _delete_resource(self) -> None:
        if self._project is None:
            return
        row = self.tbl_res.currentRow()
        if not (0 <= row < len(self._project.resources)):
            return
        res = self._project.resources[row]
        refs = find_references(self._project, "resource", res.id)
        if refs:
            QMessageBox.warning(self, "无法删除", "该资源仍被以下位置引用:\n" + "\n".join(r[2] for r in refs))
            return
        self._project.resources.pop(row)
        self.refresh()
        self.config_modified.emit()

    def _on_res_edited(self, item: QTableWidgetItem) -> None:
        if self._syncing or self._project is None:
            return
        row = item.row()
        if not (0 <= row < len(self._project.resources)):
            return
        res = self._project.resources[row]
        col = item.column()
        txt = item.text().strip()
        if col == 0 and txt:
            res.id = txt
        elif col == 1:
            res.name = txt
        elif col == 2:
            res.kind = txt
        elif col == 3:
            res.role = txt
        self.config_modified.emit()

    def _add_param(self) -> None:
        if self._project is None:
            return
        self._project.parameters.append(ParamSpec(id=new_id("prm"), name="new_param", type="float", default=0.0))
        self.refresh()
        self.config_modified.emit()

    def _delete_param(self) -> None:
        if self._project is None:
            return
        row = self.tbl_prm.currentRow()
        if not (0 <= row < len(self._project.parameters)):
            return
        prm = self._project.parameters[row]
        refs = find_references(self._project, "parameter", prm.id)
        if refs:
            QMessageBox.warning(self, "无法删除", "该参数仍被以下位置引用:\n" + "\n".join(r[2] for r in refs))
            return
        self._project.parameters.pop(row)
        self.refresh()
        self.config_modified.emit()

    def _on_prm_edited(self, item: QTableWidgetItem) -> None:
        if self._syncing or self._project is None:
            return
        row = item.row()
        if not (0 <= row < len(self._project.parameters)):
            return
        prm = self._project.parameters[row]
        col = item.column()
        txt = item.text().strip()
        if col == 0 and txt:
            prm.id = txt
        elif col == 1:
            prm.name = txt
        elif col == 2:
            prm.type = txt
        elif col == 3:
            prm.default = txt
        elif col == 4:
            prm.unit = txt
        self.config_modified.emit()

    def _on_dut_edited(self) -> None:
        if self._syncing or self._project is None:
            return
        self._project.dut_profile.name = self.ed_dut_name.text().strip()
        self._project.dut_profile.detector = self.ed_dut_detector.text().strip()
        self._project.dut_profile.config_path = self.ed_dut_config.text().strip()
        self.config_modified.emit()
