"""工位资源配置 dialog: resource enumeration, session-only apply, local save, interlock.

The dialog exists so an operator never has to hand-edit ``station.local.json``. These tests
drive it fully offscreen (fake enumerator, no hardware) and pin the two safety-critical
properties:

* "仅应用到当前会话" never touches the disk;
* "保存到本地" writes an atomic, git-ignored ``station.local.json`` a real
  ``DirectHardwareSession`` can load;
* the manual-supply acknowledgement is the **only** way a detector without a programmable
  rail may receive CC writes, and it is reported as ``power_interlock="manual_confirmed"``
  (the default stays a hard refusal).
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QPushButton

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ProjectSpec,
    WidgetSpec,
)
from ir_test_runner import direct_hardware
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import (
    DirectHardwareSession,
    merge_station_overrides,
)
from ir_test_runner.station_config_dialog import (
    DIALOG_OBJECT_NAME,
    DIALOG_TITLE,
    MANUAL_POWER_WARNING,
    StationConfigDialog,
    default_station_file,
    enumerate_local_resources,
    write_station_document,
)
from ir_test_runner.ws_runner_window import WsRunnerWindow

SRC = Path(__file__).resolve().parents[1] / "src"
DIRECT_HARDWARE_PATH = SRC / "ir_test_runner" / "direct_hardware.py"

FAKE_RESOURCES = {
    "com_ports": ["COM4", "COM5"],
    "visa_resources": ["USB0::0x05E6::0x6500::INSTR"],
    "fx3_devices": ["0"],
}


# --------------------------------------------------------------------- helpers
def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _snapshot(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "station_path": "",
        "detector_port": "COM3",
        "detector_profile": "config/tc002a.profile.jsonc",
        "cooler_power_port": "COM7",
        "detector_power_port": "DP100-SN1",
        "power_devices": {
            "pwr_cooler": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}},
            "pwr_det": {
                "kind": "dp100",
                "connection": {
                    "driver_path": "drivers/dp100_bridge.dll",
                    "driver_id": "dp100",
                    "driver_config": {
                        "dll_path": "drivers/dp100_bridge.dll",
                        "serial": "DP100-SN1",
                        "timeout_ms": 3000,
                    },
                },
            },
        },
        "power_roles": {
            "cooler": {"device_id": "pwr_cooler", "channel": 1},
            "detector": {"device_id": "pwr_det", "channel": 1},
        },
        "manual_power_confirmed": False,
        "dmm_resource": "USB0::OLD::INSTR",
        "fx3_device": "0",
        "blackbody_host": "10.0.0.5",
        "blackbody_port": "5000",
    }
    base.update(overrides)
    return base


STATION_DOCUMENT: dict[str, object] = {
    "station_id": "dialog-station",
    "detector": {"kind": "tc002a", "location": "COM3", "device_id": "det_1"},
    "devices": {
        "det_1": {"kind": "detector", "location": "COM3"},
        "cam_1": {"kind": "camera", "location": "usb0"},
    },
    "power": {
        "cooler": {"kind": "udp6730", "device_id": "pwr_cooler", "connection": {"port": "COM7"}},
        "detector": {
            "kind": "dp100",
            "device_id": "pwr_det",
            "channel": 1,
            "connection": {
                "driver_path": "drivers/dp100_bridge.dll",
                "driver_id": "dp100",
                "driver_config": {"dll_path": "drivers/dp100_bridge.dll", "serial": "DP100-SN1", "timeout_ms": 3000},
            },
        },
    },
    "dmm": {"kind": "dmm6500", "visa_resource": "USB0::OLD::INSTR"},
    "capture": {"backend": "fx3", "device": "0"},
    "blackbody": {"kind": "pcn7-lt", "connection": {"host": "10.0.0.5", "port": 5000}},
}


def _dialog(tmp_path: Path, **kwargs: object) -> StationConfigDialog:
    _app()
    dialog = StationConfigDialog(
        kwargs.pop("snapshot", _snapshot()),
        station_document=kwargs.pop("station_document", STATION_DOCUMENT),
        save_path=kwargs.pop("save_path", tmp_path / "config" / "station.local.json"),
        **kwargs,
    )
    dialog.show()
    QApplication.processEvents()
    return dialog


def _session_with_station(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> DirectHardwareSession:
    """Hardware-mode session whose detector has **no** programmable supply binding."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "tc002a.profile.jsonc").write_text(
        '{"model": "tc002a", /* comment */ "itr": 0}', encoding="utf-8"
    )
    station = {
        "station_id": "manual-power-station",
        "devices": {},
        "detector": {
            "kind": "tc002a",
            "location": "COM3",
            "boot_wait_ms": 0,
            "serial_settle_ms": 0,
        },
    }
    path = tmp_path / "station.local.json"
    path.write_text(json.dumps(station, ensure_ascii=False, indent=2), encoding="utf-8")
    return DirectHardwareSession(path)


class _ManualPowerDriver:
    """Detector driver stub that records the interlock arguments it received."""

    instances: list["_ManualPowerDriver"] = []

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        _ManualPowerDriver.instances.append(self)

    def set_gpol(
        self,
        detector_cfg: dict[str, object],
        station_dir: str,
        *,
        voltage_v: float,
        profile: object = None,
        require_power_interlock: bool = False,
        power_ready: object = None,
    ) -> dict[str, object]:
        self.calls.append(
            {
                "require_power_interlock": require_power_interlock,
                "power": dict(detector_cfg or {}).get("power"),
                "power_ready": power_ready,
                "voltage_v": voltage_v,
                "station_dir": station_dir,
                "profile": profile,
            }
        )
        return {"ack_ok": True, "writes": 1}


@pytest.fixture
def manual_driver(monkeypatch: pytest.MonkeyPatch) -> type[_ManualPowerDriver]:
    from types import SimpleNamespace

    _ManualPowerDriver.instances.clear()
    monkeypatch.setattr(
        direct_hardware,
        "_driver_module",
        lambda: SimpleNamespace(DetectorDriver=_ManualPowerDriver),
    )
    return _ManualPowerDriver


