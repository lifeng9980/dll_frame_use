"""Offline Phase 1 acceptance through the SDK ABI and loopback instrument simulators."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error
import urllib.request
import copy
import csv
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unittest

import json5
import numpy as np

from analysis_api import compute_frame_stats, compute_noise3d_org, evaluate_gb_maps, evaluate_gjb_maps
from app import DEFAULT_STATION, Station, W, Window
from bench import Bench
from config_loader import canonical_endpoint_key, load_analysis_config, load_feature_table, load_station, normalize_station_config
from powers import expect_rating
from ports import HubInstrumentPort
from test_app import Blackbody, Dmm6500, It6332a, SDK_BIN_DIR, _serve_lines

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config"
TOKEN = "phase1-test-token"
ADMIN_TOKEN = "phase1-admin-token"


def read_jsonc(path):
    return json5.loads(path.read_text(encoding="utf-8-sig"), allow_duplicate_keys=False)


class Phase1(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.resources = self.enterContext(ExitStack())
        self.dev = {}

    def test_config_templates_and_validation(self):
        bench_path = CONFIG / "bench.example.jsonc"
        split = load_station(bench_path, "split_station")
        fpa = load_station(bench_path, "fpa_station")
        self.assertEqual(split["roles"]["blackbody"]["mode"], "manual")
        detector = fpa["roles"]["detector_power"]
        cooler = fpa["roles"]["cooler_power"]
        self.assertEqual((detector["channel"], detector["expected_current_a"]), (2, 1.5))
        self.assertEqual((cooler["channel"], cooler["expected_current_a"]), (1, 2.0))
        # Use the real template only for identities and roles, never open its hardware endpoints.
        template_station = Station({**fpa, "output_dir": str(self.temp)}, lambda _msg: None)
        self.assertEqual(template_station._power_depends_on("cooler_power"),
                         {"resource_type": "power", "device_id": "it6332a_shared", "channel": 2})
        self.assertEqual(Path(fpa["sdk_dir"]).resolve(), (ROOT.parent / "dll_frame/实验/build-release/bin").resolve())
        self.assertTrue(Path(fpa["profile"]).is_file())
        instrument = self._sim("it6332a_shared", "it6332a", It6332a())
        instrument.voltage[:2] = [12.0, 12.0]
        instrument.current_limit[:2] = [2.0, 1.5]
        off_order = []
        instrument.on_output_changed = lambda channel, enabled: off_order.append(channel) if not enabled else None
        roles = {"detector_power": detector, "cooler_power": cooler}
        hub = self._hub(topology={"roles": roles})
        station = self._station(self._port(hub, "fpa"), roles=roles)
        station.output("cooler_power", True)
        station.output("detector_power", True)
        self.assertLess(hub._shutdown_rank(("power", "it6332a_shared", 2)),
                        hub._shutdown_rank(("power", "it6332a_shared", 1)))
        self.assertEqual(station.safe_shutdown()["shutdown"], ["detector_power", "cooler_power"])
        self.assertEqual(off_order, [2, 1])
        raw = read_jsonc(bench_path)
        raw["systems"]["split_station"]["blackbody"]["device"] = None
        self.assertIsNone(normalize_station_config(raw, system_id="split_station")["roles"]["blackbody"]["device"])
        raw["devices"].append(dict(raw["devices"][1], id="aliased", port="com6"))
        with self.assertRaisesRegex(ValueError, "端点冲突"):
            normalize_station_config(raw, system_id="split_station")

        plan_path = CONFIG / "plans/gpol_gjb.jsonc"
        plan = read_jsonc(plan_path)
        self.assertEqual(plan["schema_version"], 1)
        self.assertIs(plan["archive_raw"], False)
        self.assertEqual(plan["gpol_sweep"]["points"], [2.5, 2.6, 2.7, 2.8, 2.9])
        self.assertEqual(plan["gjb_eval"]["temperatures_c"], {"v1_vn1": 20.0, "v2": 35.0, "vm": 27.5})
        analysis_path = plan_path.parent / plan["gjb_eval"]["analysis_config"]
        self.assertEqual(load_analysis_config(analysis_path).calc_params.vmax_per_count, 60000.0)
        invalid = read_jsonc(analysis_path)
        invalid["calc_params"]["vmax_per_count"] = 2.0
        modified = self.temp / "invalid.json"
        modified.write_text(json.dumps(invalid), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "vmax_per_count"):
            load_analysis_config(modified)

        feature_path = CONFIG / "features/tc002a.jsonc"
        self.assertEqual(load_feature_table(feature_path).model, "TC002A")
        for mutation, error in [
            (lambda nodes: nodes[0].update(invalidates=["Missing"]), "invalidates"),
            (lambda nodes: next(n for n in nodes if n["name"] == "UpCol")["binding"].update(bit_offset=0), "重叠"),
        ]:
            with self.subTest(error=error):
                invalid = read_jsonc(feature_path)
                mutation(invalid["features"])
                modified.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    load_feature_table(modified)

    def _sim(self, name, driver, instrument, delimiter=b"\n"):
        srv, port, stop, thread = _serve_lines(instrument.handle, delimiter)

        def close():
            stop.set()
            srv.close()
            thread.join(2)

        self.resources.callback(close)
        self.dev[name] = {
            "driver": driver, "shared": True, "source": "simulated",
            "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": port, "timeout_ms": 250},
        }
        if driver == "pcn7-lt":
            self.dev[name]["connection"]["head"] = 0
        return instrument

    def _power(self, instrument=None):
        instrument = self._sim("power", "it6332a", instrument or It6332a())
        instrument.voltage[:2] = [12.0, 12.0]
        instrument.current_limit[:2] = [2.0, 2.0]
        return instrument

    def _hub(self, *, ledger=None, topology=None, **kwargs):
        from bench_hub import BenchHub

        hub = BenchHub({"sdk_dir": str(SDK_BIN_DIR), "devices": self.dev, **(topology or {})},
                       port=0, token=TOKEN, admin_token=ADMIN_TOKEN,
                       ledger_path=ledger or self.temp / "hub_ledger.json",
                       watchdog_interval_s=0.05, **kwargs)
        self.resources.callback(hub.close)
        hub.start()
        return hub

    def _port(self, hub, name, *, token=TOKEN, ttl=5.0):
        port = HubInstrumentPort(hub.url, token, name, lease_ttl_s=ttl, timeout_s=2)
        self.resources.callback(port.close)
        return port

    def _eventually(self, condition, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.025)
        self.assertTrue(condition(), "condition did not become true before deadline")

    def _station(self, port=None, roles=None, *, run_dir="runs"):
        cfg = {
            "sdk_dir": str(SDK_BIN_DIR), "output_dir": str(self.temp / run_dir),
            "devices": copy.deepcopy(self.dev),
            "roles": roles or {"detector_power": {"device": "power", "channel": 1, "mode": "managed"}},
        }
        station = Station(cfg, lambda _msg: None, hub_port=port)
        self.resources.callback(station.close)
        return station

    def _raw(self):
        raw = self.temp / "raw"
        raw.mkdir()
        np.arange(8 * 4 * 4, dtype="<u2").tofile(raw / "frames.raw")
        with (raw / "frames.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                             "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
            for i in range(8):
                writer.writerow([i, 4, 4, 8, "RAW16_LE", 16, "little", i + 1, (i + 1) * 20_000_000, 1, 0])
        return str(raw)

    def test_three_modes_pv_and_no_raw_archive(self):
        power = self._power()
        power.output[0] = True
        hub = self._hub()
        attach = self._station(self._port(hub, "attach"), {
            "detector_power": {"device": "power", "channel": 1, "mode": "attach"},
        })
        attach.config["capture_requires_detector_power"] = True
        with self.assertRaises(PermissionError):
            attach.output("detector_power", False)
        self.assertEqual(attach.supply("detector_power").power_off_commands, 0)
        self.assertTrue(power.output[0])
        self.assertEqual(attach.telemetry()["detector_power"]["enabled"], True)
        self.assertEqual(attach.supply("detector_power").observation.snapshot()["severity"], "NO_ALARM")

        manual = self._station(roles={"detector_power": {"device": None, "mode": "manual"}})
        profile = self.temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        manual.config.update(raw_source=self._raw(), capture_requires_detector_power=True)
        settings = {"frames": 2, "discard": 0}
        _, report, path = manual.run([], settings, profile, archive_raw=False, manual_confirmed=True)
        self.assertEqual(report["status"], "ok")
        obs = report["power_observations"]["detector_power"]
        self.assertEqual((obs["severity"], obs["alarm_status"]), ("MINOR", "MANUAL_OVERRIDE"))
        self.assertFalse((path / "frames.raw").exists())
        self.assertFalse((path / "frames.csv").exists())
        self.assertIs(json.loads((path / "result.json").read_text(encoding="utf-8"))["raw_archived"], False)
        manual.close()

        power.output[0] = False
        with self.assertRaises(RuntimeError):
            attach.run([], settings, profile)
        reports = [json.loads(p.read_text(encoding="utf-8"))
                   for p in Path(attach.config["output_dir"]).glob("**/result.json")]
        self.assertIn("inconclusive", [report["status"] for report in reports])
        hub.close()
        managed = self._station(self._port(hub, "managed"))
        with self.assertRaises(ConnectionError):
            managed.output("detector_power", True)
        self.assertEqual(managed.ownership["detector_power"].mode, "managed")
        self.assertIsNone(managed.sdk, "shared instruments must not fall back to a direct handle")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as offline:
            offline.bind(("127.0.0.1", 0))
            direct = self._station()
            direct.config["devices"]["power"]["shared"] = False
            direct.config["devices"]["power"]["connection"]["tcp_port"] = offline.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, "IR_OpenDevice"):
                direct.output("detector_power", True)
            self.assertEqual(direct.ownership["detector_power"].mode, "managed")

    def test_real_analysis_gjb_gb_noise3d_and_denominators(self):
        cfg = load_analysis_config(CONFIG / "analysis/gjb_tc002a.jsonc")
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR)})
        self.resources.callback(bench.close)
        rng = np.random.default_rng(101)
        offsets = rng.integers(-25, 26, (16, 16))
        frames = [
            (base + offsets + rng.integers(-6, 7, (24, 16, 16))).astype(np.uint16)
            for base in (26000, 34000, 30000)
        ]
        v1, v2, vm = [compute_frame_stats(bench.analysis, group, sample_std=0)[0] for group in frames]
        vn = compute_frame_stats(bench.analysis, frames[0], sample_std=0)[1]
        vn_sample = compute_frame_stats(bench.analysis, frames[0], sample_std=1)[1]
        np.testing.assert_allclose(vn_sample / vn, math.sqrt(24 / 23), rtol=1e-13, atol=0)
        gjb = evaluate_gjb_maps(bench.analysis, v1, v2, vn, vm, cfg.calc_params, cfg.gjb_criteria)
        self.assertGreater(gjb["after_max_dynamic_range_db"], 60.0)
        self.assertTrue(math.isfinite(gjb["after_rfpn_v"]))
        gb = evaluate_gb_maps(bench.analysis, v1, v2, vn, cfg.calc_params, cfg.gb_criteria)
        self.assertEqual(gb["total_bad_count"], 0)
        noise = compute_noise3d_org(bench.analysis, frames[0], hist_interval=cfg.noise3d_criteria.hist_interval)
        self.assertEqual(noise["valid_pixel_count"], 256)
        self.assertEqual(noise["frame_count"], 24)
        self.assertGreater(noise["delta_total"], 0.0)

    def test_watchdog_off_only_dead_workers_channel(self):
        power = self._power()
        self._sim("dmm", "dmm6500", Dmm6500(mode="DIODE", value=0.6125))
        hub = self._hub()
        b = self._port(hub, "B")
        with self.assertRaisesRegex(PermissionError, "401"):
            self._port(hub, "attacker", token="wrong")._request("GET", "/health")
        self.assertTrue(b._request("GET", "/health")["ok"])
        self.assertAlmostEqual(b.read_dmm("dmm", {}), 0.6125, places=4)
        dmm_lease = b.ensure_lease("dmm", "dmm")
        self.assertIsNone(dmm_lease["channel"])
        with self.assertRaisesRegex(PermissionError, "403"):
            self._port(hub, "other").read_dmm("dmm", {})
        self.assertAlmostEqual(b.read_dmm("dmm", {}), 0.6125, places=4)
        b.set_power_output("power", {}, 2, True)

        receipt = self.temp / "worker_lease.json"
        source = """import json, sys, threading
