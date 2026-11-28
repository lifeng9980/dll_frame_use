"""Offline tests for the 13 production-test purposes (mock Station + real IR_analysis.dll).

No hardware, no .raw archiving: synthetic frames are produced inside a temp dir by
``purposes.common.SimProvider`` and removed immediately after each capture.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

import numpy as np

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

from bench import Bench  # noqa: E402
from sdk_binding import default_sdk_dir  # noqa: E402
from purposes import PURPOSES, common, purpose_module  # noqa: E402
import analysis_api  # noqa: E402

# Unified discovery so ``$env:IRSDK_DIR`` alone never loads a different SDK directory.
SDK_BIN_DIR = Path(default_sdk_dir())
SDK_READY = (SDK_BIN_DIR / "IR_analysis.dll").is_file() and (SDK_BIN_DIR / "IR_station.dll").is_file()


class FakeBinding:
    def __init__(self, station, role):
        self._station = station
        self.role = role

    def read(self):
        return dict(self._station.states[self.role])


class FakeStation:
    """Minimal Station surface used by the purposes (power roles + lifecycle + analysis dll)."""

    def __init__(self, config, bench):
        self.config = config
        self._bench = bench
        self.states = {
            "detector_power": {"enabled": False, "set_voltage": 12.0, "set_current": 2.0,
                               "voltage": 0.0, "current": 0.0},
            "cooler_power": {"enabled": False, "set_voltage": 12.0, "set_current": 1.5,
                             "voltage": 0.0, "current": 0.0},
        }
        self.output_order = []
        self.detector_close_count = 0
        self.closed = False

    def supply(self, role):
        return FakeBinding(self, role)

    def output(self, role, enabled):
        state = self.states[role]
        state["enabled"] = bool(enabled)
        state["voltage"] = 12.0 if enabled else 0.0
        state["current"] = (0.25 if role == "detector_power" else 0.5) if enabled else 0.0
        self.output_order.append((role, bool(enabled)))
        return {role: dict(state)}

    def close_detector_connections(self):
        self.detector_close_count += 1

    def bench(self):
        return self._bench

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self._bench.close()
            except Exception:
                pass


class FakeBench:
    """Records IR_SetPowerChannel / apply calls without touching hardware."""

    def __init__(self):
        self.calls = []
        self.applied = []
        self.gpol_calls = []
        self.blackbody_targets = []
        self.blackbody_actual_c = 100.0

    def open_device(self, device_id, device_cfg):
        return 1

    def call(self, name, *args):
        self.calls.append((name, args[1:]))

    def set_detector_gpol(self, device_id, device_cfg, gpol_v):
        self.gpol_calls.append((device_id, float(gpol_v)))

    def set_blackbody(self, device_id, device_cfg, target_c):
        self.blackbody_targets.append((device_id, float(target_c)))
        self.blackbody_actual_c = float(target_c)
        return float(target_c)

    def read_blackbody(self, device_id, device_cfg):
        return {
            "source": device_cfg.get("source") or "real",
            "actual_c": float(self.blackbody_actual_c),
            "setpoint_c": float(self.blackbody_actual_c),
            "stable": True,
        }

    def apply(self, frames, progress, device_id, device_cfg):
        self.applied.append((device_id, list(frames)))


def make_config(tmp, profile):
    return {
        "sdk_dir": str(SDK_BIN_DIR),
        "output_dir": str(Path(tmp) / "attempts"),
        "profile": str(profile),
        "steps": list(common.DETECTOR_STEPS),
        "settings": {"clock_mhz": 10, "sample": 3, "phase_ns": 70, "integration_us": 1000,
                     "frame_hz": 50, "empty_us": 15000, "frames": 8, "discard": 1},
        "detector_boot_wait_sec": 0,
        "roles": {
            "detector_power": {"device": "pwr", "channel": 1, "mode": "managed"},
            "cooler_power": {"device": "pwr", "channel": 2, "mode": "managed"},
            "detector": {"device": "det"},
        },
        "devices": {
            "pwr": {"driver": "it6332a", "connection": {"type": "serial", "port": "COM1"}},
            "det": {"driver": "detector-serial", "connection": {"type": "serial", "port": "COM2"}},
        },
    }


@unittest.skipUnless(SDK_READY, f"SDK release bin not found: {SDK_BIN_DIR}")
class PurposeTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.temp / "profile.jsonc"
        self.profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")

    # ---------------------------------------------------------------- helpers
    def make_ctx(self, *, out=None, state=None, seed_state=None, extra_argv=None):
        out = Path(out or (self.temp / "out"))
        state = Path(state or (self.temp / "state.json"))
        if seed_state is not None:
            state.write_text(json.dumps(seed_state), encoding="utf-8")
        argv = ["--target", "sim-fpa", "--fast", "--power-wait-s", "0", "--out-dir", str(out),
                "--state-file", str(state), "--sdk-dir", str(SDK_BIN_DIR), "--frames", "4",
                "--discard", "1"] + list(extra_argv or [])
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"), "camera": "FX3"})
        station = FakeStation(make_config(self.temp, self.profile), bench)
        provider = common.SimProvider(SDK_BIN_DIR)
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None)
        self.addCleanup(ctx.station.close)
        self.addCleanup(provider.close)
        return ctx, station, out, state

    def power_kwargs(self, pid):
        if pid == "p02":
            return {"skip_detector_on_initially": True}
        if pid == "p13":
            return {"power_off_only": True}
        return {}

    # ------------------------------------------------- operating point cache helpers
    def op_meta_scalar(self, ctx, *, integration_us, gpol_v, frame_hz=25, overrides=None):
        """UTF-8 ``meta_json`` scalar matching ``ctx`` (optionally with forced mismatches)."""
        meta = common.build_operating_point_meta(ctx, integration_us=integration_us,
                                                frame_hz=frame_hz, gpol_v=gpol_v)
        meta.update(overrides or {})
        return np.array(json.dumps(meta, ensure_ascii=False))

    def seed_operating_point(self, path, ctx, *, integration_us=1000, gpol_v=1.0,
                             frame_hz=25, meta=True, meta_overrides=None, **arrays):
        payload = dict(arrays)
        if meta:
            payload["meta_json"] = self.op_meta_scalar(
                ctx, integration_us=integration_us, gpol_v=gpol_v, frame_hz=frame_hz,
                overrides=meta_overrides)
        np.savez_compressed(path, **payload)
        return path

    # ---------------------------------------------------------------- criteria
    def test_blackbody_criterion_two_ranges_and_fast_mode(self):
        stable = [20.0 + 0.0005 * (index % 2) for index in range(40)]
        result = common.evaluate_blackbody_stability(stable, 20.0)
        self.assertTrue(result["passed"], result)
        self.assertAlmostEqual(result["tolerance_c"], 0.002)
        self.assertFalse(result["fast_mode"])

        hot_ok = [70.0 + 0.001 * (index % 2) for index in range(40)]
        self.assertTrue(common.evaluate_blackbody_stability(hot_ok, 70.0)["passed"])
        self.assertAlmostEqual(common.evaluate_blackbody_stability(hot_ok, 70.0)["tolerance_c"], 0.028)

        hot_bad = [70.0 + 0.05 * (index % 2) for index in range(40)]
        self.assertFalse(common.evaluate_blackbody_stability(hot_bad, 70.0)["passed"])

        fast = common.evaluate_blackbody_stability([35.0] * 6 + [35.0015], 35.0, fast=True)
        self.assertTrue(fast["passed"])
        self.assertTrue(fast["fast_mode"])
        self.assertEqual(fast["required_points"], common.BLACKBODY_FAST_POINTS)

    def test_dmm_criterion_fpa_kelvin_and_component_volts(self):
        fpa = common.evaluate_dmm_stability([1.080] * 10, profile="FPA")
        self.assertTrue(fpa["passed"])
        self.assertAlmostEqual(fpa["tolerance"], 0.01 * 2.0 / 1000.0)
        noisy = [1.080 + (1e-4 if index % 2 else 0.0) for index in range(10)]
        self.assertFalse(common.evaluate_dmm_stability(noisy, profile="FPA")["passed"])
        self.assertTrue(common.evaluate_dmm_stability(noisy, profile="component")["passed"])
        self.assertAlmostEqual(common.evaluate_dmm_stability([1.0], profile="component")["tolerance"], 0.003)

    def test_power_thresholds(self):
        self.assertTrue(common.evaluate_power_on({"enabled": True, "current": 0.02}, 0.01)["passed"])
        self.assertFalse(common.evaluate_power_on({"enabled": True, "current": 0.005}, 0.01)["passed"])
        self.assertTrue(common.evaluate_power_off({"enabled": False, "current": 0.009}, 0.01)["passed"])
        self.assertFalse(common.evaluate_power_off({"enabled": True, "current": 0.0}, 0.01)["passed"])
        self.assertTrue(common.evaluate_power_on({"enabled": True, "current": 0.5}, 0.1)["passed"])
        self.assertFalse(common.evaluate_power_off({"enabled": False, "current": 0.2}, 0.1)["passed"])

    # ---------------------------------------------------------------- lifecycle
    def test_power_cycle_order_and_finally_off_on_error(self):
        ctx, station, _out, _state = self.make_ctx()
        with self.assertRaises(RuntimeError):
            common.run_with_power_cycle(ctx, lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        offs = [entry for entry in station.output_order if entry[1] is False]
        self.assertGreaterEqual(len(offs), 2)
        self.assertEqual(offs[-2:], [("detector_power", False), ("cooler_power", False)])
        roles = [entry["role"] for entry in ctx.audit if entry["action"] == "safe_off"]
        self.assertIn("detector_power", roles)
        self.assertIn("cooler_power", roles)

    def test_power_off_only_skips_on_phase(self):
        ctx, station, _out, _state = self.make_ctx()
        summary = common.run_with_power_cycle(ctx, lambda: {"status": "ok"}, power_off_only=True)
        self.assertEqual(summary["status"], "ok")
        self.assertFalse([entry for entry in station.output_order if entry[1] is True])
        self.assertTrue([entry for entry in ctx.audit if entry["action"] == "safe_off"])

    def test_state_file_relay_roundtrip(self):
        path = self.temp / "relay.json"
        state = common.StateFile(path)
        state.update({"Gpol0": 1.25, "Tint0": 18000})
        state.save()
        again = common.StateFile(path)
        self.assertEqual(again.get("Gpol0"), 1.25)
        self.assertEqual(again.get("Tint0"), 18000)
        self.assertEqual(again.get("missing", "d"), "d")

    # ---------------------------------------------------------------- purposes
    def test_skip_flag_p12(self):
        ctx, station, out, _state = self.make_ctx(extra_argv=["--skip"])
        module = purpose_module("p12")
        summary = common.execute_purpose("p12", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "skipped")
        self.assertTrue((Path(out) / "p12" / "summary.json").is_file())
        self.assertNotIn("capture", summary)

    def test_p11_preserves_archived_100_frame_evidence(self):
        out = self.temp / "out"
        measurement_id = "0123456789abcdef0123456789abcdef"
        frames_path = out / "state" / f"v1_frames_u16_{measurement_id}.npz"
        frames = common.synthesize_frames(integration_us=1000, gpol_v=1.0, blackbody_c=20.0,
                                          frames=20, size=16)
        ctx, _station, out, _state = self.make_ctx(
            out=out, seed_state={"Gpol0": 1.0, "Tint0": 1000, "op_measurement_id": measurement_id,
                                 "v1_frames_npz": str(frames_path)})
        meta = common.build_operating_point_meta(ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
                                                measurement_id=measurement_id)
        common.save_npz_atomic(frames_path, {
            "frames": frames,
            "meta_json": json.dumps(meta, ensure_ascii=False, sort_keys=True),
        })
        ctx.state.update({"v1_frames_npz": str(frames_path), "op_measurement_id": measurement_id})
        ctx.state.save()
        module = purpose_module("p11")
        summary = common.execute_purpose("p11", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["source"], "state_npz")
        self.assertTrue(summary["frames_cache"]["accepted"])
        self.assertIsNone(summary["cache_rejected_reason"])
        # p07's archive is immutable evidence: p11 only drops the state pointer, never the file.
        self.assertTrue(frames_path.is_file(), "不得删除 p07 归档的不可变百帧证据")
        self.assertEqual(summary["frames_preserved"], [str(frames_path)])
        self.assertIsNone(ctx.state.get("v1_frames_npz"))
        self.assertTrue(np.isfinite(summary["components"]["delta_total"]))
        self.assertFalse(list(out.rglob("*.tmp")), "原子写入不得留下 .tmp 残留")
        self.assertTrue((Path(out) / "p11" / "report.md").is_file())

    def test_p11_rejects_stale_or_foreign_frames_cache(self):
        def run_case(name, *, meta_mutator=None, drop_meta=False, state_id=None, gpol=1.0):
            out = self.temp / f"p11-{name}"
            measurement_id = "abcdefabcdefabcdefabcdefabcdefab"
            frames_path = out / "state" / f"v1_frames_u16_{measurement_id}.npz"
            ctx, _station, out, _state = self.make_ctx(
                out=out, state=self.temp / f"p11-{name}.json",
                seed_state={"Gpol0": gpol, "Tint0": 1000,
                            "op_measurement_id": state_id if state_id is not None else measurement_id,
                            "v1_frames_npz": str(frames_path)})
            frames = common.synthesize_frames(integration_us=1000, gpol_v=1.0, blackbody_c=20.0,
                                              frames=20, size=16)
            payload = {"frames": frames}
            if not drop_meta:
                meta = common.build_operating_point_meta(ctx, integration_us=1000, frame_hz=25,
                                                        gpol_v=gpol, measurement_id=measurement_id)
                if meta_mutator is not None:
                    meta_mutator(meta)
                payload["meta_json"] = json.dumps(meta, ensure_ascii=False, sort_keys=True)
            common.save_npz_atomic(frames_path, payload)
            ctx.state.update({"v1_frames_npz": str(frames_path),
                              "op_measurement_id": state_id if state_id is not None else measurement_id})
            ctx.state.save()
            summary = purpose_module("p11").run(ctx)
            return summary, frames_path

        cases = {
            "missing_meta": dict(drop_meta=True),
            "foreign_measurement": dict(state_id="ffffffffffffffffffffffffffffffff"),
            "stale_gpol": dict(meta_mutator=lambda meta: meta.update({"gpol_v": 0.5})),
            "stale_temperature": dict(meta_mutator=lambda meta: meta.update(
                {"temperatures_c": {"v1": 20.0, "v2": 35.0}})),
        }
        for name, kwargs in cases.items():
            with self.subTest(cache=name):
                summary, frames_path = run_case(name, **kwargs)
                self.assertEqual(summary["status"], "ok")
                self.assertEqual(summary["source"], "live_capture")
                self.assertTrue(summary["cache_rejected_reason"])
                self.assertFalse(summary["frames_cache"]["accepted"])
                self.assertTrue(frames_path.is_file(), "被拒绝的旧缓存仍是历史证据，不得删除")

    def test_p07_writes_measurement_scoped_immutable_caches(self):
        ctx, _station, out, _state = self.make_ctx(seed_state={"Gpol0": 1.25, "Tint0": 4000})
        module = purpose_module("p07")
        first = common.execute_purpose("p07", module.TITLE, module.run, ctx)
        self.assertEqual(first["status"], "ok")
        first_id = first["cache"]["measurement_id"]
        op_1 = Path(first["cache"]["operating_point_npz"])
        frames_1 = Path(first["cache"]["v1_frames_npz"])
        self.assertEqual(op_1.name, f"operating_point_{first_id}.npz")
        self.assertEqual(frames_1.name, f"v1_frames_u16_{first_id}.npz")
        self.assertEqual(Path(ctx.state.get("op_npz")), op_1)
        self.assertEqual(Path(ctx.state.get("v1_frames_npz")), frames_1)
        self.assertEqual(ctx.state.get("op_measurement_id"), first_id)
        op_1_bytes = op_1.read_bytes()
        with np.load(op_1) as data:
            op_meta = json.loads(str(data["meta_json"].item()))
        with np.load(frames_1) as data:
            frames_meta = json.loads(str(data["meta_json"].item()))
        self.assertEqual(op_meta, frames_meta)
        self.assertEqual(op_meta["measurement_id"], first_id)
        self.assertEqual(frames_meta["measurement_id"], first_id)

        second = common.execute_purpose("p07", module.TITLE, module.run, ctx)
        second_id = second["cache"]["measurement_id"]
        self.assertNotEqual(first_id, second_id)
        # Attempt 1's evidence is never overwritten by the re-run.
        self.assertEqual(op_1.read_bytes(), op_1_bytes)
        self.assertTrue(frames_1.is_file())
        op_2 = Path(second["cache"]["operating_point_npz"])
        self.assertEqual(op_2.name, f"operating_point_{second_id}.npz")
        self.assertTrue((Path(out) / "state" / f"v1_frames_u16_{second_id}.npz").is_file())
        self.assertFalse(list((Path(out) / "state").rglob("*.tmp")))

    def test_all_13_purposes_run_offline(self):
        seed = {"Gpol0": 1.0, "Gpol1": 0.85, "Tint0": 18000, "Tint1": 17000,
                "half_well_dn": 28000.0, "Gpol3": 1.0, "Tint3": 7000}
        for pid, module_name, title, _temp in PURPOSES:
            with self.subTest(purpose=pid):
                ctx, station, out, _state = self.make_ctx(out=self.temp / f"out-{pid}",
                                                          state=self.temp / f"state-{pid}.json",
                                                          seed_state=seed)
                module = purpose_module(pid)
                summary = common.execute_purpose(pid, title, module.run, ctx, **self.power_kwargs(pid))
                self.assertIn(summary["status"], ("ok", "skipped"), summary)
                purpose_dir = Path(out) / pid
                self.assertTrue((purpose_dir / "summary.json").is_file())
                self.assertTrue((purpose_dir / "report.md").is_file())
                self.assertTrue(summary["power_cycle_audit"])
                self.assertTrue(station.detector_close_count >= 1)
                offs = [entry for entry in station.output_order if entry[1] is False]
                if offs:
                    self.assertEqual(offs[-2:], [("detector_power", False), ("cooler_power", False)])
                safe_roles = [entry["role"] for entry in summary["power_cycle_audit"]
                              if entry["action"] == "safe_off"]
                self.assertIn("detector_power", safe_roles)
                self.assertIn("cooler_power", safe_roles)
                self.assertFalse(list(purpose_dir.rglob("*.raw")), "禁止归档 RAW")
                station.close()

    def test_p02_fast_dmm_alarm_continues_capture(self):
        ctx, station, out, _state = self.make_ctx(seed_state={"dmm_timeout_fast_s": 0.3})
        ctx.provider.dmm_jitter_v = 0.01
        module = purpose_module("p02")
        summary = common.execute_purpose("p02", module.TITLE, module.run, ctx,
                                         skip_detector_on_initially=True)
        self.assertEqual(summary["status"], "ok")
        self.assertTrue(summary["dmm_alarm"])
        self.assertTrue(summary["dmm_stability"]["alarm"])
        self.assertIn("capture", summary)
        self.assertTrue((Path(out) / "p02" / "summary.json").is_file())

    def test_simprovider_prepare_sets_it6332a_limits(self):
        bench = FakeBench()
        ctx, _station, _out, _state = self.make_ctx()
        ctx.station._bench = bench
        provider = common.SimProvider(SDK_BIN_DIR, control_port=29101, use_server=True)
        provider.prepare(ctx)
        calls = [entry for entry in bench.calls if entry[0] == "IR_SetPowerChannel"]
        self.assertEqual(len(calls), 2, calls)
        by_channel = {int(entry[1][0]): float(entry[1][2]) for entry in calls}
        config_roles = ctx.station.config["roles"]
        self.assertEqual(by_channel[int(config_roles["cooler_power"]["channel"])], 2.0)
        self.assertEqual(by_channel[int(config_roles["detector_power"]["channel"])], 1.5)
        virtual = common._make_station(ctx.options)
        self.assertEqual((virtual["roles"]["cooler_power"]["channel"],
                          virtual["roles"]["cooler_power"]["expected_current_a"]), (1, 2.0))
        self.assertEqual((virtual["roles"]["detector_power"]["channel"],
                          virtual["roles"]["detector_power"]["expected_current_a"]), (2, 1.5))

    def test_simprovider_server_state_without_proxy(self):
        import json as _json
        import threading as _threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        state = {
            "detector": {"powered": True, "integration_us": 1234, "gpol_v": 1.5},
            "power": {"output": [False, True, False]},
            "blackbody": {"actual_c": 21.0},
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                payload = _json.dumps(state).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = _threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        ctx, _station, _out, _state = self.make_ctx()
        bench = FakeBench()
        ctx.station._bench = bench
        provider = common.SimProvider(SDK_BIN_DIR, control_port=server.server_port, use_server=True)
        self.addCleanup(provider.close)
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1",
                                     "HTTPS_PROXY": "http://127.0.0.1:1",
                                     "http_proxy": "http://127.0.0.1:1",
                                     "https_proxy": "http://127.0.0.1:1"}):
            result = provider.capture(ctx, integration_us=1000, frame_hz=50, gpol_v=1.0,
                                      frames=2, discard=0)
        self.assertEqual(result.integration_us, 1234)
        self.assertAlmostEqual(result.gpol_v, 1.5)
        self.assertAlmostEqual(provider.blackbody_actual_c, 21.0)
        self.assertEqual(bench.gpol_calls, [("det", 1.0)])
        self.assertEqual(len(bench.applied), 1)
        self.assertEqual([cmd for cmd, _ in bench.applied[0][1]], [0x50, 0x51])
        self.assertEqual(int.from_bytes(bench.applied[0][1][1][1], "little"), 19000)
        state["detector"]["powered"] = False
        before_gpol = len(bench.gpol_calls)
        before_applied = len(bench.applied)
        with self.assertRaisesRegex(RuntimeError, "powered=False"):
            provider.capture(ctx, integration_us=1000, frame_hz=50, gpol_v=1.0, frames=1, discard=0)
        self.assertEqual(len(bench.gpol_calls), before_gpol)
        self.assertEqual(len(bench.applied), before_applied)
        self.assertEqual(common.cli_exit_code({"status": "ok"}), 0)
        self.assertEqual(common.cli_exit_code({"status": "skipped"}), 0)
        self.assertEqual(common.cli_exit_code({"status": "error"}), 1)

    def test_run_all_purposes_with_mock_station(self):
        import purposes.run_all_purposes as run_all
        original_build = common.build_context
        out = self.temp / "suite"
        state = self.temp / "suite-state.json"

        def fake_build(argv=None, **_kwargs):
            bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"), "camera": "FX3"})
            station = FakeStation(make_config(self.temp, self.profile), bench)
            return original_build(argv, station=station, provider=common.SimProvider(SDK_BIN_DIR),
                                  log=lambda _message: None)

        with patch("purposes.common.build_context", side_effect=fake_build):
            suite = run_all.main(["--only", "12,13", "--fast", "--target", "sim-fpa",
                                  "--out-dir", str(out), "--state-file", str(state), "--frames", "4"])
        self.assertEqual([item["purpose_id"] for item in suite["purposes"]], ["p12", "p13"])
        self.assertEqual(suite["status"], "ok")
        self.assertTrue((out / "suite_summary.json").is_file())
        self.assertTrue((out / "suite_report.md").is_file())
        for pid in ("p12", "p13"):
            self.assertTrue((out / pid / "summary.json").is_file())

    def test_p08_kb_nuc2_runs_through_the_sdk_two_point_nuc(self):
        op_npz = self.temp / "op_p08.npz"
        v1 = np.full((8, 8), 1000.0)
        v2 = np.full((8, 8), 1100.0)
        v2[0, 0] = 1000.0  # zero-difference pixel (V2 == V1)
        ctx, _station, out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz),
                                                              "Gpol0": 1.0, "Tint0": 1000})
        self.seed_operating_point(op_npz, ctx, integration_us=1000, gpol_v=1.0,
                                  v1_mean=v1, v2_mean=v2)
        module = purpose_module("p08")
        summary = common.execute_purpose("p08", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["source"], "state_npz")
        self.assertIn("IR_BuildTwoPointNucF64", summary["formula"])
        self.assertIn("IR_ApplyAffineMapF64", summary["formula"])
        self.assertIn("IR_analysis.dll", summary["detector_path"])
        self.assertEqual(summary["zero_delta_pixels"], 1)
        self.assertEqual(summary["total_pixels"], 64)
        self.assertTrue(summary["zero_delta_alarm"])
        self.assertEqual(summary["zero_delta_policy"], "sdk_safe_divide_k0_b_mean1")
        self.assertIsNone(summary["sdk_fallback"])

        mean1, mean2 = float(v1.mean()), float(v2.mean())
        with np.load(summary["cache"]["kb_npz"]) as data:
            k_map, b_map, nuc_v1 = data["k_map"], data["b_map"], data["nuc_v1"]
        normal = v2 != v1
        self.assertEqual(k_map[0, 0], 0.0)
        np.testing.assert_allclose(b_map[0, 0], mean1, rtol=1e-12)
        expected_k = np.zeros_like(v1)
        expected_k[normal] = (mean1 - mean2) / (v1[normal] - v2[normal])
        np.testing.assert_allclose(k_map[normal], expected_k[normal], rtol=1e-12)
        np.testing.assert_allclose(b_map[normal], mean1 - expected_k[normal] * v1[normal],
                                   rtol=1e-12)
        # Two-point NUC maps V1 onto MeanV1 everywhere (including the safe-divide pixels).
        np.testing.assert_allclose(nuc_v1, mean1, rtol=1e-9)
        self.assertTrue((Path(out) / "p08" / "summary.json").is_file())

    def test_p08_zero_delta_fallback_is_explicit_and_bounded(self):
        op_npz = self.temp / "op_p08_fallback.npz"
        v1 = np.full((6, 6), 1000.0)
        v2 = np.full((6, 6), 1100.0)
        v2[2, 3] = 1000.0
        ctx, _station, _out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz)})
        self.seed_operating_point(op_npz, ctx, integration_us=1000, gpol_v=1.0,
                                  v1_mean=v1, v2_mean=v2)
        module = purpose_module("p08")
        real = analysis_api.build_two_point_nuc
        masks = []

        def flaky(dll, first, second, *, valid_mask=None):
            masks.append(valid_mask)
            if len(masks) == 1:
                raise RuntimeError("IR_BuildTwoPointNucF64 (4) zero delta pixels rejected")
            return real(dll, first, second, valid_mask=valid_mask)

        with patch.object(analysis_api, "build_two_point_nuc", side_effect=flaky):
            summary = module.run(ctx)
        self.assertEqual(len(masks), 2, "必须先尝试无掩码调用，再受控补做安全掩码重算")
        self.assertIsNone(masks[0])
        self.assertEqual(int(masks[1][2, 3]), 0)
        self.assertEqual(summary["zero_delta_pixels"], 1)
        self.assertEqual(summary["sdk_fallback"]["masked_pixels"], 1)
        self.assertIn("zero delta", summary["sdk_fallback"]["sdk_error"])
        with np.load(summary["cache"]["kb_npz"]) as data:
            self.assertEqual(data["k_map"][2, 3], 0.0)
            self.assertAlmostEqual(float(data["b_map"][2, 3]), 1000.0, places=9)
            self.assertAlmostEqual(float(data["nuc_v1"][0, 0]), 1000.0, places=6)

    def test_p08_sdk_error_without_zero_delta_is_not_swallowed(self):
        op_npz = self.temp / "op_p08_error.npz"
        v1 = np.full((5, 5), 1000.0)
        v2 = np.full((5, 5), 1100.0)
        ctx, _station, _out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz)})
        self.seed_operating_point(op_npz, ctx, integration_us=1000, gpol_v=1.0,
                                  v1_mean=v1, v2_mean=v2)
        module = purpose_module("p08")
        with patch.object(analysis_api, "build_two_point_nuc",
                          side_effect=RuntimeError("IR_BuildTwoPointNucF64 (4) boom")):
            with self.assertRaisesRegex(RuntimeError, "IR_BuildTwoPointNucF64"):
                module.run(ctx)

    def test_p12_flicker_uses_ir_flicker_detect(self):
        ctx, _station, out, _state = self.make_ctx(seed_state={"Gpol0": 1.0, "Tint0": 1000})
        dll = common.analysis_dll(ctx)
        module = purpose_module("p12")
        rng = np.random.default_rng(3)
        frames = (1000 + 3 * rng.standard_normal((12, 8, 8))).astype(np.uint16)
        frames[4:, 2, 5] = np.uint16(9000)
        stats = module._flicker(dll, frames, sigma_multiplier=5.0, exceed_frames=5)
        for key in ("flicker_count", "flicker_coords", "sigma_multiplier", "exceed_frames",
                    "max_exceed_frames"):
            self.assertIn(key, stats)
        self.assertIn("IR_FlickerDetect", stats["detector_path"])
        self.assertEqual(stats["flicker_count"], 1)
        self.assertEqual(stats["flicker_coords"], [[2, 5]])
        self.assertEqual(stats["exceed_frames"], 5)
        self.assertEqual(stats["max_exceed_frames"], frames.shape[0] - 4)
        self.assertEqual(stats["frame_count"], frames.shape[0])
        direct = analysis_api.flicker_detect(dll, frames, std_dev_multiplier=5.0,
                                            exceed_count_threshold=5)
        self.assertEqual(stats["flicker_count"], direct["flicker_count"])
        self.assertEqual(int(direct["flicker_mask"][2, 5]), 1)
        with self.assertRaisesRegex(ValueError, "阈值"):
            module._flicker(dll, frames[:4], exceed_frames=5)

    def test_p12_summary_keeps_published_keys_and_traceability(self):
        ctx, _station, out, _state = self.make_ctx(seed_state={"Gpol0": 1.0, "Gpol1": 0.85,
                                                              "Tint0": 18000, "Tint1": 17000})
        module = purpose_module("p12")
        summary = common.execute_purpose("p12", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["sigma_multiplier"], 5.0)
        self.assertEqual(summary["exceed_frames"], 5)
        self.assertIn("flicker_count", summary)
        for key, item in summary["results"].items():
            for field in ("flicker_count", "flicker_coords", "sigma_multiplier",
                          "exceed_frames", "max_exceed_frames", "capture"):
                self.assertIn(field, item, f"{key} 缺少 {field}")
            self.assertIn("IR_FlickerDetect", item["detector_path"])
        self.assert_traceability_meta(summary["meta"])
        written = json.loads((Path(out) / "p12" / "summary.json").read_text(encoding="utf-8"))
        self.assert_traceability_meta(written["meta"])

    def assert_traceability_meta(self, meta):
        self.assertTrue(meta["sdk_station_version"])
        self.assertTrue(meta["sdk_analysis_version"])
        self.assertEqual(len(meta["station_config_hash"]), 64)
        self.assertEqual(len(meta["detector_profile_hash"]), 64)
        int(meta["station_config_hash"], 16)
        int(meta["detector_profile_hash"], 16)
        self.assertEqual(meta["statistics_mode"], "population")
        self.assertIsNone(meta["sdk_version_error"])

    def test_doc058_blackbody_range_clamp_and_strict_reject(self):
        ctx, station, _out, _state = self.make_ctx()
        bench = FakeBench()
        station._bench = bench
        station.config["roles"]["blackbody"] = {"device": "bb", "mode": "managed"}
        station.config["devices"]["bb"] = {
            "driver": "dcn1000",
            "connection": {"type": "serial", "port": "COM20", "timeout_ms": 1500},
        }
        ctx.provider = common.SimProvider(SDK_BIN_DIR, control_port=29101, use_server=True)
        bb_set = ctx.set_blackbody(120.0)
        self.assertTrue(bb_set["clamped"])
        self.assertAlmostEqual(bb_set["requested_c"], 120.0)
        self.assertAlmostEqual(bb_set["effective_setpoint_c"], 100.0)
        self.assertAlmostEqual(bb_set["driver_max_c"], 100.0)
        self.assertEqual(bench.blackbody_targets, [("bb", 100.0)])
        wait_res = ctx.wait_blackbody(120.0, timeout_s=1.0, interval_s=0.01)
        self.assertTrue(wait_res["passed"])
        self.assertTrue(wait_res["clamped"])
        self.assertAlmostEqual(wait_res["requested_c"], 120.0)
        self.assertAlmostEqual(wait_res["effective_setpoint_c"], 100.0)

        live_station = FakeStation(make_config(self.temp, self.profile), bench)
        live_station.config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
        live_station.config["devices"]["bb_real"] = {
            "driver": "pcn7-lt",
            "source": "real",
            "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": 2101},
        }
        self.addCleanup(live_station.close)
        before_targets = len(bench.blackbody_targets)
        live_ctx = common.build_context(
            ["--target", "live", "--out-dir", str(self.temp / "live_out")],
            station=live_station,
            provider=common.LiveProvider(),
            log=lambda _m: None,
        )
        with self.assertRaisesRegex(ValueError, "100.0"):
            live_ctx.set_blackbody(120.0)
        self.assertEqual(len(bench.blackbody_targets), before_targets)

    def test_p07_writes_condition_metadata_into_operating_point_cache(self):
        ctx, station, _out, _state = self.make_ctx(seed_state={"Gpol0": 1.25, "Tint0": 4000})
        settle_calls = []
        ctx.wait_interval = lambda seconds, **kwargs: settle_calls.append(float(seconds))
        module = purpose_module("p07")
        summary = common.execute_purpose("p07", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "ok")
        # The settle must be a cancellable ctx.wait_interval, never a bare time.sleep.
        self.assertEqual(settle_calls, [0.2, 0.2, 0.2])
        self.assertTrue(station.output_order)

        op_npz = Path(ctx.state.get("op_npz"))
        self.assertTrue(op_npz.is_file())
        with np.load(op_npz) as data:
            for key in ("v1_mean", "v2_mean", "vm_mean", "v1_noise", "meta_json"):
                self.assertIn(key, data.files, key)
            meta = json.loads(str(data["meta_json"].item()))
        self.assertEqual(meta["integration_us"], 4000)
        self.assertEqual(meta["frame_hz"], 25)
        self.assertAlmostEqual(meta["gpol_v"], 1.25)
        self.assertEqual(meta["detector_profile_hash"], common.detector_profile_hash(ctx.profile_data))
        self.assertEqual(meta["station_config_hash"], common.station_config_fingerprint(ctx.config))
        self.assertEqual(meta["temperatures_c"], {"v1": 20.0, "v2": 35.0, "vm": 27.5})
        self.assertEqual(len(meta["measurement_id"]), 32)
        int(meta["measurement_id"], 16)
        self.assertTrue(meta["created_utc"].endswith("+00:00"))
        self.assertEqual(ctx.state.get("op_measurement_id"), meta["measurement_id"])
        self.assertEqual(summary["cache"]["meta"]["measurement_id"], meta["measurement_id"])

    def test_p08_operating_point_cache_binding_accepts_matching_and_rejects_stale(self):
        def run_case(name, *, cache_tint=1000, cache_gpol=1.0, tint=1000, gpol=1.0,
                     meta=True, meta_overrides=None):
            out = self.temp / f"p08-{name}"
            state = self.temp / f"p08-{name}.json"
            op_npz = self.temp / f"p08-{name}.npz"
            ctx, _station, _out, _state = self.make_ctx(
                out=out, state=state,
                seed_state={"op_npz": str(op_npz), "Gpol0": gpol, "Tint0": tint})
            v1 = np.full((4, 4), 1000.0)
            v2 = np.full((4, 4), 1100.0)
            self.seed_operating_point(op_npz, ctx, integration_us=cache_tint, gpol_v=cache_gpol,
                                      meta=meta, meta_overrides=meta_overrides,
                                      v1_mean=v1, v2_mean=v2)
            return purpose_module("p08").run(ctx)

        matched = run_case("match")
        self.assertEqual(matched["source"], "state_npz")
        self.assertTrue(matched["operating_point_cache"]["accepted"])
        self.assertIsNone(matched["operating_point_cache"]["cache_rejected_reason"])
        self.assertEqual(matched["operating_point_cache"]["meta"]["integration_us"], 1000)
        self.assertIsNone(matched["cache_rejected_reason"])
        self.assertTrue(matched["zero_delta_alarm"] is False)

        rejected = {
            "integration_us": run_case("tint", cache_tint=900),
            "gpol_v": run_case("gpol", cache_gpol=0.9),
            "detector_profile_hash": run_case("profile", meta_overrides={
                "detector_profile_hash": "0" * 64}),
            "missing_meta_json": run_case("nometa", meta=False),
        }
        for key, summary in rejected.items():
            with self.subTest(bound=key):
                self.assertEqual(summary["source"], "live_capture")
                cache = summary["operating_point_cache"]
                self.assertFalse(cache["accepted"])
                self.assertTrue(cache["cache_rejected_reason"])
                self.assertNotEqual(cache["cache_rejected_reason"], "")
                self.assertEqual(summary["cache_rejected_reason"], cache["cache_rejected_reason"])
        self.assertIn("integration_us", rejected["integration_us"]["operating_point_cache"]["cache_rejected_reason"])
        self.assertIn("gpol_v", rejected["gpol_v"]["operating_point_cache"]["cache_rejected_reason"])
        self.assertIn("detector_profile_hash",
                      rejected["detector_profile_hash"]["operating_point_cache"]["cache_rejected_reason"])
        self.assertIn("meta_json",
                      rejected["missing_meta_json"]["operating_point_cache"]["cache_rejected_reason"])

    def test_p10_operating_point_cache_rejection_falls_back_to_live_capture(self):
        module = purpose_module("p10")
        for name, meta_overrides, meta in (("match", None, True),
                                           ("stale", {"integration_us": 1000}, True),
                                           ("nometa", None, False)):
            with self.subTest(cache=name):
                op_npz = self.temp / f"p10-{name}.npz"
                ctx, _station, _out, _state = self.make_ctx(
                    out=self.temp / f"p10-out-{name}", state=self.temp / f"p10-{name}.json",
                    seed_state={"op_npz": str(op_npz), "Tint0": 5000})
                v1 = np.full((4, 4), 1000.0)
                v2 = np.full((4, 4), 950.0)
                vm = (v1 + v2) / 2.0
                vn = np.full((4, 4), 5.0)
                self.seed_operating_point(op_npz, ctx, integration_us=5000, gpol_v=1.0,
                                          meta=meta, meta_overrides=meta_overrides,
                                          v1_mean=v1, v2_mean=v2, vm_mean=vm, v1_noise=vn)
                summary = module.run(ctx)
                self.assertEqual(summary["status"], "ok")
                if name == "match":
                    self.assertEqual(summary["source"], "state_npz")
                    self.assertTrue(summary["operating_point_cache"]["accepted"])
                    self.assertIsNone(summary["operating_point_cache"]["cache_rejected_reason"])
                    self.assertIsNone(summary["cache_rejected_reason"])
                else:
                    self.assertEqual(summary["source"], "live_capture")
                    self.assertTrue(summary["operating_point_cache"]["cache_rejected_reason"])
                    self.assertEqual(summary["cache_rejected_reason"],
                                     summary["operating_point_cache"]["cache_rejected_reason"])
                self.assertIn("chip_grade", summary["gb"])

    def test_p09_requires_finite_measured_vi_for_every_sample(self):
        module = purpose_module("p09")
        # Only measured "voltage" counts: "set_voltage" is a setpoint, never a substitute.
        self.assertIsNone(module._power_sample({"set_voltage": 12.0, "current": 0.5}))
        self.assertIsNone(module._power_sample({"voltage": 12.0, "current": None}))
        self.assertIsNone(module._power_sample({"voltage": None, "current": 1.0}))
        self.assertIsNone(module._power_sample({"voltage": 12.0, "current": True}))
        self.assertIsNone(module._power_sample({"voltage": True, "current": 1.0}))
        self.assertIsNone(module._power_sample({"voltage": float("nan"), "current": 1.0}))
        self.assertIsNone(module._power_sample({"voltage": 12.0, "current": float("inf")}))
        self.assertIsNone(module._power_sample(None))
        with self.assertRaisesRegex(RuntimeError, "无效电压/电流"):
            module._aggregate([None, None], [None, None], "测试板功耗", expected_count=2)
        self.assertAlmostEqual(
            module._power_sample({"voltage": 12.0, "current": 0.5})["power_w"], 6.0)

        ctx, _station, _out, _state = self.make_ctx(seed_state={"Gpol0": 1.0, "Tint0": 1000})
        scripted = {
            "detector_power": [
                {"voltage": 12.0, "current": 1.0},
                {"voltage": 12.0, "current": 2.0},
                {"voltage": 12.0, "current": 5.0},
            ],
            "cooler_power": [
                {"voltage": 12.0, "current": 0.5},
                {"voltage": 12.0, "current": 1.0},
                {"voltage": 12.0, "current": 0.5},
            ],
        }
        seen = {"detector_power": 0, "cooler_power": 0}

        def fake_power(role):
            value = scripted[role][seen[role]]
            seen[role] += 1
            return dict(value)

        ctx.power = fake_power
        with patch.object(common.PurposeContext, "fast", new_callable=PropertyMock,
                          return_value=False):
            summary = module.run(ctx)
        self.assertEqual(summary["samples"], 3)
        self.assertEqual(seen, {"detector_power": 3, "cooler_power": 3})
        detector = summary["detector_power"]
        self.assertEqual(detector["aggregation"], "mean")
        self.assertAlmostEqual(detector["power_w"], 32.0)          # (12 + 24 + 60) / 3
        self.assertAlmostEqual(detector["min_power_w"], 12.0)
        self.assertAlmostEqual(detector["max_power_w"], 60.0)
        self.assertEqual(detector["samples_used"], 3)
        self.assertEqual(detector["samples_rejected"], 0)
        self.assertEqual(len(detector["readings"]), 3)
        cooler = summary["cooler_power"]
        self.assertAlmostEqual(cooler["power_w"], 8.0)             # (6 + 12 + 6) / 3
        self.assertEqual(cooler["samples_used"], 3)
        # total/detector/cooler aggregate the exact same accepted sample population
        self.assertAlmostEqual(summary["total_power_w"], 40.0)
        self.assertAlmostEqual(summary["total_power"]["min_power_w"], 18.0)
        self.assertAlmostEqual(summary["total_power"]["max_power_w"], 66.0)
        self.assertEqual(summary["total_power"]["samples_used"], 3)

    def test_p09_any_invalid_reading_fails_the_run_instead_of_dropping_samples(self):
        module = purpose_module("p09")

        def run_with(detector, cooler):
            ctx, _station, _out, _state = self.make_ctx(seed_state={"Gpol0": 1.0, "Tint0": 1000})
            readings = {"detector_power": list(detector), "cooler_power": list(cooler)}
            ctx.power = lambda role: dict(readings[role].pop(0))
            with patch.object(common.PurposeContext, "fast", new_callable=PropertyMock,
                              return_value=False):
                return module.run(ctx)

        invalid_cases = {
            "detector_none_current": ([{"voltage": 12.0, "current": 1.0},
                                       {"voltage": 12.0, "current": None},
                                       {"voltage": 12.0, "current": 1.0}],
                                      [{"voltage": 12.0, "current": 0.5}] * 3),
            "cooler_nan_voltage": ([{"voltage": 12.0, "current": 1.0}] * 3,
                                   [{"voltage": 12.0, "current": 0.5},
                                    {"voltage": float("nan"), "current": 0.5},
                                    {"voltage": 12.0, "current": 0.5}]),
            "setpoint_only_voltage": ([{"voltage": 12.0, "current": 1.0},
                                       {"set_voltage": 12.0, "current": 1.0},
                                       {"voltage": 12.0, "current": 1.0}],
                                      [{"voltage": 12.0, "current": 0.5}] * 3),
        }
        for name, (detector, cooler) in invalid_cases.items():
            with self.subTest(case=name):
                with self.assertRaisesRegex(RuntimeError, "有限实测电压/电流"):
                    run_with(detector, cooler)

    def test_repeated_runs_preserve_immutable_attempts_and_update_latest_view(self):
        ctx, _station, out, _state = self.make_ctx()
        purpose_dir = Path(out) / "attempt_probe"

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 1.5}],
                    "npz_payload": {"probe": np.arange(3)}}

        first = common.execute_purpose("attempt_probe", "尝试归档", body, ctx)
        attempt_1 = Path(first["attempt_dir"])
        self.assertEqual(attempt_1.name, "attempt_001")
        self.assertEqual(first["attempt_id"], "attempt_001")
        self.assertEqual(first["_artifacts_dir"], str(attempt_1))
        for name in ("summary.json", "report.md", "curves.csv", "attempt_probe.npz"):
            self.assertTrue((attempt_1 / name).is_file(), name)
        attempt_1_summary = (attempt_1 / "summary.json").read_bytes()
        attempt_1_report = (attempt_1 / "report.md").read_bytes()
        latest = json.loads((purpose_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["attempt_id"], "attempt_001")
        for name in ("curves.csv", "attempt_probe.npz", "report.md"):
            self.assertTrue((purpose_dir / name).is_file(), name)

        second = common.execute_purpose("attempt_probe", "尝试归档", body, ctx)
        attempt_2 = Path(second["attempt_dir"])
        self.assertEqual(attempt_2.name, "attempt_002")
        self.assertNotEqual(attempt_1, attempt_2)
        # Prior attempt artifacts stay byte-identical: re-runs never destroy evidence.
        self.assertEqual((attempt_1 / "summary.json").read_bytes(), attempt_1_summary)
        self.assertEqual((attempt_1 / "report.md").read_bytes(), attempt_1_report)
        for name in ("summary.json", "report.md", "curves.csv", "attempt_probe.npz"):
            self.assertTrue((attempt_2 / name).is_file(), name)
        latest = json.loads((purpose_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["attempt_id"], "attempt_002")
        self.assertEqual(latest["attempt_dir"], str(attempt_2))
        self.assertEqual(latest["artifacts"]["latest"]["summary_json"],
                         str(purpose_dir / "summary.json"))
        self.assertFalse(list(purpose_dir.rglob("*.tmp")), "原子写入不得留下 .tmp 残留")
        self.assertEqual(sorted(p.name for p in (purpose_dir / "attempts").iterdir()),
                         ["attempt_001", "attempt_002"])

    def test_operating_point_metadata_and_payload_schema_is_strict(self):
        ctx, _station, _out, _state = self.make_ctx()
        temperatures = {"v1": 20.0, "v2": 35.0, "vm": 27.5}

        def probe(name, *, meta_overrides=None, drop=(), arrays=None,
                  keys=("v1_mean", "v2_mean"), expected_temperatures=temperatures,
                  measurement_id=None, expected_integration=1000, expected_gpol=1.0):
            op_npz = self.temp / f"schema_{name}.npz"
            meta = common.build_operating_point_meta(ctx, integration_us=1000, frame_hz=25,
                                                    gpol_v=1.0)
            meta.update(meta_overrides or {})
            for key in drop:
                meta.pop(key, None)
            payload = dict(arrays if arrays is not None else {
                "v1_mean": np.ones((4, 4)), "v2_mean": np.full((4, 4), 2.0)})
            payload["meta_json"] = np.array(json.dumps(meta, ensure_ascii=False))
            np.savez_compressed(op_npz, **payload)
            return common.load_operating_point(
                ctx, integration_us=expected_integration, frame_hz=25, gpol_v=expected_gpol,
                keys=keys, expected_temperatures=expected_temperatures,
                expected_measurement_id=measurement_id, cache_path=op_npz)

        maps, status = probe("valid")
        self.assertIsNotNone(maps, status["reason"])
        self.assertTrue(status["accepted"])
        self.assertAlmostEqual(float(maps["v1_mean"][0, 0]), 1.0)
        maps, status = probe("gpol_within_tolerance", expected_gpol=1.0 + 5e-10)
        self.assertIsNotNone(maps, status["reason"])

        rejected = {
            # strict int types: floats / bools are not "1000"
            "float_integration": dict(meta_overrides={"integration_us": 1000.9}),
            "bool_integration": dict(meta_overrides={"integration_us": True}),
            "float_frame_hz": dict(meta_overrides={"frame_hz": 25.0}),
            "integration_mismatch": dict(meta_overrides={"integration_us": 1001}),
            # gpol is compared with isclose(abs_tol=1e-9), never with a 6-decimal rounding
            "gpol_rounded_away": dict(meta_overrides={"gpol_v": 1.0 + 1e-7}),
            "gpol_not_numeric": dict(meta_overrides={"gpol_v": "1.0"}),
            "gpol_bool": dict(meta_overrides={"gpol_v": True}),
            "station_hash": dict(meta_overrides={"station_config_hash": "0" * 64}),
            "profile_hash": dict(meta_overrides={"detector_profile_hash": "0" * 64}),
            "measurement_id_missing": dict(drop=("measurement_id",)),
            "measurement_id_blank": dict(meta_overrides={"measurement_id": "   "}),
            "created_utc_missing": dict(drop=("created_utc",)),
            "temperatures_missing": dict(drop=("temperatures_c",)),
            "temperatures_not_object": dict(meta_overrides={
                "temperatures_c": [20.0, 35.0, 27.5]}),
            "temperatures_v1_mismatch": dict(meta_overrides={
                "temperatures_c": {"v1": 21.0, "v2": 35.0, "vm": 27.5}}),
            "temperatures_non_finite": dict(meta_overrides={
                "temperatures_c": {"v1": 20.0, "v2": 35.0, "vm": float("nan")}}),
            # payload structural validation
            "array_missing": dict(arrays={"v1_mean": np.ones((4, 4))}),
            "array_ndim": dict(arrays={"v1_mean": np.ones(16), "v2_mean": np.ones(16)}),
            "array_empty": dict(arrays={"v1_mean": np.zeros((0, 4)),
                                        "v2_mean": np.zeros((0, 4))}),
            "array_dtype": dict(arrays={"v1_mean": np.array([["a", "b"], ["c", "d"]]),
                                        "v2_mean": np.array([["a", "b"], ["c", "d"]])}),
            "array_bool": dict(arrays={"v1_mean": np.ones((4, 4), dtype=bool),
                                       "v2_mean": np.ones((4, 4), dtype=bool)}),
            "array_non_finite": dict(arrays={"v1_mean": np.full((4, 4), np.inf),
                                             "v2_mean": np.ones((4, 4))}),
            "array_shape_mismatch": dict(arrays={"v1_mean": np.ones((4, 4)),
                                                 "v2_mean": np.ones((4, 5))}),
            "measurement_id_foreign": dict(measurement_id="f" * 32),
        }
        for name, kwargs in rejected.items():
            with self.subTest(case=name):
                maps, status = probe(name, **kwargs)
                self.assertIsNone(maps, f"{name} 不应通过严格校验")
                self.assertFalse(status["accepted"])
                self.assertTrue(status["reason"])
                self.assertTrue(status["reason"].startswith(
                    ("metadata_mismatch:", "cache_payload_invalid:", "meta_json_invalid:")))

    def test_p10_uses_cache_or_capture_conditions_instead_of_stale_tint_op(self):
        module = purpose_module("p10")

        def make(seed_state, *, cache_meta_integration=None, name="run"):
            op_npz = self.temp / f"p10-cond-{name}.npz"
            ctx, _station, _out, _state = self.make_ctx(
                out=self.temp / f"p10-cond-out-{name}", state=self.temp / f"p10-cond-{name}.json",
                seed_state={"op_npz": str(op_npz), **seed_state})
            v1 = np.full((4, 4), 1000.0)
            v2 = np.full((4, 4), 950.0)
            vm = (v1 + v2) / 2.0
            vn = np.full((4, 4), 5.0)
            if cache_meta_integration is None:
                np.savez_compressed(op_npz)  # no metadata at all -> rejected
            else:
                self.seed_operating_point(op_npz, ctx, integration_us=cache_meta_integration,
                                          gpol_v=1.0, v1_mean=v1, v2_mean=v2, vm_mean=vm,
                                          v1_noise=vn)
            return module.run(ctx)

        cached = make({"Tint0": 5000, "Tint_op": 777}, cache_meta_integration=5000, name="cache")
        self.assertEqual(cached["source"], "state_npz")
        # The accepted cache supplies the integration; a stale Tint_op is never consulted.
        self.assertEqual(cached["conditions"]["integration_us"], 5000)
        self.assertEqual(cached["calc_params"]["integration_time_us"], 5000)
        self.assertTrue(cached["integration_overridden_from_config"])
        self.assertEqual(cached["conditions"]["temperatures_c"],
                         {"v1": 20.0, "v2": 35.0, "vm": 27.5})
        self.assertEqual(cached["conditions"]["frame_hz"], 25)
        self.assertAlmostEqual(cached["conditions"]["gpol_v"], 1.0)

        live = make({"Tint0": 5000, "Tint_op": 777}, cache_meta_integration=None, name="live")
        self.assertEqual(live["source"], "live_capture")
        # Fresh capture reports the parameters it actually used, never the stale Tint_op.
        self.assertEqual(live["conditions"]["integration_us"], 5000)
        self.assertEqual(live["calc_params"]["integration_time_us"], 5000)
        self.assertTrue(live["cache_rejected_reason"])

    def test_latest_view_drops_stale_payloads_and_writes_a_manifest(self):
        ctx, _station, out, _state = self.make_ctx()
        purpose_dir = Path(out) / "latest_probe"

        def with_payload(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 1.5}],
                    "npz_payload": {"probe": np.arange(2)}}

        first = common.execute_purpose("latest_probe", "最新视图", with_payload, ctx)
        for name in ("curves.csv", "latest_probe.npz"):
            self.assertTrue((purpose_dir / name).is_file(), name)
        manifest = json.loads((purpose_dir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["attempt_id"], "attempt_001")
        self.assertEqual(manifest["attempt_dir"], first["attempt_dir"])
        self.assertEqual(manifest["summary_json"], first["artifacts"]["summary_json"])
        self.assertEqual(manifest["report_md"], first["artifacts"]["report_md"])
        self.assertEqual(manifest["curves_csv"], first["artifacts"]["curves_csv"])
        self.assertEqual(manifest["npz"], first["artifacts"]["npz"])
        self.assertEqual(manifest["latest"]["summary_json"], str(purpose_dir / "summary.json"))

        def bare(_ctx):
            return {"status": "ok"}

        second = common.execute_purpose("latest_probe", "最新视图", bare, ctx)
        # The new attempt produced no curves/npz: the latest view must not keep the old ones.
        self.assertFalse((purpose_dir / "curves.csv").exists())
        self.assertFalse((purpose_dir / "latest_probe.npz").exists())
        self.assertFalse((Path(second["attempt_dir"]) / "curves.csv").exists())
        latest_summary = json.loads((purpose_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertNotIn("curves", latest_summary)
        manifest = json.loads((purpose_dir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["attempt_id"], "attempt_002")
        self.assertIsNone(manifest["curves_csv"])
        self.assertIsNone(manifest["npz"])
        self.assertFalse(list(purpose_dir.rglob("*.tmp")), "原子写入不得留下 .tmp 残留")
        # The older attempt keeps its own payload untouched.
        self.assertTrue((Path(first["attempt_dir"]) / "curves.csv").is_file())
        self.assertTrue((Path(first["attempt_dir"]) / "latest_probe.npz").is_file())

    def test_failed_atomic_writes_leave_no_tmp_files(self):
        text_target = self.temp / "atomic" / "summary.json"
        with patch("purposes.common.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                common._atomic_write_text(text_target, "{}")
        self.assertFalse(text_target.exists())
        self.assertFalse(list(text_target.parent.glob("*.tmp")))

        npz_target = self.temp / "atomic" / "cache.npz"
        with patch("purposes.common.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                common.save_npz_atomic(npz_target, {"a": np.arange(2)})
        self.assertFalse(npz_target.exists())
        self.assertFalse(list(npz_target.parent.glob("*.tmp")))

    def test_manual_review_sidecar_and_latest_view_sync(self):
        ctx, _station, out, _state = self.make_ctx()

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 2.0}]}

        first = common.execute_purpose("review_probe", "人工复核", body, ctx)
        purpose_dir = Path(out) / "review_probe"
        attempt_1 = Path(first["attempt_dir"])
        attempt_summary = attempt_1 / "summary.json"
        attempt_report = attempt_1 / "report.md"
        latest_summary = purpose_dir / "summary.json"
        latest_report = purpose_dir / "report.md"
        report_before = attempt_report.read_text(encoding="utf-8")

        result = common.record_manual_review(attempt_summary, decision="pass", operator="操作员 A",
                                            note="目视无异常")
        self.assertEqual(result["manual_review"]["decision"], "pass")
        self.assertTrue(result["latest_synced"])
        self.assertEqual(result["report_md"], str(attempt_report))
        saved = json.loads(attempt_summary.read_text(encoding="utf-8"))
        self.assertEqual(saved["manual_review"]["operator"], "操作员 A")
        report_after = attempt_report.read_text(encoding="utf-8")
        self.assertNotEqual(report_after, report_before)
        self.assertIn("操作员 A", report_after)
        # attempt summary, latest summary and both Markdown reports stay identical.
        self.assertEqual(json.loads(latest_summary.read_text(encoding="utf-8"))["manual_review"],
                         saved["manual_review"])
        self.assertEqual(latest_report.read_text(encoding="utf-8"), report_after)
        sidecar_path = purpose_dir / "manual_reviews.json"
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        entry = sidecar["attempts"]["attempt_001"]
        self.assertEqual(entry["manual_review"]["operator"], "操作员 A")
        self.assertEqual([item["decision"] for item in entry["manual_review_history"]], ["pass"])
        self.assertEqual(entry["attempt_dir"], str(attempt_1))
        self.assertFalse(list(purpose_dir.rglob("*.tmp")))

        second = common.execute_purpose("review_probe", "人工复核", body, ctx)
        attempt_2 = Path(second["attempt_dir"])
        common.record_manual_review(attempt_2 / "summary.json", decision="fail", operator="操作员 B")
        self.assertEqual(json.loads(latest_summary.read_text(encoding="utf-8"))
                         ["manual_review"]["operator"], "操作员 B")
        # Reviewing the older (non-latest) attempt must not overwrite the latest view.
        old_result = common.record_manual_review(attempt_1 / "summary.json",
                                                decision="inconclusive", operator="操作员 C")
        self.assertFalse(old_result["latest_synced"])
        self.assertEqual(json.loads(latest_summary.read_text(encoding="utf-8"))
                         ["manual_review"]["operator"], "操作员 B")
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(set(sidecar["attempts"]), {"attempt_001", "attempt_002"})
        self.assertEqual([item["decision"] for item in
                          sidecar["attempts"]["attempt_001"]["manual_review_history"]],
                         ["pass", "inconclusive"])

    def test_review_history_is_shared_between_root_and_attempt_summaries(self):
        """Codex scenario: root verdict #1, attempt verdict #2 -> both keep [#1, #2]."""
        ctx, _station, out, _state = self.make_ctx()

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 3.0}]}

        summary = common.execute_purpose("shared_review", "共享复核", body, ctx)
        purpose_dir = Path(out) / "shared_review"
        attempt_dir = Path(summary["attempt_dir"])
        attempt_summary = attempt_dir / "summary.json"
        root_summary = purpose_dir / "summary.json"
        self.assertEqual(json.loads(root_summary.read_text(encoding="utf-8"))["attempt_id"],
                         "attempt_001")

        # Verdict #1 is recorded against the root (latest) view.
        first = common.record_manual_review(root_summary, decision="pass", operator="操作员 A")
        self.assertTrue(first["latest_synced"])
        self.assertEqual(first["attempt_summary_json"], str(attempt_summary))
        self.assertEqual([item["decision"] for item in json.loads(
            attempt_summary.read_text(encoding="utf-8"))["manual_review_history"]], ["pass"])

        # Verdict #2 is recorded against the archived attempt summary: it must *append* to the
        # authoritative history, not restart from the attempt's own (stale) baseline.
        second = common.record_manual_review(attempt_summary, decision="fail", operator="操作员 B")
        self.assertTrue(second["latest_synced"])
        self.assertEqual([item["decision"] for item in
                          json.loads(attempt_summary.read_text(encoding="utf-8"))
                          ["manual_review_history"]], ["pass", "fail"])
        self.assertEqual([item["decision"] for item in
                          json.loads(root_summary.read_text(encoding="utf-8"))
                          ["manual_review_history"]], ["pass", "fail"])
        self.assertEqual([item["decision"] for item in
                          json.loads(root_summary.read_text(encoding="utf-8"))
                          ["manual_review_history"]],
                         [item["decision"] for item in
                          json.loads(attempt_summary.read_text(encoding="utf-8"))
                          ["manual_review_history"]])
        sidecar = json.loads((purpose_dir / "manual_reviews.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in
                          sidecar["attempts"]["attempt_001"]["manual_review_history"]],
                         ["pass", "fail"])
        self.assertEqual(sidecar["attempts"]["attempt_001"]["manual_review"]["operator"], "操作员 B")
        # Reports of both views match the (appended) summaries.
        self.assertIn("操作员 B", (attempt_dir / "report.md").read_text(encoding="utf-8"))
        self.assertEqual((purpose_dir / "report.md").read_text(encoding="utf-8"),
                         (attempt_dir / "report.md").read_text(encoding="utf-8"))

        # A third verdict through the root keeps appending (never overwrites the earlier ones).
        common.record_manual_review(root_summary, decision="inconclusive", operator="操作员 C")
        for view in (attempt_summary, root_summary):
            self.assertEqual([item["decision"] for item in
                              json.loads(view.read_text(encoding="utf-8"))
                              ["manual_review_history"]], ["pass", "fail", "inconclusive"])
        sidecar = json.loads((purpose_dir / "manual_reviews.json").read_text(encoding="utf-8"))
        self.assertEqual([item["operator"] for item in
                          sidecar["attempts"]["attempt_001"]["manual_review_history"]],
                         ["操作员 A", "操作员 B", "操作员 C"])

    def test_p11_rejects_non_uint16_frame_caches(self):
        def run_case(dtype):
            out = self.temp / f"p11-dtype-{np.dtype(dtype).name}"
            measurement_id = "00112233445566778899aabbccddeeff"
            frames_path = out / "state" / f"v1_frames_u16_{measurement_id}.npz"
            ctx, _station, out, _state = self.make_ctx(
                out=out, state=self.temp / f"p11-dtype-{np.dtype(dtype).name}.json",
                seed_state={"Gpol0": 1.0, "Tint0": 1000,
                            "op_measurement_id": measurement_id,
                            "v1_frames_npz": str(frames_path)})
            frames = common.synthesize_frames(integration_us=1000, gpol_v=1.0, blackbody_c=20.0,
                                              frames=20, size=16).astype(dtype)
            meta = common.build_operating_point_meta(ctx, integration_us=1000, frame_hz=25,
                                                    gpol_v=1.0, measurement_id=measurement_id)
            common.save_npz_atomic(frames_path, {
                "frames": frames,
                "meta_json": json.dumps(meta, ensure_ascii=False, sort_keys=True),
            })
            ctx.state.update({"v1_frames_npz": str(frames_path),
                              "op_measurement_id": measurement_id})
            ctx.state.save()
            summary = purpose_module("p11").run(ctx)
            return summary, frames_path

        # A float32/int32 stack with otherwise valid metadata must be rejected *before* the SDK call
        # (a mismatch would otherwise raise a TypeError inside compute_noise3d_org).
        for dtype in (np.float32, np.int32):
            with self.subTest(dtype=np.dtype(dtype).name):
                summary, frames_path = run_case(dtype)
                self.assertEqual(summary["status"], "ok")
                self.assertEqual(summary["source"], "live_capture")
                self.assertIn("frames_dtype_mismatch", summary["cache_rejected_reason"])
                self.assertTrue(summary["frames_cache"]["cache_rejected_reason"])
                self.assertFalse(summary["frames_cache"]["accepted"])
                self.assertFalse(summary["frames_preserved"])
                self.assertTrue(frames_path.is_file(), "被拒绝的旧缓存仍是历史证据")
                self.assertTrue(np.isfinite(summary["components"]["delta_total"]))

        # uint16 is accepted as the canonical archive dtype.
        summary, frames_path = run_case(np.uint16)
        self.assertEqual(summary["source"], "state_npz")
        self.assertIsNone(summary["cache_rejected_reason"])
        self.assertEqual(summary["frames_preserved"], [str(frames_path)])

    def test_review_history_never_leaks_between_attempts(self):
        """Reviewing attempt_002 first must not seed attempt_001's history with attempt_002's pass."""
        ctx, _station, out, _state = self.make_ctx()

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 4.0}]}

        first = common.execute_purpose("cross_review", "跨尝试复核", body, ctx)
        second = common.execute_purpose("cross_review", "跨尝试复核", body, ctx)
        purpose_dir = Path(out) / "cross_review"
        attempt_1 = Path(first["attempt_dir"]) / "summary.json"
        attempt_2 = Path(second["attempt_dir"]) / "summary.json"
        root_summary = purpose_dir / "summary.json"
        self.assertEqual(attempt_1.parent.name, "attempt_001")
        self.assertEqual(attempt_2.parent.name, "attempt_002")
        self.assertEqual(json.loads(root_summary.read_text(encoding="utf-8"))["attempt_id"],
                         "attempt_002")

        # attempt_002 (the current latest) is reviewed first.
        common.record_manual_review(attempt_2, decision="pass", operator="操作员 B")
        self.assertEqual([item["decision"] for item in json.loads(
            root_summary.read_text(encoding="utf-8"))["manual_review_history"]], ["pass"])

        # The first review of attempt_001 must start from an EMPTY baseline: the root summary
        # mirrors attempt_002 and must never donate its "pass" verdict.
        common.record_manual_review(attempt_1, decision="fail", operator="操作员 A")
        history_1 = json.loads(attempt_1.read_text(encoding="utf-8"))["manual_review_history"]
        self.assertEqual([item["decision"] for item in history_1], ["fail"])
        self.assertEqual([item["operator"] for item in history_1], ["操作员 A"])
        # attempt_002 and the latest root view are untouched by attempt_001's review.
        for view in (attempt_2, root_summary):
            saved = json.loads(view.read_text(encoding="utf-8"))
            self.assertEqual([item["decision"] for item in saved["manual_review_history"]], ["pass"])
            self.assertEqual(saved["manual_review"]["operator"], "操作员 B")
        sidecar = json.loads((purpose_dir / "manual_reviews.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in
                          sidecar["attempts"]["attempt_001"]["manual_review_history"]], ["fail"])
        self.assertEqual([item["decision"] for item in
                          sidecar["attempts"]["attempt_002"]["manual_review_history"]], ["pass"])

        # A second review of attempt_001 appends to its own (sidecar-authoritative) history only.
        common.record_manual_review(attempt_1, decision="inconclusive", operator="操作员 C")
        self.assertEqual([item["decision"] for item in json.loads(
            attempt_1.read_text(encoding="utf-8"))["manual_review_history"]],
                         ["fail", "inconclusive"])
        self.assertEqual([item["decision"] for item in json.loads(
            root_summary.read_text(encoding="utf-8"))["manual_review_history"]], ["pass"])

    def test_p10_zero_delta_records_gjb_alarm_in_fast_and_rejects_in_strict_live(self):
        op_npz = self.temp / "op_zero_delta.npz"
        v1 = np.full((8, 8), 1000.0, dtype=np.float64)
        v2 = np.full((8, 8), 950.0, dtype=np.float64)
        v2[0, 0] = 1000.0
        vm = (v1 + v2) / 2.0
        vn = np.full((8, 8), 5.0, dtype=np.float64)

        module = purpose_module("p10")
        ctx, station, _out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz), "Tint0": 5000})
        station.config["roles"]["blackbody"] = {"device": "bb_sim", "mode": "managed"}
        station.config["devices"]["bb_sim"] = {"driver": "pcn7-lt", "source": "simulated"}
        # The cache is bound to the *current* station fingerprint, so it must be seeded after the
        # blackbody role was added (any bench change invalidates older measurements by design).
        self.seed_operating_point(op_npz, ctx, integration_us=5000, gpol_v=1.0,
                                  v1_mean=v1, v2_mean=v2, vm_mean=vm, v1_noise=vn)
        res = module.run(ctx)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["source"], "state_npz")
        self.assertTrue(res["operating_point_cache"]["accepted"])
        self.assertTrue(res["gjb_alarm"])
        self.assertEqual(res["gjb"]["status"], "unavailable")
        self.assertEqual(res["gjb"]["zero_delta_pixels"], 1)
        self.assertIn("chip_grade", res["gb"])

        strict_bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"), "camera": "FX3"})
        strict_station = FakeStation(make_config(self.temp, self.profile), strict_bench)
        strict_station.config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
        strict_station.config["devices"]["bb_real"] = {"driver": "pcn7-lt", "source": "real"}
        self.addCleanup(strict_station.close)
        strict_state = common.StateFile(self.temp / "strict_state.json",
                                        initial={"op_npz": str(op_npz), "Tint0": 5000})
        strict_ctx = common.PurposeContext(
            common.PurposeOptions(target="live", fast=False, analysis_config=common.DEFAULT_ANALYSIS,
                                  sdk_dir=SDK_BIN_DIR),
            strict_station,
            common.LiveProvider(),
            strict_state,
            log=lambda _m: None,
        )
        # ``station_config_hash`` is part of the cache contract, so the strict bench needs its own
        # cache binding (identical pixel maps) to reach the GJB evaluation instead of a re-capture.
        self.seed_operating_point(op_npz, strict_ctx, integration_us=5000, gpol_v=1.0,
                                  v1_mean=v1, v2_mean=v2, vm_mean=vm, v1_noise=vn)
        with self.assertRaisesRegex(RuntimeError, "IR_GjbEvaluateMaps"):
            module.run(strict_ctx)