# ------------------------------------------------------------ resource enumeration
def test_guided_mapping_tracks_device_identity_and_output_conflicts(tmp_path: Path) -> None:
    dialog = _dialog(tmp_path, enumerator=lambda: {}, snapshot={
        "power_devices": {
            "spare": {"kind": "dp100", "connection": {}},
            "supply": {"kind": "it6332a", "connection": {"visa": "mock"}, "label": "bench"},
        },
        "power_roles": {
            "detector": {"device_id": "supply", "channel": 1},
            "cooler": {"device_id": "supply", "channel": 2},
        },
    })
    try:
        dialog.next_btn.click()
        assert dialog.pages.currentIndex() == 1
        dialog.remove_power_device_btn.click()
        table = dialog.power_devices_table
        table.item(0, 0).setText("renamed")
        dialog.next_btn.click()
        assert dialog.detector_power_device_combo.currentText() == "renamed"
        assert dialog.overrides()["power_devices"]["renamed"]["label"] == "bench"
        assert "CH2" in dialog.routes[1].text() and "mock" in dialog.routes[1].text()
        dialog.cooler_power_channel.setValue(1)
        assert "不能共用" in dialog.mapping_feedback.text()
        dialog.next_btn.click()
        assert dialog.check_list.count() == 1
        assert "不能共用" in dialog.check_list.itemAt(0).widget().text()
        dialog.steps.button(1).click()
        table.cellWidget(0, 1).setCurrentText("udp6730")
        dialog.udp_serial.setCurrentText("mock-supply")
        dialog.steps.button(2).click()
        dialog.cooler_power_device_combo.setCurrentIndex(0)
        assert not dialog.detector_power_channel.isEnabled()
        assert "仅开关" in dialog.routes[0].text()
        assert "mock-supply" in dialog.routes[0].text()
        dialog.check_config_btn.click()
        assert dialog.pages.currentIndex() == 3
        assert "UDP6730" in dialog.review_summary.text()
        assert dialog.saved_path is None
    finally:
        dialog.close()


