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
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

import app  # noqa: E402
import gui  # noqa: E402
import station_core  # noqa: E402
from config_loader import load_station  # noqa: E402
from purposes import common as purpose_common  # noqa: E402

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
        self.assertEqual(saved["manual_review"]["decision"], "pass")
        self.assertEqual(saved["manual_review"]["operator"], "操作员 A")
        self.assertEqual(len(saved["manual_review_history"]), 1)
        self.assertIn("pass", self.window.review_status.text())
        self.assertFalse(summary_path.with_name("summary.json.tmp").exists())

    def test_empty_review_path_is_refused_without_touching_disk(self):
        self.window.review_summary.setText("")
        with patch.object(gui.W.QMessageBox, "warning") as warn:
            self.window.submit_manual_review()
        self.assertTrue(warn.called)
        self.assertIsNone(self.window.future)


if __name__ == "__main__":
    unittest.main()
