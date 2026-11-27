"""Verify role-based power binding, shared physical devices, and Qt button wiring."""
import copy
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import DEFAULT_STATION, Station, W, Window, load_station
from bench import Bench
from powers import PowerRoleBinding

SIM_DIR = Path(__file__).resolve().parents[3] / "dll_frame" / "simulators"
sys.path.insert(0, str(SIM_DIR))
from ir_sim_devices import Blackbody  # noqa: E402


class PowerButtons(unittest.TestCase):
    def test_each_button_targets_its_own_role(self):
        app = W.QApplication.instance() or W.QApplication([])
        config = load_station(DEFAULT_STATION)
        window = Window(config)
        try:
            requests = []
            window.station.output = lambda key, enabled: requests.append((key, enabled))
            window.submit = lambda command, _result: command()
            with patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.StandardButton.Yes) as confirm:
                for button in window.controls[:4]:
                    button.click()
            self.assertEqual(requests, [
                ("detector_power", True), ("detector_power", False),
                ("cooler_power", True), ("cooler_power", False),
            ])
            det_label = config["power_roles"]["detector_power"]["label"]
            cool_label = config["power_roles"]["cooler_power"]["label"]
            self.assertEqual([call.args[2] for call in confirm.call_args_list], [
                f"开启 {det_label}输出？", f"关闭 {det_label}输出？",
                f"开启 {cool_label}输出？", f"关闭 {cool_label}输出？",
            ])
        finally:
            window.close()
            app.processEvents()


class DetectorPowerSession(unittest.TestCase):
    def test_detector_power_role_releases_detector_regardless_of_driver(self):
        actions = []
        station = Station({}, lambda _message: None)
        station.sdk = SimpleNamespace(
            close_camera=lambda: actions.append("camera"),
            close_detector=lambda: actions.append("detector"),
        )
        station.applied["voltage"] = "acknowledged"
        station.pending_discard = 12
        station.supply = lambda key: SimpleNamespace(
            set_output=lambda enabled: actions.append((key, enabled)),
        )

        station.output("cooler_power", False)
        self.assertEqual(actions, [("cooler_power", False)])
        self.assertIn("voltage", station.applied)

        station.output("detector_power", False)
        self.assertEqual(actions[1:], ["camera", "detector", ("detector_power", False)])
        self.assertEqual(station.applied, {})
        self.assertEqual(station.pending_discard, 0)

    def test_shared_it6332a_two_channels_single_open_and_close(self):
        opens = []
        reads = []
        closes = []

        class FakeBench:
            def __init__(self):
                self.power_handles = {}

            def read_power(self, device_id, device_cfg, channel):
                if device_id not in self.power_handles:
                    opens.append((device_id, device_cfg["driver"]))
                    self.power_handles[device_id] = 100 + len(self.power_handles)
                reads.append((self.power_handles[device_id], channel))
                return {
                    "enabled": True,
                    "set_voltage": 12.0,
                    "set_current": 2.0,
                    "voltage": 12.0,
                    "current": 0.25 * channel,
                }

            def close(self):
                for dev_id, handle in list(self.power_handles.items()):
                    closes.append((dev_id, handle))
                    del self.power_handles[dev_id]

        fake_bench = FakeBench()
        config = {
            "power_devices": {"it_main": {"driver": "it6332a", "port": "COM9"}},
            "power_roles": {
                "detector_power": {"device": "it_main", "channel": 1},
                "cooler_power": {"device": "it_main", "channel": 2},
            },
        }
        station = Station(config, lambda _message: None)
        station.sdk = fake_bench
        tel = station.telemetry()
        self.assertEqual(len(opens), 1)
        self.assertEqual(reads, [(100, 1), (100, 2)])
        self.assertEqual(tel["detector_power"]["channel"], 1)
        self.assertEqual(tel["cooler_power"]["channel"], 2)
        station.close()
        self.assertEqual(closes, [("it_main", 100)])

    def test_duplicate_device_channel_rejected_by_load_station(self):
        raw = json.loads(Path(DEFAULT_STATION).read_text(encoding="utf-8-sig"))
        bad = copy.deepcopy(raw)
        bad["power_roles"]["cooler_power"]["device"] = "dp100_main"
        bad["power_roles"]["cooler_power"]["channel"] = 1
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "station.json"
            p.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "重复绑定"):
                load_station(p)