def test_serial_station_guide_preserves_real_endpoint_schema(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    serial = {"port": "mock-power", "baud_rate": 9600, "timeout_ms": 1500}
    session.station = {
        "detector": {"connection": {"port": "mock-control", "baud_rate": 115200}},
        "devices": {"cool": {"driver": "udp6730", "connection": serial}},
        "power": {"cooler": {"device_id": "cool", "channel": 1}},
    }
    dialog = _dialog(tmp_path, snapshot=session.station_config_snapshot(),
                     station_document=session.station,
                     enumerator=lambda: {"com_ports": ["other", "mock-control", "mock-power"]})
    try:
        dialog._show_step(1)
        assert dialog.udp_serial.currentText() == "mock-power"
        assert dialog.detector_port_combo.currentText() == "mock-control"
        dialog._add_power_device()
        dialog._show_step(3)
        assert "mock-power" in dialog.review_summary.text()
        assert not any(level == "error" for level, _ in dialog.check_readiness())
        assert set(dialog.merged_station()["devices"]) == {"cool"}
        assert dialog.merged_station()["devices"]["cool"]["connection"] == serial
        dialog.detector_port_combo.setCurrentText("mock-power")
        with pytest.raises(ValueError, match="不能共用串口"):
            dialog.merged_station()
        dialog.detector_port_combo.clearEditText()
        dialog.auto_fill_resources()
        assert not dialog.detector_port_combo.currentText()
        dialog.detector_port_combo.setCurrentText("other")
        assert dialog.merged_station()["detector"]["connection"]["port"] == "other"
        dialog.power_devices_table.selectRow(0)
        dialog.power_connection_edit.setPlainText(json.dumps({"host": "unit", "tcp_port": 5026}))
        with pytest.raises(ValueError, match="串口"):
            dialog.merged_station()
    finally:
        dialog.close()


def test_instrument_transports_round_trip_and_drop_inactive_fields(tmp_path):
    dialog = _dialog(tmp_path, snapshot={}, station_document={}, enumerator=lambda: {})
    try:
        dialog._add_power_device()
        dialog.it_mode.setCurrentIndex(1)
        dialog.it_serial.setCurrentText("mock-it")
        dialog.dmm_model.setCurrentIndex(dialog.dmm_model.findData("dmm6500"))
        dialog.dmm_mode.setCurrentIndex(1)
        dialog.dmm_serial.setCurrentText("mock-meter")
        dialog.blackbody_driver_combo.setCurrentText("sr800n")
        dialog.bb_serial.setCurrentText("mock-sr")
        station = dialog.merged_station()
        assert station["devices"]["power_1"]["connection"] == {"port": "mock-it", "baud_rate": 115200}
        assert station["dmm"]["connection"] == {"port": "mock-meter", "baud_rate": 115200}
        assert station["blackbody"]["connection"] == {"port": "mock-sr", "baud_rate": 115200}
        dialog.dmm_serial.setCurrentText("mock-sr")
        with pytest.raises(ValueError, match="不能共用串口"):
            dialog.merged_station()
        dialog.it_mode.setCurrentIndex(0)
        dialog.power_visa_combo.setCurrentText("fake-visa")
        dialog.dmm_mode.setCurrentIndex(0)
        dialog.dmm_resource_combo.setCurrentText("fake-meter")
        dialog.sr_link.setCurrentIndex(1)
        dialog.blackbody_host_edit.setText("sr.example")
        switched = merge_station_overrides(station, dialog.overrides())
        assert switched["devices"]["power_1"]["connection"] == {"visa_resource": "fake-visa"}
        assert switched["blackbody"]["connection"] == {"host": "sr.example", "udp_port": 5200}
        assert switched["dmm"] == {"kind": "dmm6500", "visa_resource": "fake-meter"}
        session = DirectHardwareSession(None)
        session.station = switched
        dialog.load_snapshot(session.station_config_snapshot())
        assert dialog.sr_link.currentIndex() == 1
        assert dialog.blackbody_host_edit.text() == "sr.example"
        for kind in ("dcn1000", "pcn7-lt", "arui200"):
            dialog.blackbody_driver_combo.setCurrentText(kind)
            dialog.blackbody_host_edit.setText("unit.example")
            conn = dialog.merged_station()["blackbody"]["connection"]
            assert conn == {"host": "unit.example", ("tcp_port" if kind == "pcn7-lt" else "port"): 2101}
    finally:
        dialog.close()


def test_optional_devices_can_be_cleared_and_never_probed(tmp_path, monkeypatch):
    dialog = _dialog(tmp_path, enumerator=lambda: FAKE_RESOURCES)
    try:
        dialog.dmm_model.setCurrentIndex(0)
        dialog.blackbody_driver_combo.setCurrentIndex(0)
        dialog.auto_fill_resources()
        assert dialog.dmm_mode.isHidden()
        assert dialog.blackbody_host_edit.isHidden()
        assert dialog.overrides()["dmm_resource"] == ""
        assert dialog.overrides()["blackbody_host"] == ""
        session = DirectHardwareSession(None)
        session.station = dialog.merged_station()
        assert session.station["blackbody"] == session.station["dmm"] == {"enabled": False}
        dialog.load_snapshot(session.station_config_snapshot())
        assert dialog.dmm_model.currentText() == dialog.blackbody_driver_combo.currentText() == "未接入"
        session.mode = "hardware"
        for attr in ("_ensure_sdk", "_ensure_dmm"):
            monkeypatch.setattr(session, attr, lambda *_: pytest.fail("unexpected device access"))
        for read in (session.dmm_read, session.blackbody_wait_stable):
            with pytest.raises(RuntimeError, match="未接入"):
                read(RunContext(), {})
        dialog.dmm_model.setCurrentIndex(dialog.dmm_model.findData("scpi"))
        dialog.dmm_resource_combo.setCurrentText("mock-visa")
        assert dialog.dmm_mode.isHidden() and not dialog.dmm_resource_combo.isHidden()
        assert dialog.merged_station()["dmm"] == {"kind": "scpi", "visa_resource": "mock-visa"}
        dialog._show_step(1)
        assert dialog.power_devices_table.verticalHeader().isHidden()
        assert {dialog.power_devices_table.item(i, 2).text() for i in range(2)} == {"探测器 CH1", "制冷机 CH1"}
    finally:
        dialog.close()


def test_enumerate_local_resources_degrades_gracefully() -> None:
    resources = enumerate_local_resources()
    assert set(resources) == {"com_ports", "visa_resources", "fx3_devices"}
    for key, values in resources.items():
        assert isinstance(values, list)
        assert all(isinstance(item, str) and item.strip() for item in values)
    # Without a station SDK there is no evidence for any DirectShow source.
    assert resources["fx3_devices"] == []


def test_offline_refresh_keeps_saved_paths_without_reporting_them_online(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    session.station = {"detector": {"connection": {"port": "mock-control"}},
                       "capture": {"backend": "fx3", "name": "camera-path"}}
    resources = {"com_ports": ["other"], "fx3_devices": []}
    dialog = _dialog(tmp_path, snapshot=session.station_config_snapshot(),
                     station_document=session.station, enumerator=lambda: resources)
    try:
        assert "未枚举" in dialog.discovery_hint.text()
        resources.update(com_ports=["other", "mock-control"], fx3_devices=["camera-path"])
        dialog.refresh_btn.click()
        assert "新增串口 mock-control" in dialog.status_label.text()
        assert dialog.discovery_hint.text().count("已枚举") == 2
        resources.update(com_ports=[], fx3_devices=[])
        assert not dialog.refresh_resources()["com_ports"]
        assert dialog.discovery_hint.text().count("未枚举") == 2
        assert dialog.merged_station()["capture"] == session.station["capture"]
        dialog.fx3_device_combo.setCurrentText("replacement-path")
        assert dialog.merged_station()["capture"]["name"] == "replacement-path"
    finally:
        dialog.close()


def test_async_discovery_does_not_open_capture(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import QThreadPool
    from ir_test_runner import hardware_drivers, station_config_dialog as config

    monkeypatch.setattr(config, "resolve_sdk_dll", lambda *_: tmp_path / "fake")
    monkeypatch.setattr(config, "enumerate_local_resources", lambda: {"com_ports": ["port-A"]})
    monkeypatch.setattr(hardware_drivers, "list_directshow_sources", lambda _: {"usb-id": "FX3"})
    dialog = _dialog(tmp_path, station_path=tmp_path / "mock.json", snapshot={})
    try:
        assert QThreadPool.globalInstance().waitForDone(3000)
        QApplication.processEvents()
        assert dialog.refresh_btn.isEnabled()
        assert dialog.fx3_device_combo.itemText(0) == "usb-id"
        assert dialog.fx3_device_combo.currentText() == ""
    finally:
        dialog.close()


def test_merge_station_overrides_maps_every_field_purely() -> None:
    station = json.loads(json.dumps(STATION_DOCUMENT))
    merged = merge_station_overrides(
        station,
        {
            "detector_port": "COM9",
            "detector_profile": "",
            "cooler_power_port": "COM8",
            "detector_power_port": "DP100-SN2",
            "manual_power_confirmed": True,
            "dmm_resource": "USB0::0x05E6::0x6500::INSTR",
            "fx3_device": "1",
            "blackbody_host": "192.168.1.9",
            "blackbody_port": "8000",
        },
    )
    assert merged["detector"]["location"] == "COM9"
    # An empty text clears the value instead of storing "".
    assert "profile" not in merged["detector"]
    assert merged["devices"]["det_1"]["location"] == "COM9"
    assert merged["devices"]["cam_1"]["location"] == "usb0"
    assert merged["power"]["cooler"]["connection"]["port"] == "COM8"
    # A serial-addressed rail (DP100 driver_config) keeps both keys in sync.
    assert merged["power"]["detector"]["connection"]["driver_config"]["serial"] == "DP100-SN2"
    assert merged["manual_power_confirmed"] is True
    assert merged["dmm"]["visa_resource"] == "USB0::0x05E6::0x6500::INSTR"
    assert merged["capture"]["device"] == "1"
    assert merged["blackbody"]["connection"] == {"host": "192.168.1.9", "tcp_port": 8000}
    # No power setpoint is ever invented by the dialog mapping.
    assert "voltage_v" not in merged["power"]["detector"]
    assert "current_a" not in merged["power"]["detector"]
    # The input document is not mutated.
    assert station["detector"]["location"] == "COM3"


def test_direct_hardware_session_snapshot_roundtrips_the_dialog_fields(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    session.station = json.loads(json.dumps(STATION_DOCUMENT))
    snapshot = session.station_config_snapshot()

    assert snapshot["detector_port"] == "COM3"
    assert snapshot["detector_profile"] == ""
    assert snapshot["cooler_power_port"] == "COM7"
    assert snapshot["detector_power_port"] == "DP100-SN1"  # from driver_config.serial
    assert snapshot["power_roles"] == {
        "cooler": {"device_id": "pwr_cooler", "channel": 1},
        "detector": {"device_id": "pwr_det", "channel": 1},
    }
    assert snapshot["power_devices"]["pwr_cooler"]["kind"] == "udp6730"
    assert snapshot["power_devices"]["pwr_det"]["kind"] == "dp100"
    assert snapshot["manual_power_confirmed"] is False
    assert snapshot["dmm_resource"] == "USB0::OLD::INSTR"
    assert snapshot["fx3_device"] == "0"
    assert (snapshot["blackbody_host"], snapshot["blackbody_port"]) == ("10.0.0.5", "5000")

    # A dialog pre-filled from the snapshot reproduces exactly those values.
    dialog = _dialog(tmp_path, snapshot=snapshot)
    try:
        assert dialog.overrides()["detector_port"] == "COM3"
        assert dialog.overrides()["dmm_resource"] == "USB0::OLD::INSTR"
        assert dialog.overrides()["blackbody_port"] == "5000"
    finally:
        dialog.close()


# ----------------------------------------------------------------------- dialog UI
def test_dialog_loads_offscreen_prefills_and_refreshes_resources(tmp_path: Path) -> None:
    calls: list[int] = []

    def enumerator() -> dict[str, list[str]]:
        calls.append(1)
        return dict(FAKE_RESOURCES)

    dialog = _dialog(tmp_path, enumerator=enumerator)
    try:
        assert dialog.objectName() == DIALOG_OBJECT_NAME == "StationConfigDialog"
        assert dialog.windowTitle() == DIALOG_TITLE == "工位资源配置"

        # Initial population already enumerated once.
        assert calls, "the dialog must enumerate on construction"

        def _items(combo: QComboBox) -> list[str]:
            return [combo.itemText(index) for index in range(combo.count())]

        # Current station values are pre-filled even when they are not enumerated.
        assert dialog.detector_port_combo.currentText() == "COM3"
        assert dialog.power_devices_table.rowCount() == 2
        assert dialog.detector_power_device_combo.currentText() == "pwr_det"
        assert dialog.cooler_power_device_combo.currentText() == "pwr_cooler"
        assert dialog.dmm_resource_combo.currentText() == "USB0::OLD::INSTR"
        assert dialog.detector_profile_edit.text() == "config/tc002a.profile.jsonc"
        assert dialog.blackbody_host_edit.text() == "10.0.0.5"

        # 刷新资源 fills the enumerated entries and preserves the typed value.
        refreshed = dialog.refresh_resources()
        assert refreshed["com_ports"] == ["COM4", "COM5"]
        assert refreshed["visa_resources"] == ["USB0::0x05E6::0x6500::INSTR"]
        assert refreshed["fx3_devices"] == ["0"]
        assert _items(dialog.detector_port_combo) == ["COM3", "COM4", "COM5"]
        assert dialog.detector_port_combo.currentText() == "COM3"
        # Choosing an enumerated port is reflected in the overrides.
        dialog.detector_port_combo.setCurrentText("COM5")
        assert dialog.overrides()["detector_port"] == "COM5"

        assert dialog.manual_power_check.isChecked() is False
        assert dialog.manual_power_warning.text() == MANUAL_POWER_WARNING
        assert dialog.manual_power_warning.isVisibleTo(dialog) is False
        dialog.manual_power_check.setChecked(True)
        assert dialog.manual_power_warning.isVisibleTo(dialog) is True
        assert dialog.overrides()["manual_power_confirmed"] is True

        # Browse wiring exists and never hard-codes a host path.
        assert isinstance(dialog.detector_profile_browse, QPushButton)
        assert "C:\\" not in dialog.detector_profile_edit.placeholderText()
    finally:
        dialog.close()


def test_power_devices_support_mixed_models_and_role_mapping(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QComboBox, QTableWidgetItem

    dialog = _dialog(
        tmp_path,
        snapshot={"power_devices": {}, "power_roles": {}},
        station_document={"detector": {}, "devices": {}, "power": {}},
    )
    try:
        for row, (device_id, kind, connection) in enumerate(
            [
                ("bench_it", "it6332a", {"visa": "USB0::IT6332A::INSTR"}),
                ("cooler_udp", "udp6730", {"port": "mock-supply", "baud_rate": 9600}),
                (
                    "detector_dp",
                    "dp100",
                    {
                        "driver_path": "drivers/dp100_bridge.dll",
                        "driver_id": "dp100",
                        "driver_config": {
                            "dll_path": "drivers/dp100_bridge.dll",
                            "serial": "DP100-01",
                            "timeout_ms": 3000,
                        },
                    },
                ),
            ]
        ):
            dialog._add_power_device()
            dialog.power_devices_table.item(row, 0).setText(device_id)
            model = dialog.power_devices_table.cellWidget(row, 1)
            assert isinstance(model, QComboBox)
            model.setCurrentText(kind)
            dialog.power_devices_table.setCurrentCell(row, 0)
            dialog.power_connection_edit.setPlainText(json.dumps(connection))
        dialog._refresh_power_role_options()
        dialog.detector_power_device_combo.setCurrentText("bench_it")
        dialog.detector_power_channel.setValue(2)
        dialog.cooler_power_device_combo.setCurrentText("cooler_udp")

        overrides = dialog.overrides()
        merged = merge_station_overrides({"detector": {}, "devices": {}, "power": {}}, overrides)

        assert merged["power"]["detector"] == {"device_id": "bench_it", "channel": 2}
        assert merged["power"]["cooler"] == {"device_id": "cooler_udp", "channel": 1}
        assert merged["detector"]["power"] == merged["power"]["detector"]
        assert merged["devices"]["detector_dp"]["kind"] == "dp100"
        assert merged["devices"]["detector_dp"]["connection"]["driver_config"]["serial"] == "DP100-01"
        assert not any(key in merged["power"]["detector"] for key in ("voltage_v", "current_limit_a"))
    finally:
        dialog.close()


def test_power_configuration_rejects_invalid_role_references_and_channels() -> None:
    devices = {"udp": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}}}
    with pytest.raises(ValueError, match="不存在"):
        merge_station_overrides(
            {}, {"power_devices": devices, "power_roles": {"detector": {"device_id": "missing", "channel": 1}}}
        )
    with pytest.raises(ValueError, match="通道"):
        merge_station_overrides(
            {}, {"power_devices": devices, "power_roles": {"detector": {"device_id": "udp", "channel": 2}}}
        )


def test_generic_power_supply_kind_uses_declared_driver() -> None:
    session = DirectHardwareSession(None)
    session.station = {
        "devices": {"supply": {"kind": "power_supply", "driver": "it6332a", "connection": {"visa": "USB0::TEST"}}},
        "power": {"detector": {"device_id": "supply", "channel": 3}},
    }

    config = session._power_device_cfg({"role": "detector"}, 3)

    assert config["kind"] == "it6332a"
    assert config["connection"] == {"visa": "USB0::TEST"}


def test_dialog_rejects_invalid_connection_json_before_applying(tmp_path: Path) -> None:
    dialog = _dialog(
        tmp_path,
        snapshot={"power_devices": {}, "power_roles": {}},
        station_document={"detector": {}, "devices": {}, "power": {}},
    )
    try:
        dialog._add_power_device()
        dialog.power_connection_edit.setPlainText("{broken")
        dialog.apply_only_btn.click()

        assert dialog.apply_only is False
        assert "connection JSON 无效" in dialog.status_label.text()
    finally:
        dialog.close()


def test_power_mapping_change_releases_cached_driver_without_output_actions() -> None:
    class CachedPowerDriver:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    session = DirectHardwareSession(None)
    session.station = {
        "devices": {"old": {"kind": "it6332a", "connection": {"visa": "USB0::OLD"}}},
        "power": {"detector": {"device_id": "old", "channel": 1}},
        "detector": {"power": {"device_id": "old", "channel": 1}},
    }
    driver = CachedPowerDriver()
    session._power_driver = driver
    session._power_driver_checked = True
    session._power[1] = {"enabled": True, "voltage_v": 5.0, "current_a": 0.1}

    session.apply_station_overrides(
        {
            "power_devices": {"new": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}}},
            "power_roles": {"detector": {"device_id": "new", "channel": 1}, "cooler": None},
        }
    )

    assert driver.close_calls == 1
    assert session._power_driver is None
    assert session.station["power"]["detector"] == {"device_id": "new", "channel": 1}
    assert session.station["detector"]["power"] == {"device_id": "new", "channel": 1}
    assert session._power == {}


def test_station_mapping_cannot_change_inside_detector_operation_fence() -> None:
    session = DirectHardwareSession(None)
    session.station = {"devices": {}, "power": {}, "detector": {"location": "COM3"}}
    session._detector_active_ops = 1

    with pytest.raises(RuntimeError, match="联锁正在执行"):
        session.apply_station_overrides({"detector_port": "COM4"})

    assert session.detector_port() == "COM3"


def test_apply_only_button_updates_memory_and_writes_nothing(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    session.station = json.loads(json.dumps(STATION_DOCUMENT))
    save_path = tmp_path / "config" / "station.local.json"

    dialog = _dialog(tmp_path, snapshot=session.station_config_snapshot(), save_path=save_path)
    try:
        dialog.detector_port_combo.setCurrentText("COM9")
        dialog.dmm_resource_combo.setCurrentText("USB0::0x05E6::0x6500::INSTR")
        dialog.blackbody_host_edit.setText("192.168.1.9")
        dialog.blackbody_port_edit.setText("8000")

        dialog.apply_only_btn.click()
        QApplication.processEvents()

        assert dialog.apply_only is True
        assert dialog.saved_path is None
        assert save_path.exists() is False, "仅应用到当前会话 must never write the disk"
        # The dialog also exposes the merged document (what "save" would have written).
        merged = dialog.merged_station()
        assert merged["detector"]["location"] == "COM9"
        assert merged["devices"]["det_1"]["location"] == "COM9"
        assert merged["blackbody"]["connection"]["host"] == "192.168.1.9"

        session.apply_station_overrides(dialog.overrides())
        snapshot = session.station_config_snapshot()
        assert snapshot["detector_port"] == "COM9"
        assert session.station["devices"]["det_1"]["location"] == "COM9"
        assert snapshot["dmm_resource"] == "USB0::0x05E6::0x6500::INSTR"
        assert session.station["blackbody"]["connection"] == {"host": "192.168.1.9", "tcp_port": 8000}
        assert snapshot["blackbody_port"] == "8000"
        # The session applied the change in memory only.
        assert session.station_path is None
        assert save_path.exists() is False
    finally:
        dialog.close()


def test_save_writes_an_atomic_local_file_a_session_can_load(tmp_path: Path) -> None:
    save_path = tmp_path / "config" / "station.local.json"
    dialog = _dialog(tmp_path, save_path=save_path)
    try:
        dialog.detector_port_combo.setCurrentText("COM5")
        dialog.dmm_resource_combo.setCurrentText("USB0::0x05E6::0x6500::INSTR")
        dialog.manual_power_check.setChecked(True)
        dialog.save_btn.click()
        QApplication.processEvents()

        assert dialog.apply_only is False
        assert dialog.saved_path == save_path
        assert save_path.is_file()

        document = json.loads(save_path.read_text(encoding="utf-8"))
        assert document["detector"]["location"] == "COM5"
        assert document["dmm"]["visa_resource"] == "USB0::0x05E6::0x6500::INSTR"
        assert document["manual_power_confirmed"] is True
        # Untouched sections survive the merge.
        assert document["devices"]["cam_1"]["location"] == "usb0"
        assert document["capture"]["backend"] == "fx3"
        # No temp file is left behind by the atomic write.
        assert [item.name for item in save_path.parent.iterdir()] == [save_path.name]

        session = DirectHardwareSession(save_path)
        assert session.load_error == ""
        assert session.station_path == save_path.resolve()
        assert session.detector_port() == "COM5"
    finally:
        dialog.close()


def test_write_station_document_rejects_an_invalid_document(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="缺少"):
        write_station_document(tmp_path / "station.local.json", {"station_id": "only"})
    assert not (tmp_path / "station.local.json").exists()


def test_default_station_file_never_targets_a_tracked_profile(tmp_path: Path) -> None:
    tracked = tmp_path / "examples" / "bench" / "station.json"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("{}", encoding="utf-8")

    assert default_station_file(None, cwd=tmp_path) == tmp_path / "config" / "station.local.json"
    # A tracked profile is never overwritten: the local override goes next to it.
    assert default_station_file(tracked) == tracked.parent / "config" / "station.local.json"
    local = tracked.parent / "station.local.json"
    assert default_station_file(local) == local


# ---------------------------------------------------- manual-power interlock exemption
def test_manual_power_confirmed_defaults_to_a_hard_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manual_driver: type[_ManualPowerDriver]
) -> None:
    session = _session_with_station(monkeypatch, tmp_path)
    assert session.has_hardware is True
    assert session.station_config_snapshot()["manual_power_confirmed"] is False

    with pytest.raises(RuntimeError, match="未配置探测器供电联锁"):
        session.detector_set_gpol(RunContext(), {"voltage_v": 3.3})
    assert manual_driver.instances == [] or not manual_driver.instances[0].calls
    # A station that explicitly denies the manual exemption still refuses.
    session.apply_station_overrides({"manual_power_confirmed": False})
    with pytest.raises(RuntimeError, match="未配置探测器供电联锁"):
        session.detector_set_gpol(RunContext(), {"voltage_v": 3.3})


def test_manual_power_confirmed_exemption_reports_manual_confirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manual_driver: type[_ManualPowerDriver]
) -> None:
    session = _session_with_station(monkeypatch, tmp_path)
    session.apply_station_overrides({"manual_power_confirmed": True})
    assert session.station_config_snapshot()["manual_power_confirmed"] is True

    output = session.detector_set_gpol(RunContext(), {"voltage_v": 3.6})

    assert output["ack_ok"] is True
    assert output["power_interlock"] == "manual_confirmed"
    driver = manual_driver.instances[0]
    assert driver.calls, "the CC write must reach the driver once acknowledged"
    call = driver.calls[0]
    # The driver is told not to demand a supply interlock, and gets an injected gate.
    assert call["require_power_interlock"] is False
    assert call["power"] is None
    ready = call["power_ready"]
    assert callable(ready) and ready() is True


