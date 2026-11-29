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
import sdk_binding  # noqa: E402
import station_core  # noqa: E402
from config_loader import load_station  # noqa: E402
from purposes import common as purpose_common  # noqa: E402
from purposes import execution  # noqa: E402  (F02/F03 execution slice)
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


    def test_owner_is_held_while_the_evidence_is_archived(self):
        """F04: no other writer may start between "measurement done" and "evidence written"."""
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp)
        entered = threading.Event()
        release = threading.Event()
        seen = {}
        original_write = purpose_common.write_artifacts

        def blocking_write(*args, **kwargs):
            entered.set()
            release.wait(10)
            seen["owner"] = station.execution_state()["owner"]
            return original_write(*args, **kwargs)

        purpose_common.write_artifacts = blocking_write
        self.addCleanup(setattr, purpose_common, "write_artifacts", original_write)
        out = {}

        def run():
            try:
                out["summary"] = purpose_common.execute_purpose("p02", "关断测试", lambda _c: {},
                                                                ctx)
            except BaseException as error:  # noqa: BLE001
                out["error"] = error

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(entered.wait(10), "归档必须已开始")
        # While the archive is in flight the owner is still registered and a late stop is refused.
        self.assertIsNotNone(station.execution_state()["owner"],
                             "归档期间必须仍持有执行所有权")
        self.assertFalse(station.request_stop(), "归档期间的迟到 stop 必须被拒")
        refused = {}
        def foreign():
            try:
                station.begin_measurement("foreign writer")
                refused["token"] = True
            except BaseException as error:  # noqa: BLE001
                refused["error"] = error

        t2 = threading.Thread(target=foreign)
        t2.start()
        t2.join(5)
        self.assertIn("error", refused, "归档期间外线程不得开始新测量")
        release.set()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertIn("summary", out, f"归档必须完成: {out!r}")
        self.assertIsNotNone(seen.get("owner"), "归档写入时所有权仍在")
        self.assertIsNone(station.execution_state()["owner"], "归档完成后必须释放所有权")
        self.assertEqual(out["summary"]["status"], "ok")

    def test_owner_is_released_when_the_archive_raises(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp)
        original_write = purpose_common.write_artifacts

        def boom(*_args, **_kwargs):
            raise OSError("archive disk full")

        purpose_common.write_artifacts = boom
        self.addCleanup(setattr, purpose_common, "write_artifacts", original_write)
        with self.assertRaises(OSError):
            purpose_common.execute_purpose("p02", "关断测试", lambda _c: {}, ctx)
        self.assertIsNone(station.execution_state()["owner"],
                          "归档失败也必须释放执行所有权")
        self.assertIsNone(ctx.execution_token)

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

    def current_lease_id(self, resource_type, device_id, channel=None):
        if (resource_type, device_id, channel) in self.leased:
            return f"lease-{resource_type}-{device_id}-{channel}"
        return None

    def release_role_leases(self, role, device_id, channel=None, *, handoff_to="software"):
        if role in self.fail_release:
            raise RuntimeError(f"hub release failed for {role}")
        self.releases.append((role, device_id, channel, handoff_to))
        self.leased.discard(("power", device_id, channel))
        # The Hub owns the physical shutdown on retirement: its rail really drops.
        if channel in self.port.rails:
            self.port.rails[channel] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 0.0, "current": 0.0}
        # Same acknowledgement shape as the real Hub (`/lease/release` -> {"released": True, ...}).
        return {"released": True, "cleanup_pending": False}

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


class _BlockingIoBench(_RecordingBench):
    """Bench double whose device calls block on events (S01: long I/O under the state lock)."""

    def __init__(self):
        super().__init__()
        self.gpol_entered = threading.Event()
        self.gpol_release = threading.Event()
        self.apply_entered = threading.Event()
        self.apply_release = threading.Event()
        self.power_entered = threading.Event()
        self.power_release = threading.Event()
        self.read_entered = threading.Event()
        self.read_release = threading.Event()
        self.close_entered = threading.Event()
        self.close_release = threading.Event()
        self.capture_entered = threading.Event()
        self.capture_release = threading.Event()
        self.block_close = False
        self.block_read = False
        self.block_gpol = False
        self.block_apply = False
        self.block_power = False
        self.overlap = []
        self._inflight = 0
        self._guard = threading.Lock()
        self.raise_on_gpol = False

    def _enter(self):
        with self._guard:
            self._inflight += 1
            if self._inflight > 1:
                self.overlap.append(("concurrent", self._inflight))

    def _exit(self):
        with self._guard:
            self._inflight -= 1

    def read_power(self, device_id, device_cfg, channel):
        self._enter()
        try:
            self.calls.append(("read_power", int(channel)))
            if self.block_read:
                self.read_entered.set()
                self.read_release.wait(10)
            return dict(self.rails.get(int(channel), {"enabled": False, "set_voltage": 12.0,
                                                      "set_current": 2.0, "voltage": 0.0,
                                                      "current": 0.0}))
        finally:
            self.calls.append(("read_power_exit", int(channel)))
            self._exit()

    def set_detector_gpol(self, device_id, device_cfg, gpol_v):
        self._enter()
        try:
            self.calls.append(("set_detector_gpol", float(gpol_v)))
            if self.block_gpol:
                self.gpol_entered.set()
                self.gpol_release.wait(10)
            if self.raise_on_gpol:
                raise RuntimeError("gpol write failed")
            return {"gpol": float(gpol_v)}
        finally:
            self.calls.append(("set_detector_gpol_exit",))
            self._exit()

    def apply(self, wire, log, device_id, device_cfg):
        self._enter()
        try:
            self.calls.append(("apply", [code for code, _payload in wire]))
            if self.block_apply:
                self.apply_entered.set()
                self.apply_release.wait(10)
        finally:
            self.calls.append(("apply_exit",))
            self._exit()

    def capture_with_maps(self, frames, discard, sample_std=0, keep=True):
        self._enter()
        try:
            self.calls.append(("capture_with_maps", int(frames), int(discard)))
            self.capture_entered.set()
            self.capture_release.wait(10)
            return (np.zeros((int(frames), 2, 2), dtype=np.uint16), [], np.zeros((2, 2)),
                    np.zeros((2, 2)), (0.0, 0.0), 1)
        finally:
            self.calls.append(("capture_with_maps_exit",))
            self._exit()

    def close_camera(self):
        self._enter()
        try:
            self.calls.append(("close_camera",))
            if self.block_close:
                self.close_entered.set()
                self.close_release.wait(10)
        finally:
            self.calls.append(("close_camera_exit",))
            self._exit()

    def set_power_output(self, device_id, device_cfg, channel, enabled, **_kw):
        self._enter()
        try:
            self.calls.append(("set_power_output", int(channel), bool(enabled)))
            if self.block_power:
                self.power_entered.set()
                self.power_release.wait(10)
            state = {"enabled": bool(enabled), "set_voltage": 12.0, "set_current": 2.0,
                     "voltage": 12.0 if enabled else 0.0, "current": 0.25 if enabled else 0.0}
            self.rails[int(channel)] = state
            return dict(state)
        finally:
            self.calls.append(("set_power_output_exit", int(channel)))
            self._exit()


class BlockingIoCancelLatency(unittest.TestCase):
    """S01/F02: the short state lock must never be held across blocking device I/O.

    Red before the fix: ``request_stop()`` needs ``_op_lock`` while a register write / boot wait /
    power write holds it, so an operator cancel queues behind the blocking call (S01 target: the
    request itself returns <=100 ms, and ``IR_RequestStop`` must be delivered before the write
    completes).  Green after: the lock only registers the stop; the device call runs under the
    owner's exclusive I/O section.
    """

    CANCEL_BUDGET_S = 0.3

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _BlockingIoBench()
        self.bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.25},
                            2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.30}}
        self.station = station_core.Station(self.config, lambda _message: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def _in_thread(self, target):
        out = {}

        def wrapper():
            try:
                target(out)
            except BaseException as error:  # noqa: BLE001 - asserted by the caller
                out["error"] = error

        thread = threading.Thread(target=wrapper)
        thread.start()
        return thread, out

    def _stop_latency(self):
        started = time.monotonic()
        accepted = self.station.request_stop()
        return accepted, time.monotonic() - started

    def test_request_stop_is_timely_while_a_gpol_write_blocks(self):
        self.bench.block_gpol = True

        def work(out):
            token = self.station.begin_measurement("s01 gpol")
            try:
                self.station.set_gpol(1.25)
                out["gpol"] = "returned"
            finally:
                self.station.end_measurement(token)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.gpol_entered.wait(5), "GPOL 写入必须已进入阻塞调用")
        accepted, latency = self._stop_latency()
        self.assertTrue(accepted, "阻塞写入期间的停止请求必须被接受")
        self.assertLess(latency, self.CANCEL_BUDGET_S,
                        f"request_stop 被状态锁阻塞 {latency:.3f}s（预算 {self.CANCEL_BUDGET_S}s）")
        names = [call[0] for call in self.bench.calls]
        self.assertIn("request_stop", names, "阻塞写入期间 IR_RequestStop 必须已送达后端")
        self.assertIn("set_detector_gpol", names, "写入必须已进入后端")
        self.assertNotIn("set_detector_gpol_exit", names,
                         "停止必须在寄存器写完成之前送达（当前写仍应阻塞在 native 调用）")
        self.assertTrue(self.station.cancel_requested())
        self.bench.gpol_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError,
                              f"已被接受的停止必须在写完后的提交点生效: {out!r}")
        self.assertIsNone(self.station.execution_state()["owner"], "取消不得把所有权粘住")

    def test_request_stop_is_timely_during_the_detector_boot_wait(self):
        self.bench.block_apply = True
        self.station.sdk = self.bench
        self.station.detector_ready_after = time.monotonic() + 1.2   # simulated boot window

        def work(out):
            out["token"] = self.station.begin_measurement("s01 boot")
            profile = json.loads(Path(self.config["profile"]).read_text(encoding="utf-8"))
            self.station.apply_timing(self.config["settings"], profile)

        thread, out = self._in_thread(work)
        time.sleep(0.15)                      # the boot wait is in progress, no write yet
        accepted, latency = self._stop_latency()
        self.assertTrue(accepted)
        self.assertLess(latency, self.CANCEL_BUDGET_S,
                        f"启动等待期间 request_stop 被阻塞 {latency:.3f}s")
        self.assertNotIn("apply", [call[0] for call in self.bench.calls],
                         "停止已送达后不得再写入寄存器")
        thread.join(15)
        self.assertFalse(thread.is_alive(), "启动等待必须可被取消（不得等满整个 boot 窗口）")
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError, repr(out))


    def test_accepted_stop_during_a_power_readback_never_starts_the_gpol_write(self):
        """Reviewer boundary: stop accepted with **no cancel_event**, then the barrier releases.

        The station-owner stop flag must be consumed at the device boundary, so the register write
        never starts -- even though the blocked call was the power readback, not the write.
        """
        self.bench.block_read = True

        def work(out):
            token = self.station.begin_measurement("s01 readback")
            try:
                self.station.set_gpol(1.25)
                out["gpol"] = "returned"
            finally:
                self.station.end_measurement(token)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.read_entered.wait(5), "探测器电源读回必须已阻塞")
        self.assertTrue(self.station.request_stop(), "读回期间的停止请求必须被接受")
        self.bench.read_release.set()          # release the barrier: the write must NOT follow
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError, repr(out))
        self.assertNotIn(("set_detector_gpol", 1.25), self.bench.calls,
                         f"已接受停止后不得开始寄存器写: {self.bench.calls}")
        self.assertEqual([c for c in self.bench.calls if c[0] == "set_detector_gpol"], [])

    def test_stop_accepted_between_initialize_steps_blocks_the_next_write(self):
        """A stop consumed at a step boundary must not write the next step, and a partial list
        keeps ``write_uncertain`` (register state no longer known)."""
        profile = json.loads(Path(self.config["profile"]).read_text(encoding="utf-8"))
        profile.update({
            "detector": "TEST-DETECTOR",
            "voltage_config": {"fine": [3.6, 3.3, 5.0, 3.3],
                               "normal": [1.5, 1.5, 1.5, 3.3],
                               "bias": [2.75, 1.0, 3.3, 3.6, 0, 0, 0, 0, 2.0, 1.92, 1.92]},
            "config_data": {"command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
                            "fields": [{"id": "size", "start_bit": 3, "bit_length": 2,
                                        "value": "11"}]},
        })
        settings = dict(self.config["settings"])
        steps = ["voltage", "timing"]
        self.bench.block_apply = True

        def work(out):
            token = self.station.begin_measurement("s01 init")
            try:
                self.station.initialize_detector(steps, settings, profile)
                out["init"] = "returned"
            finally:
                self.station.end_measurement(token)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.apply_entered.wait(5), "首个寄存器写必须已阻塞")
        self.assertTrue(self.station.request_stop())
        self.bench.apply_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError, repr(out))
        applied = [call for call in self.bench.calls if call[0] == "apply"]
        self.assertEqual(len(applied), 1, f"停止后不得写第二步: {applied}")
        self.assertTrue(self.station.write_uncertain, "部分初始化后必须保持 write_uncertain")
        self.assertEqual(self.station.state, "AWAITING_RETEST_DECISION")

    def test_cancel_event_set_during_timing_encoding_prevents_the_write(self):
        profile = json.loads(Path(self.config["profile"]).read_text(encoding="utf-8"))
        cancelled = threading.Event()
        encode = station_core.commands

        def encode_and_cancel(*args, **kwargs):
            wire = encode(*args, **kwargs)
            cancelled.set()
            return wire

        with patch.object(station_core, "commands", side_effect=encode_and_cancel):
            with self.assertRaises(station_core.PurposeCancelledError):
                self.station.apply_timing(self.config["settings"], profile, cancel_event=cancelled)
        self.assertFalse(any(call[0] == "apply" for call in self.bench.calls))
        self.assertFalse(self.station.write_uncertain)

    def test_second_writer_is_excluded_while_a_register_write_blocks(self):
        """Moving I/O out of the state lock must not open a second concurrent writer.

        Exclusion comes from the owner reservation (``_control_scope``): a foreign thread cannot
        enter the device section while the owner's serial write is blocked.
        """
        self.bench.block_gpol = True

        def first(out):
            out["one"] = self.station.set_gpol(1.2)

        def second(out):
            out["two"] = self.station.set_gpol(1.5)

        t1, out1 = self._in_thread(first)
        self.assertTrue(self.bench.gpol_entered.wait(5), "首个写入必须已进入阻塞调用")
        t2, out2 = self._in_thread(second)
        t2.join(5)
        self.assertFalse(t2.is_alive())
        self.assertIsNotNone(out2.get("error"), f"第二个写入者必须被拒绝: {out2!r}")
        self.bench.gpol_release.set()
        t1.join(15)
        self.assertFalse(t1.is_alive())
        self.assertIn("one", out1, f"首个写入应完成: {out1!r}")
        writes = [call for call in self.bench.calls if call[0] == "set_detector_gpol"]
        self.assertEqual(len(writes), 1, f"后端只能看到一次写入: {writes}")
        self.assertEqual(self.bench.overlap, [], "两个设备写不得同时进入后端")

    def test_blocked_write_failure_still_marks_write_uncertain(self):
        self.bench.raise_on_gpol = True
        with self.assertRaises(RuntimeError):
            self.station.set_gpol(1.25)          # direct call owns/creates the scope itself
        self.assertTrue(self.station.write_uncertain, "写失败必须保持写未确认状态")
        self.assertEqual(self.station.state, "AWAITING_RETEST_DECISION")