from pathlib import Path
from ports import HubInstrumentPort
port = HubInstrumentPort(sys.argv[1], sys.argv[2], "A", lease_ttl_s=0.6)
port.set_power_output("power", {}, 1, True)
record = Path(sys.argv[3])
pending = record.with_suffix(".tmp")
pending.write_text(json.dumps(port.ensure_lease("power", "power", 1)), encoding="utf-8")
pending.replace(record)
threading.Event().wait()
"""
        with subprocess.Popen([sys._base_executable, "-B", "-c", source, hub.url, TOKEN, str(receipt)],
                              cwd=Path(__file__).resolve().parent,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as worker:
            try:
                self._eventually(receipt.is_file)
                old = json.loads(receipt.read_text(encoding="utf-8"))
                self.assertEqual(power.output, [True, True, False])
            finally:
                worker.kill()
                worker.wait(timeout=3)
        self._eventually(lambda: power.output == [False, True, False])
        self.assertTrue(b.read_power("power", {}, 2)["enabled"])
        self.assertTrue(b.set_power_output("power", {}, 2, True)["enabled"])
        with self.assertRaisesRegex(PermissionError, "410"):
            b._request("POST", "/power/output", {
                "client_id": "A", "device_id": "power", "channel": 1,
                "enabled": True, "lease_id": old["lease_id"], "epoch": old["epoch"],
            })

    def test_queue_deadline_epoch_and_safety_priority(self):
        self.dev["power"] = {
            "driver": "it6332a", "shared": True,
            "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 1},
        }
        entered = threading.Event()
        proceed = threading.Event()
        calls = []

        class BlockingBench:
            def __init__(self, _config):
                pass

            def close(self):
                pass

            def read_power(self, _name, _config, channel):
                calls.append(("read", channel))
                if channel == 3:
                    entered.set()
                    if not proceed.wait(3):
                        raise RuntimeError("test did not unblock the device")
                return {"enabled": False}

            def set_power_output(self, _name, _config, channel, enabled):
                calls.append(("on" if enabled else "off", channel))
                return {"enabled": enabled}

        hub = self._hub(max_queue_depth=2, bench_factory=BlockingBench)
        client = self._port(hub, "queue")
        lease = client.ensure_lease("power", "power", 1)
        output = {"client_id": "queue", "lease_id": lease["lease_id"], "epoch": lease["epoch"],
                  "device_id": "power", "channel": 1, "enabled": True}
        with self.assertRaisesRegex(PermissionError, "403"):
            client._request("POST", "/power/output", {**output, "epoch": lease["epoch"] + 1})
        with self.assertRaisesRegex(RuntimeError, "503"):
            client._request("POST", "/power/output", {**output, "deadline_mono": time.monotonic() - 1})

        results = []

        def launch(operation):
            def run():
                try:
                    results.append(operation())
                except Exception as error:
                    results.append(error)

            thread = threading.Thread(target=run)
            thread.start()
            return thread

        def queue_depth():
            return hub._workers["power"]._queue.qsize()

        threads = [launch(lambda: client.read_power("power", {}, 3))]
        try:
            self.assertTrue(entered.wait(1))
            threads.append(launch(lambda: client._request("POST", "/power/output", output)))
            self._eventually(lambda: queue_depth() == 1)
            threads.append(launch(lambda: client._request("POST", "/power/output", {**output, "enabled": False})))
            self._eventually(lambda: queue_depth() == 2)
            with self.assertRaisesRegex(RuntimeError, "503.*queue full"):
                client.read_power("power", {}, 2)
        finally:
            proceed.set()
            for thread in threads:
                thread.join(3)
        self.assertEqual(calls, [("read", 3), ("off", 1)])
        self.assertEqual(len(results), 3)
        self.assertTrue(any(isinstance(item, RuntimeError) and "superseded" in str(item) for item in results))

        # Reserve capacity for cleanup even while all ordinary queue slots are occupied.
        entered.clear()
        proceed.clear()
        calls.clear()
        threads = [launch(lambda: client.read_power("power", {}, 3))]
        try:
            self.assertTrue(entered.wait(1))
            threads.append(launch(lambda: client.read_power("power", {}, 2)))
            threads.append(launch(lambda: client.read_power("power", {}, 2)))
            self._eventually(lambda: queue_depth() == 2)
            self.assertTrue(client.release_lease("power", "power", 1)["cleanup_pending"])
        finally:
            proceed.set()
            for thread in threads:
                thread.join(3)
        self.assertEqual(calls, [("read", 3), ("off", 1), ("read", 2), ("read", 2)])

    def test_watchdog_isolates_failed_off_readback(self):
        power = self._power()
        hub = self._hub()
        client = self._port(hub, "watchdog", ttl=0.35)
        client.set_power_output("power", {}, 1, True)
        power.drop_command = "CHAN:OUTP OFF"
        power.drop_count = 10
        client._stop_hb.set()
        self._eventually(lambda: bool(hub.snapshot()["isolations"]))
        pv = client._request("GET", "/pv")
        self.assertEqual(pv["isolations"][0]["channel"], 1)
        self.assertTrue(pv["isolations"][0]["isolated"])
        self.assertTrue(power.output[0])
        with self.assertRaisesRegex(RuntimeError, "423"):
            self._port(hub, "new").ensure_lease("power", "power", 1)

    def test_shared_blackbody_compatibility_and_last_release_standby(self):
        blackbody = self._sim("bb", "pcn7-lt", Blackbody(True, 20.0, True), b"\r")
        hub = self._hub()
        a, b, c = [self._port(hub, name) for name in ("A", "B", "C")]
        self.assertAlmostEqual(a.set_blackbody("bb", {}, 35.0), 35.0)
        self.assertAlmostEqual(b.set_blackbody("bb", {}, 35.1), 35.0)
        with self.assertRaisesRegex(RuntimeError, "409"):
            c.set_blackbody("bb", {}, 20.0)
        station = self._station(a, {"blackbody": {"device": "bb", "mode": "managed"}})
        station.pause()
        with self.assertRaisesRegex(RuntimeError, "活跃租约"):
            station.degrade_role("blackbody", "manual", operator="Alice", handoff_confirmed=True)
        a.release_lease("blackbody", "bb")
        self.assertAlmostEqual(b.read_blackbody("bb", {})["setpoint_c"], 35.0)
        self.assertTrue(b.release_lease("blackbody", "bb", handoff_to="software")["cleanup_confirmed"])
        self.assertEqual(blackbody.target, 25.0)
        observations = b._request("GET", "/pv")["observations"]
        self.assertEqual(observations[0]["reading"]["setpoint_c"], 25.0)

    def test_pause_handoff_audit_and_failed_readback_isolation(self):
        class FaultablePower(It6332a):
            fail_voltage_read = False

            def handle(self, command):
                if self.fail_voltage_read and command.strip().upper() == b"VOLT?":
                    return b"invalid\r\n"
                return super().handle(command)

        power = self._power(FaultablePower())
        hub = self._hub()
        a, b, c = (self._port(hub, name) for name in ("A", "B", "C"))
        first = self._station(a, {
            "detector_power": {"device": "power", "channel": 1, "mode": "managed"},
            "detector": {"device": "unused", "mode": "managed"},
        })
        first.output("detector_power", True)
        first.state = "RUNNING"
        with self.assertRaisesRegex(RuntimeError, "运行中"):
            first.degrade_role("detector_power", "manual", operator="Alice", handoff_confirmed=True)
        first.state = "READY"
        first.pause()
        first.write_uncertain = True
        first.close_detector_connections()
        self.assertTrue(first.write_uncertain)
        for role in ("detector", "detector_power"):
            with self.assertRaisesRegex(RuntimeError, "write_uncertain"):
                first.degrade_role(role, "manual", operator="Alice", handoff_confirmed=True)
        first.clear_write_uncertain(reason="test_fixture_verified", operator="Alice")
        result = first.degrade_role("detector_power", "manual", operator="Alice", handoff_confirmed=True)
        self.assertEqual(result["ownership_epoch"], 1)
        ledger = Path(first.config["output_dir"]) / "handoff_ledger.jsonl"
        entry = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((entry["commit_status"], entry["new_shutdown_owner"]), ("committed", "operator"))
        with self.assertRaises(PermissionError):
            first.degrade_role("detector_power", "managed", operator="Alice", handoff_confirmed=True)
        first.safe_shutdown()
        self.assertEqual(first.supply("detector_power").power_off_commands, 0)
        self.assertTrue(power.output[0])
        with self.assertRaisesRegex(RuntimeError, "423"):
            c.ensure_lease("power", "power", 1)

        second = self._station(b, {"detector_power": {"device": "power", "channel": 2, "mode": "managed"}})
        second.output("detector_power", True)
        second.pause()
        power.fail_voltage_read = True
        with self.assertRaisesRegex(RuntimeError, "隔离"):
            second.degrade_role("detector_power", "manual", operator="Bob", handoff_confirmed=True)
        self.assertTrue(second.ownership["detector_power"].isolated)
        self.assertEqual(second.handoff_events[-1]["commit_status"], "aborted_unknown")
        self.assertEqual(json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["commit_status"],
                         "aborted_unknown")
        with self.assertRaisesRegex(RuntimeError, "禁止恢复"):
            second.resume()
        with self.assertRaisesRegex(RuntimeError, "423"):
            c.ensure_lease("power", "power", 2)
        self.assertEqual(hub.snapshot()["isolations"][-1]["channel"], 2)
        self.assertTrue(power.output[1], "uncertain handoff must not trigger an unconfirmed OFF")

    def test_shared_attach_handoff_without_cached_lease_and_after_managed_handoff(self):
        power = self._power()
        power.output[:2] = [True, True]
        hub = self._hub()
        a, b = (self._port(hub, name) for name in ("A", "B"))
        attach = self._station(a, {"detector_power": {"device": "power", "channel": 1, "mode": "attach"}})
        attach.pause()
        self.assertEqual(attach.degrade_role("detector_power", "manual", operator="Alice",
                                             handoff_confirmed=True)["shutdown_owner"], "operator")
        managed = self._station(b, {"detector_power": {"device": "power", "channel": 2, "mode": "managed"}})
        managed.pause()
        managed.degrade_role("detector_power", "attach", operator="Bob", handoff_confirmed=True)
        result = managed.degrade_role("detector_power", "manual", operator="Bob", handoff_confirmed=True)
        self.assertEqual((result["ownership_epoch"], result["shutdown_owner"]), (2, "operator"))
        self.assertEqual(power.output, [True, True, False])

    def test_restart_invalidates_leases_and_requires_explicit_clear(self):
        power = self._power()
        ledger_path = self.temp / "hub_ledger.json"
        bench_path = self.temp / "bench.jsonc"
        bench_path.write_text(json.dumps({
            "hub": {"host": "127.0.0.1", "port": 0, "token": TOKEN},
            "devices": self.dev, "steps": ["voltage"],
            "roles": {"detector_power": {"device": "power", "channel": 1},
                      "cooler_power": {"device": "power", "channel": 2}},
        }), encoding="utf-8")
        log_path = self.temp / "hub.log"
        # Killing a Windows venv launcher does not reliably terminate its Python child.
        child_env = {**os.environ, "PYTHONPATH": sysconfig.get_path("purelib")}
        command = [sys._base_executable, "-B", str(Path(__file__).with_name("bench_hub.py")),
                   "--bench", str(bench_path), "--port", "0", "--sdk-dir", str(SDK_BIN_DIR),
                   "--ledger", str(ledger_path)]
        with log_path.open("wb") as log, subprocess.Popen(
            command, env=child_env, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                self._eventually(lambda: log_path.stat().st_size > 0 or process.poll() is not None)
                greeting = log_path.read_text(encoding="utf-8")
                self.assertTrue(greeting.startswith("BenchHub listening on http://127.0.0.1:"), greeting)
                url = greeting.strip().split()[-1]
                old_client = HubInstrumentPort(url, TOKEN, "old")
                self.resources.callback(old_client.close)
                old_client.set_power_output("power", {}, 1, True)
                retired = old_client.ensure_lease("power", "power", 1)
                persisted = json.loads(ledger_path.read_text(encoding="utf-8"))["leases"][0]
                self.assertEqual((persisted["lease_id"], persisted["epoch"]),
                                 (retired["lease_id"], retired["epoch"]))
                with self.assertRaisesRegex(RuntimeError, "ledger lock"):
                    self._hub(ledger=ledger_path)
            finally:
                process.kill()
                process.wait(timeout=3)
        hub = self._hub(ledger=ledger_path)
        client = self._port(hub, "old")
        admin = self._port(hub, "admin", token=ADMIN_TOKEN)
        with self.assertRaisesRegex(PermissionError, "410"):
            client._request("POST", "/lease/heartbeat", {"client_id": "old", "lease_id": retired["lease_id"]})
        with self.assertRaisesRegex(RuntimeError, "423"):
            client.ensure_lease("power", "power", 1)
        self._eventually(lambda: bool(hub.snapshot()["observations"]))
        self.assertTrue(power.output[0], "restart may probe, but must not replay an OFF")
        request = {"resource_type": "power", "device_id": "power", "channel": 1}
        with self.assertRaisesRegex(PermissionError, "403"):
            client._request("POST", "/admin/clear_isolation", request)
        admin._request("POST", "/admin/clear_isolation", request)
        self.assertGreater(client.ensure_lease("power", "power", 1)["epoch"], retired["epoch"])


    def _power_group(self, cross):
        detector = self._power()
        cooler = self._sim("cooler", "it6332a", It6332a()) if cross else detector
        order = []
        detector.on_output_changed = lambda channel, enabled: order.append(("detector" if channel == 1 else "cooler", enabled))
        if cross:
            cooler.on_output_changed = lambda channel, enabled: order.append(("cooler", enabled))
        dep = {"resource_type": "power", "device_id": "power", "channel": 1}
        target = ("cooler", 1) if cross else ("power", 2)
        return detector, cooler, dep, target, order

    def test_power_dependencies_order_close_and_watchdog(self):
        for cross in (False, True):
            for reason in ("close", "expiry"):
                with self.subTest(cross=cross, reason=reason):
                    detector, cooler, dep, target, order = self._power_group(cross)
                    hub = self._hub(ledger=self.temp / f"{cross}-{reason}.json")
                    client = self._port(hub, "paired")
                    client.set_power_output(target[0], {}, target[1], True, depends_on=dep)
                    client.set_power_output("power", {}, 1, True)
                    order.clear()
                    if reason == "close":
                        hub.close()
                    else:
                        client._stop_hb.set()
                        # Expire both leases in one sweep, with the cooler expiring first.
                        with hub._lock:
                            now = time.monotonic()
                            for entry in hub._leases.values():
                                entry["_expires"] = now - (1 if entry.get("depends_on") else 0)
                            hub._expire()
                        self._eventually(lambda: hub.snapshot()["pending_count"] == 0)
                        hub.close()
                    self.assertEqual(order, [("detector", False), ("cooler", False)])
                    self.assertFalse(detector.output[0])
                    self.assertFalse(cooler.output[target[1] - 1])
                    ledger = json.loads((self.temp / f"{cross}-{reason}.json").read_text(encoding="utf-8"))
                    self.assertEqual(ledger["dependencies"][0]["depends_on"], dep)

    def test_power_dependency_refuses_active_failed_and_handed_off_detector(self):
        for cross in (False, True):
            with self.subTest(cross=cross):
                detector, cooler, dep, target, order = self._power_group(cross)
                hub = self._hub(ledger=self.temp / f"guard-{cross}.json")
                client = self._port(hub, "paired")
                admin = self._port(hub, "admin", token=ADMIN_TOKEN)
                client.set_power_output("power", {}, 1, True)
                client.set_power_output(target[0], {}, target[1], True, depends_on=dep)
                with self.assertRaisesRegex(RuntimeError, "409"):
                    client.set_power_output(target[0], {}, target[1], False, depends_on=dep)
                client.release_lease("power", *target)
                self._eventually(lambda: any(item["channel"] == target[1] and item["device_id"] == target[0]
                                             for item in hub.snapshot()["isolations"]))
                with self.assertRaisesRegex(RuntimeError, "409|423"):
                    admin._request("POST", "/admin/clear_isolation",
                                   {"resource_type": "power", "device_id": target[0], "channel": target[1]})
                client.release_lease("power", "power", 1, handoff_to="operator")
                with self.assertRaisesRegex(RuntimeError, "423"):
                    admin._request("POST", "/admin/clear_isolation",
                                   {"resource_type": "power", "device_id": target[0], "channel": target[1]})
                self.assertTrue(detector.output[0])
                self.assertTrue(cooler.output[target[1] - 1])
                self.assertFalse(any(not enabled for _, enabled in order))
                hub.close()

    def test_dependency_survives_restart_and_blocks_cooler_until_detector_off(self):
        detector, cooler, dep, target, order = self._power_group(True)
        hub = self._hub()
        client = self._port(hub, "before-restart")
        # Configure the dependency and retire normally with both channels already OFF.
        client.ensure_lease("power", *target, depends_on=dep)
        client.release_lease("power", *target, handoff_to="software")
        hub.close()

        detector.output[0] = True
        cooler.output[0] = True
        order.clear()
        hub = self._hub()
        client = self._port(hub, "after-restart")
        lease = client.ensure_lease("power", *target)
        self.assertEqual(lease["depends_on"], dep)
        request = {"client_id": "after-restart", "device_id": target[0], "channel": target[1],
                   "epoch": lease["epoch"], "lease_id": lease["lease_id"], "enabled": False}
        with self.assertRaisesRegex(RuntimeError, "409.*remained powered ON"):
            client._request("POST", "/power/output", request)
        self.assertEqual(order, [])
        det = self._port(hub, "detector-owner")
        det.ensure_lease("power", "power", 1)
        self.assertTrue(det.release_lease("power", "power", 1, handoff_to="software")["cleanup_confirmed"])
        self.assertTrue(client.release_lease("power", *target, handoff_to="software")["cleanup_confirmed"])
        self.assertEqual(order, [("detector", False), ("cooler", False)])

    def test_dependency_cycle_and_frozen_handoff(self):
        self._power()
        hub = self._hub()
        client = self._port(hub, "paired")
        dep = {"resource_type": "power", "device_id": "power", "channel": 1}
        client.ensure_lease("power", "power", 2, depends_on=dep)
        with self.assertRaisesRegex(RuntimeError, "400|409"):
            client.ensure_lease("power", "power", 1, depends_on=dict(dep, channel=2))
        lease = client.ensure_lease("power", "power", 1)
        frozen = client.prepare_handoff("power", "power", 1, "software")
        self.assertEqual(frozen["lease_id"], lease["lease_id"])
        ledger = json.loads((self.temp / "hub_ledger.json").read_text(encoding="utf-8"))
        frozen_record = next(item for item in ledger["leases"] if item["lease_id"] == frozen["lease_id"])
        self.assertTrue(frozen_record["frozen_for_handoff"])
        with self.assertRaisesRegex(RuntimeError, "409"):
            client.set_power_output("power", {}, 1, True)
        for token in (None, "wrong"):
            with self.assertRaisesRegex(RuntimeError, "409"):
                client.release_lease("power", "power", 1, handoff_to="software",
                                     cancel_handoff_tx_id=token)
        self.assertTrue(client.release_lease("power", "power", 1, handoff_to="software",
                                             cancel_handoff_tx_id=frozen["handoff_tx_id"])["cleanup_confirmed"])

    def test_hub_rejects_ambiguous_json_and_invalid_temperature(self):
        self._sim("bb", "pcn7-lt", Blackbody(True, 20.0, True), b"\r")
        hub = self._hub()
        client = self._port(hub, "therm")
        self.assertTrue(client._request("GET", "/health?probe=yes")["ledger_ok"])
        for payload in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}'):
            req = urllib.request.Request(hub.url + "/lease/acquire", data=payload,
                                         headers={"X-Hub-Token": TOKEN})
            with self.assertRaises(urllib.error.HTTPError) as result:
                urllib.request.urlopen(req, timeout=2)
            self.assertEqual(result.exception.code, 400)
            result.exception.close()
        for tolerance in (0, -1, True):
            with self.assertRaisesRegex(RuntimeError, "400"):
                client.ensure_lease("blackbody", "bb", target_c=35, tolerance_c=tolerance)
        lease = client.ensure_lease("blackbody", "bb", target_c=35, tolerance_c=0.5)
        with self.assertRaisesRegex(RuntimeError, "400"):
            client._request("POST", "/blackbody/set", {
                "client_id": "therm", "device_id": "bb", "lease_id": lease["lease_id"],
                "epoch": lease["epoch"], "target_c": 35, "tolerance_c": 0,
            })
        # A handler releases its slot right after the client already saw the reply, so a bounded
        # wait is required: an instant acquire can race against that single in-flight release.
        # The acquisition lives inside ``try`` so a timeout can never leak the permits it took.
        acquired = 0
        try:
            deadline = time.monotonic() + 5.0
            while acquired < 64:
                if hub._http_slots.acquire(blocking=False):
                    acquired += 1
                    continue
                self.assertLess(time.monotonic(), deadline,
                                "HTTP 并发槽未在超时内全部释放（泄漏或残留请求）")
                time.sleep(0.005)
            with self.assertRaisesRegex(RuntimeError, "503"):
                client._request("GET", "/health")
        finally:
            for _ in range(acquired):
                hub._http_slots.release()


    def test_failed_detector_cleanup_isolates_dependent_cooler(self):
        detector, cooler, dep, target, order = self._power_group(True)
        hub = self._hub()
        client = self._port(hub, "paired")
        client.set_power_output("power", {}, 1, True)
        client.set_power_output(target[0], {}, target[1], True, depends_on=dep)
        detector.drop_command = "CHAN:OUTP OFF"
        detector.drop_count = 10
        order.clear()
        client._stop_hb.set()
        with hub._lock:
            for lease in hub._leases.values():
                lease["_expires"] = time.monotonic() - 1
        self._eventually(lambda: len(hub.snapshot()["isolations"]) == 2)
        self.assertEqual(order, [])
        self.assertTrue(cooler.output[0])
        admin = self._port(hub, "admin", token=ADMIN_TOKEN)
        with self.assertRaisesRegex(RuntimeError, "423"):
            admin._request("POST", "/admin/clear_isolation",
                           {"resource_type": "power", "device_id": target[0], "channel": target[1]})

    # ------------------------------------------------------------------ dual-shared lease shutdown
    # APP-C: the formal entry (`Station.safe_shutdown()`) against a **real BenchHub** + real
    # `HubInstrumentPort` + simulated transports.  Ordering is asserted both at the instrument level
    # (OFF commands) and at the lease level (retirement order).

    class _CrossInstrument(It6332a):
        """Transport-level fault injection for the simulated supplies."""

        stuck_on = False
        bad_readback = False

        def handle(self, command):
            text = command.strip().upper()
            if self.bad_readback and text in (b"VOLT?", b"CURR?"):
                return b"invalid\r\n"
            if self.stuck_on and text == b"OUTP?":
                return b"1\r\n"
            return super().handle(command)

    def _dual_shared_bench(self, *, ledger_name="dual", rails_on=True, release_mode="ok",
                           extra_roles=None):
        detector = self._power(self._CrossInstrument())
        cooler_instrument = self._sim("cooler", "it6332a", self._CrossInstrument())
        # Channel-1 setpoints must match the role rating (12 V / 2 A) before an ON is accepted.
        cooler_instrument.voltage[:1] = [12.0]
        cooler_instrument.current_limit[:1] = [2.0]
        self._instruments = {"power": detector, "cooler": cooler_instrument}
        events = []
        detector.on_output_changed = (
            lambda channel, enabled: events.append(("detector", enabled)))
        cooler_instrument.on_output_changed = (
            lambda channel, enabled: events.append(("cooler", enabled)))
        dep = {"resource_type": "power", "device_id": "power", "channel": 1}
        hub = self._hub(ledger=self.temp / f"{ledger_name}.json")
        port = self._port(hub, "dual")
        roles = {
            "detector_power": {"device": "power", "channel": 1},
            "cooler_power": {"device": "cooler", "channel": 1},
        }
        roles.update(extra_roles or {})
        station = self._station(port, roles)
        port.ensure_lease("power", "power", 1, shutdown_owner="software")
        port.ensure_lease("power", "cooler", 1, shutdown_owner="software", depends_on=dep)
        if rails_on:
            station.output("cooler_power", True)
            station.output("detector_power", True)
        events.clear()
        leases = []
        real_release = port.release_role_leases

        def release(role, device_id, channel=None, *, handoff_to="software"):
            leases.append(role)
            if role == "detector_power" and release_mode == "raise_before":
                raise TimeoutError("detector lease retirement failed before the Hub call")
            result = real_release(role, device_id, channel, handoff_to=handoff_to)
            if role == "detector_power" and release_mode == "raise_after":
                # The Hub completed the retirement (rail OFF + lease released), but the reply was
                # lost: the Station cannot know the outcome.
                raise TimeoutError("detector lease retirement reply lost")
            return result

        port.release_role_leases = release
        return station, port, hub, events, leases

    def test_dual_shared_shutdown_orders_detector_then_cooler_with_lease_retirement(self):
        station, port, _hub, events, leases = self._dual_shared_bench()
        result = station.safe_shutdown()
        self.assertEqual(result["shutdown"], ["detector_power", "cooler_power"])
        self.assertEqual(events, [("detector", False), ("cooler", False)],
                         "必须先关探测器、再关制冷机（仪器级 OFF 顺序）")
        self.assertEqual(leases, ["detector_power", "cooler_power"],
                         "必须先退役探测器租约、再退役制冷机租约")
        self.assertFalse(port.has_lease("power", "power", 1))
        self.assertFalse(port.has_lease("power", "cooler", 1))

    def test_detector_readback_failure_keeps_the_cooler_and_is_diagnosable(self):
        station, port, _hub, events, leases = self._dual_shared_bench(ledger_name="read")
        for instrument in self._instruments.values():
            instrument.bad_readback = True
        with self.assertRaisesRegex(RuntimeError, "detector_power"):
            station.safe_shutdown()
        self.assertEqual([event for event in events if event[0] == "cooler"], [],
                         "探测器 OFF 未证实：制冷机不得下发 OFF")
        self.assertTrue(port.has_lease("power", "cooler", 1),
                        "制冷机租约必须保留（可恢复资源）")
        self.assertNotIn("cooler_power", leases)

    def test_lost_detector_lease_keeps_the_cooler_and_retains_recoverable_resources(self):
        station, port, hub, events, leases = self._dual_shared_bench(ledger_name="lost")
        instrument = self._instruments["power"]
        instrument.drop_command = "CHAN:OUTP OFF"
        instrument.drop_count = 10
        # Owner lost authority without an OFF: retire the detector lease directly in the Hub.
        with hub._lock:
            entry = next(lease for lease in hub._leases.values()
                         if lease.get("device_id") == "power" and lease.get("channel") == 1)
            hub._retire(entry)
        # The client-side cache also lost the lease (lapsed/evicted): no authority left to OFF it.
        with port._lock:
            port._leases.pop(("power", "power", 1), None)
        self.assertFalse(port.has_lease("power", "power", 1),
                         "本地租约缓存必须已失效（同步检查，避免与 Hub 心跳的时序竞争）")
        with self.assertRaises(RuntimeError):
            station.safe_shutdown()
        self.assertEqual(events, [], "租约丢失不得被当作探测器已断电")
        self.assertTrue(port.has_lease("power", "cooler", 1))

    def test_safe_shutdown_keeps_best_effort_for_other_independent_roles(self):
        aux = self._sim("aux", "it6332a", It6332a())
        aux.voltage[:1] = [12.0]
        aux.current_limit[:1] = [2.0]
        aux_events = []
        aux.on_output_changed = lambda channel, enabled: aux_events.append((channel, enabled))
        station, port, _hub, _events, leases = self._dual_shared_bench(
            ledger_name="aux", release_mode="raise_before",
            extra_roles={"aux_power": {"device": "aux", "channel": 1, "mode": "managed"}})
        station.config["devices"]["aux"]["shared"] = False  # independent rail, direct write
        station.output("aux_power", True)
        aux_events.clear()
        with self.assertRaisesRegex(RuntimeError, "blocked_by_detector_power"):
            station.safe_shutdown()
        self.assertEqual(aux_events, [(1, False)],
                         "独立其他角色仍应 best-effort 关断")
        self.assertNotIn("cooler_power", leases)
        self.assertTrue(port.has_lease("power", "cooler", 1))

    def test_safe_shutdown_skips_cooler_when_detector_retirement_fails(self):
        station, port, _hub, events, leases = self._dual_shared_bench(
            ledger_name="retire-before", release_mode="raise_before")
        with self.assertRaisesRegex(RuntimeError, "blocked_by_detector_power"):
            station.safe_shutdown()
        self.assertNotIn("cooler_power", leases, "同次收尾不得尝试制冷机 release")
        self.assertEqual([event for event in events if event[0] == "cooler"], [],
                         "同次收尾不得下发制冷机 OFF")
        self.assertTrue(port.has_lease("power", "cooler", 1), "制冷机租约必须保留")

    def test_safe_shutdown_skips_cooler_when_detector_retirement_result_is_unknown(self):
        station, port, _hub, events, leases = self._dual_shared_bench(
            ledger_name="retire-after", release_mode="raise_after")
        with self.assertRaisesRegex(RuntimeError, "blocked_by_detector_power"):
            station.safe_shutdown()
        # The detector retirement did complete (rail off, lease gone), yet its result is unknown:
        # the cooler must still not be attempted in this shutdown call.
        self.assertIn(("detector", False), events)
        self.assertNotIn("cooler_power", leases, "不得尝试制冷机 release")
        self.assertEqual([event for event in events if event[0] == "cooler"], [])
        self.assertTrue(port.has_lease("power", "cooler", 1))

    def test_safe_shutdown_skips_cooler_when_the_detector_write_fails(self):
        station, port, _hub, _events, leases = self._dual_shared_bench(ledger_name="write")
        # Deterministic write failure: the simulated supply drops the channel-OFF command.
        instrument = self._instruments["power"]
        instrument.drop_command = "CHAN:OUTP OFF"
        instrument.drop_count = 10
        with self.assertRaises(RuntimeError):
            station.safe_shutdown()
        self.assertNotIn("cooler_power", leases)
        self.assertTrue(port.has_lease("power", "cooler", 1))

    def test_lease_release_failure_keeps_the_cooler(self):
        station, port, _hub, events, leases = self._dual_shared_bench(ledger_name="release")
        real_release = port.release_role_leases

        def release(role, device_id, channel=None, *, handoff_to="software"):
            if role == "detector_power":
                raise RuntimeError("hub release rejected: 409")
            return real_release(role, device_id, channel, handoff_to=handoff_to)

        port.release_role_leases = release
        with self.assertRaises(RuntimeError):
            station.safe_shutdown()
        self.assertEqual(events, [])
        self.assertTrue(port.has_lease("power", "cooler", 1))

    def test_symmetric_on_gate_and_power_preserving_rounds_issue_no_extra_off_on(self):
        station, port, _hub, events, _leases = self._dual_shared_bench(
            ledger_name="on", rails_on=False)
        # Symmetric ON gate through the real Hub: detector before cooler is refused, no rail change.
        with self.assertRaises(RuntimeError):
            station.output("detector_power", True)
        self.assertEqual(events, [], "制冷机未确认上电时不得给探测器上电")
        station.output("cooler_power", True)
        station.output("detector_power", True)
        events.clear()
        for _round in (1, 2):
            self.assertTrue(station.verify_power_on("detector_power")["enabled"])
            self.assertTrue(station.verify_power_on("cooler_power")["enabled"])
        self.assertEqual(events, [], "保电重测每轮不得产生额外 OFF/ON")
        self.assertTrue(port.has_lease("power", "power", 1))
        self.assertTrue(port.has_lease("power", "cooler", 1))

    def test_app_shutdown_blocks_cooler_with_failed_or_transferred_detector(self):
        detector, cooler, dep, target, _ = self._power_group(False)
        hub = self._hub()
        port = self._port(hub, "paired")
        station = self._station(port, {
            "detector_power": {"device": "power", "channel": 1},
            "cooler_power": {"device": target[0], "channel": target[1]},
        })
        # Symmetric ON gate: the detector may never be energized before a credible cooler ON.
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            station.output("detector_power", True)
        station.output("cooler_power", True)
        station.output("detector_power", True)
        with self.assertRaisesRegex(RuntimeError, "禁止关断"):
            station.output("cooler_power", False)
        detector.drop_command = "CHAN:OUTP OFF"
        detector.drop_count = 10
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            station.safe_shutdown()
        self.assertTrue(cooler.output[1])
        hub.close()

        # Exercise an actual application handoff on a separate simulated bench.
        detector, cooler, dep, target, _ = self._power_group(False)
        hub = self._hub(ledger=self.temp / "handoff-hub.json")
        station = self._station(self._port(hub, "handoff"), {
            "detector_power": {"device": "power", "channel": 1},
            "cooler_power": {"device": target[0], "channel": target[1]},
        }, run_dir="handoff-runs")
        station.output("cooler_power", True)
        station.output("detector_power", True)
        station.pause()
        station.degrade_role("detector_power", "manual", operator="Alice", handoff_confirmed=True)
        with self.assertRaisesRegex(RuntimeError, "禁止关断"):
            station.output("cooler_power", False)
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            station.safe_shutdown()
        self.assertTrue(detector.output[0])
        self.assertTrue(cooler.output[1])

    def test_watchdog_drains_during_persist_failure_and_reports_health(self):
        power = self._power()
        hub = self._hub()
        client = self._port(hub, "watch")
        client.set_power_output("power", {}, 1, True)
        client._stop_hb.set()
        with patch("bench_hub.os.replace", side_effect=OSError("simulated disk failure")), \
                patch("bench_hub.LOG"):
            with hub._lock:
                for lease in hub._leases.values():
                    lease["_expires"] = time.monotonic() - 1
            self._eventually(lambda: not power.output[0] and hub.snapshot()["pending_count"] == 0)
            for route in ("/health", "/pv"):
                state = client._request("GET", route)
                self.assertFalse(state["ledger_ok"])
                self.assertIn("simulated disk failure", state["storage_error"])
                self.assertEqual(state["pending_count"], 0)
            self.assertTrue(hub._watchdog.is_alive())
        self._eventually(lambda: hub.snapshot()["ledger_ok"])

    def test_cleanup_waiter_registered_before_commit_and_wakeup_retries(self):
        from queue import Full

        power = self._power()
        hub = self._hub()
        port = self._port(hub, "fast")
        port.set_power_output("power", {}, 1, True)
        key = ("power", "power", 1)
        original = hub._commit_safety
        worker = hub._workers["power"]
        wake = worker.wake_safety

        def commit():
            self.assertIn(key, hub._cleanup_waiters)
            return original()

        with patch.object(hub, "_commit_safety", side_effect=commit), \
                patch.object(worker, "wake_safety") as wake_mock, \
                self.assertLogs("bench_hub", level="WARNING") as warnings:
            # Fail the first wakeup only; the watchdog must retry the same pending item.
            calls = 0

            def wake_once(operation):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise Full()
                return wake(operation)

            wake_mock.side_effect = wake_once
            self.assertTrue(port.release_lease("power", "power", 1, handoff_to="software")["cleanup_confirmed"])
            self.assertGreaterEqual(calls, 2)
        self.assertTrue(any("will retry" in line for line in warnings.output))
        self.assertFalse(power.output[0])
        self.assertFalse(hub._cleanup_waiters)

    def test_started_write_timeout_isolated_and_cannot_write_again(self):
        self._power()
        started, finish = threading.Event(), threading.Event()
        writes = []

        class BlockingBench:
            def __init__(self, config):
                pass

            def close(self):
                pass

            def set_power_output(self, name, cfg, channel, enabled):
                writes.append((channel, enabled))
                started.set()
                if not finish.wait(2):
                    raise RuntimeError("test did not release write")
                return {"enabled": enabled}

        hub = self._hub(bench_factory=BlockingBench, request_timeout_s=0.15)
        client = self._port(hub, "slow")
        try:
            with self.assertRaisesRegex(RuntimeError, "503"):
                client.set_power_output("power", {}, 1, True)
            self.assertTrue(started.is_set())
            self.assertTrue(hub.snapshot()["isolations"][0]["isolated"])
            self.assertEqual(hub.snapshot()["leases"], [])
            ledger = json.loads((self.temp / "hub_ledger.json").read_text(encoding="utf-8"))
            self.assertIn("unknown", ledger["isolations"][0]["reason"])
            with self.assertRaisesRegex(RuntimeError, "423"):
                self._port(hub, "replacement").set_power_output("power", {}, 1, False)
        finally:
            finish.set()
        self.assertEqual(writes, [(1, True)])

    def test_strict_numeric_manual_and_analysis_boundaries(self):
        data = read_jsonc(CONFIG / "bench.example.jsonc")
        for invalid in (float("nan"), float("inf"), True):
            raw = copy.deepcopy(data)
            raw["systems"]["split_station"]["detector_power"]["expected_current_a"] = invalid
            with self.assertRaises(ValueError):
                normalize_station_config(raw, system_id="split_station")
            with self.assertRaises((TypeError, ValueError, RuntimeError)):
                expect_rating({"set_voltage": 12.0, "set_current": 2.0}, expected_a=invalid)
        for alias in (dict(data["devices"][1], id="win32_alias", port=r"\\.\COM6"),
                      dict(data["devices"][0], id="dp_alias",
                           driver_config={**data["devices"][0]["driver_config"], "timeout_ms": 3000,
                                          "dll_path": "different_vendor_path.dll"})):
            raw = copy.deepcopy(data)
            raw["devices"].append(alias)
            with self.assertRaisesRegex(ValueError, "端点冲突"):
                normalize_station_config(raw, system_id="split_station")
        analysis_path = CONFIG / "analysis/gjb_tc002a.jsonc"
        raw_analysis = read_jsonc(analysis_path)
        raw_analysis["calc_params"]["allow_small_vmax"] = "yes"
        invalid_analysis = self.temp / "invalid_analysis.json"
        invalid_analysis.write_text(json.dumps(raw_analysis), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "allow_small_vmax"):
            load_analysis_config(invalid_analysis)
        cfg = load_analysis_config(CONFIG / "analysis/gjb_tc002a.jsonc")
        with self.assertRaises(TypeError):
            compute_frame_stats(None, np.ones((2, 2, 2), dtype=np.int16), sample_std=0)
        bad = np.full((2, 2), np.nan)
        with self.assertRaises(ValueError):
            evaluate_gjb_maps(None, bad, bad, bad, bad, cfg.calc_params, cfg.gjb_criteria)

        profile = self.temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        station = self._station(roles={"blackbody": {"device": None, "mode": "manual"}})
        nominal = {"target_c": 35, "tolerance_c": 0.5, "stable_window_ms": 1, "timeout_ms": 100}
        for attestation, field in [
            ({"confirmed": False, "operator": "Alice", "actual_c": 35}, "确认"),
            ({"confirmed": True, "operator": "", "actual_c": 35}, "operator"),
            ({"confirmed": True, "operator": "Alice"}, "actual_c"),
        ]:
            with self.subTest(field=field), self.assertRaisesRegex((RuntimeError, ValueError), field):
                station.run([], {"frames": 2, "discard": 0}, profile, blackbody_target=nominal,
                            manual_confirmed={"blackbody": attestation})

    def test_uncertain_write_survives_power_observations_and_direct_ledger_restore(self):
        instrument = self._power()
        self.dev["power"]["shared"] = False
        roles = {"detector_power": {"device": "power", "channel": 1},
                 "cooler_power": {"device": "power", "channel": 2}}
        station = self._station(roles=copy.deepcopy(roles))
        station.config["capture_requires_detector_power"] = True
        station.write_uncertain = True
        station.telemetry()
        self.assertTrue(station.write_uncertain)
        with self.assertRaisesRegex(RuntimeError, "输出未开启"):
            station.require_capture_power()
        self.assertTrue(station.write_uncertain)
        station.clear_write_uncertain(reason="test_fixture", operator="Alice")
        station.pause()
        station.degrade_role("detector_power", "manual", operator="Alice", handoff_confirmed=True)
        instrument.drop_command = "VOLT?"
        instrument.drop_count = 20
        with self.assertRaisesRegex(RuntimeError, "隔离"):
            station.degrade_role("cooler_power", "manual", operator="Alice", handoff_confirmed=True)
        station.close()

        restarted = self._station(roles=copy.deepcopy(roles))
        detector = restarted.ownership["detector_power"]
        cooler = restarted.ownership["cooler_power"]
        self.assertEqual((detector.mode, detector.channel, detector.ownership_epoch), ("manual", 1, 1))
        self.assertEqual((cooler.mode, cooler.channel), ("managed", 2))
        self.assertTrue(cooler.isolated)
        self.assertFalse(detector.isolated)

    def test_window_keeps_nonmanaged_controls_disabled_after_telemetry(self):
        qt_app = W.QApplication.instance() or W.QApplication([])
        cfg = load_station(DEFAULT_STATION)
        cfg["roles"]["detector_power"].update(device=None, mode="manual")
        cfg["roles"]["cooler_power"]["mode"] = "attach"
        cfg["output_dir"] = str(self.temp / "ui")
        window = Window(cfg)
        self.resources.callback(window.close)
        window.poll.stop()
        window.station.sdk = SimpleNamespace(
            read_power=lambda *args: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                      "voltage": 0.0, "current": 0.0},
            close=lambda: None,
        )
        window.submit(window.station.telemetry, window.show_equipment)
        window.future.result(timeout=2)
        window.tick()
        # Unbound manual detector: ON stays disabled, OFF becomes the operator attestation button.
        on_btn, off_btn = window.power_buttons["detector_power"]
        self.assertFalse(on_btn.isEnabled())
        self.assertTrue(off_btn.isEnabled())
        self.assertEqual(off_btn.text(), "确认已断电")
        self.assertTrue(all(not button.isEnabled() for button in window.power_buttons["cooler_power"]))
        self.assertIn("待人工确认", window.power_labels["detector_power"].text())
        self.assertIsNotNone(qt_app)

    def test_client_heartbeat_survives_release_and_close_rolls_back_acquire(self):
        self._power()
        hub = self._hub()
        client = self._port(hub, "race", ttl=0.45)
        lease1 = client.ensure_lease("power", "power", 1)
        lease2 = client.ensure_lease("power", "power", 2)
        entering, proceed, renewed = threading.Event(), threading.Event(), threading.Event()
        original = client._request

        def slow_release(method, path, body=None, **kwargs):
            if path == "/lease/release" and body["lease_id"] == lease1["lease_id"]:
                entering.set()
                if not proceed.wait(2):
                    raise RuntimeError("release test did not unblock")
            result = original(method, path, body, **kwargs)
            if path == "/lease/heartbeat" and body["lease_id"] == lease2["lease_id"]:
                renewed.set()
            return result

        with patch.object(client, "_request", side_effect=slow_release):
            with ThreadPoolExecutor() as executor:
                release = executor.submit(client.release_lease, "power", "power", 1)
                try:
                    self.assertTrue(entering.wait(1))
                    self.assertTrue(renewed.wait(1))
                finally:
                    proceed.set()
                self.assertTrue(release.result(timeout=2)["released"])

        closing = self._port(hub, "closing")
        original = closing._request
        entering.clear()
        proceed.clear()

        def delayed_acquire(method, path, body=None, **kwargs):
            result = original(method, path, body, **kwargs)
            if path == "/lease/acquire":
                entering.set()
                if not proceed.wait(2):
                    raise RuntimeError("acquire test did not unblock")
            return result

        with patch.object(closing, "_request", side_effect=delayed_acquire):
            with ThreadPoolExecutor() as executor:
                in_flight = executor.submit(closing.ensure_lease, "power", "power", 3)
                try:
                    self.assertTrue(entering.wait(1))
                    closing.close()
                finally:
                    proceed.set()
                with self.assertRaisesRegex(RuntimeError, "关闭"):
                    in_flight.result(timeout=2)
        with self.assertRaisesRegex(RuntimeError, "关闭"):
            closing.ensure_lease("power", "power", 3)
        self.assertFalse(any(lease["client_id"] == "closing" for lease in hub.snapshot()["leases"]))


    def test_round2_mixed_power_topology_rejected_by_loader_station_and_hub(self):
        for no_detector in (False, True):
            with self.subTest(no_detector=no_detector):
                power = self._power()
                power.output[1] = True
                self.dev["direct"] = {
                    "driver": "it6332a", "shared": False,
                    "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 1},
                }
                roles = {
                    "detector_power": {"device": None, "mode": "manual"} if no_detector else
                                      {"device": "direct", "channel": 1},
                    "cooler_power": {"device": "power", "channel": 2},
                }
                config = {"devices": self.dev, "roles": roles, "steps": ["voltage"],
                          "hub": {"host": "127.0.0.1", "port": 29200}}
                path = self.temp / "invalid-bench.jsonc"
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "shared"):
                    load_station(path)
                with self.assertRaisesRegex(ValueError, "shared"):
                    Station(config, lambda _: None)

                hub = self._hub(ledger=self.temp / f"mixed-{no_detector}.json",
                                topology={"_all_systems_preview": {"mixed": roles}})
                port = self._port(hub, "mixed")
                for dep in (None, {"resource_type": "power", "device_id": "direct", "channel": 1},
                            {"resource_type": "power", "device_id": "power", "channel": 1}):
                    with self.assertRaisesRegex(RuntimeError, "409"):
                        port.ensure_lease("power", "power", 2, depends_on=dep)
                self.assertFalse(hub.snapshot()["leases"])
                hub.close()
                self.assertTrue(power.output[1])

    def test_round2_interrupted_handoff_close_keeps_power_and_isolates(self):
        for through_station in (False, True):
            with self.subTest(through_station=through_station):
                power = self._power()
                order = []
                power.on_output_changed = lambda channel, enabled: order.append((channel, enabled))
                hub = self._hub(ledger=self.temp / f"interrupted-{through_station}.json")
                port = self._port(hub, "handoff")
                port.set_power_output("power", {}, 1, True)
                if through_station:
                    station = self._station(port, run_dir="interrupted")
                    station.pause()
                    request = port._request

                    def drop_commit(method, path, body=None, **kwargs):
                        if path == "/lease/release" and body.get("handoff_to") == "operator":
                            raise ConnectionError("simulated disconnected commit")
                        return request(method, path, body, **kwargs)

                    with patch.object(port, "_request", side_effect=drop_commit):
                        with self.assertRaisesRegex(RuntimeError, "交接未确认"):
                            station.degrade_role("detector_power", "manual", operator="Alice",
                                                 handoff_confirmed=True)
                    station.close()
                else:
                    lease = port.prepare_handoff("power", "power", 1, "software")
                    self.assertTrue(lease["handoff_tx_id"])
                    port.close()
                self.assertTrue(power.output[0])
                self.assertEqual(order, [(1, True)])
                self.assertFalse(hub.snapshot()["pending"])
                self.assertTrue(hub.snapshot()["isolations"][0]["isolated"])
                hub.close()
                self.assertTrue(power.output[0])

    def test_round2_role_authorization_considers_all_systems(self):
        self._power()
        topology = {
            "roles": {"detector_power": {"device": "power", "channel": 1, "mode": "attach"}},
            "systems": {
                "reader": {"cooler_power": {"device": "power", "channel": 2, "mode": "manual"}},
                "writer": {"roles": {"detector_power": {"device": "power", "channel": 1, "mode": "managed"}}},
            },
        }
        hub = self._hub(topology=topology)
        port = self._port(hub, "modes")
        self.assertEqual(port.ensure_lease("power", "power", 1)["shutdown_owner"], "software")
        with self.assertRaisesRegex(PermissionError, "403"):
            port.ensure_lease("power", "power", 2)
        self.assertEqual(port.ensure_lease("power", "power", 2, shutdown_owner="external")["shutdown_owner"],
                         "external")


    def test_round2_unstarted_write_timeout_leaves_lease_and_hardware_unchanged(self):
        self._sim("bb", "pcn7-lt", Blackbody(True, 20.0, True), b"\r")
        entered, proceed = threading.Event(), threading.Event()
        writes = []

        class BlockingReadBench:
            def __init__(self, config):
                pass

            def close(self):
                pass

            def read_blackbody(self, *_):
                entered.set()
                if not proceed.wait(3):
                    raise RuntimeError("test did not release the read")
                return {"setpoint_c": 20.0, "actual_c": 20.0, "stable": True}

            def set_blackbody(self, _device, _cfg, target):
                writes.append(target)
                return target

        hub = self._hub(bench_factory=BlockingReadBench, request_timeout_s=0.2)
        port = self._port(hub, "unstarted")
        lease = port.ensure_lease("blackbody", "bb", target_c=35.0, tolerance_c=0.5)
        try:
            with self.assertRaisesRegex(RuntimeError, "503.*before instrument dispatch"):
                port.set_blackbody("bb", {}, 35.0)
            self.assertTrue(entered.is_set())
            self.assertFalse(hub.snapshot()["isolations"])
            port.verify_leases_active([("blackbody", "bb", None)])
            self.assertEqual(port.ensure_lease("blackbody", "bb", target_c=35.0,
                                               tolerance_c=0.5)["lease_id"], lease["lease_id"])
        finally:
            proceed.set()
        self._eventually(lambda: not hub._inflight)
        self.assertFalse(writes)

    def test_round2_completed_write_timeout_does_not_overwrite_new_handoff(self):
        instrument = self._power()
        hub = self._hub()
        port = self._port(hub, "handoff-race")
        lease = port.ensure_lease("power", "power", 1)
        worker = hub._workers["power"]
        submit = worker.submit

        def delay_response(priority, deadline, operation):
            future = submit(priority, deadline, operation)

            def result(timeout=None):
                real_result(timeout=2)
                port.prepare_handoff("power", "power", 1, "software")
                port.release_lease("power", "power", 1, handoff_to="operator")
                raise FutureTimeout("simulated deadline while propagating a completed result")

            real_result = future.result
            return SimpleNamespace(result=result, cancel=future.cancel)

        with patch.object(worker, "submit", side_effect=delay_response):
            with self.assertRaisesRegex(RuntimeError, "503.*finished"):
                port._request("POST", "/power/output", {
                    "client_id": "handoff-race", "device_id": "power", "channel": 1,
                    "lease_id": lease["lease_id"], "epoch": lease["epoch"], "enabled": True,
                })
        self.assertTrue(instrument.output[0])
        self.assertEqual(hub.snapshot()["isolations"][0]["shutdown_owner"], "operator")
        self.assertTrue(port.prepare_handoff("power", "power", 1, "operator")["handoff_tx_id"])

    def _profile(self):
        path = self.temp / "profile.jsonc"
        path.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        return path

    def _attempt_result(self, station):
        return json.loads(next(Path(station.config["output_dir"]).glob("*/result.json")).read_text(encoding="utf-8"))

    def test_round2_capture_rejects_frames_after_expiry_or_heartbeat_failure(self):
        for expiry in (False, True):
            with self.subTest(expiry=expiry):
                self._power()
                hub = self._hub(ledger=self.temp / f"capture-{expiry}.json")
                port = self._port(hub, "capture")
                station = self._station(port, run_dir=f"capture-{expiry}")
                if not expiry:
                    raw = Path(self._raw())
                station.config["raw_source"] = str(raw)
                sdk = station.bench()
                capture = sdk.capture
                key = ("power", "power", 1)
                seen_frames = []

                def capture_then_fail_lease(count, discard):
                    frames = capture(count, discard)
                    seen_frames.append(frames[0].shape[0])
                    port._stop_hb.set()
                    if expiry:
                        with hub._lock:
                            for entry in hub._leases.values():
                                entry["_expires"] = time.monotonic() - 1
                            hub._expire()
                    else:
                        with port._lock:
                            port._lease_errors[key] = "simulated transient heartbeat failure"
                    return frames

                with patch.object(sdk, "capture", side_effect=capture_then_fail_lease):
                    with self.assertRaises((RuntimeError, PermissionError)):
                        station.run([], {"frames": 2, "discard": 0}, self._profile())
                report = self._attempt_result(station)
                self.assertEqual(seen_frames, [2])
                self.assertEqual(report["failure_category"], "lease_lost_during_capture")
                self.assertNotEqual(report["status"], "ok")
                self.assertFalse(list(Path(station.config["output_dir"]).glob("*/frames.raw")))
                station.close()
                hub.close()

    def test_round2_busy_station_telemetry_and_preview_do_not_touch_capture(self):
        self._power()
        self.dev["power"]["shared"] = False
        station = self._station()
        station.sdk = SimpleNamespace(
            read_power=lambda *_: {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                                   "voltage": 0.0, "current": 0.0},
            close=lambda: None,
            close_camera=lambda: self.fail("busy telemetry closed the camera"),
            close_detector=lambda *_: self.fail("busy telemetry closed the detector"),
            preview=lambda: self.fail("busy preview called the SDK"),
        )
        try:
            with ThreadPoolExecutor() as executor:
                for state in ("RUNNING", "HANDOFF_PENDING"):
                    station.state = state
                    telemetry = executor.submit(station.telemetry)
                    preview = executor.submit(station.preview)
                    self.assertIs(telemetry.result(timeout=2)["detector_power"]["enabled"], False)
                    with self.assertRaisesRegex(RuntimeError, state):
                        preview.result(timeout=2)
        finally:
            station.state = "READY"

    def test_round2_preparing_and_corrupt_direct_ledger_fail_closed(self):
        self._power()
        self.dev["power"]["shared"] = False
        roles = {"detector_power": {"device": "power", "channel": 1},
                 "cooler_power": {"device": "power", "channel": 2}}
        station = self._station(roles=copy.deepcopy(roles))
        path = station.handoff_ledger.path
        endpoint = canonical_endpoint_key("it6332a", self.dev["power"]["connection"])
        station.handoff_ledger.append({
            "commit_status": "preparing", "handoff_tx_id": "crash-fixture", "role": "detector_power",
            "device_id": "power", "channel": 1, "endpoint_key": endpoint,
        })
        for rename in (False, True):
            with self.subTest(rename=rename):
                if rename:
                    self.dev["renamed"] = self.dev.pop("power")
                    for role in roles.values():
                        role["device"] = "renamed"
                recovered = self._station(roles=copy.deepcopy(roles))
                self.assertTrue(recovered.ownership["detector_power"].isolated)
                self.assertFalse(recovered.ownership["cooler_power"].isolated)
                with self.assertRaisesRegex(RuntimeError, "隔离"):
                    recovered.output("detector_power", True)
                self.assertIsNone(recovered.sdk)
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"commit_status":')
        corrupt = self._station(roles=roles)
        for role in roles:
            self.assertTrue(corrupt.ownership[role].isolated)
            with self.assertRaisesRegex(RuntimeError, "隔离"):
                corrupt.output(role, True)
        self.assertIsNone(corrupt.sdk)

    def test_round2_blackbody_parameters_before_writes_and_manual_dmm(self):
        # Use an uninitialized Bench: any attempt to open or call the SDK must fail the assertions.
        sdk = Bench.__new__(Bench)
        sdk.open_device = lambda *_: self.fail("bad setting touched the instrument")
        for invalid in (math.inf, math.nan):
            with self.assertRaises(ValueError):
                sdk.set_blackbody("bb", {}, invalid)
            with self.assertRaisesRegex(ValueError, "tolerance_c"):
                sdk.stabilize_blackbody("bb", {}, 35.0, invalid, 0, 1000)
        station = self._station(roles={"dmm": {"device": None, "mode": "manual"}})
        station.config["raw_source"] = self._raw()
        for evidence in ({"confirmed": True, "operator": "Alice"},
                         {"confirmed": True, "operator": "Alice", "value": math.inf}):
            with self.assertRaises(ValueError):
                station.run([], {"frames": 2, "discard": 0}, self._profile(), read_dmm=True, archive_raw=False,
                            manual_confirmed={"dmm": evidence})
        reports = [json.loads(path.read_text(encoding="utf-8"))
                   for path in Path(station.config["output_dir"]).glob("*/result.json")]
        self.assertEqual(len(reports), 2)
        self.assertTrue(all(r["failure_category"] == "dmm_manual_unconfirmed" and r["status"] != "ok"
                            for r in reports))


    def test_round3_rechecks_leases_after_register_writes_and_dmm(self):
        for before_capture in (True, False):
            with self.subTest(before_capture=before_capture):
                self._power()
                hub = self._hub(ledger=self.temp / f"round3-{before_capture}.json")
                port = self._port(hub, "round3")
                roles = {"detector_power": {"device": "power", "channel": 1}}
                if before_capture:
                    self.dev["detector"] = {"driver": "detector-serial", "shared": False}
                    roles["detector"] = {"device": "detector"}
                else:
                    roles["dmm"] = {"device": None, "mode": "manual"}
                station = self._station(port, roles=roles, run_dir=f"round3-{before_capture}")
                if before_capture:
                    raw = self._raw()
                station.config.update(raw_source=raw, allow_simulated_capture=True)
                station.output("detector_power", True)
                sdk = station.bench()

                def expire():
                    port._stop_hb.set()
                    with hub._lock:
                        for lease in hub._leases.values():
                            lease["_expires"] = time.monotonic() - 1
                        hub._expire()

                if before_capture:
                    with patch.object(sdk, "apply", side_effect=lambda *_: expire()) as apply, \
                            patch.object(sdk, "capture", side_effect=AssertionError("expired lease reached capture")):
                        with self.assertRaises(PermissionError):
                            station.run(["sample"], {"frames": 2, "discard": 0, "sample": 1}, self._profile())
                        apply.assert_called_once()
                    expected = "power_precheck"
                else:
                    def manual(*_):
                        expire()
                        return {"confirmed": True, "operator": "Alice", "value": 0.6}
                    with self.assertRaises(PermissionError):
                        station.run([], {"frames": 2, "discard": 0}, self._profile(),
                                    read_dmm=True, archive_raw=False, manual_confirm_cb=manual)
                    expected = "lease_lost_during_capture"
                report = self._attempt_result(station)
                self.assertEqual(report["failure_category"], expected)
                self.assertNotEqual(report["status"], "ok")
                station.close()
                hub.close()

    def test_round3_short_ttl_slow_heartbeat_does_not_starve_sibling(self):
        self._power()
        hub = self._hub()
        port = self._port(hub, "short-ttl", ttl=0.35)
        blocked, unblock, sibling_renewed = threading.Event(), threading.Event(), threading.Event()
        original = port._request
        slow_id = None

        def request(method, path, body=None, **kwargs):
            if path == "/lease/heartbeat" and body["lease_id"] == slow_id:
                blocked.set()
                if not unblock.wait(2):
                    raise RuntimeError("test did not unblock the heartbeat")
            reply = original(method, path, body, **kwargs)
            if path == "/lease/heartbeat" and body["lease_id"] != slow_id and blocked.is_set():
                sibling_renewed.set()
            return reply

        with patch.object(port, "_request", side_effect=request):
            slow_id = port.ensure_lease("power", "power", 1)["lease_id"]
            sibling = port.ensure_lease("power", "power", 2)
            try:
                self.assertTrue(blocked.wait(1))
                self.assertTrue(sibling_renewed.wait(1))
                self._eventually(lambda: not any(l["channel"] == 1 for l in hub.snapshot()["leases"]))
                current = original("POST", "/lease/heartbeat", {
                    "client_id": "short-ttl", "lease_id": sibling["lease_id"],
                })
                self.assertEqual(current["lease"]["lease_id"], sibling["lease_id"])
            finally:
                unblock.set()


    def test_round4_five_leases_survive_four_slow_heartbeats(self):
        self._power()
        self._sim("power2", "it6332a", It6332a())
        hub = self._hub()
        port = self._port(hub, "five-lease", ttl=1.0)
        original = port._request
        slow_ids = set()
        counts = {}
        counts_lock = threading.Lock()

        def request(method, path, body=None, **kwargs):
            if path == "/lease/heartbeat" and isinstance(body, dict):
                lease_id = body.get("lease_id")
                with counts_lock:
                    counts[lease_id] = counts.get(lease_id, 0) + 1
                if lease_id in slow_ids:
                    time.sleep(1.2)
            return original(method, path, body, **kwargs)

        keys = [("power", "power", 1), ("power", "power", 2), ("power", "power", 3),
                ("power", "power2", 1), ("power", "power2", 2)]
        with patch.object(port, "_request", side_effect=request):
            leases = [port.ensure_lease(*key) for key in keys]
            fast_id = leases[-1]["lease_id"]
            slow_ids.update(lease["lease_id"] for lease in leases[:-1])
            started = time.monotonic()
            self._eventually(lambda: counts.get(fast_id, 0) >= 3, timeout=3)
            time.sleep(max(0.0, 1.2 - (time.monotonic() - started)))
            with hub._lock:
                alive = {entry["lease_id"] for entry in hub._leases.values()}
            self.assertIn(fast_id, alive, "第 5 个租约在 4 个慢心跳下仍须续期存活")
            self.assertNotIn(fast_id, port._lease_errors)

    def test_round4_hub_rejects_client_dependency_override(self):
        detector, cooler, dep, target, order = self._power_group(cross=True)
        roles = {"detector_power": {"device": "power", "channel": 1},
                 "cooler_power": {"device": "cooler", "channel": 1}}
        hub = self._hub(topology={"roles": roles}, ledger=self.temp / "topo-override.json")
        port = self._port(hub, "topo")
        lease = port.ensure_lease("power", "cooler", 1, depends_on=dep)
        self.assertEqual(lease["depends_on"], dep)
        port.release_lease("power", "cooler", 1)
        self._eventually(lambda: hub.snapshot()["pending_count"] == 0)
        wrong = {"resource_type": "power", "device_id": "cooler", "channel": 2}
        with self.assertRaisesRegex(PermissionError, "cannot override configured Hub power topology"):
            self._port(hub, "topo-wrong").ensure_lease("power", "cooler", 1, depends_on=wrong)
        dynamic_hub = self._hub(ledger=self.temp / "topo-dynamic.json")
        declared = self._port(dynamic_hub, "dynamic").ensure_lease("power", "cooler", 1, depends_on=dep)
        self.assertEqual(declared["depends_on"], dep)

    def test_round4_attach_and_dmm_leases_are_verified(self):
        raw = self._raw()
        for case in ("attach_power", "dmm"):
            with self.subTest(case=case):
                self.dev = {}
                self._power()
                if case == "dmm":
                    self._sim("dmm", "dmm6500", Dmm6500(mode="DIODE", value=0.6125))
                hub = self._hub(ledger=self.temp / f"round4-{case}.json")
                port = self._port(hub, f"round4-{case}", ttl=0.5)
                if case == "attach_power":
                    roles = {"detector_power": {"device": "power", "channel": 1, "mode": "attach"}}
                    lease = port.ensure_lease("power", "power", 1, shutdown_owner="external")
                else:
                    roles = {"detector_power": {"device": "power", "channel": 1},
                             "dmm": {"device": "dmm"}}
                    lease = port.ensure_lease("dmm", "dmm")
                station = self._station(port, roles=roles, run_dir=f"round4-{case}")
                station.config.update(raw_source=raw, allow_simulated_capture=True)
                original = port._request
                failing = lease["lease_id"]

                def request(method, path, body=None, lease_id=failing, **kwargs):
                    if path == "/lease/heartbeat" and isinstance(body, dict) and body.get("lease_id") == lease_id:
                        raise ConnectionError("simulated heartbeat loss")
                    return original(method, path, body, **kwargs)

                with patch.object(port, "_request", side_effect=request):
                    self._eventually(lambda: bool(port._lease_errors), timeout=2)
                    with self.assertRaisesRegex(RuntimeError, "心跳"):
                        station.run([], {"frames": 2, "discard": 0}, self._profile(),
                                    read_dmm=(case == "dmm"), archive_raw=False)
                report = self._attempt_result(station)
                self.assertNotEqual(report["status"], "ok")
                self.assertEqual(report["failure_category"], "power_precheck")
                station.close()
                hub.close()


if __name__ == "__main__":
    unittest.main()