def test_manual_power_confirmed_is_never_saved_by_a_session_only_apply(tmp_path: Path) -> None:
    """The acknowledgement only lives in memory until the operator saves explicitly."""
    save_path = tmp_path / "config" / "station.local.json"
    session = DirectHardwareSession(None)
    session.station = json.loads(json.dumps(STATION_DOCUMENT))
    dialog = _dialog(tmp_path, snapshot=session.station_config_snapshot(), save_path=save_path)
    try:
        dialog.manual_power_check.setChecked(True)
        dialog.apply_only_btn.click()
        session.apply_station_overrides(dialog.overrides())
        assert session.station_config_snapshot()["manual_power_confirmed"] is True
        assert save_path.exists() is False
    finally:
        dialog.close()


# --------------------------------------------------------- runner title-bar wiring
def _project() -> ProjectSpec:
    return ProjectSpec(
        project_id="proj_station_dialog",
        name="工位配置弹窗工程",
        pages=[
            PageSpec(
                id="page_main",
                title="主操作页",
                widgets=[
                    WidgetSpec(id="w_run", kind="button", title="运行", x=24, y=24, w=160, h=42),
                ],
            )
        ],
        flows=[
            FlowSpec(
                id="flow_quick",
                name="快速流程",
                nodes=[
                    FlowNodeSpec(
                        id="n_wait",
                        module_id="flow.countdown",
                        name="等待",
                        params={"duration_ms": 350},
                    )
                ],
            )
        ],
    )


