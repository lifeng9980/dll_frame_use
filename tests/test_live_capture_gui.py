"""Exercise the main-window capture controls with an installed RAW replay source."""

import csv
import json
import os
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import numpy as np
import pytest
from PySide6 import QtWidgets

from irworkbench.gui.window import create_window
from irworkbench.sdk import DEFAULT_SDK_PREFIX, load_installed_sdk


def wait_for(condition, timeout=5):
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        QtWidgets.QApplication.processEvents()
        sleep(0.01)
    assert condition()


@pytest.fixture
def window():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    widget = create_window()
    widget.show()
    yield widget
    widget.close()
    wait_for(lambda: not widget.isVisible())
    widget.deleteLater()
    app.processEvents()


@pytest.fixture
def sdk_prefix():
    explicit_prefix = os.environ.get("IRWORKBENCH_TEST_SDK")
    prefix = Path(explicit_prefix) if explicit_prefix is not None else DEFAULT_SDK_PREFIX
    if explicit_prefix is None and not prefix.is_dir():
        pytest.skip("Frozen SDK install is unavailable")
    return prefix


def test_main_window_archives_two_rounds_in_one_station_session(window, tmp_path, monkeypatch, sdk_prefix):
    sdk = load_installed_sdk(sdk_prefix)
    replay = tmp_path / "input"
    replay.mkdir()
    pixels = np.arange(8 * 4 * 6, dtype=np.uint16).reshape(8, 4, 6)
    pixels.tofile(replay / "frames.raw")
    with (replay / "frames.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("frame_index", "width", "height", "pixel_format", "storage_bits",
                         "bit_depth", "application_sequence", "source_timestamp_ns", "lost_frames"))
        for i in range(len(pixels)):
            writer.writerow((i, 6, 4, "RAW16_LE", 16, 14, 10 + i, 1000 + i, 0))
    configuration = tmp_path / "station.json"
    configuration.write_text(json.dumps({
        "station_id": "capture-replay", "access": "exclusive_direct", "sdk_prefix": str(sdk_prefix),
        "devices": {"supply": {"driver": "udp6730", "connection": {"port": "COM6", "timeout_ms": 100}}},
        "capture": {"backend": "raw_replay", "name": "input", "frames": 4},
    }), encoding="utf-8")
    output = tmp_path / "runs"
    output.mkdir()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(output))

    panel = window.open_station(configuration)
    assert panel is not None
    preview = window.findChild(QtWidgets.QPushButton, "previewButton")
    acquire = window.findChild(QtWidgets.QPushButton, "acquireButton")
    preview.click()
    wait_for(acquire.isEnabled)
    for expected in np.split(pixels, 2):
        before = set(output.glob("*/record.json"))
        acquire.click()
        wait_for(lambda: acquire.isEnabled() and len(set(output.glob("*/record.json")) - before) == 1)
        [record_path] = set(output.glob("*/record.json")) - before
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["status"] == "completed"
        assert record["measurement_class"] == "replay"
        assert record["sdk_build_id"] == sdk.build_id
        assert record["station_id"] == "capture-replay"
        assert record["batches"][0]["frames"] == 4
        np.testing.assert_array_equal(
            np.fromfile(record_path.parent / "frames.raw", dtype="<u2"), expected.ravel())
        wait_for(lambda: window.live_canvas.current_frame is not None
                 and np.array_equal(window.live_canvas.current_frame, expected[-1]))
        assert not window.live_canvas.current_frame.flags.writeable
        assert window.live_canvas.current_frame.flags.owndata
        assert window.station_panel is panel
        assert not panel.is_stopped


