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
            "connection": {"driver_config": {"serial": "DP100-SN1"}},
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
def test_enumerate_local_resources_degrades_gracefully() -> None:
    resources = enumerate_local_resources()
    assert set(resources) == {"com_ports", "visa_resources", "fx3_devices"}
    for key, values in resources.items():
        assert isinstance(values, list)
        assert all(isinstance(item, str) and item.strip() for item in values)
    # FX3 is never probed (that would steal the camera), so the index fallback is offered.
    assert resources["fx3_devices"] == ["0", "1"]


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
    assert merged["blackbody"]["connection"] == {"host": "192.168.1.9", "port": 8000}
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
        assert session.station["blackbody"]["connection"] == {"host": "192.168.1.9", "port": 8000}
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