def _window() -> WsRunnerWindow:
    _app()
    window = WsRunnerWindow(_project(), simulation=True)
    window.show()
    QApplication.processEvents()
    return window


def _pump(predicate, timeout_s: float = 10.0) -> bool:
    app = _app()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def test_title_bar_has_a_station_config_button_that_locks_while_running() -> None:
    window = _window()
    try:
        button = window.findChild(QPushButton, "stationConfigBtn")
        assert button is not None and button is window.station_config_btn
        assert button.text() == "工位配置…"
        assert button.toolTip() == "枚举本机 COM / VISA / FX3 资源并配置当前工位"
        assert button.isEnabled() is True
        # The WS-1000 1073 px blueprint still fits with the extra control.
        assert window.width() == 1073

        window.run_flow("flow_quick")
        assert _pump(lambda: window.is_running) is True
        assert button.isEnabled() is False

        assert window.wait_for_idle(20000) is True
        assert window.is_running is False
        assert button.isEnabled() is True

        # The guard never opens a modal dialog while a flow owns the station.
        window._running = True
        try:
            assert window.open_station_config() is None
        finally:
            window._running = False
        assert window._status_text == "正在执行，停止后再修改工位配置"
    finally:
        window.close()
        QApplication.processEvents()


def test_window_applies_a_session_only_dialog_result(monkeypatch: pytest.MonkeyPatch) -> None:
    window = _window()
    try:
        # Never open a modal dialog in this test: build the real dialog and apply it directly.
        dialog = StationConfigDialog(
            window.session.station_config_snapshot(),
            station_document=window.session.station,
            parent=window,
        )
        dialog.detector_port_combo.setCurrentText("COM11")
        dialog.dmm_model.setCurrentIndex(dialog.dmm_model.findData("dmm6500"))
        dialog.dmm_resource_combo.setCurrentText("USB0::0x05E6::0x6500::INSTR")
        dialog.apply_only = True

        assert window.apply_station_config_dialog(dialog) is True

        assert window.session.detector_port() == "COM11"
        assert window.session.station_config_snapshot()["dmm_resource"] == (
            "USB0::0x05E6::0x6500::INSTR"
        )
        assert window.detector_port_combo.currentText() == "COM11"
        assert window._status_text == "工位配置仅应用到当前会话"
        dialog.close()
    finally:
        window.close()
        QApplication.processEvents()


