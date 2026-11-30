"""Verify role-based power binding, shared physical devices, and Qt button wiring."""
import ast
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

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import (C, DEFAULT_STATION, PurposeCancelledError, RoleOwnership, Station, W, Window,
                 load_station, normalize_station_config)
from bench import Bench, read_profile, sdk_connection_payload
from sdk_binding import default_sdk_dir, load_sdk as load_sdk_libraries
import hil_accept_step4
from hil_accept_step4 import run_case_a_it6332a_station
from powers import PowerRoleBinding

SDK_ROOT = Path(os.environ.get("IR_SDK_ROOT") or (Path(__file__).resolve().parents[3] / "dll_frame"))
# Unified discovery (IR_SDK_BIN_DIR -> IR_SDK_LIB_DIR -> IRSDK_DIR -> IR_SDK_ROOT -> dev
# checkout): setting only ``$env:IRSDK_DIR`` must never load a second, different SDK directory
# inside the same ``unittest discover`` process.
SDK_BIN_DIR = Path(default_sdk_dir())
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
            for field in ("sdk_station_version", "sdk_analysis_version", "sdk_abi_version",
                          "sdk_build_id", "station_config_hash", "detector_profile_hash",
                          "statistics_mode"):
                self.assertTrue(ok_result.get(field), f"result.json 缺少可追溯字段 {field}")
            libraries = load_sdk_libraries(SDK_BIN_DIR)
            self.assertEqual(ok_result["sdk_abi_version"], libraries.abi_version)
            self.assertEqual(ok_result["sdk_build_id"], libraries.build_id)

    def test_missing_sdk_keeps_error_and_none_build_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            cfg["sdk_dir"] = str(Path(tmp) / "no-sdk")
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
            result = json.loads(next((Path(tmp) / "runs").glob("*/result.json"))
                                .read_text(encoding="utf-8"))
            self.assertIsNone(result["sdk_abi_version"])
            self.assertIsNone(result["sdk_build_id"])
            self.assertTrue(result["sdk_version_error"])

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

                # Station Case A for IT6332A via dedicated CLI mode (--station ... --case-a-it6332a)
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
                res = summary["case_a_it6332a_station"]
                self.assertEqual(res["engine"], "station")
                self.assertFalse(res["leases_created"], "只读验收不得建立软件租约")
                self.assertEqual(res["channels"], {"detector_power": 1, "cooler_power": 2})
                self.assertEqual(res["capture"]["status"], "ok")
                self.assertGreater(res["capture"]["valid_frames"], 0)
                self.assertEqual(res["enabled_before"], res["enabled_after"],
                                 "两轨使能状态起止必须一致")
                self.assertEqual([res["enabled_before"][r] for r in
                                  ("detector_power", "cooler_power")], [False, False])
                self.assertEqual(res["archived"]["status"], "ok")
                self.assertFalse(res["archived"]["raw_archived"])
                self.assertIsNotNone(res["dmm_before_capture_v"], "DMM 必须在采集前读回")
                self.assertEqual(it_ctrl.output, [False, False, False])
                # No native Recipe field may be fabricated by the Station path.
                for legacy in ("cli_result", "run_status", "cleanup_status", "run_recipe"):
                    self.assertNotIn(legacy, res, f"Station 结果不得伪造 {legacy}")

                # Reject mismatched power roles before opening the station
                bad_it_cfg = copy.deepcopy(cfg)
                bad_it_cfg["roles"]["cooler_power"]["device"] = "udp6730_main"
                bad_it_cfg["roles"]["cooler_power"]["channel"] = 1
                with self.assertRaisesRegex(ValueError, "同一物理实例"):
                    run_case_a_it6332a_station(bad_it_cfg, Path(tmp), raw_dir)

                # A shared *managed* role (any third power role) is refused, not re-scoped.
                third_cfg = copy.deepcopy(cfg)
                third_cfg["devices"]["it6332a_main"]["shared"] = True
                third_cfg["roles"]["heater_power"] = {"device": "it6332a_main", "channel": 3,
                                                      "mode": "managed"}
                third_cfg["roles"]["detector_power"]["mode"] = "attach"
                third_cfg["roles"]["cooler_power"]["mode"] = "attach"
                before_third = copy.deepcopy(third_cfg)
                with self.assertRaisesRegex(RuntimeError, "heater_power.*attach"):
                    run_case_a_it6332a_station(third_cfg, Path(tmp), raw_dir)
                self.assertEqual(third_cfg, before_third, "拒绝不得改写调用方 cfg")

                # An unknown/missing ``enabled`` readback fails closed instead of reading as False.
                class _NoEnabledBench:
                    def __init__(self, inner):
                        self._inner = inner

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                    def read_power(self, *_args):
                        return {"voltage": 0.0, "current": 0.0}

                import shutil
                from bench import Bench as _Bench
                replay_ok = Path(tmp) / "replay_ok"
                shutil.copytree(raw_dir, replay_ok)
                fake = _NoEnabledBench(_Bench({"sdk_dir": str(SDK_BIN_DIR),
                                               "raw_source": str(replay_ok), "camera": "FX3"}))
                with self.assertRaisesRegex(RuntimeError, "布尔 enabled"):
                    run_case_a_it6332a_station(copy.deepcopy(cfg), Path(tmp), replay_ok, bench=fake)

                # A close() failure after a successful run is a real failure (no PASS).
                class _CloseFails:
                    def __init__(self, inner):
                        self._inner = inner

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                    def close(self, *_args, **_kwargs):
                        self._inner.close()  # release the replay handles, then fail
                        raise OSError("close failed")

                replay_close = Path(tmp) / "replay_close"
                shutil.copytree(raw_dir, replay_close)
                ok_bench = _Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(replay_close),
                                   "camera": "FX3"})
                # Station.close aggregates into RuntimeError; either way it must surface, not PASS.
                with self.assertRaisesRegex(RuntimeError, "close failed"):
                    run_case_a_it6332a_station(copy.deepcopy(cfg), Path(tmp), replay_close,
                                               bench=_CloseFails(ok_bench))
                # The inner Bench was closed *before* the simulated failure: no camera handle and
                # no leaked replay file handle may survive into later tests.
                self.assertEqual(getattr(ok_bench, "handles", {}), {},
                                 f"底层句柄未释放: {getattr(ok_bench, 'handles', None)}")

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

    def test_blackbody_setpoint_bounds_match_device_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            pcn = {"type": "tcp", "host": "127.0.0.1", "tcp_port": 2101,
                   "min_setpoint_c": -5.0, "max_setpoint_c": 120.0}
            dcn = {"type": "serial", "port": "COM21",
                   "min_setpoint_c": -10.5, "max_setpoint_c": 100.0}
            cfg["devices"]["blackbody"] = {"driver": "pcn7-lt", "connection": pcn}
            cfg["devices"]["blackbody_low"] = {"driver": "dcn1000", "connection": dcn}
            # Flat (legacy) transport fields must accept the same bounds.
            cfg["devices"]["blackbody_flat"] = {
                "driver": "pcn7-lt", "host": "127.0.0.1", "tcp_port": 2105,
                "min_setpoint_c": 0.0, "max_setpoint_c": 50.0,
            }
            cfg["roles"]["blackbody"] = {"device": "blackbody"}
            path = Path(tmp) / "station.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            loaded = load_station(path)
            self.assertEqual(loaded["devices"]["blackbody"]["connection"], pcn)
            self.assertEqual(loaded["devices"]["blackbody_low"]["connection"], dcn)
            flat = loaded["devices"]["blackbody_flat"]["connection"]
            self.assertEqual(flat["min_setpoint_c"], 0.0)
            self.assertEqual(flat["max_setpoint_c"], 50.0)

            bad_bounds = (
                ({"min_setpoint_c": 20.0, "max_setpoint_c": 10.0}, "不得大于"),
                ({"min_setpoint_c": float("inf")}, "有限数值"),
                ({"max_setpoint_c": float("nan")}, "有限数值"),
                ({"min_setpoint_c": True}, "有限数值"),
                ({"max_setpoint_c": "20"}, "有限数值"),
            )
            for device_id in ("blackbody", "blackbody_low"):
                for bad, message in bad_bounds:
                    with self.subTest(device=device_id, bad=bad):
                        broken = copy.deepcopy(cfg)
                        broken["devices"][device_id]["connection"].update(bad)
                        path.write_text(json.dumps(broken), encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, message):
                            load_station(path)

    def test_one_sided_setpoint_bounds_use_the_effective_sdk_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._base_config(tmp)
            cfg["devices"]["blackbody"] = {
                "driver": "pcn7-lt",
                "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 2101},
            }
            cfg["devices"]["blackbody_low"] = {
                "driver": "dcn1000",
                "connection": {"type": "serial", "port": "COM21"},
            }
            cfg["roles"]["blackbody"] = {"device": "blackbody"}
            path = Path(tmp) / "station.json"

            # pcn7-lt defaults are [-60, 100]; dcn1000's effective minimum is -5.
            valid = {
                "blackbody": ({"min_setpoint_c": 101.0}, {"max_setpoint_c": -61.0}),
                "blackbody_low": ({"min_setpoint_c": 101.0}, {"max_setpoint_c": -6.0}),
            }
            for device_id, cases in valid.items():
                for bad in cases:
                    with self.subTest(device=device_id, bad=bad):
                        broken = copy.deepcopy(cfg)
                        broken["devices"][device_id]["connection"].update(bad)
                        path.write_text(json.dumps(broken), encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "不得大于"):
                            load_station(path)

            accepted = copy.deepcopy(cfg)
            accepted["devices"]["blackbody"]["connection"].update(
                {"min_setpoint_c": -60.0, "max_setpoint_c": 100.0})
            accepted["devices"]["blackbody_low"]["connection"].update(
                {"min_setpoint_c": -5.0, "max_setpoint_c": 100.0})
            path.write_text(json.dumps(accepted), encoding="utf-8")
            loaded = load_station(path)
            self.assertEqual(loaded["devices"]["blackbody"]["connection"]["min_setpoint_c"], -60.0)
            self.assertEqual(loaded["devices"]["blackbody_low"]["connection"]["min_setpoint_c"], -5.0)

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
                window.submit = lambda command, result, cancel_event=None: result(command())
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
class FakeHardware:
    """Minimal ``Bench`` stand-in recording the unified Station hardware ops."""

    def __init__(self, *, power_on=True, fail_apply=False, fail_gpol=False):
        self.power_on = power_on
        self.fail_apply = fail_apply
        self.fail_gpol = fail_gpol
        self.applied = []
        self.gpol = []
        self.captures = []
        self.closed = 0
        self.blackbody_c = 20.0
        self.dmm_v = 1.08

    def read_power(self, _device_id, _device_cfg, _channel):
        return {"enabled": self.power_on, "set_voltage": 12.0, "set_current": 2.0,
                "voltage": 12.0 if self.power_on else 0.0,
                "current": 0.25 if self.power_on else 0.0}

    def apply(self, frames, progress, device_id, _device_cfg):
        if self.fail_apply:
            raise TimeoutError("COM5 write timeout")
        self.applied.append((device_id, list(frames)))

    def set_detector_gpol(self, device_id, _device_cfg, gpol_v):
        if self.fail_gpol:
            raise TimeoutError("COM5 write timeout")
        self.gpol.append((device_id, float(gpol_v)))

    def capture_with_maps(self, count, discard, sample_std=0, keep=True):
        self.captures.append({"count": int(count), "discard": int(discard),
                              "sample_std": int(sample_std), "keep": bool(keep)})
        pixels = np.zeros((int(count), 2, 2), dtype=np.uint16) if keep else None
        return pixels, [], np.zeros((2, 2)), np.zeros((2, 2)), (0.0, 0.0), 1

    def set_blackbody(self, _device_id, _device_cfg, target_c):
        self.blackbody_c = float(target_c)
        return self.blackbody_c

    def read_blackbody(self, _device_id, _device_cfg):
        return {"actual_c": self.blackbody_c, "setpoint_c": self.blackbody_c, "stable": True}

    def read_dmm(self, _device_id, _device_cfg):
        return self.dmm_v

    def close_camera(self):
        pass

    def close_detector(self, *_args):
        pass

    def close(self):
        self.closed += 1


