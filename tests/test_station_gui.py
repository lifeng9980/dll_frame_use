"""Stage 2 UI contracts with inert injected controllers; no SDK/device access."""
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6 import QtCore, QtWidgets

from irworkbench.gui.station_panel import StationPanel
from irworkbench.gui.window import create_window


class FakeController(QtCore.QObject):
    updated = QtCore.Signal(object, object)
    completed = QtCore.Signal(str, object)
    failed = QtCore.Signal(str, str)
    stopped = QtCore.Signal()

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.calls = []
        self.close_calls = 0
        self.capture_active = False
        self.session_active = False

    def lock_for_capture(self, *, protect_power=False):
        self.session_active = True
        return True

    def unlock_power_after_capture(self):
        self.session_active = False
        return True

    def set_capture_active(self, active):
        self.capture_active = active
        return True

    def submit(self, operation, *args):
        self.calls.append((operation, *args))

    def close(self):
        self.close_calls += 1


def config(power=False):
    devices = {
        "meter": SimpleNamespace(driver="dmm6500", channels=(), dmm_mode="diode"),
        "ps": SimpleNamespace(driver="it6332a", channels=(1, 2), dmm_mode="any"),
        "bb": SimpleNamespace(driver="pcn7-lt", channels=(), dmm_mode="any",
                              connection={"min_setpoint_c": 10.0, "max_setpoint_c": 100.0}),
        "cooler": SimpleNamespace(driver="cooler-modbus", channels=(), dmm_mode="any"),
    }
    roles = SimpleNamespace(detector=SimpleNamespace(device_id="ps", channel=1),
                            cooler=SimpleNamespace(device_id="ps", channel=2)) if power else None
    return SimpleNamespace(station_id="test-station", devices=devices, power=roles)


def state(connected=(), polling=False, recording=False):
    return SimpleNamespace(connected=frozenset(connected), polling=polling, recording=recording)


def sample(device_id="meter", channel=None, sequence=1, status="fresh", values=None, age_s=0):
    return SimpleNamespace(device_id=device_id, channel=channel, sequence=sequence,
                           sampled_at_utc=f"2026-11-30T00:00:{sequence:02d}+00:00",
                           last_success_utc="2026-11-30T00:00:01+00:00", age_s=age_s,
                           status=status, error="read failed" if status == "error" else None,
                           values=values if values is not None else {"value": 0.6, "unit": "V", "mode": "diode"})


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def panel(app):
    widget = StationPanel(config(), controller_factory=FakeController)
    widget.show()
    yield widget
    widget.controller.stopped.emit()
    widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)


def child(panel, cls, name):
    return panel.findChild(cls, name)


def click(panel, name):
    button = child(panel, QtWidgets.QPushButton, name)
    assert button.isEnabled(), name
    button.click()


def choose(panel, device):
    combo = child(panel, QtWidgets.QComboBox, "deviceCombo")
    combo.setCurrentIndex(combo.findData(device))


def test_panel_designer_resource_initialization_is_inert(panel):
    from importlib.resources import files
    from silx.gui.plot import Plot1D
    assert files("irworkbench.gui").joinpath("station_panel.ui").is_file()
    assert panel.controller.calls == []
    assert isinstance(panel.trend_plot, Plot1D)
    assert child(panel, QtWidgets.QComboBox, "deviceCombo").count() == 4
    assert "test-station" in child(panel, QtWidgets.QLabel, "stationLabel").text()
    assert not child(panel, QtWidgets.QPushButton, "readButton").isEnabled()