def test_designer_station_wizard_shares_local_profile(tmp_path, monkeypatch):
    from ir_test_designer.gui import ws_config_page as config
    from ir_test_runner import station_config_dialog as wizard

    _app()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("IR_STATION_CONFIG", raising=False)
    monkeypatch.setattr(config, "enumerate_serial_ports", lambda: [])
    monkeypatch.setattr(config, "enumerate_visa_resources", lambda: [])
    monkeypatch.setattr(wizard, "enumerate_local_resources", lambda: {})
    page = config.WsConfigPage()
    page.set_project_dir(tmp_path)
    comm = page.comm_page
    resources = page.resource_page
    target = tmp_path / "config" / "station.local.json"

    def save(dialog):
        dialog._show_step(3)
        assert dialog.apply_only_btn.isHidden()
        assert dialog.save_btn.text() == "保存到本机"
        dialog.detector_port_combo.setCurrentText("mock-detector")
        dialog.save_local()
        return 1

    monkeypatch.setattr(StationConfigDialog, "exec", save)
    try:
        comm.open_station_config()
        assert page.station_path == target
        assert resources._station_path == target
        assert direct_hardware.discover_local_station(tmp_path) == target
        for project in ("bench", "production", "drift"):
            assert config.discover_station_config(tmp_path / project) == target
        other = tmp_path / "custom.json"
        other.write_bytes(target.read_bytes())
        assert comm.import_station_config(other)
        comm.refresh()
        assert page.station_path == resources._station_path == other
    finally:
        page.close()