class StationHardwareOps(unittest.TestCase):
    """Phase D2: one guarded ``Station`` entry per hardware action."""

    def _station(self, tmp, hardware):
        cfg = load_station(DEFAULT_STATION)
        cfg["sdk_dir"] = str(SDK_BIN_DIR)
        cfg["output_dir"] = str(Path(tmp) / "runs")
        cfg["detector_boot_wait_sec"] = 0
        cfg["allow_simulated_capture"] = True
        cfg["profile"] = _ensure_profile(tmp, cfg["profile"])
        station = Station(cfg, lambda _m: None)
        station.sdk = hardware
        self.addCleanup(self._close_station, station)
        return cfg, station

    @staticmethod
    def _profile_data(cfg):
        return read_profile(cfg["profile"])

    @staticmethod
    def _close_station(station):
        try:
            station.close()
        except Exception:
            pass

    def test_initialize_detector_acknowledges_uncertain_only_with_the_complete_step_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            cfg, station = self._station(tmp, hardware)
            steps = list(cfg["steps"])
            station.write_uncertain = True
            station.state = "AWAITING_RETEST_DECISION"
            with self.assertRaisesRegex(RuntimeError, "状态未知"):
                station.initialize_detector(steps, cfg["settings"], self._profile_data(cfg))
            self.assertEqual(hardware.applied, [])
            with self.assertRaisesRegex(RuntimeError, "完整初始化步骤恢复"):
                station.initialize_detector(["sample"], cfg["settings"], self._profile_data(cfg),
                                            acknowledge_uncertain=True)
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            self.assertEqual(hardware.applied, [])

            station.initialize_detector(steps, cfg["settings"], self._profile_data(cfg),
                                        acknowledge_uncertain=True)
            det_id = cfg["roles"]["detector"]["device"]
            self.assertEqual([device for device, _wire in hardware.applied], [det_id] * len(steps))
            self.assertFalse(station.write_uncertain)
            self.assertEqual(station.state, "READY")
            self.assertEqual(sorted(station.applied), sorted(steps))

    def test_initialize_detector_write_failure_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware(fail_apply=True)
            cfg, station = self._station(tmp, hardware)
            with self.assertRaises(TimeoutError):
                station.initialize_detector(list(cfg["steps"]), cfg["settings"], self._profile_data(cfg))
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            self.assertEqual(station.applied, {})

    def test_initialize_detector_requires_verified_detector_power(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware(power_on=False)
            cfg, station = self._station(tmp, hardware)
            with self.assertRaisesRegex(RuntimeError, "输出未开启"):
                station.initialize_detector(list(cfg["steps"]), cfg["settings"], self._profile_data(cfg))
            self.assertEqual(hardware.applied, [])
            self.assertFalse(station.write_uncertain)

    def test_set_gpol_and_apply_timing_enter_retest_on_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            cfg, station = self._station(tmp, hardware)
            station.set_gpol(1.25)
            self.assertEqual(hardware.gpol, [(cfg["roles"]["detector"]["device"], 1.25)])
            station.apply_timing(cfg["settings"], self._profile_data(cfg))
            self.assertIn("timing", station.applied)
            self.assertEqual([code for code, _payload in station.applied["timing"]], [0x50, 0x51])

            hardware.fail_gpol = True
            with self.assertRaises(TimeoutError):
                station.set_gpol(1.4)
            self.assertTrue(station.write_uncertain)
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
            with self.assertRaisesRegex(RuntimeError, "状态未知"):
                station.apply_timing(cfg["settings"], self._profile_data(cfg))

    def test_non_finite_gpol_is_rejected_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            _cfg, station = self._station(tmp, hardware)
            for bad in (float("nan"), float("inf"), True, "1.2"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        station.set_gpol(bad)
            self.assertEqual(hardware.gpol, [])

    def test_degraded_or_isolated_roles_block_every_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            cfg, station = self._station(tmp, hardware)
            station.ownership["detector"].mode = "attach"
            station.ownership["detector"].write_authority = False
            with self.assertRaises(PermissionError):
                station.set_gpol(1.1)
            with self.assertRaises(PermissionError):
                station.initialize_detector(list(cfg["steps"]), cfg["settings"], self._profile_data(cfg))
            self.assertEqual(hardware.applied, [])
            self.assertEqual(hardware.gpol, [])

            station.ownership["detector"].mode = "managed"
            station.ownership["detector"].write_authority = True
            station.ownership["cooler_power"].isolated = True
            station.ownership["cooler_power"].isolated_reason = "交接未提交即中断"
            with self.assertRaisesRegex(RuntimeError, "隔离"):
                station.set_gpol(1.1)
            with self.assertRaisesRegex(RuntimeError, "隔离"):
                station.capture_measurement(2, 0)
            self.assertEqual(hardware.gpol, [])
            self.assertEqual(hardware.captures, [])

    def test_raw_replay_mode_rejects_detector_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            cfg, station = self._station(tmp, hardware)
            station.config["raw_source"] = str(Path(tmp) / "replay")
            station.config["allow_simulated_capture"] = False
            with self.assertRaisesRegex(RuntimeError, "RAW 回放"):
                station.set_gpol(1.1)
            with self.assertRaisesRegex(RuntimeError, "RAW 回放"):
                station.apply_timing(cfg["settings"], self._profile_data(cfg))
            self.assertEqual(hardware.gpol, [])
            self.assertEqual(hardware.applied, [])

    def test_capture_measurement_enforces_uncertain_and_zero_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            _cfg, station = self._station(tmp, hardware)
            station.write_uncertain = True
            with self.assertRaisesRegex(RuntimeError, "状态未知"):
                station.capture_measurement(2, 0)
            self.assertEqual(hardware.captures, [])
            station.write_uncertain = False
            station.capture_measurement(2, 3, sample_std=1, keep_pixels=False)
            self.assertEqual(hardware.captures,
                             [{"count": 2, "discard": 3, "sample_std": 1, "keep": False}])

    def test_paused_or_running_state_blocks_hardware_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            cfg, station = self._station(tmp, hardware)
            for state in ("PAUSED", "RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED"):
                with self.subTest(state=state):
                    station.state = state
                    with self.assertRaisesRegex(RuntimeError, state):
                        station.capture_measurement(1, 0)
                    with self.assertRaisesRegex(RuntimeError, state):
                        station.initialize_detector(list(cfg["steps"]), cfg["settings"], self._profile_data(cfg))
            station.state = "READY"
            station._in_native_recipe = True
            with self.assertRaisesRegex(RuntimeError, "READY"):
                station.set_gpol(1.1)
            self.assertEqual(hardware.applied, [])

    def test_blackbody_and_dmm_go_through_the_configured_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            cfg, station = self._station(tmp, hardware)
            cfg["roles"]["blackbody"] = {"device": "independent_blackbody", "mode": "managed"}
            cfg["devices"]["independent_blackbody"] = {
                "driver": "pcn7-lt", "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 2101}}
            cfg["roles"]["dmm"] = {"device": "independent_dmm", "mode": "managed"}
            cfg["devices"]["independent_dmm"] = {
                "driver": "dmm6500", "connection": {"type": "serial", "port": "COM14"}}
            station.ownership["blackbody"] = RoleOwnership.from_role(
                "blackbody", cfg["roles"]["blackbody"])
            station.ownership["dmm"] = RoleOwnership.from_role("dmm", cfg["roles"]["dmm"])
            self.assertAlmostEqual(station.set_blackbody(35.5), 35.5)
            self.assertAlmostEqual(station.read_blackbody()["actual_c"], 35.5)
            self.assertAlmostEqual(station.read_dmm(), 1.08)

            station.ownership["blackbody"].mode = "attach"
            station.ownership["blackbody"].write_authority = False
            with self.assertRaises(PermissionError):
                station.set_blackbody(40.0)
            station.ownership["dmm"].isolated = True
            with self.assertRaisesRegex(RuntimeError, "隔离"):
                station.read_dmm()

    def test_release_all_handles_keeps_the_station_ready_and_reopens_lazily(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            _cfg, station = self._station(tmp, hardware)
            station.applied["voltage"] = [[1, "00"]]
            station.pending_discard = 7
            station.state = "READY"
            station.release_all_handles()
            self.assertEqual(hardware.closed, 1)
            self.assertIsNone(station.sdk)
            self.assertEqual(station.applied, {})
            self.assertEqual(station.pending_discard, 0)
            self.assertEqual(station.state, "READY", "release_all_handles 不得进入 CLOSED")

            if not (SDK_BIN_DIR / "IR_station.dll").is_file():
                self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
            self.assertIsNotNone(station.bench())
            station.sdk = hardware

    def test_release_all_handles_is_refused_while_running_or_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            _cfg, station = self._station(tmp, hardware)
            for state in ("RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED"):
                with self.subTest(state=state):
                    station.state = state
                    with self.assertRaisesRegex(RuntimeError, "释放硬件句柄"):
                        station.release_all_handles()
            self.assertEqual(hardware.closed, 0)
            self.assertIs(station.sdk, hardware)


class ZeroCopyCapture(unittest.TestCase):
    """Phase D2: ``keep=False`` must not allocate/copy the full frame batch."""

    def test_capture_with_maps_returns_no_pixels_without_copying(self):
        if not (SDK_BIN_DIR / "IR_station.dll").is_file():
            self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
        with tempfile.TemporaryDirectory() as tmp:
            bench = Bench({"sdk_dir": str(SDK_BIN_DIR),
                           "raw_source": str(_ensure_raw_source(tmp)), "camera": "FX3"})
            try:
                pixels, stamps, mean_map, noise, summary, mono = bench.capture_with_maps(
                    2, 0, keep=False)
                self.assertIsNone(pixels)
                self.assertEqual(len(stamps), 2)
                self.assertEqual(noise.shape, mean_map.shape)
                self.assertEqual(len(summary), 2)
                self.assertGreater(mono, 0)

                kept, _stamps, _mean, _noise, _summary, _mono = bench.capture_with_maps(2, 0)
                self.assertIsNotNone(kept)
                self.assertEqual(kept.shape[0], 2)
                self.assertEqual(kept.shape[1:], mean_map.shape)
                self.assertEqual(kept.dtype, np.uint16)
            finally:
                bench.close()

    def test_station_capture_measurement_passes_keep_to_the_bench(self):
        class FakeBench:
            def __init__(self):
                self.calls = []

            def read_power(self, *_args):
                return {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                        "voltage": 12.0, "current": 0.25}

            def capture_with_maps(self, count, discard, sample_std=0, keep=True):
                self.calls.append((int(count), int(discard), int(sample_std), bool(keep)))
                return (None if not keep else np.zeros((count, 2, 2), np.uint16),
                        [], np.zeros((2, 2)), np.zeros((2, 2)), (0.0, 0.0), 1)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_station(DEFAULT_STATION)
            cfg["sdk_dir"] = str(SDK_BIN_DIR)
            cfg["output_dir"] = str(Path(tmp) / "runs")
            station = Station(cfg, lambda _m: None)
            fake = FakeBench()
            station.sdk = fake
            try:
                pixels, *_rest = station.capture_measurement(3, 1, keep_pixels=False)
                self.assertIsNone(pixels)
                self.assertEqual(fake.calls, [(3, 1, 0, False)])
            finally:
                station.close()


class RunStateTransition(unittest.TestCase):
    """Phase D2: ``Station.run()`` archives result.json while the state is still RUNNING."""

    def _station(self, tmp):
        if not (SDK_BIN_DIR / "IR_station.dll").is_file():
            self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
        cfg = load_station(DEFAULT_STATION)
        cfg["sdk_dir"] = str(SDK_BIN_DIR)
        cfg["output_dir"] = str(Path(tmp) / "runs")
        cfg["raw_source"] = str(_ensure_raw_source(tmp))
        cfg["profile"] = _ensure_profile(tmp, cfg["profile"])
        cfg["allow_simulated_capture"] = True
        cfg["detector_boot_wait_sec"] = 0
        cfg["settings"] = {**cfg["settings"], "frames": 2, "discard": 0}
        bench = Bench(cfg)
        bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0, "set_current": 2.0,
                                        "voltage": 12.0, "current": 0.25}
        bench.apply = lambda *_a: None
        station = Station(cfg, lambda _m: None)
        station.sdk = bench
        return cfg, bench, station

    def test_result_json_is_written_before_the_state_leaves_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, bench, station = self._station(tmp)
            seen = []
            original = station._archive_result

            def spy(attempt, report):
                seen.append((station.state, report["station_state"]))
                return original(attempt, report)

            station._archive_result = spy
            try:
                _frame, report, attempt = station.run(["sample"], cfg["settings"], cfg["profile"])
                state_after_run = station.state
            finally:
                station.close()
            self.assertEqual(seen, [("RUNNING", "READY")])
            self.assertEqual(report["station_state"], "READY")
            self.assertEqual(state_after_run, "READY")
            saved = json.loads((attempt / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["station_state"], "READY")
            self.assertEqual(saved["status"], "ok")
            self.assertFalse((attempt / "result.json.tmp").exists(),
                             "result.json 必须原子写入且不残留临时文件")

    def test_state_transition_survives_a_failed_archive_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _bench, station = self._station(tmp)

            def boom(_attempt, _report):
                raise OSError("disk full")

            station._archive_result = boom
            try:
                with self.assertRaisesRegex(OSError, "disk full"):
                    station.run(["sample"], cfg["settings"], cfg["profile"])
                self.assertEqual(station.state, "READY",
                                 "归档失败也必须离开 RUNNING（内层 finally 状态迁移）")
                self.assertFalse(station.write_uncertain)
            finally:
                station.close()


class PurposeGuiWiring(unittest.TestCase):
    """Phase D2: GUI same-process IR_BUSY fix, live confirmation and cancellation wiring."""

    def setUp(self):
        self.app = W.QApplication.instance() or W.QApplication([])

    def _window(self, tmp):
        cfg = load_station(DEFAULT_STATION)
        cfg["output_dir"] = str(Path(tmp) / "runs")
        window = Window(cfg)
        window.poll.stop()
        self.addCleanup(self._dispose, window)
        return window

    def _drain(self, window, timeout=5.0):
        deadline = time.monotonic() + timeout
        while window.future is not None and time.monotonic() < deadline:
            self.app.processEvents()
            window.tick()
            time.sleep(0.01)
        self.assertIsNone(window.future, "worker 任务未在超时内完成")

    def _dispose(self, window):
        window.future = None
        window.closing = False
        window._purpose_cancel_event = None
        window.close()
        self.app.processEvents()

    def test_run_purpose_suite_never_bypasses_the_live_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            window.purpose_target.setCurrentText("live")
            requests = []
            window.purpose_runner = lambda ids, **kwargs: requests.append((list(ids), dict(kwargs)))
            window.submit = lambda command, result, cancel_event=None: result(command())
            with patch.object(W.QMessageBox, "question",
                              side_effect=[W.QMessageBox.StandardButton.Yes,
                                           W.QMessageBox.StandardButton.No]) as confirm:
                window.run_purpose_suite()
            self.assertEqual(len(confirm.call_args_list), 2,
                             "套件确认 + 实机确认都必须弹窗")
            self.assertIn("确认实机执行", confirm.call_args_list[1].args[1])
            self.assertEqual(requests, [])
            self.assertIsNone(window._purpose_cancel_event)

            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                window.run_purpose_suite()
            self.assertEqual(len(requests), 1)
            self.assertEqual(len(requests[0][0]), 13)
            self.assertEqual(requests[0][1]["target"], "live")
            self.assertIsInstance(requests[0][1]["cancel_event"], threading.Event)
            self.assertIs(requests[0][1]["station"], window.station,
                          "实机目的必须复用权威 self.station，而不是再开一个新 Station")

    def test_live_purpose_run_forwards_the_authoritative_station(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            released = []
            window.station.release_all_handles = lambda: released.append("released")
            order = []
            real_assert = window.station.assert_operable

            def observe(action="purpose", **kwargs):
                order.append(("assert", action))
                return real_assert(action, **kwargs)

            window.station.assert_operable = observe
            requests = []

            def runner(ids, **kwargs):
                order.append(("run", dict(kwargs)))
                requests.append(dict(kwargs))

            window.purpose_runner = runner
            window.submit = lambda command, result, cancel_event=None: result(command())
            window.purpose_list.item(0).setCheckState(C.Qt.CheckState.Checked)
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                window.purpose_target.setCurrentText("live")
                window.run_selected_purpose()
            self.assertEqual(len(requests), 1)
            # Station-wide preflight runs FIRST, before the purpose engine is invoked.
            self.assertEqual(order[0], ("assert", "live purpose"))
            self.assertEqual(order[1][0], "run")
            # The authoritative session (ledger/ownership/isolation/write_uncertain/Hub leases)
            # is forwarded as-is: it must never be released, replaced or closed.
            self.assertIs(requests[0]["station"], window.station)
            self.assertIsInstance(requests[0]["cancel_event"], threading.Event)
            self.assertEqual(released, [])
            self.assertFalse(window.station.write_uncertain)
            self.assertNotEqual(window.station.state, "CLOSED")

            window.purpose_target.setCurrentText("sim-fpa")
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                window.run_selected_purpose()
            self.assertIsNone(requests[1]["station"], "虚拟目的不绑定实机 Station")
            self.assertEqual(released, [])
            self.assertEqual([entry for entry in order if entry[0] == "assert"],
                             [("assert", "live purpose")], "虚拟目的不预检实机会话")

            # HIL also drives the real bench: same authoritative Station + preflight + confirmation.
            window.purpose_target.setCurrentText("hil")
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes) as confirm:
                window.run_selected_purpose()
            self.assertIs(requests[2]["station"], window.station,
                          "HIL 不得另开 Station 撞 IR_BUSY")
            self.assertEqual([entry for entry in order if entry[0] == "assert"],
                             [("assert", "live purpose"), ("assert", "live purpose")])
            self.assertIn("HIL", confirm.call_args.args[2])

    def test_custom_runner_without_station_parameters_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            released = []
            window.station.release_all_handles = lambda: released.append("released")
            calls = []

            def legacy_runner(purpose_ids, *, target="sim-fpa", out_dir="runs", state_file=None,
                              frames=0, fast=False, skip=False, profile="FPA", log=None):
                # No ``station`` / ``cancel_event`` parameters: must not raise TypeError.
                calls.append((list(purpose_ids), target))
                return {"purposes": [], "status": "ok"}

            window.purpose_runner = legacy_runner
            window.submit = lambda command, result, cancel_event=None: result(command())
            window.purpose_list.item(0).setCheckState(C.Qt.CheckState.Checked)
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                window.purpose_target.setCurrentText("live")
                window.run_selected_purpose()
            self.assertEqual(calls, [(["p01"], "live")])
            self.assertEqual(released, ["released"],
                             "独立会话的自定义 runner 必须先释放本工位句柄以避免 IR_BUSY")

    def test_custom_runner_is_rejected_when_the_gui_session_is_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            released = []
            window.station.release_all_handles = lambda: released.append("released")
            def strict_runner(purpose_ids, *, target="sim-fpa", out_dir="runs",
                              state_file=None, frames=0, fast=False, skip=False, profile="FPA",
                              log=None):
                return {"purposes": [], "status": "ok"}

            window.purpose_runner = strict_runner
            window.submit = lambda command, result, cancel_event=None: result(command())
            window.purpose_list.item(0).setCheckState(C.Qt.CheckState.Checked)
            window.purpose_target.setCurrentText("live")

            window.station.write_uncertain = True
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                with self.assertRaisesRegex(RuntimeError, "write_uncertain"):
                    window.run_selected_purpose()
            self.assertEqual(released, [])
            window.station.write_uncertain = False

            window.station.ownership["detector"].isolated = True
            window.station.ownership["detector"].isolated_reason = "交接未提交即中断"
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                with self.assertRaisesRegex(RuntimeError, "隔离"):
                    window.run_selected_purpose()
            self.assertEqual(released, [])
            window.station.ownership["detector"].isolated = False

    def test_hub_lease_guard_blocks_a_custom_runner_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            hub_port = SimpleNamespace(has_active_leases=lambda: True)
            window.station._hub_port = hub_port
            self.addCleanup(setattr, window.station, "_hub_port", None)

            def strict_runner(purpose_ids, *, target="sim-fpa", out_dir="runs",
                              state_file=None, frames=0, fast=False, skip=False, profile="FPA",
                              log=None):
                return {"purposes": [], "status": "ok"}

            window.purpose_runner = strict_runner
            window.submit = lambda command, result, cancel_event=None: result(command())
            window.purpose_list.item(0).setCheckState(C.Qt.CheckState.Checked)
            window.purpose_target.setCurrentText("live")
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                with self.assertRaisesRegex(RuntimeError, "活跃 Hub 租约"):
                    window.run_selected_purpose()

    def test_submit_binds_the_cancel_event_only_to_the_submitted_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            event = threading.Event()
            window.submit(lambda: {"detector_power": "待读取"}, window.show_equipment,
                          cancel_event=event)
            self.assertIs(window._purpose_cancel_event, event)
            self.assertTrue(window.purpose_cancel.isEnabled())
            self._drain(window)
            self.assertIsNone(window._purpose_cancel_event,
                              "任务完成后必须解除取消句柄")
            self.assertFalse(window.purpose_cancel.isEnabled())

    def test_preview_drain_reserves_the_queue_for_the_deferred_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            runs = []

            class PreviewFuture:
                @staticmethod
                def done():
                    return False

            window.future = PreviewFuture()
            window.preview_job = True
            window.submit(lambda: runs.append("first") or {"detector_power": "ok"},
                          window.show_equipment)
            first = window._queued_action
            self.assertIsNotNone(first, "预览排空期间必须占位队列")
            self.assertFalse(window.controls[0].isEnabled(),
                             "占位期间禁止其它任务插队")
            # A second submission during the drain must NOT replace the reserved job.
            window.submit(lambda: runs.append("second") or {"detector_power": "ok"},
                          window.show_equipment)
            self.assertIs(window._queued_action, first)
            self.assertEqual(runs, [])

    def test_queued_purpose_cannot_be_displaced_by_another_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            runs = []
            events = []

            class FinishedPreview:
                @staticmethod
                def done():
                    return True

                @staticmethod
                def result():
                    return None

            window.future = FinishedPreview()
            window.preview_job = True
            window.result = lambda _value: None
            cancel_event = threading.Event()
            window.submit(lambda: runs.append("purpose"), window.show_purpose_result,
                          cancel_event=cancel_event)
            self.assertIsNotNone(window._queued_action)
            # Preview completion must start the reserved job synchronously inside tick(); a
            # competing submit must never steal the worker slot in a timer gap.
            window.tick()
            self.assertEqual(runs, ["purpose"], "预览完成后必须零间隙启动被占位的任务")
            self.assertIsNotNone(window.future, "被占位任务必须是当前 future")
            self.assertIs(window._purpose_cancel_event, cancel_event,
                          "取消句柄必须绑定到被占位任务")
            self._drain(window)
            self.assertIsNone(window._purpose_cancel_event)

    def test_worker_logs_through_the_thread_safe_signal(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            lines = []
            window.logged.connect(lines.append)
            calls = []

            def legacy_runner(purpose_ids, *, target="sim-fpa", out_dir="runs", state_file=None,
                              frames=0, fast=False, skip=False, profile="FPA", log=None):
                calls.append(target)
                return {"purposes": [], "status": "ok"}

            window.purpose_runner = legacy_runner
            worker = threading.Thread(target=lambda: window._purpose_job(
                ["p01"], None, {"target": "live"}))
            worker.start()
            worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(calls, ["live"])
            self.assertEqual(lines, [], "跨线程 logged.emit 必须排队到 GUI 线程")
            self.app.processEvents()
            self.assertTrue(any("句柄" in line for line in lines),
                            "工作线程必须通过 logged.emit 投递日志")

    def test_purpose_dut_registration_travels_with_the_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            requested = {}

            def runner(ids, **kwargs):
                requested.update(kwargs)
                return {"status": "ok", "purposes": [{"purpose_id": ids[0], "status": "ok",
                                                      "artifacts": None}]}

            window.purpose_runner = runner
            window.purpose_out.setText(str(Path(tmp) / "purposes"))
            window.purpose_dut.setText(" DUT-GUI-007 ")
            window.purpose_list.item(0).setCheckState(C.Qt.CheckState.Checked)
            window.run_selected_purpose()
            window.future.result(timeout=10)
            window.tick()
            self.assertEqual(requested.get("dut_id"), "DUT-GUI-007",
                             "GUI 登记的被测样件必须随请求下发")
            self.window = window

            # An empty field adds nothing, so legacy runners keep their call shape.
            requested.clear()
            window.purpose_dut.setText("   ")
            window.future = None
            window.run_selected_purpose()
            window.future.result(timeout=10)
            window.tick()
            self.assertNotIn("dut_id", requested)

    def test_cancel_routes_the_stop_request_to_the_current_run_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            delivered = []
            window.station.request_stop = lambda: delivered.append("stop") or True
            event = threading.Event()
            window._purpose_cancel_event = event
            window.cancel_running_purpose()
            self.assertTrue(event.is_set(), "取消必须置位 Python 取消事件")
            self.assertEqual(delivered, ["stop"],
                             "取消必须送达当前执行所有者（IR_RequestStop），而不是只置位事件")
            self.assertIn("取消中", window.purpose_status.text())

            # No active run owner: the request is a harmless no-op, never an exception.
            stopped = []
            window.station.request_stop = lambda: stopped.append("no-owner") or False
            window._purpose_cancel_event = threading.Event()
            window.cancel_running_purpose()
            self.assertEqual(stopped, ["no-owner"])
            self.assertNotIn("IR_RequestStop", " ".join(stopped))

    def test_tick_alerts_loudly_when_a_cancel_failed_the_safe_power_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            window.result = lambda _value: None

            class FailingFuture:
                def __init__(self, error):
                    self.error = error

                @staticmethod
                def done():
                    return True

                def result(self):
                    raise self.error

            escalated = RuntimeError("目的已取消，但安全断电失败（电源状态未证实）: cooler_power")
            escalated.cleanup_error = "RuntimeError: cooler_power 关断未通过电流门槛"
            escalated.cancelled = True
            window._purpose_cancel_event = threading.Event()
            window.future = FailingFuture(escalated)
            with patch.object(W.QMessageBox, "critical") as critical:
                window.tick()
            self.assertTrue(critical.called, "安全断电失败必须弹窗告警而不能静默")
            self.assertIn("安全断电失败", window.purpose_status.text())
            self.assertIsNone(window._purpose_cancel_event)

            quiet = PurposeCancelledError("操作员已取消当前目的")
            window._purpose_cancel_event = threading.Event()
            window.future = FailingFuture(quiet)
            with patch.object(W.QMessageBox, "critical") as critical:
                with patch.object(W.QMessageBox, "warning") as warning:
                    window.tick()
            self.assertFalse(critical.called)
            self.assertFalse(warning.called)
            self.assertEqual(window.purpose_status.text(), "已取消")

    def test_closing_the_window_still_alerts_a_failed_safe_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            window.result = lambda _value: None
            escalated = RuntimeError("目的已取消，但安全断电失败（电源状态未证实）: cooler_power")
            escalated.cleanup_error = "RuntimeError: cooler_power 关断未通过电流门槛"
            escalated.cancelled = True

            class FailingFuture:
                def __init__(self, error):
                    self.error = error

                @staticmethod
                def done():
                    return True

                def result(self):
                    raise self.error

            window._purpose_cancel_event = threading.Event()
            window.future = FailingFuture(escalated)
            window.closing = True
            close_calls = []
            original_close = window.close
            window.close = lambda: close_calls.append(True)
            self.addCleanup(setattr, window, "close", original_close)
            with patch.object(W.QMessageBox, "critical") as critical:
                window.tick()
            self.assertTrue(critical.called, "关闭窗口时安全断电失败也必须弹窗告警")
            self.assertEqual(critical.call_args.args[1], "安全断电失败")
            self.assertEqual(close_calls, [True], "告警之后仍必须完成关闭")

            # An ORDINARY body failure whose safe-off also failed must alert the same way.
            ordinary = RuntimeError("purpose body boom")
            ordinary.cleanup_error = "RuntimeError: cooler_power 关断未通过电流门槛"
            window._purpose_cancel_event = threading.Event()
            window.future = FailingFuture(ordinary)
            window.closing = True
            close_calls.clear()
            with patch.object(W.QMessageBox, "critical") as critical:
                window.tick()
            self.assertTrue(critical.called, "普通异常 + 安全断电失败在关闭时也必须告警")
            self.assertEqual(critical.call_args.args[1], "安全断电失败")
            self.assertEqual(close_calls, [True])

            # Body SUCCEEDED but the safe-off failed (the wrapper's own raised exception) must
            # still alert before the window finishes closing.
            clean_body = RuntimeError("cooler_power 关断未通过电流门槛")
            clean_body.cleanup_error = "RuntimeError: cooler_power 关断未通过电流门槛"
            window._purpose_cancel_event = threading.Event()
            window.future = FailingFuture(clean_body)
            window.closing = True
            close_calls.clear()
            with patch.object(W.QMessageBox, "critical") as critical:
                window.tick()
            self.assertTrue(critical.called, "body 成功但安全断电失败也必须告警")
            self.assertEqual(critical.call_args.args[1], "安全断电失败")
            self.assertEqual(close_calls, [True])

    def test_cancel_button_and_close_event_signal_the_running_purpose(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self._window(tmp)
            window._refresh_control_states()
            self.assertFalse(window.purpose_cancel.isEnabled())

            event = threading.Event()
            window._purpose_cancel_event = event
            window._refresh_control_states()
            self.assertTrue(window.purpose_cancel.isEnabled())
            window.purpose_cancel.click()
            self.assertTrue(event.is_set())
            self.assertIn("取消中", window.purpose_status.text())

            second = threading.Event()
            window._purpose_cancel_event = second
            window.future = object()
            window.closeEvent(SimpleNamespace(ignore=lambda: None))
            self.assertTrue(second.is_set(), "关闭窗口必须取消正在运行的目的")
            self.assertTrue(window.closing)

            window.future = None
            window.closing = False
            window._purpose_cancel_event = None


class DetectorWriteInterlock(unittest.TestCase):
    """Codex Major #1 / Claude Minor #3: no register write while the rail is OFF or booting."""

    def _station(self, tmp, hardware, ready_after=0.0):
        cfg = load_station(DEFAULT_STATION)
        cfg["sdk_dir"] = str(SDK_BIN_DIR)
        cfg["output_dir"] = str(Path(tmp) / "runs")
        cfg["detector_boot_wait_sec"] = 0
        cfg["allow_simulated_capture"] = True
        cfg["profile"] = _ensure_profile(tmp, cfg["profile"])
        station = Station(cfg, lambda _m: None)
        station.sdk = hardware
        station.detector_ready_after = time.monotonic() + float(ready_after)
        self.addCleanup(StationHardwareOps._close_station, station)
        return read_profile(cfg["profile"]), station

    def test_gpol_and_timing_refuse_an_off_detector_rail(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware(power_on=False)
            profile, station = self._station(tmp, hardware)
            for call in (lambda: station.set_gpol(1.1),
                         lambda: station.apply_timing({}, profile)):
                with self.subTest(call=call):
                    with self.assertRaisesRegex(RuntimeError, "输出未开启"):
                        call()
            self.assertEqual(hardware.gpol, [])
            self.assertEqual(hardware.applied, [])

    def test_boot_wait_is_honoured_and_cancellable(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            profile, station = self._station(tmp, hardware, ready_after=0.2)
            started = time.monotonic()
            station.set_gpol(1.25)
            self.assertGreaterEqual(time.monotonic() - started, 0.15,
                                    "detector_ready_after 未等待就写寄存器")
            self.assertEqual(len(hardware.gpol), 1)

            station.detector_ready_after = time.monotonic() + 30.0
            event = threading.Event()
            event.set()
            started = time.monotonic()
            with self.assertRaises(PurposeCancelledError):
                station.apply_timing({}, profile, cancel_event=event)
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual(len(hardware.applied), 0)

    def test_preset_cancel_blocks_every_write_even_with_an_elapsed_boot_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            profile, station = self._station(tmp, hardware, ready_after=-5.0)
            event = threading.Event()
            event.set()
            for call in (lambda: station.set_gpol(1.1, cancel_event=event),
                         lambda: station.apply_timing({}, profile, cancel_event=event),
                         lambda: station.initialize_detector(
                             list(station.config["steps"]), station.config["settings"],
                             profile, cancel_event=event)):
                with self.subTest(call=call):
                    with self.assertRaises(PurposeCancelledError):
                        call()
            self.assertEqual(hardware.gpol, [])
            self.assertEqual(hardware.applied, [])
            self.assertFalse(station.write_uncertain,
                             "尚未写入任何寄存器时取消不得标记 write_uncertain")

    def test_cancel_between_initialize_steps_marks_a_partial_write_uncertain(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = threading.Event()

            class CancelAfterTwo(FakeHardware):
                def apply(self, frames, progress, device_id, device_cfg):
                    super().apply(frames, progress, device_id, device_cfg)
                    if len(self.applied) >= 2:
                        event.set()

            hardware = CancelAfterTwo()
            profile, station = self._station(tmp, hardware)
            steps = list(station.config["steps"])
            with self.assertRaises(PurposeCancelledError):
                station.initialize_detector(steps, station.config["settings"], profile,
                                            cancel_event=event)
            self.assertEqual([device for device, _wire in hardware.applied],
                             [station.config["roles"]["detector"]["device"]] * 2,
                             "取消必须发生在下一步写入之前")
            self.assertTrue(station.write_uncertain, "部分写入后取消必须 fail-closed")
            self.assertEqual(station.state, "AWAITING_RETEST_DECISION")

    def test_release_all_handles_refuses_active_hub_leases(self):
        with tempfile.TemporaryDirectory() as tmp:
            hardware = FakeHardware()
            _profile, station = self._station(tmp, hardware)
            station._hub_port = SimpleNamespace(has_active_leases=lambda: True)
            with self.assertRaisesRegex(RuntimeError, "活跃 Hub 租约"):
                station.release_all_handles()
            self.assertEqual(hardware.closed, 0)
            self.assertIs(station.sdk, hardware)

            station._hub_port = SimpleNamespace(has_active_leases=lambda: False)
            self.assertTrue(station.release_all_handles())
            self.assertEqual(hardware.closed, 1)
            station.sdk = hardware


class RunArchiveSafety(unittest.TestCase):
    """Codex Major #5 / Claude Minor #4: RUNNING survives archiving, archive errors never mask."""

    def _station(self, tmp, *, fail_apply=False):
        if not (SDK_BIN_DIR / "IR_station.dll").is_file():
            self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
        cfg = load_station(DEFAULT_STATION)
        cfg["sdk_dir"] = str(SDK_BIN_DIR)
        cfg["output_dir"] = str(Path(tmp) / "runs")
        cfg["raw_source"] = str(_ensure_raw_source(tmp))
        cfg["profile"] = _ensure_profile(tmp, cfg["profile"])
        cfg["allow_simulated_capture"] = True
        cfg["detector_boot_wait_sec"] = 0
        cfg["settings"] = {**cfg["settings"], "frames": 2, "discard": 0}
        bench = Bench(cfg)
        bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                        "set_current": 2.0, "voltage": 12.0, "current": 0.25}
        if fail_apply:
            def apply(*_args):
                raise TimeoutError("COM5 write timeout")
            bench.apply = apply
        else:
            bench.apply = lambda *_a: None
        station = Station(cfg, lambda _m: None)
        station.sdk = bench
        return cfg, station

    def test_write_failure_keeps_running_until_the_archive_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, station = self._station(tmp, fail_apply=True)
            seen = []
            original = station._archive_result

            def spy(attempt, report):
                seen.append((station.state, report["station_state"], station.write_uncertain))
                return original(attempt, report)

            station._archive_result = spy
            try:
                with self.assertRaises(TimeoutError):
                    station.run(["sample"], cfg["settings"], cfg["profile"])
                state_after = station.state
            finally:
                station.close()
            self.assertEqual(seen, [("RUNNING", "AWAITING_RETEST_DECISION", True)],
                             "写失败后归档期间必须保持 RUNNING")
            self.assertEqual(state_after, "AWAITING_RETEST_DECISION")
            self.assertTrue(station.write_uncertain)

    def test_archive_failure_does_not_mask_the_original_run_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, station = self._station(tmp, fail_apply=True)

            def boom(_attempt, _report):
                raise OSError("disk full")

            station._archive_result = boom
            try:
                with self.assertRaisesRegex(TimeoutError, "COM5 write timeout"):
                    station.run(["sample"], cfg["settings"], cfg["profile"])
                self.assertEqual(station.state, "AWAITING_RETEST_DECISION")
                self.assertTrue(station.write_uncertain)
            finally:
                station.close()

    def test_archive_failure_without_a_run_error_still_surfaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, station = self._station(tmp)

            def boom(_attempt, _report):
                raise OSError("disk full")

            station._archive_result = boom
            try:
                with self.assertRaisesRegex(OSError, "disk full"):
                    station.run(["sample"], cfg["settings"], cfg["profile"])
                self.assertEqual(station.state, "READY")
            finally:
                station.close()


class StationWidePreflight(unittest.TestCase):
    """Codex Blocker: ``assert_operable`` is the single station-wide hardware preflight."""

    @staticmethod
    def _station(tmp):
        cfg = load_station(DEFAULT_STATION)
        cfg["sdk_dir"] = str(SDK_BIN_DIR)
        cfg["output_dir"] = str(Path(tmp) / "runs")
        station = Station(cfg, lambda _m: None)
        return cfg, station

    def test_assert_operable_rejects_busy_isolated_or_uncertain_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            _cfg, station = self._station(tmp)
            try:
                self.assertTrue(station.assert_operable("probe"))
                for state in ("PAUSED", "RUNNING", "HANDOFF_PENDING", "TEARDOWN", "CLOSED"):
                    with self.subTest(state=state):
                        station.state = state
                        with self.assertRaisesRegex(RuntimeError, state):
                            station.assert_operable("probe")
                station.state = "READY"
                station._in_native_recipe = True
                with self.assertRaisesRegex(RuntimeError, "READY"):
                    station.assert_operable("probe")
                station._in_native_recipe = False
                station.write_uncertain = True
                with self.assertRaisesRegex(RuntimeError, "write_uncertain"):
                    station.assert_operable("probe")
                self.assertTrue(station.assert_operable("probe", check_write_uncertain=False))
                station.write_uncertain = False
                station.ownership["detector"].isolated = True
                station.ownership["detector"].isolated_reason = "交接未提交即中断"
                with self.assertRaisesRegex(RuntimeError, "隔离"):
                    station.assert_operable("probe")
            finally:
                station.state = "READY"
                station.close()


class PurposePreflightBeforePowerCycle(unittest.TestCase):
    """Codex Blocker: ``run_with_power_cycle`` preflights before ANY hardware/power command."""

    @staticmethod
    def _context(station):
        from purposes import common as purpose_common

        ctx = SimpleNamespace(
            station=station,
            provider=SimpleNamespace(),
            config={"roles": {}},
            audit=[],
            cleanup_error=None,
            cancel_event=None,
        )
        ctx.log = lambda _m: None
        ctx.close_detector = lambda: (_ for _ in ()).throw(AssertionError("close 不得被调用"))
        ctx.power = lambda role: {"enabled": True, "current": 0.25}
        ctx.output = lambda role, enabled: (_ for _ in ()).throw(
            AssertionError(f"预检失败后禁止下发电源命令 {role}={enabled}"))
        ctx.check_cancelled = lambda *a, **k: None
        ctx.check_cancel = lambda *a, **k: None
        return purpose_common, ctx

    def test_isolated_role_blocks_the_cycle_before_any_output(self):
        station = Station({}, lambda _m: None)
        station.ownership["detector"] = RoleOwnership.from_role(
            "detector", {"device": "det", "mode": "managed"})
        station.ownership["detector"].isolated = True
        station.ownership["detector"].isolated_reason = "交接未提交即中断"
        purpose_common, ctx = self._context(station)
        with self.assertRaisesRegex(RuntimeError, "隔离"):
            purpose_common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertEqual(ctx.audit, [], "预检失败禁止写入上下电审计")

    def test_paused_station_blocks_the_cycle_before_any_output(self):
        station = Station({}, lambda _m: None)
        station.state = "PAUSED"
        purpose_common, ctx = self._context(station)
        with self.assertRaisesRegex(RuntimeError, "PAUSED"):
            purpose_common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertEqual(ctx.audit, [])

    def test_write_uncertain_blocks_the_cycle_before_any_output(self):
        station = Station({}, lambda _m: None)
        station.write_uncertain = True
        purpose_common, ctx = self._context(station)
        with self.assertRaisesRegex(RuntimeError, "write_uncertain"):
            purpose_common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertEqual(ctx.audit, [])


class LiveGuiPreflight(unittest.TestCase):
    """Codex Blocker: the live GUI handoff preflights the authoritative Station first."""

    def setUp(self):
        self.app = W.QApplication.instance() or W.QApplication([])

    def test_live_gui_run_rejected_before_any_power_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_station(DEFAULT_STATION)
            cfg["output_dir"] = str(Path(tmp) / "runs")
            window = Window(cfg)
            window.poll.stop()
            self.addCleanup(window.close)
            window.purpose_list.item(0).setCheckState(C.Qt.CheckState.Checked)
            window.purpose_target.setCurrentText("live")
            calls = []
            window.purpose_runner = lambda ids, **kwargs: calls.append(kwargs)
            window.submit = lambda command, result, cancel_event=None: result(command())
            with patch.object(W.QMessageBox, "question",
                              return_value=W.QMessageBox.StandardButton.Yes):
                window.station.ownership["cooler_power"].isolated = True
                window.station.ownership["cooler_power"].isolated_reason = "交接未提交即中断"
                with self.assertRaisesRegex(RuntimeError, "隔离"):
                    window.run_selected_purpose()
                self.assertEqual(calls, [], "预检失败后不得调用目的引擎")

                window.station.ownership["cooler_power"].isolated = False
                window.station.state = "PAUSED"
                with self.assertRaisesRegex(RuntimeError, "PAUSED"):
                    window.run_selected_purpose()
                self.assertEqual(calls, [])
                window.station.state = "READY"

                window.station.write_uncertain = True
                with self.assertRaisesRegex(RuntimeError, "write_uncertain"):
                    window.run_selected_purpose()
                self.assertEqual(calls, [])
                window.station.write_uncertain = False


class HilAcceptStep4Hygiene(unittest.TestCase):
    """``python -O`` must never strip acceptance checks, and no repo sample RAW is required."""

    def test_no_bare_assert_statement_survives_optimisation(self):
        source = Path(hil_accept_step4.__file__).read_text(encoding="utf-8")
        bare = [node.lineno for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Assert)]
        self.assertEqual(bare, [], f"hil_accept_step4.py 仍存在 assert（行号 {bare}）")
        self.assertTrue(callable(hil_accept_step4._require))
        with self.assertRaises(RuntimeError):
            hil_accept_step4._require(False, "boom")
        self.assertIsNone(hil_accept_step4._require(True, "boom"))
        # No repository sample RAW path may remain as a default.
        self.assertFalse([line for line in source.splitlines()
                          if "tc002a_640" in line and "Path(" in line])

    def test_raw_replay_source_synthesises_only_when_unspecified(self):
        with patch.dict(os.environ, {"IR_RAW_SOURCE_DIR": ""}):
            with hil_accept_step4.raw_replay_source(None) as replay:
                self.assertTrue((replay / "frames.raw").is_file())
                self.assertTrue((replay / "frames.csv").is_file())
                self.assertGreater((replay / "frames.raw").stat().st_size, 0)
                self.assertTrue(Path(replay).is_absolute(), "station JSON 只写入绝对路径")
                generated = Path(replay)
            self.assertFalse(generated.exists(), "临时合成 RAW 目录必须被清理")

            # An explicitly provided but missing source is a hard error, never a silent substitution.
            missing = Path(tempfile.gettempdir()) / "ir_hil_missing_tc002a_640"
            self.assertFalse(missing.exists())
            with self.assertRaises(FileNotFoundError):
                with hil_accept_step4.raw_replay_source(missing):
                    self.fail("缺失的显式 RAW 源不得生成替代数据")
            with patch.dict(os.environ, {"IR_RAW_SOURCE_DIR": str(missing)}):
                with self.assertRaises(FileNotFoundError):
                    with hil_accept_step4.raw_replay_source(None):
                        self.fail("IR_RAW_SOURCE_DIR 指向缺失目录时必须报错")
            with patch.dict(os.environ, {"IR_RAW_SOURCE_DIR": "relative_missing_dir"}):
                with self.assertRaises(FileNotFoundError):
                    with hil_accept_step4.raw_replay_source(None):
                        self.fail("相对路径也必须 resolve 后校验")

            # A real directory is used verbatim (resolved) and never deleted.
            with tempfile.TemporaryDirectory() as tmp:
                real = Path(tmp) / "raw_replay"
                real.mkdir()
                with hil_accept_step4.raw_replay_source(real) as replay:
                    self.assertEqual(Path(replay), real.resolve())
                    self.assertTrue(Path(replay).is_absolute())
                self.assertTrue(real.is_dir(), "显式提供的真实 RAW 目录不得被删除")

    def test_gui_resolves_the_summary_via_latest_manifest(self):
        from gui import latest_summary_path

        self.assertIsNone(latest_summary_path(None))
        self.assertIsNone(latest_summary_path(""))
        with tempfile.TemporaryDirectory() as tmp:
            purpose_dir = Path(tmp) / "p01"
            attempt_dir = purpose_dir / "attempts" / "attempt_002"
            attempt_dir.mkdir(parents=True)
            attempt_summary = attempt_dir / "summary.json"
            attempt_summary.write_text("{}", encoding="utf-8")

            # No manifest yet -> legacy fallback to the root summary.
            self.assertEqual(latest_summary_path(str(purpose_dir)), purpose_dir / "summary.json")
            # An attempt dir always resolves to its own exact summary (what the run returned).
            self.assertEqual(latest_summary_path(str(attempt_dir)), attempt_summary)

            # A manifest pointer wins for a purpose root dir, even when the root summary is
            # missing or stale (the root view is only a convenience mirror).
            (purpose_dir / "latest.json").write_text(json.dumps({
                "attempt_id": "attempt_002",
                "attempt_dir": str(attempt_dir),
                "summary_json": str(attempt_summary),
            }), encoding="utf-8")
            self.assertEqual(latest_summary_path(str(purpose_dir)), attempt_summary)
            self.assertFalse((purpose_dir / "summary.json").exists())

            (purpose_dir / "summary.json").write_text(
                json.dumps({"attempt_id": "attempt_001"}), encoding="utf-8")
            self.assertEqual(latest_summary_path(str(purpose_dir)), attempt_summary)

            # A corrupt/empty manifest degrades to the root summary instead of raising.
            (purpose_dir / "latest.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(latest_summary_path(str(purpose_dir)), purpose_dir / "summary.json")

    def test_gui_review_of_the_resolved_summary_writes_an_attempt_sidecar(self):
        ctx_out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        purpose_dir = ctx_out / "p01"
        attempt_dir = purpose_dir / "attempts" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        attempt_summary = attempt_dir / "summary.json"
        payload = {"meta": {"purpose_id": "p01"}, "status": "ok", "attempt_id": "attempt_001",
                   "attempt_dir": str(attempt_dir)}
        text = json.dumps(payload, ensure_ascii=False)
        attempt_summary.write_text(text, encoding="utf-8")
        (attempt_dir / "report.md").write_text("# p01" + chr(10), encoding="utf-8")
        (purpose_dir / "latest.json").write_text(json.dumps({
            "schema_version": 2, "attempt_id": "attempt_001",
            "attempt_dir": "attempts/attempt_001",
            "summary_json": "attempts/attempt_001/summary.json",
        }), encoding="utf-8")
        manifest_before = (purpose_dir / "latest.json").read_bytes()
        measurement_before = attempt_summary.read_bytes()

        from gui import latest_summary_path
        from purposes import common as purpose_common

        target = latest_summary_path(str(purpose_dir))
        self.assertEqual(target, attempt_summary)
        result = purpose_common.record_manual_review(target, decision="pass", operator="操作员 A")
        self.assertFalse(result["latest_synced"], "复核不得移动 latest 指针")
        self.assertEqual(attempt_summary.read_bytes(), measurement_before,
                         "复核不得改写测量 summary")
        self.assertEqual((purpose_dir / "latest.json").read_bytes(), manifest_before)
        sidecar = json.loads((attempt_dir / "manual_review.json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["manual_review"]["operator"], "操作员 A")
        view = purpose_common.load_manual_review(target)
        self.assertEqual(view["source"], "sidecar")
        self.assertEqual(view["manual_review"]["decision"], "pass")


class CaseAProductPowerReadOnly(unittest.TestCase):
    """Step4 Case A must leave product rails unchanged and rely on the SDK for mock tests."""

    class _FakeProc:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _config(self, tmp):
        return {
            "sdk_dir": str(Path(tmp) / "sdk"),
            "roles": {
                "detector_power": {"device": "dp100_main", "channel": 1},
                "cooler_power": {"device": "udp6730_main", "channel": 1},
                "dmm": {"device": "dmm_main"},
            },
            "devices": {
                "dp100_main": {"driver": "external-power",
                               "connection": {"driver_path": "bridge.dll", "driver_id": "dp100",
                                              "driver_config": {}}},
                "udp6730_main": {"driver": "udp6730",
                                 "connection": {"port": "COM6", "baud_rate": 9600}},
                "dmm_main": {"driver": "dmm6500",
                             "connection": {"visa_resource": "USB::FAKE::INSTR"}},
            },
        }

    def _replay(self, tmp):
        replay = Path(tmp) / "replay"
        replay.mkdir()
        (replay / "frames.raw").write_bytes(b"\\x00\\x00" * 8)
        (replay / "frames.csv").write_text(
            "frame_index,width,height,stride_bytes,pixel_format,bit_depth,endianness,sequence,"
            "timestamp_ns,time_origin,lost_frames\\n0,2,2,4,RAW16_LE,16,little,1,20000000,1,0\\n",
            encoding="utf-8")
        return replay

    def _patches(self, tmp, recipes, runs):
        import hil_accept_step4 as hil

        class FakeSubprocess:
            @staticmethod
            def run(argv, **_kwargs):
                argv = [str(item) for item in argv]
                is_run = "--run" in argv
                recipe_path = Path(argv[argv.index("--recipe") + 1])
                recipes.append(json.loads(recipe_path.read_text(encoding="utf-8")))
                runs.append(argv)
                if is_run:
                    out = Path(argv[argv.index("--output") + 1])
                    out.mkdir(parents=True, exist_ok=True)
                    (out / "result.json").write_text(json.dumps({
                        "run_status": "COMPLETED", "cleanup_status": 0, "command_ok": True,
                    }), encoding="utf-8")
                    return CaseAProductPowerReadOnly._FakeProc(0, "ok")
                return CaseAProductPowerReadOnly._FakeProc(10, "", "IR_UNSUPPORTED")

        class FakeStation:
            def __init__(self, _cfg, _log):
                pass

            def telemetry(self):
                return {"detector_power": {"enabled": True}, "cooler_power": {"enabled": False}}

            def close(self):
                pass

        return (patch.object(hil, "subprocess", FakeSubprocess),
                patch.object(hil, "Station", FakeStation))

    def test_default_case_a_runs_through_station_without_a_recipe_cli(self):
        """Default product Case A: distinct DP100/UDP6730 rails, DMM before the capture, no Recipe."""
        import hil_accept_step4 as hil
        from bench import Bench

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = self._config(temp)
        cfg["profile"] = _ensure_profile(temp, str(Path(temp) / "detector.jsonc"))
        cfg["settings"] = {"frames": 2, "discard": 0}

        replay = Path(temp) / "replay_station"
        replay.mkdir()
        (replay / "frames.raw").write_bytes(bytes(16))  # two 2x2 RAW16 frames
        header = ("frame_index,width,height,stride_bytes,pixel_format,bit_depth,endianness,"
                  "sequence,timestamp_ns,time_origin,lost_frames")
        rows = [header,
                "0,2,2,4,RAW16_LE,16,little,1,20000000,1,0",
                "1,2,2,4,RAW16_LE,16,little,2,40000000,1,0"]
        (replay / "frames.csv").write_text(chr(10).join(rows) + chr(10), encoding="utf-8")

        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(replay), "camera": "FX3"})
        self.addCleanup(bench.close)
        order, state = [], {"capture_started": False}

        def read_power(_device_id, _cfg, channel):
            order.append(("power", channel))
            return {"enabled": False, "voltage": 0.0, "current": 0.0}

        def read_dmm(_device_id, _cfg):
            # The historical CLI read the DMM *before* any frame was captured; keep that order.
            assert state["capture_started"] is False, "DMM 必须在采集之前读回"
            order.append(("dmm", None))
            return 0.6125

        bench.read_power = read_power
        bench.read_dmm = read_dmm
        original_start = bench.start_camera

        def start_camera(*args, **kwargs):
            state["capture_started"] = True
            return original_start(*args, **kwargs)

        bench.start_camera = start_camera

        recipes, runs = [], []
        sub_patch, _station_patch = self._patches(temp, recipes, runs)
        with (sub_patch, patch.dict(os.environ, {"IR_RAW_SOURCE_DIR": ""}),
              patch.object(hil, "write_synthetic_raw_replay", return_value=replay) as make_replay):
            result = hil.run_case_a_station(cfg, Path(temp) / "out", bench=bench)
        make_replay.assert_called_once()

        self.assertEqual(recipes, [], "默认 Case A 不得生成产品 Recipe")
        self.assertEqual([argv for argv in runs if "--run" in argv], [],
                         "默认 Case A 不得调用原生 CLI")
        self.assertEqual(result["engine"], "station")
        self.assertNotIn("cli_result", result, "不得伪造 Recipe 结果")
        self.assertNotIn("run_status", result)
        self.assertEqual(result["channels"], {"detector_power": 1, "cooler_power": 1})
        self.assertEqual(result["enabled_before"],
                         {"detector_power": False, "cooler_power": False})
        self.assertEqual(result["enabled_before"], result["enabled_after"])
        self.assertEqual(result["dmm_before_capture_v"], 0.6125, "采集前必须读回 DMM")
        self.assertFalse(result["leases_created"])
        self.assertEqual(result["capture"]["status"], "ok")
        self.assertEqual(result["capture"]["valid_frames"], 2)
        self.assertEqual(result["archived"]["valid_frames"], 2)
        self.assertFalse(result["archived"]["raw_archived"])
        dmm_index = [index for index, call in enumerate(order) if call[0] == "dmm"]
        self.assertEqual(len(dmm_index), 1, order)
        self.assertEqual([call[0] for call in order[:2]], ["power", "power"], order)
        self.assertLess(dmm_index[0], 3, order)

    def test_default_case_a_rejection_does_not_start_case_b_restoration(self):
        import hil_accept_step4 as hil

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = self._config(temp)
        rail = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0}
        with (patch.object(hil, "USE_ROOT", temp),
              patch.object(hil, "load_station", return_value=cfg),
              patch.object(hil, "git_head", return_value="test"),
              patch.object(hil, "Station") as station_factory,
              patch.object(hil, "run_case_a_station", side_effect=RuntimeError("Case A refused")),
              patch.object(hil, "mock_power_coverage_note") as mock_write):
            snapshot = station_factory.return_value
            snapshot.telemetry.return_value = {"detector_power": rail, "cooler_power": rail,
                                               "dmm": 0.6125}
            with self.assertRaisesRegex(RuntimeError, "Case A refused"):
                hil.main([])
        station_factory.assert_called_once()
        snapshot.close.assert_called_once()
        snapshot.output.assert_not_called()
        mock_write.assert_not_called()

    def test_default_case_a_requires_a_dmm_role(self):
        import hil_accept_step4 as hil

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = self._config(temp)
        cfg["profile"] = _ensure_profile(temp, str(Path(temp) / "detector.jsonc"))
        cfg["settings"] = {"frames": 2, "discard": 0}
        cfg["roles"].pop("dmm")
        before = copy.deepcopy(cfg)
        with self.assertRaisesRegex(RuntimeError, "DMM 角色"):
            hil.run_case_a_station(cfg, Path(temp) / "out", self._replay(temp))
        self.assertEqual(cfg, before, "拒绝不得改写调用方 cfg")

    def test_default_step4_mock_field_points_at_sdk_coverage_without_a_claim(self):
        """The retired App mock Recipe path is reported as SDK-owned, never as an App pass."""
        import hil_accept_step4 as hil

        note = hil.mock_power_coverage_note()
        self.assertEqual(note["engine"], "sdk-ctest")
        self.assertFalse(note["executed_here"])
        self.assertEqual(note["covered_by"],
                         ["power_tcp", "virtual_station_hil",
                          "recipe_flow"])
        for fabricated in ("cli_result", "run_recipe", "run_status", "cleanup_status"):
            self.assertNotIn(fabricated, note, f"不得伪造 {fabricated}")
        self.assertIn("未在此声明通过", note["statement"])

    def test_default_step4_with_stubbed_first_half_still_enters_case_b(self):
        """No mock DLL / no ir_run_recipe: a stubbed Case A must still lead into Case B."""
        import hil_accept_step4 as hil

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = self._config(temp)
        rail = {"enabled": False, "set_voltage": 12.0, "set_current": 2.0}

        class _EnteredCaseB(RuntimeError):
            pass

        class _StubStation:
            def __init__(self, _cfg, _log=None):
                pass

            def telemetry(self):
                return {"detector_power": dict(rail), "cooler_power": dict(rail),
                        "dmm": 0.6125}

            def release_detector(self):
                raise _EnteredCaseB("Case B started")

            def close(self):
                pass

        with (patch.object(hil, "USE_ROOT", temp),
              patch.object(hil, "load_station", return_value=cfg),
              patch.object(hil, "git_head", return_value="test"),
              patch.object(hil, "Station", _StubStation),
              patch.object(hil, "run_case_a_station",
                           return_value={"engine": "station", "refused": None}) as case_a,
              patch.object(hil.subprocess, "run") as cli_run):
            with self.assertRaises(_EnteredCaseB):
                hil.main([])
        case_a.assert_called_once()
        cli_run.assert_not_called()

    def test_case_b_is_kept_after_the_mock_path_removal(self):
        import hil_accept_step4 as hil

        import inspect
        source = inspect.getsource(hil.main)
        self.assertIn("Case B: Python Station HIL", source, "Case B 必须保留在主流程")
        self.assertIn("B1: Dual-supply power-off", source)
        self.assertFalse(hasattr(hil, "run_case_a_mock_power_write"),
                         "App 不再重复执行 SDK 已覆盖的 mock Recipe 写路径")
        self.assertFalse(hasattr(hil, "build_native_cli_station"),
                         "原生 CLI 静态探测改由 SDK power_tcp 覆盖")