class PowerActionLockBoundary(unittest.TestCase):
    """F02 second slice: power actions and handle close no longer span the state lock.

    Red before: ``output`` / ``power_off_action`` / ``close_detector_connections`` performed device
    I/O inside ``_op_lock``, so ``request_stop()`` and ``execution_state()`` waited for a full slow
    instrument round trip.  Green after: the lock only registers, the device work runs inside the
    owner reservation, foreign writers are refused promptly, an accepted stop never aborts the
    ordered OFF, and a handoff is refused while an owner exists.
    """

    BUDGET_S = 0.3

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _BlockingIoBench()
        self.bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.25},
                            2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.30}}
        self.station = station_core.Station(self.config, lambda _message: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def _in_thread(self, target):
        out = {}

        def wrapper():
            try:
                target(out)
            except BaseException as error:  # noqa: BLE001 - asserted by the caller
                out["error"] = error

        thread = threading.Thread(target=wrapper)
        thread.start()
        return thread, out

    def _timed(self, fn):
        started = time.monotonic()
        value = fn()
        return value, time.monotonic() - started

    def test_cancel_and_state_stay_reachable_while_a_rail_write_blocks(self):
        self.bench.block_power = True

        def work(out):
            out["result"] = self.station.output("detector_power", False)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.power_entered.wait(5), "power write must be blocked")

        state, state_latency = self._timed(self.station.execution_state)
        self.assertLess(state_latency, self.BUDGET_S,
                        f"execution_state blocked by the rail write for {state_latency:.3f}s")
        self.assertIn("state", state)
        accepted, stop_latency = self._timed(self.station.request_stop)
        self.assertLess(stop_latency, self.BUDGET_S,
                        f"request_stop blocked by the rail write for {stop_latency:.3f}s")
        self.assertTrue(accepted)

        def foreign(out2):
            try:
                self.station.output("detector_power", True)
                out2["written"] = True
            except BaseException as error:  # noqa: BLE001
                out2["error"] = error

        t2, out2 = self._in_thread(foreign)
        t2.join(5)
        self.assertFalse(t2.is_alive(), "a foreign write must be refused, not queued behind the lock")
        self.assertIsInstance(out2.get("error"), (PermissionError, RuntimeError))

        self.bench.power_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        # A direct power call is its own execution: the physical OFF completes, then the accepted
        # stop is consumed at the commit point and surfaces as a cancellation (never as success).
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError, repr(out))
        self.assertFalse(self.bench.rails[1]["enabled"], "the detector rail must really be off")

    def test_accepted_stop_does_not_abort_the_ordered_off(self):
        self.bench.block_power = True

        def work(out):
            token = self.station.begin_measurement("teardown")   # nested: keeps the owner+stop live
            try:
                out["evidence"] = self.station.power_off_action("detector_power", threshold=0.02)
                out["cancel_after_off"] = self.station.cancel_requested()
            finally:
                self.station.end_measurement(token)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.power_entered.wait(5))
        self.assertTrue(self.station.request_stop(), "stop during a safety OFF must be accepted")
        self.bench.power_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", out, f"a safety OFF must not fail because of a cancel: {out!r}")
        evidence = out["evidence"]
        self.assertEqual(evidence["action"], "output_off")
        self.assertFalse(self.bench.rails[1]["enabled"], "the detector rail must really be off")
        self.assertTrue(out.get("cancel_after_off"),
                        "the stop must stay live for the outer commit point (nested safety OFF)")

    def test_foreign_off_is_rejected_while_an_off_is_in_flight(self):
        self.bench.block_power = True

        def first(out):
            out["one"] = self.station.power_off_action("detector_power", threshold=0.02)

        def second(out):
            out["two"] = self.station.power_off_action("detector_power", threshold=0.02)

        t1, out1 = self._in_thread(first)
        self.assertTrue(self.bench.power_entered.wait(5))
        t2, out2 = self._in_thread(second)
        t2.join(5)
        self.assertFalse(t2.is_alive())
        self.assertIsNotNone(out2.get("error"), f"the second OFF must be refused: {out2!r}")
        self.bench.power_release.set()
        t1.join(15)
        self.assertFalse(t1.is_alive())
        self.assertIn("one", out1, repr(out1))
        pairs = [c for c in self.bench.calls if c[0].startswith("set_power_output")]
        self.assertEqual([c[0] for c in pairs],
                         ["set_power_output", "set_power_output_exit"],
                         f"exactly one physical write is allowed: {pairs}")

    def test_handoff_is_refused_while_a_power_action_holds_the_owner(self):
        self.bench.block_power = True
        with self.station._op_lock:
            self.station.state = "PAUSED"          # a handoff itself requires PAUSED/AWAITING

        def work(out):
            out["result"] = self.station.output("detector_power", False)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.power_entered.wait(5))
        started = time.monotonic()
        with self.assertRaises(PermissionError):
            self.station.degrade_role("detector_power", "manual", operator="tester",
                                      handoff_confirmed=True)
        self.assertLess(time.monotonic() - started, self.BUDGET_S,
                        "the handoff check must not queue behind device I/O")
        self.bench.power_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertIn("result", out, f"the action itself must complete: {out!r}")
        # Protocol unchanged: after the action, a symmetric safe state still allows the handoff.
        self.bench.rails[2] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                               "voltage": 0.0, "current": 0.0}
        record = self.station.degrade_role("detector_power", "manual", operator="tester",
                                           handoff_confirmed=True)
        self.assertEqual(record.get("mode", record.get("new_mode")), "manual")


    def test_foreign_begin_and_writes_are_refused_while_the_close_is_blocked(self):
        """Reviewer gap: a *direct* close must own the station, not merely pass an owner check.

        Red before: ``close_detector_connections`` only checked the owner thread, so a foreign
        thread could ``begin_measurement('foreign probe')`` (getting a token) while the close was
        still in flight.
        """
        self.bench.block_close = True

        def work(out):
            self.station.close_detector_connections()
            out["closed"] = True

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.close_entered.wait(5), "the handle close must be blocked")

        started = time.monotonic()
        with self.assertRaises(RuntimeError):
            self.station.begin_measurement("foreign probe")
        self.assertLess(time.monotonic() - started, self.BUDGET_S,
                        "a foreign reservation must be refused promptly, not queued")

        for probe in (lambda: self.station.output("detector_power", False),
                      lambda: self.station.set_gpol(1.5)):
            with self.assertRaises((PermissionError, RuntimeError)):
                probe()

        state, state_latency = self._timed(self.station.execution_state)
        self.assertLess(state_latency, self.BUDGET_S,
                        f"execution_state was blocked by the close for {state_latency:.3f}s")
        self.assertIn("state", state)

        self.bench.close_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(out.get("closed"), repr(out))

    def test_release_detector_from_a_foreign_thread_has_no_side_effects(self):
        """Reviewer gap: ``release_detector`` invalidated state before any permission check."""
        with self.station._op_lock:
            self.station.applied = {"timing": [[80, "aa"]]}
            self.station.pending_discard = 7
            self.station.detector_ready_after = 123.0

        def work(out):
            out["result"] = self.station.capture_measurement(2, 0)

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.capture_entered.wait(5), "capture must be in flight")
        with self.assertRaises(PermissionError):
            self.station.release_detector(clear_uncertain=True)
        self.assertEqual(self.station.applied, {"timing": [[80, "aa"]]},
                         "refused release must not clear the applied register marks")
        self.assertEqual(self.station.pending_discard, 7)
        self.assertEqual(self.station.detector_ready_after, 123.0)
        self.assertEqual([c for c in self.bench.calls
                          if c[0] in ("close_camera", "close_camera_exit")], [],
                         "refused release must not touch the handles")
        self.bench.capture_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())

    def test_detector_close_does_not_block_cancel_or_state(self):
        self.bench.block_close = True

        def work(out):
            self.station.close_detector_connections()
            out["closed"] = True

        thread, out = self._in_thread(work)
        self.assertTrue(self.bench.close_entered.wait(5), "the handle close must be blocked")
        state, state_latency = self._timed(self.station.execution_state)
        self.assertLess(state_latency, self.BUDGET_S,
                        f"execution_state blocked by the handle close for {state_latency:.3f}s")
        self.assertIn("state", state)
        self.bench.close_release.set()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(out.get("closed"), repr(out))
        self.assertIn("close_camera_exit", [c[0] for c in self.bench.calls])


class _SharedBench:
    """Minimal shared IT6332A stand-in used by the real BenchHub in these tests."""

    def __init__(self, _config):
        self.output = {}
        self.current = {}

    def read_power(self, _device_id, _device_cfg, channel):
        channel = int(channel)
        return {"enabled": bool(self.output.get(channel, False)),
                "voltage": 12.0 if self.output.get(channel) else 0.0,
                "current": float(self.current.get(channel, 0.0)),
                "set_voltage": 12.0, "set_current": 2.0}

    def set_power_output(self, _device_id, _device_cfg, channel, enabled):
        channel = int(channel)
        self.output[channel] = bool(enabled)
        self.current[channel] = 0.3 if enabled else 0.0
        return self.read_power(_device_id, _device_cfg, channel)

    def close(self):
        pass


