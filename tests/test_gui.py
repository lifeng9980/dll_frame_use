"""Offline GUI acceptance tests; run with QT_QPA_PLATFORM=offscreen."""
from pathlib import Path
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("SILX_OPENGL", "False")

import numpy as np
import pytest
from PySide6 import QtCore, QtGui, QtWidgets

from irworkbench.gui.window import create_window


@pytest.fixture(scope="module")
def app():
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    yield application


@pytest.fixture
def window(app):
    widget = create_window()
    yield widget
    widget.close()
    widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    app.processEvents()


def test_all_pages_and_docks_initialize_from_packaged_ui(window):
    from importlib.resources import files
    from silx.gui.plot import ImageView, Plot1D, Plot2D, StackView

    resources = files("irworkbench.gui")
    for name in ("window.ui", "raw_options.ui", "dataset_key.ui"):
        assert resources.joinpath(name).is_file()
    assert isinstance(window, QtWidgets.QMainWindow)
    assert window.pages.count() == 3
    assert [window.pages.tabText(i) for i in range(3)] == ["实时成像", "扫描实验", "算法分析"]
    assert len(window.findChildren(QtWidgets.QDockWidget)) == 2
    assert isinstance(window.image_view, ImageView)
    assert isinstance(window.scan_plot, Plot1D)
    assert isinstance(window.analysis_plot, Plot2D)
    assert isinstance(window.stack_view, StackView)
    assert window.current_data is None
    for name in ("connectButton", "acquireButton", "scanStartButton", "analyzeButton"):
        assert not window.findChild(QtWidgets.QPushButton, name).isEnabled()
    for index in range(3):
        window.pages.setCurrentIndex(index)
        window.show()
        QtWidgets.QApplication.processEvents()


@pytest.mark.parametrize("dtype,data_type", [("<u2", "u16"), ("<u4", "u32")])
def test_open_raw_preserves_pixels_and_bit_depth(window, tmp_path, dtype, data_type):
    largest = 4294967295 if data_type == "u32" else 65535
    data = np.array([[1, 25, largest], [10, 30, 40000]], dtype=dtype)
    path = tmp_path / "探测器.raw"
    data.tofile(path)
    signals = []
    window.dataset_loaded.connect(signals.append)
    assert window.open_path(path, width=3, height=2, data_type=data_type)
    np.testing.assert_array_equal(window.current_data, data[np.newaxis])
    assert window.current_data.dtype == data.dtype
    np.testing.assert_array_equal(window.image_view.getImage().getData(), data)
    np.testing.assert_array_equal(window.stack_view.getData(copy=False), data[np.newaxis])
    assert signals[0] is window.current_data
    assert window.current_path == path


def test_raw_sequence_uses_real_stack(window, tmp_path):
    data = np.arange(24, dtype="<u4").reshape(4, 2, 3)
    path = tmp_path / "sequence.raw"
    data.tofile(path)
    assert window.open_path(path, width=3, height=2, data_type="u32")
    np.testing.assert_array_equal(window.stack_view.getData(copy=False), data)
    np.testing.assert_array_equal(window.image_view.getImage().getData(), data[0])
    assert window.current_data.dtype == np.dtype("uint32")


def test_uint32_image_profile_axes_fit_their_canvases(window, tmp_path, monkeypatch):
    from types import SimpleNamespace

    area = QtCore.QRect(0, 0, 1600, 900)
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    window.resize(1229, 706)
    window.show()
    image = np.zeros((12, 16), dtype=np.uint32)
    image[0, 0] = np.iinfo(image.dtype).max
    path = tmp_path / "high-counts.npz"
    np.savez(path, frames=image)
    assert window.open_path(path)
    QtWidgets.QApplication.processEvents()
    window.image_view.setSideHistogramDisplayed(True)
    QtWidgets.QApplication.processEvents()
    assert window.image_view.isSideHistogramDisplayed()

    for plot, value_axis in ((window.image_view._histoHPlot, "yaxis"),
                             (window.image_view._histoVPlot, "xaxis")):
        canvas = plot.getWidgetHandle()
        canvas.draw()
        axes = canvas.figure.axes[0]
        assert getattr(axes, value_axis).get_offset_text().get_text()
        labels = axes.get_tightbbox(canvas.get_renderer())
        bounds = canvas.figure.bbox
        assert labels.xmin >= bounds.xmin - 1 and labels.ymin >= bounds.ymin - 1, labels
        assert labels.xmax <= bounds.xmax + 1 and labels.ymax <= bounds.ymax + 1, labels