class PurposeStateFileContract(unittest.TestCase):
    """An existing state file is authoritative input: corruption must never be swallowed."""

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_corrupt_or_non_object_state_file_fails_loudly(self):
        path = self.temp / "state.json"
        for payload in ('{"Gpol0": 1.0,', "", "[1, 2]", "42", '"text"', "null", "true",
                        '{"a": 1} trailing'):
            with self.subTest(payload=payload):
                path.write_text(payload, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "StateFile 损坏或格式无效"):
                    common.StateFile(path)

    def test_missing_state_file_starts_empty_and_an_existing_one_loads(self):
        path = self.temp / "absent.json"
        empty = common.StateFile(path)
        self.assertEqual(empty.snapshot(), {})
        self.assertFalse(path.exists(), "读取缺失文件不得隐式创建它")
        path.write_text(json.dumps({"Gpol0": 1.25, "Tint0": 18000}), encoding="utf-8")
        loaded = common.StateFile(path)
        self.assertEqual(loaded.get("Gpol0"), 1.25)
        self.assertEqual(loaded.get("Tint0"), 18000)
        self.assertEqual(loaded.get("missing", "d"), "d")

    def test_initial_values_survive_a_miss_and_are_overridden_by_the_file(self):
        path = self.temp / "seeded.json"
        seeded = common.StateFile(path, initial={"Gpol0": 1.0, "keep": True})
        self.assertEqual(seeded.get("keep"), True)
        path.write_text(json.dumps({"Gpol0": 2.0}), encoding="utf-8")
        loaded = common.StateFile(path, initial={"Gpol0": 1.0, "keep": True})
        self.assertEqual(loaded.get("Gpol0"), 2.0)
        self.assertEqual(loaded.get("keep"), True)

    def test_directory_path_fails_loudly(self):
        # A directory is not a "first run": reading it must raise, never be treated as empty.
        with self.assertRaises(OSError):
            common.StateFile(self.temp)

    def test_unreadable_existing_state_file_propagates_oserror(self):
        path = self.temp / "locked.json"
        path.write_text("{}", encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                common.StateFile(path)


if __name__ == "__main__":
    unittest.main()