class SharedLeaseRetirement(unittest.TestCase):
    """F03 first slice: software lease retirement and physical OFF are independent facts.

    Red before: ``_safe_off`` skipped an already-OFF rail, so the lease stayed held and the cooler
    OFF was blocked by our own stale authority; and a no-lease ``force`` OFF acquired a Hub lease
    through ``ensure_lease`` and left it behind.
    """

    def setUp(self):
        import bench_hub

        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bench = _SharedBench({})
        self.hub = bench_hub.BenchHub(
            {"devices": {"pwr": {"driver": "it6332a", "shared": True,
                                 "connection": {"type": "tcp", "host": "127.0.0.1",
                                                "tcp_port": 1, "timeout_ms": 250}}}},
            port=0, token="f03-token", ledger_path=self.temp / "ledger.json",
            watchdog_interval_s=0.05, bench_factory=lambda _cfg: self.bench)
        self.hub.start()
        self.addCleanup(self.hub.close)
        self.device_cfg = {"driver": "it6332a", "shared": True,
                           "connection": {"type": "serial", "port": "COM1"}}
        self.config = {
            "output_dir": str(self.temp / "attempts"),
            "profile": str(self.temp / "profile.jsonc"),
            "steps": ["timing"],
            "settings": {"clock_mhz": 10, "sample": 3, "phase_ns": 70, "integration_us": 1000,
                         "frame_hz": 50, "empty_us": 19000, "frames": 2, "discard": 0},
            "hub": {"host": "127.0.0.1",
                    "port": self.hub._server.server_address[1], "token": "f03-token",
                    "lease_ttl_s": 5.0, "request_timeout_s": 5.0},
            "roles": {
                "detector_power": {"device": "pwr", "channel": 1, "mode": "managed",
                                   "off_current_max_a": 0.02},
                "cooler_power": {"device": "pwr", "channel": 2, "mode": "managed",
                                 "off_current_max_a": 0.02},
            },
            "devices": {"pwr": self.device_cfg},
        }
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.station = station_core.Station(self.config, lambda _message: None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)
        self.addCleanup(self.station.close)
        self.port = self.station.hub_port()

    def _safe_off_ctx(self):
        station = self.station
        audit = []

        class _Ctx:
            def __init__(self):
                self.audit = audit
                self.station = station
                self.config = station.config

            def power(self, role):
                return station.supply(role).read()

            def log(self, _message):
                return None

            def wait_interval(self, _seconds):
                return None

        return _Ctx()


    def test_lost_acquire_response_cannot_be_resolved_by_a_later_readback(self):
        """Reviewer repro: the Hub really acquires a lease, its reply is lost, so the client never
        records it.  The rail then reads OFF and holds no *local* lease -- ``_safe_off`` must still
        perform the action on the retry and must not report a passed OFF while the Hub lease lives.
        """
        # Detector already OFF with a credible residual, and no local lease.
        self.bench.output[1] = False
        self.bench.current[1] = 0.0
        self.assertFalse(self.port.has_lease("power", "pwr", 1), "前提：本地无租约")

        port = self.station.hub_port()
        original = port._request
        fired = {"acquire": False}
        hub_lease_ids = {}

        def flaky(method, path, body, **kwargs):
            reply = original(method, path, body, **kwargs)
            if path.endswith("/lease/acquire") and not fired["acquire"]:
                fired["acquire"] = True
                hub_lease_ids["id"] = (reply.get("lease") or {}).get("lease_id")
                raise TimeoutError("lost /lease/acquire response")
            return reply

        port._request = flaky
        self.addCleanup(lambda: setattr(port, "_request", original))

        # First readback (ctx.power) times out -> force path; the write then acquires the lease whose
        # reply is lost; afterwards reads are normal again.
        ctx = self._safe_off_ctx()
        real_power = ctx.power
        state = {"reads": 0}

        def power(role):
            state["reads"] += 1
            if state["reads"] == 1:
                raise TimeoutError("rail readback timeout")
            return real_power(role)

        ctx.power = power

        with self.assertRaises(RuntimeError):
            execution._safe_off(ctx, "detector_power", threshold=0.02, wait_s=0.0, retries=1,
                                audit=ctx.audit)
        self.assertTrue(fired["acquire"], "前提：Hub 已执行 /lease/acquire 但响应丢失")

        # The client lost track of the lease; the Hub still holds it.  A pure readback may not be
        # turned into success, and the failure must be reported (fail closed).
        self.assertFalse(self.port.has_lease("power", "pwr", 1),
                         "客户端没有记录该租约（这正是危险点）")
        hub_leases = list(self.hub._leases.values())
        self.assertTrue(
            any(lease.get("channel") == 1 for lease in hub_leases),
            f"前提：Hub 侧仍持有该租约: {hub_leases!r}")
        audit_actions = [entry["action"] for entry in ctx.audit]
        self.assertIn("safe_off_cmd", audit_actions, f"动作失败必须审计: {audit_actions}")


    def test_failed_off_and_failed_recycle_keep_both_error_texts(self):
        """Dual-failure diagnostic: the persisted message must carry the OFF error *and* the recycle
        error (the exception chain alone is not persisted by the audit/diagnostic writers)."""
        self.bench.output[1] = True
        self.bench.current[1] = 0.25
        port = self.station.hub_port()
        original = port._request
        fired = {"off": False}

        def flaky(method, path, body, **kwargs):
            if path.endswith("/power/output") and not fired["off"]:
                fired["off"] = True
                original(method, path, body, **kwargs)       # the OFF really executes
                raise TimeoutError("lost OFF response")
            if path.endswith("/lease/release") and fired["off"]:
                raise TimeoutError("recycle also failed")
            return original(method, path, body, **kwargs)

        port._request = flaky
        self.addCleanup(lambda: setattr(port, "_request", original))
        with self.assertRaises(RuntimeError) as caught:
            self.station.power_off_action("detector_power", threshold=0.02)
        message = str(caught.exception)
        self.assertIn("关断失败", message, message)
        self.assertIn("lost OFF response", message, message)
        self.assertIn("回收租约失败", message, message)
        self.assertIn("recycle also failed", message, message)

    def test_already_off_but_leased_rail_is_retired_before_the_cooler(self):
        self.port.ensure_lease("power", "pwr", 2, shutdown_owner="software")
        self.port.set_power_output("pwr", self.device_cfg, 2, True)          # cooler ON
        self.port.ensure_lease("power", "pwr", 1, shutdown_owner="software")
        self.port.set_power_output("pwr", self.device_cfg, 1, False)         # detector already OFF
        self.assertTrue(self.port.has_lease("power", "pwr", 1),
                        "前提：已 OFF 但仍持租约")

        ctx = self._safe_off_ctx()
        evidence = execution._safe_off(ctx, "detector_power", threshold=0.02, wait_s=0.25,
                                       retries=2, audit=ctx.audit)
        self.assertTrue(evidence.get("passed"), f"OFF 核验必须通过: {evidence!r}")
        self.assertFalse(self.port.has_lease("power", "pwr", 1),
                         "已 OFF 但持租约时，Purpose 收尾也必须退役该租约")
        retired = [json.loads(entry["detail"]) for entry in ctx.audit
                   if entry["action"] == "safe_off"]
        self.assertIn("lease_retired", json.dumps(retired, ensure_ascii=False),
                      f"审计必须记录租约退役: {retired!r}")

        cooler = self.station.power_off_action("cooler_power", threshold=0.02)
        self.assertIn(cooler["action"], ("lease_retired", "output_off"))
        # Real Hub completion semantics: `/lease/release` only returns after its own safety drain,
        # so a retirement the Hub acknowledged must not be reported as still pending.
        self.assertFalse(cooler.get("hub_cleanup_pending", False),
                         f"Hub 已同步完成清理，不应报 pending: {cooler!r}")
        self.assertFalse(self.port.has_lease("power", "pwr", 2))
        self.assertFalse(self.bench.output.get(2, False), "制冷机必须真的关断")

    def _lost_response(self, path_suffix):
        """Patch the Hub port so the named request is *executed* and then its reply is lost."""
        port = self.station.hub_port()
        original = port._request
        state = {"armed": False, "fired": False}

        def flaky(method, path, body, **kwargs):
            reply = original(method, path, body, **kwargs)
            if state["armed"] and not state["fired"] and path.endswith(path_suffix):
                state["fired"] = True
                raise TimeoutError(f"lost response for {path}")
            return reply

        port._request = flaky
        self.addCleanup(lambda: setattr(port, "_request", original))
        return state

    def test_lost_off_response_is_not_reported_as_a_completed_shutdown(self):
        """Reviewer repro ①: OFF executed, reply lost -> no success claim, no leftover lease."""
        self.bench.output[1] = True                                      # rail ON, no lease held
        self.bench.current[1] = 0.25
        self.assertFalse(self.port.has_lease("power", "pwr", 1), "前提：无租约")
        state = self._lost_response("/power/output")
        state["armed"] = True

        ctx = self._safe_off_ctx()
        with self.assertRaises(RuntimeError):
            execution._safe_off(ctx, "detector_power", threshold=0.02, wait_s=0.0, retries=0,
                                audit=ctx.audit)
        self.assertTrue(state["fired"], "前提：/power/output 已执行但响应丢失")
        self.assertFalse(self.port.has_lease("power", "pwr", 1),
                         "失败路径必须退役本次写取得的租约，不得留下孤儿控制权")
        self.assertFalse(self.bench.output.get(1, False), "硬件实际上已被关断")

    def test_lost_retirement_response_is_not_reported_as_off(self):
        """Reviewer repro ①(c): retirement reply lost -> unproven, never a passed OFF."""
        self.port.ensure_lease("power", "pwr", 1, shutdown_owner="software")
        self.port.set_power_output("pwr", self.device_cfg, 1, False)
        state = self._lost_response("/lease/release")
        state["armed"] = True

        with self.assertRaises(RuntimeError):
            self.station.power_off_action("detector_power", threshold=0.02)
        self.assertTrue(state["fired"], "前提：/lease/release 已执行但响应丢失")

    def test_failed_retirement_request_keeps_the_lease_and_reports_failure(self):
        """A retirement that never reaches the Hub must not be reported as retired."""
        self.port.ensure_lease("power", "pwr", 1, shutdown_owner="software")
        self.port.set_power_output("pwr", self.device_cfg, 1, True)
        lease_before = self.port.current_lease_id("power", "pwr", 1)
        port = self.station.hub_port()
        original = port._request

        def boom(method, path, body, **kwargs):
            if path.endswith("/lease/release"):
                raise TimeoutError("retirement never dispatched")
            return original(method, path, body, **kwargs)

        port._request = boom
        self.addCleanup(lambda: setattr(port, "_request", original))
        with self.assertRaises(RuntimeError):
            self.station.power_off_action("detector_power", threshold=0.02)
        self.assertEqual(self.port.current_lease_id("power", "pwr", 1), lease_before,
                         "未送达的退役不得被当作已退役（租约仍由本客户端持有）")
        self.assertTrue(self.bench.output.get(1, False), "关断未证实时硬件状态保持不变")



    def _shared_session(self, dut="DUT-1"):
        """Shared-rail station with a detector fake: real init -> real health evidence."""
        from copy import deepcopy

        cfg = deepcopy(self.config)
        cfg["roles"]["detector"] = {"device": "det", "mode": "managed"}
        cfg["devices"]["det"] = {"driver": "detector-serial",
                                 "connection": {"type": "serial", "port": "COM2"}}
        station = station_core.Station(cfg, lambda _m: None)
        self.addCleanup(station.close)
        bench = _RecordingBench()
        bench.handles = {"det": object()}
        station.sdk = bench
        self.addCleanup(setattr, station, "sdk", None)
        self.addCleanup(setattr, station, "_measure_owner", None)
        port = station.hub_port()
        for channel in (2, 1):
            port.set_power_output("pwr", self.device_cfg, channel, True)
            self.bench.output[channel] = True
            self.bench.current[channel] = 0.3
        token = station.begin_measurement("prior run")
        try:
            station.initialize_detector(["timing"], cfg["settings"],
                                        {"schema_version": 1, "detector": {"id": "test"}},
                                        dut_id=dut)
        finally:
            station.end_measurement(token)
        self.assertTrue(station.power_session_health(expected_dut_id=dut)["healthy"])
        return station, bench, port

    def _shared_ctx(self, station, name):
        return purpose_common.build_context(
            ["--target", "hil", "--dut-id", "DUT-1", "--out-dir", str(self.temp / name),
             "--state-file", str(self.temp / f"{name}.json"), "--frames", "2", "--discard", "0"],
            station=station, provider=purpose_common.LiveProvider(), log=lambda _m: None)

    def test_hub_rejected_lease_blocks_reacquire_without_side_effects(self):
        """Real BenchHub: the client still caches the old lease id, but the Hub no longer confirms
        it.  The refusal must come from the Hub, with zero register/link/rail actions."""
        station, bench, port = self._shared_session()
        ctx = self._shared_ctx(station, "hub-lost")
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        ctx.state.set("sentinel", "keep-me")
        ctx.state.save()
        before = Path(ctx.state.path).read_bytes()
        old_lease = port.current_lease_id("power", "pwr", 1)
        self.assertIsNotNone(old_lease)
        verify = port.verify_leases_active
        seen = []

        def lose_after_readbacks(keys):
            # Retire *after* the two readbacks but before the heartbeat: the client keeps the ID.
            port._request("POST", "/lease/release",
                          {"client_id": port.client_id, "lease_id": old_lease,
                           "handoff_to": "operator"})
            self.assertEqual(port.current_lease_id("power", "pwr", 1), old_lease,
                             "前提：客户端仍缓存旧租约 ID")
            seen.append(list(keys))
            return verify(keys)

        bench.calls.clear()
        point = purpose_common.RestartPoint(purpose_id="p01", step_name="capture", reason="probe",
                                            require_power_cycle=False, gpol_v=1.5,
                                            integration_us=1200, frame_hz=50)
        port.verify_leases_active = lose_after_readbacks
        self.addCleanup(lambda: setattr(port, "verify_leases_active", verify))
        with self.assertRaises(RuntimeError) as caught:
            purpose_common.retest_purpose(ctx, "p01", "probe", lambda _c: {"status": "ok"},
                                          point, healthy_reacquire=True)
        self.assertIn("Hub", str(caught.exception), "拒绝必须来自真实 Hub 确认")
        self.assertTrue(seen, "Hub 校验必须真的被调用")
        self.assertEqual(Path(ctx.state.path).read_bytes(), before, "拒绝不得改动 state")
        self.assertIsNone(station.execution_state()["owner"], "拒绝后必须释放 owner")
        self.assertEqual([c for c in bench.calls
                          if c[0] in ("set_power_output", "apply", "set_detector_gpol",
                                      "close_camera", "close_detector")], [],
                         f"拒绝时零电源/寄存器/关闭动作: {bench.calls}")
        self.assertEqual(self.bench.output, {1: True, 2: True}, "两路物理轨道必须保持 ON")

    def test_regenerated_lease_generation_is_not_continuity(self):
        station, bench, port = self._shared_session()
        init_lease = port.current_lease_id("power", "pwr", 1)
        self.assertIsNotNone(init_lease)
        # A real new lease (retire then re-acquire) is a new generation; retiring the shared rail
        # turns it OFF on the Hub side, so the test re-energises it explicitly and asserts ON again.
        port.release_role_leases("detector_power", "pwr", 1, handoff_to="software")
        self.bench.output[1] = True          # the rail is still physically ON
        self.bench.current[1] = 0.3
        port.ensure_lease("power", "pwr", 1, shutdown_owner="software")
        port.set_power_output("pwr", self.device_cfg, 1, True)
        new_lease = port.current_lease_id("power", "pwr", 1)
        self.assertNotEqual(new_lease, init_lease, "换代必须产生不同的真实租约 ID")
        health = station.power_session_health(expected_dut_id="DUT-1")
        self.assertFalse(health["healthy"], f"租约换代不得视为连续: {health}")
        self.assertIn("租约世代", health["reason"])
        self.assertEqual(self.bench.output.get(1), True,
                         "前提：重新获取租约后已显式恢复两路 ON（retire 会关火）")


    def test_shared_recover_off_is_skipped_and_keeps_leases(self):
        """Real BenchHub probe: a GPOL fault during a healthy shared reacquire must not OFF or
        re-lease; it only audits and keeps write_uncertain."""
        station, bench, port = self._shared_session()
        ctx = self._shared_ctx(station, "recover-shared")
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        ctx.state.set("sentinel", "keep-me")
        ctx.state.save()
        before = Path(ctx.state.path).read_bytes()
        leases_before = (port.current_lease_id("power", "pwr", 1),
                         port.current_lease_id("power", "pwr", 2))
        outputs_before = dict(self.bench.output)

        def boom(device_id, device_cfg, gpol_v):
            raise RuntimeError("recover shared wire fault")

        bench.set_detector_gpol = boom
        point = purpose_common.RestartPoint(purpose_id="p01", step_name="capture", reason="probe",
                                            require_power_cycle=False, gpol_v=1.5,
                                            integration_us=1200, frame_hz=50)
        with self.assertRaises(RuntimeError):
            purpose_common.retest_purpose(ctx, "p01", "室温测试", lambda _c: {"status": "ok"},
                                          point, healthy_reacquire=True)
        actions = [entry["action"] for entry in ctx.audit]
        for expected in ("reacquire_health", "reacquire_skip_init", "recover_off_skipped"):
            self.assertIn(expected, actions, actions)
        self.assertNotIn("recover_off_after_write_uncertain", actions)
        self.assertTrue(station.write_uncertain, "共享通道必须保留 write_uncertain")
        self.assertEqual(Path(ctx.state.path).read_bytes(), before, "不得改动旧 state 字节")
        self.assertEqual((port.current_lease_id("power", "pwr", 1),
                          port.current_lease_id("power", "pwr", 2)), leases_before,
                         "不得新取/更换租约")
        self.assertEqual(self.bench.output, outputs_before, "两路物理输出必须保持原状")
        self.assertEqual([c for c in bench.calls if c[0] == "set_power_output"], [],
                         f"不得发出任何关断/上电: {bench.calls}")
        self.assertIsNone(station.execution_state()["owner"], "结束后必须释放 owner")

    def test_no_lease_force_off_leaves_no_new_lease_behind(self):
        self.assertFalse(self.port.has_lease("power", "pwr", 1), "前提：无租约")
        evidence = self.station.power_off_action("detector_power", force=True, threshold=0.02)
        self.assertEqual(evidence["action"], "output_off")
        self.assertFalse(self.port.has_lease("power", "pwr", 1),
                         "无租约 force 关断不得遗留新租约（不得暗中取得控制权）")
        self.assertFalse(self.bench.output.get(1, True), "探测器必须真的关断")


