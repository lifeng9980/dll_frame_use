"""Designer offline analysis, request provenance, and real worker lifecycle."""
import os
from pathlib import Path
from types import SimpleNamespace
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import numpy as np
import pytest
from PySide6 import QtCore, QtWidgets
from irworkbench.gui.window import create_window


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def window(app):
    widget = create_window()
    yield widget
    widget.close()
    app.processEvents()
    widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)


def control(window, kind, name):
    widget = window.findChild(kind, name)
    assert widget is not None, name
    return widget


def wait_for(app, predicate):
    deadline = time.monotonic() + 8
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert predicate()


def test_designer_analysis_has_explicit_roles_sdk_parameters_and_maps(window):
    combo = control(window, QtWidgets.QComboBox, "analysisOperation")
    assert combo.count() == 5
    for role in ("evaluation", "low", "high", "blind_mask"):
        control(window, QtWidgets.QLineEdit, f"analysis_{role}Path")
        control(window, QtWidgets.QPushButton, f"analysis_{role}Button")
    for name in ("analysisSdkPath", "analysisMetrics", "analysisMap", "analysisCancelButton"):
        assert window.findChild(QtCore.QObject, name) is not None
    assert not control(window, QtWidgets.QPushButton, "analyzeButton").isEnabled()


def test_current_raw_keeps_explicit_dimensions_type_and_sdk_default(window, tmp_path):
    from irworkbench.sdk import DEFAULT_SDK_PREFIX
    path = tmp_path / "评价.raw"
    np.arange(24, dtype=np.uint32).tofile(path)
    assert window.open_path(path, width=3, height=2, data_type="u32")
    control(window, QtWidgets.QPushButton, "analysisCurrentButton").click()
    source = window._analysis_inputs["evaluation"]
    assert (source.path, source.width, source.height, source.data_type) == (path, 3, 2, "u32")
    assert control(window, QtWidgets.QLineEdit, "analysisSdkPath").text() == str(DEFAULT_SDK_PREFIX)
    assert control(window, QtWidgets.QPushButton, "analyzeButton").isEnabled()


def test_analysis_npz_selection_is_explicit_cancel_preserves_role(window, tmp_path, monkeypatch):
    path = tmp_path / "多键.npz"
    np.savez(path, first=np.ones((2, 3)), second=np.zeros((2, 3)))
    monkeypatch.setattr(window, "_choose_npz_key", lambda keys: "second")
    assert window.set_analysis_input("evaluation", path)
    previous = window._analysis_inputs["evaluation"]
    assert previous.key == "second"
    monkeypatch.setattr(window, "_choose_npz_key", lambda keys: None)
    assert not window.set_analysis_input("evaluation", path)
    assert window._analysis_inputs["evaluation"] is previous
    assert window.current_data is None

