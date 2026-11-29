"""Offline tests for the L3/L3.5 layering: Qt-free ``station_core``, thin ``gui``, shim ``app``.

The Qt-free guarantee is proven in a subprocess that blocks every PySide6/shiboken6 import, so the
assertion cannot be satisfied by an already-imported module in the unittest process.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

import numpy as np  # noqa: E402
import app  # noqa: E402
import gui  # noqa: E402
import station_core  # noqa: E402
from config_loader import load_station  # noqa: E402
from purposes import common as purpose_common  # noqa: E402
from purposes import purpose_module  # noqa: E402

QT_BLOCKED_SCRIPT = r"""
import importlib.abc
import sys

BLOCKED = ("PySide6", "shiboken6", "PyQt5", "PyQt6")


class QtBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ImportError("Qt import blocked by test: " + fullname)
        return None


sys.modules["PySide6"] = None
sys.meta_path.insert(0, QtBlocker())

import station_core
import purposes.common as common

config = {"roles": {}, "devices": {}}
station = station_core.Station(config, lambda _message: None)
assert station.state == "READY"
assert station.power_roles() == {}
assert station.pause("headless") == "PAUSED"
assert station.resume() == "READY"
station.close()
assert station.state == "CLOSED"

assert common.Station is station_core.Station
assert common.REVIEW_DECISIONS == ("pass", "fail", "inconclusive")
restart = common.RestartPoint(purpose_id="p01", step_name="capture", reason="headless")
assert restart.require_power_cycle is True
assert sys.modules.get("PySide6") is None
try:
    import PySide6  # noqa: F401
except ImportError:
    pass
else:  # pragma: no cover
    raise AssertionError("PySide6 import was not blocked")
