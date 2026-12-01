"""Exercise the scan page with a virtual station and the frozen RAW backend."""

import csv
import json
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np
from PySide6 import QtCore, QtWidgets
import pytest

from test_live_capture_gui import sdk_prefix, window


def wait_for(condition, timeout=8):
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        QtWidgets.QApplication.processEvents()
        sleep(0.01)
    assert condition()


class ScanStation(QtCore.QObject):
    updated = QtCore.Signal(object, object)
    completed = QtCore.Signal(str, object)
    failed = QtCore.Signal(str, str)
    stopped = QtCore.Signal()

    def __init__(self, config, parent):
        super().__init__(parent)
        self.calls = []
        self.batch_active = False
        self.preview_active = False
        self.state = SimpleNamespace(
            connected=frozenset({"supply"}), polling=True, recording=True,
            recording_path=str(Path(config.capture.name).parent / "telemetry.csv"),
            detector_state="ready", detector_power_ready=True, detector_settings={}, detector_acks=(),
            detector_power_expires_at=monotonic() + 60,
        )
        QtCore.QTimer.singleShot(0, self.publish)

    def publish(self):
        self.updated.emit(self.state, ())

    def set_capture_active(self, active):
        self.batch_active = active
        return True

    def lock_for_capture(self, *, protect_power=False):
        self.preview_active = True
        return True

    def unlock_power_after_capture(self):
        self.preview_active = False
        return True

    def submit(self, operation, *args):
        assert not self.batch_active
        self.calls.append((operation, args))
        if operation == "detector_set_tint":
            self.state.detector_settings = dict(zip(("integration_us", "frame_hz", "empty_us"), args))
        QtCore.QTimer.singleShot(0, lambda: (self.publish(), self.completed.emit(operation, ())))
        return True

    def close(self):
        QtCore.QTimer.singleShot(0, self.stopped.emit)


@pytest.fixture
def scan_page(window, tmp_path, monkeypatch, sdk_prefix):
    replay = tmp_path / "input"
    replay.mkdir()
    pixels = np.arange(6 * 4 * 6, dtype=np.uint16).reshape(6, 4, 6)
    pixels.tofile(replay / "frames.raw")
    with (replay / "frames.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("frame_index", "width", "height", "pixel_format", "storage_bits",
                         "bit_depth", "application_sequence", "source_timestamp_ns", "lost_frames"))
        for index in range(len(pixels)):
            writer.writerow((index, 6, 4, "RAW16_LE", 16, 14, index + 1, 20_000_000 * (index + 1), 0))
    profile_path = tmp_path / "detector.json"
    profile_path.write_text('{"schema_version": 1, "detector": {"id": "TC002A"}}', encoding="utf-8")
    configuration = tmp_path / "station.json"
    configuration.write_text(json.dumps({
        "station_id": "scan-replay", "access": "exclusive_direct", "sdk_prefix": str(sdk_prefix),
        "devices": {"supply": {"driver": "udp6730", "connection": {"port": "COM6", "timeout_ms": 100}}},
        "capture": {"backend": "raw_replay", "name": "input", "frames": 2, "discard_frames": 1},
        "detector": {
            "connection": {"port": "COM5", "timeout_ms": 100},
            "steps": ["phase"], "settings": {"phase_ns": 70},
            "profile": str(profile_path),
            "features": str(Path(__file__).parents[1] / "config/features/tc002a.jsonc"),
        },
    }), encoding="utf-8")
    plan_path = tmp_path / "tint.json"
    plan_path.write_text(json.dumps({"variable": "tint", "values": [5000, 1000], "frame_hz": 50,
                                    "empty_us": 15000, "settle_ms": 300, "ready_timeout_ms": 1000}),
                         encoding="utf-8")
    output = tmp_path / "runs"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *args: (str(plan_path), ""))
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(output))
    panel = window.open_station(configuration, controller_factory=ScanStation)
    assert panel is not None, window.statusBar().currentMessage()

    def button(name):
        widget = window.findChild(QtWidgets.QPushButton, name)
        assert widget is not None, name
        return widget

    button("previewButton").click()
    window.pages.setCurrentIndex(1)
    button("scanPlanButton").click()
    start, stop = button("scanStartButton"), button("scanStopButton")
    try:
        wait_for(start.isEnabled)
    except AssertionError:
        pytest.fail(f"scan unavailable: {window.statusBar().currentMessage()}, "
                    f"source={window._capture} ready={window._capture_ready}, "
                    f"plan={window._scan_plan}, state={panel._state}")
    return panel, start, stop, button, output, pixels