def test_cancelled_batch_keeps_live_telemetry_and_allows_another_round(window, tmp_path, monkeypatch, sdk_prefix):
    from irworkbench.capture import CapturedBatch, FrameStamp
    from irworkbench.gui import capture_worker
    from irworkbench.gui.station_worker import StationController

    sdk = load_installed_sdk(sdk_prefix)
    ir = sdk.binding
    started = Event()
    cancelled = Event()
    pixels = np.arange(6, dtype=np.uint16).reshape(1, 2, 3)
    stamp = FrameStamp(1, 0, 50, 0, ir.IR_HAS_SEQUENCE, ir.IR_TIME_SOURCE, 0)
    frame = CapturedBatch(pixels, (stamp,), 16)

    class Camera:
        def __init__(self, sdk, source):
            assert source.backend == "fx3"

        def open(self):
            pass

        def start(self):
            self.preview_sequence = 0

        def preview(self):
            self.preview_sequence += 1
            preview_stamp = FrameStamp(self.preview_sequence, 0, self.preview_sequence * 50, 0,
                                       ir.IR_HAS_SEQUENCE, ir.IR_TIME_SOURCE, 0)
            return CapturedBatch(pixels, (preview_stamp,), 16)

        def read_batch(self, frames, timeout_ms, discard_frames):
            if not started.is_set():
                started.set()
                if not cancelled.wait(3):
                    raise TimeoutError("Test did not cancel the active read")
                raise ir.SdkCallError("IR_ReadFrames", ir.IR_CANCELLED, "cancelled")
            return frame

        def request_stop(self):
            cancelled.set()

        def stop(self):
            pass

        def close(self):
            pass

    class Supply:
        def __init__(self, sdk, config):
            self.connected = False

        def connect(self, device):
            self.connected = True

        def is_connected(self, device):
            return self.connected

        def read(self, device, channel):
            return {"measured_v": 12.0, "measured_a": 0.25, "output_enabled": True}

        def close(self):
            self.connected = False

    create_controller = capture_worker.CaptureController
    from test_capture_worker import healthy_power

    def create_capture(config, parent, **kwargs):
        kwargs["power_evidence"] = healthy_power()
        return create_controller(config, parent=parent, sdk_loader=lambda prefix: sdk,
                                 session_factory=Camera, **kwargs)

    monkeypatch.setattr(capture_worker, "CaptureController", create_capture)
    configuration = tmp_path / "station.json"
    configuration.write_text(json.dumps({
        "station_id": "capture-fault", "access": "exclusive_direct", "sdk_prefix": str(sdk_prefix),
        "devices": {"supply": {"driver": "udp6730", "connection": {"port": "COM6", "timeout_ms": 100}}},
        "poll_interval_ms": 25,
        "capture": {"backend": "fx3", "name": "fixture-camera", "frames": 1},
    }), encoding="utf-8")
    output = tmp_path / "runs"
    output.mkdir()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(output))
    panel = window.open_station(configuration, controller_factory=lambda config, parent: StationController(
        config, parent=parent, sdk_loader=lambda prefix: sdk, station_factory=Supply))
    telemetry_path = tmp_path / "telemetry.csv"
    panel.findChild(QtWidgets.QLineEdit, "recordPathField").setText(str(telemetry_path))
    panel.controller.submit("connect", "supply")
    panel.controller.submit("start_polling")
    panel.controller.submit("start_recording", telemetry_path)
    wait_for(lambda: panel.capture_context()["telemetry_csv"] == str(telemetry_path))

    window.findChild(QtWidgets.QPushButton, "previewButton").click()
    acquire = window.findChild(QtWidgets.QPushButton, "acquireButton")
    wait_for(acquire.isEnabled)
    acquire.click()
    wait_for(started.is_set)
    before = panel.capture_context()["telemetry_before"][0]["sequence"]
    wait_for(lambda: panel.capture_context()["telemetry_before"][0]["sequence"] > before)
    assert not cancelled.is_set()
    window.findChild(QtWidgets.QPushButton, "cancelCaptureButton").click()
    wait_for(acquire.isEnabled)

    [record_path] = output.glob("*/record.json")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "cancelled"
    assert record["batches"] == []
    assert record["telemetry_csv"] == str(telemetry_path)
    assert not (record_path.parent / "frames.raw").exists()
    assert cancelled.is_set()

    acquire.click()
    wait_for(lambda: acquire.isEnabled() and len(list(output.glob("*/record.json"))) == 2)
    [success_path] = set(output.glob("*/record.json")) - {record_path}
    success = json.loads(success_path.read_text(encoding="utf-8"))
    assert success["status"] == "completed"
    assert success["telemetry_before"][0]["sequence"] > before
    assert panel.capture_context()["telemetry_csv"] == str(telemetry_path)
    assert window.station_panel is panel


# Fault injection below uses no SDK or hardware.
from types import SimpleNamespace
from PySide6 import QtCore


class FakeCapture(QtCore.QObject):
    ready = QtCore.Signal(bool)
    previewed = QtCore.Signal(object)
    completed = QtCore.Signal(object, object)
    failed = QtCore.Signal(str, str)
    stopped = QtCore.Signal()

    def __init__(self, config, parent=None, *, ownership=None, power_evidence=None):
        super().__init__(parent)
        self.power_evidence = power_evidence
        self.rounds = []
        self.close_calls = 0
        self.native_released = True
        self.configuration_active = False

    def set_configuration_active(self, active):
        self.configuration_active = active
        if active:
            self.ready.emit(False)
        return True

    def acquire(self, destination, metadata):
        self.rounds.append((destination, metadata))
        return True

    def close(self):
        self.close_calls += 1


@pytest.fixture
def fake_live(window, monkeypatch):
    from test_station_gui import FakeController, config, state
    from irworkbench.gui.station_panel import StationPanel
    from irworkbench.gui import capture_worker
    cfg = config(True)
    cfg.capture = SimpleNamespace(backend="fx3", name="fake-camera", frames=3)
    panel = StationPanel(cfg, window, controller_factory=FakeController)
    from test_capture_worker import healthy_power
    panel.controller.power_evidence = healthy_power()
    panel.controller.updated.emit(state(["meter", "ps"], polling=True, recording=True), ())
    panel.show()
    window.station_panel, window._station_config = panel, cfg
    panel.detector_write_guard = window._begin_detector_write
    panel.detector_write_finished.connect(window._end_detector_write)
    panel.shutdown_finished.connect(window._station_stopped)
    panel.shutdown_failed.connect(window._station_close_failed)
    monkeypatch.setattr(capture_worker, "CaptureController", FakeCapture)
    window._refresh_capture_controls()
    yield window, panel
    if window._capture is not None:
        window._capture.native_released = True
        window._capture_close_error = None
        window._capture.stopped.emit()
    window._capture_release_unknown = False
    panel.unlock_power_after_capture()
    panel.controller.stopped.emit()