def test_dmm_connect_mode_read_poll_and_recording_commands(panel, tmp_path):
    click(panel, "connectDeviceButton")
    assert panel.controller.calls == [("connect", "meter")]
    panel.controller.completed.emit("connect", None)
    panel.controller.updated.emit(state(["meter"]), ())
    modes = child(panel, QtWidgets.QComboBox, "modeCombo")
    assert {modes.itemData(i) for i in range(modes.count())} == {"dcv", "dci", "res", "diode"}
    modes.setCurrentIndex(modes.findData("dci"))
    click(panel, "setModeButton")
    assert panel.controller.calls[-1] == ("set_dmm_mode", "meter", "dci")
    panel.controller.completed.emit("set_dmm_mode", None)
    click(panel, "readButton")
    assert panel.controller.calls[-1] == ("read", "meter", None)
    panel.controller.completed.emit("read", None)
    click(panel, "startPollingButton")
    assert panel.controller.calls[-1] == ("start_polling",)
    panel.controller.completed.emit("start_polling", None)
    panel.controller.updated.emit(state(["meter"], polling=True), (sample(),))
    assert not child(panel, QtWidgets.QPushButton, "startPollingButton").isEnabled()
    click(panel, "stopPollingButton")
    panel.controller.completed.emit("stop_polling", None)
    path = tmp_path / "遥测.csv"
    child(panel, QtWidgets.QLineEdit, "recordPathField").setText(str(path))
    click(panel, "startRecordingButton")
    assert panel.controller.calls[-1] == ("start_recording", str(path))
    panel.controller.completed.emit("start_recording", None)
    panel.controller.updated.emit(state(["meter"], recording=True), ())
    click(panel, "stopRecordingButton")
    assert panel.controller.calls[-1] == ("stop_recording",)
    assert "未记录" not in child(panel, QtWidgets.QLabel, "recordingLabel").text()


def test_failed_command_and_nonfresh_samples_never_show_current_values(panel):
    panel.controller.updated.emit(state(["meter"]), (sample(),))
    assert "0.6 V" in child(panel, QtWidgets.QPlainTextEdit, "readingText").toPlainText()
    for status_name in ("stale", "error", "disconnected"):
        panel.controller.updated.emit(state(["meter"]), (sample(status=status_name, age_s=10),))
        text = child(panel, QtWidgets.QPlainTextEdit, "readingText").toPlainText()
        assert "0.6" not in text
        assert status_name in text
    panel.controller.failed.emit("read", "timeout diagnostic")
    assert "timeout diagnostic" in child(panel, QtWidgets.QLabel, "operationLabel").text()


def test_trends_deduplicate_snapshots_and_split_fields_and_units(panel):
    first = sample()
    panel.controller.updated.emit(state(["meter"]), (first,))
    panel.controller.updated.emit(state(["meter"]), (first,))
    curve = panel.trend_plot.getActiveCurve()
    assert len(curve.getData()[0]) == 1
    panel.controller.updated.emit(state(["meter"]), (sample(sequence=2),))
    assert len(panel.trend_plot.getActiveCurve().getData()[0]) == 2
    assert list(panel.trend_plot.getActiveCurve().getData()[0]) == [0, 1]
    panel.controller.updated.emit(state(["meter"]), (sample(sequence=3, values={"value": 0.2, "unit": "A", "mode": "dci"}),))
    fields = child(panel, QtWidgets.QComboBox, "fieldCombo")
    assert fields.count() == 2
    assert {fields.itemText(i) for i in range(2)} == {"value [V]", "value [A]"}
    fields.setCurrentIndex(1)
    assert panel.trend_plot.getGraphYLabel() == "value [A]"
    assert len(panel.trend_plot.getActiveCurve().getData()[0]) == 1
    assert child(panel, QtWidgets.QTableWidget, "samplesTable").rowCount() == 1


def test_power_roles_and_blackbody_commands(panel):
    choose(panel, "ps")
    panel.controller.updated.emit(state(["ps", "bb"]), ())
    assert not child(panel, QtWidgets.QPushButton, "powerOnButton").isEnabled()
    assert not child(panel, QtWidgets.QPushButton, "powerOffButton").isEnabled()
    choose(panel, "bb")
    child(panel, QtWidgets.QDoubleSpinBox, "targetSpin").setValue(35.5)
    click(panel, "setBlackbodyButton")
    assert panel.controller.calls[-1] == ("set_blackbody", "bb", 35.5)


def test_configured_power_channels_submit_explicit_outputs(app):
    panel = StationPanel(config(True), controller_factory=FakeController)
    choose(panel, "ps")
    panel.controller.updated.emit(state(["ps"]), ())
    child(panel, QtWidgets.QComboBox, "channelCombo").setCurrentIndex(1)
    click(panel, "powerOffButton")
    assert panel.controller.calls[-1] == ("set_power_output", "ps", 2, False)
    panel.controller.completed.emit("set_power_output", None)
    click(panel, "powerOnButton")
    assert panel.controller.calls[-1] == ("set_power_output", "ps", 2, True)
    panel.controller.stopped.emit()
    panel.deleteLater()