def test_tiff_file_dialog_really_selects_and_loads(window, tmp_path):
    import tifffile

    data = np.array([[1, 65535], [101, 40000]], dtype=np.uint16)
    path = tmp_path / "帧.tiff"
    tifffile.imwrite(path, data)
    selected = []

    def select_file():
        dialog = QtWidgets.QApplication.activeModalWidget()
        assert isinstance(dialog, QtWidgets.QFileDialog)
        dialog.selectFile(str(path))
        selected.append(dialog.selectedFiles())
        dialog.accept()

    QtCore.QTimer.singleShot(0, select_file)
    window.open_action.trigger()
    assert selected
    np.testing.assert_array_equal(window.current_data, data)
    np.testing.assert_array_equal(window.analysis_plot.getActiveImage().getData(), data)
    assert window.current_data.dtype == np.dtype("uint16")


def test_multiple_npz_keys_require_explicit_selection(window, tmp_path):
    path = tmp_path / "datasets.npz"
    first = np.zeros((2, 3), dtype=np.uint16)
    chosen = np.arange(12, dtype=np.uint32).reshape(2, 2, 3)
    np.savez(path, first=first, chosen=chosen)
    shown = []

    def choose_key():
        dialog = QtWidgets.QApplication.activeModalWidget()
        assert isinstance(dialog, QtWidgets.QDialog)
        combo = dialog.findChild(QtWidgets.QComboBox, "keyCombo")
        assert set(combo.itemText(i) for i in range(combo.count())) == {"first", "chosen"}
        combo.setCurrentText("chosen")
        shown.append(True)
        dialog.accept()

    QtCore.QTimer.singleShot(0, choose_key)
    assert window.open_path(path)
    assert shown
    np.testing.assert_array_equal(window.current_data, chosen)


def test_npz_single_key_and_explicit_key_open_without_dialog(window, tmp_path):
    data = np.arange(6, dtype=np.float32).reshape(2, 3)
    path = tmp_path / "single.npz"
    np.savez(path, image=data)
    assert window.open_path(path)
    np.testing.assert_array_equal(window.current_data, data)
    assert window.open_path(path, key="image")
    assert window.current_data.dtype == data.dtype


def test_raw_options_dialog_is_designer_based(window, tmp_path):
    data = np.arange(12, dtype="<u4").reshape(2, 2, 3)
    path = tmp_path / "sequence.raw"
    data.tofile(path)

    def choose_shape():
        dialog = QtWidgets.QApplication.activeModalWidget()
        dialog.findChild(QtWidgets.QSpinBox, "widthSpin").setValue(3)
        dialog.findChild(QtWidgets.QSpinBox, "heightSpin").setValue(2)
        dialog.findChild(QtWidgets.QComboBox, "typeCombo").setCurrentIndex(1)
        dialog.accept()

    QtCore.QTimer.singleShot(0, choose_shape)
    assert window.open_path(path)
    np.testing.assert_array_equal(window.current_data, data)


def test_cancel_dialog_preserves_previous_dataset(window, tmp_path):
    path = tmp_path / "single.npz"
    np.savez(path, image=np.ones((2, 3), dtype=np.uint16))
    assert window.open_path(path)
    previous = window.current_data
    raw = tmp_path / "other.raw"
    np.zeros((2, 3), dtype="<u2").tofile(raw)
    QtCore.QTimer.singleShot(0, lambda: QtWidgets.QApplication.activeModalWidget().reject())
    assert not window.open_path(raw)
    assert window.current_data is previous
    assert window.current_path == path


def test_cancel_npz_key_keeps_existing_dataset(window, tmp_path):
    current_path = tmp_path / "current.npz"
    np.savez(current_path, image=np.ones((2, 3), dtype=np.uint16))
    assert window.open_path(current_path)
    previous = window.current_data
    path = tmp_path / "multiple.npz"
    np.savez(path, a=np.zeros((2, 3)), b=np.ones((2, 3)))
    QtCore.QTimer.singleShot(0, lambda: QtWidgets.QApplication.activeModalWidget().reject())
    assert not window.open_path(path)
    assert window.current_data is previous
    assert window.current_path == current_path


