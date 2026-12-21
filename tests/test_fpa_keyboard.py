"""Operator interactions on the real production page with simulated I/O."""
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolButton

from ir_test_designer.core.project import load_project
from ir_test_runner.ws_runner_window import WsRunnerWindow


@pytest.fixture
def bench(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(WsRunnerWindow, "_available_serial_ports", staticmethod(lambda: ["A", "B", "C"]))
    root = Path(__file__).resolve().parents[1] / "examples/ws1000-fpa-production-v2"
    win = WsRunnerWindow(load_project(root), simulation=True)
    win.show()
    win.tab_widget.set_current_index(1)
    app.processEvents()
    try:
        yield win, {r.spec.id: r.widget for r in win.bound_widgets}
    finally:
        win.close()
        app.processEvents()


def test_port_browse_cancel_and_one_explicit_commit(bench, monkeypatch):
    win, _ = bench
    win.set_detector_port("A")
    calls = []
    original = win.session.set_detector_port

    def record(name):
        calls.append(name)
        return original(name)

    monkeypatch.setattr(win.session, "set_detector_port", record)
    combo = win.detector_port_combo
    combo.setFocus()
    for key in (Qt.Key.Key_Down, Qt.Key.Key_Down):
        QTest.keyClick(combo, key)
    assert combo.currentText() == "C" and calls == []
    QTest.keyClick(combo, Qt.Key.Key_Escape)
    assert combo.currentText() == "A"
    QTest.keyClick(combo, Qt.Key.Key_Down)
    QTest.keyClick(combo, Qt.Key.Key_Return)
    QTest.keyClick(combo, Qt.Key.Key_Return)
    assert calls == ["B"] and win.detector_port() == "B"
    QTest.keyClick(combo, Qt.Key.Key_Up)
    win.close_serial_btn.setFocus()
    QApplication.processEvents()
    assert combo.currentText() == "B" and calls == ["B"]


def test_mode_segments_mouse_and_keys_only_edit_local_value(bench):
    win, widgets = bench
    combo = widgets["w_v2_combo_itr_mode"]
    QTest.mouseClick(combo, Qt.MouseButton.LeftButton, pos=QPoint(combo.width() * 3 // 4, 20))
    assert combo.currentIndex() == 1
    assert not combo.view().isVisible()
    for key, index in [(Qt.Key.Key_Up, 0), (Qt.Key.Key_Down, 1), (Qt.Key.Key_Left, 0)]:
        QTest.keyClick(combo, key)
        win._poll_timer.timeout.emit()
        assert combo.currentIndex() == index
        assert win.session.runtime_vars["itr_mode"] == combo.itemText(index)
    assert win.last_report is None


def test_time_stepper_click_and_keyboard_have_same_step(bench):
    win, widgets = bench
    spin = widgets["w_v2_in_gpol_tint"]
    plus = spin.findChild(QToolButton, "increase")
    minus = spin.findChild(QToolButton, "decrease")
    assert plus and minus and plus.width() >= 24 and plus.height() >= 24
    for button, expected in [(plus, 5100), (minus, 5000)]:
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert spin.value() == expected
    QTest.keyClick(spin, Qt.Key.Key_Up)
    win._poll_timer.timeout.emit()
    assert spin.value() == 5100 and win.last_report is None


@pytest.mark.parametrize("control", ["w_v2_in_frame_hz", "w_v2_in_gpol_tint"])
def test_stepper_press_hold_limit_and_direct_edit(bench, control):
    win, widgets = bench
    spin = widgets[control]
    button = spin.findChild(QToolButton, "increase")
    start = spin.value()
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    assert spin.value() == start + spin.singleStep()
    QTest.qWait(680)
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert spin.value() > start + spin.singleStep()
    spin.selectAll()
    QTest.keyClicks(spin, str(start))
    QTest.keyClick(spin, Qt.Key.Key_Return)
    assert spin.value() == start
    spin.setValue(spin.maximum())
    assert not button.isEnabled()
    QTest.keyClick(spin, Qt.Key.Key_Up)
    assert spin.value() == spin.maximum()
    assert win.last_report is None


def test_edits_survive_poll_after_timing_ack_and_next_apply_uses_edits(bench):
    win, widgets = bench
    apply = widgets["w_v2_btn_apply_timing"]
    tint = widgets["w_v2_in_gpol_tint"]
    fps = widgets["w_v2_in_frame_hz"]
    apply.click()
    assert win.wait_for_idle(15000)
    first = win.last_report
    assert first.vars["applied_integration_us"] == 5000
    for expected in (5100, 5200, 5300):
        QTest.mouseClick(tint.findChild(QToolButton, "increase"), Qt.MouseButton.LeftButton)
        win._poll_timer.timeout.emit()
        assert tint.value() == expected
    QTest.keyClick(fps, Qt.Key.Key_Down)
    win._poll_timer.timeout.emit()
    assert fps.value() == 49 and win.last_report is first
    assert "待应用" in tint.caption.text() and "待应用" in fps.caption.text()
    apply.click()
    assert win.wait_for_idle(15000)
    assert win.last_report.vars["applied_integration_us"] == 5300
    assert "待应用" not in tint.caption.text() and "待应用" not in fps.caption.text()
    assert first.vars["applied_integration_us"] == 5000