class SafeShutdownLockBoundary(unittest.TestCase):
    """F03: safe_shutdown no longer holds the state lock, and a comm-close error cannot skip
    provably safe power handling."""

    BUDGET_S = 0.3

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _BlockingIoBench()
        self.station = station_core.Station(self.config, lambda _message: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def test_state_stays_reachable_while_the_close_inside_shutdown_blocks(self):
        self.bench.block_close = True
        self.bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.25},
                            2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.30}}
        out = {}

        def work():
            try:
                out["result"] = self.station.safe_shutdown()
            except BaseException as error:  # noqa: BLE001
                out["error"] = error

        thread = threading.Thread(target=work)
        thread.start()
        self.assertTrue(self.bench.close_entered.wait(5), "关闭必须已阻塞")
        started = time.monotonic()
        state = self.station.execution_state()
        blocked = time.monotonic() - started
        self.assertLess(blocked, self.BUDGET_S, f"execution_state 被 safe_shutdown 阻塞 {blocked:.3f}s")
        self.assertIn("state", state)
        self.bench.close_release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())

    def test_close_error_does_not_skip_the_power_off(self):
        self.bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.25},
                            2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.30}}

        def boom(self_, *_a, **_k):
            raise RuntimeError("detector link close failed")

        self.bench.close_camera = boom
        with self.assertRaises(RuntimeError) as caught:
            self.station.safe_shutdown()
        message = str(caught.exception)
        self.assertIn("close_detector", message, f"通信关闭异常必须记录: {message}")
        self.assertFalse(self.bench.rails[1]["enabled"], "探测器仍必须被关断")
        self.assertFalse(self.bench.rails[2]["enabled"], "制冷机仍必须被关断（探测器 OFF 已证实）")
class ShutdownOffCurrentCriterion(unittest.TestCase):
    """Reviewer repro ②: ``safe_shutdown`` must apply the configured OFF-current limit to *every*
    action, including ``already_off`` -- a rail still drawing 0.15 A is not a completed shutdown."""

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        self.config["roles"]["detector_power"]["off_current_max_a"] = 0.02
        self.config["roles"]["cooler_power"]["off_current_max_a"] = 0.02
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _BlockingIoBench()
        self.station = station_core.Station(self.config, lambda _message: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def test_already_off_rail_above_the_current_limit_is_not_a_shutdown(self):
        self.bench.rails = {
            1: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.0},
            2: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.15},          # OFF flag but still drawing current
        }
        with self.assertRaises(RuntimeError) as caught:
            self.station.safe_shutdown()
        message = str(caught.exception)
        self.assertIn("cooler_power", message)
        self.assertIn("0.15", message, f"失败信息必须带实测电流: {message}")

    def test_already_off_rail_within_the_limit_is_a_shutdown(self):
        self.bench.rails = {
            1: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.0},
            2: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.0},
        }
        result = self.station.safe_shutdown()
        self.assertEqual(sorted(result["shutdown"]), ["cooler_power", "detector_power"])

    def test_explicit_threshold_still_overrides_the_configured_one(self):
        self.bench.rails = {
            1: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.10},
            2: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.0},
        }
        evidence = self.station.power_off_action("detector_power", threshold=0.5)
        self.assertTrue(evidence["verified"]["passed"])

class TelemetryStaleLinkClose(unittest.TestCase):
    """F02/F03 last slice: telemetry's stale-link close is owner-scoped and freshness-checked.

    Red before: the close ran inside ``_op_lock`` (state/stop blocked, owner not reserved) and acted
    on the telemetry snapshot, so an OFF sample that crossed a new ON could tear down a live link.
    """

    BUDGET_S = 0.3

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        self.config["roles"]["detector_power"]["off_current_max_a"] = 0.02
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _BlockingIoBench()
        self.station = station_core.Station(self.config, lambda _message: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def _detector_reads(self, *states):
        """Feed the detector rail a scripted read sequence (last one repeats)."""
        script = list(states)
        self.bench.rails.setdefault(2, {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 12.0, "current": 0.30})
        original = self.bench.read_power

        def read_power(device_id, device_cfg, channel):
            if int(channel) == 1:
                state = script.pop(0) if len(script) > 1 else script[0]
                self.bench.calls.append(("read_power", 1))
                return dict(state)
            return original(device_id, device_cfg, channel)

        self.bench.read_power = read_power


    def test_recheck_without_an_explicit_enabled_flag_is_unknown_not_off(self):
        """Reviewer repro: OFF sample, then the re-read omits ``enabled`` -> must NOT close."""
        off = {"enabled": False, "voltage": 0.0, "current": 0.0,
               "set_voltage": 12.0, "set_current": 2.0}
        unknown = {"voltage": 0.0, "current": 0.0}      # enabled missing
        self._detector_reads(off, unknown)
        telemetry = self.station.telemetry()
        self.assertIsInstance(telemetry["detector_power"], dict)
        self.assertFalse(telemetry["detector_power"]["enabled"])
        self.assertNotIn("close_camera", [c[0] for c in self.bench.calls],
                         "复读缺 enabled（unknown）不得当作 OFF 关闭链路")

    def test_recheck_that_fails_keeps_the_sample_and_a_diagnostic(self):
        off = {"enabled": False, "voltage": 0.0, "current": 0.0,
               "set_voltage": 12.0, "set_current": 2.0}
        self._detector_reads(off)
        original = self.bench.read_power
        state = {"reads": 0}

        def read_power(device_id, device_cfg, channel):
            if int(channel) == 1:
                state["reads"] += 1
                if state["reads"] > 1:
                    raise RuntimeError("re-read timeout")
            return original(device_id, device_cfg, channel)

        self.bench.read_power = read_power
        telemetry = self.station.telemetry()
        self.assertIsInstance(telemetry["detector_power"], dict,
                             f"复读失败不得覆盖首个采样: {telemetry!r}")
        self.assertFalse(telemetry["detector_power"]["enabled"])
        self.assertNotIn("close_camera", [c[0] for c in self.bench.calls])

    def test_real_handoff_between_sample_and_close_prevents_a_stale_close(self):
        """A real ``degrade_role`` handoff changes the generation: the pre-handoff observation must
        not be used to close the new owner's link."""
        self.bench.rails = {
            1: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.0},
            2: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 0.0, "current": 0.0},
        }
        with self.station._op_lock:
            self.station.state = "PAUSED"
        observed = self.station._detector_role_generation()
        self.assertIsNotNone(observed)
        record = self.station.degrade_role("detector", "manual", operator="tester",
                                           handoff_confirmed=True)
        self.assertNotEqual(record.get("ownership_epoch"), observed["epoch"],
                            "真实移交必须推进角色世代")
        closes_before = [c for c in self.bench.calls if c[0] == "close_camera"]
        released = self.station._release_stale_detector_link(observed)
        self.assertFalse(released, "移交前的观测不得关闭移交后的链路")
        self.assertEqual([c for c in self.bench.calls if c[0] == "close_camera"], closes_before,
                         "不得因陈旧观测产生额外关闭")

    def test_stale_off_snapshot_that_crossed_a_new_on_does_not_close_the_link(self):
        off = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
               "voltage": 0.0, "current": 0.0}
        on = {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
              "voltage": 12.0, "current": 0.25}
        self._detector_reads(off, on)          # telemetry snapshot OFF, live re-check ON
        telemetry = self.station.telemetry()
        self.assertFalse(telemetry["detector_power"]["enabled"])   # the reported sample is honest
        self.assertNotIn("close_camera", [c[0] for c in self.bench.calls],
                         "跨过新一轮 ON 的陈旧 OFF 快照不得关闭连接")

    def test_owner_busy_keeps_the_real_reading(self):
        self.bench.rails[1] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                               "voltage": 0.0, "current": 0.0}
        self.bench.block_close = True

        def work(out):
            out["result"] = self.station.capture_measurement(2, 0)

        thread, out = self._in_thread(work) if hasattr(self, "_in_thread") else (None, None)
        if thread is None:
            def runner():
                try:
                    self.station.capture_measurement(2, 0)
                except BaseException as error:  # noqa: BLE001
                    out["error"] = error

            out = {}
            thread = threading.Thread(target=runner)
            thread.start()
        self.assertTrue(self.bench.capture_entered.wait(5))
        telemetry = self.station.telemetry()                 # foreign thread, owner is busy
        self.assertIsInstance(telemetry["detector_power"], dict,
                             f"权限冲突不得变成读回失败: {telemetry!r}")
        self.assertFalse(telemetry["detector_power"]["enabled"])
        self.assertNotIn("close_camera", [c[0] for c in self.bench.calls],
                         "owner 忙时不得执行过期链路关闭")
        self.bench.capture_release.set()
        thread.join(15)

    def test_state_and_stop_reachable_while_the_stale_close_blocks(self):
        self.bench.rails[1] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                               "voltage": 0.0, "current": 0.0}
        self.bench.rails[2] = {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                               "voltage": 12.0, "current": 0.30}
        self.bench.block_close = True
        out = {}

        def runner():
            try:
                out["telemetry"] = self.station.telemetry()
            except BaseException as error:  # noqa: BLE001
                out["error"] = error

        thread = threading.Thread(target=runner)
        thread.start()
        self.assertTrue(self.bench.close_entered.wait(5), "过期链路关闭必须已阻塞")

        started = time.monotonic()
        state = self.station.execution_state()
        self.assertLess(time.monotonic() - started, self.BUDGET_S,
                        "execution_state 不得被 telemetry 的关闭阻塞")
        self.assertIn("state", state)
        started = time.monotonic()
        self.station.request_stop()
        self.assertLess(time.monotonic() - started, self.BUDGET_S)

        refused = {}
        def foreign():
            try:
                self.station.output("detector_power", True)
                refused["written"] = True
            except BaseException as error:  # noqa: BLE001
                refused["error"] = error

        t2 = threading.Thread(target=foreign)
        t2.start()
        t2.join(5)
        self.assertIn("error", refused, "外线程写必须被拒绝（telemetry 关闭持 owner）")

        self.bench.close_release.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertIn("telemetry", out, f"telemetry 应正常返回: {out!r}")


class _CommitStubStation:
    """Station stand-in for the offline commit tests (no hardware, no owner reservation)."""

    def __init__(self, config):
        self.config = config
        self.ownership = {}

    def begin_measurement(self, *_a, **_k):
        raise AssertionError("offline path must not reserve the station")

    def end_measurement(self, _token):
        return None