def test_close_waits_for_controller_stopped_and_never_submits_output(panel):
    panel.close()
    assert panel.isVisible()
    assert panel.controller.close_calls == 1
    assert not panel.controller.calls
    assert "关闭" in child(panel, QtWidgets.QLabel, "operationLabel").text()
    panel.controller.stopped.emit()
    assert not panel.isVisible()


def test_close_failure_allows_retry_and_preserves_controller(panel):
    panel.close()
    panel.controller.failed.emit("close", "device close busy")
    assert panel.isVisible()
    assert "device close busy" in child(panel, QtWidgets.QLabel, "operationLabel").text()
    panel.close()
    assert panel.controller.close_calls == 2
    panel.controller.stopped.emit()
    assert not panel.isVisible()


@pytest.mark.parametrize("operation", ["recording", "record_csv"])
def test_background_recording_failure_does_not_release_inflight_command(panel, operation):
    click(panel, "connectDeviceButton")
    panel.controller.failed.emit(operation, "disk full")
    assert not child(panel, QtWidgets.QPushButton, "connectDeviceButton").isEnabled()
    panel.controller.completed.emit("connect", None)
    assert child(panel, QtWidgets.QPushButton, "connectDeviceButton").isEnabled()


def test_blackbody_uses_configured_range_and_disables_set_without_it(panel):
    choose(panel, "bb")
    panel.controller.updated.emit(state(["bb"]), ())
    spin = child(panel, QtWidgets.QDoubleSpinBox, "targetSpin")
    assert (spin.minimum(), spin.maximum()) == (10, 100)
    panel.config.devices["bb"].connection = {}
    choose(panel, "meter")
    choose(panel, "bb")
    assert not child(panel, QtWidgets.QPushButton, "setBlackbodyButton").isEnabled()


def test_window_owns_panel_until_worker_stops(app, tmp_path, monkeypatch):
    import sys
    import types
    module = types.ModuleType("irworkbench.config")
    module.load_station_config = lambda path: config()
    monkeypatch.setitem(sys.modules, "irworkbench.config", module)
    window = create_window()
    panel = window.open_station(tmp_path / "station.json", controller_factory=FakeController)
    assert isinstance(panel, StationPanel)
    assert window.pages.count() == 3 and window.current_data is None
    assert window.findChild(QtWidgets.QLineEdit, "pathField") is not None
    window.show()
    window.close()
    assert window.isVisible()
    assert panel.controller.close_calls == 1
    panel.controller.stopped.emit()
    app.processEvents()
    assert not window.isVisible()
    window.deleteLater()


def test_window_close_failure_does_not_leave_latent_quit_intent(app, tmp_path, monkeypatch):
    import sys
    import types
    module = types.ModuleType("irworkbench.config")
    module.load_station_config = lambda path: config()
    monkeypatch.setitem(sys.modules, "irworkbench.config", module)
    window = create_window()
    panel = window.open_station(tmp_path / "station.json", controller_factory=FakeController)
    window.show()
    window.close()
    panel.controller.failed.emit("close", "busy")
    assert window.isVisible()
    assert not window._closing_station
    # A subsequent panel-only close must not unexpectedly quit the main window.
    panel.close()
    assert panel.controller.close_calls == 2
    panel.controller.stopped.emit()
    app.processEvents()
    assert window.isVisible()
    window.close()
    window.deleteLater()


def test_shrinking_wide_window_collapses_optional_views_once_and_preserves_restore(app, monkeypatch):
    from PySide6 import QtGui
    window = create_window()
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(
        availableGeometry=lambda: QtCore.QRect(0, 0, 2048, 1104)))
    window.show()
    app.processEvents()
    assert window.image_view.isSideHistogramDisplayed()
    window.resize(900, 550)
    app.processEvents()
    assert window.size() == QtCore.QSize(900, 550)
    dock = window.findChild(QtWidgets.QDockWidget, "devicesDock")
    assert not dock.isVisible()
    assert not window.image_view.isSideHistogramDisplayed()
    window.findChild(QtGui.QAction, "devicesDockAction").trigger()
    window.image_view.getShowSideHistogramsAction().trigger()
    window.resize(920, 560)
    app.processEvents()
    assert dock.isVisible()
    assert window.image_view.isSideHistogramDisplayed()
    assert window.size() == QtCore.QSize(920, 560)
    window.close()
    window.deleteLater()