def test_station_file_reload_rejects_unknown_output(tmp_path):
    window = _window()
    try:
        first = tmp_path / "first.json"
        second = tmp_path / "second.json"
        data = {
            "devices": {"supply": {"kind": "it6332a"}},
            "power": {"detector": {"device_id": "supply", "channel": 1}},
        }
        first.write_text(json.dumps(data), encoding="utf-8")
        data["power"]["detector"]["channel"] = 2
        second.write_text(json.dumps(data), encoding="utf-8")
        assert window.set_station_path(first)
        original = window.session
        assert not window.set_station_path(second)
        assert window.session is original
        assert window.set_station_path(first)
    finally:
        window.close()


def test_window_loads_a_saved_local_station_file(tmp_path: Path) -> None:
    window = _window()
    try:
        save_path = tmp_path / "config" / "station.local.json"
        dialog = StationConfigDialog(
            window.session.station_config_snapshot(),
            station_document=window.session.station,
            save_path=save_path,
            parent=window,
        )
        dialog.detector_port_combo.setCurrentText("COM12")
        dialog.save_local()
        dialog.apply_only = False

        assert window.apply_station_config_dialog(dialog) is True

        assert save_path.is_file()
        assert window.session.station_path == save_path.resolve()
        assert window.session.detector_port() == "COM12"
        assert window.detector_port_combo.currentText() == "COM12"
        dialog.close()
    finally:
        window.close()
        QApplication.processEvents()