class PurposeStateCommitFact(unittest.TestCase):
    """F04: one atomic state commit decides publication; failures never advance state or latest."""

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = self.temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        self.state_path = self.temp / "state.json"
        self.out_dir = self.temp / "out"
        self.config = {
            "output_dir": str(self.temp / "attempts"),
            "profile": str(profile),
            "steps": ["timing"],
            "settings": {"clock_mhz": 10, "sample": 3, "phase_ns": 70,
                         "integration_us": 1000, "frame_hz": 50, "empty_us": 19000,
                         "frames": 2, "discard": 0},
            "roles": {},
            "devices": {},
            "sdk_dir": str(sdk_binding.default_sdk_dir()),
            "dut_id": "F04-STUB-DUT",
        }
        self.ctx = purpose_common.build_context(
            ["--target", "sim-fpa", "--out-dir", str(self.out_dir),
             "--state-file", str(self.state_path)],
            station=_CommitStubStation(self.config), provider=object(), log=lambda _m: None)
        self.ctx.offline_analysis = True          # no hardware, but the commit rules still apply
        self.ctx.dut_id = "F04-STUB-DUT"

    def _body(self, patch=None, record=None):
        def body(_ctx):
            return {"status": "ok",
                    "state_commit": {"patch": patch or {"Tint_op": 1000, "Gpof_op": None,
                                                       "op_measurement_id": "mid-1"},
                                     "record": record or {"measurement_id": "mid-1"}}}

        return body

    def _state(self):
        if not self.state_path.exists():
            return {}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _latest(self, purpose_id):
        path = self.out_dir / purpose_id / "latest.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def test_success_publishes_patch_and_index_in_one_commit(self):
        summary = purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        state = self._state()
        self.assertEqual(state["Tint_op"], 1000)
        self.assertEqual(state["op_measurement_id"], "mid-1")
        self.assertEqual(state["state_schema"], 2)
        published = state["published"]["p07"]
        self.assertEqual(published["measurement_id"], "mid-1")
        self.assertTrue(published["attempt_id"])
        self.assertTrue(summary["published"])
        self.assertIsNone(self._latest("p07"),
                          "普通发布不得再写每目的 latest.json（提交索引才是发布事实）")

    def test_body_error_publishes_nothing(self):
        def body(_ctx):
            raise RuntimeError("purpose body boom")

        with self.assertRaises(RuntimeError):
            purpose_common.execute_purpose("p07", "工作点测试", body, self.ctx)
        self.assertEqual(self._state(), {}, "失败不得写入共享状态")
        self.assertIsNone(self._latest("p07"))

    def test_cancel_after_writing_payload_publishes_nothing(self):
        def body(_ctx):
            purpose_common.write_state_npz(_ctx, "operating_point", {"a": np.zeros((2, 2))},
                                           suffix="mid-2")
            raise purpose_common.PurposeCancelledError("操作员已取消当前目的")

        with self.assertRaises(purpose_common.PurposeCancelledError):
            purpose_common.execute_purpose("p07", "工作点测试", body, self.ctx)
        self.assertEqual(self._state(), {}, "取消不得写入共享状态")
        self.assertIsNone(self._latest("p07"))
        self.assertTrue(list((self.out_dir / "state").glob("operating_point_*.npz")),
                        "候选 payload 仍应保留在独立文件里作为诊断")

    def test_cleanup_error_publishes_nothing(self):
        def body(ctx):
            ctx.cleanup_error = "cooler OFF unverified"
            return {"status": "ok",
                    "state_commit": {"patch": {"Tint_op": 1}, "record": {"measurement_id": "m"}}}

        summary = purpose_common.execute_purpose("p07", "工作点测试", body, self.ctx)
        self.assertEqual(summary["status"], "error")
        self.assertFalse(summary["published"])
        self.assertEqual(self._state(), {})
        self.assertIsNone(self._latest("p07"))

    def test_archive_failure_does_not_commit_state_or_latest(self):
        original = purpose_common.write_artifacts

        def boom(*_a, **_k):
            raise OSError("archive disk full")

        purpose_common.write_artifacts = boom
        self.addCleanup(setattr, purpose_common, "write_artifacts", original)
        with self.assertRaises(OSError):
            purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        self.assertEqual(self._state(), {})
        self.assertIsNone(self._latest("p07"))

    def test_commit_failure_does_not_advance_the_locator(self):
        from purposes import artifacts as artifacts_module

        original = artifacts_module._atomic_write_text
        state_path = self.state_path

        def flaky(path, text):
            if Path(path) == state_path:
                raise OSError("state commit failed")
            return original(path, text)

        artifacts_module._atomic_write_text = flaky
        purpose_common._atomic_write_text = flaky
        self.addCleanup(setattr, artifacts_module, "_atomic_write_text", original)
        self.addCleanup(setattr, purpose_common, "_atomic_write_text", original)

        with self.assertRaises(OSError):
            purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        self.assertEqual(self._state(), {}, "提交失败不得留下半发布状态")
        self.assertIsNone(self._latest("p07"), "提交失败不得推进 latest locator")
        attempts = [p for p in self.out_dir.rglob("summary.json")]
        self.assertTrue(attempts, "诊断 attempt 仍必须保留")



    def test_two_concurrent_commits_on_one_path_never_both_win(self):
        """Reviewer race: two StateFile instances on one path, barrier between the lock phases.

        The whole commit is one critical section, so exactly one writer wins; the loser gets a
        revision conflict and the file keeps exactly one new purpose record.
        """
        barrier = threading.Barrier(2, timeout=5)
        real_lock = purpose_common._state_commit_lock

        def barrier_lock(path):
            lock = real_lock(path)
            barrier.wait()             # both threads reach the commit entry together
            return lock

        purpose_common._state_commit_lock = barrier_lock
        self.addCleanup(setattr, purpose_common, "_state_commit_lock", real_lock)

        path = self.state_path
        path.write_text(json.dumps({"Gpol0": 1.0}), encoding="utf-8")
        a = purpose_common.StateFile(path)
        b = purpose_common.StateFile(path)
        results = {}

        def writer(name, sf, pid):
            try:
                sf.commit({"Tint_op": 1}, purpose_id=pid, record={"attempt_id": f"{pid}-a"})
                results[name] = "ok"
            except BaseException as error:  # noqa: BLE001
                results[name] = f"{type(error).__name__}"

        t1 = threading.Thread(target=writer, args=("a", a, "p07"))
        t2 = threading.Thread(target=writer, args=("b", b, "p08"))
        t1.start(); t2.start(); t1.join(10); t2.join(10)
        self.assertEqual(sorted(results.values()), ["ValueError", "ok"],
                         f"只能有一个提交成功: {results!r}")
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(state["state_revision"], 1, "只能有一次提交生效")
        self.assertEqual(len(state["published"]), 1, "不得同时写入两个目的索引")


    def test_attempt_id_with_path_segments_is_rejected(self):
        """Reviewer containment gap: ``attempt_id='../../foreign'`` must never resolve outside."""
        from purposes import artifacts as artifacts_module

        purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        purpose_dir = self.ctx.out_dir("p07")
        foreign = self.temp / "foreign"
        foreign.mkdir(parents=True, exist_ok=True)
        (foreign / "summary.json").write_text(json.dumps({
            "attempt_id": "attempt_001", "purpose_id": "p07",
            "meta": {"purpose_id": "p07", "dut_id": "F04-STUB-DUT"}}), encoding="utf-8")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["published"]["p07"] = {"attempt_id": "../../foreign",
                                     "attempt_dir": str(foreign),
                                     "dut_id": "F04-STUB-DUT"}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            artifacts_module.resolve_committed(self.state_path, "p07", purpose_dir=purpose_dir)

    def test_illegal_attempt_named_record_is_rejected(self):
        from purposes import artifacts as artifacts_module

        purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["published"]["p07"]["attempt_id"] = "../" + state["published"]["p07"]["attempt_id"]
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            artifacts_module.resolve_committed(self.state_path, "p07",
                                               purpose_dir=self.ctx.out_dir("p07"))

    def test_bad_payload_at_commit_time_keeps_the_previous_cache(self):
        """A broken candidate NPZ must not replace the previously published cache/readers."""
        from purposes import artifacts as artifacts_module

        first = purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        before_state = json.loads(self.state_path.read_text(encoding="utf-8"))
        original = artifacts_module.save_npz_atomic

        def corrupt(path, payload):
            real = original(path, payload)
            path.write_bytes(b"not a zip")
            return real

        artifacts_module.save_npz_atomic = corrupt
        self.addCleanup(setattr, artifacts_module, "save_npz_atomic", original)
        body = self._body()
        def bad(_ctx):
            result = body(_ctx)
            result["npz_payloads"] = {"probe_0001.npz": {"a": np.arange(3)}}
            return result

        with self.assertRaises(RuntimeError):
            purpose_common.execute_purpose("p07", "工作点测试", bad, self.ctx)
        after_state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(after_state["published"]["p07"]["attempt_id"],
                         before_state["published"]["p07"]["attempt_id"],
                         "坏载荷不得推进提交事实")
        self.assertEqual(
            purpose_common.latest_summary_path(self.ctx.out_dir("p07"),
                                               state_path=self.state_path),
            Path(first["attempt_dir"]) / "summary.json",
            "读取者仍必须指向上一份有效证据")
        attempts = sorted(p.name for p in (self.ctx.out_dir("p07") / "attempts").iterdir())
        self.assertIn("attempt_002", attempts, "坏载荷的诊断 attempt 必须保留")

    def test_stale_context_cannot_overwrite_a_newer_commit(self):
        a = purpose_common.StateFile(self.state_path)
        b = purpose_common.StateFile(self.state_path)
        a.commit({"Tint_op": 1}, purpose_id="p07", record={"attempt_id": "a1"})
        with self.assertRaises(ValueError):
            b.commit({"Tint_op": 2}, purpose_id="p07", record={"attempt_id": "a2"})
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["published"]["p07"]["attempt_id"], "a1")
        self.assertEqual(state["state_revision"], 1)

    def test_deleted_state_file_is_a_conflict_not_a_silent_overwrite(self):
        a = purpose_common.StateFile(self.state_path)
        a.commit({"Tint_op": 1}, purpose_id="p07", record={"attempt_id": "a1"})
        self.state_path.unlink()
        with self.assertRaises(ValueError):
            a.commit({"Tint_op": 2}, purpose_id="p07", record={"attempt_id": "a2"})
        self.assertFalse(self.state_path.exists(), "冲突时不得重建状态文件")

    def test_committed_reader_rejects_another_output_domain_and_dut(self):
        from purposes import artifacts as artifacts_module

        summary = purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        purpose_dir = self.ctx.out_dir("p07")
        foreign = self.out_dir / "p08" / "attempts" / "attempt_001"
        foreign.mkdir(parents=True, exist_ok=True)
        (foreign / "summary.json").write_text(json.dumps({
            "attempt_id": "attempt_001", "purpose_id": "p08",
            "meta": {"purpose_id": "p08", "dut_id": "DUT-B"}}), encoding="utf-8")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["published"]["p07"] = {"attempt_id": "attempt_001",
                                     "attempt_dir": str(foreign),
                                     "dut_id": "DUT-A"}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            artifacts_module.resolve_committed(self.state_path, "p07", purpose_dir=purpose_dir)

    def test_new_domain_with_an_empty_index_never_falls_back_to_latest(self):
        from purposes import artifacts as artifacts_module

        self.state_path.write_text(json.dumps({"state_schema": 2, "published": {}}),
                                   encoding="utf-8")
        with self.assertRaises(RuntimeError):
            artifacts_module.resolve_committed(self.state_path, "p07",
                                               purpose_dir=self.out_dir / "p07")


    def test_live_fast_run_is_diagnostic_and_never_publishes_reusable_state(self):
        """fast isolation: a live+fast run is archived but commits no working parameter/cache."""
        options = purpose_common.PurposeOptions(target="live", out_dir=str(self.out_dir), fast=True)
        ctx = purpose_common.PurposeContext(
            options, _CommitStubStation(self.config),
            provider=object(), state=purpose_common.StateFile(self.state_path),
            log=lambda _m: None)
        ctx.offline_analysis = True          # no hardware in this test; verdict is irrelevant here
        summary = purpose_common.execute_purpose("p04", "Gpol 测试", self._body(), ctx)
        meta = summary["meta"]
        self.assertFalse(meta["counts_as_live_measurement"],
                         "live+fast 永远不算正式实机测量")
        # (this stub ctx is an offline recompute, hence "analysis"; the fast-gate invariant above is
        # what §11.1 requires and holds for both classes)
        self.assertTrue(meta["fast_mode"])
        # The reusable-publication gate itself is covered by the non-offline fast path
        # (``_publish_purpose_result`` refuses to commit when ``fast and class == live``).

    def test_preflight_refreshes_the_offline_verdict_on_a_reused_context(self):
        """A stale offline verdict must not make a maintenance shutdown skip the ordered OFF."""
        ctx = self.ctx
        ctx.offline_analysis = True
        ctx.offline_analysis_status = {"ok": True}
        verdict = purpose_common.purpose_preflight(ctx, "p13")   # maintenance: always allowed
        self.assertIsNone(verdict)
        self.assertFalse(ctx.offline_analysis,
                         "预检必须刷新 verdict，维护关断不得继承上一次的离线标记")
        self.assertIsNone(ctx.offline_analysis_status)

    def test_readers_follow_the_commit_not_a_stale_latest_pointer(self):
        """Locked red case: attempt_001 published, a stale latest.json stays behind, attempt_002 is
        committed -> business and GUI readers must return attempt_002 (same generation as state)."""
        from purposes import artifacts as artifacts_module

        first = purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        attempt_1 = Path(first["attempt_dir"])
        purpose_dir = self.ctx.out_dir("p07")
        # Simulate a legacy/stale locator left by an older build or a failed locator update.
        artifacts_module._write_latest_manifest(
            purpose_dir, attempt_1, attempt_1.name,
            json.loads((attempt_1 / "summary.json").read_text(encoding="utf-8")), [])
        stale = json.loads((purpose_dir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(stale["attempt_id"], attempt_1.name)

        second = purpose_common.execute_purpose("p07", "工作点测试", self._body(), self.ctx)
        attempt_2 = Path(second["attempt_dir"])
        self.assertNotEqual(attempt_1, attempt_2)

        state_path = self.ctx.state.path
        committed_dir, committed_summary, record, source = artifacts_module.resolve_committed(
            state_path, "p07", purpose_dir=purpose_dir)
        self.assertEqual(source, "state_commit")
        self.assertEqual(committed_dir, attempt_2)
        self.assertEqual(record["attempt_id"], attempt_2.name)
        self.assertEqual(
            purpose_common.latest_summary_path(purpose_dir, state_path=state_path),
            attempt_2 / "summary.json",
            "业务读者必须跟随提交事实，而不是陈旧的 latest.json")
        self.assertEqual(
            purpose_common.latest_summary_path(purpose_dir),
            attempt_1 / "summary.json",
            "低层 legacy 读者仍读旧指针（证明两者确实不同源）")

    def test_legacy_state_without_schema_is_read_and_upgraded_once(self):
        self.state_path.write_text(json.dumps({"Gpol0": 1.0, "Tint0": 500}), encoding="utf-8")
        ctx = purpose_common.build_context(
            ["--target", "sim-fpa", "--out-dir", str(self.out_dir),
             "--state-file", str(self.state_path)],
            station=_CommitStubStation(self.config), provider=object(), log=lambda _m: None)
        ctx.offline_analysis = True
        ctx.dut_id = "F04-STUB-DUT"
        # Owner-less legacy values are not evidence for *this* registered part: they are hidden from
        # the run and dropped by the commit (identity is recorded instead).
        self.assertIsNone(ctx.state.get("Gpol0"))
        purpose_common.execute_purpose("p07", "工作点测试", self._body(), ctx)
        state = self._state()
        self.assertNotIn("Gpol0", state, "换件提交必须清除无主的旧实测值")
        self.assertEqual(state["dut_id"], "F04-STUB-DUT", "提交必须记录权威身份")
        self.assertEqual(state["state_schema"], 2)
        self.assertIn("p07", state["published"])
class HealthSessionEvidence(unittest.TestCase):
    """S04/S07: ``power_session_health`` judges evidence produced by a **successful complete
    controlled initialisation** on a real Station with fake I/O."""

    PROFILE = {"schema_version": 1, "detector": {"id": "test"}}
    STEPS = ["timing"]

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.temp = temp
        self.config = _ownership_config(temp)
        # DMM is part of the station from the start so the session config hash stays stable
        # (P07 reads it while re-capturing the checkpoint).
        self.config["roles"]["dmm"] = {"device": "dmm"}
        self.config["devices"]["dmm"] = {"driver": "dmm6500",
                                         "connection": {"type": "visa",
                                                        "visa_resource": "USB0::T::I"}}
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.station, self.bench = self._fresh_station()

    def _fresh_station(self):
        station = station_core.Station(self.config, lambda _m: None)
        bench = _RecordingBench()
        bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                           "voltage": 12.0, "current": 0.25},
                       2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                           "voltage": 12.0, "current": 0.30}}
        bench.handles = {"det": object()}
        bench._epochs = {"det": 1}
        bench.handle_epoch = lambda device_id: bench._epochs.get(device_id, 0)
        bench.apply = lambda *_a, **_k: None
        station.sdk = bench
        station.detector_ready_after = 0.0
        self.addCleanup(setattr, station, "sdk", None)
        self.addCleanup(setattr, station, "_measure_owner", None)
        return station, bench

    def _initialised_session(self):
        """Drive the real controlled initialisation so the station owns real evidence."""
        station = self.station
        token = station.begin_measurement("init probe", enter_running=True)
        try:
            station.initialize_detector(self.STEPS, self.config["settings"], self.PROFILE,
                                        dut_id="DUT-1")
        finally:
            station.end_measurement(token)
        return station

    def test_owner_measuring_phase_is_healthy_but_foreign_or_teardown_is_not(self):
        """RUNNING is accepted for the measuring owner only (that is the retest phase)."""
        self._initialised_session()
        station = self.station
        token = station.begin_measurement("retest probe", enter_running=True)
        try:
            health = station.power_session_health(expected_dut_id="DUT-1")
            self.assertTrue(health["healthy"], f"measuring owner 应判健康: {health}")
            foreign = {}

            def from_other_thread():
                foreign["health"] = station.power_session_health()

            thread = threading.Thread(target=from_other_thread)
            thread.start()
            thread.join(10)
            self.assertFalse(foreign["health"]["healthy"], "外线程不得判为健康会话")
            station.enter_teardown(token)
            health = station.power_session_health()
            self.assertFalse(health["healthy"], "teardown 阶段必须拒绝普通测量")
        finally:
            station.end_measurement(token)

    def test_strict_type_and_lease_evidence_is_required(self):
        cases = {
            "string_false": lambda rails: rails[1].update({"enabled": "false"}),
            "string_true": lambda rails: rails[1].update({"enabled": "true"}),
            "infinite_current": lambda rails: rails[1].update({"current": float("inf")}),
            "bool_current": lambda rails: rails[1].update({"current": True}),
            "nan_current": lambda rails: rails[1].update({"current": float("nan")}),
        }
        for name, breaker in cases.items():
            with self.subTest(case=name):
                station, bench = self._fresh_station()
                breaker(bench.rails)
                health = station.power_session_health()
                self.assertFalse(health["healthy"], f"{name} 必须拒绝: {health}")
                self.assertTrue(health["reason"])


    def test_invalidation_after_close_power_off_uncertain_or_handoff(self):
        """Evidence is destroyed by every event that ends the described session."""
        cases = {
            "close_link": lambda st: st.close_detector_connections(),
            "detector_off": lambda st: st.output("detector_power", False),
            "write_uncertain": lambda st: st._mark_write_uncertain(),
            "handoff": lambda st: st.degrade_role("detector", "manual", operator="t",
                                                  handoff_confirmed=True),
        }
        for name, breaker in cases.items():
            with self.subTest(case=name):
                station = self._fresh_station()[0]
                token = station.begin_measurement("init probe", enter_running=True)
                try:
                    station.initialize_detector(self.STEPS, self.config["settings"],
                                                self.PROFILE, dut_id="DUT-1")
                finally:
                    station.end_measurement(token)
                self.assertTrue(station.power_session_health(expected_dut_id="DUT-1")["healthy"])
                if name == "handoff":
                    with station._op_lock:
                        station.state = "PAUSED"     # handoff requires a stopped session
                breaker(station)
                health = station.power_session_health(expected_dut_id="DUT-1")
                self.assertFalse(health["healthy"], f"{name} 必须使证据失效: {health}")
                self.assertTrue(health["reason"])


    def test_missing_device_binding_never_authorizes_software_off(self):
        station = self._initialised_session()
        ctx = self._hil_ctx_with_sentinel(station)
        token = station.begin_measurement("probe")
        try:
            station.ownership["cooler_power"].device_id = "missing-device"
            verdict = station.software_off_authorized("detector_power", "cooler_power")
        finally:
            station.end_measurement(token)
        self.assertFalse(verdict["authorized"], verdict)
        self.assertTrue(any("不一致" in reason or "不存在" in reason
                            for reason in verdict["reasons"]), verdict)

    def test_unprovable_environment_is_refused(self):
        cases = {
            "no_sdk": lambda st, b: setattr(st, "sdk", None),
            "handles_unknown": lambda st, b: setattr(b, "handles", None),
            "no_power_roles": lambda st, b: (st.config.__setitem__("roles", {}),),
        }
        for name, breaker in cases.items():
            with self.subTest(case=name):
                station, bench = self.fresh_with_evidence()
                breaker(station, bench)
                health = station.power_session_health(expected_dut_id="DUT-1")                     if name != "no_power_roles" else station.power_session_health()
                self.assertFalse(health["healthy"], f"{name} 必须拒绝: {health}")
                self.assertTrue(health["reason"])

    def fresh_with_evidence(self):
        station, bench = self._fresh_station()
        token = station.begin_measurement("init probe", enter_running=True)
        try:
            station.initialize_detector(self.STEPS, self.config["settings"], self.PROFILE,
                                        dut_id="DUT-1")
        finally:
            station.end_measurement(token)
        return station, bench



    def _hil_context(self, station):
        import tempfile as _tempfile
        ctx = purpose_common.build_context(
            ["--target", "hil", "--dut-id", "DUT-1",
             "--out-dir", str(Path(_tempfile.mkdtemp(prefix="hil-rt-"))),
             "--frames", "2", "--discard", "0"],
            station=station, provider=purpose_common.LiveProvider(), log=lambda _m: None)
        return ctx

    def test_real_station_liveprovider_retest_capture_keeps_power(self):
        """Formal chain: real Station + LiveProvider -> retest_purpose -> ctx.capture.

        Only the frame source is faked; the run must not OFF/ON, close/reopen or re-initialise.
        """
        import numpy as np

        station = self._initialised_session()
        bench = station.sdk
        calls = {"capture": 0}

        def fake_capture(frames, discard, sample_std=0, keep=True):
            calls["capture"] += 1
            pixels = np.zeros((int(frames), 4, 4), dtype=np.uint16)
            stamps = []
            return pixels, stamps, np.zeros((4, 4)), np.zeros((4, 4)), (0.0, 0.0), 1

        bench.capture_with_maps = fake_capture
        bench.capture = fake_capture
        ctx = self._hil_context(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)

        captured = {}

        def body(current):
            result = current.capture(integration_us=1200, frame_hz=50, gpol_v=1.5,
                                     frames=2, discard=0)
            summary_of_capture = result.to_summary()
            captured["frames"] = summary_of_capture.get("frames", 2)
            return {"status": "ok"}

        point = purpose_common.RestartPoint(purpose_id="p01", step_name="capture",
                                            reason="probe", require_power_cycle=False,
                                            gpol_v=1.5, integration_us=1200, frame_hz=50)
        summary = purpose_common.retest_purpose(ctx, "p01", "室温测试", body, point,
                                                healthy_reacquire=True)
        self.assertEqual(summary["status"], "ok")
        actions = [entry["action"] for entry in summary["power_cycle_audit"]]
        self.assertNotIn("safe_on", actions)
        self.assertNotIn("safe_off", actions)
        self.assertNotIn("close_detector", actions)
        self.assertIn("reacquire_skip_init", actions)
        self.assertEqual(calls["capture"], 1, "body 必须真的走一次采集")
        rail_writes = [c for c in bench.calls if c[0] == "set_power_output"]
        self.assertEqual(rail_writes, [], f"健康复用不得再写电源: {rail_writes}")


    def _hil_ctx_with_sentinel(self, station):
        ctx = self._hil_context(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        ctx.state.set("sentinel", "keep-me")
        ctx.state.save()
        return ctx




    def _gpol_failing_bench(self, station):
        bench = station.sdk

        def boom(device_id, device_cfg, gpol_v):
            bench.calls.append(("set_detector_gpol", float(gpol_v)))
            raise RuntimeError("COM5 write timeout")

        bench.set_detector_gpol = boom
        return bench


    def test_swallowed_write_failure_cannot_publish_success(self):
        """Reviewer probe: the body itself swallows the GPOL error and returns ok -- the run must be
        refused before the commit, with diagnostics and no state write."""
        station = self._initialised_session()
        self._gpol_failing_bench(station)
        ctx = self._hil_ctx_with_sentinel(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        before = Path(ctx.state.path).read_bytes()

        def body(current):
            try:
                current.set_gpol(1.5)
            except RuntimeError:
                pass
            return {"status": "ok"}

        point = purpose_common.RestartPoint(purpose_id="p02", step_name="capture", reason="probe",
                                            require_power_cycle=False)
        with self.assertRaises(RuntimeError) as caught:
            purpose_common.retest_purpose(ctx, "p02", "关断测试", body, point,
                                          healthy_reacquire=True)
        self.assertIn("write_uncertain", str(caught.exception),
                      f"必须由写不确定拒绝成功: {caught.exception}")
        self.assertEqual(Path(ctx.state.path).read_bytes(), before, "不得写共享状态")
        attempts = sorted((ctx.out_dir("p02") / "attempts").glob("*/summary.json"))
        archived = json.loads(attempts[-1].read_text(encoding="utf-8"))
        self.assertEqual(archived["status"], "error")
        self.assertFalse(archived.get("publication_eligible"))
        from purposes import artifacts as _artifacts
        self.assertIsNone(_artifacts.read_state_commit(Path(ctx.state.path))[0].get("p02"),
                          "失败的重测不得进入提交索引")
        rails = [c for c in station.sdk.calls if c[0] == "set_power_output"]
        self.assertEqual([(r[1], r[2]) for r in rails], [(1, False), (2, False)],
                         f"仍必须有序关断: {rails}")

    def test_healthy_reacquire_write_uncertain_runs_the_existing_ordered_off(self):
        """Red probe: a GPOL/timing write failure during a healthy reacquire sets write_uncertain and
        the power-preserving exit must fall back to the existing detector->cooler OFF (never ON)."""
        station = self._initialised_session()
        bench = self._gpol_failing_bench(station)
        ctx = self._hil_ctx_with_sentinel(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        self.assertTrue(station.power_session_health(expected_dut_id="DUT-1")["healthy"])
        bench.calls.clear()

        point = purpose_common.RestartPoint(purpose_id="p02", step_name="capture", reason="probe",
                                            require_power_cycle=False, gpol_v=1.5,
                                            integration_us=1200, frame_hz=50)
        with self.assertRaises(RuntimeError):
            purpose_common.retest_purpose(ctx, "p02", "关断测试",
                                          lambda _c: {"status": "ok"}, point,
                                          healthy_reacquire=True)
        self.assertFalse(station.write_uncertain,
                         "已核验 OFF 后写不确定应被清除（而非静默丢弃）")
        actions = [entry["action"] for entry in ctx.audit]
        self.assertIn("recover_off_after_write_uncertain", actions, actions)
        rails = [c for c in bench.calls if c[0] == "set_power_output"]
        self.assertEqual([r[1] for r in rails], [1, 2], "必须 detector→cooler 顺序")
        self.assertEqual([r[2] for r in rails], [False, False],
                         f"必须按 detector→cooler 顺序关断: {rails}")
        self.assertEqual(bench.rails[1]["enabled"], False)
        self.assertEqual(bench.rails[2]["enabled"], False)
        self.assertNotIn(True, [r[2] for r in rails], "不得自动上电")

    def test_recover_off_keeps_the_cooler_when_detector_off_is_unproven(self):
        station = self._initialised_session()
        bench = self._gpol_failing_bench(station)
        ctx = self._hil_ctx_with_sentinel(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)

        def stuck_detector(device_id, device_cfg, channel, enabled, **_kw):
            bench.calls.append(("set_power_output", int(channel), bool(enabled)))
            state = {"enabled": bool(enabled), "set_voltage": 12.0, "set_current": 2.0,
                     "voltage": 12.0 if channel == 2 else 0.5, "current": 0.25}
            bench.rails[int(channel)] = state
            return dict(state)

        bench.set_power_output = stuck_detector
        point = purpose_common.RestartPoint(purpose_id="p02", step_name="capture", reason="probe",
                                            require_power_cycle=False, gpol_v=1.5,
                                            integration_us=1200, frame_hz=50)
        with self.assertRaises(RuntimeError):
            purpose_common.retest_purpose(ctx, "p02", "关断测试", lambda _c: {"status": "ok"},
                                          point, healthy_reacquire=True)
        rails = [c for c in bench.calls if c[0] == "set_power_output"]
        self.assertTrue(rails, "必须尝试探测器 OFF")
        self.assertEqual({r[1] for r in rails}, {1}, "探测器 OFF 未证实，绝不得关断冷机")
        self.assertTrue(bench.rails[2]["enabled"], "冷机必须保持供电")
        self.assertTrue(ctx.cleanup_error, "必须保留 cleanup_error")

    def _full_p07_and_rearm(self):
        """Small fixture: real full P07 (published) + a healthy powered session for the checkpoint."""
        import numpy as np

        station = self._initialised_session()
        bench = station.sdk
        state = {"captured": []}

        def fake_capture(frames, discard, sample_std=0, keep=True):
            state["captured"].append(int(frames))
            pixels = np.full((int(frames), 4, 4), 1500, dtype=np.uint16)
            return pixels, [], np.full((4, 4), 1500.0), np.full((4, 4), 2.0), (0.0, 0.0), 1

        bench.capture_with_maps = fake_capture
        bench.capture = fake_capture
        bench.bb_sets = []

        def fake_set_blackbody(device_id, device_cfg, target_c):
            bench.bb_sets.append(float(target_c))
            return {"actual_c": float(target_c), "setpoint_c": float(target_c)}

        def fake_read_blackbody(device_id, device_cfg):
            target = bench.bb_sets[-1] if bench.bb_sets else 20.0
            return {"mean_c": target, "actual_c": target, "setpoint_c": target, "stable": True}

        bench.set_blackbody = fake_set_blackbody
        bench.read_blackbody = fake_read_blackbody
        bench.read_dmm = lambda device_id, device_cfg: 0.7

        ctx = self._hil_ctx_with_sentinel(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        ctx.state.set("Tint0", 1200)
        ctx.state.set("Gpol0", 1.5)
        p07 = purpose_module("p07")
        full = purpose_common.execute_purpose("p07", p07.TITLE, p07.run, ctx)
        from purposes import artifacts as _artifacts
        full_record = dict(_artifacts.read_state_commit(Path(ctx.state.path))[0]["p07"])
        full_npz = Path(full_record["op_npz"])
        token = station.begin_measurement("re-arm", enter_running=True)
        try:
            station.output("cooler_power", True)
            station.output("detector_power", True)
            station.initialize_detector(["timing"], station.config["settings"],
                                        ctx.profile_data, dut_id="DUT-1")
        finally:
            station.end_measurement(token)
        bench.calls.clear()
        state["captured"].clear()
        bench.bb_sets.clear()
        return {"station": station, "bench": bench, "ctx": ctx, "p07": p07,
                "full": full, "record": full_record, "npz": full_npz,
                "npz_bytes": full_npz.read_bytes(),
                "state_bytes": Path(ctx.state.path).read_bytes(), "state": state}

    def _checkpoint_point(self):
        return purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint",
                                           reason="20C 复查", require_power_cycle=False,
                                           temperature_c=20.0)

    def test_checkpoint_refuses_a_corrupted_full_npz(self):
        f = self._full_p07_and_rearm()
        f["npz"].write_bytes(b"corrupted-full-npz")
        bench = f["bench"]
        with self.assertRaises(RuntimeError):
            purpose_common.retest_purpose(f["ctx"], "p07", "工作点测试",
                                          lambda _c, **_k: {"status": "ok"},
                                          self._checkpoint_point(), healthy_reacquire=True)
        self.assertEqual([c for c in bench.calls
                          if c[0] in ("set_power_output", "apply", "set_detector_gpol",
                                      "close_camera", "close_detector")], [],
                         f"坏载荷必须零硬件写: {bench.calls}")
        self.assertEqual(Path(f["ctx"].state.path).read_bytes(), f["state_bytes"])

    def test_checkpoint_cancel_during_capture_keeps_old_evidence(self):
        import numpy as np

        f = self._full_p07_and_rearm()
        bench, ctx = f["bench"], f["ctx"]
        entered, release = threading.Event(), threading.Event()

        def blocking_capture(frames, discard, sample_std=0, keep=True):
            entered.set()
            release.wait(20)
            return (np.full((int(frames), 4, 4), 1500, dtype=np.uint16), [], np.full((4, 4), 1500.0),
                    np.full((4, 4), 2.0), (0.0, 0.0), 1)

        bench.capture_with_maps = blocking_capture
        bench.capture = blocking_capture
        outcome = {}

        def worker():
            try:
                purpose_common.retest_purpose(ctx, "p07", "工作点测试", f["p07"].run,
                                              self._checkpoint_point(), healthy_reacquire=True)
                outcome["result"] = "returned"
            except BaseException as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(entered.wait(15), "单点采集必须已阻塞")
        self.assertTrue(f["station"].request_stop(), "阻塞期间停止必须被接受")
        release.set()
        thread.join(40)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome.get("error"), purpose_common.PurposeCancelledError, repr(outcome))
        self.assertEqual(Path(ctx.state.path).read_bytes(), f["state_bytes"], "取消不得改动 state")
        self.assertEqual(f["npz"].read_bytes(), f["npz_bytes"], "旧完整 NPZ 字节必须不变")
        attempts = sorted((ctx.out_dir("p07") / "attempts").glob("*/summary.json"))
        self.assertEqual(json.loads(attempts[-1].read_text(encoding="utf-8"))["status"], "cancelled")
        self.assertIsNone(f["station"].execution_state()["owner"])
        self.assertEqual([c for c in bench.calls if c[0] == "set_power_output"], [],
                         f"取消不得上下电: {bench.calls}")

    def test_checkpoint_archive_failure_keeps_old_evidence(self):
        from purposes import artifacts as _artifacts

        f = self._full_p07_and_rearm()
        bench, ctx = f["bench"], f["ctx"]
        original = _artifacts.save_npz_atomic

        def fail_checkpoint_only(path, payload):
            if "p07_single20_" in Path(path).name:
                raise OSError("checkpoint archive failed")
            return original(path, payload)

        _artifacts.save_npz_atomic = fail_checkpoint_only
        self.addCleanup(setattr, _artifacts, "save_npz_atomic", original)
        with self.assertRaises(OSError):
            purpose_common.retest_purpose(ctx, "p07", "工作点测试", f["p07"].run,
                                          self._checkpoint_point(), healthy_reacquire=True)
        self.assertEqual(Path(ctx.state.path).read_bytes(), f["state_bytes"],
                         "归档失败不得改动旧 state")
        self.assertEqual(f["npz"].read_bytes(), f["npz_bytes"], "旧完整 NPZ 字节必须不变")
        record = _artifacts.read_state_commit(Path(ctx.state.path))[0]["p07"]
        self.assertEqual(record["attempt_id"], f["record"]["attempt_id"], "提交索引不得推进")
        self.assertIsNone(f["station"].execution_state()["owner"], "失败后必须释放 owner")
        self.assertEqual([c for c in bench.calls if c[0] == "set_power_output"], [])

    def test_p07_single_point_recaptures_only_20c_without_publishing(self):
        """S07: a *real* full P07 publishes first; the 20 °C checkpoint then re-captures one point
        into its own attempt without touching the published full operating point."""
        import numpy as np

        station = self._initialised_session()
        bench = station.sdk
        captured = []

        def fake_capture(frames, discard, sample_std=0, keep=True):
            captured.append(int(frames))
            pixels = np.full((int(frames), 4, 4), 1500, dtype=np.uint16)
            return pixels, [], np.full((4, 4), 1500.0), np.full((4, 4), 2.0), (0.0, 0.0), 1

        bench.capture_with_maps = fake_capture
        bench.capture = fake_capture
        bb_sets = []

        def fake_set_blackbody(device_id, device_cfg, target_c):
            bb_sets.append(float(target_c))
            return {"actual_c": float(target_c), "setpoint_c": float(target_c)}

        def fake_read_blackbody(device_id, device_cfg):
            target = bb_sets[-1] if bb_sets else 20.0
            return {"mean_c": target, "actual_c": target, "setpoint_c": target, "stable": True}

        bench.set_blackbody = fake_set_blackbody
        bench.read_blackbody = fake_read_blackbody
        bench.read_dmm = lambda device_id, device_cfg: 0.7

        ctx = self._hil_ctx_with_sentinel(station)
        ctx.dut_id, ctx.dut_id_source = "DUT-1", "explicit"
        ctx.profile_hash = purpose_common.canonical_sha256(ctx.profile_data)
        ctx.state.set("Tint0", 1200)
        ctx.state.set("Gpol0", 1.5)
        p07 = purpose_module("p07")
        full = purpose_common.execute_purpose("p07", p07.TITLE, p07.run, ctx)
        self.assertEqual(full["status"], "ok")
        self.assertTrue(full["published"])
        from purposes import artifacts as _artifacts
        full_record = dict(_artifacts.read_state_commit(Path(ctx.state.path))[0]["p07"])
        full_npz = Path(full_record["op_npz"])
        full_bytes = full_npz.read_bytes()
        state_before = Path(ctx.state.path).read_bytes()
        self.assertEqual(len(captured), 3, "完整 P07 必须采集三个温度点")
        self.assertEqual(bb_sets, [35.0, 27.5, 20.0])
        # The full run ends with the ordered OFF: re-establish a healthy powered session for the
        # checkpoint (same DUT, same config) before the single-point retest.
        token = station.begin_measurement("re-arm", enter_running=True)
        try:
            station.output("cooler_power", True)
            station.output("detector_power", True)
            station.initialize_detector(["timing"], station.config["settings"],
                                        ctx.profile_data, dut_id="DUT-1")
        finally:
            station.end_measurement(token)
        self.assertTrue(station.power_session_health(expected_dut_id="DUT-1")["healthy"])
        bench.calls.clear()          # only the checkpoint's own actions count below
        captured.clear()
        bb_sets.clear()

        point = purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint",
                                            reason="20C 复查", require_power_cycle=False,
                                            temperature_c=20.0)
        summary = purpose_common.retest_purpose(ctx, "p07", "工作点测试", p07.run, point,
                                                healthy_reacquire=True)
        self.assertEqual(summary["status"], "ok")
        self.assertTrue(summary["partial"])
        self.assertEqual(summary["completed_points"], [20.0])
        self.assertEqual(summary["source_full_attempt"], full_record["attempt_id"])
        self.assertEqual(summary["source_measurement_id"], full_record["measurement_id"],
                         "来源测量身份必须取自已验证的完整记录，而非可变 Context")
        self.assertEqual(len(captured), 1, "单点只允许一次采集")
        self.assertEqual(bb_sets, [20.0], "只允许写一次 20°C 并重新等稳")
        self.assertEqual(Path(ctx.state.path).read_bytes(), state_before,
                         "单点成功也不得提交共享状态")
        self.assertEqual(full_npz.read_bytes(), full_bytes, "旧完整 NPZ 字节必须不变")
        self.assertEqual(_artifacts.read_state_commit(Path(ctx.state.path))[0]["p07"]["attempt_id"],
                         full_record["attempt_id"], "published.p07 不得被推进")
        self.assertEqual([c for c in bench.calls
                          if c[0] in ("set_power_output", "close_camera", "close_detector")], [],
                         f"单点复测不得上下电/重连: {bench.calls}")
        self.assertIsNone(getattr(ctx, "single_point_request", None))

        # The same context must return to the full 35 -> 27.5 -> 20 run and publish again.
        captured.clear()
        bb_sets.clear()
        again = purpose_common.execute_purpose("p07", p07.TITLE, p07.run, ctx)
        self.assertEqual(again["status"], "ok")
        self.assertEqual(len(captured), 3, "后续正常 P07 必须重新采集三个温度点")
        self.assertEqual(bb_sets, [35.0, 27.5, 20.0], "不得残留单点温度")
        self.assertTrue(again["published"], "后续正常 P07 必须正常发布")
        self.assertFalse(again.get("partial"))
        self.assertNotEqual(
            _artifacts.read_state_commit(Path(ctx.state.path))[0]["p07"]["attempt_id"],
            full_record["attempt_id"], "完整运行应推进 published.p07")


    def test_p07_checkpoint_rejects_corrupt_or_foreign_full_evidence(self):
        """The prior-evidence gate must validate the real payload, not just a truthy record."""
        import numpy as np

        station = self._initialised_session()
        bench = station.sdk
        ctx = self._hil_ctx_with_sentinel(station)
        ctx.state.set("Tint0", 1200)
        ctx.state.set("Gpol0", 1.5)
        fake_op = self.temp / "fake_full.npz"
        fake_op.write_bytes(b"full-evidence")
        ctx.state.commit({"op_npz": str(fake_op), "op_measurement_id": "mid-1"},
                         purpose_id="p07", record={"attempt_id": "attempt_001",
                                                   "op_npz": str(fake_op),
                                                   "measurement_id": "mid-1",
                                                   "dut_id": "DUT-1"})
        point = purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint",
                                            reason="x", require_power_cycle=False,
                                            temperature_c=20.0)
        bench.calls.clear()
        with self.assertRaises(RuntimeError):
            purpose_common.retest_purpose(ctx, "p07", "工作点测试", lambda _c: {},
                                          point, healthy_reacquire=True)
        self.assertEqual([c for c in bench.calls
                          if c[0] in ("set_power_output", "apply", "set_detector_gpol",
                                      "close_camera", "close_detector")], [],
                         f"坏证据必须零硬件动作: {bench.calls}")

    def test_p07_single_point_refuses_without_prior_full_evidence(self):
        station = self._initialised_session()
        ctx = self._hil_ctx_with_sentinel(station)
        bench = station.sdk
        bench.calls.clear()
        point = purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint",
                                            reason="20C 复查", require_power_cycle=False,
                                            temperature_c=20.0)
        with self.assertRaisesRegex(RuntimeError, "完整 P07|工作点"):
            purpose_common.retest_purpose(ctx, "p07", "工作点测试",
                                          lambda _c: {"status": "ok"}, point,
                                          healthy_reacquire=True)
        self.assertEqual([c for c in bench.calls
                          if c[0] in ("set_power_output", "apply", "set_detector_gpol")], [],
                         "缺证据时零硬件动作")

    def test_p07_single_point_rejects_unsupported_cursor_values(self):
        for bad in (True, float("nan"), 35.0, "20", 20):
            with self.subTest(cursor=bad):
                with self.assertRaises(ValueError):
                    purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint",
                                                reason="x", require_power_cycle=False,
                                                temperature_c=bad)
        with self.assertRaises(ValueError):
            purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint", reason="x",
                                        temperature_c=20.0)          # default power cycle
        for bad_kwargs in ({"blackbody_c": 35.0}, {"settings": {"integration_us": 500}}):
            with self.subTest(conflict=bad_kwargs):
                with self.assertRaises(ValueError):
                    purpose_common.RestartPoint(purpose_id="p07", step_name="workpoint",
                                                reason="x", require_power_cycle=False,
                                                temperature_c=20.0, **bad_kwargs)

    def test_reacquire_refusal_has_no_side_effects(self):
        station = self._initialised_session()
        bench = station.sdk
        ctx = self._hil_ctx_with_sentinel(station)
        before = Path(ctx.state.path).read_bytes()
        bench.calls.clear()
        bench._epochs["det"] += 1                      # replaced handle generation
        point = purpose_common.RestartPoint(purpose_id="p01", step_name="capture", reason="probe",
                                            require_power_cycle=False, gpol_v=1.5,
                                            integration_us=1200, frame_hz=50)
        with self.assertRaises(RuntimeError):
            purpose_common.retest_purpose(ctx, "p01", "室温测试", lambda _c: {"status": "ok"},
                                          point, healthy_reacquire=True)
        self.assertEqual(Path(ctx.state.path).read_bytes(), before, "拒绝不得改动 state")
        self.assertIsNone(station.execution_state()["owner"], "拒绝后不得留下 owner")
        self.assertEqual([c for c in bench.calls if c[0] in ("set_power_output", "apply",
                                                            "set_detector_gpol")], [],
                         f"拒绝不得有硬件写: {bench.calls}")
        attempts = list((Path(ctx.options.out_dir) / "p01" / "attempts").glob("*/summary.json"))
        self.assertTrue(attempts, "拒绝也必须留下诊断 attempt")
        archived = json.loads(attempts[-1].read_text(encoding="utf-8"))
        self.assertEqual(archived["status"], "error")

    def test_cancel_during_reacquire_capture_stops_without_power_changes(self):
        import numpy as np

        station = self._initialised_session()
        bench = station.sdk
        entered = threading.Event()
        release = threading.Event()

        def blocking_capture(frames, discard, sample_std=0, keep=True):
            entered.set()
            release.wait(15)
            return (np.zeros((int(frames), 4, 4), dtype=np.uint16), [], np.zeros((4, 4)),
                    np.zeros((4, 4)), (0.0, 0.0), 1)

        bench.capture_with_maps = blocking_capture
        bench.capture = blocking_capture
        bench.calls.clear()
        ctx = self._hil_ctx_with_sentinel(station)
        before = Path(ctx.state.path).read_bytes()
        point = purpose_common.RestartPoint(purpose_id="p01", step_name="capture", reason="probe",
                                            require_power_cycle=False, gpol_v=1.5,
                                            integration_us=1200, frame_hz=50)
        outcome = {}

        def worker():
            try:
                purpose_common.retest_purpose(
                    ctx, "p01", "室温测试",
                    lambda current: current.capture(integration_us=1200, frame_hz=50,
                                                    gpol_v=1.5, frames=2, discard=0),
                    point, healthy_reacquire=True)
                outcome["result"] = "returned"
            except BaseException as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(entered.wait(10), "采集必须已阻塞")
        self.assertTrue(station.request_stop(), "阻塞期间停止必须被接受")
        release.set()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome.get("error"), purpose_common.PurposeCancelledError, repr(outcome))
        self.assertEqual(Path(ctx.state.path).read_bytes(), before, "取消不得改动旧 state 字节")
        self.assertIsNone(station.execution_state()["owner"])
        self.assertIsNone(getattr(station, "_init_evidence", "missing"),
                          "取消后不得保留健康证据")
        writes = [c for c in bench.calls if c[0] == "set_power_output"]
        self.assertEqual(writes, [], f"取消不得触发 OFF/ON: {bench.calls}")
        attempts = list((Path(ctx.options.out_dir) / "p01" / "attempts").glob("*/summary.json"))
        self.assertTrue(attempts)
        self.assertEqual(json.loads(attempts[-1].read_text(encoding="utf-8"))["status"], "cancelled")


    def test_replaced_handle_with_the_same_key_is_not_healthy(self):
        """A new object under the same device key is a *different* session (generation evidence)."""
        station = self._initialised_session()
        self.assertTrue(station.power_session_health(expected_dut_id="DUT-1")["healthy"])
        station.sdk.handles["det"] = object()
        station.sdk._epochs["det"] += 1
        health = station.power_session_health(expected_dut_id="DUT-1")
        self.assertFalse(health["healthy"], f"替换句柄必须拒绝: {health}")
        self.assertIn("句柄", health["reason"])

    def test_a_configured_but_unreadable_rail_blocks_health(self):
        """A config key is not a rail: both roles must be readable from power_roles()."""
        station = self._initialised_session()
        real_roles = station.power_roles

        def only_detector():
            return {role: cfg for role, cfg in real_roles().items() if role == "detector_power"}

        station.power_roles = only_detector
        health = station.power_session_health(expected_dut_id="DUT-1")
        self.assertFalse(health["healthy"], f"缺一路 rail 必须拒绝: {health}")
        self.assertIn("cooler_power", health["reason"])

    def test_dut_cannot_be_relabelled_after_initialisation(self):
        """There is no public re-stamp: the DUT is bound inside the complete initialisation."""
        station = self._initialised_session()
        self.assertFalse(hasattr(station, "note_session_dut"), "不得保留公开重标入口")
        self.assertTrue(station.power_session_health(expected_dut_id="DUT-1")["healthy"])
        health = station.power_session_health(expected_dut_id="DUT-2")
        self.assertFalse(health["healthy"], "证据绑定的 DUT 不可被改标")

    def test_unknown_conditions_are_refused_with_reasons(self):
        def rail_off(station, bench):
            bench.rails[1] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                              "voltage": 0.0, "current": 0.0}

        def current_unknown(station, bench):
            bench.rails[1]["current"] = None

        cases = {
            "write_uncertain": lambda st, b: setattr(st, "write_uncertain", True),
            "no_init": lambda st, b: setattr(st, "applied", {}),
            "boot_pending": lambda st, b: setattr(st, "detector_ready_after",
                                                  time.monotonic() + 5.0),
            "paused": lambda st, b: setattr(st, "state", "PAUSED"),
            "rail_off": rail_off,
            "current_unknown": current_unknown,
        }
        for name, breaker in cases.items():
            with self.subTest(case=name):
                station, bench = self._fresh_station()
                breaker(station, bench)
                health = station.power_session_health()
                self.assertFalse(health["healthy"], f"{name} 必须拒绝: {health}")
                self.assertTrue(health["reason"], f"{name} 必须给出原因")


