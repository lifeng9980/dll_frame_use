"""Station resource configuration dialog for the runner window (PySide6).

The operator must never have to hand-edit ``station.local.json`` to swap a COM port, pick a
VISA DMM, choose the FX3 index, point at a detector ``.jsonc`` or set a blackbody TCP
endpoint. This dialog enumerates the local resources, pre-fills the *live* station values,
and returns either a session-only override set or an atomically written
``station.local.json`` that the runner then loads.

Design rules:

* the enumeration helpers are plain functions (no Qt) so they can be unit-tested and every
  optional dependency (``pyserial`` / ``pyvisa``) degrades to "no entries" instead of
  raising or probing hardware;
* opening the dialog never opens a serial port, a VISA session or the FX3 camera;
* the dialog itself decides nothing about hardware safety — it only produces
  :data:`ir_test_runner.direct_hardware.STATION_OVERRIDE_KEYS` values, which
  :meth:`DirectHardwareSession.apply_station_overrides` merges into the live station
  (never a power setpoint, never a tracked repository file).
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_runner.direct_hardware import (
    STATION_FILE_NAME,
    is_valid_station_document,
    load_station_document,
    merge_station_overrides,
)

__all__ = [
    "DIALOG_OBJECT_NAME",
    "DIALOG_TITLE",
    "FX3_DEFAULT_DEVICES",
    "MANUAL_POWER_WARNING",
    "StationConfigDialog",
    "default_station_file",
    "enumerate_local_resources",
    "write_station_document",
]

#: ``objectName`` of the dialog (stable hook for the offscreen GUI tests / tooling).
DIALOG_OBJECT_NAME = "StationConfigDialog"
DIALOG_TITLE = "工位资源配置"

#: Candidate FX3 device indexes offered when no enumeration backend is available.
FX3_DEFAULT_DEVICES: tuple[str, ...] = ("0", "1")

#: Explicit warning shown once the operator acknowledges a purely manual supply.
MANUAL_POWER_WARNING = "仅适用于无程控电源的纯手动直流供电场景，请确保硬件已上电"

#: Dialog field object names (also the override keys where they map 1:1).
FIELD_DETECTOR_PORT = "detector_port"
FIELD_DETECTOR_PROFILE = "detector_profile"
FIELD_MANUAL_POWER = "manual_power_confirmed"
FIELD_DMM_RESOURCE = "dmm_resource"
FIELD_FX3_DEVICE = "fx3_device"
FIELD_BLACKBODY_HOST = "blackbody_host"
FIELD_BLACKBODY_PORT = "blackbody_port"


# --------------------------------------------------------------------- enumeration
def _enumerate_com_ports() -> list[str]:
    """Local COM ports via ``pyserial`` (``[]`` when the package is not installed)."""
    try:  # pragma: no cover - depends on the host packages
        from serial.tools import list_ports  # type: ignore
    except Exception:
        return []
    try:
        ports = {str(info.device).strip() for info in list_ports.comports() if info.device}
    except Exception:  # pragma: no cover - a broken driver enumeration never crashes the UI
        return []
    return sorted(port for port in ports if port)


def _enumerate_visa_resources() -> list[str]:
    """VISA resources via ``pyvisa`` (``[]`` when unavailable; the session is always closed)."""
    try:  # pragma: no cover - depends on the host packages
        import pyvisa  # type: ignore
    except Exception:
        return []
    manager: Any = None
    try:
        manager = pyvisa.ResourceManager()
        resources = [str(item).strip() for item in manager.list_resources()]
    except Exception:  # pragma: no cover - VISA runtime missing / no backend
        return []
    finally:
        closer = getattr(manager, "close", None)
        if callable(closer):
            try:  # pragma: no cover - defensive
                closer()
            except Exception:
                pass
    return [resource for resource in resources if resource]


def _enumerate_fx3_devices() -> list[str]:
    """Candidate FX3 indexes; never opens the camera (that would steal it from the station)."""
    return list(FX3_DEFAULT_DEVICES)


def enumerate_local_resources() -> dict[str, list[str]]:
    """Enumerate the local candidate resources for the station dialog.

    Returns ``{"com_ports": [...], "visa_resources": [...], "fx3_devices": [...]}``. Every
    optional backend degrades to an empty (or default) list — this function never raises and
    never opens a device.
    """
    return {
        "com_ports": _enumerate_com_ports(),
        "visa_resources": _enumerate_visa_resources(),
        "fx3_devices": _enumerate_fx3_devices(),
    }


# --------------------------------------------------------------------- persistence
def default_station_file(
    station_path: Path | str | None = None, *, cwd: Path | str | None = None
) -> Path:
    """Default ``station.local.json`` target for the "save locally" action.

    * an already-local ``station.local.json`` is updated in place;
    * a tracked station profile is **never** overwritten: the sibling ``config/`` folder of
      its directory gets the local override file instead;
    * with no station at all the working directory's ``config/`` folder is used.

    ``station.local.json`` is git-ignored in this repository, so saving never touches a
    tracked file.
    """
    if station_path is not None and str(station_path).strip():
        path = Path(station_path)
        if path.name == STATION_FILE_NAME:
            return path
        return path.parent / "config" / STATION_FILE_NAME
    base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    return base / "config" / STATION_FILE_NAME


def write_station_document(path: Path | str, document: Mapping[str, Any]) -> Path:
    """Atomically write a station document (same-folder temp file + ``os.replace``)."""
    target = Path(path)
    payload = dict(document or {})
    if not is_valid_station_document(payload):
        raise ValueError("工位配置缺少 devices / power / detector / capture 等字段")
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f"{target.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:  # pragma: no cover - the temp file is already gone
            pass
        raise
    return target


# --------------------------------------------------------------------------- dialog
class StationConfigDialog(QDialog):
    """Enumerate / edit every station resource, then apply in-session or save locally.

    Usage from the runner::

        dialog = StationConfigDialog(
            session.station_config_snapshot(),
            station_document=session.station,
            station_path=session.station_path,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if dialog.apply_only:
                session.apply_station_overrides(dialog.overrides())
            else:
                self.set_station_path(dialog.saved_path)
    """

    def __init__(
        self,
        snapshot: Mapping[str, Any] | None = None,
        *,
        station_document: Mapping[str, Any] | None = None,
        station_path: Path | str | None = None,
        enumerator: Callable[[], Mapping[str, Any]] | None = None,
        save_path: Path | str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName(DIALOG_OBJECT_NAME)
        self.setWindowTitle(DIALOG_TITLE)
        self.setModal(True)
        self.resize(860, 820)

        self._snapshot: dict[str, Any] = dict(snapshot or {})
        self._station_document: dict[str, Any] | None = (
            copy.deepcopy(dict(station_document)) if station_document is not None else None
        )
        self._station_path: Path | None = (
            Path(station_path) if station_path is not None and str(station_path).strip() else None
        )
        self._enumerator = enumerator or enumerate_local_resources
        self._save_path: Path = (
            Path(save_path)
            if save_path is not None
            else default_station_file(self._station_path)
        )

        #: ``True`` when the operator chose "仅应用到当前会话" (nothing was written).
        self.apply_only = False
        #: Where :meth:`save_local` wrote the document (``None`` until a save happened).
        self.saved_path: Path | None = None
        self._resources: dict[str, list[str]] = {
            "com_ports": [],
            "visa_resources": [],
            "fx3_devices": list(FX3_DEFAULT_DEVICES),
        }
        self._power_device_extras: dict[str, dict[str, Any]] = {}
        self._power_device_selected_row = -1

        self._build_ui()
        self.refresh_resources()
        self.load_snapshot(self._snapshot)

    # -- construction ------------------------------------------------------
    def _combo(self, object_name: str) -> QComboBox:
        combo = QComboBox(self)
        combo.setObjectName(object_name)
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        return combo

    @staticmethod
    def _channel_row(combo: QComboBox, channel: QSpinBox, parent: QWidget) -> QWidget:
        holder = QWidget(parent)
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(combo, 1)
        row.addWidget(QLabel("通道", holder))
        row.addWidget(channel)
        return holder

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(8)
        hint = QLabel("枚举本机资源后填写工位配置；留空表示不使用该设备。", self)
        hint.setWordWrap(True)
        self.refresh_btn = QPushButton("刷新资源", self)
        self.refresh_btn.setObjectName("refreshBtn")
        self.refresh_btn.setToolTip("重新枚举本机 COM / VISA / FX3 资源（不会打开任何设备）")
        self.refresh_btn.clicked.connect(self.refresh_resources)
        header.addWidget(hint, 1)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("stationConfigScrollArea")
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        # 1) detector serial + profile
        detector_box = QGroupBox("探测器", self)
        detector_form = QFormLayout(detector_box)
        detector_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.detector_port_combo = self._combo(FIELD_DETECTOR_PORT)
        self.detector_port_combo.setToolTip("探测器调试串口（CC 指令走该 COM 口）")
        detector_form.addRow("探测器串口", self.detector_port_combo)

        profile_row = QHBoxLayout()
        profile_row.setSpacing(6)
        self.detector_profile_edit = QLineEdit(self)
        self.detector_profile_edit.setObjectName(FIELD_DETECTOR_PROFILE)
        self.detector_profile_edit.setPlaceholderText("例如 config/tc002a.profile.jsonc（留空表示不加载）")
        self.detector_profile_browse = QPushButton("浏览…", self)
        self.detector_profile_browse.setObjectName("detector_profile_browse")
        self.detector_profile_browse.clicked.connect(self._on_browse_profile)
        profile_row.addWidget(self.detector_profile_edit, 1)
        profile_row.addWidget(self.detector_profile_browse)
        profile_holder = QWidget(detector_box)
        profile_holder.setLayout(profile_row)
        profile_row.setContentsMargins(0, 0, 0, 0)
        detector_form.addRow("探测器配置 (.jsonc)", profile_holder)
        body.addWidget(detector_box)

        # 2) Any number of power devices, mapped to logical roles independently.
        power_box = QGroupBox("电源设备与用途映射", self)
        power_layout = QVBoxLayout(power_box)
        power_layout.addWidget(QLabel("添加任意组合的 IT6332A、UDP6730、DP100，再分别映射到探测器或制冷机。连接 JSON 按驱动契约填写。", power_box))
        self.power_devices_table = QTableWidget(0, 2, power_box)
        self.power_devices_table.setObjectName("powerDevicesTable")
        self.power_devices_table.setHorizontalHeaderLabels(["设备 ID", "型号"])
        self.power_devices_table.horizontalHeader().setStretchLastSection(True)
        self.power_devices_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.power_devices_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        power_layout.addWidget(self.power_devices_table)
        device_buttons = QHBoxLayout()
        self.add_power_device_btn = QPushButton("添加电源设备", power_box)
        self.add_power_device_btn.setObjectName("addPowerDeviceBtn")
        self.remove_power_device_btn = QPushButton("移除所选设备", power_box)
        self.remove_power_device_btn.setObjectName("removePowerDeviceBtn")
        device_buttons.addWidget(self.add_power_device_btn)
        device_buttons.addWidget(self.remove_power_device_btn)
        device_buttons.addStretch(1)
        power_layout.addLayout(device_buttons)
        power_layout.addWidget(QLabel("所选设备连接参数（JSON）", power_box))
        self.power_connection_edit = QPlainTextEdit(power_box)
        self.power_connection_edit.setObjectName("powerConnectionJson")
        self.power_connection_edit.setPlaceholderText(
            '{"visa": "USB0::...::INSTR"} 或 {"host": "192.168.1.10", "port": 502}'
        )
        self.power_connection_edit.setToolTip(
            'IT6332A 常用 {"visa":"..."}；UDP6730 常用 {"host":"...","port":502}；'
            'DP100 必须包含 driver_path、driver_id、driver_config（dll_path、serial、timeout_ms）。'
            "完整字段以 docs/fpa-v2-operations-guide.md 的电源能力矩阵为准。"
        )
        self.power_connection_edit.setMaximumHeight(88)
        power_layout.addWidget(self.power_connection_edit)
        role_form = QFormLayout()
        self.detector_power_device_combo = self._combo("detectorPowerDevice")
        self.detector_power_device_combo.setEditable(False)
        self.detector_power_channel = QSpinBox(power_box)
        self.detector_power_channel.setObjectName("detectorPowerChannel")
        self.detector_power_channel.setRange(1, 3)
        role_form.addRow(
            "探测器供电",
            self._channel_row(self.detector_power_device_combo, self.detector_power_channel, power_box),
        )
        self.cooler_power_device_combo = self._combo("coolerPowerDevice")
        self.cooler_power_device_combo.setEditable(False)
        self.cooler_power_channel = QSpinBox(power_box)
        self.cooler_power_channel.setObjectName("coolerPowerChannel")
        self.cooler_power_channel.setRange(1, 3)
        role_form.addRow(
            "制冷机供电",
            self._channel_row(self.cooler_power_device_combo, self.cooler_power_channel, power_box),
        )
        power_layout.addLayout(role_form)
        self.power_devices_table.currentCellChanged.connect(self._on_power_device_selected)
        self.power_devices_table.cellChanged.connect(lambda *_args: self._refresh_power_role_options())
        self.add_power_device_btn.clicked.connect(self._add_power_device)
        self.remove_power_device_btn.clicked.connect(self._remove_power_device)

        self.manual_power_check = QCheckBox("无程控电源：人工确认探测器已手动上电", power_box)
        self.manual_power_check.setObjectName(FIELD_MANUAL_POWER)
        self.manual_power_check.setToolTip(MANUAL_POWER_WARNING)
        self.manual_power_check.toggled.connect(self._on_manual_power_toggled)
        power_layout.addWidget(self.manual_power_check)
        self.manual_power_warning = QLabel(MANUAL_POWER_WARNING, power_box)
        self.manual_power_warning.setObjectName("manual_power_warning")
        self.manual_power_warning.setWordWrap(True)
        self.manual_power_warning.setStyleSheet("color:#B45309;")
        self.manual_power_warning.setVisible(False)
        power_layout.addWidget(self.manual_power_warning)
        body.addWidget(power_box)

        # 3) DMM
        dmm_box = QGroupBox("万用表 DMM6500", self)
        dmm_form = QFormLayout(dmm_box)
        dmm_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.dmm_resource_combo = self._combo(FIELD_DMM_RESOURCE)
        self.dmm_resource_combo.setToolTip("VISA 资源名（留空表示不连接 DMM）")
        dmm_form.addRow("VISA 资源", self.dmm_resource_combo)
        body.addWidget(dmm_box)

        # 4) FX3
        fx3_box = QGroupBox("采集卡 FX3 USB", self)
        fx3_form = QFormLayout(fx3_box)
        fx3_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.fx3_device_combo = self._combo(FIELD_FX3_DEVICE)
        self.fx3_device_combo.setToolTip("FX3 设备索引（留空表示不启用实时采集）")
        fx3_form.addRow("FX3 设备", self.fx3_device_combo)
        body.addWidget(fx3_box)

        # 5) blackbody TCP (optional)
        blackbody_box = QGroupBox("黑体 TCP（可选）", self)
        blackbody_form = QFormLayout(blackbody_box)
        blackbody_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.blackbody_host_edit = QLineEdit(self)
        self.blackbody_host_edit.setObjectName(FIELD_BLACKBODY_HOST)
        self.blackbody_host_edit.setPlaceholderText("例如 192.168.1.50（留空表示不连黑体）")
        blackbody_form.addRow("黑体 IP", self.blackbody_host_edit)
        self.blackbody_port_edit = QLineEdit(self)
        self.blackbody_port_edit.setObjectName(FIELD_BLACKBODY_PORT)
        self.blackbody_port_edit.setPlaceholderText("例如 5000")
        blackbody_form.addRow("黑体端口", self.blackbody_port_edit)
        body.addWidget(blackbody_box)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("station_config_status")
        self.status_label.setWordWrap(True)
        body.addWidget(self.status_label)
        body.addStretch(1)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.apply_only_btn = QPushButton("仅应用到当前会话", self)
        self.apply_only_btn.setObjectName("applyOnlyBtn")
        self.apply_only_btn.setToolTip("立即生效，但不写入 station.local.json（重启后恢复）")
        self.apply_only_btn.clicked.connect(self._on_apply_only_clicked)
        self.save_btn = QPushButton("保存到本地 station.local.json 并应用", self)
        self.save_btn.setObjectName("saveBtn")
        self.save_btn.setToolTip(f"原子写入 {self._save_path}（本机忽略文件）并应用到当前会话")
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setObjectName("cancelBtn")
        self.cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(self.apply_only_btn)
        buttons.addWidget(self.save_btn)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_btn)
        root.addLayout(buttons)

    # -- resources ---------------------------------------------------------
    def refresh_resources(self) -> dict[str, list[str]]:
        """Re-enumerate local resources and refill every list, keeping the typed values."""
        try:
            resources = dict(self._enumerator() or {})
        except Exception as exc:  # pragma: no cover - a broken backend must not crash the UI
            self.status_label.setText(f"资源枚举失败：{exc}")
            resources = {}
        for key in ("com_ports", "visa_resources", "fx3_devices"):
            values = resources.get(key)
            if isinstance(values, (list, tuple)):
                cleaned = [str(item).strip() for item in values if str(item).strip()]
            else:
                cleaned = []
            if cleaned:
                self._resources[key] = cleaned
            elif key == "fx3_devices":
                self._resources[key] = list(FX3_DEFAULT_DEVICES)
        self._fill_combo(self.detector_port_combo, self._resources["com_ports"])
        self._fill_combo(self.dmm_resource_combo, self._resources["visa_resources"])
        self._fill_combo(self.fx3_device_combo, self._resources["fx3_devices"])
        com_count = len(self._resources["com_ports"])
        visa_count = len(self._resources["visa_resources"])
        self.status_label.setText(
            f"已枚举 {com_count} 个串口 / {visa_count} 个 VISA 资源 / "
            f"{len(self._resources['fx3_devices'])} 个 FX3 索引"
        )
        return dict(self._resources)

    @staticmethod
    def _fill_combo(combo: QComboBox, values: list[str]) -> None:
        """Refill one editable combo without losing the text the operator already typed."""
        current = combo.currentText().strip()
        previous = combo.blockSignals(True)
        try:
            combo.clear()
            if values:
                combo.addItems(values)
            if current:
                # Preserve (and re-select) an existing/typed value that is not enumerated.
                if current not in values:
                    combo.insertItem(0, current)
                combo.setCurrentText(current)
            elif values:
                combo.setCurrentIndex(0)
        finally:
            combo.blockSignals(previous)

    # -- values ------------------------------------------------------------
    def load_snapshot(self, snapshot: Mapping[str, Any] | None) -> None:
        """Pre-fill every field from a ``station_config_snapshot()`` mapping."""
        data = dict(snapshot or {})
        self.detector_port_combo.setCurrentText(str(data.get(FIELD_DETECTOR_PORT) or ""))
        self.detector_profile_edit.setText(str(data.get(FIELD_DETECTOR_PROFILE) or ""))
        self._load_power_configuration(data)
        self.dmm_resource_combo.setCurrentText(str(data.get(FIELD_DMM_RESOURCE) or ""))
        self.fx3_device_combo.setCurrentText(str(data.get(FIELD_FX3_DEVICE) or ""))
        self.blackbody_host_edit.setText(str(data.get(FIELD_BLACKBODY_HOST) or ""))
        self.blackbody_port_edit.setText(str(data.get(FIELD_BLACKBODY_PORT) or ""))
        previous = self.manual_power_check.blockSignals(True)
        try:
            self.manual_power_check.setChecked(bool(data.get(FIELD_MANUAL_POWER)))
        finally:
            self.manual_power_check.blockSignals(previous)
        self._on_manual_power_toggled(self.manual_power_check.isChecked())
        self._snapshot = data

    def overrides(self) -> dict[str, Any]:
        """Every edited value, keyed like :data:`STATION_OVERRIDE_KEYS` (empty = clear)."""
        power_devices, power_roles = self._power_configuration_overrides()
        return {
            FIELD_DETECTOR_PORT: self.detector_port_combo.currentText().strip(),
            FIELD_DETECTOR_PROFILE: self.detector_profile_edit.text().strip(),
            "power_devices": power_devices,
            "power_roles": power_roles,
            FIELD_MANUAL_POWER: bool(self.manual_power_check.isChecked()),
            FIELD_DMM_RESOURCE: self.dmm_resource_combo.currentText().strip(),
            FIELD_FX3_DEVICE: self.fx3_device_combo.currentText().strip(),
            FIELD_BLACKBODY_HOST: self.blackbody_host_edit.text().strip(),
            FIELD_BLACKBODY_PORT: self.blackbody_port_edit.text().strip(),
        }

    def base_document(self) -> dict[str, Any]:
        """Station document the overrides are merged into (live copy, else the saved file)."""
        if self._station_document is not None:
            return copy.deepcopy(self._station_document)
        if self._station_path is not None and self._station_path.is_file():
            try:
                return load_station_document(self._station_path)
            except Exception as exc:  # pragma: no cover - a broken file must not block apply
                self.status_label.setText(f"读取现有工位配置失败，将按当前会话生成：{exc}")
        return merge_station_overrides({}, self._snapshot_overrides())

    def _snapshot_overrides(self) -> dict[str, Any]:
        """Overrides built from the pre-filled snapshot (used when nothing is on disk)."""
        return {
            key: self._snapshot.get(key)
            for key in (
                FIELD_DETECTOR_PORT,
                FIELD_DETECTOR_PROFILE,
                "power_devices",
                "power_roles",
                FIELD_MANUAL_POWER,
                FIELD_DMM_RESOURCE,
                FIELD_FX3_DEVICE,
                FIELD_BLACKBODY_HOST,
                FIELD_BLACKBODY_PORT,
            )
            if self._snapshot.get(key) not in (None, "")
        }

    def _load_power_configuration(self, data: Mapping[str, Any]) -> None:
        devices = data.get("power_devices")
        roles = data.get("power_roles")
        self._power_device_extras = {}
        self.power_devices_table.setRowCount(0)
        if isinstance(devices, Mapping):
            for device_id, raw_config in devices.items():
                if not isinstance(raw_config, Mapping):
                    continue
                config = copy.deepcopy(dict(raw_config))
                kind_candidates = [config.get("kind"), config.get("driver")]
                supported = {"it6332a", "udp6730", "dp100", "external-power"}
                kind = next(
                    (str(candidate).strip().lower() for candidate in kind_candidates
                     if str(candidate or "").strip().lower() in supported),
                    str(next((candidate for candidate in kind_candidates if candidate), "未配置型号")).strip().lower(),
                )
                connection = config.pop("connection", {})
                config.pop("driver", None)
                config.pop("kind", None)
                self._append_power_device(str(device_id), kind, connection, config)
        role_map = roles if isinstance(roles, Mapping) else {}
        self._refresh_power_role_options()
        self._set_role_mapping(self.detector_power_device_combo, self.detector_power_channel, role_map.get("detector"))
        self._set_role_mapping(self.cooler_power_device_combo, self.cooler_power_channel, role_map.get("cooler"))

    @staticmethod
    def _set_role_mapping(combo: QComboBox, channel: QSpinBox, value: Any) -> None:
        mapping = value if isinstance(value, Mapping) else {}
        device_id = str(mapping.get("device_id") or "不绑定")
        combo.setCurrentText(device_id)
        try:
            channel.setValue(int(mapping.get("channel", 1)))
        except (TypeError, ValueError):
            channel.setValue(1)

    def _append_power_device(
        self, device_id: str, kind: str, connection: Any, extras: Mapping[str, Any] | None = None
    ) -> int:
        row = self.power_devices_table.rowCount()
        self.power_devices_table.insertRow(row)
        id_item = QTableWidgetItem(device_id)
        connection_data = connection if isinstance(connection, Mapping) else {}
        id_item.setData(
            Qt.ItemDataRole.UserRole,
            json.dumps(connection_data, ensure_ascii=False, indent=2),
        )
        id_item.setData(Qt.ItemDataRole.UserRole + 1, kind)
        self.power_devices_table.setItem(row, 0, id_item)
        model = QComboBox(self.power_devices_table)
        model.addItems(["it6332a", "udp6730", "dp100", "external-power"])
        if kind not in {"it6332a", "udp6730", "dp100", "external-power"}:
            model.addItem(f"不支持：{kind}")
        model.setCurrentText(kind if kind in {"it6332a", "udp6730", "dp100", "external-power"} else f"不支持：{kind}")
        model.currentTextChanged.connect(
            lambda value, selected_row=row: self._on_power_model_changed(selected_row, value)
        )
        self.power_devices_table.setCellWidget(row, 1, model)
        self._power_device_extras[device_id] = copy.deepcopy(dict(extras or {}))
        return row

    def _on_power_model_changed(self, row: int, kind: str) -> None:
        if self._power_device_selected_row == row:
            self._save_power_connection(row)
        item = self.power_devices_table.item(row, 0)
        if item is None:
            return
        previous_kind = str(item.data(Qt.ItemDataRole.UserRole + 1) or "")
        if kind == previous_kind:
            return
        item.setData(Qt.ItemDataRole.UserRole + 1, kind)
        templates = {
            "it6332a": {"visa": ""},
            "udp6730": {"host": "", "port": 502},
            "dp100": {
                "driver_path": "drivers/dp100_bridge.dll",
                "driver_id": "dp100",
                "driver_config": {"dll_path": "drivers/dp100_bridge.dll", "serial": "", "timeout_ms": 3000},
            },
            "external-power": {
                "driver_path": "drivers/dp100_bridge.dll",
                "driver_id": "external-power",
                "driver_config": {"dll_path": "drivers/dp100_bridge.dll", "serial": "", "timeout_ms": 3000},
            },
        }
        template = templates.get(kind)
        if template is None:
            return
        text = json.dumps(template, ensure_ascii=False, indent=2)
        item.setData(Qt.ItemDataRole.UserRole, text)
        if self._power_device_selected_row == row:
            self.power_connection_edit.setPlainText(text)

    def _save_power_connection(self, row: int) -> None:
        if row < 0 or row >= self.power_devices_table.rowCount():
            return
        item = self.power_devices_table.item(row, 0)
        if item is not None:
            item.setData(Qt.ItemDataRole.UserRole, self.power_connection_edit.toPlainText())

    def _on_power_device_selected(self, row: int, _column: int, previous_row: int, _previous_column: int) -> None:
        self._save_power_connection(previous_row)
        if row < 0:
            self.power_connection_edit.clear()
            self.power_connection_edit.setEnabled(False)
            self._power_device_selected_row = -1
            return
        self._power_device_selected_row = row
        item = self.power_devices_table.item(row, 0)
        self.power_connection_edit.setEnabled(True)
        self.power_connection_edit.setPlainText(str(item.data(Qt.ItemDataRole.UserRole) or "{}") if item else "{}")

    def _refresh_power_role_options(self) -> None:
        ids = []
        for row in range(self.power_devices_table.rowCount()):
            item = self.power_devices_table.item(row, 0)
            value = item.text().strip() if item else ""
            if value and value not in ids:
                ids.append(value)
        for combo in (self.detector_power_device_combo, self.cooler_power_device_combo):
            current = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("不绑定")
            combo.addItems(ids)
            combo.setCurrentText(current if current in ids else "不绑定")
            combo.blockSignals(False)

    def _add_power_device(self) -> None:
        self._save_power_connection(self._power_device_selected_row)
        existing = {
            self.power_devices_table.item(row, 0).text().strip()
            for row in range(self.power_devices_table.rowCount())
            if self.power_devices_table.item(row, 0) is not None
        }
        index = 1
        while f"power_{index}" in existing:
            index += 1
        row = self._append_power_device(f"power_{index}", "it6332a", {})
        self.power_devices_table.selectRow(row)
        self._refresh_power_role_options()

    def _remove_power_device(self) -> None:
        row = self.power_devices_table.currentRow()
        if row < 0:
            return
        self._save_power_connection(row)
        self.power_devices_table.removeRow(row)
        self._power_device_selected_row = -1
        self._refresh_power_role_options()

    def _power_configuration_overrides(self) -> tuple[dict[str, Any], dict[str, Any]]:
        self._save_power_connection(self._power_device_selected_row)
        devices: dict[str, Any] = {}
        for row in range(self.power_devices_table.rowCount()):
            item = self.power_devices_table.item(row, 0)
            model = self.power_devices_table.cellWidget(row, 1)
            device_id = item.text().strip() if item else ""
            if not device_id:
                raise ValueError("电源设备 ID 不能为空")
            if device_id in devices:
                raise ValueError(f"电源设备 ID 重复：{device_id}")
            try:
                connection = json.loads(str(item.data(Qt.ItemDataRole.UserRole) or "{}"))
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError(f"电源设备 {device_id} 的 connection JSON 无效：{exc}") from exc
            if not isinstance(connection, dict):
                raise ValueError(f"电源设备 {device_id} 的 connection 必须是 JSON 对象")
            extras = copy.deepcopy(self._power_device_extras.get(device_id, {}))
            extras.update(
                {
                    "kind": model.currentText() if isinstance(model, QComboBox) else "",
                    "connection": connection,
                }
            )
            devices[device_id] = extras

        def role(combo: QComboBox, channel: QSpinBox) -> dict[str, Any] | None:
            device_id = combo.currentText().strip()
            return {"device_id": device_id, "channel": channel.value()} if device_id and device_id != "不绑定" else None

        return devices, {
            "detector": role(self.detector_power_device_combo, self.detector_power_channel),
            "cooler": role(self.cooler_power_device_combo, self.cooler_power_channel),
        }

    def merged_station(self) -> dict[str, Any]:
        """The full station document after this dialog's edits."""
        return merge_station_overrides(self.base_document(), self.overrides())

    # -- actions -----------------------------------------------------------
    def save_local(self, path: Path | str | None = None) -> Path:
        """Atomically write ``station.local.json``; returns the written path."""
        target = Path(path) if path is not None else self._save_path
        written = write_station_document(target, self.merged_station())
        self.saved_path = written
        self._save_path = written
        self.status_label.setText(f"已写入本地工位配置：{written}")
        return written

    def _on_browse_profile(self) -> None:
        start_dir = ""
        if self._station_path is not None:
            start_dir = str(self._station_path.parent)
        current = self.detector_profile_edit.text().strip()
        if current:
            start_dir = start_dir or str(Path(current).parent)
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择探测器配置文件",
            start_dir,
            "探测器配置 (*.jsonc *.json);;所有文件 (*.*)",
        )
        if path:
            self.detector_profile_edit.setText(path)

    def _on_manual_power_toggled(self, checked: bool) -> None:
        """Only a checked box shows the explicit manual-supply safety warning."""
        self.manual_power_warning.setVisible(bool(checked))
        if checked:
            self.status_label.setText(MANUAL_POWER_WARNING)

    def _on_apply_only_clicked(self) -> None:
        try:
            self.merged_station()
        except Exception as exc:
            self.status_label.setText(f"配置无效：{exc}")
            return
        self.apply_only = True
        self.saved_path = None
        self.accept()

    def _on_save_clicked(self) -> None:
        try:
            self.save_local()
        except Exception as exc:
            self.status_label.setText(f"保存失败：{exc}")
            return
        self.apply_only = False
        self.accept()
