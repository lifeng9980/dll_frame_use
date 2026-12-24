"""Station resource configuration dialog for the runner window (PySide6).

The operator must never have to hand-edit ``station.local.json`` to swap a COM port, pick a
VISA DMM, choose the DirectShow source, point at a detector ``.jsonc`` or set a blackbody TCP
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

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_runner.direct_hardware import (
    STATION_FILE_NAME,
    _power_link,
    _validate_power_roles,
    is_valid_station_document,
    load_station_document,
    merge_station_overrides,
    resolve_sdk_dll,
)

__all__ = [
    "DIALOG_OBJECT_NAME",
    "DIALOG_TITLE",
    "FX3_DEFAULT_DEVICES",
    "MANUAL_POWER_WARNING",
    "StationConfigDialog",
    "default_station_file",
    "enumerate_local_resources",
    "validate_station_readiness",
    "write_station_document",
]

#: ``objectName`` of the dialog (stable hook for the offscreen GUI tests / tooling).
DIALOG_OBJECT_NAME = "StationConfigDialog"
DIALOG_TITLE = "工位资源配置"

#: An empty discovery result must not invent capture devices.
FX3_DEFAULT_DEVICES: tuple[str, ...] = ()

#: Explicit warning shown once the operator acknowledges a purely manual supply.
MANUAL_POWER_WARNING = "仅适用于无程控电源的纯手动直流供电场景，请确保硬件已上电"

#: Dialog field object names (also the override keys where they map 1:1).
FIELD_DETECTOR_PORT = "detector_port"
FIELD_DETECTOR_PROFILE = "detector_profile"
FIELD_MANUAL_POWER = "manual_power_confirmed"
FIELD_DMM_RESOURCE = "dmm_resource"
FIELD_FX3_DEVICE = "fx3_device"
FIELD_BLACKBODY_DRIVER = "blackbody_driver"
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


class _DiscoveryResult(QObject):
    ready = Signal(object, object, str)


class _DiscoveryTask(QRunnable):
    def __init__(self, dll: Path | None, result: _DiscoveryResult):
        super().__init__()
        self.dll = dll
        self.result = result

    def run(self) -> None:
        from ir_test_runner.hardware_drivers import list_directshow_sources

        resources = enumerate_local_resources()
        sources = {}
        error = ""
        try:
            if self.dll is None:
                raise RuntimeError("未找到采集 SDK")
            sources = list_directshow_sources(self.dll)
        except Exception as exc:
            error = f"采集卡枚举失败：{exc}"
        resources["fx3_devices"] = list(sources)
        self.result.ready.emit(resources, sources, error)


def enumerate_local_resources() -> dict[str, list[str]]:
    """Enumerate the local candidate resources for the station dialog.

    Returns ``{"com_ports": [...], "visa_resources": [...], "fx3_devices": [...]}``. Every
    optional backend degrades to an empty (or default) list — this function never raises and
    never opens a device.
    """
    return {
        "com_ports": _enumerate_com_ports(),
        "visa_resources": _enumerate_visa_resources(),
        "fx3_devices": [],
    }


def validate_station_readiness(
    overrides: Mapping[str, Any],
    resources: Mapping[str, Any] | None = None,
    *,
    base_dir: Path | str | None = None,
) -> list[tuple[str, str]]:
    """Pure-Python, read-only station configuration check (never opens hardware or powers on).

    Returns ``[(level, message), ...]`` where ``level`` is ``"ok"``, ``"warn"`` or ``"error"``.
    """
    findings: list[tuple[str, str]] = []
    res = dict(resources or {})
    com_ports = {str(x).strip() for x in (res.get("com_ports") or []) if str(x).strip()}
    visa_list = {str(x).strip() for x in (res.get("visa_resources") or []) if str(x).strip()}
    root = Path(base_dir) if base_dir is not None else Path.cwd()

    def _exists(raw: Any) -> bool:
        text = str(raw or "").strip()
        if not text:
            return False
        candidate = Path(text)
        if candidate.is_absolute():
            return candidate.is_file()
        return (root / candidate).is_file() or candidate.is_file()

    # Detector serial + profile
    det_port = str(overrides.get(FIELD_DETECTOR_PORT) or "").strip()
    if not det_port:
        findings.append(("warn", "探测器串口未配置"))
    elif com_ports and det_port not in com_ports:
        findings.append(("warn", f"探测器串口 {det_port} 不在当前枚举列表中（请检查连接/供电）"))
    else:
        findings.append(("ok" if com_ports else "warn", f"探测器串口 {det_port}（仅检查端口，未验证设备身份）"))

    det_profile = str(overrides.get(FIELD_DETECTOR_PROFILE) or "").strip()
    if not det_profile:
        findings.append(("warn", "探测器配置文件 (.jsonc) 未填写"))
    elif _exists(det_profile):
        findings.append(("ok", f"探测器配置存在：{det_profile}"))
    else:
        findings.append(("error", f"未找到探测器配置文件：{det_profile}"))

    # Power devices & roles (no auto power-on)
    power_devices = overrides.get("power_devices")
    devices = power_devices if isinstance(power_devices, Mapping) else {}
    power_roles = overrides.get("power_roles")
    roles = power_roles if isinstance(power_roles, Mapping) else {}
    manual_ok = bool(overrides.get(FIELD_MANUAL_POWER))
    if not roles.get("detector") and not manual_ok:
        findings.append(("warn", "探测器未绑定程控电源，且未勾选手动供电确认（CC 写入会被联锁拒绝）"))
    elif manual_ok and not roles.get("detector"):
        findings.append(("ok", "电源联锁：人工确认手动供电"))
    identity_seen: dict[str, str] = {}
    for device_id, raw_cfg in devices.items():
        if not isinstance(raw_cfg, Mapping):
            findings.append(("error", f"电源 {device_id} 配置不是对象"))
            continue
        kind = str(raw_cfg.get("kind") or "").strip().lower()
        conn = raw_cfg.get("connection")
        if not isinstance(conn, Mapping):
            findings.append(("error", f"电源 {device_id} ({kind}) 的 connection 不是对象"))
            continue
        if kind not in {"it6332a", "udp6730", "dp100", "external-power"}:
            findings.append(("error", f"电源 {device_id} 型号不支持或未知：{kind or '空'}"))
            continue
        fingerprint = json.dumps(
            {"kind": kind, "connection": conn}, ensure_ascii=False, sort_keys=True, default=str
        )
        if fingerprint in identity_seen:
            findings.append(
                ("error", f"电源设备标识重复：{device_id} 与 {identity_seen[fingerprint]} 指向同一连接")
            )
        else:
            identity_seen[fingerprint] = device_id
        if kind in {"it6332a", "udp6730"}:
            try:
                endpoint = _power_link(kind, conn)
            except ValueError as exc:
                findings.append(("error", f"电源 {device_id} ({kind.upper()}) {exc}"))
                continue
            if "visa_resource" in endpoint:
                address = endpoint["visa_resource"]
                missing = bool(visa_list and address not in visa_list)
                findings.append(("warn" if missing else "ok", f"电源 {device_id} VISA {address}" + (" 未枚举" if missing else "")))
            else:
                serial = endpoint["port"]
                baud = endpoint.get("baud_rate", 9600 if kind == "udp6730" else 115200)
                if det_port.casefold() == serial.casefold():
                    findings.append(("error", f"电源 {device_id} 与探测器控制占用同一串口 {serial}"))
                else:
                    missing = serial not in com_ports
                    findings.append(("warn" if missing else "ok", f"电源 {device_id} 串口 {serial} · {baud} baud" + (" 未枚举" if missing else "")))
        elif kind in {"dp100", "external-power"}:
            drv_cfg = conn.get("driver_config")
            drv_cfg_map = drv_cfg if isinstance(drv_cfg, Mapping) else {}
            drv_path = str(conn.get("driver_path") or "").strip()
            dll_path = str(drv_cfg_map.get("dll_path") or "").strip()
            if not drv_path:
                findings.append(("error", f"电源 {device_id} ({kind}) 缺少 driver_path"))
            elif not _exists(drv_path):
                findings.append(("warn", f"电源 {device_id} 未找到驱动文件：{drv_path}"))
            if not dll_path:
                findings.append(("error", f"电源 {device_id} ({kind}) 缺少 driver_config.dll_path"))
            elif drv_path and _exists(drv_path) and _exists(dll_path):
                findings.append(("ok", f"电源 {device_id} ({kind}) 驱动路径有效"))

    if roles:
        normalized_devices: dict[str, dict[str, Any]] = {}
        for device_id, raw_cfg in devices.items():
            if isinstance(raw_cfg, Mapping):
                normalized_devices[str(device_id)] = dict(raw_cfg)
        for role_name in ("detector", "cooler"):
            if roles.get(role_name) in (None, ""):
                continue
            try:
                _validate_power_roles({role_name: roles.get(role_name)}, normalized_devices)
            except Exception as exc:
                findings.append(("error", f"电源 {role_name} 用途映射无效：{exc}"))
        try:
            _validate_power_roles(roles, normalized_devices)
        except Exception as exc:
            if "共用" in str(exc):
                findings.append(("error", f"电源用途映射无效：{exc}"))

    # DMM
    dmm = str(overrides.get(FIELD_DMM_RESOURCE) or "").strip()
    meter_name = "通用 SCPI 万用表" if overrides.get("dmm_model") == "scpi" else "DMM6500"
    if overrides.get("dmm_model") == "none":
        pass
    elif dmm:
        if overrides.get("dmm_transport") == "serial":
            findings.append(("ok" if dmm in com_ports else "warn", f"DMM6500 串口 {dmm} · {overrides.get('dmm_baud_rate', 115200)} baud"))
        elif visa_list and dmm not in visa_list:
            findings.append(("warn", f"DMM VISA 资源未在当前列表中：{dmm}"))
        else:
            findings.append(("ok", f"{meter_name}：{dmm}"))
    elif overrides.get("dmm_transport") == "serial":
        findings.append(("error", "DMM6500 请选择串口"))

    # Blackbody TCP
    bb_host = str(overrides.get(FIELD_BLACKBODY_HOST) or "").strip()
    bb_port = str(overrides.get(FIELD_BLACKBODY_PORT) or "").strip()
    if overrides.get(FIELD_BLACKBODY_DRIVER) == "sr800n" and overrides.get("blackbody_transport") != "udp":
        findings.append(("ok" if bb_host in com_ports else "warn", f"SR800N 串口 {bb_host or '待选择'} · {overrides.get('blackbody_baud_rate', 115200)} baud"))
    elif overrides.get(FIELD_BLACKBODY_DRIVER) and not bb_host:
        findings.append(("error", "黑体主机地址未填写"))
    elif bb_host:
        if not bb_port:
            findings.append(("error", "已填黑体 IP 但缺少端口"))
        else:
            try:
                pnum = int(bb_port)
                if not (1 <= pnum <= 65535):
                    raise ValueError("out of range")
                transport = "UDP" if overrides.get("blackbody_transport") == "udp" else "TCP"
                findings.append(("ok", f"黑体 {transport} {bb_host}:{pnum}"))
            except ValueError:
                findings.append(("error", f"黑体端口无效：{bb_port!r}（需 1..65535）"))
    return findings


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
_GUIDE_STYLE = """
QDialog#StationConfigDialog, QWidget#stepPage, QScrollArea {background:#f1f5fa; border:0;}
QWidget {font-size:14px; color:#203954;}
QLabel, QCheckBox, QStackedWidget {background:transparent;}
QWidget#guideRail {background:#132f4c;}
QWidget#guideRail QLabel#guideBrand {color:white; font-size:23px; font-weight:700; padding-left:12px;}
QWidget#guideRail QLabel#guideSafety {color:#a7ddda; padding:10px; font-size:13px;}
QLabel#stepTitle {font-weight:700; font-size:22px; color:#123958;}
QLabel#stepHint, QLabel#station_config_status {color:#48627e;}
QLabel#reviewSummary, QLabel#route {background:#e5f3f6; color:#095f69; padding:12px; border-radius:6px; font-weight:600;}
QLabel#connectionTitle {color:#116d91; font-weight:600; padding:6px 0;}
QGroupBox {background:white; border:1px solid #d6e1ec; border-radius:10px; padding:34px 14px 10px; font-weight:600;}
QGroupBox::title {subcontrol-origin:margin; left:18px; top:10px; color:#195786;}
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit {background:white; border:1px solid #b8cada; border-radius:5px; padding:3px 7px; min-height:25px; selection-background-color:#186bb5;}
QComboBox QLineEdit, QSpinBox QLineEdit {border:0; padding:0; min-height:0;}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus {border:1px solid #117dc8;}
QSpinBox {min-width:88px;}
QSpinBox:disabled {background:#eef3f7; color:#5b7189;}
QComboBox QAbstractItemView {background:white; selection-background-color:#d7ecff; selection-color:#133657;}
QPushButton {background:white; border:1px solid #bcd0df; border-radius:6px; padding:8px 14px; font-weight:500;}
QPushButton:hover {background:#e6f1ff; border-color:#5b97ce;}
QPushButton#saveBtn, QPushButton#nextStep {background:#1268b5; color:white; border-color:#1268b5;}
QPushButton#saveBtn:hover, QPushButton#nextStep:hover {background:#095494;}
QWidget#guideRail QPushButton {border:none; text-align:left; color:#c9dcef; background:transparent; padding:14px; font-size:15px;}
QWidget#guideRail QPushButton:hover {background:#214568;}
QWidget#guideRail QPushButton:checked {background:#146cbb; color:white; font-weight:600;}
QTableWidget {background:white; border:1px solid #d6e1ec; selection-background-color:#ddedff; selection-color:#144e80;}
QHeaderView::section {background:#eaf1f8; color:#34526e; border:none; padding:7px;}
"""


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
        session_available: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName(DIALOG_OBJECT_NAME)
        self.setWindowTitle(DIALOG_TITLE)
        self.setModal(True)
        area = self.screen().availableGeometry()
        self.resize(min(1030, area.width() - 32), min(766, area.height() - 56))

        self._snapshot: dict[str, Any] = dict(snapshot or {})
        self._station_document: dict[str, Any] | None = (
            copy.deepcopy(dict(station_document)) if station_document is not None else None
        )
        self._station_path: Path | None = (
            Path(station_path) if station_path is not None and str(station_path).strip() else None
        )
        self._enumerator = enumerator or enumerate_local_resources
        self._background_discovery = enumerator is None and self._station_path is not None
        self._discovery = _DiscoveryResult()
        self._discovery.ready.connect(self._finish_discovery, Qt.ConnectionType.QueuedConnection)
        self._source_names: dict[str, str] = {}
        self._discovery_error = ""
        self._scanning = False
        self._has_scanned = False
        self._save_path: Path = (
            Path(save_path)
            if save_path is not None
            else default_station_file(self._station_path)
        )

        #: ``True`` when the operator chose "仅应用到当前会话" (nothing was written).
        self._session_available = session_available
        self.apply_only = False
        #: Where :meth:`save_local` wrote the document (``None`` until a save happened).
        self.saved_path: Path | None = None
        self._resources: dict[str, list[str]] = {
            "com_ports": [],
            "visa_resources": [],
            "fx3_devices": list(FX3_DEFAULT_DEVICES),
        }
        self._power_device_selected_row = -1
        self._syncing_power_conn = False

        self._build_ui()
        self.load_snapshot(self._snapshot)
        self.refresh_resources()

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

    def _serial_fields(self, key: str, baud: int = 115200):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        port = self._combo(key)
        port.lineEdit().setPlaceholderText("选择或输入串口")
        rate = QSpinBox()
        rate.setRange(1200, 921600)
        rate.setValue(baud)
        layout.addWidget(port, 1)
        layout.addWidget(QLabel("波特率"))
        layout.addWidget(rate)
        return row, port, rate

    def _dual_link(self, form, key, visa):
        mode = QComboBox()
        mode.addItems(["VISA", "串口"])
        form.addRow("连接方式", mode)
        form.addRow("VISA 地址", visa)
        row, port, baud = self._serial_fields(key)
        form.addRow("串口", row)
        form.setRowVisible(row, False)
        mode.currentIndexChanged.connect(lambda i: form.setRowVisible(visa, i == 0))
        mode.currentIndexChanged.connect(lambda i: form.setRowVisible(row, i == 1))
        return mode, port, baud

    def _build_ui(self) -> None:
        self.setStyleSheet(_GUIDE_STYLE)
        shell = QHBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        rail = QWidget()
        rail.setObjectName("guideRail")
        rail.setFixedWidth(196)
        nav = QVBoxLayout(rail)
        nav.setContentsMargins(14, 26, 14, 24)
        nav.setSpacing(10)
        brand = QLabel("工位配置")
        brand.setObjectName("guideBrand")
        nav.addWidget(brand)
        nav.addSpacing(18)
        self.steps = QButtonGroup(self)
        self.pages = QStackedWidget()
        layouts = []
        for index, name in enumerate(("仪器接入", "电源清单", "用途映射", "核对配置")):
            button = QPushButton(f"0{index + 1}    {name}")
            button.setCheckable(True)
            self.steps.addButton(button, index)
            nav.addWidget(button)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            content = QWidget()
            content.setObjectName("stepPage")
            layout = QVBoxLayout(content)
            layout.setContentsMargins(0, 0, 8, 0)
            layout.setSpacing(14)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            scroll.setWidget(content)
            self.pages.addWidget(scroll)
            layouts.append(layout)
        body, devices, mapping, review = layouts
        nav.addStretch()
        safety = QLabel("配置期间不切换输出\n不下发电压或电流")
        safety.setObjectName("guideSafety")
        nav.addWidget(safety)
        shell.addWidget(rail)
        root = QVBoxLayout()
        root.setContentsMargins(24, 20, 22, 16)
        root.setSpacing(12)
        shell.addLayout(root, 1)

        header = QHBoxLayout()
        header.setSpacing(8)
        hint = self.step_title = QLabel()
        hint.setObjectName("stepTitle")
        hint.setWordWrap(True)
        self.refresh_btn = QPushButton("刷新资源", self)
        self.refresh_btn.setObjectName("refreshBtn")
        self.refresh_btn.setToolTip("重新枚举本机 COM / VISA / FX3 资源（不会打开任何设备）")
        self.refresh_btn.clicked.connect(self._refresh_guide)
        self.auto_fill_btn = QPushButton("自动填入", self)
        self.auto_fill_btn.setObjectName("autoFillBtn")
        self.auto_fill_btn.setToolTip("按本机枚举结果仅补齐空缺的串口 / DMM / FX3 / 电源 VISA（不覆盖已有值）")
        self.auto_fill_btn.clicked.connect(self.auto_fill_resources)
        self.check_config_btn = QPushButton("只读自检", self)
        self.check_config_btn.setObjectName("checkConfigBtn")
        self.check_config_btn.setToolTip("检查路径、枚举匹配和电源联锁完整性（绝不上电、不开设备）")
        self.check_config_btn.clicked.connect(lambda: self._show_step(3))
        header.addWidget(hint, 1)
        header.addWidget(self.refresh_btn)
        header.addWidget(self.auto_fill_btn)
        header.addWidget(self.check_config_btn)
        root.addLayout(header)

        self.step_hint = QLabel()
        self.step_hint.setWordWrap(True)
        self.step_hint.setObjectName("stepHint")
        root.addWidget(self.step_hint)
        root.addWidget(self.pages, 1)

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
        self.discovery_hint = QLabel()
        self.discovery_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.discovery_hint.setWordWrap(True)
        self.discovery_hint.setObjectName("reviewSummary")
        body.addWidget(self.discovery_hint)
        body.addWidget(detector_box)

        # 2) Any number of power devices, mapped to logical roles independently.
        power_box = QGroupBox("可用电源", self)
        power_layout = QVBoxLayout(power_box)

        self.power_devices_table = QTableWidget(0, 3, power_box)
        self.power_devices_table.setObjectName("powerDevicesTable")
        self.power_devices_table.setHorizontalHeaderLabels(["设备 ID", "型号", "供电用途"])
        header = self.power_devices_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setFixedHeight(36)
        self.power_devices_table.verticalHeader().hide()
        self.power_devices_table.setStyleSheet("""
            QTableWidget#powerDevicesTable { background:#fff; color:#183955; border:1px solid #cbdbe9; }
            QTableWidget#powerDevicesTable::item { color:#183955; background:white; padding:0 10px; border:0; border-bottom:1px solid #e2ebf3; }
            QTableWidget#powerDevicesTable::item:selected, QTableWidget#powerDevicesTable::item:selected:!active {
                background:#d9ebff; color:#104b83; }
            QTableWidget#powerDevicesTable QHeaderView::section { background:#eaf1f8; color:#34526e; border:0; padding-left:10px; }
            QTableWidget#powerDevicesTable QComboBox { background:#f4f8fc; color:#193d60; border:0; border-radius:0; padding-left:10px; }
            QTableWidget#powerDevicesTable QComboBox[selectedRow="true"] { background:#d9ebff; color:#104b83; }
        """)
        self.power_devices_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.power_devices_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.power_devices_table.verticalHeader().setDefaultSectionSize(44)
        self.power_devices_table.model().rowsInserted.connect(self._fit_power_table)
        self.power_devices_table.model().rowsRemoved.connect(self._fit_power_table)
        self._fit_power_table()
        self.power_devices_table.setShowGrid(False)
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
        # Structured per-model connection fields (no hand-written JSON required).
        # The raw JSON editor stays bidirectionally synced inside a collapsible toggle
        # so advanced keys and existing tests remain 100% compatible.
        self.power_form_stack = QStackedWidget(power_box)
        self.power_form_stack.setObjectName("powerConnectionFormStack")

        # Page 0: placeholder (no device selected / unknown model)
        empty_page = QWidget(self.power_form_stack)
        empty_layout = QHBoxLayout(empty_page)
        empty_layout.setContentsMargins(0, 0, 0, 0)
        empty_layout.addWidget(QLabel("选择电源设备后填写连接参数。", empty_page))
        self.power_form_stack.addWidget(empty_page)

        # Page 1: IT6332A (VISA)
        it_page = QWidget(self.power_form_stack)
        it_form = QFormLayout(it_page)
        it_form.setContentsMargins(0, 0, 0, 0)
        self.power_visa_combo = self._combo("powerVisaCombo")
        self.power_visa_combo.setToolTip("从本机枚举的 VISA 地址中选择，或直接粘贴")
        self.it_mode, self.it_serial, self.it_baud = self._dual_link(it_form, "itSerial", self.power_visa_combo)
        self.it_mode.currentIndexChanged.connect(self._sync_json_from_structured_form)
        self.it_serial.currentTextChanged.connect(self._sync_json_from_structured_form)
        self.it_baud.valueChanged.connect(self._sync_json_from_structured_form)
        self.power_form_stack.addWidget(it_page)

        # Page 2: UDP6730 serial only
        udp_page = QWidget(self.power_form_stack)
        udp_form = QFormLayout(udp_page)
        udp_form.setContentsMargins(0, 0, 0, 0)
        serial_row, self.udp_serial, self.udp_baud = self._serial_fields("udpSerial", 9600)
        udp_form.addRow("电源串口", serial_row)
        self.udp_serial.currentTextChanged.connect(self._sync_json_from_structured_form)
        self.udp_baud.valueChanged.connect(self._sync_json_from_structured_form)
        self.power_form_stack.addWidget(udp_page)

        # Page 3: DP100 / external-power (bridge DLL + serial + timeout)
        dp_page = QWidget(self.power_form_stack)
        dp_form = QFormLayout(dp_page)
        dp_form.setContentsMargins(0, 0, 0, 0)
        self.power_driver_path_edit = QLineEdit(dp_page)
        self.power_driver_path_edit.setObjectName("powerDriverPathEdit")
        self.power_driver_path_edit.setPlaceholderText("drivers/dp100_bridge.dll")
        dp_drv_browse = QPushButton("浏览…", dp_page)
        dp_drv_browse.clicked.connect(lambda: self._browse_power_file(self.power_driver_path_edit))
        drv_row = QWidget(dp_page)
        drv_layout = QHBoxLayout(drv_row)
        drv_layout.setContentsMargins(0, 0, 0, 0)
        drv_layout.addWidget(self.power_driver_path_edit, 1)
        drv_layout.addWidget(dp_drv_browse)
        dp_form.addRow("驱动路径", drv_row)

        self.power_serial_edit = QLineEdit(dp_page)
        self.power_serial_edit.setObjectName("powerSerialEdit")
        self.power_serial_edit.setPlaceholderText("电源序列号 / 设备标识")
        self.power_timeout_spin = QSpinBox(dp_page)
        self.power_timeout_spin.setObjectName("powerTimeoutSpin")
        self.power_timeout_spin.setRange(100, 60000)
        self.power_timeout_spin.setSingleStep(500)
        self.power_timeout_spin.setValue(3000)
        self.power_timeout_spin.setSuffix(" ms")
        sn_row = QWidget(dp_page)
        sn_layout = QHBoxLayout(sn_row)
        sn_layout.setContentsMargins(0, 0, 0, 0)
        sn_layout.addWidget(self.power_serial_edit, 1)
        sn_layout.addWidget(QLabel("超时", sn_row))
        sn_layout.addWidget(self.power_timeout_spin)
        dp_form.addRow("序列号", sn_row)

        self.power_dll_path_edit = QLineEdit(dp_page)
        self.power_dll_path_edit.setObjectName("powerDllPathEdit")
        self.power_dll_path_edit.setPlaceholderText("留空默认与驱动路径一致")
        dp_dll_browse = QPushButton("浏览…", dp_page)
        dp_dll_browse.clicked.connect(lambda: self._browse_power_file(self.power_dll_path_edit))
        dll_row = QWidget(dp_page)
        dll_layout = QHBoxLayout(dll_row)
        dll_layout.setContentsMargins(0, 0, 0, 0)
        dll_layout.addWidget(self.power_dll_path_edit, 1)
        dll_layout.addWidget(dp_dll_browse)
        dp_form.addRow("桥接 DLL", dll_row)
        self.power_form_stack.addWidget(dp_page)

        self.connection_title = QLabel("连接参数")
        self.connection_title.setObjectName("connectionTitle")
        power_layout.addWidget(self.connection_title)
        power_layout.addWidget(self.power_form_stack)

        self.toggle_power_json_check = QCheckBox("显示高级连接参数（JSON）", power_box)
        self.toggle_power_json_check.setObjectName("togglePowerJsonCheck")
        self.toggle_power_json_check.setChecked(False)
        power_layout.addWidget(self.toggle_power_json_check)

        self.power_connection_edit = QPlainTextEdit(power_box)
        self.power_connection_edit.setObjectName("powerConnectionJson")
        self.power_connection_edit.setPlaceholderText(
            '{"visa_resource": "USB0::...::INSTR"} 或 {"port": "<串口>", "baud_rate": 9600}'
        )
        self.power_connection_edit.setToolTip(
            'IT6332A 支持串口或 VISA；UDP6730 仅串口；'
            'DP100 必须包含 driver_path、driver_id、driver_config（dll_path、serial、timeout_ms）。'
            "完整字段以 docs/fpa-v2-operations-guide.md 的电源能力矩阵为准。"
        )
        self.power_connection_edit.setMaximumHeight(88)
        self.power_connection_edit.setVisible(False)
        power_layout.addWidget(self.power_connection_edit)
        self.toggle_power_json_check.toggled.connect(self.power_connection_edit.setVisible)

        # Two-way sync between structured controls and the raw JSON editor.
        self.power_visa_combo.currentTextChanged.connect(self._sync_json_from_structured_form)
        self.power_driver_path_edit.textChanged.connect(self._sync_json_from_structured_form)
        self.power_serial_edit.textChanged.connect(self._sync_json_from_structured_form)
        self.power_timeout_spin.valueChanged.connect(self._sync_json_from_structured_form)
        self.power_dll_path_edit.textChanged.connect(self._sync_json_from_structured_form)
        self.power_connection_edit.textChanged.connect(self._sync_structured_form_from_json)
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
        role_box = QGroupBox("供电分配")
        role_layout = QVBoxLayout(role_box)
        role_layout.addLayout(role_form)
        mapping.addWidget(role_box)
        self.routes = []
        for name in ("探测器", "制冷机"):
            box = QGroupBox(name + "供电路径")
            route = QLabel()
            route.setTextFormat(Qt.TextFormat.PlainText)
            route.setWordWrap(True)
            route.setObjectName("route")
            QVBoxLayout(box).addWidget(route)
            mapping.addWidget(box)
            self.routes.append(route)
        self.mapping_feedback = QLabel()
        self.mapping_feedback.setWordWrap(True)
        self.mapping_feedback.setTextFormat(Qt.TextFormat.PlainText)
        mapping.addWidget(self.mapping_feedback)
        for combo, spin in self._role_inputs():
            combo.currentTextChanged.connect(self._update_routes)
            spin.valueChanged.connect(self._update_routes)
        self.power_devices_table.currentCellChanged.connect(self._on_power_device_selected)
        self.power_devices_table.cellChanged.connect(self._device_edited)
        self.add_power_device_btn.clicked.connect(self._add_power_device)
        self.remove_power_device_btn.clicked.connect(self._remove_power_device)

        self.manual_power_check = QCheckBox("无程控电源：人工确认探测器已手动上电", power_box)
        self.manual_power_check.setObjectName(FIELD_MANUAL_POWER)
        self.manual_power_check.setToolTip(MANUAL_POWER_WARNING)
        self.manual_power_check.toggled.connect(self._on_manual_power_toggled)
        self.manual_power_check.toggled.connect(self._update_routes)
        role_layout.addWidget(self.manual_power_check)
        self.manual_power_warning = QLabel(MANUAL_POWER_WARNING, power_box)
        self.manual_power_warning.setObjectName("manual_power_warning")
        self.manual_power_warning.setWordWrap(True)
        self.manual_power_warning.setStyleSheet("color:#B45309;")
        self.manual_power_warning.setVisible(False)
        root.addWidget(self.manual_power_warning)
        devices.addWidget(power_box, 0, Qt.AlignmentFlag.AlignTop)
        devices.addStretch()

        # 3) DMM
        dmm_box = QGroupBox("万用表（可选）", self)
        dmm_form = QFormLayout(dmm_box)
        dmm_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.dmm_model = QComboBox()
        self.dmm_model.setObjectName("meterProfile")
        self.dmm_model.addItem("未接入", "none")
        self.dmm_model.addItem("Keithley DMM6500", "dmm6500")
        self.dmm_model.addItem("通用 SCPI 万用表（VISA）", "scpi")
        dmm_form.addRow("仪表类型", self.dmm_model)
        self.dmm_resource_combo = self._combo(FIELD_DMM_RESOURCE)
        self.dmm_resource_combo.setToolTip("选择或填写 VISA 地址。通用仪表需兼容工程使用的 SCPI 测量指令。")
        self.dmm_mode, self.dmm_serial, self.dmm_baud = self._dual_link(dmm_form, "dmmSerial", self.dmm_resource_combo)

        # 4) FX3
        fx3_box = QGroupBox("采集卡 FX3 USB", self)
        fx3_form = QFormLayout(fx3_box)
        fx3_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.fx3_device_combo = self._combo(FIELD_FX3_DEVICE)
        self.fx3_device_combo.setToolTip("按 DirectShow 设备路径绑定，未上电时保留上次配置")
        self.fx3_device_combo.lineEdit().setPlaceholderText("上电后刷新并选择采集源")
        self.detector_port_combo.lineEdit().setPlaceholderText("未上电可暂留空")
        self.fx3_device_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.fx3_device_combo.setMinimumContentsLength(12)
        self.detector_port_combo.currentTextChanged.connect(self._update_discovery_hint)
        self.fx3_device_combo.currentTextChanged.connect(self._update_discovery_hint)
        fx3_form.addRow("FX3 设备", self.fx3_device_combo)
        body.addWidget(fx3_box)
        def show_meter() -> None:
            model = self.dmm_model.currentData()
            if model == "scpi":
                self.dmm_mode.setCurrentIndex(0)
            serial = model == "dmm6500" and self.dmm_mode.currentIndex() == 1
            dmm_form.setRowVisible(self.dmm_mode, model == "dmm6500")
            dmm_form.setRowVisible(self.dmm_resource_combo, model != "none" and not serial)
            dmm_form.setRowVisible(self.dmm_serial.parentWidget(), serial)

        self.dmm_model.currentIndexChanged.connect(show_meter)
        self.dmm_mode.currentIndexChanged.connect(show_meter)
        show_meter()
        body.addWidget(dmm_box)

        # 5) blackbody (optional: SDK pcn7-lt/dcn1000 or Python sr800n/arui200)
        blackbody_box = QGroupBox("黑体（可选）", self)
        blackbody_form = QFormLayout(blackbody_box)
        blackbody_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.blackbody_driver_combo = QComboBox(self)
        self.blackbody_driver_combo.setObjectName(FIELD_BLACKBODY_DRIVER)
        self.blackbody_driver_combo.addItems(["未接入", "pcn7-lt", "dcn1000", "sr800n", "arui200"])
        self.blackbody_driver_combo.setToolTip(
            "SR800N 可选 RS232（含 USB 转串口）或 UDP，其他黑体使用 TCP"
        )
        blackbody_form.addRow("黑体类型", self.blackbody_driver_combo)
        self.sr_link = QComboBox()
        self.sr_link.addItems(["RS232 / USB 转串口", "以太网 UDP"])
        blackbody_form.addRow("连接方式", self.sr_link)
        self.blackbody_host_edit = QLineEdit(self)
        self.blackbody_host_edit.setObjectName(FIELD_BLACKBODY_HOST)
        self.blackbody_host_edit.setPlaceholderText("主机名或 IP 地址")
        blackbody_form.addRow("TCP 主机", self.blackbody_host_edit)
        self.blackbody_port_edit = QLineEdit(self)
        self.blackbody_port_edit.setObjectName(FIELD_BLACKBODY_PORT)
        self.blackbody_port_edit.setPlaceholderText("例如 2101")
        blackbody_form.addRow("TCP 端口", self.blackbody_port_edit)
        bb_row, self.bb_serial, self.bb_baud = self._serial_fields("srSerial")
        blackbody_form.addRow("串口", bb_row)
        self._bb_link = ""
        self._bb_endpoints = {}

        def show_blackbody(*_args: Any) -> None:
            kind = self._blackbody_kind()
            sr = kind == "sr800n"
            serial = sr and self.sr_link.currentIndex() == 0
            net = "UDP" if sr else "TCP"
            blackbody_form.setRowVisible(self.sr_link, sr)
            blackbody_form.setRowVisible(bb_row, serial)
            blackbody_form.setRowVisible(self.blackbody_host_edit, not serial and bool(kind))
            blackbody_form.setRowVisible(self.blackbody_port_edit, not serial and bool(kind))
            blackbody_form.labelForField(self.blackbody_host_edit).setText(net + " 主机")
            blackbody_form.labelForField(self.blackbody_port_edit).setText(net + " 端口")
            self.blackbody_port_edit.setPlaceholderText("5200" if sr else "2101")
            self._bb_endpoints[self._bb_link] = (self.blackbody_host_edit.text(), self.blackbody_port_edit.text())
            self._bb_link = kind
            host, port = self._bb_endpoints.get(kind, ("", "5200" if sr else "2101"))
            self.blackbody_host_edit.setText(host)
            self.blackbody_port_edit.setText(port)
        self.blackbody_driver_combo.currentTextChanged.connect(show_blackbody)
        self.sr_link.currentIndexChanged.connect(show_blackbody)
        show_blackbody()
        body.addWidget(blackbody_box)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("station_config_status")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        self.review_summary = QLabel()
        self.review_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.review_summary.setWordWrap(True)
        self.review_summary.setObjectName("reviewSummary")
        review.addWidget(self.review_summary)
        self.check_list = QVBoxLayout()
        review.addLayout(self.check_list)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.apply_only_btn = QPushButton("仅应用到当前会话", self)
        self.apply_only_btn.setObjectName("applyOnlyBtn")
        self.apply_only_btn.setToolTip("立即生效，但不写入 station.local.json（重启后恢复）")
        self.apply_only_btn.clicked.connect(self._on_apply_only_clicked)
        self.save_btn = QPushButton("保存到本机并应用", self)
        self.save_btn.setObjectName("saveBtn")
        self.save_btn.setToolTip(f"原子写入 {self._save_path}（本机忽略文件）并应用到当前会话")
        if not self._session_available:
            self.save_btn.setText("保存到本机")
            self.save_btn.setToolTip(f"写入 {self._save_path}，已打开的运行器需手动重新加载")
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setObjectName("cancelBtn")
        self.cancel_btn.clicked.connect(self.reject)
        self.back_btn = QPushButton("上一步")
        self.next_btn = QPushButton("下一步")
        self.next_btn.setObjectName("nextStep")
        buttons.addWidget(self.cancel_btn)
        buttons.addStretch(1)
        buttons.addWidget(self.back_btn)
        buttons.addWidget(self.next_btn)
        buttons.addWidget(self.apply_only_btn)
        buttons.addWidget(self.save_btn)
        root.addLayout(buttons)
        self.steps.idClicked.connect(self._show_step)
        self.next_btn.clicked.connect(lambda: self._show_step(self.pages.currentIndex() + 1))
        self.back_btn.clicked.connect(lambda: self._show_step(self.pages.currentIndex() - 1))
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self._show_step(0)
        self._on_power_device_selected(-1, 0, -1, 0)

    def _refresh_guide(self) -> None:
        self.refresh_resources()
        if not self._scanning and self.pages.currentIndex() == 3:
            self._show_step(3)

    def _show_step(self, index: int) -> None:
        titles = ("连接探测器与仪器", "登记电源设备", "将输出分配到硬件", "核对接线与配置")
        tips = (
            "未上电？先点左侧「电源清单」完成供电映射。在实验台上电后，回到这里刷新并核对设备。",
            "每台电源添加一次。双击修改设备 ID，选择型号后填写下方连接参数。",
            "对照实物接线选择电源和通道。两路可共用多通道电源，但不能占用同一输出。",
            "只检查配置和本机资源，不验证物理接线。仅应用在重启后失效，保存会写入本机配置。",
        )
        self.pages.setCurrentIndex(index)
        self.steps.button(index).setChecked(True)
        self.step_title.setText(titles[index])
        self.refresh_btn.setText("上电后刷新" if index == 0 else "刷新资源")
        if index == 3 and not self._session_available:
            self.step_hint.setText("保存后供下次启动使用。已打开的运行器需要手动重新加载工位。")
        else:
            self.step_hint.setText(tips[index])
        if index != 3:
            self.status_label.clear()
            self.status_label.setToolTip("")
        self.back_btn.setVisible(index > 0)
        self.next_btn.setVisible(index < 3)
        self.apply_only_btn.setVisible(index == 3 and self._session_available)
        self.save_btn.setVisible(index == 3)
        self.auto_fill_btn.setVisible(index < 2)
        if index == 1:
            self._update_power_table()
        if index == 1 and self.power_devices_table.currentRow() < 0 and self.power_devices_table.rowCount():
            self.power_devices_table.selectRow(0)
        if index >= 2:
            self._update_routes()
        if index == 3:
            summary = [route.text() for route in self.routes]
            summary.append(f"万用表  {self.dmm_model.currentText()}     /     黑体  {self.blackbody_driver_combo.currentText()}")
            self.review_summary.setText("\n\n".join(summary))
            self.check_readiness()

    def _fit_power_table(self) -> None:
        table = self.power_devices_table
        count = min(5, table.rowCount())
        table.setVisible(count > 0)
        table.setFixedHeight(table.horizontalHeader().height() + 2 + count * table.verticalHeader().defaultSectionSize())

    def _update_power_table(self) -> None:
        table = self.power_devices_table
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            model = table.cellWidget(row, 1)
            if item is None or model is None:
                continue
            uses = [f"{role} CH{spin.value()}" for role, (combo, spin) in
                    zip(("探测器", "制冷机"), self._role_inputs()) if combo.currentText() == item.text().strip()]
            usage = QTableWidgetItem(" / ".join(uses) or "未分配")
            usage.setFlags(usage.flags() & ~Qt.ItemFlag.ItemIsEditable)
            usage.setToolTip(usage.text())
            table.setItem(row, 2, usage)
            model.setProperty("selectedRow", row == table.currentRow())
            model.style().unpolish(model)
            model.style().polish(model)

    def _role_inputs(self):
        return ((self.detector_power_device_combo, self.detector_power_channel),
                (self.cooler_power_device_combo, self.cooler_power_channel))

    def _update_routes(self) -> None:
        try:
            devices, _ = self._power_configuration_overrides()
            issue = ""
        except ValueError as exc:
            devices = {}
            issue = str(exc)
        models = {self.power_devices_table.item(i, 0).text().strip(): self._selected_power_kind(i)
                  for i in range(self.power_devices_table.rowCount()) if self.power_devices_table.item(i, 0)}
        for name, label, (combo, spin) in zip(("探测器", "制冷机"), self.routes, self._role_inputs()):
            device = combo.currentText()
            kind = models.get(device, "")
            spin.setEnabled(bool(kind) and (kind == "it6332a" or spin.value() != 1))
            if not kind:
                manual = name == "探测器" and self.manual_power_check.isChecked()
                label.setText(f"{name}    ·    " + ("人工确认手动供电" if manual else "未绑定程控电源"))
                continue
            capability = "可设置电压与电流" if kind == "it6332a" else "仅开关与回读"
            label.setText(f"{device}  ·  {kind.upper()}  ·  CH{spin.value()}  →  {name}   |   {capability}")
            conn = devices.get(device, {}).get("connection", {})
            endpoint = ""
            if kind in {"it6332a", "udp6730"}:
                try:
                    link = _power_link(kind, conn)
                    if "visa_resource" in link:
                        endpoint = f"VISA    {link['visa_resource']}"
                    else:
                        baud = link.get("baud_rate", 9600 if kind == "udp6730" else 115200)
                        endpoint = f"串口    {link['port']}   ·   {baud} baud"
                except ValueError as exc:
                    endpoint = str(exc)
            elif kind == "dp100":
                driver = conn.get("driver_config")
                serial = driver.get("serial") if isinstance(driver, Mapping) else None
                endpoint = f"USB    序列号 {serial}" if serial else "USB    未指定序列号"
            if endpoint:
                label.setText(label.text() + "\n" + endpoint)
        if issue:
            self.mapping_feedback.setText(f"请修正    {issue}")
            self.mapping_feedback.setStyleSheet("color:#a33924;background:#ffebe6;padding:10px;")
        else:
            self.mapping_feedback.setText("未绑定的用途不会分配程控输出。请按实际接线核对。")
            self.mapping_feedback.setStyleSheet("color:#47627c;padding:8px;")

    def _show_checks(self, findings: list[tuple[str, str]]) -> None:
        while self.check_list.count():
            previous = self.check_list.takeAt(0).widget()
            previous.hide()
            previous.deleteLater()
        colors = {"error": ("错误", "#a33924", "#ffebe6"), "warn": ("提醒", "#885111", "#fff3d9"),
                  "ok": ("通过", "#10695c", "#e0f5ef")}
        for level, message in findings:
            title, ink, fill = colors[level]
            row = QLabel(f"{title}     {message}")
            row.setWordWrap(True)
            row.setTextFormat(Qt.TextFormat.PlainText)
            row.setStyleSheet(f"color:{ink};background:{fill};padding:10px;border-radius:5px;")
            self.check_list.addWidget(row)

    # -- resources ---------------------------------------------------------
    def refresh_resources(self) -> dict[str, list[str]]:
        """Re-enumerate local resources and refill every list, keeping the typed values."""
        if self._background_discovery:
            if not self._scanning:
                self._scanning = True
                self.refresh_btn.setEnabled(False)
                self.auto_fill_btn.setEnabled(False)
                self._update_discovery_hint()
                dll = resolve_sdk_dll(self._station_document or {}, self._station_path)
                QThreadPool.globalInstance().start(_DiscoveryTask(dll, self._discovery))
            return dict(self._resources)
        try:
            resources = dict(self._enumerator() or {})
        except Exception as exc:  # pragma: no cover - a broken backend must not crash the UI
            self._discovery_error = f"资源枚举失败：{exc}"
            resources = {}
        else:
            self._discovery_error = ""
        return self._populate_resources(resources)

    def _finish_discovery(self, resources: dict, names: dict, error: str) -> None:
        self._scanning = False
        self._source_names = names
        self._discovery_error = error
        self.refresh_btn.setEnabled(True)
        self.auto_fill_btn.setEnabled(True)
        self._populate_resources(resources)
        if self.pages.currentIndex() == 3:
            self._show_step(3)

    def _update_discovery_hint(self) -> None:
        if self._scanning:
            self.discovery_hint.setText("正在查找本机资源，保留已配置的端口和采集源…")
            return
        lines = []
        for title, combo, key in (("控制串口", self.detector_port_combo, "com_ports"),
                                  ("采集源", self.fx3_device_combo, "fx3_devices")):
            value = combo.currentText().strip()
            if not value:
                state = "待选择" if self._resources[key] else "待上电或接入"
            elif value in self._resources[key] or value in self._source_names.values():
                state = "已枚举，未连接"
            else:
                state = "未枚举，已保留配置"
            lines.append(f"{title}  {state}")
        self.discovery_hint.setText("     /     ".join(lines) + ("\n" + self._discovery_error if self._discovery_error else ""))

    def _populate_resources(self, resources: dict) -> dict[str, list[str]]:
        previous = self._resources.get("com_ports", [])
        for key in ("com_ports", "visa_resources", "fx3_devices"):
            values = resources.get(key)
            if isinstance(values, (list, tuple)):
                cleaned = [str(item).strip() for item in values if str(item).strip()]
            else:
                cleaned = []
            self._resources[key] = cleaned
        self._fill_combo(self.detector_port_combo, self._resources["com_ports"])
        for combo in (self.udp_serial, self.it_serial, self.bb_serial, self.dmm_serial):
            self._fill_combo(combo, self._resources["com_ports"])
        self._fill_combo(self.dmm_resource_combo, self._resources["visa_resources"])
        self._fill_combo(self.fx3_device_combo, self._resources["fx3_devices"])
        for i in range(self.fx3_device_combo.count()):
            path = self.fx3_device_combo.itemText(i)
            if path in self._source_names:
                self.fx3_device_combo.setItemData(i, self._source_names[path], Qt.ItemDataRole.ToolTipRole)
        self._update_discovery_hint()
        if hasattr(self, "power_visa_combo"):
            self._fill_combo(self.power_visa_combo, self._resources["visa_resources"])
        com_count = len(self._resources["com_ports"])
        visa_count = len(self._resources["visa_resources"])
        new_ports = [p for p in self._resources["com_ports"] if p not in previous]
        suffix = "    新增串口 " + "、".join(new_ports) if new_ports and self._has_scanned else ""
        self._has_scanned = True
        self.status_label.setText(
            f"已枚举 {com_count} 个串口 / {visa_count} 个 VISA 资源 / "
            f"{len(self._resources['fx3_devices'])} 个采集源{suffix}"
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
            else:
                combo.setCurrentIndex(-1)
        finally:
            combo.blockSignals(previous)

    # -- values ------------------------------------------------------------
    def load_snapshot(self, snapshot: Mapping[str, Any] | None) -> None:
        """Pre-fill every field from a ``station_config_snapshot()`` mapping."""
        data = dict(snapshot or {})
        self.detector_port_combo.setCurrentText(str(data.get(FIELD_DETECTOR_PORT) or ""))
        self.detector_profile_edit.setText(str(data.get(FIELD_DETECTOR_PROFILE) or ""))
        self._load_power_configuration(data)
        serial = data.get("dmm_transport") == "serial"
        address = str(data.get(FIELD_DMM_RESOURCE) or "")
        model = data.get("dmm_model") or ("dmm6500" if serial or address else "none")
        self.dmm_model.setCurrentIndex(max(0, self.dmm_model.findData(model)))
        self.dmm_mode.setCurrentIndex(int(serial))
        self.dmm_resource_combo.setCurrentText("" if serial else address)
        self.dmm_serial.setCurrentText(address if serial else "")
        self.dmm_baud.setValue(int(data.get("dmm_baud_rate") or 115200))
        self.fx3_device_combo.setCurrentText(str(data.get(FIELD_FX3_DEVICE) or ""))
        driver_text = str(data.get(FIELD_BLACKBODY_DRIVER) or "").strip().lower()
        if not driver_text and data.get(FIELD_BLACKBODY_HOST) and FIELD_BLACKBODY_DRIVER not in data:
            driver_text = "pcn7-lt"
        idx = self.blackbody_driver_combo.findText(driver_text)
        self.blackbody_driver_combo.setCurrentIndex(idx if idx >= 0 else 0)
        host = str(data.get(FIELD_BLACKBODY_HOST) or "")
        self.sr_link.setCurrentIndex(int(data.get("blackbody_transport") == "udp"))
        self.bb_serial.setCurrentText(host if self._sr_serial() else "")
        self.bb_baud.setValue(int(data.get("blackbody_baud_rate") or 115200))
        self.blackbody_host_edit.setText("" if self._sr_serial() else host)
        self.blackbody_port_edit.setText(str(data.get(FIELD_BLACKBODY_PORT) or ("5200" if driver_text == "sr800n" else "")))
        previous = self.manual_power_check.blockSignals(True)
        try:
            self.manual_power_check.setChecked(bool(data.get(FIELD_MANUAL_POWER)))
        finally:
            self.manual_power_check.blockSignals(previous)
        self._on_manual_power_toggled(self.manual_power_check.isChecked())
        self._snapshot = data

    def _blackbody_kind(self) -> str:
        return self.blackbody_driver_combo.currentText() if self.blackbody_driver_combo.currentIndex() > 0 else ""

    def _sr_serial(self) -> bool:
        return self.blackbody_driver_combo.currentText() == "sr800n" and self.sr_link.currentIndex() == 0

    def overrides(self) -> dict[str, Any]:
        """Every edited value, keyed like :data:`STATION_OVERRIDE_KEYS` (empty = clear)."""
        power_devices, power_roles = self._power_configuration_overrides()
        meter = self.dmm_model.currentData()
        meter_address = self.dmm_serial.currentText() if self.dmm_mode.currentIndex() else self.dmm_resource_combo.currentText()
        bb = self._blackbody_kind()
        return {
            FIELD_DETECTOR_PORT: self.detector_port_combo.currentText().strip(),
            FIELD_DETECTOR_PROFILE: self.detector_profile_edit.text().strip(),
            "power_devices": power_devices,
            "power_roles": power_roles,
            FIELD_MANUAL_POWER: bool(self.manual_power_check.isChecked()),
            "dmm_model": meter,
            "dmm_transport": "serial" if self.dmm_mode.currentIndex() else "visa",
            "dmm_baud_rate": self.dmm_baud.value(),
            FIELD_DMM_RESOURCE: meter_address.strip() if meter != "none" else "",
            FIELD_FX3_DEVICE: self.fx3_device_combo.currentText().strip(),
            FIELD_BLACKBODY_DRIVER: bb,
            "blackbody_baud_rate": self.bb_baud.value(),
            "blackbody_transport": "serial" if self._sr_serial() else "udp" if bb == "sr800n" else "tcp",
            FIELD_BLACKBODY_HOST: self.bb_serial.currentText().strip() if self._sr_serial() else self.blackbody_host_edit.text().strip() if bb else "",
            FIELD_BLACKBODY_PORT: "" if not bb or self._sr_serial() else self.blackbody_port_edit.text().strip(),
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
                "dmm_model", "dmm_transport", "dmm_baud_rate", "blackbody_baud_rate", "blackbody_transport",
                FIELD_FX3_DEVICE,
                FIELD_BLACKBODY_DRIVER,
                FIELD_BLACKBODY_HOST,
                FIELD_BLACKBODY_PORT,
            )
            if self._snapshot.get(key) not in (None, "")
        }

    def _load_power_configuration(self, data: Mapping[str, Any]) -> None:
        devices = data.get("power_devices")
        roles = data.get("power_roles")
        self.power_devices_table.setCurrentCell(-1, -1)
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
            lambda value: self._on_power_model_changed(id_item.row(), value)
        )
        model.activated.connect(lambda *_: self.power_devices_table.selectRow(id_item.row()))
        self.power_devices_table.setCellWidget(row, 1, model)
        id_item.setData(Qt.ItemDataRole.UserRole + 2, copy.deepcopy(dict(extras or {})))
        id_item.setData(Qt.ItemDataRole.UserRole + 3, device_id)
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
            "udp6730": {"port": "", "baud_rate": 9600},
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
            self.connection_title.setText(f"连接参数    /    {kind.upper()}")
            self._load_structured_power_form(kind, text)

    def _selected_power_kind(self, row: int | None = None) -> str:
        target_row = self._power_device_selected_row if row is None else row
        if target_row < 0 or target_row >= self.power_devices_table.rowCount():
            return ""
        widget = self.power_devices_table.cellWidget(target_row, 1)
        if isinstance(widget, QComboBox):
            return widget.currentText().strip().lower()
        item = self.power_devices_table.item(target_row, 0)
        return str(item.data(Qt.ItemDataRole.UserRole + 1) or "").strip().lower() if item else ""

    def _load_structured_power_form(self, kind: str, raw_json: str) -> None:
        """Populate the structured fields for the selected power model (no hardware I/O)."""
        if self._syncing_power_conn:
            return
        self._syncing_power_conn = True
        try:
            try:
                parsed = json.loads(raw_json or "{}")
            except (TypeError, json.JSONDecodeError):
                parsed = {}
            data = parsed if isinstance(parsed, dict) else {}
            if kind == "it6332a":
                self.power_form_stack.setCurrentIndex(1)
                self._fill_combo(self.power_visa_combo, self._resources.get("visa_resources", []))
                self.it_mode.setCurrentIndex(int("port" in data))
                self.power_visa_combo.setCurrentText(str(data.get("visa_resource") or data.get("visa") or data.get("address") or data.get("resource") or ""))
                self.it_serial.setCurrentText(str(data.get("port") or ""))
                self.it_baud.setValue(data["baud_rate"] if type(data.get("baud_rate")) is int else 115200)
            elif kind == "udp6730":
                self.power_form_stack.setCurrentIndex(2)
                self.udp_serial.setCurrentText(str(data.get("port") or "") if isinstance(data.get("port"), str) else "")
                self.udp_baud.setValue(data["baud_rate"] if type(data.get("baud_rate")) is int else 9600)
            elif kind in {"dp100", "external-power"}:
                self.power_form_stack.setCurrentIndex(3)
                drv_cfg = data.get("driver_config")
                cfg = drv_cfg if isinstance(drv_cfg, dict) else {}
                self.power_driver_path_edit.setText(str(data.get("driver_path") or ""))
                self.power_serial_edit.setText(str(cfg.get("serial") or ""))
                self.power_dll_path_edit.setText(str(cfg.get("dll_path") or ""))
                try:
                    timeout_val = int(cfg.get("timeout_ms", 3000))
                    if 100 <= timeout_val <= 60000:
                        self.power_timeout_spin.setValue(timeout_val)
                except (TypeError, ValueError):
                    self.power_timeout_spin.setValue(3000)
            else:
                self.power_form_stack.setCurrentIndex(0)
        finally:
            self._syncing_power_conn = False

    def _sync_json_from_structured_form(self, *_args: Any) -> None:
        """Merge edits from structured fields into ``powerConnectionJson`` preserving extras."""
        if self._syncing_power_conn or self._power_device_selected_row < 0:
            return
        kind = self._selected_power_kind()
        if kind not in {"it6332a", "udp6730", "dp100", "external-power"}:
            return
        try:
            current = json.loads(self.power_connection_edit.toPlainText() or "{}")
            data = current if isinstance(current, dict) else {}
        except (TypeError, json.JSONDecodeError):
            data = {}
        if kind in {"it6332a", "udp6730"}:
            for key in ("host", "ip", "address", "port", "tcp_port", "visa", "visa_resource", "resource"):
                data.pop(key, None)
            if kind == "it6332a" and self.it_mode.currentIndex() == 0:
                for key in ("baud_rate", "data_bits", "parity", "stop_bits"):
                    data.pop(key, None)
                data["visa_resource"] = self.power_visa_combo.currentText().strip()
            else:
                port, baud = (self.it_serial, self.it_baud) if kind == "it6332a" else (self.udp_serial, self.udp_baud)
                data.update(port=port.currentText().strip(), baud_rate=baud.value())
        else:
            drv_path = self.power_driver_path_edit.text().strip()
            dll_path = self.power_dll_path_edit.text().strip() or drv_path
            data["driver_path"] = drv_path
            data["driver_id"] = kind
            cfg = dict(data.get("driver_config")) if isinstance(data.get("driver_config"), dict) else {}
            cfg["dll_path"] = dll_path
            cfg["serial"] = self.power_serial_edit.text().strip()
            cfg["timeout_ms"] = int(self.power_timeout_spin.value())
            data["driver_config"] = cfg
        self._syncing_power_conn = True
        try:
            self.power_connection_edit.setPlainText(json.dumps(data, ensure_ascii=False, indent=2))
        finally:
            self._syncing_power_conn = False

    def _sync_structured_form_from_json(self) -> None:
        if self._syncing_power_conn or self._power_device_selected_row < 0:
            return
        kind = self._selected_power_kind()
        self._load_structured_power_form(kind, self.power_connection_edit.toPlainText())

    def _browse_power_file(self, target: QLineEdit) -> None:
        start_dir = str(self._station_path.parent) if self._station_path is not None else ""
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择电源驱动 / 桥接 DLL",
            start_dir,
            "动态库 (*.dll *.so *.dylib);;所有文件 (*.*)",
        )
        if path:
            target.setText(path)

    def auto_fill_resources(self) -> dict[str, str]:
        """Fill only *empty* station fields from enumerated local resources (never opens hardware)."""
        filled: dict[str, str] = {}
        notes: list[str] = []
        com_ports = list(self._resources.get("com_ports") or [])
        visa_list = list(self._resources.get("visa_resources") or [])
        fx3_list = list(self._resources.get("fx3_devices") or [])

        if not self.detector_port_combo.currentText().strip() and com_ports:
            if len(com_ports) == 1:
                self.detector_port_combo.setCurrentText(com_ports[0])
                filled[FIELD_DETECTOR_PORT] = com_ports[0]
            else:
                notes.append("存在多个串口，请手动选择探测器控制口")
        if self.dmm_model.currentData() == "dmm6500" and not self.dmm_mode.currentIndex() and not self.dmm_resource_combo.currentText().strip() and visa_list:
            dmm_hits = [v for v in visa_list if "0X05E6" in v.upper() or "6500" in v]
            pick = dmm_hits[0] if dmm_hits else (visa_list[0] if len(visa_list) == 1 else "")
            if pick:
                self.dmm_resource_combo.setCurrentText(pick)
                filled[FIELD_DMM_RESOURCE] = pick
        if not self.fx3_device_combo.currentText().strip() and len(fx3_list) == 1 and not self._background_discovery:
            pick = fx3_list[0]
            self.fx3_device_combo.setCurrentText(pick)
            filled[FIELD_FX3_DEVICE] = pick
        if self._selected_power_kind() == "it6332a" and not self.it_mode.currentIndex() and not self.power_visa_combo.currentText().strip():
            used = {self.dmm_resource_combo.currentText().strip()}
            candidates = [v for v in visa_list if v not in used and "6332" in v.upper()]
            if len(candidates) == 1:
                self.power_visa_combo.setCurrentText(candidates[0])
                filled["power_visa"] = candidates[0]

        if filled:
            detail = "，".join(f"{k}={v}" for k, v in filled.items())
            suffix = f"（{'；'.join(notes)}）" if notes else ""
            self.status_label.setText(f"已自动填入空缺项：{detail}{suffix}")
        else:
            self.status_label.setText("；".join(notes) or "没有可自动填入的空缺资源（已有配置不会被覆盖）")
        return filled

    def check_readiness(self) -> list[tuple[str, str]]:
        """Run the read-only station configuration check and show a concise summary."""
        base_dir = self._station_path.parent if self._station_path is not None else Path.cwd()
        try:
            findings = validate_station_readiness(
                self.overrides(), self._resources, base_dir=base_dir
            )
        except Exception as exc:
            self.status_label.setText(f"自检失败：{exc}")
            self.status_label.setToolTip(str(exc))
            self._show_checks([("error", str(exc))])
            return [("error", str(exc))]
        if not any(level == "error" for level, _ in findings):
            try:
                self.merged_station()
            except ValueError as exc:
                findings.append(("error", str(exc)))
        if self._scanning:
            findings.append(("warn", "正在刷新资源，请等待枚举完成"))
        elif self._discovery_error:
            findings.append(("warn", self._discovery_error))
        capture = self.fx3_device_combo.currentText().strip()
        if not capture or (capture not in self._resources["fx3_devices"] and capture not in self._source_names.values()):
            findings.append(("warn", "采集源待确认。可先配置供电，上电后刷新并选择实际采集源。"))
        self._show_checks(findings)
        errors = [msg for lvl, msg in findings if lvl == "error"]
        warns = [msg for lvl, msg in findings if lvl == "warn"]
        oks = [msg for lvl, msg in findings if lvl == "ok"]
        if errors:
            summary = f"自检发现 {len(errors)} 项错误 / {len(warns)} 项提醒：{errors[0]}"
        elif warns:
            summary = f"自检通过（含 {len(warns)} 项提醒）：{warns[0]}"
        else:
            summary = f"自检全部通过（{len(oks)} 项就绪，未上电未开设备）"
        self.status_label.setText(summary)
        self.status_label.setToolTip("\n".join(f"[{lvl}] {msg}" for lvl, msg in findings))
        return findings

    def _save_power_connection(self, row: int) -> None:
        if row < 0 or row >= self.power_devices_table.rowCount():
            return
        item = self.power_devices_table.item(row, 0)
        if item is not None:
            item.setData(Qt.ItemDataRole.UserRole, self.power_connection_edit.toPlainText())

    def _on_power_device_selected(self, row: int, _column: int, previous_row: int, _previous_column: int) -> None:
        self.remove_power_device_btn.setEnabled(row >= 0)
        self._save_power_connection(previous_row)
        if row < 0:
            self._syncing_power_conn = True
            try:
                self.power_connection_edit.clear()
                self.power_form_stack.setCurrentIndex(0)
            finally:
                self._syncing_power_conn = False
            self.connection_title.setText("连接参数")
            self.power_connection_edit.setEnabled(False)
            self.power_form_stack.setEnabled(False)
            self._power_device_selected_row = -1
            return
        self._power_device_selected_row = row
        self._update_power_table()
        item = self.power_devices_table.item(row, 0)
        text = str(item.data(Qt.ItemDataRole.UserRole) or "{}") if item else "{}"
        self.power_connection_edit.setEnabled(True)
        self.power_form_stack.setEnabled(True)
        self._syncing_power_conn = True
        try:
            self.power_connection_edit.setPlainText(text)
        finally:
            self._syncing_power_conn = False
        self.connection_title.setText(f"连接参数    /    {self._selected_power_kind(row).upper()}")
        self._load_structured_power_form(self._selected_power_kind(row), text)

    def _device_edited(self, row: int, column: int) -> None:
        item = self.power_devices_table.item(row, column)
        if column != 0 or item is None:
            return
        previous = item.data(Qt.ItemDataRole.UserRole + 3)
        name = item.text().strip()
        if previous == name:
            return
        targets = [combo for combo, _ in self._role_inputs() if previous and combo.currentText() == previous]
        item.setData(Qt.ItemDataRole.UserRole + 3, name)
        self._refresh_power_role_options()
        for combo in targets:
            combo.setCurrentText(name)
        if previous is not None:
            self._update_power_table()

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
        self.power_devices_table.item(row, 0).setData(Qt.ItemDataRole.UserRole + 4, f"power_{index}")
        self.power_devices_table.selectRow(row)
        self._refresh_power_role_options()

    def _remove_power_device(self) -> None:
        row = self.power_devices_table.currentRow()
        if row < 0:
            return
        self._save_power_connection(row)
        self.power_devices_table.blockSignals(True)
        try:
            self.power_devices_table.removeRow(row)
            next_row = min(row, self.power_devices_table.rowCount() - 1)
            if next_row >= 0:
                self.power_devices_table.selectRow(next_row)
        finally:
            self.power_devices_table.blockSignals(False)
        self._on_power_device_selected(next_row, 0, -1, 0)
        self._refresh_power_role_options()

    def _power_configuration_overrides(self) -> tuple[dict[str, Any], dict[str, Any]]:
        self._save_power_connection(self._power_device_selected_row)
        devices: dict[str, Any] = {}
        for row in range(self.power_devices_table.rowCount()):
            item = self.power_devices_table.item(row, 0)
            model = self.power_devices_table.cellWidget(row, 1)
            device_id = item.text().strip() if item else ""
            if not device_id or device_id == "不绑定":
                raise ValueError("电源设备 ID 不能为空或使用保留名称“不绑定”")
            if device_id in devices:
                raise ValueError(f"电源设备 ID 重复：{device_id}")
            try:
                connection = json.loads(str(item.data(Qt.ItemDataRole.UserRole) or "{}"))
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError(f"电源设备 {device_id} 的 connection JSON 无效：{exc}") from exc
            if not isinstance(connection, dict):
                raise ValueError(f"电源设备 {device_id} 的 connection 必须是 JSON 对象")
            if (item.data(Qt.ItemDataRole.UserRole + 4) == device_id
                    and model.currentText() == "it6332a" and not connection
                    and all(combo.currentText() != device_id for combo, _ in self._role_inputs())):
                # A new, untouched, unassigned row is only an editor placeholder.
                continue
            extras = copy.deepcopy(item.data(Qt.ItemDataRole.UserRole + 2) or {})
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

        roles = {
            "detector": role(self.detector_power_device_combo, self.detector_power_channel),
            "cooler": role(self.cooler_power_device_combo, self.cooler_power_channel),
        }
        _validate_power_roles(roles, devices)
        return devices, roles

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
        if not checked and self.status_label.text() == MANUAL_POWER_WARNING:
            self.status_label.clear()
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