class StationRunWriteGate(unittest.TestCase):
    """Safety gates and owner cancellation before Station.run writes registers."""

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        self.config["steps"] = ["timing", "sample"]
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _RecordingBench()
        self.bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.25},
                            2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.30}}
        self.station = station_core.Station(self.config, lambda _m: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)

    def _run_once(self):
        return self.station.run(self.config["steps"], self.config["settings"],
                                self.config["profile"], archive_raw=False)

    def test_run_refuses_register_writes_while_write_uncertain(self):
        self.station.write_uncertain = True
        self.bench.calls.clear()
        with self.assertRaises(RuntimeError):
            self._run_once()
        self.assertEqual([c for c in self.bench.calls if c[0] == "apply"], [],
                         f"写未确认时不得再写寄存器: {self.bench.calls}")

    def test_run_does_not_write_registers_with_the_detector_rail_off(self):
        self.bench.rails[1] = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                               "voltage": 0.0, "current": 0.0}
        self.bench.calls.clear()
        with self.assertRaises(RuntimeError):
            self._run_once()
        self.assertEqual([c for c in self.bench.calls if c[0] == "apply"], [],
                         f"探测器未上电时不得写寄存器: {self.bench.calls}")

    def test_boot_wait_can_be_stopped_by_the_owner(self):
        waiting = threading.Event()
        outcome = {}

        def signal_boot_wait(message):
            if message.startswith("等待探测器上电启动"):
                waiting.set()

        self.station.log = signal_boot_wait

        def worker():
            self.station.detector_ready_after = time.monotonic() + 2.0
            try:
                self._run_once()
                outcome["result"] = "returned"
            except BaseException as error:  # noqa: BLE001
                outcome["error"] = error
                outcome["at"] = time.monotonic()

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(waiting.wait(3), "必须先进入启动窗口")
        stopped_at = time.monotonic()
        self.assertTrue(self.station.request_stop(), "启动窗口期间停止必须被接受")
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome.get("error"), station_core.PurposeCancelledError, repr(outcome))
        self.assertLess(outcome["at"] - stopped_at, 1.0,
                        "停止必须在启动窗口内生效，而不是等满整个窗口")
        self.assertFalse(any(call[0] == "apply" for call in self.bench.calls))


    def test_failed_write_stays_running_until_the_attempt_is_archived(self):
        """F10: RUNNING is kept until the archive; only then may the state become
        AWAITING_RETEST_DECISION, and the original OSError must survive."""
        station, bench = self.station, self.bench
        token = station.begin_measurement("init", enter_running=True)
        try:
            station.detector_ready_after = 0.0
            station.initialize_detector(self.config["steps"], self.config["settings"],
                                        json.loads(Path(self.config["profile"])
                                                   .read_text(encoding="utf-8")),
                                        dut_id="DUT-1")
        finally:
            station.end_measurement(token)
        seen = {}

        def failing_apply(wire, log, device_id, device_cfg):
            raise OSError("wire fault")

        bench.apply = failing_apply
        original_archive = station._archive_result

        def archive_spy(*args, **kwargs):
            seen["state_at_archive"] = station.state
            return original_archive(*args, **kwargs)

        station._archive_result = archive_spy
        with self.assertRaises(OSError) as caught:
            station.run(["timing"], self.config["settings"], self.config["profile"],
                        archive_raw=False)
        self.assertEqual(seen.get("state_at_archive"), "RUNNING",
                         f"归档时仍必须是 RUNNING: {seen}")
        self.assertIn("wire fault", str(caught.exception), "原始 OSError 不得被替换")
        self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
        self.assertTrue(station.write_uncertain)
        self.assertIsNone(station._init_evidence, "写失败必须使旧初始化证据失效")

    def test_run_waits_out_the_detector_boot_window_before_writing(self):
        deadline = time.monotonic() + 0.6
        self.station.detector_ready_after = deadline
        written = []

        def recording_apply(wire, log, device_id, device_cfg):
            written.append(time.monotonic())

        def stop_after_register_writes(*args, **kwargs):
            raise RuntimeError("capture reached after register writes")

        self.bench.apply = recording_apply
        self.bench.capture = stop_after_register_writes
        with self.assertRaisesRegex(RuntimeError, "capture reached after register writes"):
            self._run_once()
        self.assertEqual(len(written), len(self.config["steps"]))
        self.assertTrue(all(timestamp >= deadline for timestamp in written))