def test_direct_hardware_stays_zero_qt() -> None:
    """The station dialog must never leak a Qt import into the headless session layer."""
    tree = ast.parse(DIRECT_HARDWARE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    for name in imported:
        top = name.split(".")[0]
        assert top not in {"PySide6", "silx", "shiboken6"}, name
        assert not name.startswith("ir_test_designer.gui"), name
        assert "station_config_dialog" not in name, name


def test_set_detector_port_fails_closed_when_old_serial_close_raises() -> None:
    """P1 regression: close failure must raise and keep the previous COM port intact."""
    from ir_test_runner.direct_hardware import DirectHardwareSession

    class _BrokenDriver:
        def close(self) -> None:
            raise OSError("COM_OLD handle still busy")

        def invalidate(self) -> None:
            raise OSError("invalidate also failed")

    session = DirectHardwareSession(None)
    session.station = {"detector": {"location": "COM_OLD"}}
    session._detector_driver = _BrokenDriver()

    with pytest.raises(RuntimeError, match="关闭探测器串口失败"):
        session.set_detector_port("COM_NEW")

    assert session.detector_port() == "COM_OLD"


def test_drift_plan_rejects_cached_power_evidence_by_default() -> None:
    """P1 regression: strict hardware drift rejects source='cache' by default."""
    from types import SimpleNamespace

    from ir_test_runner.drift_modules import _session_hooks
    from ir_test_runner.drift_service import DriftPlan, DriftWorkPoint

    plan = DriftPlan(
        work_points=(
            DriftWorkPoint(
                point_id="p_high",
                temperature_c=35.0,
                gpol_v=2.75,
                integration_us=5000,
                frames=10,
                discard=2,
            ),
        )
    )
    assert plan.power_allow_cache_source is None

    hw_session = SimpleNamespace(
        mode="hardware",
        power_status=lambda _params: {
            "output_enabled": True,
            "source": "cache",
            "voltage_v": 12.0,
            "current_a": 0.5,
        },
    )
    hooks = _session_hooks(hw_session)
    ev = hooks.confirm_power(plan.work_points[0], plan, None)
    assert ev is not None
    assert ev.confirmed is False
    assert "cache" in ev.detail


# ------------------------------------------------------------ PR1 power config safety
def test_power_roles_reject_shared_output_and_allow_distinct_channels() -> None:
    it_device = {
        "bench_it": {"kind": "it6332a", "connection": {"visa": "USB0::TEST::INSTR"}}
    }
    with pytest.raises(ValueError, match="共用|同一输出"):
        merge_station_overrides(
            {},
            {
                "power_devices": it_device,
                "power_roles": {
                    "detector": {"device_id": "bench_it", "channel": 1},
                    "cooler": {"device_id": "bench_it", "channel": 1},
                },
            },
        )
    merged = merge_station_overrides(
        {},
        {
            "power_devices": it_device,
            "power_roles": {
                "detector": {"device_id": "bench_it", "channel": 2},
                "cooler": {"device_id": "bench_it", "channel": 3},
            },
        },
    )
    assert merged["power"]["detector"]["channel"] == 2
    assert merged["power"]["cooler"]["channel"] == 3


def test_power_migration_cleans_legacy_kind_and_connection_on_roles() -> None:
    legacy = {
        "devices": {"old": {"kind": "it6332a", "connection": {"visa": "USB0::OLD"}}},
        "power": {
            "detector": {
                "kind": "it6332a",
                "device_id": "old",
                "channel": 1,
                "connection": {"visa": "USB0::OLD"},
                "device_cfg": {"kind": "it6332a"},
            }
        },
        "detector": {
            "power": {
                "kind": "it6332a",
                "device_id": "old",
                "channel": 1,
                "connection": {"visa": "USB0::OLD"},
            }
        },
    }
    merged = merge_station_overrides(
        legacy,
        {
            "power_devices": {
                "new": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}}
            },
            "power_roles": {"detector": {"device_id": "new", "channel": 1}},
        },
    )
    for key in ("kind", "driver", "device", "connection", "device_cfg"):
        assert key not in merged["power"]["detector"]
        assert key not in merged["detector"]["power"]
    assert merged["power"]["detector"] == {"device_id": "new", "channel": 1}
    assert merged["detector"]["power"] == {"device_id": "new", "channel": 1}


def test_station_readiness_reports_dangling_channel_shared_and_unknown_power(tmp_path: Path) -> None:
    from ir_test_runner.station_config_dialog import validate_station_readiness

    findings = validate_station_readiness(
        {
            "detector_port": "",
            "detector_profile": "",
            "power_devices": {
                "udp": {"kind": "udp6730", "connection": {"port": "mock-supply", "baud_rate": 9600}},
                "mystery": {"kind": "mystery", "connection": {}},
            },
            "power_roles": {
                "detector": {"device_id": "missing", "channel": 1},
                "cooler": {"device_id": "udp", "channel": 2},
            },
            "manual_power_confirmed": False,
            "dmm_resource": "",
            "blackbody_host": "",
            "blackbody_port": "",
        },
        {},
        base_dir=tmp_path,
    )
    errors = [message for level, message in findings if level == "error"]
    assert any("不存在" in msg or "悬空" in msg for msg in errors)
    assert any("通道" in msg for msg in errors)
    assert any("型号" in msg or "不支持" in msg for msg in errors)

    shared = validate_station_readiness(
        {
            "detector_port": "",
            "detector_profile": "",
            "power_devices": {
                "it": {"kind": "it6332a", "connection": {"visa": "USB0::TEST::INSTR"}}
            },
            "power_roles": {
                "detector": {"device_id": "it", "channel": 1},
                "cooler": {"device_id": "it", "channel": 1},
            },
            "manual_power_confirmed": False,
            "dmm_resource": "",
            "blackbody_host": "",
            "blackbody_port": "",
        },
        {},
        base_dir=tmp_path,
    )
    assert any("共用" in msg for level, msg in shared if level == "error")


def test_dialog_rejects_bad_role_mapping_before_applying(tmp_path: Path) -> None:
    dialog = _dialog(
        tmp_path,
        snapshot={"power_devices": {}, "power_roles": {}},
        station_document={"detector": {}, "devices": {}, "power": {}},
    )
    try:
        dialog._add_power_device()
        dialog.power_devices_table.item(0, 0).setText("bench_it")
        model = dialog.power_devices_table.cellWidget(0, 1)
        assert isinstance(model, QComboBox)
        model.setCurrentText("it6332a")
        dialog.power_devices_table.setCurrentCell(0, 0)
        dialog.power_connection_edit.setPlainText(json.dumps({"visa": "USB0::TEST::INSTR"}))
        dialog._refresh_power_role_options()
        dialog.detector_power_device_combo.setCurrentText("bench_it")
        dialog.cooler_power_device_combo.setCurrentText("bench_it")
        dialog.detector_power_channel.setValue(1)
        dialog.cooler_power_channel.setValue(1)
        dialog.apply_only_btn.click()
        QApplication.processEvents()
        assert dialog.apply_only is False
        assert "配置无效" in dialog.status_label.text()
    finally:
        dialog.close()