def test_switching_stack_to_image_updates_visible_analysis_view(window, tmp_path):
    stack = np.arange(24, dtype=np.uint16).reshape(4, 2, 3)
    sequence = tmp_path / "sequence.npz"
    np.savez(sequence, stack=stack)
    assert window.open_path(sequence)
    views = window.findChild(QtWidgets.QStackedWidget, "analysisViews")
    assert views.currentIndex() == 1
    image = tmp_path / "image.npz"
    np.savez(image, image=stack[0])
    assert window.open_path(image)
    assert views.currentIndex() == 0
    np.testing.assert_array_equal(window.analysis_plot.getActiveImage().getData(), stack[0])


def test_failed_read_is_visible_and_preserves_dataset(window, tmp_path):
    path = tmp_path / "single.npz"
    np.savez(path, image=np.ones((2, 3), dtype=np.uint16))
    assert window.open_path(path)
    previous = window.current_data
    assert not window.open_path(tmp_path / "missing.tiff")
    assert window.current_data is previous
    assert "missing.tiff" in window.statusBar().currentMessage()
    assert window.findChild(QtWidgets.QLabel, "messageLabel").text()


@pytest.mark.parametrize("old_ndim,new_ndim", [(2, 2), (2, 3), (3, 2), (3, 3)])
def test_display_failure_restores_old_views_metadata_and_signal(
    window, tmp_path, monkeypatch, old_ndim, new_ndim
):
    old = np.full((2, 3) if old_ndim == 2 else (2, 2, 3), 1, dtype=np.uint16)
    new = np.full((3, 4) if new_ndim == 2 else (3, 3, 4), 99, dtype=np.uint32)
    old_path, new_path = tmp_path / "old.npz", tmp_path / "new.npz"
    np.savez(old_path, original=old)
    np.savez(new_path, replacement=new)
    assert window.open_path(old_path)
    previous = window.current_data
    labels = {name: window.findChild(QtWidgets.QLabel, name).text()
              for name in ("shapeLabel", "dtypeLabel", "keyLabel")}
    signals = []
    window.dataset_loaded.connect(signals.append)
    original = window.image_view.setImage
    attempts = []

    def fail_after_update(*args, **kwargs):
        original(*args, **kwargs)
        attempts.append(True)
        if len(attempts) == 1:
            raise RuntimeError("injected display failure")

    monkeypatch.setattr(window.image_view, "setImage", fail_after_update)
    assert not window.open_path(new_path)
    assert window.current_data is previous
    assert window.current_path == old_path
    assert signals == []
    assert labels == {name: window.findChild(QtWidgets.QLabel, name).text() for name in labels}
    assert "injected display failure" in window.statusBar().currentMessage()
    np.testing.assert_array_equal(window.image_view.getImage().getData(), old if old_ndim == 2 else old[0])
    views = window.findChild(QtWidgets.QStackedWidget, "analysisViews")
    assert views.currentIndex() == old_ndim - 2
    if old_ndim == 3:
        np.testing.assert_array_equal(window.stack_view.getData(copy=False), old)
        assert window.analysis_plot.getActiveImage() is None
    else:
        np.testing.assert_array_equal(window.analysis_plot.getActiveImage().getData(), old)
        assert window.stack_view.getData(copy=False) is None