class Step3StateAndDiagnostics(unittest.TestCase):
    def _base_config(self, tmp_dir):
        base = load_station(DEFAULT_STATION)
        base["output_dir"] = str(Path(tmp_dir) / "runs")
        base["raw_source"] = str(Path(__file__).resolve().parents[3] / "dll_frame" / "examples" / "data" / "tc002a_640")
        base["allow_simulated_capture"] = True
        base["detector_boot_wait_sec"] = 0
        return base

    def test_precheck_failure_still_creates_attempt_and_result_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                read_power=lambda *_a: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 0.0, "current": 0.0},
                close_camera=lambda: None,
                close_detector=lambda: None,
                close=lambda: None,
            )
            with self.assertRaisesRegex(RuntimeError, "detector_power 输出未开启"):
                station.run(["sample"], cfg["settings"], cfg["profile"], point_id="A")
            runs = list((Path(tmp) / "runs").iterdir())
            self.assertEqual(len(runs), 1)
            result = json.loads((runs[0] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["failure_category"], "power_precheck")
            self.assertEqual(result["valid_frames"], 0)
            self.assertEqual(result["point_id"], "A")

    def test_stale_and_failed_read_preserves_last_observation(self):
        calls = [0]

        class FakeSdk:
            def read_power(self, _dev, _cfg, _ch):
                calls[0] += 1
                if calls[0] == 1:
                    return {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                            "voltage": 11.99, "current": 0.28}
                raise TimeoutError("DP100 read timeout")

        binding = PowerRoleBinding(
            lambda: FakeSdk(),
            "detector_power",
            {"device": "dp100_main", "channel": 1, "stale_ms": 5000},
            {"driver": "external-power"},
        )
        first = binding.read()
        self.assertEqual(first["voltage"], 11.99)
        self.assertTrue(binding.observation.is_fresh())

        with self.assertRaises(TimeoutError):
            binding.read()
        obs = binding.observation.to_dict()
        self.assertEqual(obs["status"], "unknown")
        self.assertFalse(obs["valid_for_decision"])
        self.assertEqual(obs["last_reading"]["voltage"], 11.99)
        self.assertIsNotNone(obs["last_ok_utc"])
        self.assertIn("DP100 read timeout", obs["last_error"])

    def test_uncertain_register_write_enters_awaiting_decision_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            apply_calls = [0]

            class FakeSdk:
                def read_power(self, *_a):
                    return {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                            "voltage": 12.0, "current": 0.25}

                def apply(self, *_a):
                    apply_calls[0] += 1
                    raise TimeoutError("COM5 write timeout")

                def close(self):
                    pass

            station = Station(cfg, lambda _m: None)
            station.sdk = FakeSdk()
            with self.assertRaises(TimeoutError):
                station.run(["sample"], cfg["settings"], cfg["profile"], point_id="A")
            self.assertEqual(apply_calls[0], 1)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            self.assertTrue(station.write_uncertain)

            # Subsequent run without clearing write_uncertain must be rejected before hardware I/O.
            with self.assertRaisesRegex(RuntimeError, "状态未知"):
                station.run(["sample"], cfg["settings"], cfg["profile"], point_id="A")
            self.assertEqual(apply_calls[0], 1)

            # Explicit acknowledge_uncertain=True allows full re-initialization without power cycle.
            station.sdk.apply = lambda *_a: None
            station.sdk.capture = lambda count, discard: (
                __import__("numpy").zeros((count, 2, 2), dtype=__import__("numpy").uint16),
                [], (0.0, 0.0), 123456789,
            )
            station.sdk.camera = SimpleNamespace(valid_bits=16)
            _, ok_rep, _ = station.run(
                ["sample"], {**cfg["settings"], "frames": 2, "discard": 0},
                cfg["profile"], point_id="A", acknowledge_uncertain=True,
            )
            self.assertEqual(ok_rep["status"], "ok")
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")

    def test_power_on_commands_not_incremented_on_precheck_failure(self):
        class FakeSdk:
            def read_power(self, *_a):
                return {"enabled": False, "set_voltage": 5.0, "set_current": 1.0,
                        "voltage": 0.0, "current": 0.0}

        binding = PowerRoleBinding(
            lambda: FakeSdk(),
            "detector_power",
            {"device": "dp100_main", "channel": 1, "expected_voltage_v": 12.0, "expected_current_a": 2.0},
            {"driver": "external-power"},
        )
        with self.assertRaisesRegex(RuntimeError, "12.00 V"):
            binding.set_output(True)
        self.assertEqual(binding.power_on_commands, 0)

    def test_boolean_channel_rejected_by_load_station(self):
        raw = json.loads(Path(DEFAULT_STATION).read_text(encoding="utf-8-sig"))
        bad = copy.deepcopy(raw)
        bad["power_roles"]["cooler_power"]["channel"] = True
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "station.json"
            p.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "channel"):
                load_station(p)

    def test_capture_retries_once_on_transient_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            cfg["settings"] = {**cfg["settings"], "frames": 2, "discard": 0}
            real_bench = Bench(cfg)
            cap_calls = [0]
            orig_capture = real_bench.capture

            def flaky_capture(count, discard):
                cap_calls[0] += 1
                if cap_calls[0] == 1:
                    raise RuntimeError("transient FX3 timeout")
                return orig_capture(count, discard)

            real_bench.capture = flaky_capture
            real_bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                                "set_current": 2.0, "voltage": 12.0, "current": 0.25}
            real_bench.apply = lambda *_a: None

            station = Station(cfg, lambda _m: None)
            station.sdk = real_bench
            try:
                _, report, attempt = station.run(["sample"], cfg["settings"], cfg["profile"], point_id="A")
                self.assertEqual(cap_calls[0], 2)
                self.assertEqual(report["status"], "ok")
                self.assertEqual(report["valid_frames"], 2)
                self.assertTrue((attempt / "frames.raw").is_file())
            finally:
                station.close()

    def test_simulated_blackbody_out_of_tolerance_blocks_capture_and_restabilize_orders_first_frame(self):
        bb = Blackbody(tcp=True, temperature=20.0, stable=False)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        stop = threading.Event()

        def serve():
            srv.settimeout(0.1)
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(0.1)
                    buf = b""
                    while not stop.is_set():
                        try:
                            chunk = conn.recv(4096)
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf += chunk
                        while b"\r" in buf:
                            req, buf = buf.split(b"\r", 1)
                            reply = bb.handle(req)
                            if reply:
                                conn.sendall(reply)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = self._base_config(tmp)
                cfg["settings"] = {**cfg["settings"], "frames": 2, "discard": 0}
                cfg["blackbody"] = {"host": "127.0.0.1", "tcp_port": port, "source": "simulated"}
                real_bench = Bench(cfg)
                real_bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                                    "set_current": 2.0, "voltage": 12.0, "current": 0.25}
                real_bench.apply = lambda *_a: None
                station = Station(cfg, lambda _m: None)
                station.sdk = real_bench
                try:
                    # 1. Unstable blackbody must fail before opening capture.
                    with self.assertRaises(RuntimeError):
                        station.run(
                            ["sample"], cfg["settings"], cfg["profile"],
                            blackbody_target={"target_c": 20.0, "tolerance_c": 0.1,
                                              "stable_window_ms": 200, "timeout_ms": 400,
                                              "require_device_stable": True},
                        )
                    self.assertIsNone(real_bench.camera)
                    runs = sorted((Path(tmp) / "runs").iterdir())
                    r1 = json.loads((runs[-1] / "result.json").read_text(encoding="utf-8"))
                    self.assertEqual(r1["failure_category"], "blackbody_unstable")
                    self.assertEqual(r1["valid_frames"], 0)

                    # 2. Out-of-tolerance then re-stabilize: first frame must be after new stable window.
                    bb.stable = True
                    bb.actual = 25.0  # out of tolerance for 20.0 +/- 0.1

                    def recover():
                        time.sleep(0.35)
                        bb.actual = 20.0

                    rt = threading.Thread(target=recover, daemon=True)
                    rt.start()
                    _, r2, _ = station.run(
                        ["sample"], cfg["settings"], cfg["profile"],
                        blackbody_target={"target_c": 20.0, "tolerance_c": 0.1,
                                          "stable_window_ms": 250, "timeout_ms": 2000,
                                          "require_device_stable": True},
                    )
                    rt.join(2)
                    self.assertEqual(r2["status"], "ok")
                    self.assertEqual(r2["blackbody"]["source"], "simulated")
                    self.assertGreaterEqual(
                        r2["capture_started_mono_ns"],
                        r2["blackbody"]["stabilized_mono_ns"],
                    )
                finally:
                    station.close()
        finally:
            stop.set()
            srv.close()
            t.join(2)

    def test_power_preserving_retest_a_b_a_zero_power_off_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            cfg["settings"] = {**cfg["settings"], "frames": 2, "discard": 0}
            real_bench = Bench(cfg)
            real_bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                                "set_current": 2.0, "voltage": 12.0, "current": 0.25}
            real_bench.set_power_output = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                                      "set_current": 2.0, "voltage": 12.0, "current": 0.25}
            applied_timings = []
            real_bench.apply = lambda frames, _ev: applied_timings.append(frames)
            station = Station(cfg, lambda _m: None)
            station.sdk = real_bench
            try:
                archives = []
                for idx, (pt, integ) in enumerate([("A", 1000), ("B", 5000), ("A", 1000)], 1):
                    s = {**cfg["settings"], "integration_us": integ}
                    _, rep, att = station.run(["timing"], s, cfg["profile"], point_id=pt, run_id="aba-test")
                    self.assertEqual(rep["status"], "ok")
                    self.assertEqual(rep["attempt_index"], idx)
                    self.assertEqual(rep["power_commands"]["detector_power"]["off_commands"], 0)
                    self.assertEqual(rep["power_commands"]["cooler_power"]["off_commands"], 0)
                    archives.append(att)
                self.assertEqual(len(set(archives)), 3)
                self.assertEqual(len(applied_timings), 3)
            finally:
                station.close()