def test_scan_page_runs_two_tint_points_and_keeps_station_open(window, scan_page):
    panel, start, stop, button, output, pixels = scan_page
    start.click()
    assert stop.isEnabled()
    canvas = window.scan_plot.getWidgetHandle()
    terminal_images = []
    window._scan.finished.connect(lambda *_: terminal_images.append(np.asarray(canvas.buffer_rgba()).copy()))
    assert not button("acquireButton").isEnabled()
    assert not panel.findChild(QtWidgets.QPushButton, "setPhaseButton").isEnabled()
    panel._submit("detector_set_phase", 80)
    wait_for(lambda: not stop.isEnabled())
    assert panel.controller.calls == [("detector_set_tint", (5000, 50, 15000)),
                                      ("detector_set_tint", (1000, 50, 15000))]
    [record] = output.glob("*/record.json")
    assert json.loads(record.read_text(encoding="utf-8"))["status"] == "completed"
    with record.with_name("curves.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    curve = window.scan_plot.getCurve("Mean [DN]")
    np.testing.assert_array_equal(curve.getXData(), [5000, 1000])
    np.testing.assert_array_equal(curve.getYData(), [float(row["mean_dn"]) for row in rows])
    left, right = window.scan_plot.getXAxis().getLimits()
    assert left < 1000 < 5000 < right
    QtWidgets.QApplication.processEvents()
    [terminal_image] = terminal_images
    np.testing.assert_array_equal(terminal_image, np.asarray(canvas.buffer_rgba()),
                                  err_msg="Scan ended before rendering its last curve point")
    for row, expected in zip(rows, (pixels[1:3], pixels[4:6])):
        child = record.parent / row["capture"]
        meta = json.loads((child / "record.json").read_text(encoding="utf-8"))
        assert meta["measurement_class"] == "replay"
        assert meta["requested_discard_frames"] == 1
        assert meta["telemetry_csv"] == panel.controller.state.recording_path
        assert meta["detector_settings"]["integration_us"] == int(row["value"])
        assert meta["requested_settings"] == {"integration_us": int(row["value"]),
                                              "frame_hz": 50, "empty_us": 15000}
        assert meta["batches"][0]["observed_frame_hz"] == 50
        assert float(row["mean_dn"]) == expected.mean()
        np.testing.assert_array_equal(np.fromfile(child / "frames.raw", dtype="<u2"), expected.ravel())
    assert panel.controller.state.polling and panel.controller.state.recording
    assert window.station_panel is panel and not panel.is_stopped
    assert not panel.controller.batch_active


@pytest.mark.parametrize("publish_loss", [True, False])
def test_scan_rejects_stale_supply_evidence_before_first_batch(window, scan_page, publish_loss):
    panel, start, stop, _, output, _ = scan_page
    start.click()
    wait_for(lambda: window._scan is not None and window._scan._phase == "settling")
    state = panel.controller.state
    if publish_loss:
        state.detector_power_ready = False
    else:
        state.detector_power_expires_at = monotonic() + 0.02
    panel.controller.publish()
    wait_for(lambda: window._scan is None)
    [record] = output.glob("*/record.json")
    result = json.loads(record.read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert "供电" in result["diagnostic"]
    assert not list(output.rglob("frames.raw"))
    assert panel.controller.calls == [("detector_set_tint", (5000, 50, 15000))]
    assert window.station_panel is panel and not panel.is_stopped
    assert state.polling and state.recording and panel.controller.preview_active
    assert not panel.controller.batch_active
    assert not stop.isEnabled()
