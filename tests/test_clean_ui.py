"""Tests for pure-core StepRegistry, DesignCanvas, ScriptEditorDialog, and CleanWorkbenchWindow."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from irworkbench.config import CaptureConfig, DeviceConfig, PowerChannel, PowerConfig, StationConfig
from irworkbench.gui.clean_window import _StepWorker, create_clean_window
from irworkbench.gui.design_canvas import DesignCanvas
from irworkbench.gui.script_dialog import ScriptEditorDialog
from irworkbench.steps import PythonScriptStep, StepContext, StepRegistry, TestStep, default_registry


class _FakeStationController(QObject):
    updated = Signal(object, object)
    completed = Signal(str, object)
    failed = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple] = []
        self.ownership = object()
        self.power_evidence = object()

    def submit(self, operation: str, *args) -> bool:
        self.calls.append((operation, *args))
        return True

    def lock_for_capture(self, *, protect_power: bool = False) -> bool:
        self.calls.append(("lock_for_capture", protect_power))
        return True

    def set_capture_active(self, active: bool) -> bool:
        self.calls.append(("set_capture_active", active))
        return True

    def unlock_power_after_capture(self) -> bool:
        self.calls.append(("unlock_power_after_capture",))
        return True

    def close(self) -> bool:
        self.calls.append(("close",))
        return True


class _FakeCaptureController(QObject):
    ready = Signal(bool)
    previewed = Signal(object)
    completed = Signal(object, object)
    failed = Signal(str, str)
    stopped = Signal()

    def __init__(self, config, parent=None, **kwargs) -> None:
        super().__init__(parent)
        self.kwargs = kwargs
        self.native_released = True
        self.calls: list[tuple] = []

    def set_configuration_active(self, active: bool) -> bool:
        self.calls.append(("set_configuration_active", active))
        return True

    def acquire(self, destination, metadata) -> bool:
        self.calls.append(("acquire", Path(destination), dict(metadata)))
        return True

    def cancel(self) -> bool:
        self.calls.append(("cancel",))
        return True

    def close(self) -> None:
        self.calls.append(("close",))
        self.stopped.emit()


def _sample_station_config() -> StationConfig:
    devices = {
        "cooler_udp6730": DeviceConfig(driver="udp6730", connection={"port": "COM6"}, channels=(1,)),
        "detector_dp100": DeviceConfig(driver="dp100", connection={"serial": "1427A905"}, channels=(1,)),
    }
    power = PowerConfig(
        detector=PowerChannel("detector_dp100", 1, 12.0, 2.0, 0.05, 0.02, 2.0, 0.01, 3000),
        cooler=PowerChannel("cooler_udp6730", 1, 12.0, 2.0, 0.05, 0.02, 2.0, 0.01, 3000),
        off_delay_ms=5000,
        sample_max_age_ms=4000,
        sample_interval_ms=200,
        startup_min_a=0.1,
        startup_samples=3,
        stable_max_a=0.3,
        stable_samples=5,
        stable_variation_a=0.02,
    )
    return StationConfig(
        station_id="tc002a-test",
        sdk_prefix=Path("sdk"),
        devices=devices,
        poll_interval_ms=400,
        stale_ms=4000,
        power=power,
        capture=CaptureConfig(backend="fx3", name="fx3_0", valid_bits=16, frames=100, timeout_ms=5000, discard_frames=12),
    )


def test_steps_module_has_no_qt_or_gui_imports():
    code = (
        "import sys, irworkbench.steps; "
        "assert 'PySide6' not in sys.modules; "
        "assert 'silx' not in sys.modules; "
        "assert 'irworkbench.gui' not in sys.modules"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_default_registry_and_python_script_step():
    reg = default_registry()
    ids = [s.step_id for s in reg.list_steps()]
    assert "hm615_drift_replay" in ids
    assert "python_script" in ids

    step = reg.get("python_script")
    assert isinstance(step, PythonScriptStep)
    logs: list[str] = []
    points: list[dict] = []
    ctx = StepContext(on_log=logs.append, on_point=points.append)
    res = step.run(
        ctx,
        {
            "code": (
                "arr = np.array([2.0, 4.0, 6.0])\n"
                "emit_metric('Avg', float(arr.mean()), ordinal=1)\n"
                "vars['ok'] = True\n"
                "print('done')\n"
            )
        },
    )
    assert res["vars"]["ok"] is True
    assert points == [{"ordinal": 1, "name": "Avg", "value": 4.0}]
    assert "done" in logs


def test_design_canvas_layout_and_mode_switch(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    canvas = DesignCanvas()
    canvas.add_item(
        {"id": "b1", "kind": "button", "title": "测试按钮", "x": 40, "y": 50, "w": 160, "h": 50, "bind": {"action": "stop"}}
    )
    exported = canvas.export_layout()
    assert len(exported) == 1 and exported[0]["x"] == 40 and exported[0]["bind"]["action"] == "stop"

    canvas.set_design_mode(False)
    assert canvas._design_mode is False
    canvas.load_layout(exported)
    assert len(canvas.items) == 1
    canvas.close()
    app.processEvents()


def test_script_editor_dialog_runs_code(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    shared_vars: dict = {}
    points: list[dict] = []
    dlg = ScriptEditorDialog(
        "vars['x'] = 123\nemit_metric('M', 9.5, ordinal=1)\nprint('hello_dlg')\n",
        shared_vars=shared_vars,
        on_point=points.append,
    )
    assert dlg.run_script() is True
    assert shared_vars["x"] == 123
    assert points == [{"ordinal": 1, "name": "M", "value": 9.5}]
    assert "hello_dlg" in dlg.output.toPlainText()
    dlg.close()
    app.processEvents()


def test_reference_canvas_config_loads_without_power_policy(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "canvas_layouts" / "tc002a_rd_default.json"
    assert cfg_path.is_file()
    raw_text = cfg_path.read_text(encoding="utf-8")
    assert "D:\\" not in raw_text and "C:\\" not in raw_text
    assert '"power_policy"' not in raw_text

    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())
    win.load_layout_file(cfg_path)
    assert win._active_role == "rd_debug"
    assert win.tab_widget.count() == 3
    assert any((it.spec.get("bind") or {}).get("action") == "station_custom_power" for it in win.all_items())
    win.close()
    app.processEvents()


def test_bounded_single_slot_preview_drops_stale_frames(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _ = QApplication.instance() or QApplication(["test"])
    worker = _StepWorker(PythonScriptStep(), {}, {}, [])
    signals = 0

    def _on_avail() -> None:
        nonlocal signals
        signals += 1

    worker.frame_available.connect(_on_avail)
    for idx in range(50):
        worker.push_frame(np.full((4, 4), idx, dtype=np.uint16))

    assert signals == 1
    assert worker.dropped_preview_frames == 49
    latest = worker.take_frame()
    assert latest is not None and int(latest[0, 0]) == 49
    assert worker.take_frame() is None


def test_clean_window_station_lifecycle_and_interlock_reason(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    ctrl = _FakeStationController()
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=ctrl)

    win._connect_station()
    assert ("connect", "cooler_udp6730") in ctrl.calls
    assert ("connect", "detector_dp100") in ctrl.calls
    assert ("start_polling",) in ctrl.calls

    state = SimpleNamespace(connected=frozenset({"cooler_udp6730", "detector_dp100"}), polling=True)
    samples = (
        SimpleNamespace(
            device_id="cooler_udp6730",
            status="fresh",
            age_s=0.4,
            values={"output_enabled": True, "setpoint_v": 12.0, "current_limit_a": 2.0, "measured_v": 12.0, "measured_a": 0.23},
        ),
        SimpleNamespace(
            device_id="detector_dp100",
            status="fresh",
            age_s=0.4,
            values={"output_enabled": False, "setpoint_v": 12.0, "current_limit_a": 2.0, "measured_v": 0.01, "measured_a": 0.0},
        ),
    )
    ctrl.updated.emit(state, samples)
    assert "cooler_udp6730" in win.lbl_station_devices.text()
    assert "cooler_udp6730[ON]: 12.00V/0.230A" in win.lbl_station_readback.text()
    assert "detector_dp100[OFF]: 0.01V/0.000A" in win.lbl_station_readback.text()

    stale_samples = (
        SimpleNamespace(device_id="cooler_udp6730", status="stale", age_s=4.2, values={}),
    )
    ctrl.updated.emit(state, stale_samples)
    assert "cooler_udp6730: stale (age 4.2s)" in win.lbl_station_readback.text()

    # Switching Design <-> Run must preserve connection and polling
    calls_before = len(ctrl.calls)
    win.set_design_mode(False)
    win.set_design_mode(True)
    assert len(ctrl.calls) == calls_before

    # Interlock rejection reason is displayed verbatim
    ctrl.failed.emit("set_power_output", "请先连接制冷机和探测器两路电源")
    assert "请先连接制冷机和探测器两路电源" in win.lbl_interlock.text()

    # Custom power button, completion readback log, & per-device disconnect
    custom_item = next(it for it in win.canvas.items if it.spec["kind"] == "button")
    custom_item.spec["bind"] = {"action": "station_custom_power", "role": "cooler", "enabled": True}
    win._on_canvas_action(custom_item)
    assert ("set_power_output", "cooler_udp6730", 1, True) in ctrl.calls

    ctrl.completed.emit("set_power_output", {"output_enabled": True, "measured_v": 12.0, "measured_a": 0.23})
    log_items = [it for it in win.canvas.items if it.spec["kind"] == "log"]
    assert any("ON 12.00V / 0.230A" in it.log_box.toPlainText() for it in log_items)

    win._disconnect_station()
    assert ("stop_polling",) in ctrl.calls
    assert ("disconnect", "cooler_udp6730") in ctrl.calls
    assert ("disconnect", "detector_dp100") in ctrl.calls
    assert ("disconnect",) not in ctrl.calls
    win.close()
    app.processEvents()


def test_direct_power_off_requires_explicit_confirmation(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    ctrl = _FakeStationController()
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=ctrl)

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.No)
    btn_off = next(it for it in win.canvas.items if (it.spec.get("bind") or {}).get("action") == "station_detector_off")
    win._on_canvas_action(btn_off)
    assert ("set_power_output", "detector_dp100", 1, False) not in ctrl.calls

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    win._on_canvas_action(btn_off)
    assert ("set_power_output", "detector_dp100", 1, False) in ctrl.calls
    win.close()
    app.processEvents()


def test_detector_actions_and_capture_configuration_fence(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    ctrl = _FakeStationController()
    caps: list[_FakeCaptureController] = []

    def _cap_factory(cfg, parent=None, **kwargs):
        cap = _FakeCaptureController(cfg, parent, **kwargs)
        caps.append(cap)
        return cap

    win = create_clean_window(
        StepRegistry(),
        station_config=_sample_station_config(),
        station_controller=ctrl,
        capture_controller_factory=_cap_factory,
    )

    win._start_capture_preview()
    assert len(caps) == 1
    cap = caps[0]

    btn_tint = next(it for it in win.canvas.items if it.spec["kind"] == "button")
    btn_tint.spec["bind"] = {"action": "detector_set_tint", "integration_us": 2500.0, "frame_hz": 50.0, "empty_us": 300.0}
    win._on_canvas_action(btn_tint)
    assert ("set_configuration_active", True) in cap.calls
    assert ("detector_set_tint", 2500.0, 50.0, 300.0) in ctrl.calls

    ctrl.completed.emit("detector_set_tint", None)
    assert ("set_configuration_active", False) in cap.calls

    state = SimpleNamespace(
        connected=frozenset({"cooler_udp6730", "detector_dp100"}),
        polling=True,
        detector_state="ready",
        detector_power_ready=True,
        detector_boot_remaining_ms=0,
        detector_settings={"integration_us": 2500.0, "frame_hz": 50.0},
    )
    ctrl.updated.emit(state, ())
    assert "ACK设定(非物理读回): integration_us=2500.0" in win.lbl_detector_status.text()

    win.close()
    app.processEvents()


def test_capture_preview_batch_and_native_release_gate(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    ctrl = _FakeStationController()
    caps: list[_FakeCaptureController] = []

    def _cap_factory(cfg, parent=None, **kwargs):
        cap = _FakeCaptureController(cfg, parent, **kwargs)
        caps.append(cap)
        return cap

    win = create_clean_window(
        StepRegistry(),
        station_config=_sample_station_config(),
        station_controller=ctrl,
        capture_controller_factory=_cap_factory,
    )

    win._start_capture_preview()
    cap = caps[0]
    assert ("lock_for_capture", True) in ctrl.calls
    assert "ownership" in cap.kwargs and "power_evidence" in cap.kwargs

    cap.ready.emit(True)
    frame = np.full((8, 8), 4096, dtype=np.uint16)
    cap.previewed.emit(frame)
    p2d = next(it for it in win.all_items() if it.spec["kind"] == "plot2d")
    assert p2d._last_image is not None and int(p2d._last_image[0, 0]) == 4096

    win._acquire_capture_batch(tmp_path)
    assert ("set_capture_active", True) in ctrl.calls
    assert any(c[0] == "acquire" and c[1] == tmp_path for c in cap.calls)

    batch = SimpleNamespace(pixels=np.full((4, 8, 8), 5000, dtype=np.uint16))
    cap.completed.emit(tmp_path / "run_1", batch)
    assert ("set_capture_active", False) in ctrl.calls
    kpi = next(it for it in win.all_items() if it.spec["kind"] == "kpi")
    assert kpi.kpi_val.text() == "5000.0"

    # Unconfirmed native release retains station lock
    cap.native_released = False
    win._stop_capture_preview()
    assert ("unlock_power_after_capture",) not in ctrl.calls
    assert win._capture_release_unknown is True

    win.close()
    app.processEvents()


def test_multipage_tabs_save_load_and_menu_statusbar(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())

    assert win.tab_widget.count() == 3
    menus = [a.text() for a in win.menuBar().actions()]
    assert any("文件" in m for m in menus)
    assert any("工程" in m for m in menus)
    assert any("工位" in m for m in menus)
    assert "3 页" in win.sb_page.text()

    win.add_canvas_page("4. 自定义页")
    assert win.tab_widget.count() == 4
    win.rename_current_page("4. 改名后")
    assert win.tab_widget.tabText(3) == "4. 改名后"

    out_file = tmp_path / "layout_v2.json"
    win.save_layout_file(out_file)
    win.remove_current_page()
    assert win.tab_widget.count() == 3

    win.load_layout_file(out_file)
    assert win.tab_widget.count() == 4
    assert win.tab_widget.tabText(3) == "4. 改名后"
    win.close()
    app.processEvents()


def test_hidden_tab_plot2d_skips_redraw_until_visible(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())

    # Active tab is Page 0 (power_init); Page 1 (live_imaging) holds p2d
    win.tab_widget.setCurrentIndex(0)
    p2d = next(it for it in win.all_canvases()[1].items if it.spec["kind"] == "plot2d")
    draw_calls = 0
    orig_add = p2d.plot2d.addImage

    def _counted_add(*args, **kwargs):
        nonlocal draw_calls
        draw_calls += 1
        return orig_add(*args, **kwargs)

    monkeypatch.setattr(p2d.plot2d, "addImage", _counted_add)

    win.update_image(np.full((8, 8), 100, dtype=np.uint16))
    win.update_image(np.full((8, 8), 200, dtype=np.uint16))
    win.update_image(np.full((8, 8), 300, dtype=np.uint16))
    assert draw_calls == 0
    assert win._coalesced_frames >= 1

    # Switching to Page 1 flushes the cached image once
    win.tab_widget.setCurrentIndex(1)
    assert draw_calls == 1
    assert p2d._last_image is not None and int(p2d._last_image[0, 0]) == 300
    win.close()
    app.processEvents()


def test_runtime_mode_hides_all_designer_chrome_and_switches_profiles(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())

    # Default startup is clean Runtime Mode
    assert win._design_mode_active is False
    assert win.toolbox.isHidden()
    assert win.prop_box.isHidden()
    assert win.design_toolbar.isHidden()
    assert win._tab_corner.isHidden()
    assert win.act_design_mode.isChecked() is False

    # Entering Design Mode reveals all 4 designer chrome widgets
    win.set_design_mode(True)
    assert win._design_mode_active is True
    assert not win.toolbox.isHidden()
    assert not win.prop_box.isHidden()
    assert not win.design_toolbar.isHidden()
    assert not win._tab_corner.isHidden()
    assert win.act_design_mode.isChecked() is True

    # Exiting Design Mode hides them again
    win.set_design_mode(False)
    assert win.toolbox.isHidden()
    assert win.prop_box.isHidden()
    assert win.design_toolbar.isHidden()
    assert win._tab_corner.isHidden()

    # Switching to Operator profile loads 2 clean pages with no R&D clutter
    win.load_builtin_profile("tc002a_operator.json")
    assert win.tab_widget.count() == 2
    actions = {(it.spec.get("bind") or {}).get("action") for it in win.all_items()}
    assert "station_custom_power" not in actions
    assert "serial_cmd" not in actions
    assert "python_script" not in actions

    # Switching back to R&D profile restores 3 pages
    win.load_builtin_profile("tc002a_rd_default.json")
    assert win.tab_widget.count() == 3
    win.close()
    app.processEvents()


def test_runtime_and_steps_have_no_qt_or_gui_imports():
    code = (
        "import sys, irworkbench.steps, irworkbench.runtime; "
        "assert 'PySide6' not in sys.modules; "
        "assert 'silx' not in sys.modules; "
        "assert 'irworkbench.gui' not in sys.modules"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_command_registry_extensible_without_window_dispatch_edits(monkeypatch):
    from irworkbench.runtime import CommandSpec, ParamSpec

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())

    seen: list[dict] = []
    win.command_registry.register(
        CommandSpec("blackbody.set_target", "设置黑体目标温度", params=(ParamSpec("temp_c", "float", default=25.0, unit="°C"),)),
        lambda args: seen.append(args),
    )
    win.canvas.add_item(
        {
            "id": "btn_bb",
            "kind": "button",
            "title": "设置黑体 35°C",
            "x": 20,
            "y": 20,
            "w": 120,
            "h": 40,
            "bind": {"command": "blackbody.set_target", "args": {"temp_c": 35.0}},
        }
    )
    btn_bb = next(it for it in win.canvas.items if it.spec["id"] == "btn_bb")
    win._on_canvas_action(btn_bb)
    assert seen == [{"temp_c": 35.0}]
    win.close()
    app.processEvents()


def test_multi_plot2d_independent_sources_and_multi_plot1d_no_duplication(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())
    win.load_pages(
        [
            {
                "id": "multi_src",
                "title": "多源测试",
                "widgets": [
                    {"id": "p2d_raw", "kind": "plot2d", "title": "RAW", "x": 10, "y": 10, "w": 200, "h": 180, "bind": {"source": "capture.latest_raw"}},
                    {"id": "p2d_rfpn", "kind": "plot2d", "title": "RFPN", "x": 220, "y": 10, "w": 200, "h": 180, "bind": {"source": "analysis.rfpn.map"}},
                    {"id": "p1d_a", "kind": "plot1d", "title": "Curve A", "x": 10, "y": 200, "w": 200, "h": 180, "bind": {"x": "run.ordinal", "series": [{"y": "analysis.noise3d.total", "label": "Δtotal"}]}},
                    {"id": "p1d_b", "kind": "plot1d", "title": "Curve B", "x": 220, "y": 200, "w": 200, "h": 180, "bind": {"x": "run.ordinal", "series": [{"y": "analysis.noise3d.total", "label": "Δtotal"}]}},
                ],
            }
        ],
        layout_id="multi_test",
    )
    win.update_image(np.full((4, 4), 111, dtype=np.uint16), source_id="capture.latest_raw")
    win.update_image(np.full((4, 4), 222, dtype=np.uint16), source_id="analysis.rfpn.map")
    win._flush_pending_image()

    p2d_raw = next(it for it in win.canvas.items if it.spec["id"] == "p2d_raw")
    p2d_rfpn = next(it for it in win.canvas.items if it.spec["id"] == "p2d_rfpn")
    assert p2d_raw._last_image is not None and int(p2d_raw._last_image[0, 0]) == 111
    assert p2d_rfpn._last_image is not None and int(p2d_rfpn._last_image[0, 0]) == 222

    win.append_point({"ordinal": 1, "noise3d_total": 1.25})
    win.append_point({"ordinal": 2, "noise3d_total": 1.50})
    xs, ys = win.data_store.get_series("run.ordinal", "analysis.noise3d.total")
    assert xs == [1.0, 2.0]
    assert ys == [1.25, 1.50]
    win.close()
    app.processEvents()


def test_step_worker_cancelled_terminal_state_and_operator_role_gate(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])

    class _SlowStopStep(TestStep):
        step_id = "slow_stop"
        name = "Slow Stop"

        def run(self, ctx: StepContext, params: dict) -> dict:
            ctx.is_stopped = lambda: True
            from irworkbench.steps import StepCancelled
            if ctx.is_stopped():
                raise StepCancelled("cancelled by test")
            return {}

    worker = _StepWorker(_SlowStopStep(), {}, {}, [])
    statuses: list[str] = []
    worker.finished.connect(statuses.append)
    worker.run()
    assert statuses == ["CANCELLED"]

    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())
    win.load_builtin_profile("tc002a_operator.json")
    assert win._active_role == "operator"
    win.canvas.add_item(
        {
            "id": "sneaky_py",
            "kind": "button",
            "title": "Sneaky Script",
            "x": 10,
            "y": 10,
            "w": 100,
            "h": 40,
            "bind": {"command": "python.script", "args": {"code": "print('nope')"}},
        }
    )
    sneaky = next(it for it in win.canvas.items if it.spec["id"] == "sneaky_py")
    win._on_canvas_action(sneaky)
    assert "权限" in win.lbl_interlock.text() or "operator" in win.lbl_interlock.text() or "R&D" in win.lbl_interlock.text()

    # Operator cannot bypass via step.run(step_id='python_script'), set_design_mode(True), or unknown role
    win.canvas.add_item(
        {
            "id": "sneaky_step_py",
            "kind": "button",
            "title": "Sneaky Step",
            "x": 10,
            "y": 60,
            "w": 100,
            "h": 40,
            "bind": {"command": "step.run", "args": {"step_id": "python_script"}},
        }
    )
    sneaky_step = next(it for it in win.canvas.items if it.spec["id"] == "sneaky_step_py")
    win._on_canvas_action(sneaky_step)
    assert "python_script" in win.lbl_interlock.text() or "R&D" in win.lbl_interlock.text()

    win.set_design_mode(True)
    assert win._design_mode_active is False

    import pytest
    with pytest.raises(PermissionError):
        win.command_registry.execute("serial.cmd", {"serial_cmd": "AT"}, role="guest")

    win.close()
    app.processEvents()


def test_builtin_profiles_all_bindings_valid_and_hidden_plot1d_deferred(monkeypatch):
    from irworkbench.runtime import resolve_command_binding, resolve_kpi_source, resolve_plot1d_binding

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["test"])
    win = create_clean_window(StepRegistry(), station_config=_sample_station_config(), station_controller=_FakeStationController())

    for profile in ("tc002a_operator.json", "tc002a_rd_default.json"):
        win.load_builtin_profile(profile)
        for it in win.all_items():
            bind = it.spec.get("bind") or {}
            if it.spec["kind"] == "button":
                cmd_id, args = resolve_command_binding(bind)
                assert cmd_id in win.command_registry._specs, (profile, it.spec["id"], cmd_id)
                win.command_registry.validate_args(cmd_id, args)
            elif it.spec["kind"] == "kpi" and bind:
                src = resolve_kpi_source(bind)
                assert src in ("analysis.mean_dn", "analysis.noise3d.total", "analysis.noise3d.temporal", "analysis.temporal_noise_dn")
            elif it.spec["kind"] == "plot1d":
                x_key, series = resolve_plot1d_binding(bind)
                assert x_key == "run.ordinal" and len(series) >= 1

        # append_point works without error and updates KPIs while deferring hidden Plot1D redraw
        win.tab_widget.setCurrentIndex(0)
        win.append_point({"ordinal": 1, "mean_dn": 4321.5, "noise3d_total": 1.75, "noise3d_t": 1.1, "temporal_noise_dn": 0.9})
        kpi_mean = next(it for it in win.all_items() if it.spec["id"] == "kpi_mean")
        assert kpi_mean.kpi_val.text() == "4321.5"

    # Empty KPI bind does not crash append_point, and _apply_props_to_selected clears stale command/source
    win.load_builtin_profile("tc002a_rd_default.json")
    win.set_design_mode(True)
    win.canvas.add_item({"id": "empty_kpi", "kind": "kpi", "title": "Empty", "x": 10, "y": 10, "w": 80, "h": 50, "bind": {}})
    win.append_point({"ordinal": 2, "mean_dn": 5000.0})

    btn_conn = next(it for it in win.all_items() if it.spec["id"] == "btn_connect")
    win.canvas._on_select(btn_conn)
    idx = win.cmb_action.findText("detector_open")
    win.cmb_action.setCurrentIndex(idx)
    assert "command" not in btn_conn.spec["bind"]
    assert resolve_command_binding(btn_conn.spec["bind"])[0] == "detector.open"

    win.close()
    app.processEvents()