print("QT-FREE-OK")
"""


class QtFreeCore(unittest.TestCase):
    def test_station_core_and_purposes_import_and_run_without_qt(self):
        completed = subprocess.run([sys.executable, "-c", QT_BLOCKED_SCRIPT], cwd=str(STATION_DIR),
                                   capture_output=True, text=True, timeout=180)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("QT-FREE-OK", completed.stdout)

    def test_station_core_source_never_imports_a_gui_toolkit(self):
        source = Path(station_core.__file__).read_text(encoding="utf-8")
        for token in ("import PySide6", "from PySide6", "import shiboken6", "from shiboken6",
                      "QtWidgets", "QtCore", "QtGui"):
            self.assertNotIn(token, source)
        purposes_source = Path(purpose_common.__file__).read_text(encoding="utf-8")
        for token in ("import PySide6", "from PySide6", "QtWidgets", "QtCore", "QtGui",
                      "from app import"):
            self.assertNotIn(token, purposes_source)


class BackwardsCompatibleShim(unittest.TestCase):
    def test_app_reexports_the_core_and_the_shell(self):
        self.assertIs(app.Station, station_core.Station)
        self.assertIs(app.Window, gui.Window)
        self.assertIs(app.main, gui.main)
        self.assertIs(app.load_station, station_core.load_station)
        self.assertEqual(app.DEFAULT_STATION, station_core.DEFAULT_STATION)
        self.assertIs(app.W, gui.W)
        self.assertIs(app.C, gui.C)
        self.assertIs(app.G, gui.G)
        for name in ("Station", "DEFAULT_STATION", "load_station", "normalize_station_config",
                     "expect_rating", "PowerRoleBinding", "commands", "STEPS"):
            with self.subTest(name=name):
                self.assertTrue(hasattr(app, name), name)
                self.assertIn(name, app.__all__)

    def test_purposes_common_uses_the_core_station(self):
        self.assertIs(purpose_common.Station, station_core.Station)


class PurposeEntry(unittest.TestCase):
    def test_single_and_suite_argv_shapes(self):
        kind, argv = gui.build_purpose_argv(["p01"], target="sim-fpa", out_dir="runs/x", frames=4)
        self.assertEqual(kind, "purpose")
        self.assertEqual(argv[:2], ["--target", "sim-fpa"])
        self.assertIn("--frames", argv)
        self.assertNotIn("--only", argv)
        kind, argv = gui.build_purpose_argv(["p01", "p02"], out_dir="runs/x")
        self.assertEqual(kind, "suite")
        self.assertEqual(argv[-2:], ["--only", "01,02"])
        with self.assertRaisesRegex(ValueError, "至少选择一个测试目的"):
            gui.build_purpose_argv([])

    def test_runner_dispatches_to_the_purpose_module(self):
        calls = []
        original = gui.purpose_module
        try:
            class _Module:
                @staticmethod
                def main(argv):
                    calls.append(("purpose", list(argv)))
                    return {"status": "ok", "_artifacts_dir": "runs/purposes/p01"}

            gui.purpose_module = lambda purpose_id: _Module
            messages = []
            result = gui.purpose_runner(["p01"], target="sim-fpa", out_dir="runs/purposes",
                                        log=messages.append)
        finally:
            gui.purpose_module = original
        self.assertEqual(calls[0][0], "purpose")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(messages)


class HeadlessWindowSmoke(unittest.TestCase):
    def setUp(self):
        self.app = gui.W.QApplication.instance() or gui.W.QApplication([])
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = load_station(app.DEFAULT_STATION)
        config["output_dir"] = str(self.temp / "runs")
        self.window = gui.Window(config)
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        self.window.closing = False
        self.window.close()
        self.app.processEvents()

    def test_purpose_and_review_controls_are_wired(self):
        self.assertEqual(self.window.purpose_list.count(), 13)
        self.assertIsInstance(self.window.trend, gui.TrendPlot)
        self.window.trend.add_point(1200.0, 3.0)
        self.window.trend.add_point(1180.0, 3.4)
        self.assertEqual(len(self.window.trend.series), 2)
        self.window.trend.repaint()
        self.assertEqual(self.window.purpose_target.currentText(), "sim-fpa")
        self.assertEqual([self.window.purpose_target.itemText(index)
                          for index in range(self.window.purpose_target.count())],
                         ["sim-fpa", "live", "hil"], "target 必须区分全虚拟/实机/HIL")
        self.assertEqual(
            [self.window.review_decision.itemText(index)
             for index in range(self.window.review_decision.count())],
            list(purpose_common.REVIEW_DECISIONS))
        self.assertIn("power_buttons", vars(self.window))
        # the first four controls stay the power buttons (legacy layout contract)
        self.assertEqual(len(self.window.controls[:4]), 4)

    def test_purpose_run_without_hardware_uses_the_injected_runner(self):
        requested = {}

        def fake_runner(purpose_ids, **kwargs):
            requested.update(purpose_ids=list(purpose_ids), **kwargs)
            return {"status": "ok", "purposes": [{"purpose_id": purpose_ids[0], "status": "ok",
                                                  "artifacts": None}]}

        self.window.purpose_runner = fake_runner
        self.window.purpose_out.setText(str(self.temp / "purposes"))
        self.window.run_purposes(["p01"])
        self.window.future.result(timeout=10)
        self.window.tick()
        self.assertEqual(requested["purpose_ids"], ["p01"])
        self.assertEqual(requested["target"], "sim-fpa")
        self.assertIn("ok", self.window.purpose_status.text())
        self.window.poll.stop()

    def test_manual_review_writes_back_from_the_panel(self):
        archive = self.temp / "p01"
        archive.mkdir()
        summary_path = archive / "summary.json"
        summary_path.write_text(json.dumps({
            "meta": {"purpose_id": "p01"}, "status": "ok", "curves": [],
        }), encoding="utf-8")
        self.window.review_summary.setText(str(summary_path))
        self.window.review_decision.setCurrentText("pass")
        self.window.review_operator.setText("操作员 A")
        self.window.review_note.setText("目视无异常 / RMS 0.9 DN")
        self.assertEqual(self.window.review_payload()["decision"], "pass")
        self.window.submit_manual_review()
        self.window.future.result(timeout=10)
        self.window.tick()
        saved = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertNotIn("manual_review", saved, "复核不得回写测量 summary")
        view = purpose_common.load_manual_review(summary_path)
        self.assertEqual(view["manual_review"]["decision"], "pass")
        self.assertEqual(view["manual_review"]["operator"], "操作员 A")
        self.assertEqual(len(view["manual_review_history"]), 1)
        self.assertIn("pass", self.window.review_status.text())
        self.assertFalse(summary_path.with_name("summary.json.tmp").exists())

    def test_empty_review_path_is_refused_without_touching_disk(self):
        self.window.review_summary.setText("")
        with patch.object(gui.W.QMessageBox, "warning") as warn:
            self.window.submit_manual_review()
        self.assertTrue(warn.called)
        self.assertIsNone(self.window.future)


class _RecordingBench:
    """Bench-level double: the ``Station`` gate above it stays under test."""

    def __init__(self):
        self.calls = []
        self.rails = {}

    def read_power(self, device_id, device_cfg, channel):
        self.calls.append(("read_power", int(channel)))
        return dict(self.rails.get(int(channel), {"enabled": False, "set_voltage": 12.0,
                                                  "set_current": 2.0, "voltage": 0.0,
                                                  "current": 0.0}))

    def set_power_output(self, device_id, device_cfg, channel, enabled):
        self.calls.append(("set_power_output", int(channel), bool(enabled)))
        state = {"enabled": bool(enabled), "set_voltage": 12.0, "set_current": 2.0,
                 "voltage": 12.0 if enabled else 0.0, "current": 0.25 if enabled else 0.0}
        self.rails[int(channel)] = state
        return dict(state)

    def apply(self, frames, log, device_id, device_cfg):
        self.calls.append(("apply", [code for code, _payload in frames]))

    def set_detector_gpol(self, device_id, device_cfg, gpol_v):
        self.calls.append(("set_detector_gpol", float(gpol_v)))

    def capture_with_maps(self, frames, discard, sample_std=0, keep=True):
        self.calls.append(("capture_with_maps", int(frames), int(discard)))
        raise RuntimeError("capture is out of scope for this unit test")

    def close_camera(self):
        self.calls.append(("close_camera",))

    def close_detector(self, device_id):
        self.calls.append(("close_detector", device_id))

    def request_stop(self):
        self.calls.append(("request_stop",))
        return True

    def close(self):
        self.calls.append(("close",))


def _ownership_config(temp):
    return {
        "output_dir": str(Path(temp) / "attempts"),
        "profile": str(Path(temp) / "profile.jsonc"),
        "steps": ["timing"],
        "settings": {"clock_mhz": 10, "sample": 3, "phase_ns": 70, "integration_us": 1000,
                     "frame_hz": 50, "empty_us": 19000, "frames": 2, "discard": 0},
        "roles": {
            "detector_power": {"device": "pwr", "channel": 1, "mode": "managed"},
            "cooler_power": {"device": "pwr", "channel": 2, "mode": "managed"},
            "detector": {"device": "det", "mode": "managed"},
        },
        "devices": {
            "pwr": {"driver": "it6332a", "connection": {"type": "serial", "port": "COM1"}},
            "det": {"driver": "detector-serial", "connection": {"type": "serial", "port": "COM2"}},
        },
    }


class ExecutionOwnership(unittest.TestCase):
    """APP-B: one run owner spans the whole measurement; foreign threads may only read/cancel."""

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        self.bench = _RecordingBench()
        self.station = station_core.Station(self.config, lambda _message: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def test_cross_thread_control_is_rejected_and_writes_nothing(self):
        token = self.station.begin_measurement("p01 室温测试")
        outcomes = {}

        def intrude():
            probes = {
                "output": lambda: self.station.output("detector_power", False),
                "set_gpol": lambda: self.station.set_gpol(1.5),
                "apply_timing": lambda: self.station.apply_timing(
                    {"integration_us": 1000, "frame_hz": 50, "empty_us": 19000}, {}),
                "capture": lambda: self.station.capture_measurement(2, 0),
                "close_detector": self.station.close_detector_connections,
                "preview": self.station.preview,
                "clear_uncertain": lambda: self.station.clear_write_uncertain("intrusion"),
                "release_handles": self.station.release_all_handles,
                "safe_shutdown": self.station.safe_shutdown,
                "run": lambda: self.station.run([], self.config["settings"], self.config["profile"]),
                "close": self.station.close,
            }
            for name, probe in probes.items():
                try:
                    probe()
                except PermissionError:
                    outcomes[name] = "rejected"
                except BaseException as error:  # noqa: BLE001 - record the unexpected outcome
                    outcomes[name] = f"unexpected:{type(error).__name__}:{error}"

        worker = threading.Thread(target=intrude)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes, {name: "rejected" for name in outcomes})
        self.assertEqual(self.bench.calls, [], "跨线程入侵不得产生任何硬件写")
        self.assertEqual(self.station.execution_state()["owner"]["label"], "p01 室温测试")
        self.assertTrue(self.station.end_measurement(token))
        self.assertIsNone(self.station.execution_state()["owner"])

    def test_owner_thread_may_compose_and_nest_operations(self):
        token = self.station.begin_measurement("p01 室温测试")
        self.assertEqual(self.station.begin_measurement("nested"), token,
                         "同线程嵌套必须复用同一所有者")
        self.station.output("cooler_power", True)
        self.station.output("detector_power", True)
        self.station.set_gpol(1.25)
        with self.assertRaisesRegex(RuntimeError, "capture is out of scope"):
            self.station.capture_measurement(2, 0)
        self.assertFalse(self.station.end_measurement(token), "嵌套释放不得丢弃所有权")
        self.assertEqual(self.station.execution_state()["owner"]["depth"], 1)
        self.assertTrue(self.station.end_measurement(token))
        self.assertIsNone(self.station.execution_state()["owner"])
        self.assertEqual(self.station.state, "READY")
        self.assertIn(("set_detector_gpol", 1.25), self.bench.calls)
        self.assertIn(("set_power_output", 1, True), self.bench.calls)

    def test_foreign_thread_reads_and_cancel_stay_available(self):
        token = self.station.begin_measurement("p02 关断测试")
        observed = {}

        def observer():
            observed["state"] = self.station.execution_state()
            observed["telemetry"] = self.station.telemetry()
            observed["stop"] = self.station.request_stop()

        worker = threading.Thread(target=observer)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(observed["state"]["owner"]["label"], "p02 关断测试")
        self.assertIn("detector_power", observed["telemetry"])
        self.assertTrue(observed["stop"], "测量期间必须允许其他线程发取消信号")
        self.assertIn(("request_stop",), self.bench.calls)

        self.assertTrue(self.station.enter_teardown(token))
        self.assertEqual(self.station.execution_state()["owner"]["phase"], "teardown")
        self.assertFalse(self.station.request_stop(), "进入安全收尾后必须拒绝迟到的停止信号")
        self.assertTrue(self.station.end_measurement(token))

    def test_a_second_measurement_cannot_start_concurrently(self):
        token = self.station.begin_measurement("p01 室温测试")
        outcome = {}

        def contender():
            try:
                self.station.begin_measurement("p02 关断测试")
            except RuntimeError as error:
                outcome["error"] = str(error)

        worker = threading.Thread(target=contender)
        worker.start()
        worker.join(10)
        self.assertIn("禁止并发测量", outcome.get("error", ""))
        self.assertTrue(self.station.end_measurement(token))

    def test_status_queries_never_clear_write_uncertain(self):
        self.station.write_uncertain = True
        self.assertTrue(self.station.execution_state()["write_uncertain"])
        self.station.telemetry()
        self.assertTrue(self.station.execution_state()["write_uncertain"],
                        "状态查询不得重新取得设备写控制权")


class PurposeExecutionOwnership(unittest.TestCase):
    """The purpose engine reserves the station and releases it on success / error / cancel."""

    def _ctx(self, temp, target="live"):
        profile = Path(temp) / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = _ownership_config(temp)
        config["profile"] = str(profile)
        station = station_core.Station(config, lambda _message: None)
        station.sdk = _RecordingBench()
        self.addCleanup(setattr, station, "sdk", None)
        self.addCleanup(setattr, station, "_measure_owner", None)
        return purpose_common.build_context(
            ["--target", target, "--fast", "--power-wait-s", "0",
             "--out-dir", str(Path(temp) / "out")],
            station=station, provider=purpose_common.LiveProvider(), log=lambda _m: None), station

    def test_measurement_is_owned_and_released_after_an_error(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp)
        seen = []

        def boom(_ctx):
            seen.append(station.execution_state()["owner"])
            raise RuntimeError("purpose body boom")

        with self.assertRaisesRegex(RuntimeError, "purpose body boom"):
            purpose_common.execute_purpose("p02", "关断测试", boom, ctx)
        self.assertIsNotNone(seen[0], "测量期间必须登记执行所有者")
        self.assertEqual(seen[0]["thread"], threading.get_ident())
        self.assertIsNone(station.execution_state()["owner"], "异常后必须释放所有权")
        self.assertIsNone(ctx.execution_token)
        self.assertEqual(station.state, "READY")

    def test_cancel_releases_ownership(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp)

        def cancel(_ctx):
            raise purpose_common.PurposeCancelledError("操作员已取消当前目的")

        with self.assertRaises(purpose_common.PurposeCancelledError):
            purpose_common.execute_purpose("p02", "关断测试", cancel, ctx)
        self.assertIsNone(station.execution_state()["owner"])
        self.assertEqual(station.state, "READY")

    def test_teardown_phase_is_entered_before_the_safe_power_off(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp)
        phases = []
        original_enter = station.enter_teardown

        def enter(token):
            phases.append(station.execution_state()["owner"]["phase"])
            return original_enter(token)

        station.enter_teardown = enter
        purpose_common.execute_purpose("p02", "关断测试", lambda _c: {"status": "ok"}, ctx)
        # Success is committed (phase=teardown) before the finally's idempotent mark_teardown, so the
        # safe power-off always runs with a stop-refusing owner.
        self.assertEqual(phases, ["teardown"])

    def test_offline_analysis_does_not_reserve_the_station(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp)
        ctx.offline_analysis = True
        summary = purpose_common.execute_purpose("p10", "国军标计算",
                                                 lambda _c: {"status": "ok"}, ctx)
        self.assertIsNone(station.execution_state()["owner"])
        self.assertEqual(summary["meta"]["measurement_class"], "analysis")
class _InstrumentPort:
    """Instrument-level double (``DirectInstrumentPort`` surface) for the real ``Station``."""

    def __init__(self, *, output_delay_s=0.0):
        self.calls = []
        self.rails = {}
        self.output_delay_s = float(output_delay_s)

    def read_power(self, device_id, device_cfg, channel):
        self.calls.append(("read_power", int(channel)))
        return dict(self.rails.get(int(channel), {"enabled": False, "set_voltage": 12.0,
                                                  "set_current": 2.0, "voltage": 0.0,
                                                  "current": 0.0}))

    def set_power_output(self, device_id, device_cfg, channel, enabled, **_ignored):
        if self.output_delay_s:
            time.sleep(self.output_delay_s)
        self.calls.append(("set_power_output", int(channel), bool(enabled)))
        state = {"enabled": bool(enabled), "set_voltage": 12.0, "set_current": 2.0,
                 "voltage": 12.0 if enabled else 0.0, "current": 0.25 if enabled else 0.0}
        self.rails[int(channel)] = state
        return dict(state)

    def read_dmm(self, device_id, device_cfg):
        self.calls.append(("read_dmm", device_id))
        return 0.962

    def read_blackbody(self, device_id, device_cfg):
        self.calls.append(("read_blackbody", device_id))
        return {"source": "real", "actual_c": 20.0, "setpoint_c": 20.0, "stable": True}

    def set_blackbody(self, device_id, device_cfg, target_c):
        self.calls.append(("set_blackbody", device_id, float(target_c)))
        return {"source": "real", "actual_c": float(target_c), "setpoint_c": float(target_c),
                "stable": True}


class _FramesBench(_RecordingBench):
    """Bench double that returns a small frame stack (happy-path owner run)."""

    def capture_with_maps(self, frames, discard, sample_std=0, keep=True):
        self.calls.append(("capture_with_maps", int(frames), int(discard)))
        return (np.zeros((int(frames), 2, 2), dtype=np.uint16), [], np.zeros((2, 2)),
                np.zeros((2, 2)), (0.0, 0.0), 1)


class _BlockingBench(_RecordingBench):
    """Bench double whose native call blocks on an event (mock-native ``Station.run`` path)."""

    def __init__(self):
        super().__init__()
        self.capture_entered = threading.Event()
        self.capture_release = threading.Event()
        self.apply_entered = None
        self.apply_release = None
        self.raise_on_gpol = False
        self.capture_raise_cancelled = False
        self.capture_fail_times = 0

    def capture_with_maps(self, frames, discard, sample_std=0, keep=True):
        self.calls.append(("capture_with_maps", int(frames), int(discard)))
        self.capture_entered.set()
        self.capture_release.wait(5)
        return (np.zeros((int(frames), 2, 2), dtype=np.uint16), [], np.zeros((2, 2)),
                np.zeros((2, 2)), (0.0, 0.0), 1)

    def capture(self, frames, discard):
        """Native-style ``Station.run`` capture (blocking, with cancel/transient knobs)."""
        self.calls.append(("capture", int(frames), int(discard)))
        self.capture_entered.set()
        self.capture_release.wait(5)
        if self.capture_raise_cancelled:
            raise RuntimeError(
                "IR_ReadFrames (8) [IR_CANCELLED] Measurement or acquisition cancelled")
        if self.capture_fail_times > 0:
            self.capture_fail_times -= 1
            raise RuntimeError("IR_ReadFrames (7) [IR_TIMEOUT] transient frame timeout")
        pixels = np.zeros((int(frames), 2, 2), dtype=np.uint16)
        return pixels, [], (0.0, 0.0), 1

    def apply(self, frames, log, device_id, device_cfg):
        self.calls.append(("apply", [code for code, _payload in frames]))
        if self.apply_entered is not None:
            self.apply_entered.set()
            self.apply_release.wait(5)

    def set_detector_gpol(self, device_id, device_cfg, gpol_v):
        self.calls.append(("set_detector_gpol", float(gpol_v)))
        if self.raise_on_gpol:
            raise RuntimeError("gpol write failed")


class ExecutionOwnershipWithInstruments(unittest.TestCase):
    """Real ``Station`` + instrument/bench doubles: the owner path must actually work."""

    def _station(self, *, port=None, bench=None):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = _ownership_config(temp)
        Path(config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                           encoding="utf-8")
        config["roles"]["blackbody"] = {"device": "bb", "mode": "managed"}
        config["roles"]["dmm"] = {"device": "dmm", "mode": "managed"}
        config["devices"]["bb"] = {"driver": "pcn7-lt", "source": "real",
                                   "connection": {"type": "tcp", "host": "127.0.0.1",
                                                  "tcp_port": 2101}}
        config["devices"]["dmm"] = {"driver": "dmm6500",
                                    "connection": {"type": "visa", "resource": "FAKE"}}
        station = station_core.Station(config, lambda _message: None)
        station.sdk = bench if bench is not None else _RecordingBench()
        station._direct_port = port if port is not None else _InstrumentPort()
        self.addCleanup(setattr, station, "sdk", None)
        self.addCleanup(setattr, station, "_direct_port", station_core.DirectInstrumentPort(station.bench))
        self.addCleanup(setattr, station, "_measure_owner", None)
        return station

    def test_owner_can_write_and_read_through_the_same_reservation(self):
        port = _InstrumentPort()
        station = self._station(port=port, bench=_FramesBench())
        token = station.begin_measurement("p01 室温测试")
        station.output("cooler_power", True)
        station.output("detector_power", True)
        station.set_gpol(1.25)
        self.assertTrue(station.read_blackbody()["stable"])
        self.assertAlmostEqual(station.read_dmm(), 0.962)
        frames, _stamps, _mean, _noise, _summary, _mono = station.capture_measurement(2, 0)
        self.assertEqual(frames.shape[0], 2)
        self.assertTrue(station.end_measurement(token))
        self.assertEqual(station.state, "READY")
        self.assertIn(("set_power_output", 1, True), port.calls)
        self.assertIn(("read_blackbody", "bb"), port.calls)
        self.assertIn(("read_dmm", "dmm"), port.calls)

    def test_execution_state_and_stop_are_reachable_while_native_capture_blocks(self):
        bench = _BlockingBench()
        station = self._station(bench=bench)
        captured = {}

        def run_capture():
            token = station.begin_measurement("p05 积分时间扫描")
            try:
                captured["result"] = station.capture_measurement(2, 0)
            except BaseException as error:  # noqa: BLE001 - surfaced by the assertion below
                captured["error"] = error
            finally:
                station.end_measurement(token)

        worker = threading.Thread(target=run_capture)
        worker.start()
        self.assertTrue(bench.capture_entered.wait(2), "采集必须已进入阻塞的 native 调用")

        started = time.monotonic()
        state = station.execution_state()
        stopped = station.request_stop()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5, "采集阻塞时执行状态与停止必须及时可达，不能等采集结束")
        self.assertEqual(state["owner"]["label"], "p05 积分时间扫描")
        self.assertTrue(stopped)
        self.assertIn(("request_stop",), bench.calls, "停止请求必须送达当前执行者")

        bench.capture_release.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        # The fake capture *succeeded*, but the accepted stop still wins (no silent ok).
        self.assertIsInstance(captured.get("error"), station_core.PurposeCancelledError)
        self.assertIsNone(station.execution_state()["owner"], "采集结束后必须释放所有权")

    def test_foreign_control_is_rejected_immediately_while_the_owner_blocks(self):
        port = _InstrumentPort(output_delay_s=0.8)
        station = self._station(port=port)
        token = station.begin_measurement("p01 室温测试")
        started = threading.Event()
        outcomes = {}

        def intrude():
            started.wait(2)
            time.sleep(0.1)  # the owner is inside the slow port write, holding the state lock
            for name, probe in {
                "output": lambda: station.output("detector_power", True),
                "set_gpol": lambda: station.set_gpol(1.0),
                "capture": lambda: station.capture_measurement(2, 0),
            }.items():
                mark = time.monotonic()
                try:
                    probe()
                except PermissionError:
                    outcomes[name] = time.monotonic() - mark

        intruder = threading.Thread(target=intrude)
        intruder.start()
        started.set()
        station.output("cooler_power", True)  # owner thread: slow port write inside the lock
        intruder.join(10)
        self.assertEqual(set(outcomes), {"output", "set_gpol", "capture"})
        for name, elapsed in outcomes.items():
            self.assertLess(elapsed, 0.3, f"{name} 跨线程入侵必须立即拒绝，不得排队等 owner")
        self.assertNotIn(("set_power_output", 1, True), port.calls, "入侵不得产生电源写")
        self.assertNotIn(("set_detector_gpol", 1.0), station.sdk.calls)
        self.assertTrue(station.end_measurement(token))

    def test_a_direct_public_capture_auto_reserves_the_station(self):
        """No explicit ``begin_measurement``: the public call itself must be the exclusive owner."""
        bench = _BlockingBench()
        station = self._station(bench=bench, port=_InstrumentPort())
        captured = {}

        def direct_capture():
            try:
                captured["result"] = station.capture_measurement(2, 0)
            except BaseException as error:  # noqa: BLE001 - surfaced by the assertion below
                captured["error"] = error

        worker = threading.Thread(target=direct_capture)
        worker.start()
        self.assertTrue(bench.capture_entered.wait(2))

        state = station.execution_state()
        self.assertIsNotNone(state["owner"], "直接调用也必须产生可观察的执行所有者")
        self.assertEqual(state["owner"]["thread"], worker.ident)
        self.assertEqual(state["owner"]["phase"], "measuring")
        self.assertTrue(station.request_stop(), "直接采集阻塞时取消必须可达")
        self.assertIn(("request_stop",), bench.calls)

        intruded = {}

        def intrude():
            try:
                station.output("cooler_power", True)
            except PermissionError as error:
                intruded["error"] = str(error)

        intruder = threading.Thread(target=intrude)
        intruder.start()
        intruder.join(5)
        self.assertIn("error", intruded, "直接采集期间异线程电源写必须被拒绝")
        self.assertNotIn(("set_power_output", 2, True), station._direct_port.calls)

        bench.capture_release.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        # The accepted stop cancels the call even though the fake native capture returned frames.
        self.assertIsInstance(captured.get("error"), station_core.PurposeCancelledError)
        self.assertIsNone(station.execution_state()["owner"], "调用结束后必须释放所有权")
        self.assertEqual(station.state, "READY", "直接调用不应改变工位状态机")

    def test_a_failing_direct_call_still_releases_ownership(self):
        station = self._station(bench=_RecordingBench(), port=_InstrumentPort())
        with self.assertRaisesRegex(RuntimeError, "capture is out of scope"):
            station.capture_measurement(2, 0)
        self.assertIsNone(station.execution_state()["owner"], "异常路径必须释放所有权")
        self.assertEqual(station.state, "READY")
        self.assertTrue(station.begin_measurement("p02 关断测试"))

    def test_direct_write_uncertain_keeps_the_state_and_releases_ownership(self):
        bench = _BlockingBench()
        bench.raise_on_gpol = True
        port = _InstrumentPort()
        port.rails[1] = {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                         "voltage": 12.0, "current": 0.25}
        station = self._station(bench=bench, port=port)
        with self.assertRaisesRegex(RuntimeError, "gpol write failed"):
            station.set_gpol(1.5)
        state = station.execution_state()
        self.assertIsNone(state["owner"], "写不确定后所有权仍必须退场")
        self.assertTrue(state["write_uncertain"], "不确定写必须保留")
        self.assertEqual(state["state"], "AWAITING_RETEST_DECISION")

    def test_station_run_shares_the_same_execution_owner(self):
        bench = _BlockingBench()
        port = _InstrumentPort()
        for channel in (1, 2):
            port.rails[channel] = {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                   "voltage": 12.0, "current": 0.25}
        station = self._station(bench=bench, port=port)
        out = {}

        def run_once():
            try:
                out["result"] = station.run([], station.config["settings"],
                                            station.config["profile"], archive_raw=False)
            except BaseException as error:  # noqa: BLE001 - surfaced by the assertion below
                out["error"] = error

        worker = threading.Thread(target=run_once)
        worker.start()
        self.assertTrue(bench.capture_entered.wait(2), "Station.run 必须已进入原生采集")

        state = station.execution_state()
        self.assertEqual(state["state"], "RUNNING")
        self.assertIsNotNone(state["owner"], "Station.run 必须持有共享执行所有者")
        self.assertEqual(state["owner"]["thread"], worker.ident)
        self.assertTrue(state["owner"]["label"].startswith("run"))
        self.assertTrue(station.request_stop(), "Station.run 期间 C ABI stop 必须可达")

        intruded = {}

        def intrude():
            try:
                station.output("detector_power", False)
            except PermissionError as error:
                intruded["error"] = str(error)

        intruder = threading.Thread(target=intrude)
        intruder.start()
        intruder.join(5)
        self.assertIn("error", intruded, "运行中的 Station.run 不得被异线程控制")
        self.assertNotIn(("set_power_output", 1, False), port.calls)

        bench.capture_release.set()
        worker.join(15)
        self.assertFalse(worker.is_alive())
        # The stop accepted during the native call cancels the run (never an "ok" result).
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError)
        self.assertEqual(station.execution_state()["state"], "READY")
        self.assertIsNone(station.execution_state()["owner"], "run 结束后必须释放所有权")

    def test_maintenance_shutdown_still_runs_with_an_unresolved_register_write(self):
        """p13 ``power_off_only`` is the only write_uncertain exemption (ordered safe-off)."""
        import purposes.common as common
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = Path(temp) / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")

        def make_station():
            port = _InstrumentPort()
            for channel in (1, 2):
                port.rails[channel] = {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                       "voltage": 12.0, "current": 0.25}
            config = _ownership_config(Path(temp) / f"bench{len(port.calls)}")
            config["profile"] = str(profile)
            station = station_core.Station(config, lambda _m: None)
            station.sdk = _RecordingBench()
            station._direct_port = port
            station.write_uncertain = True
            return station, port

        station, port = make_station()
        ctx = common.build_context(
            ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
             "--out-dir", str(Path(temp) / "out")],
            station=station, provider=common.LiveProvider(), log=lambda _m: None)
        module = purpose_module("p13")
        summary = common.execute_purpose("p13", module.TITLE, module.run, ctx, power_off_only=True)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual([entry[2] for entry in port.calls if entry[0] == "set_power_output"],
                         [False, False], "安全关断必须执行")
        # Pre-existing design: a *verified* power-off is the audited transition that clears the flag
        # (ledger reason ``verified_power_off``), never a silent reset.
        self.assertFalse(station.write_uncertain)
        self.assertIsNotNone(station.handoff_ledger)
        self.assertIn("verified_power_off",
                      station.handoff_ledger.path.read_text(encoding="utf-8"))
        self.assertEqual(station.execution_state()["state"], "READY")

        # The exemption must NOT let a normal run start with an unresolved register write.
        normal_station, normal_port = make_station()
        normal = common.build_context(
            ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
             "--out-dir", str(Path(temp) / "out2")],
            station=normal_station, provider=common.LiveProvider(), log=lambda _m: None)
        with self.assertRaisesRegex(RuntimeError, "write_uncertain"):
            common.execute_purpose("p02", "关断测试", lambda _c: {"status": "ok"}, normal)
        self.assertEqual([entry for entry in normal_port.calls if entry[0] == "set_power_output"], [],
                         "普通运行的 write_uncertain 豁免必须不存在")
        self.assertTrue(normal_station.write_uncertain)

    def test_run_does_not_retry_after_a_cancelled_capture(self):
        """IR_CANCELLED / owner stop must abort the retry loop and archive as cancelled."""
        bench = _BlockingBench()
        bench.capture_raise_cancelled = True
        port = _InstrumentPort()
        station = self._station(bench=bench, port=port)
        teardown_tokens = []
        original_enter = station.enter_teardown

        def enter(token):
            teardown_tokens.append(token)
            return original_enter(token)

        station.enter_teardown = enter
        archive_stop = {}
        original_archive = station._archive_result

        def archive(attempt, report):
            # Archiving happens *after* teardown was entered: a late stop must be refused here and
            # must never reach the camera/SDK again.
            archive_stop["accepted"] = station.request_stop()
            return original_archive(attempt, report)

        station._archive_result = archive
        out = {}

        def run_once():
            try:
                out["result"] = station.run([], station.config["settings"],
                                            station.config["profile"], archive_raw=False)
            except BaseException as error:  # noqa: BLE001 - surfaced by the assertions below
                out["error"] = error

        worker = threading.Thread(target=run_once)
        worker.start()
        self.assertTrue(bench.capture_entered.wait(2))
        self.assertTrue(station.request_stop())
        bench.capture_release.set()
        worker.join(15)
        self.assertFalse(worker.is_alive())

        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError,
                              f"取消不得记成取图失败: {out.get('error')!r}")
        captures = [entry for entry in bench.calls if entry[0] == "capture"]
        self.assertEqual(len(captures), 1, "取消后不得自动重试采集")
        self.assertNotIn(("close_camera",), bench.calls,
                         "取消不是瞬时取图失败：不得 close_camera 再重试")
        attempts = sorted(Path(station.config["output_dir"]).glob("*/result.json"))
        self.assertEqual(len(attempts), 1)
        archived = json.loads(attempts[0].read_text(encoding="utf-8"))
        self.assertEqual(archived["status"], "cancelled")
        self.assertEqual(archived["failure_category"], "cancelled")
        self.assertTrue(teardown_tokens, "Station.run 必须在归档收尾前标记 teardown")
        self.assertIs(archive_stop.get("accepted"), False,
                      "归档/收尾阶段到达的 stop 必须被拒绝")
        self.assertEqual(station.execution_state()["state"], "READY")
        self.assertIsNone(station.execution_state()["owner"])

        # The next run is unaffected by the consumed cancel.
        bench.capture_raise_cancelled = False
        bench.capture_entered.clear()
        bench.capture_release.set()
        _pixels, second_report, _attempt = station.run(
            [], station.config["settings"], station.config["profile"], archive_raw=False)
        self.assertEqual(second_report["status"], "ok")

    def test_cancel_between_native_calls_ends_the_run_before_the_next_capture(self):
        bench = _BlockingBench()
        port = _InstrumentPort()
        for channel in (1, 2):
            port.rails[channel] = {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                   "voltage": 12.0, "current": 0.25}
        station = self._station(bench=bench, port=port)
        bench.apply_entered = threading.Event()
        bench.apply_release = threading.Event()
        out = {}

        def run_once():
            try:
                out["result"] = station.run(["timing"], station.config["settings"],
                                            station.config["profile"], archive_raw=False)
            except BaseException as error:  # noqa: BLE001
                out["error"] = error

        worker = threading.Thread(target=run_once)
        worker.start()
        self.assertTrue(bench.apply_entered.wait(2), "必须已进入寄存器写入")
        self.assertTrue(station.request_stop(), "写寄存器期间取消必须可达")
        bench.apply_release.set()
        worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError)
        self.assertEqual([entry for entry in bench.calls if entry[0] == "capture"], [],
                         "取消已在原生调用之间被消费，不得再发起采集")
        attempts = sorted(Path(station.config["output_dir"]).glob("*/result.json"))
        archived = json.loads(attempts[-1].read_text(encoding="utf-8"))
        self.assertEqual(archived["failure_category"], "cancelled")
        self.assertIsNone(station.execution_state()["owner"])


    def test_direct_capture_commits_success_before_releasing_the_owner(self):
        """Exact window: stop requested between "capture returned" and ``end_measurement``."""
        bench = _BlockingBench()
        bench.capture_release.set()  # the fake native call succeeds immediately
        station = self._station(bench=bench)
        in_window = threading.Event()
        release_window = threading.Event()
        original_end = station.end_measurement
        stopped = {}

        def end_with_barrier(token):
            in_window.set()
            release_window.wait(5)
            return original_end(token)

        station.end_measurement = end_with_barrier
        out = {}

        def call_capture():
            try:
                out["result"] = station.capture_measurement(2, 0)
            except BaseException as error:  # noqa: BLE001 - surfaced by the assertions below
                out["error"] = error

        worker = threading.Thread(target=call_capture)
        worker.start()
        self.assertTrue(in_window.wait(2), "已到达 _control_scope 的 end_measurement 边界")
        stopped["accepted"] = station.request_stop()
        release_window.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())

        self.assertIn("result", out, f"已承诺的结果必须返回: {out.get('error')!r}")
        self.assertIs(stopped["accepted"], False,
                      "结果已线性化承诺后，stop 必须返回 False（不再出现 True+返帧）")
        self.assertIsNone(station.execution_state()["owner"])
        self.assertEqual(station.state, "READY")

    def test_nested_capture_keeps_the_outer_run_alive(self):
        """A capture nested in a purpose/run must not commit or flip the outer phase."""
        bench = _BlockingBench()
        bench.capture_release.set()
        station = self._station(bench=bench)
        token = station.begin_measurement("p05 积分时间扫描")
        try:
            self.assertEqual(len(station.capture_measurement(2, 0)), 6)
            state = station.execution_state()
            self.assertEqual(state["owner"]["phase"], "measuring",
                             "嵌套采集不得提前把外层 phase 切到 teardown")
            self.assertEqual(state["owner"]["depth"], 1, "嵌套采集必须成对归还 depth")
            self.assertTrue(station.request_stop(), "嵌套采集后外层 stop 必须仍然有效")
            with self.assertRaises(station_core.PurposeCancelledError):
                station.capture_measurement(2, 0)
            self.assertEqual(station.execution_state()["owner"]["phase"], "measuring",
                             "被消费的 stop 不得改变外层 phase")
        finally:
            self.assertTrue(station.enter_teardown(token))
            self.assertTrue(station.end_measurement(token))
        self.assertIsNone(station.execution_state()["owner"])

    def test_transient_capture_failure_is_still_retried(self):
        """The cancel handling must not swallow the ordinary retry path."""
        bench = _BlockingBench()
        bench.capture_fail_times = 1
        station = self._station(bench=bench, port=_InstrumentPort())
        bench.capture_release.set()
        _pixels, report, _attempt = station.run(
            [], station.config["settings"], station.config["profile"], archive_raw=False)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(len([entry for entry in bench.calls if entry[0] == "capture"]), 2,
                         "普通瞬时失败必须仍然重试一次")
        self.assertIn(("close_camera",), bench.calls)


    def test_late_stop_never_reaches_teardown_or_the_next_run(self):
        bench = _RecordingBench()
        station = self._station(bench=bench)
        token = station.begin_measurement("p01 室温测试")
        self.assertTrue(station.enter_teardown(token))
        self.assertFalse(station.request_stop(), "收尾阶段必须拒绝迟到的停止请求")
        self.assertNotIn(("request_stop",), bench.calls)
        self.assertTrue(station.end_measurement(token))

        second = station.begin_measurement("p02 关断测试")
        self.assertFalse(station.request_stop.__self__ is None)
        self.assertTrue(station.request_stop(), "新一次的运行只接受它自己的停止请求")
        self.assertEqual(bench.calls.count(("request_stop",)), 1)
        self.assertTrue(station.end_measurement(second))
        self.assertFalse(station.request_stop(), "运行结束后不得再向任何设备发停止")
        self.assertEqual(bench.calls.count(("request_stop",)), 1)


class _FakeHub:
    """Minimal BenchHub client: lease authority + power port for shared rails."""

    def __init__(self, *, leased=(), fail_release=(), port=None):
        self.port = port if port is not None else _InstrumentPort()
        self.leased = set(leased)
        self.fail_release = set(fail_release)
        self.releases = []
        self.has_active_leases = lambda: bool(self.leased)

    # power I/O goes through the (fake) instrument, exactly like HubInstrumentPort
    def read_power(self, device_id, device_cfg, channel):
        return self.port.read_power(device_id, device_cfg, channel)

    def set_power_output(self, device_id, device_cfg, channel, enabled, **_ignored):
        return self.port.set_power_output(device_id, device_cfg, channel, enabled)

    def has_lease(self, resource_type, device_id, channel=None):
        return (resource_type, device_id, channel) in self.leased

    def release_role_leases(self, role, device_id, channel=None, *, handoff_to="software"):
        if role in self.fail_release:
            raise RuntimeError(f"hub release failed for {role}")
        self.releases.append((role, device_id, channel, handoff_to))
        self.leased.discard(("power", device_id, channel))
        # The Hub owns the physical shutdown on retirement: its rail really drops.
        if channel in self.port.rails:
            self.port.rails[channel] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 0.0, "current": 0.0}

    def verify_leases_active(self, _keys):
        return None

    def close(self):
        return None


class SharedDualSupplyShutdown(unittest.TestCase):
    """APP-C: the dual-shared final shutdown is one controlled, detector-first path."""

    def _station(self, hub, *, detector_on=True, cooler_on=True, shared=True):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = {
            "output_dir": str(temp / "attempts"),
            "profile": str(temp / "profile.jsonc"),
            "steps": ["timing"],
            "settings": {"clock_mhz": 10, "sample": 3, "phase_ns": 70, "integration_us": 1000,
                         "frame_hz": 50, "empty_us": 19000, "frames": 2, "discard": 0},
            "roles": {
                "detector_power": {"device": "pwr", "channel": 1, "mode": "managed"},
                "cooler_power": {"device": "pwr", "channel": 2, "mode": "managed"},
                "detector": {"device": "det", "mode": "managed"},
            },
            "devices": {
                "pwr": {"driver": "it6332a", "shared": bool(shared),
                        "connection": {"type": "serial", "port": "COM1"}},
                "det": {"driver": "detector-serial",
                        "connection": {"type": "serial", "port": "COM2"}},
            },
        }
        Path(config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                           encoding="utf-8")
        port = hub.port
        port.rails[1] = {"enabled": bool(detector_on), "set_voltage": 12.0, "set_current": 2.0,
                         "voltage": 12.0 if detector_on else 0.0,
                         "current": 0.25 if detector_on else 0.0}
        port.rails[2] = {"enabled": bool(cooler_on), "set_voltage": 12.0, "set_current": 2.0,
                         "voltage": 12.0 if cooler_on else 0.0,
                         "current": 0.5 if cooler_on else 0.0}
        station = station_core.Station(config, lambda _m: None)
        station.sdk = _RecordingBench()
        station._direct_port = port
        station._hub_port = hub if shared else None
        self.addCleanup(setattr, station, "sdk", None)
        self.addCleanup(setattr, station, "_hub_port", None)
        return station, port

    def test_shutdown_retires_the_detector_lease_before_the_cooler(self):
        hub = _FakeHub(leased={("power", "pwr", 1), ("power", "pwr", 2)})
        station, _port = self._station(hub)
        detector = station.power_off_action("detector_power")
        cooler = station.power_off_action("cooler_power")
        self.assertEqual(detector["action"], "lease_retired")
        self.assertEqual(cooler["action"], "lease_retired")
        self.assertEqual([entry[0] for entry in hub.releases], ["detector_power", "cooler_power"],
                         "必须先退役探测器租约，再退役制冷机租约")

    def test_unproven_detector_off_keeps_the_cooler_and_reports(self):
        hub = _FakeHub(leased={("power", "pwr", 1), ("power", "pwr", 2)})
        station, port = self._station(hub, detector_on=True, cooler_on=True)
        with self.assertRaisesRegex(RuntimeError, "detector_power"):
            station.power_off_action("cooler_power")
        self.assertNotIn("cooler_power", [entry[0] for entry in hub.releases],
                         "探测器 OFF 未证实时禁止退役/关断制冷机")
        self.assertTrue(port.rails[2]["enabled"], "制冷机必须保持上电")
        self.assertEqual([entry for entry in port.calls if entry[0] == "set_power_output"], [],
                         "不得产生任何电源写")

    def test_stale_or_failed_detector_readback_keeps_the_cooler(self):
        hub = _FakeHub(leased={("power", "pwr", 2)})
        station, port = self._station(hub, detector_on=True, cooler_on=True)
        original = port.read_power

        def read_power(device_id, device_cfg, channel):
            if int(channel) == 1:
                raise TimeoutError("detector supply read timeout")
            return original(device_id, device_cfg, channel)

        port.read_power = read_power
        with self.assertRaisesRegex(RuntimeError, "detector_power"):
            station.power_off_action("cooler_power")
        self.assertEqual(hub.releases, [], "读回失败时不得退役任何租约")
        self.assertTrue(port.rails[2]["enabled"])

    def test_lease_release_failure_propagates_and_keeps_the_cooler(self):
        hub = _FakeHub(leased={("power", "pwr", 1), ("power", "pwr", 2)},
                       fail_release={"detector_power"})
        station, port = self._station(hub)
        with self.assertRaisesRegex(RuntimeError, "hub release failed"):
            station.power_off_action("detector_power")
        with self.assertRaises(RuntimeError):
            station.power_off_action("cooler_power")
        self.assertNotIn("cooler_power", [entry[0] for entry in hub.releases])
        self.assertTrue(port.rails[2]["enabled"])

    def test_independent_rails_keep_the_local_write_and_verified_off(self):
        hub = _FakeHub()
        station, port = self._station(hub, detector_on=True, cooler_on=True, shared=False)
        port.calls.clear()
        station._direct_port = port
        detector = station.power_off_action("detector_power", threshold=0.01)
        self.assertEqual(detector["action"], "output_off")
        self.assertIn(("set_power_output", 1, False), port.calls)
        cooler = station.power_off_action("cooler_power", threshold=0.1)
        self.assertEqual(cooler["action"], "output_off")
        self.assertEqual([entry[1] for entry in port.calls if entry[0] == "set_power_output"],
                         [1, 2], "独立电源同样先探测器后制冷机")

    def test_detector_on_requires_a_credible_cooler_on(self):
        hub = _FakeHub()
        station, port = self._station(hub, detector_on=False, cooler_on=False, shared=False)
        port.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            station.output("detector_power", True)
        self.assertEqual([entry for entry in port.calls if entry[0] == "set_power_output"], [],
                         "制冷机未确认上电时不得给探测器上电")
        station.output("cooler_power", True)
        port.calls.clear()
        station.output("detector_power", True)
        self.assertIn(("set_power_output", 1, True), port.calls)



class CancelLinearization(unittest.TestCase):
    """A stop accepted before the result is committed must never surface as ``status=ok``."""

    def setUp(self):
        self.hold = _BlockingBench()

    def _station(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = _ownership_config(temp)
        Path(config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                           encoding="utf-8")
        station = station_core.Station(config, lambda _m: None)
        station.sdk = self.hold
        station._direct_port = _InstrumentPort()
        self.addCleanup(setattr, station, "sdk", None)
        self.addCleanup(setattr, station, "_measure_owner", None)
        return station

    def test_successful_capture_with_an_accepted_stop_is_cancelled(self):
        """Regression: native capture returns frames, but the stop accepted inside it must win."""
        station = self._station()
        out = {}

        def run_once():
            try:
                out["result"] = station.run([], station.config["settings"],
                                            station.config["profile"], archive_raw=False)
            except BaseException as error:  # noqa: BLE001 - surfaced below
                out["error"] = error

        worker = threading.Thread(target=run_once)
        worker.start()
        self.assertTrue(self.hold.capture_entered.wait(2))
        self.assertTrue(station.request_stop(), "采集阻塞期间停止应被接受")
        self.hold.capture_release.set()  # the fake native call now *succeeds* (returns frames)
        worker.join(15)
        self.assertFalse(worker.is_alive())

        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError,
                              f"已被接受的 stop 不得记成 ok: {out.get('result')!r}")
        attempts = sorted(Path(station.config["output_dir"]).glob("*/result.json"))
        archived = json.loads(attempts[-1].read_text(encoding="utf-8"))
        self.assertEqual(archived["status"], "cancelled")
        self.assertEqual(archived["failure_category"], "cancelled")
        self.assertNotEqual(archived.get("status"), "ok", "已被接受的 stop 不得归档为 ok")
        self.assertEqual(station.execution_state()["state"], "READY")
        self.assertIsNone(station.execution_state()["owner"])

        # Next run unaffected (cancel is owner-scoped and consumed).
        self.hold.capture_entered.clear()
        self.hold.capture_release.set()
        _pixels, report, _attempt = station.run([], station.config["settings"],
                                                station.config["profile"], archive_raw=False)
        self.assertEqual(report["status"], "ok")

    def test_direct_capture_respects_an_accepted_stop_on_success(self):
        station = self._station()
        bench = self.hold
        bench.capture_release.clear()
        out = {}

        def capture_once():
            try:
                out["result"] = station.capture_measurement(2, 0)
            except BaseException as error:  # noqa: BLE001
                out["error"] = error

        worker = threading.Thread(target=capture_once)
        worker.start()
        self.assertTrue(bench.capture_entered.wait(2))
        self.assertTrue(station.request_stop())
        bench.capture_release.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError,
                              f"直接采集成功返帧也不得忽略已接受的 stop: {out.get('result')!r}")
        self.assertIsNone(station.execution_state()["owner"])

    def test_commit_refuses_a_late_stop_and_cancels_a_pending_one(self):
        station = self._station()
        token = station.begin_measurement("p01 室温测试")
        self.assertTrue(station.commit_measurement(token))
        self.assertFalse(station.request_stop(),
                         "已承诺的结果必须让 stop 返回 False（与 teardown 同一短锁协议）")
        self.assertEqual(station.execution_state()["owner"]["phase"], "teardown")
        self.assertTrue(station.end_measurement(token))

        token = station.begin_measurement("p02 关断测试")
        self.assertTrue(station.request_stop())
        with self.assertRaises(station_core.PurposeCancelledError):
            station.commit_measurement(token)
        self.assertEqual(station.execution_state()["owner"]["phase"], "measuring")
        self.assertTrue(station.end_measurement(token))

    def test_cancelled_error_text_fallback_matches_only_the_sdk_format(self):
        from sdk_binding import is_cancelled_error
        self.assertTrue(is_cancelled_error(RuntimeError(
            "IR_ReadFrames (8) [IR_CANCELLED] Measurement or acquisition cancelled")))
        self.assertFalse(is_cancelled_error(RuntimeError("IR_ReadFrames (7) [IR_TIMEOUT] frame timeout")))
        self.assertFalse(is_cancelled_error(RuntimeError("vendor driver says (8) [oops]")))
        structured = type("StructuredError", (RuntimeError,), {"status": 8})("x")
        self.assertTrue(is_cancelled_error(structured))
        self.assertFalse(is_cancelled_error(type("Other", (RuntimeError,), {"status": 7})("x")))



if __name__ == "__main__":
    unittest.main()