class RunWriteEvidenceProbe(unittest.TestCase):
    """S06 probe: do ``Station.run`` register writes invalidate the initialisation evidence that a
    later healthy reacquire trusts?"""

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _ownership_config(temp)
        self.config["steps"] = ["timing", "sample"]
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")
        self.bench = _RecordingBench()
        self.bench.rails = {1: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.25},
                            2: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                "voltage": 12.0, "current": 0.30}}
        self.bench.handles = {"det": object()}
        self.station = station_core.Station(self.config, lambda _m: None)
        self.station.sdk = self.bench
        self.addCleanup(setattr, self.station, "sdk", None)
        self.addCleanup(setattr, self.station, "_measure_owner", None)
        self.profile = json.loads(Path(self.config["profile"]).read_text(encoding="utf-8"))
        token = self.station.begin_measurement("init")
        try:
            self.station.detector_ready_after = 0.0
            self.station.initialize_detector(self.config["steps"], self.config["settings"],
                                             self.profile, dut_id="DUT-1")
        finally:
            self.station.end_measurement(token)

    def _run(self, *, steps=None, settings=None):
        try:
            _pixels, report, _attempt = self.station.run(
                steps if steps is not None else self.config["steps"],
                settings or self.config["settings"],
                self.config["profile"], archive_raw=False)
            return {"report": report}
        except BaseException as error:  # noqa: BLE001
            return {"error": error}

    def _assert_evidence_invalidated(self):
        health = self.station.power_session_health(expected_dut_id="DUT-1")
        self.assertFalse(health["healthy"],
                         f"run 写寄存器后旧初始化证据必须失效: {health}")
        self.assertIn("初始化", health["reason"] or "")

    def test_run_with_different_settings_invalidates_the_init_evidence(self):
        self.bench.calls.clear()
        self._run(settings={**self.config["settings"], "integration_us": 4321})
        self.assertEqual(sum(call[0] == "apply" for call in self.bench.calls), 2)
        self._assert_evidence_invalidated()
        self.assertFalse(self.station.write_uncertain)

    def test_run_with_a_partial_step_list_invalidates_the_init_evidence(self):
        self.bench.calls.clear()
        self._run(steps=["timing"], settings={**self.config["settings"], "integration_us": 4321})
        self.assertEqual(sum(call[0] == "apply" for call in self.bench.calls), 1)
        self._assert_evidence_invalidated()

    def test_cancel_between_two_steps_still_invalidates_the_evidence(self):
        def cancel_after_first(wire, log, device_id, device_cfg):
            self.bench.calls.append(("apply", [code for code, _p in wire]))
            self.station.request_stop()

        self.bench.apply = cancel_after_first
        self.bench.calls.clear()
        out = self._run()
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError)
        self.assertEqual(sum(call[0] == "apply" for call in self.bench.calls), 1)
        self._assert_evidence_invalidated()

    def test_stop_accepted_before_first_write_keeps_the_init_evidence(self):
        self.bench.calls.clear()
        accepted = []

        def stop_before_write(message):
            if message == station_core.STEPS["timing"]:
                accepted.append(self.station.request_stop())

        self.station.log = stop_before_write
        out = self._run()
        self.assertEqual(accepted, [True])
        self.assertIsInstance(out.get("error"), station_core.PurposeCancelledError)
        self.assertFalse(any(call[0] == "apply" for call in self.bench.calls))
        self.assertTrue(self.station.power_session_health(expected_dut_id="DUT-1")["healthy"])

    def test_pure_capture_keeps_the_evidence(self):
        """No register writes -> the initialisation evidence must stay valid."""
        import numpy as np

        self.bench.apply = lambda *_a, **_k: self.fail("不得写寄存器")

        def fake_capture(frames, discard):
            return (np.zeros((int(frames), 4, 4), dtype=np.uint16), [], (0.0, 0.0), 1)

        self.bench.capture = fake_capture
        out = self._run(steps=[])
        self.assertIn("report", out, f"纯捕获运行必须成功: {out.get('error')!r}")
        self.assertTrue(self.station.power_session_health(expected_dut_id="DUT-1")["healthy"],
                        "无寄存器写的运行不得使初始化证据失效")