@pytest.mark.parametrize("operation", ["statistics", "nuc", "noise3d", "burst", "blind_threshold"])
def test_frozen_sdk_analysis_runs_offline_and_displays_units_maps(window, app, tmp_path, monkeypatch, operation):
    import json
    sdk = Path(os.environ["IRWORKBENCH_TEST_SDK"])
    archive = tmp_path / "归档"
    archive.mkdir()
    path = tmp_path / "独立输入.npz"
    low = np.array([[10, 12, 14], [16, 18, 20]], dtype=np.uint16)
    high = (low + np.array([[12, 14, 16], [18, 20, 22]])).astype(np.uint16)
    evaluation = np.stack([low.astype(np.int32) + (high - low) // 2 + n for n in (-1, 0, 1, 2)]).astype(np.uint16)
    np.savez(path, low=low, high=high, evaluation=evaluation, blind=np.zeros((2, 3), dtype=np.uint8))
    for role, key in (("evaluation", "evaluation"), ("low", "low"), ("high", "high"), ("blind_mask", "blind")):
        assert window.set_analysis_input(role, path, key=key)
    combo = control(window, QtWidgets.QComboBox, "analysisOperation")
    combo.setCurrentIndex(window._analysis_operations.index(operation))
    for name, value in {"low_temp_c": "20", "high_temp_c": "40", "volts_per_dn": ".001",
                        "response_min_dn": "1", "response_max_dn": "100", "noise_max_dn": "10"}.items():
        control(window, QtWidgets.QLineEdit, f"analysis_{name}").setText(value)
    control(window, QtWidgets.QLineEdit, "analysisSdkPath").setText(str(sdk))
    control(window, QtWidgets.QLineEdit, "analysisDut").setText("离线DUT")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(archive))
    control(window, QtWidgets.QPushButton, "analyzeButton").click()
    assert window._analysis is not None
    assert not combo.isEnabled()
    wait_for(app, lambda: window._analysis is None)
    record_path, = archive.glob("*/record.json")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "completed", record.get("diagnostic")
    assert record["operation"] == operation
    assert record["dut"] == "离线DUT"
    assert record["inputs"]["evaluation"]["key"] == "evaluation"
    assert record["sdk_build_id"].startswith("abi1|24dc33abc507|Release|")
    text = control(window, QtWidgets.QPlainTextEdit, "analysisMetrics").toPlainText()
    for name, unit in record["units"].items():
        assert f"{name}:" in text and unit in text
    assert control(window, QtWidgets.QComboBox, "analysisMap").count() > 0
    assert window.current_data is None and window.current_path is None
    views = control(window, QtWidgets.QStackedWidget, "analysisViews")
    assert not views.isHidden()
    assert window.analysis_plot.getActiveImage() is not None


def test_worker_cancel_waits_for_real_return_and_then_closes_station(window, app, tmp_path, monkeypatch):
    import irworkbench.analysis_run as core
    started, release = threading.Event(), threading.Event()
    calls = []

    def runner(sdk, request, destination, *, cancelled):
        calls.append(threading.get_ident())
        started.set()
        assert release.wait(6)
        assert cancelled()
        return core.AnalysisResult(Path(destination), {"status": "cancelled", "metrics": {}, "units": {},
                                                     "diagnostic": "cancel requested"}, {})

    monkeypatch.setattr(core, "run_analysis", runner)
    path = tmp_path / "eval.npz"
    np.savez(path, frames=np.ones((2, 2, 3)))
    assert window.set_analysis_input("evaluation", path, key="frames")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    window._start_analysis()
    wait_for(app, started.is_set)
    class Station:
        is_stopped = False
        def close(self):
            calls.append("station closed")
            self.is_stopped = True
    station = Station()
    window.station_panel = station
    window.show()
    try:
        assert not window.close()
        assert window._analysis is not None and window._analysis.isRunning()
        assert "station closed" not in calls
        assert window.isVisible()
        assert calls[0] != threading.get_ident()
    finally:
        release.set()
        wait_for(app, lambda: window._analysis is None)
    wait_for(app, lambda: "station closed" in calls)
    window.close()


def test_worker_exception_is_visible_and_allows_retry(window, app, tmp_path, monkeypatch):
    import irworkbench.analysis_run as core
    def runner(*args, **kwargs):
        raise OSError("archive permission denied")
    monkeypatch.setattr(core, "run_analysis", runner)
    path = tmp_path / "data.npz"
    np.savez(path, data=np.ones((2, 3)))
    assert window.set_analysis_input("evaluation", path, key="data")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    window._start_analysis()
    wait_for(app, lambda: window._analysis is None)
    assert "archive permission denied" in control(window, QtWidgets.QPlainTextEdit, "analysisMetrics").toPlainText()
    assert control(window, QtWidgets.QPushButton, "analyzeButton").isEnabled()
    assert not window._analysis_maps


@pytest.mark.parametrize("operation", ["burst", "blind_threshold"])
def test_required_analysis_parameters_have_no_implicit_defaults(window, tmp_path, operation):
    path = tmp_path / "data.npz"
    np.savez(path, low=np.ones((2, 3)), high=np.full((2, 3), 5), evaluation=np.full((2, 2, 3), 3))
    for role in ("evaluation", "low", "high"):
        assert window.set_analysis_input(role, path, key=role)
    control(window, QtWidgets.QComboBox, "analysisOperation").setCurrentIndex(window._analysis_operations.index(operation))
    with pytest.raises(ValueError, match="请填写"):
        window._analysis_request()


def test_worker_reports_archived_failure_diagnostic_and_clears_prior_maps(window, app, tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    archive.mkdir()
    # A missing input still produces the analysis core's failed archive.
    control(window, QtWidgets.QLineEdit, "analysisSdkPath").setText(os.environ["IRWORKBENCH_TEST_SDK"])
    assert window.set_analysis_input("evaluation", tmp_path / "missing.npz", key="frames")
    window._analysis_maps = {"previous": np.ones((2, 3))}
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(archive))
    window._start_analysis()
    wait_for(app, lambda: window._analysis is None)
    assert "missing.npz" in control(window, QtWidgets.QPlainTextEdit, "analysisMetrics").toPlainText()
    assert not window._analysis_maps
    assert control(window, QtWidgets.QComboBox, "analysisMap").count() == 0


def test_directory_picker_revalidates_request_and_sdk(window, tmp_path, monkeypatch):
    path = tmp_path / "input.npz"
    np.savez(path, data=np.ones((2, 3)))
    assert window.set_analysis_input("evaluation", path, key="data")
    def choose(*args):
        control(window, QtWidgets.QLineEdit, "analysisSdkPath").setText("changed")
        return str(tmp_path)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", choose)
    window._start_analysis()
    assert window._analysis is None
    assert "已改变" in control(window, QtWidgets.QLabel, "messageLabel").text()



@pytest.mark.parametrize("dtype,data_type", [(np.uint16, "u16"), (np.uint32, "u32")])
def test_current_raw_runs_sample_statistics_with_frozen_sdk(window, app, tmp_path, monkeypatch, dtype, data_type):
    import json
    pixels = np.array([[[10, 20], [30, 40]], [[14, 26], [38, 50]]], dtype=dtype)
    path = tmp_path / "评价序列.raw"
    pixels.tofile(path)
    assert window.open_path(path, width=2, height=2, data_type=data_type)
    window._analysis_use_current()
    control(window, QtWidgets.QCheckBox, "analysisSampleStd").setChecked(True)
    control(window, QtWidgets.QCheckBox, "analysisSaveMaps").setChecked(False)
    control(window, QtWidgets.QLineEdit, "analysisSdkPath").setText(os.environ["IRWORKBENCH_TEST_SDK"])
    archive = tmp_path / "out"
    archive.mkdir()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *args: str(archive))
    window._start_analysis()
    wait_for(app, lambda: window._analysis is None)
    record_path, = archive.glob("*/record.json")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "completed", record.get("diagnostic")
    assert record["parameters"]["ddof"] == 1
    assert record["inputs"]["evaluation"]["data_type"] == data_type
    assert record["metrics"]["temporal_noise_dn"] == pytest.approx(pixels.std(axis=0, ddof=1).mean())
    assert record["maps_npz"] is None
    assert not list(record_path.parent.glob("*.npz"))
    np.testing.assert_array_equal(window.current_data, pixels)