@pytest.mark.parametrize('scanning', [False, True])
def test_manual_and_scan_share_owner_evidence_and_delegate_live_rejection(fake_live, tmp_path, scanning):
    window, panel = fake_live
    window._toggle_capture()
    capture = window._capture
    assert capture.power_evidence is panel.controller.power_evidence
    capture.ready.emit(True)
    panel.controller.power_evidence.observe('supply', 1, None, error='supply disconnected')
    if scanning:
        window._scan = SimpleNamespace(stopping=False)
    try:
        assert window._request_batch(tmp_path, {})
        assert capture.rounds[-1][0] == tmp_path
        assert panel._batch_active
    finally:
        window._scan = None
        window._capture_pending = False
        panel.set_batch_active(False)


def test_capture_guard_blocks_session_termination_and_releases_after_stop(fake_live):
    window, panel = fake_live
    window._toggle_capture()
    for button in ("disconnectDeviceButton", "stopPollingButton", "stopRecordingButton"):
        assert not panel.findChild(QtWidgets.QPushButton, button).isEnabled()
    for operation in ("disconnect", "stop_polling", "stop_recording"):
        panel._submit(operation, "ps")
    assert panel.controller.calls == []
    panel.close()
    assert panel.controller.close_calls == 0
    assert not panel.is_stopped
    window.close()
    assert window._capture.close_calls == 1
    assert panel.controller.close_calls == 0
    window._capture.stopped.emit()
    assert panel.controller.close_calls == 1


@pytest.mark.parametrize("interruption", ["not_ready", "panel_closed", "stopping"])
def test_archive_picker_revalidates_session_and_ready(fake_live, monkeypatch, tmp_path, interruption):
    window, panel = fake_live
    window._toggle_capture()
    controller = window._capture
    controller.ready.emit(True)

    def choose(*args):
        if interruption == "not_ready":
            controller.ready.emit(False)
        elif interruption == "panel_closed":
            panel.is_stopped = True
        else:
            window._stop_capture()
        return str(tmp_path)

    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", choose)
    window._acquire()
    assert controller.rounds == []


def test_capture_constructor_failure_releases_session_guard(fake_live, monkeypatch):
    from irworkbench.gui import capture_worker
    window, panel = fake_live
    def broken(*args, **kwargs):
        raise RuntimeError("construction failure")
    monkeypatch.setattr(capture_worker, "CaptureController", broken)
    window._toggle_capture()
    assert window._capture is None
    assert not panel._capture_owns_power_guard
    assert "construction failure" in window.statusBar().currentMessage()


def test_unknown_native_release_preserves_error_and_fx3_guard(fake_live):
    window, panel = fake_live
    window._toggle_capture()
    window._capture.native_released = False
    window._capture.failed.emit("close", "native release unknown")
    window._capture.stopped.emit()
    assert panel._capture_owns_power_guard
    assert "native release unknown" in window.statusBar().currentMessage()
    panel.close()
    assert panel.controller.close_calls == 0
    window.close()
    assert window.isVisible()


def test_offline_and_live_views_keep_source_consistent_and_stop_restores_offline(fake_live, tmp_path):
    window, panel = fake_live
    path = tmp_path / "offline.npz"
    data = np.ones((2, 3), dtype=np.uint16)
    np.savez(path, image=data)
    assert window.open_path(path)
    window._toggle_capture()
    frame = np.full((2, 3), 99, dtype=np.uint16)
    window._capture.previewed.emit(frame)
    assert window.current_data is None and window.current_path is None
    assert "fake-camera" in window.findChild(QtWidgets.QLineEdit, "pathField").text()
    assert not window.open_path(path)
    window._capture.stopped.emit()
    np.testing.assert_array_equal(window.current_data, data)
    np.testing.assert_array_equal(window.image_view.getImage().getData(), data)
    assert window.current_path == path


def test_preview_detector_write_uses_configuration_fence_and_round_blocks_manual_write(fake_live, monkeypatch, tmp_path):
    window, panel = fake_live
    panel.config.detector = SimpleNamespace()
    window._toggle_capture()
    capture = window._capture
    capture.ready.emit(True)
    assert panel.submit_detector("detector_set_phase", 70)
    assert capture.configuration_active
    assert not window._acquire_button.isEnabled()
    panel.controller.completed.emit("detector_set_phase", None)
    assert not capture.configuration_active
    assert not window._acquire_button.isEnabled()
    capture.ready.emit(True)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    window._acquire()
    assert panel.controller.capture_active and panel._batch_active
    assert panel.submit_detector("detector_set_phase", 80) is False
    capture.failed.emit("cancel", "cancelled")
    assert not panel.controller.capture_active and not panel._batch_active