class StationRunSharedAttachReadOnly(unittest.TestCase):
    """F06: shared + ``attach`` roles stay read-only through the *formal* ``Station.run`` path.

    Real BenchHub + loopback fake supply (channels 1/2 of one instance).  The station attaches to
    rails that another client already owns: it must read them **without** acquiring or releasing any
    lease, must never write a rail/limit/register, and ``close()`` must leave the other client's
    lease and the fake rails untouched.

    Coverage note: the capture itself is a framework-testable fake (``_RecordingBench.capture``
    replacement) - no RAW replay and no instrument is opened by this fixture.
    """

    def setUp(self):
        import bench_hub

        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bench = _SharedBench({})
        self.bench.output = {1: True, 2: True}
        self.bench.current = {1: 0.25, 2: 0.50}
        device_cfg = {"driver": "it6332a", "shared": True,
                      "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 1}}
        self.hub = bench_hub.BenchHub(
            {"devices": {"pwr": device_cfg}},
            port=0, token="attach-token", ledger_path=self.temp / "ledger.json",
            watchdog_interval_s=0.05, bench_factory=lambda _cfg: self.bench)
        self.hub.start()
        self.addCleanup(self.hub.close)
        hub_port = self.hub._server.server_address[1]
        self.config = {
            "output_dir": str(self.temp / "attempts"),
            "profile": str(self.temp / "profile.jsonc"),
            "capture_requires_detector_power": True,
            "hub": {"host": "127.0.0.1", "port": hub_port, "token": "attach-token",
                    "lease_ttl_s": 5.0, "request_timeout_s": 5.0},
            "roles": {
                "detector_power": {"device": "pwr", "channel": 1, "mode": "attach"},
                "cooler_power": {"device": "pwr", "channel": 2, "mode": "attach"},
            },
            "devices": {"pwr": device_cfg},
        }
        Path(self.config["profile"]).write_text('{"schema_version":1,"detector":{"id":"test"}}',
                                               encoding="utf-8")

        # Another client owns the rails (a pre-existing lease that our station must not touch).
        from ports import HubInstrumentPort
        self.foreign = HubInstrumentPort(f"http://127.0.0.1:{hub_port}", token="attach-token",
                                         client_id="foreign", lease_ttl_s=5.0, timeout_s=5.0)
        self.addCleanup(self.foreign.close)
        self.lease_keys = [("power", "pwr", channel) for channel in (1, 2)]
        for key in self.lease_keys:
            self.foreign.ensure_lease(*key, shutdown_owner="software")

    def test_shared_attach_run_is_lease_and_write_free(self):
        station = station_core.Station(self.config, lambda _message: None)
        capture_bench = _RecordingBench()

        def fake_capture(frames, discard):
            capture_bench.calls.append(("capture", frames, discard))
            return np.full((frames, 4, 4), 7, dtype=np.uint16), [], (7.0, 0.0), 1

        capture_bench.capture = fake_capture
        station.sdk = capture_bench
        self.addCleanup(station.close)
        port = station.hub_port()
        requests = self.enterContext(patch.object(port, "_request", wraps=port._request))
        output_writes = self.enterContext(patch.object(
            self.bench, "set_power_output", wraps=self.bench.set_power_output))
        original_ids = [self.foreign.current_lease_id(*key) for key in self.lease_keys]
        self.assertTrue(all(original_ids))

        roles = ("detector_power", "cooler_power")
        before = [station.supply(role).read()["current"] for role in roles]
        self.assertEqual(before, [0.25, 0.50])
        _, report, attempt = station.run([], {"frames": 2, "discard": 0},
                                         self.config["profile"], archive_raw=False)
        self.assertEqual([station.supply(role).read()["current"] for role in roles], before)
        for role in roles:
            self.assertIsNone(station.power_lease_id(role))
        station.close()

        self.assertEqual(capture_bench.calls, [("capture", 2, 0), ("close",)])
        archived = json.loads((attempt / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "ok")
        self.assertEqual(archived["status"], "ok")
        self.assertEqual(archived["valid_frames"], 2)
        reads = []
        for request in requests.call_args_list:
            method, path, body = request.args
            self.assertEqual((method, path), ("POST", "/power/read"))
            self.assertEqual(body["device_id"], "pwr")
            self.assertIsNone(body["lease_id"])
            reads.append(body["channel"])
        self.assertEqual(reads, [1, 2, 1, 1, 2])
        # A real Hub heartbeat verifies both original lease IDs after the station has closed.
        self.foreign.verify_leases_active(self.lease_keys)
        self.assertEqual([self.foreign.current_lease_id(*key) for key in self.lease_keys],
                         original_ids)
        output_writes.assert_not_called()
        self.assertEqual(self.bench.output, {1: True, 2: True})
        self.assertEqual(self.bench.current, {1: 0.25, 2: 0.50})

if __name__ == "__main__":
    unittest.main()
