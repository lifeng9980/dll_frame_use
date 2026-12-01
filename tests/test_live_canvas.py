"""Native live canvas contract; offscreen only, no physical devices."""
import gc
import os
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import numpy as np
import pytest
from PySide6 import QtCore, QtGui, QtWidgets

from test_live_capture_gui import fake_live, window


def events():
    for _ in range(5):
        QtWidgets.QApplication.processEvents()


def test_live_path_paints_without_silx_and_restores_offline(fake_live, tmp_path, monkeypatch):
    window, _ = fake_live
    source = tmp_path / "offline.npz"
    offline = np.arange(6, dtype=np.uint16).reshape(2, 3)
    np.savez(source, data=offline)
    assert window.open_path(source)
    window._toggle_capture()
    def slow_path(*args, **kwargs):
        pytest.fail("Live frames must not call Matplotlib/silx setImage")
    with monkeypatch.context() as patch:
        patch.setattr(window.image_view, "setImage", slow_path)
        canvas = window.live_canvas
        assert window.findChild(QtCore.QObject, "liveCanvas") is canvas
        frame = np.arange(640 * 512, dtype=np.uint16).reshape(512, 640)
        window._capture.previewed.emit(frame)
        events()
        assert canvas.display_metrics()["painted_frames"] == 1
        np.testing.assert_array_equal(canvas.current_frame, frame)
        assert canvas.current_frame.flags.owndata
        assert not canvas.current_frame.flags.writeable
    window._capture.stopped.emit()
    assert canvas.current_frame is None
    assert canvas.display_metrics()["pending_frames"] == 0
    np.testing.assert_array_equal(window.image_view.getImage().getData(), offline)


def test_latest_frame_coalesces_and_counts_actual_paints(fake_live):
    window, _ = fake_live
    window._toggle_capture()
    canvas = window.live_canvas
    events()
    canvas.reset_metrics()
    painted = []
    canvas.frame_painted.connect(lambda sequence, when: painted.append((sequence, when)))
    for value in range(30):
        frame = np.full((512, 640), value, dtype=np.uint16)
        frame.flags.writeable = False
        canvas.submit_frame(frame)
    metrics = canvas.display_metrics()
    assert metrics["received_frames"] == 30
    assert metrics["pending_frames"] == 1
    assert metrics["painted_frames"] == 0
    assert metrics["replaced_frames"] == 29
    events()
    assert canvas.current_frame[0, 0] == 29
    assert canvas.display_metrics()["painted_frames"] == 1
    assert len(painted) == 1 and painted[0][0] == 30
    count = canvas.display_metrics()["paint_events"]
    canvas.repaint()
    assert canvas.display_metrics()["paint_events"] > count
    assert canvas.display_metrics()["painted_frames"] == 1
    assert len(painted) == 1


def test_batch_last_frame_does_not_retain_whole_batch(fake_live, tmp_path):
    from types import SimpleNamespace
    window, _ = fake_live
    window._toggle_capture()
    pixels = np.full((40, 512, 640), 1900, dtype=np.uint16)
    pixels.flags.writeable = False
    pixels_ref = weakref.ref(pixels)
    window._capture_completed(tmp_path, SimpleNamespace(pixels=pixels))
    del pixels
    gc.collect()
    assert pixels_ref() is None
    events()
    frame = window.live_canvas.current_frame
    assert frame.shape == (512, 640)
    assert frame.flags.owndata and not frame.flags.writeable
    assert np.all(frame == 1900)


def test_independent_readonly_frame_is_reused_but_mutable_view_copied(fake_live):
    window, _ = fake_live
    window._toggle_capture()
    owner = np.full((1, 2, 3), 40, dtype=np.uint16)
    owner.flags.writeable = False
    snapshot = owner[0]
    canvas = window.live_canvas
    canvas.submit_frame(snapshot)
    events()
    assert canvas.current_frame is snapshot
    assert canvas.current_frame.base is owner
    assert not canvas.current_frame.flags.writeable
    mutable = np.full((4, 3), 80, dtype=np.uint16)
    canvas.submit_frame(mutable[::2])
    mutable[:] = 999
    events()
    np.testing.assert_array_equal(canvas.current_frame, np.full((2, 3), 80))
    assert canvas.current_frame.flags.c_contiguous
    assert not np.shares_memory(canvas.current_frame, mutable)


def test_stretch_pixel_mapping_and_uint32_dn_preserved(fake_live):
    window, _ = fake_live
    window._toggle_capture()
    canvas = window.live_canvas
    frame = np.array([[0, 100], [200, 4294967295]], dtype=np.uint32)
    canvas.submit_frame(frame)
    canvas.set_levels(0, 200)
    events()
    image = canvas.display_image
    assert image.format() == QtGui.QImage.Format.Format_Grayscale8
    assert [image.pixelColor(x, y).red() for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))] == [0, 127, 255, 255]
    rect = canvas.image_rect()
    point = QtCore.QPointF(rect.left() + rect.width() * .75, rect.top() + rect.height() * .75)
    assert canvas.pixel_at(point) == (1, 1, 4294967295)
    assert canvas.pixel_at(QtCore.QPointF(-1, -1)) is None
    assert canvas.current_frame.dtype == np.uint32
    with pytest.raises(ValueError):
        canvas.set_levels(100, 100)


def test_hidden_canvas_keeps_only_latest_and_paints_on_return(fake_live):
    window, _ = fake_live
    window._toggle_capture()
    canvas = window.live_canvas
    events()
    canvas.reset_metrics()
    window.pages.setCurrentIndex(1)
    for value in range(10):
        canvas.submit_frame(np.full((2, 3), value, dtype=np.uint16))
        events()
    assert canvas.display_metrics()["painted_frames"] == 0
    assert canvas.display_metrics()["pending_frames"] == 1
    window.pages.setCurrentIndex(0)
    events()
    assert canvas.display_metrics()["painted_frames"] == 1
    assert canvas.current_frame[0, 0] == 9
