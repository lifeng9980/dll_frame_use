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

from app import DEFAULT_STATION, Station, W, Window, load_station, normalize_station_config
from bench import Bench, sdk_connection_payload
import hil_accept_step4
from hil_accept_step4 import build_native_cli_station, run_case_a_it6332a_cli
from powers import PowerRoleBinding

SDK_ROOT = Path(os.environ.get("IR_SDK_ROOT") or (Path(__file__).resolve().parents[3] / "dll_frame"))
SDK_BIN_DIR = Path(os.environ.get("IR_SDK_BIN_DIR") or (SDK_ROOT / "实验" / "build-release" / "bin"))
RAW_SOURCE_DIR = Path(os.environ.get("IR_RAW_SOURCE_DIR") or (SDK_ROOT / "examples" / "data" / "tc002a_640"))
SIM_DIR = Path(os.environ.get("IR_SIM_DIR") or (SDK_ROOT / "simulators"))
if str(SIM_DIR) not in sys.path:
    sys.path.insert(0, str(SIM_DIR))
from ir_sim_devices import Blackbody, Dmm6500, It6332a, Udp6730  # noqa: E402


def _ensure_raw_source(tmp_dir):
    if RAW_SOURCE_DIR.is_dir():
        return RAW_SOURCE_DIR
    import csv
    import numpy as np
    raw_dir = Path(tmp_dir) / "raw_replay"
    raw_dir.mkdir(exist_ok=True)
    frames = np.arange(8 * 4 * 4, dtype="<u2").reshape(8, 4, 4)
    frames.tofile(raw_dir / "frames.raw")
    with (raw_dir / "frames.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                    "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
        for i in range(8):
            w.writerow([i, 4, 4, 8, "RAW16_LE", 16, "little", i + 1, (i + 1) * 20_000_000, 1, 0])
    return raw_dir


def _ensure_profile(tmp_dir, default_profile):
    env_profile = os.environ.get("IR_DETECTOR_PROFILE")
    if env_profile and Path(env_profile).is_file():
        return env_profile
    if Path(default_profile).is_file():
        return default_profile
    profile_path = Path(tmp_dir) / "detector.jsonc"
    profile_path.write_text(json.dumps({
        "schema_version": 1,
        "detector": "TC002A-TEST",
        "voltage_config": {
            "fine": [3.6, 3.3, 5.0, 3.3],
            "normal": [1.5, 1.5, 1.5, 3.3],
            "bias": [2.75, 1.0, 3.3, 3.6, 0, 0, 0, 0, 2.0, 1.92, 1.92],
        },
        "config_data": {
            "command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
            "fields": [{"id": "size", "start_bit": 3, "bit_length": 2, "value": "11"}],
        },
    }), encoding="utf-8")
    return str(profile_path)


def _serve_lines(handler, delimiter=b"\n"):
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
                    while delimiter in buf:
                        req, buf = buf.split(delimiter, 1)
                        reply = handler(req)
                        if reply:
                            conn.sendall(reply)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return srv, port, stop, thread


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
            det_label = config["roles"]["detector_power"]["label"]
            cool_label = config["roles"]["cooler_power"]["label"]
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
            close_detector=lambda *_a: actions.append("detector"),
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
        config = normalize_station_config({
            "devices": {"it_main": {"driver": "it6332a", "connection": {"type": "serial", "port": "COM9"}}},
            "roles": {
                "detector_power": {"device": "it_main", "channel": 1},
                "cooler_power": {"device": "it_main", "channel": 2},
            },
            "steps": ["voltage"],
        })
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

    def test_legacy_normalization_and_blackbody_recognition(self):
        cfg = load_station(DEFAULT_STATION)
        self.assertIn("devices", cfg)
        self.assertIn("roles", cfg)
        self.assertNotIn("power_devices", cfg)
        self.assertNotIn("power_roles", cfg)
        self.assertEqual(cfg["devices"]["dp100_main"]["connection"]["type"], "external")
        self.assertEqual(cfg["devices"]["udp6730_main"]["connection"]["type"], "serial")
        self.assertEqual(cfg["devices"]["dmm_main"]["driver"], "dmm6500")
        self.assertEqual(cfg["devices"]["dmm_main"]["connection"]["type"], "visa")
        self.assertEqual(cfg["devices"]["detector_main"]["driver"], "detector-serial")

        raw = json.loads(Path(DEFAULT_STATION).read_text(encoding="utf-8-sig"))
        raw_tcp_bb = copy.deepcopy(raw)
        raw_tcp_bb["blackbody"] = {"host": "127.0.0.1", "tcp_port": 2101}
        norm_tcp = normalize_station_config(raw_tcp_bb)
        self.assertEqual(norm_tcp["devices"]["blackbody_main"]["driver"], "pcn7-lt")
        self.assertEqual(norm_tcp["devices"]["blackbody_main"]["connection"]["type"], "tcp")

        raw_ser_bb = copy.deepcopy(raw)
        raw_ser_bb["blackbody"] = {"port": "COM7"}
        norm_ser = normalize_station_config(raw_ser_bb)
        self.assertEqual(norm_ser["devices"]["blackbody_main"]["driver"], "dcn1000")
        self.assertEqual(norm_ser["devices"]["blackbody_main"]["connection"]["type"], "serial")
        self.assertNotIn("source", sdk_connection_payload(norm_ser["devices"]["blackbody_main"]))
        self.assertNotIn("type", sdk_connection_payload(norm_ser["devices"]["blackbody_main"]))

        # Legacy blackbody source metadata preserved as simulated/real without polluting connection payload
        raw_sim_bb = copy.deepcopy(raw)
        raw_sim_bb["blackbody"] = {"host": "127.0.0.1", "tcp_port": 2101, "source": "simulated"}
        norm_sim = normalize_station_config(raw_sim_bb)
        self.assertEqual(norm_sim["devices"]["blackbody_main"]["source"], "simulated")
        self.assertNotIn("source", norm_sim["devices"]["blackbody_main"]["connection"])

        # Auto-generated IDs must not overwrite legacy power_devices with the same name
        raw_collision = copy.deepcopy(raw)
        raw_collision["power_devices"]["dmm_main"] = raw_collision["power_devices"].pop("udp6730_main")
        raw_collision["power_roles"]["cooler_power"]["device"] = "dmm_main"
        norm_col = normalize_station_config(raw_collision)
        self.assertEqual(norm_col["devices"]["dmm_main"]["driver"], "udp6730")
        dmm_dev_id = norm_col["roles"]["dmm"]["device"]
        self.assertNotEqual(dmm_dev_id, "dmm_main")
        self.assertEqual(norm_col["devices"][dmm_dev_id]["driver"], "dmm6500")

        # Legacy custom power role names (e.g. aux_heater) without *_power suffix must remain valid
        raw_aux = copy.deepcopy(raw)
        raw_aux["power_devices"]["aux_it"] = {"driver": "it6332a", "port": "COM9"}
        raw_aux["power_roles"]["aux_heater"] = {"device": "aux_it", "channel": 1}
        norm_aux = normalize_station_config(raw_aux)
        self.assertIn("aux_heater", Station(norm_aux, lambda _m: None).power_roles())

        raw_aux_dup = copy.deepcopy(raw_aux)
        raw_aux_dup["power_roles"]["aux_heater"] = {"device": "dp100_main", "channel": 1}
        with self.assertRaisesRegex(ValueError, "重复绑定"):
            normalize_station_config(raw_aux_dup)

    def test_unified_example_and_role_prechecks(self):
        example_path = Path(DEFAULT_STATION).parent / "station.example.json"
        cfg = load_station(example_path)
        self.assertEqual(cfg["devices"]["it6332a_main"]["driver"], "it6332a")
        self.assertEqual(cfg["devices"]["it6332a_main"]["connection"]["type"], "visa")
        self.assertEqual(cfg["roles"]["detector_power"]["channel"], 1)
        self.assertEqual(cfg["roles"]["cooler_power"]["channel"], 2)

        raw = json.loads(example_path.read_text(encoding="utf-8-sig"))

        bad_ref = copy.deepcopy(raw)
        bad_ref["roles"]["dmm"]["device"] = "missing_dev"
        with self.assertRaisesRegex(ValueError, "未定义的设备"):
            normalize_station_config(bad_ref)

        bad_power_type = copy.deepcopy(raw)
        bad_power_type["roles"]["detector_power"]["device"] = "dmm_main"
        with self.assertRaisesRegex(ValueError, "非电源设备"):
            normalize_station_config(bad_power_type)

        bad_dmm_type = copy.deepcopy(raw)
        bad_dmm_type["roles"]["dmm"]["device"] = "it6332a_main"
        with self.assertRaisesRegex(ValueError, "不兼容设备"):
            normalize_station_config(bad_dmm_type)

        bad_dmm_ch = copy.deepcopy(raw)
        bad_dmm_ch["roles"]["dmm"]["channel"] = 1
        with self.assertRaisesRegex(ValueError, "不应包含 channel"):
            normalize_station_config(bad_dmm_ch)

        bad_conn_type = copy.deepcopy(raw)
        bad_conn_type["devices"]["udp_bad"] = {
            "driver": "udp6730",
            "connection": {"type": "visa", "visa_resource": "USB0::BAD::INSTR"},
        }
        with self.assertRaisesRegex(ValueError, "connection.type"):
            normalize_station_config(bad_conn_type)

        bad_dup_ch = copy.deepcopy(raw)
        bad_dup_ch["roles"]["cooler_power"]["channel"] = 1
        with self.assertRaisesRegex(ValueError, "重复绑定"):
            normalize_station_config(bad_dup_ch)

        bad_missing_steps = copy.deepcopy(raw)
        del bad_missing_steps["steps"]
        with self.assertRaisesRegex(ValueError, "steps"):
            normalize_station_config(bad_missing_steps)

        bad_dcn_tcp = copy.deepcopy(raw)
        bad_dcn_tcp["devices"]["blackbody_main"] = {
            "driver": "dcn1000",
            "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 2101},
        }
        with self.assertRaisesRegex(ValueError, "connection.type"):
            normalize_station_config(bad_dcn_tcp)

        bad_serial_with_visa = copy.deepcopy(raw)
        bad_serial_with_visa["devices"]["detector_main"]["connection"]["visa_resource"] = "USB0::BAD::INSTR"
        with self.assertRaisesRegex(ValueError, "不兼容字段"):
            normalize_station_config(bad_serial_with_visa)

        bad_visa_with_port = copy.deepcopy(raw)
        bad_visa_with_port["devices"]["dmm_main"]["connection"]["port"] = "COM3"
        with self.assertRaisesRegex(ValueError, "不兼容字段"):
            normalize_station_config(bad_visa_with_port)

        bad_dmm_with_head = copy.deepcopy(raw)
        bad_dmm_with_head["devices"]["dmm_main"]["connection"] = {
            "type": "tcp",
            "host": "127.0.0.1",
            "head": 0,
        }
        with self.assertRaisesRegex(ValueError, "不兼容字段"):
            normalize_station_config(bad_dmm_with_head)


class Step3StateAndDiagnostics(unittest.TestCase):
    def _base_config(self, tmp_dir):
        base = load_station(DEFAULT_STATION)
        base["sdk_dir"] = str(SDK_BIN_DIR)
        base["output_dir"] = str(Path(tmp_dir) / "runs")
        base["raw_source"] = str(_ensure_raw_source(tmp_dir))
        base["profile"] = _ensure_profile(tmp_dir, base["profile"])
        base["allow_simulated_capture"] = True
        base["detector_boot_wait_sec"] = 0
        return base

    def test_precheck_failure_still_creates_attempt_and_result_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not (SDK_BIN_DIR / "IR_station.dll").is_file():
                self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                read_power=lambda *_a: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 0.0, "current": 0.0},
                close_camera=lambda: None,
                close_detector=lambda *_a: None,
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
            if not (SDK_BIN_DIR / "IR_station.dll").is_file():
                self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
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

            def report_for(index):
                reports = [json.loads(path.read_text(encoding="utf-8"))
                           for path in (Path(tmp) / "runs").glob("*/result.json")]
                return next(item for item in reports if item["attempt_index"] == index)

            with self.assertRaises(TimeoutError):
                station.run(["sample"], cfg["settings"], cfg["profile"], point_id="A")
            self.assertEqual(apply_calls[0], 1)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            self.assertTrue(station.write_uncertain)

            # Subsequent run without clearing write_uncertain must be rejected before hardware I/O.
            with self.assertRaisesRegex(RuntimeError, "状态未知"):
                station.run(["sample"], cfg["settings"], cfg["profile"], point_id="A")
            self.assertEqual(apply_calls[0], 1)

            # Partial initialisation cannot acknowledge the uncertain state: fail-closed keeps the flag,
            # records the category and never touches the detector.
            with self.assertRaisesRegex(RuntimeError, "完整初始化步骤恢复"):
                station.run(["sample"], {**cfg["settings"], "frames": 2, "discard": 0},
                            cfg["profile"], point_id="A", acknowledge_uncertain=True)
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            self.assertEqual(apply_calls[0], 1)
            partial_report = report_for(3)
            self.assertEqual(partial_report["failure_category"],
                             "write_uncertain_incomplete_recovery")
            self.assertTrue(partial_report["write_uncertain"])
            self.assertEqual(partial_report["recovery_steps"]["provided"], ["sample"])
            self.assertIn("voltage", partial_report["recovery_steps"]["missing"])

            # Explicit acknowledge_uncertain=True with the complete step set re-initialises
            # every register without a power cycle and only then clears write_uncertain.
            station.sdk.apply = lambda *_a: None
            station.sdk.capture = lambda count, discard: (
                __import__("numpy").zeros((count, 2, 2), dtype=__import__("numpy").uint16),
                [], (0.0, 0.0), 123456789,
            )
            station.sdk.camera = SimpleNamespace(valid_bits=16)
            _, ok_rep, _ = station.run(
                list(cfg["steps"]), {**cfg["settings"], "frames": 2, "discard": 0},
                cfg["profile"], point_id="A", acknowledge_uncertain=True,
            )
            self.assertEqual(ok_rep["status"], "ok")
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")
            ok_result = report_for(4)
            self.assertEqual(ok_result["failure_category"], None)
            self.assertEqual(ok_result["recovery_steps"]["missing"], [])
            for field in ("sdk_station_version", "sdk_analysis_version", "station_config_hash",
                          "detector_profile_hash", "statistics_mode"):
                self.assertTrue(ok_result.get(field), f"result.json 缺少可追溯字段 {field}")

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
            if not (SDK_BIN_DIR / "IR_station.dll").is_file():
                self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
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
                cfg["devices"]["blackbody_main"] = {
                    "driver": "pcn7-lt",
                    "source": "simulated",
                    "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": port},
                }
                cfg["roles"]["blackbody"] = {"device": "blackbody_main"}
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
            if not (SDK_BIN_DIR / "IR_station.dll").is_file():
                self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
            cfg = self._base_config(tmp)
            cfg["settings"] = {**cfg["settings"], "frames": 2, "discard": 0}
            real_bench = Bench(cfg)
            real_bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                                "set_current": 2.0, "voltage": 12.0, "current": 0.25}
            real_bench.set_power_output = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                                      "set_current": 2.0, "voltage": 12.0, "current": 0.25}
            applied_timings = []
            real_bench.apply = lambda frames, _ev, *_a: applied_timings.append(frames)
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

    def test_real_bench_shared_it6332a_and_native_cli_capabilities(self):
        if not (SDK_BIN_DIR / "IR_station.dll").is_file():
            self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
        it_ctrl = It6332a()
        dmm_ctrl = Dmm6500(mode="DIODE", value=0.6125)
        udp_ctrl = Udp6730(voltage=12.0, current_limit=2.0, output=False)
        it_srv, it_port, it_stop, it_t = _serve_lines(it_ctrl.handle)
        dmm_srv, dmm_port, dmm_stop, dmm_t = _serve_lines(dmm_ctrl.handle)
        udp_srv, udp_port, udp_stop, udp_t = _serve_lines(udp_ctrl.handle)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = self._base_config(tmp)
                raw_dir = Path(cfg["raw_source"])
                cfg["devices"] = {
                    "it6332a_main": {
                        "driver": "it6332a",
                        "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": it_port, "timeout_ms": 1000},
                    },
                    "dmm_main": {
                        "driver": "dmm6500",
                        "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": dmm_port, "timeout_ms": 1000},
                    },
                    "udp6730_main": {
                        "driver": "udp6730",
                        "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": udp_port, "timeout_ms": 1000},
                    },
                }
                cfg["roles"] = {
                    "detector_power": {"device": "it6332a_main", "channel": 1},
                    "cooler_power": {"device": "it6332a_main", "channel": 2},
                    "dmm": {"device": "dmm_main"},
                }
                station = Station(cfg, lambda _m: None)
                try:
                    tel = station.telemetry()
                    self.assertIsInstance(tel["detector_power"], dict)
                    self.assertIsInstance(tel["cooler_power"], dict)
                    self.assertAlmostEqual(tel["dmm"], 0.6125, places=4)
                    self.assertEqual(set(station.bench().handles.keys()), {"it6332a_main", "dmm_main"})
                finally:
                    station.close()

                # Native CLI Case A for shared IT6332A via explicit CLI entry (--station ... --case-a-it6332a)
                it_station_path = Path(tmp) / "station_it6332a.json"
                it_station_path.write_text(json.dumps(cfg), encoding="utf-8")
                with patch.object(hil_accept_step4, "USE_ROOT", Path(tmp)):
                    summary_path = hil_accept_step4.main([
                        "--station", str(it_station_path),
                        "--case-a-it6332a",
                        "--raw-source", str(raw_dir),
                    ])
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                self.assertEqual(summary["mode"], "case_a_it6332a_readonly")
                cli_res = summary["case_a_it6332a_cli"]
                self.assertEqual(cli_res["check_returncode"], 0)
                self.assertEqual(cli_res["cli_result"]["run_status"], "COMPLETED")
                self.assertEqual(cli_res["cli_result"]["cleanup_status"], 0)
                self.assertEqual(set(cli_res["station_schema"]["devices"].keys()), {"it6332a_main", "dmm_main"})
                run_step_types = [s["type"] for s in cli_res["run_recipe"]["steps"]]
                self.assertEqual(run_step_types, ["power_read", "power_read", "dmm_read", "capture"])
                self.assertEqual(it_ctrl.output, [False, False, False])

                # Reject mismatched devices in run_case_a_it6332a_cli
                bad_it_cfg = copy.deepcopy(cfg)
                bad_it_cfg["roles"]["cooler_power"]["device"] = "udp6730_main"
                bad_it_cfg["roles"]["cooler_power"]["channel"] = 1
                with self.assertRaisesRegex(ValueError, "同一物理实例"):
                    run_case_a_it6332a_cli(bad_it_cfg, Path(tmp), raw_replay=raw_dir)

                # Native CLI capability check for UDP6730 (no IR_POWER_CAP_SET -> --check=10 / IR_UNSUPPORTED)
                udp_station = build_native_cli_station(cfg, raw_dir, ("udp6730_main",))
                st_path = Path(tmp) / "udp_station.json"
                rec_path = Path(tmp) / "udp_bad_set.json"
                st_path.write_text(json.dumps(udp_station), encoding="utf-8")
                rec_path.write_text(json.dumps({
                    "schemav": 1,
                    "recipe_id": "udp-set-unsupported",
                    "limits": [],
                    "steps": [{"id": "set", "type": "power_set", "device": "udp6730_main",
                               "channel": 1, "voltage_v": 12.0, "current_limit_a": 2.0}],
                }), encoding="utf-8")
                import subprocess
                proc = subprocess.run(
                    [str(SDK_BIN_DIR / "ir_run_recipe.exe"), "--check",
                     "--station", str(st_path), "--recipe", str(rec_path)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(proc.returncode, 10, proc.stderr)
        finally:
            for ev, srv, t in ((it_stop, it_srv, it_t), (dmm_stop, dmm_srv, dmm_t), (udp_stop, udp_srv, udp_t)):
                ev.set()
                srv.close()
                t.join(2)

    def test_capture_power_guard_blocks_capture_and_preview_without_detector_power(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            cfg["capture_requires_detector_power"] = True
            station = Station(cfg, lambda _m: None)
            station.read_role_with_retry = lambda *_a, **_k: {"enabled": False}
            station.sdk = SimpleNamespace(close_camera=lambda: None, close_detector=lambda *_a: None)
            with self.assertRaisesRegex(RuntimeError, "detector_power"):
                station.run([], cfg["settings"], cfg["profile"])
            with self.assertRaisesRegex(RuntimeError, "detector_power"):
                station.preview()
            attempt = next((Path(tmp) / "runs").iterdir())
            result = json.loads((attempt / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["failure_category"], "power_precheck")
            self.assertFalse((attempt / "frames.raw").exists())

    def test_pcn_config_accepts_head_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            conn = {"type": "tcp", "host": "127.0.0.1", "tcp_port": 2101,
                    "head": 0, "expected_head_serial": "HEAD-SIMULATOR"}
            cfg["devices"]["blackbody"] = {"driver": "pcn7-lt", "connection": conn}
            cfg["roles"]["blackbody"] = {"device": "blackbody"}
            path = Path(tmp) / "station.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertEqual(load_station(path)["devices"]["blackbody"]["connection"], conn)

    def test_write_steps_without_detector_role_fails_before_write_without_uncertain(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            del cfg["roles"]["detector"]
            applied = []
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                apply=lambda *a: applied.append(a),
                close_camera=lambda: None,
                close_detector=lambda *_a: None,
                close=lambda: None,
            )
            with self.assertRaisesRegex(RuntimeError, "detector"):
                station.run(["sample"], cfg["settings"], cfg["profile"], point_id="no-det")
            self.assertEqual(applied, [])
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")
            runs = list((Path(tmp) / "runs").iterdir())
            result = json.loads((runs[0] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["failure_category"], "device_config")
            self.assertFalse(result["write_uncertain"])

    def test_write_uncertain_survives_precheck_failure_after_acknowledgement(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                read_power=lambda *_a: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 0.0, "current": 0.0},
                apply=lambda *_a: self.fail("register write must not happen before prechecks"),
                close_camera=lambda: None,
                close_detector=lambda *_a: None,
                close=lambda: None,
            )
            station.write_uncertain = True
            station.state = "AWAITING_RETEST_DECISION"
            with self.assertRaisesRegex(RuntimeError, "输出未开启"):
                station.run(list(cfg["steps"]), {**cfg["settings"], "frames": 2, "discard": 0},
                            cfg["profile"], point_id="A", acknowledge_uncertain=True)
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            runs = sorted((Path(tmp) / "runs").iterdir())
            result = json.loads((runs[-1] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["failure_category"], "power_precheck")
            self.assertTrue(result["write_uncertain"])

    def test_pure_capture_run_rejected_while_write_uncertain(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                read_power=lambda *_a: self.fail("pure capture must fail before hardware I/O"),
                apply=lambda *_a: self.fail("pure capture must not write registers"),
                capture=lambda *_a: self.fail("pure capture must not capture"),
                close_camera=lambda: None,
                close_detector=lambda *_a: None,
                close=lambda: None,
            )
            station.write_uncertain = True
            with self.assertRaisesRegex(RuntimeError, "纯采集"):
                station.run([], {**cfg["settings"], "frames": 2, "discard": 0}, cfg["profile"])
            self.assertTrue(station.write_uncertain)
            runs = sorted((Path(tmp) / "runs").iterdir())
            result = json.loads((runs[-1] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["failure_category"], "write_uncertain")
            self.assertTrue(result["write_uncertain"])

    def test_preview_rejected_while_write_uncertain(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                close_camera=lambda: self.fail("preview must not touch the camera"),
                close_detector=lambda *_a: None,
                preview=lambda: self.fail("preview must not reach the SDK while uncertain"),
            )
            station.write_uncertain = True
            with self.assertRaisesRegex(RuntimeError, "禁止执行 preview"):
                station.preview()
            self.assertTrue(station.write_uncertain)

    def test_release_detector_defaults_to_keeping_uncertain_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(
                close_camera=lambda: None,
                close_detector=lambda *_a: None,
            )
            station.write_uncertain = True
            station.state = "AWAITING_RETEST_DECISION"
            station.release_detector()
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            station.release_detector(clear_uncertain=True)
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")

    def test_cooler_off_blocked_by_residual_detector_current(self):
        cfg = {
            "devices": {"pwr": {"driver": "it6332a",
                                "connection": {"type": "serial", "port": "COM9"}}},
            "roles": {"detector_power": {"device": "pwr", "channel": 1},
                      "cooler_power": {"device": "pwr", "channel": 2}},
        }
        station = Station(cfg, lambda _m: None)
        written = []
        station.supply = lambda key: SimpleNamespace(
            set_output=lambda enabled: written.append((key, enabled)) or {"enabled": enabled},
            observation=None,
        )
        for reading, message in [
            ({"enabled": False, "current": 0.3}, "电流"),
            ({"enabled": False}, "电流"),
            ({"enabled": False, "current": None}, "电流"),
            ({"enabled": False, "current": True}, "电流"),
            ({"enabled": False, "current": float("nan")}, "电流"),
        ]:
            with self.subTest(reading=reading):
                station.read_role_with_retry = lambda *_a, **_k: dict(reading)
                written.clear()
                with self.assertRaisesRegex(RuntimeError, message):
                    station.output("cooler_power", False)
                self.assertEqual(written, [])

        station.read_role_with_retry = lambda *_a, **_k: {"enabled": False, "current": 0.005}
        station.output("cooler_power", False)
        self.assertEqual(written, [("cooler_power", False)])

    def test_off_current_limit_rejects_nonfinite_or_negative_values(self):
        raw = json.loads(Path(DEFAULT_STATION).read_text(encoding="utf-8-sig"))
        for bad in ("nan", "inf", -0.1, "0.1", True):
            with self.subTest(bad=bad):
                cfg = copy.deepcopy(raw)
                cfg["power_roles"]["detector_power"]["off_current_max_a"] = bad
                with self.assertRaisesRegex(ValueError, "off_current_max_a"):
                    normalize_station_config(cfg)
        cfg = copy.deepcopy(raw)
        cfg["power_roles"]["detector_power"]["off_current_max_a"] = 0.02
        normalized = normalize_station_config(cfg)
        self.assertAlmostEqual(normalized["roles"]["detector_power"]["off_current_max_a"], 0.02)

    def test_detector_power_off_only_clears_uncertain_after_verified_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            readings = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                        "voltage": 0.0, "current": 0.3}
            station.supply = lambda key: SimpleNamespace(
                set_output=lambda enabled: dict(readings))
            station.write_uncertain = True
            station.state = "AWAITING_RETEST_DECISION"
            station.output("detector_power", False)
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")

            readings["current"] = 0.0
            station.output("detector_power", False)
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")

    def test_clear_write_uncertain_stays_uncertain_if_ledger_append_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            self.assertIsNotNone(station.handoff_ledger)
            station.write_uncertain = True
            station.state = "AWAITING_RETEST_DECISION"
            with patch.object(station.handoff_ledger, "append", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    station.clear_write_uncertain(reason="test_ledger_failure")
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")

    def test_release_detector_clear_uncertain_writes_audit_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            station = Station(cfg, lambda _m: None)
            station.sdk = SimpleNamespace(close_camera=lambda: None,
                                          close_detector=lambda *_a: None)
            station.write_uncertain = True
            station.state = "AWAITING_RETEST_DECISION"
            station.release_detector(clear_uncertain=True)
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")
            entries = station.handoff_ledger.read_all()
            self.assertEqual(entries[-1]["checkpoint"], "clear_write_uncertain")
            self.assertEqual(entries[-1]["reason"], "release_detector")
            self.assertEqual(entries[-1]["commit_status"], "uncertain_cleared")

    def test_multi_system_shared_off_current_limit_must_match(self):
        def config(det_limit=0.02, cooler_limit=0.03):
            def system(det_device, limit):
                return {
                    "detector_power": {"device": "it", "channel": 1,
                                       "off_current_max_a": det_limit},
                    "cooler_power": {"device": "it", "channel": 2,
                                     "off_current_max_a": limit},
                    "detector": {"device": det_device},
                    "steps": ["voltage"],
                }
            return {
                "schema_version": 1,
                "hub": {"host": "127.0.0.1", "port": 29200},
                "devices": [
                    {"id": "it", "driver": "it6332a",
                     "visa_resource": "USB0::0x2EC7::0x6332::00000001::INSTR", "shared": True},
                    {"id": "det_a", "driver": "detector-serial", "port": "COM5"},
                    {"id": "det_b", "driver": "detector-serial", "port": "COM7"},
                ],
                "systems": {
                    "a": system("det_a", cooler_limit),
                    "b": system("det_b", cooler_limit),
                },
                "default_system": "a",
            }

        ok = normalize_station_config(config())
        self.assertAlmostEqual(ok["roles"]["cooler_power"]["off_current_max_a"], 0.03)
        conflict = config()
        conflict["systems"]["b"]["cooler_power"]["off_current_max_a"] = 0.05
        with self.assertRaisesRegex(ValueError, "off_current_max_a"):
            normalize_station_config(conflict)
        # An omitted limit means the shared default and conflicts with an explicit 0.02.
        loose = config()
        loose["systems"]["a"]["cooler_power"]["off_current_max_a"] = 0.02
        loose["systems"]["b"]["cooler_power"].pop("off_current_max_a")
        with self.assertRaisesRegex(ValueError, "off_current_max_a"):
            normalize_station_config(loose)

    def test_manual_detector_power_off_attestation_unblocks_cooler_off(self):
        cfg = {
            "devices": {"pwr": {"driver": "it6332a",
                                "connection": {"type": "serial", "port": "COM9"}}},
            "roles": {"detector_power": {"device": None, "mode": "manual"},
                      "cooler_power": {"device": "pwr", "channel": 2}},
        }
        station = Station(cfg, lambda _m: None)
        writes = []
        real_supply = station.supply

        def supply(role):
            if role == "cooler_power":
                return SimpleNamespace(
                    set_output=lambda enabled: writes.append((role, bool(enabled))) or {"enabled": bool(enabled)})
            return real_supply(role)

        station.supply = supply
        with self.assertRaisesRegex(RuntimeError, "manual"):
            station.output("cooler_power", False)
        self.assertEqual(writes, [])
        with self.assertRaisesRegex(PermissionError, "manual"):
            station.confirm_manual_power_off("cooler_power", manual_confirmed=True)

        reading = station.confirm_manual_power_off("detector_power", manual_confirmed=True)
        self.assertIs(reading["enabled"], False)
        self.assertEqual(reading["current"], 0.0)
        self.assertEqual(reading["voltage"], 0.0)
        observation = real_supply("detector_power").observation
        self.assertEqual(observation.source, "manual")
        self.assertIs(observation.last_reading["enabled"], False)

        station.output("cooler_power", False)
        self.assertEqual(writes, [("cooler_power", False)])

    def test_confirm_manual_power_off_rejects_contradictory_evidence(self):
        cfg = {
            "devices": {"pwr": {"driver": "it6332a",
                                "connection": {"type": "serial", "port": "COM9"}}},
            "roles": {"detector_power": {"device": None, "mode": "manual"},
                      "cooler_power": {"device": "pwr", "channel": 2}},
        }
        station = Station(cfg, lambda _m: None)
        for ack, message in [
            ({"confirmed": True, "operator": "Alice", "enabled": True}, "enabled"),
            ({"confirmed": True, "operator": "Alice", "current": 0.5}, "current"),
            ({"confirmed": True, "operator": "Alice", "current": float("nan")}, "current"),
            ({"confirmed": True, "operator": "Alice", "current": -0.1}, "current"),
            ({"confirmed": True, "operator": "Alice", "voltage": 12.0}, "voltage"),
            ({"confirmed": True, "operator": "Alice", "voltage": float("nan")}, "voltage"),
            ({"confirmed": True, "operator": "Alice", "set_voltage": 5.0}, "set_voltage"),
        ]:
            with self.subTest(ack=ack):
                with self.assertRaisesRegex(ValueError, message):
                    station.confirm_manual_power_off(
                        "detector_power", manual_confirm_cb=lambda *_a, ack=ack: ack)
        self.assertIsNone(station.supply("detector_power").observation.last_reading)

        bound = Station({
            "devices": {"pwr": {"driver": "it6332a",
                                "connection": {"type": "serial", "port": "COM9"}}},
            "roles": {"detector_power": {"device": "pwr", "channel": 1, "mode": "manual"},
                      "cooler_power": {"device": "pwr", "channel": 2}},
        }, lambda _m: None)
        with self.assertRaisesRegex(PermissionError, "绑定物理电源"):
            bound.confirm_manual_power_off("detector_power", manual_confirmed=True)

    def test_manual_off_button_records_attestation_and_unblocks_cooler(self):
        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_station(DEFAULT_STATION)
            cfg["output_dir"] = str(Path(tmp) / "runs")
            cfg["roles"]["detector_power"] = {"device": None, "mode": "manual",
                                               "label": "探测器供电"}
            window = Window(cfg)
            try:
                window.poll.stop()
                on_btn, off_btn = window.power_buttons["detector_power"]
                self.assertEqual(off_btn.text(), "确认已断电")
                self.assertFalse(on_btn.isEnabled())
                self.assertTrue(off_btn.isEnabled())
                window.submit = lambda command, result: result(command())
                with patch.object(W.QInputDialog, "getText", return_value=("Alice", True)):
                    off_btn.click()
                observation = window.station.supply("detector_power").observation
                self.assertEqual(observation.source, "manual")
                self.assertIs(observation.last_reading["enabled"], False)
                self.assertEqual(observation.last_reading["current"], 0.0)
                self.assertIn("输出关闭", window.power_labels["detector_power"].text())

                real_supply = window.station.supply
                writes = []

                def supply(role):
                    if role == "cooler_power":
                        return SimpleNamespace(
                            set_output=lambda enabled: writes.append((role, bool(enabled))) or {
                                "enabled": bool(enabled), "set_voltage": 12.0,
                                "set_current": 2.0, "voltage": 0.0, "current": 0.0})
                    return real_supply(role)

                window.station.supply = supply
                window.station.output("cooler_power", False)
                self.assertEqual(writes, [("cooler_power", False)])
            finally:
                window.close()
                app.processEvents()