@pytest.mark.parametrize("old_ndim", [None, 2, 3])
def test_failed_rollback_hides_invalid_views_clears_state_and_can_recover(
    window, tmp_path, monkeypatch, old_ndim
):
    names = ("shapeLabel", "dtypeLabel", "keyLabel")
    empty_labels = {name: window.findChild(QtWidgets.QLabel, name).text() for name in names}
    if old_ndim is not None:
        old_path = tmp_path / "old.npz"
        np.savez(old_path, old=np.ones((2, 3) if old_ndim == 2 else (2, 2, 3)))
        assert window.open_path(old_path)
    new_path = tmp_path / "new.npz"
    new = np.full((3, 2, 3), 99, dtype=np.uint16)
    np.savez(new_path, replacement=new)
    signals = []
    window.dataset_loaded.connect(signals.append)
    original = window.image_view.setImage

    def fail_every_time(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("persistent display failure")

    monkeypatch.setattr(window.image_view, "setImage", fail_every_time)
    assert not window.open_path(new_path)
    assert window.current_data is None
    assert window.current_path is None
    path_field = window.findChild(QtWidgets.QLineEdit, "pathField")
    assert path_field.text() == path_field.toolTip() == ""
    assert window.image_view.isHidden()
    assert window.findChild(QtWidgets.QStackedWidget, "analysisViews").isHidden()
    assert empty_labels == {name: window.findChild(QtWidgets.QLabel, name).text() for name in names}
    assert signals == []
    assert "persistent display failure" in window.statusBar().currentMessage()
    monkeypatch.setattr(window.image_view, "setImage", original)
    assert window.open_path(new_path)
    np.testing.assert_array_equal(window.current_data, new)
    assert not window.image_view.isHidden()
    assert not window.findChild(QtWidgets.QStackedWidget, "analysisViews").isHidden()
    assert len(signals) == 1


def test_designer_minimum_leaves_space_for_small_screen_title_bar(window):
    assert window.minimumHeight() <= 550


@pytest.mark.parametrize("origin", [(0, 0), (24, 16)])
def test_first_show_fits_complete_frame_in_small_work_area(window, monkeypatch, origin):
    from types import SimpleNamespace

    area = QtCore.QRect(*origin, 1024, 608)
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    window.move(area.right() - 20, area.bottom() - 20)
    window.show()
    QtWidgets.QApplication.processEvents()
    assert area.contains(window.frameGeometry()), (area, window.frameGeometry())
    assert window.width() >= window.minimumWidth()
    assert window.height() >= window.minimumHeight()
    devices = window.findChild(QtWidgets.QDockWidget, "devicesDock")
    assert not devices.isVisible()
    action = window.findChild(QtGui.QAction, "devicesDockAction")
    assert not action.isChecked()
    assert not window.image_view.isSideHistogramDisplayed()
    window.image_view.getShowSideHistogramsAction().trigger()
    assert window.image_view.isSideHistogramDisplayed()
    action.trigger()
    assert devices.isVisible()
    assert window.findChild(QtWidgets.QDockWidget, "datasetDock").isVisible()


def test_first_show_keeps_designer_size_on_wide_screen(window, monkeypatch):
    from types import SimpleNamespace

    area = QtCore.QRect(-2560, 0, 2048, 1104)
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    window.move(-2300, 100)
    window.show()
    expected = window.frameGeometry()
    QtWidgets.QApplication.processEvents()
    assert area.contains(expected)
    assert window.frameGeometry() == expected
    assert window.size() == QtCore.QSize(1280, 820)
    assert window.image_view.isSideHistogramDisplayed()
    assert window.findChild(QtWidgets.QDockWidget, "devicesDock").isVisible()
    assert window.findChild(QtWidgets.QDockWidget, "datasetDock").isVisible()


def test_later_show_keeps_user_size_and_position(window, monkeypatch):
    from types import SimpleNamespace

    area = QtCore.QRect(0, 0, 1024, 608)
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    window.show()
    QtWidgets.QApplication.processEvents()
    assert area.contains(window.frameGeometry())
    window.resize(1180, 720)
    window.move(100, 120)
    expected_size, expected_position = window.size(), window.pos()
    window.hide()
    window.show()
    QtWidgets.QApplication.processEvents()
    assert window.size() == expected_size
    assert window.pos() == expected_position


def test_long_file_metadata_does_not_squeeze_small_screen_view(window, tmp_path, monkeypatch):
    from types import SimpleNamespace

    area = QtCore.QRect(0, 0, 1024, 608)
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    window.show()
    QtWidgets.QApplication.processEvents()
    path = tmp_path / ("long-filename-" * 6 + ".npz")
    np.savez(path, frames=np.ones((3, 24, 32), dtype=np.uint16))
    assert window.open_path(path)
    window.pages.setCurrentIndex(2)
    QtWidgets.QApplication.processEvents()
    dock = window.findChild(QtWidgets.QDockWidget, "datasetDock")
    path_field = window.findChild(QtWidgets.QLineEdit, "pathField")
    assert path_field is not None
    assert path_field.isReadOnly()
    assert path_field.text() == path_field.toolTip() == str(path)
    path_field.selectAll()
    assert path_field.selectedText() == str(path)
    assert dock.width() <= area.width() // 3
    assert window.centralWidget().width() >= 650
    assert area.contains(window.frameGeometry())
