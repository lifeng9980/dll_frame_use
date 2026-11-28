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
from unittest.mock import patch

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

    def test_p11_cleans_100_frame_cache(self):
        frames_path = self.temp / "out" / "state" / "v1_frames_u16.npz"
        frames_path.parent.mkdir(parents=True, exist_ok=True)
        frames = common.synthesize_frames(integration_us=1000, gpol_v=1.0, blackbody_c=20.0,
                                          frames=20, size=16)
        np.savez_compressed(frames_path, frames=frames, integration_us=1000, frame_hz=25, gpol_v=1.0)
        ctx, _station, out, _state = self.make_ctx(seed_state={"v1_frames_npz": str(frames_path),
                                                              "Gpol0": 1.0, "Tint0": 1000})
        module = purpose_module("p11")
        summary = common.execute_purpose("p11", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertFalse(frames_path.exists(), "p11 必须清理百帧缓存")
        self.assertIn(str(frames_path), summary["frames_cleaned"])
        self.assertTrue(np.isfinite(summary["components"]["delta_total"]))
        self.assertTrue((Path(out) / "p11" / "report.md").is_file())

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
        np.savez_compressed(op_npz, v1_mean=v1, v2_mean=v2)
        ctx, _station, out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz),
                                                              "Gpol0": 1.0, "Tint0": 1000})
        module = purpose_module("p08")
        summary = common.execute_purpose("p08", module.TITLE, module.run, ctx)
        self.assertEqual(summary["status"], "ok")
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
        np.savez_compressed(op_npz, v1_mean=v1, v2_mean=v2)
        ctx, _station, _out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz)})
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
        np.savez_compressed(op_npz, v1_mean=v1, v2_mean=v2)
        ctx, _station, _out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz)})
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

    def test_p10_zero_delta_records_gjb_alarm_in_fast_and_rejects_in_strict_live(self):
        op_npz = self.temp / "op_zero_delta.npz"
        v1 = np.full((8, 8), 1000.0, dtype=np.float64)
        v2 = np.full((8, 8), 950.0, dtype=np.float64)
        v2[0, 0] = 1000.0
        vm = (v1 + v2) / 2.0
        vn = np.full((8, 8), 5.0, dtype=np.float64)
        np.savez_compressed(op_npz, v1_mean=v1, v2_mean=v2, vm_mean=vm, v1_noise=vn)

        module = purpose_module("p10")
        ctx, station, _out, _state = self.make_ctx(seed_state={"op_npz": str(op_npz), "Tint0": 5000})
        station.config["roles"]["blackbody"] = {"device": "bb_sim", "mode": "managed"}
        station.config["devices"]["bb_sim"] = {"driver": "pcn7-lt", "source": "simulated"}
        res = module.run(ctx)
        self.assertEqual(res["status"], "ok")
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
        with self.assertRaisesRegex(RuntimeError, "IR_GjbEvaluateMaps"):
            module.run(strict_ctx)


if __name__ == "__main__":
    unittest.main()