@pytest.mark.parametrize("status", ["stale", "disconnected"])
def test_stale_transition_breaks_trend_without_repeating_read_sequence(panel, status):
    panel.controller.updated.emit(state(["meter"]), (sample(),))
    stale = sample(status=status, age_s=10)
    panel.controller.updated.emit(state(["meter"]), (stale,))
    panel.controller.updated.emit(state(["meter"]), (stale,))
    panel.controller.updated.emit(state(["meter"]), (sample(sequence=2),))
    x, y = panel.trend_plot.getActiveCurve().getData()[:2]
    assert len(x) == 3
    import numpy as np
    assert np.isnan(y[1])


def test_manual_recording_failure_releases_only_its_command(panel, tmp_path):
    child(panel, QtWidgets.QLineEdit, "recordPathField").setText(str(tmp_path / "test.csv"))
    click(panel, "startRecordingButton")
    panel.controller.failed.emit("start_recording", "file already exists")
    assert child(panel, QtWidgets.QPushButton, "startRecordingButton").isEnabled()
    assert "file already exists" in child(panel, QtWidgets.QLabel, "operationLabel").text()


def test_detector_controls_only_publish_acked_state_and_submit_explicit_values(panel):
    panel.config.detector = SimpleNamespace()
    reported = state(["meter"])
    reported.detector_state = "closed"
    reported.detector_power_ready = False
    reported.detector_settings = {}
    reported.detector_acks = ()
    panel.controller.updated.emit(reported, ())
    click(panel, "detectorOpenButton")
    assert panel.controller.calls[-1] == ("detector_open",)
    panel.controller.completed.emit("detector_open", None)
    reported.detector_state, reported.detector_power_ready = "open", True
    panel.controller.updated.emit(reported, ())
    click(panel, "detectorInitButton")
    assert panel.controller.calls[-1] == ("detector_initialize",)
    panel.controller.completed.emit("detector_initialize", None)
    reported.detector_state = "ready"
    reported.detector_settings = {"phase_ns": 70}
    reported.detector_acks = (SimpleNamespace(step="phase", command=1, payload=b"abc"),)
    panel.controller.updated.emit(reported, ())
    child(panel, QtWidgets.QSpinBox, "tintSpin").setValue(5000)
    child(panel, QtWidgets.QSpinBox, "frameRateSpin").setValue(50)
    child(panel, QtWidgets.QSpinBox, "emptySpin").setValue(15000)
    click(panel, "setTintButton")
    assert panel.controller.calls[-1] == ("detector_set_tint", 5000, 50, 15000)
    panel.controller.completed.emit("detector_set_tint", None)
    child(panel, QtWidgets.QDoubleSpinBox, "gpolSpin").setValue(2.75)
    click(panel, "setGpolButton")
    assert panel.controller.calls[-1] == ("detector_set_gpol", 2.75)
    panel.controller.completed.emit("detector_set_gpol", None)
    child(panel, QtWidgets.QSpinBox, "phaseSpin").setValue(80)
    click(panel, "setPhaseButton")
    assert panel.controller.calls[-1] == ("detector_set_phase", 80)
    assert "70" in child(panel, QtWidgets.QPlainTextEdit, "detectorReadback").toPlainText()
    assert "80" not in child(panel, QtWidgets.QPlainTextEdit, "detectorReadback").toPlainText()


def test_detector_batch_guard_and_preview_configuration_fence(panel):
    panel.config.detector = SimpleNamespace()
    reported = state()
    reported.detector_state, reported.detector_power_ready = "ready", True
    panel.controller.updated.emit(reported, ())
    barriers = []
    panel.detector_write_guard = lambda: barriers.append("begin") or True
    panel.detector_write_finished.connect(lambda: barriers.append("end"))
    assert panel.set_batch_active(True)
    assert panel.controller.capture_active
    assert not child(panel, QtWidgets.QPushButton, "setPhaseButton").isEnabled()
    panel._submit("detector_set_phase", 70)
    assert panel.controller.calls == []
    panel.set_batch_active(False)
    click(panel, "setPhaseButton")
    assert barriers == ["begin"]
    assert not panel.set_batch_active(True)
    panel.controller.failed.emit("detector_set_phase", "ACK timeout")
    assert barriers == ["begin", "end"]
    panel.detector_write_guard = lambda: False
    panel._submit("detector_set_phase", 70)
    assert len(panel.controller.calls) == 1