def test_result_maps_can_switch_stack_and_image_without_replacing_offline_source(window, tmp_path):
    from irworkbench.analysis_run import AnalysisResult
    stack = np.arange(24).reshape(4, 2, 3)
    image = np.ones((2, 3))
    window._analysis_completed(AnalysisResult(tmp_path, {"status": "completed", "metrics": {}, "units": {}},
                                             {"stack": stack, "map": image}))
    views = control(window, QtWidgets.QStackedWidget, "analysisViews")
    assert views.currentIndex() == 1
    np.testing.assert_array_equal(window.stack_view.getData(copy=False), stack)
    control(window, QtWidgets.QComboBox, "analysisMap").setCurrentIndex(1)
    assert views.currentIndex() == 0
    np.testing.assert_array_equal(window.analysis_plot.getActiveImage().getData(copy=False), image)
    source = tmp_path / "new.npz"
    np.savez(source, data=image)
    assert window.open_path(source)
    assert control(window, QtWidgets.QComboBox, "analysisMap").currentIndex() == -1


def test_close_while_directory_picker_open_never_starts_a_job(window, tmp_path, monkeypatch):
    path = tmp_path / "input.npz"
    np.savez(path, data=np.ones((2, 3)))
    assert window.set_analysis_input("evaluation", path, key="data")
    def choose(*args):
        window.close()
        return str(tmp_path)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", choose)
    window._start_analysis()
    assert window._analysis is None


def test_raw_analysis_cancel_does_not_replace_selected_input(window, tmp_path, monkeypatch):
    path = tmp_path / "frames.raw"
    np.arange(12, dtype=np.uint16).tofile(path)
    monkeypatch.setattr(window, "_choose_raw_options", lambda *args: (3, 2, "u16"))
    assert window.set_analysis_input("evaluation", path)
    previous = window._analysis_inputs["evaluation"]
    monkeypatch.setattr(window, "_choose_raw_options", lambda *args: None)
    assert not window.set_analysis_input("evaluation", path)
    assert window._analysis_inputs["evaluation"] is previous