def test_automation_detector_entry_isolates_manual_commands(panel):
    panel.config.detector = SimpleNamespace()
    reported = state()
    reported.detector_state, reported.detector_power_ready = "ready", True
    panel.controller.updated.emit(reported, ())
    assert panel.set_external_control_active(True)
    assert not child(panel, QtWidgets.QPushButton, "setPhaseButton").isEnabled()
    assert panel._submit("detector_set_phase", 80) is False
    assert panel.submit_detector("detector_set_phase", 70)
    assert panel.controller.calls == [("detector_set_phase", 70)]
    panel.controller.completed.emit("detector_set_phase", None)
    panel.set_external_control_active(False)
    assert child(panel, QtWidgets.QPushButton, "setPhaseButton").isEnabled()


def test_capture_context_ages_at_snapshot_and_excludes_stale_values(panel, monkeypatch):
    from datetime import datetime
    from irworkbench.gui import station_panel
    clock = [10.0]
    monkeypatch.setattr(station_panel, "monotonic", lambda: clock[0])
    panel.controller.updated.emit(state(["meter"]), (sample(age_s=1),))
    clock[0] += 5
    context = panel.capture_context()
    assert context["telemetry_before"][0]["age_s"] == 6
    assert context["telemetry_before"][0]["status"] == "stale"
    assert context["telemetry_before"][0]["values"] == {}
    assert datetime.fromisoformat(context["telemetry_snapshot_utc"]).utcoffset() is not None


@pytest.mark.parametrize("progress", [
    "制冷机：启动 1/3，稳定 0/4",
    "制冷机：启动 3/3，稳定 2/4",
    "制冷机：启动 3/3，稳定 4/4，已就绪",
])
def test_cooler_progress_displays_worker_counts_once_without_hiding_errors(panel, progress):
    panel.config.power = config(power=True).power
    reported = state(["ps"], polling=True)
    reported.cooler_status = progress
    panel.controller.updated.emit(reported, ())
    panel.controller.failed.emit("read", "设备超时")
    panel.controller.updated.emit(reported, ())
    label = child(panel, QtWidgets.QLabel, "coolerStatusLabel")
    assert label is not None
    assert not label.isHidden()
    assert label.text() == progress
    assert "设备超时" in child(panel, QtWidgets.QLabel, "operationLabel").text()


def test_cooler_progress_guides_missing_supply_then_polling_without_repetition(panel):
    panel.config.power = config(power=True).power
    panel.config.power.cooler.device_id = "cooler"
    reported = state(["ps"])
    reported.cooler_status = "制冷机：尚未接管"
    panel.controller.updated.emit(reported, ())
    label = child(panel, QtWidgets.QLabel, "coolerStatusLabel")
    assert label is not None
    assert "两路电源" in label.text() and "cooler" in label.text()
    assert "开始轮询" not in label.text()
    reported.connected = frozenset(["ps", "cooler"])
    panel.controller.updated.emit(reported, ())
    assert label.text().count("开始轮询") == 1
    click(panel, "startPollingButton")
    assert panel.controller.calls[-1] == ("start_polling",)
    panel.controller.completed.emit("start_polling", None)
    reported.cooler_status = "制冷机：启动 1/3，稳定 0/4；请点击“开始轮询”"
    panel.controller.updated.emit(reported, ())
    assert label.text().count("开始轮询") == 1
    reported.polling = True
    reported.cooler_status = "制冷机：启动 2/3，稳定 0/4"
    panel.controller.updated.emit(reported, ())
    assert label.text() == reported.cooler_status


def test_healthy_on_cooler_can_be_explicitly_taken_over_on_same_output(panel):
    panel.config.power = config(power=True).power
    choose(panel, "ps")
    panel.channels.setCurrentIndex(panel.channels.findData(2))
    reported = state(["ps"], polling=True)
    reported.cooler_status = "制冷机：已上电，尚未接管"
    panel.controller.updated.emit(reported, (sample("ps", 2, values={"output_enabled": True}),))
    on = child(panel, QtWidgets.QPushButton, "powerOnButton")
    assert "接管" in on.text()
    assert on.isEnabled()
    assert panel.controller.calls == []
    click(panel, "powerOnButton")
    assert panel.controller.calls == [("set_power_output", "ps", 2, True)]
    panel.controller.completed.emit("set_power_output", None)
    reported.cooler_status = "制冷机：启动 3/3，稳定 4/4，已就绪"
    panel.controller.updated.emit(reported, ())
    assert on.isEnabled()
    click(panel, "powerOnButton")
    assert panel.controller.calls[-1] == ("set_power_output", "ps", 2, True)
    panel.controller.completed.emit("set_power_output", None)
    panel.channels.setCurrentIndex(panel.channels.findData(1))
    assert "接管" not in on.text()


def test_cooler_progress_hidden_without_power_roles(panel):
    label = child(panel, QtWidgets.QLabel, "coolerStatusLabel")
    assert label is not None
    assert label.isHidden()


def test_real_controller_dmm_poll_csv_and_close_with_fake_station(app, tmp_path, monkeypatch):
    import csv
    import json
    import time
    from PySide6.QtTest import QTest
    from irworkbench.config import load_station_config
    from irworkbench.gui.station_worker import StationController

    path = tmp_path / "station.json"
    path.write_text(json.dumps({"station_id": "offline-test", "access": "exclusive_direct",
        "sdk_prefix": "missing-sdk", "poll_interval_ms": 20, "stale_ms": 100,
        "devices": {"meter": {"driver": "dmm6500", "dmm_mode": "diode",
                    "connection": {"port": "COM9", "timeout_ms": 100}}}}), encoding="utf-8")
    cfg = load_station_config(path)

    class FakeStation:
        def __init__(self, sdk, config):
            self.connected = False
            self.mode = "diode"
        def connect(self, device):
            self.connected = True
        def is_connected(self, device):
            return self.connected
        def set_dmm_mode(self, device, mode):
            self.mode = mode
        def read(self, device, channel=None):
            return {"value": 0.625, "mode": self.mode, "unit": "A" if self.mode == "dci" else "V"}
        def close(self):
            self.connected = False

    def factory(config, parent=None):
        return StationController(config, parent, sdk_loader=lambda prefix: object(), station_factory=FakeStation)

    def wait_until(predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert predicate()

    panel = StationPanel(cfg, controller_factory=factory)
    try:
        panel.show()
        click(panel, "connectDeviceButton")
        wait_until(lambda: child(panel, QtWidgets.QPushButton, "readButton").isEnabled())
        child(panel, QtWidgets.QComboBox, "modeCombo").setCurrentIndex(1)
        click(panel, "setModeButton")
        wait_until(lambda: "0.625 A" in child(panel, QtWidgets.QPlainTextEdit, "readingText").toPlainText())
        csv_path = tmp_path / "real-worker.csv"
        record_path = child(panel, QtWidgets.QLineEdit, "recordPathField")
        wait_until(record_path.isEnabled)
        monkeypatch.chdir(tmp_path)
        record_path.setText("real-worker.csv")
        click(panel, "startRecordingButton")
        wait_until(lambda: child(panel, QtWidgets.QPushButton, "stopRecordingButton").isEnabled())
        assert panel.capture_context()["telemetry_csv"] == str(csv_path.resolve())
        record_path.setText("unrelated-field.csv")
        assert panel.capture_context()["telemetry_csv"] == str(csv_path.resolve())
        click(panel, "startPollingButton")
        wait_until(lambda: child(panel, QtWidgets.QPushButton, "stopPollingButton").isEnabled())
        wait_until(lambda: panel._samples and panel._samples[0].sequence >= 3)
        click(panel, "stopPollingButton")
        wait_until(lambda: child(panel, QtWidgets.QPushButton, "startPollingButton").isEnabled())
        click(panel, "stopRecordingButton")
        wait_until(lambda: child(panel, QtWidgets.QPushButton, "startRecordingButton").isEnabled())
        assert panel.capture_context()["telemetry_csv"] is None
        with csv_path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert any(row["status"] == "fresh" and row["unit"] == "A" and row["value"] == "0.625" for row in rows)
    finally:
        panel.close()
        wait_until(lambda: panel.is_stopped)
        panel.deleteLater()
