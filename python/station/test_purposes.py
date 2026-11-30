"""Offline tests for the 13 production-test purposes (mock Station + real IR_analysis.dll).

No hardware, no .raw archiving: synthetic frames are produced inside a temp dir by
``purposes.common.SimProvider`` and removed immediately after each capture.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import numpy as np

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

from bench import Bench, commands  # noqa: E402
from sdk_binding import _library_names, default_sdk_dir, load_sdk as load_sdk_libraries  # noqa: E402
from purposes import PURPOSES, artifacts, common, purpose_module  # noqa: E402
import analysis_api  # noqa: E402

# Unified discovery so ``$env:IRSDK_DIR`` alone never loads a different SDK directory.
SDK_BIN_DIR = Path(default_sdk_dir())
SDK_READY = all((SDK_BIN_DIR / name).is_file() for name in _library_names())

class FakeBinding:
    def __init__(self, station, role):
        self._station = station
        self.role = role

    def read(self):
        return dict(self._station.states[self.role])


def _npz_bytes(payload):
    """Serialise an in-memory npz payload the way ``save_npz_atomic`` would (for direct body runs)."""
    import numpy as np
    buffer = io.BytesIO()
    np.savez_compressed(buffer, **payload)
    return buffer.getvalue()


def _rfpn_tn_reference(mean_map, noise_map, valid_mask):
    """Independent NumPy reference of the archived engineering plugin (clipped 15x15 box)."""
    mean = np.asarray(mean_map, dtype=np.float64)
    noise = np.asarray(noise_map, dtype=np.float64)
    mask = np.asarray(valid_mask, dtype=np.uint8)
    rows, cols = mean.shape
    radius = 7
    valid = (mask != 0) & np.isfinite(mean) & np.isfinite(noise) & (noise >= 0.0)
    residual = np.zeros((rows, cols), dtype=np.float64)
    for row in range(rows):
        r0, r1 = max(0, row - radius), min(rows, row + radius + 1)
        for col in range(cols):
            c0, c1 = max(0, col - radius), min(cols, col + radius + 1)
            local_valid = valid[r0:r1, c0:c1]
            if valid[row, col] and local_valid.any():
                window = mean[r0:r1, c0:c1]
                residual[row, col] = float(mean[row, col] - np.mean(window[local_valid]))
    if not valid.any():
        raise ValueError("reference has no valid pixels")
    r_values, n_values = residual[valid], noise[valid]
    residual_mean = float(np.mean(r_values))
    sigma_hf = float(np.std(r_values, ddof=0))
    sigma_t = float(np.sqrt(np.mean(n_values ** 2)))
    if sigma_t == 0.0:
        raise ValueError("reference temporal-noise RMS is zero")
    outlier = np.zeros((rows, cols), dtype=np.uint8)
    if sigma_hf > 0.0:
        outlier[valid] = (np.abs(r_values - residual_mean) > 3.0 * sigma_hf).astype(np.uint8)
    return {
        "residual_map": residual,
        "outlier_mask": outlier,
        "metrics": {"hf_rfpn_dn": sigma_hf, "tn_rms_dn": sigma_t,
                    "ratio": sigma_hf / sigma_t,
                    "valid_count": int(np.count_nonzero(valid))},
    }


def purpose_common_summary(state_path, purpose_id):
    """Attempt id the committed index points at for one purpose (reader-facing check)."""
    return artifacts.read_state_commit(state_path)[0].get(str(purpose_id), {}).get("attempt_id")


class FakeStation:
    """Minimal Station surface used by the purposes (power roles + lifecycle + analysis dll).

    It implements the **current** Station hardware interface (no getattr/bench escape hatch), so the
    production ``LiveProvider`` routes through it exactly as it routes through a real ``Station``.
    """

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
        self._owner = None
        self.execution_tokens = []
        self.teardown_tokens = []
        self.stop_requests = 0
        self.capture_calls = 0
        self.blackbody_calls = 0
        self.init_calls = 0

    # ---- power (role bindings)
    def supply(self, role):
        return FakeBinding(self, role)

    def output(self, role, enabled):
        state = self.states[role]
        state["enabled"] = bool(enabled)
        state["voltage"] = 12.0 if enabled else 0.0
        state["current"] = (0.25 if role == "detector_power" else 0.5) if enabled else 0.0
        self.output_order.append((role, bool(enabled)))
        return {role: dict(state)}

    def _role_mode(self, role):
        role_cfg = (self.config.get("roles") or {}).get(role) or {}
        return role_cfg.get("mode", "managed")

    def verify_power_on(self, role, *, check_rating=True):
        """Mirror ``Station.verify_power_on``: mode-appropriate ON evidence, no inrush threshold."""
        if self._role_mode(role) == "manual":
            observation = self.supply(role).observation
            reading = observation.last_reading
            if (observation.source != "manual" or not observation.is_fresh()
                    or not (reading or {}).get("enabled")):
                raise RuntimeError(f"{role} 需要新鲜的人工供电确认")
            return dict(reading)
        return dict(self.states[role])

    # ---- execution ownership (same contract as the real Station)
    def begin_measurement(self, label="purpose", *, check_write_uncertain=True):
        if self._owner is not None:
            self._owner["depth"] += 1
            return self._owner["token"]
        self._owner = {"token": f"tok-{len(self.execution_tokens) + 1}", "label": label,
                       "depth": 1, "phase": "measuring"}
        self.execution_tokens.append((self._owner["token"], label))
        return self._owner["token"]

    def enter_teardown(self, token):
        if self._owner is not None and self._owner["token"] == token:
            self._owner["phase"] = "teardown"
            self.teardown_tokens.append(token)
            return True
        return False

    def end_measurement(self, token):
        if self._owner is None or self._owner["token"] != token:
            return False
        self._owner["depth"] -= 1
        if self._owner["depth"] > 0:
            return False
        self._owner = None
        return True

    def execution_state(self):
        return {"state": "RUNNING" if self._owner else "READY",
                "owner": None if self._owner is None else dict(self._owner),
                "write_uncertain": False}

    def assert_controllable(self, action="purpose", *, check_write_uncertain=True):
        return True

    def request_stop(self):
        self.stop_requests += 1
        if self._owner is not None and self._owner["phase"] == "measuring":
            self._owner["stop_requested"] = True
            return True
        return False

    def commit_measurement(self, token):
        if self._owner is None or self._owner["token"] != token:
            return False
        if self._owner.get("stop_requested"):
            raise common.PurposeCancelledError("操作员已取消当前运行")
        self._owner["phase"] = "teardown"
        return True

    def power_off_action(self, role, *, force=False, threshold=None):
        """Mirror ``Station.power_off_action``: detector-first ordering around ``output``."""
        if role == "cooler_power" and self.states["detector_power"]["enabled"]:
            raise RuntimeError("detector_power 仍处于上电状态，禁止关断 cooler_power")
        if role == "detector_power":
            # Mirror Station.output(): the detector link is released before the rail write, so a
            # link-close failure (IR_CloseDevice IO_ERROR) aborts the OFF instead of guessing.
            self.close_detector_connections()
        enabled = bool(self.states[role]["enabled"])
        if force or enabled:
            self.output(role, False)
            return {"role": role, "shared": False, "action": "output_off",
                    "verified": None, "verified_by": None}
        return {"role": role, "shared": False, "action": "already_off",
                "verified": None, "verified_by": None}

    # ---- detector / camera
    def initialize_detector(self, steps, settings, profile_data, *, acknowledge_uncertain=False,
                            log_fn=None, cancel_event=None):
        self.init_calls += 1
        det_id, det_cfg = self._detector()
        written = []
        for step in steps:
            self._bench.apply(commands(step, dict(settings or {}), profile_data),
                              log_fn or (lambda _m: None), det_id, det_cfg)
            written.append(step)
        return written

    def set_gpol(self, gpol_v, *, cancel_event=None):
        det_id, det_cfg = self._detector()
        return self._bench.set_detector_gpol(det_id, det_cfg, float(gpol_v))

    def apply_timing(self, settings, profile_data, *, log_fn=None, cancel_event=None):
        det_id, det_cfg = self._detector()
        wire = commands("timing", dict(settings or {}), profile_data)
        self._bench.apply(wire, log_fn or (lambda _m: None), det_id, det_cfg)
        return [[code, payload.hex()] for code, payload in wire]

    def capture_measurement(self, frames, discard, *, sample_std=0, keep_pixels=True):
        self.capture_calls += 1
        return self._bench.capture_with_maps(int(frames), int(discard),
                                            sample_std=int(sample_std), keep=bool(keep_pixels))

    def close_detector_connections(self):
        self.detector_close_count += 1

    # ---- blackbody / dmm
    def set_blackbody(self, target_c):
        self.blackbody_calls += 1
        bb_id, bb_cfg = self._role_device("blackbody")
        return self._bench.set_blackbody(bb_id, bb_cfg, float(target_c))

    def read_blackbody(self):
        bb_id, bb_cfg = self._role_device("blackbody")
        return self._bench.read_blackbody(bb_id, bb_cfg)

    def read_dmm(self):
        dmm_id, dmm_cfg = self._role_device("dmm")
        return self._bench.read_dmm(dmm_id, dmm_cfg)

    def _detector(self):
        role = (self.config.get("roles") or {}).get("detector") or {}
        device_id = role.get("device")
        return device_id, (self.config.get("devices") or {}).get(device_id) or {}

    def _role_device(self, name):
        role = (self.config.get("roles") or {}).get(name) or {}
        device_id = role.get("device")
        return device_id, (self.config.get("devices") or {}).get(device_id) or {}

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


@unittest.skipUnless(SDK_READY, f"SDK library pair not found: {SDK_BIN_DIR}")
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
    def op_meta_scalar(self, ctx, *, integration_us, gpol_v, frame_hz=25, overrides=None,
                       geometry=None):
        """UTF-8 ``meta_json`` scalar matching ``ctx`` (optionally with forced mismatches)."""
        meta = common.build_operating_point_meta(
            ctx, integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol_v,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=geometry)
        meta.update(overrides or {})
        return np.array(json.dumps(meta, ensure_ascii=False))

    def seed_operating_point(self, path, ctx, *, integration_us=1000, gpol_v=1.0,
                             frame_hz=25, meta=True, meta_overrides=None, **arrays):
        payload = dict(arrays)
        if meta:
            geometry = None
            for value in arrays.values():
                shape = np.asarray(value).shape
                if len(shape) >= 2:
                    geometry = [int(shape[-2]), int(shape[-1])]
                    break
            payload["meta_json"] = self.op_meta_scalar(
                ctx, integration_us=integration_us, gpol_v=gpol_v, frame_hz=frame_hz,
                overrides=meta_overrides, geometry=geometry)
        np.savez_compressed(path, **payload)
        return path

    # ------------------------------------------------- engineering RFPN/TN opt-in helpers
    def rfpn_plugin_snapshot(self):
        """Explicit, stable build product only: no implicit ``%TEMP%`` fallback.

        The SDK host keeps a loaded plugin resident for the process, so tests deliberately use
        the one explicit build artifact instead of creating per-test temporary DLL copies.
        """
        explicit = (os.environ.get("IR_APP_RFPN_TN_PLUGIN") or "").strip()
        if not explicit:
            self.skipTest("opt-in: 设置 IR_APP_RFPN_TN_PLUGIN 指向已稳定的工程插件后运行")
        candidate = Path(explicit)
        if not candidate.is_file():
            self.fail(f"IR_APP_RFPN_TN_PLUGIN 指向的插件不存在: {candidate}")
        return candidate

    def enable_rfpn_plugin(self, plugin):
        patcher = patch.dict(os.environ, {"IR_APP_RFPN_TN_PLUGIN": str(plugin)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return plugin

    def hil_station_provider(self):
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"),
                       "camera": "FX3"})
        station = FakeStation(make_config(self.temp, self.profile), bench)
        provider = common.SimProvider(SDK_BIN_DIR)
        self.addCleanup(station.close)
        self.addCleanup(provider.close)
        return station, provider

    def hil_argv(self, out, state, *, extra=()):
        return ["--target", "hil", "--fast", "--power-wait-s", "0",
                "--out-dir", str(out), "--state-file", str(state),
                "--sdk-dir", str(SDK_BIN_DIR), "--frames", "4", "--discard", "1",
                "--dut-id", "HIL-RFPN-01"] + list(extra)

    def hil_p07_evidence(self, *, state, out):
        """Real P07 author path: V1/V2/Vm + noise from three independently captured points."""
        argv = self.hil_argv(out, state)
        station, provider = self.hil_station_provider()
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None, purpose_id="p07")
        summary = common.execute_purpose("p07", purpose_module("p07").TITLE,
                                         purpose_module("p07").run, ctx)
        self.assertEqual(summary["status"], "ok", summary)
        common.stop_sim_blackbody()
        return argv, summary

    def publish_p07_fixture(self, ctx, *, arrays, measurement_id="0123456789abcdef0123456789abcdef",
                            npz_measurement_id=None, meta_overrides=None, status="ok",
                            partial=False, include_meta=True):
        """Publish a real P07 commit/attempt with caller-controlled (possibly invalid) payload."""
        op_name = f"operating_point_{measurement_id}.npz"
        geometry = None
        for value in arrays.values():
            shape = np.asarray(value).shape
            if len(shape) >= 2:
                geometry = [int(shape[-2]), int(shape[-1])]
                break
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            measurement_id=npz_measurement_id or measurement_id,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C,
            geometry=geometry)
        meta.update(meta_overrides or {})
        payload = dict(arrays)
        if include_meta:
            payload["meta_json"] = np.array(json.dumps(meta, ensure_ascii=False))

        def body(_ctx):
            return {
                "status": status,
                "partial": partial,
                "integration_us": 1000,
                "frame_hz": 25,
                "gpol_v": 1.0,
                "npz_payloads": {op_name: payload},
                "state_commit": {
                    "refs": {"op_npz": op_name},
                    "patch": {"op_measurement_id": measurement_id},
                    "summary_keys": {"op_npz": "operating_point_npz"},
                    "record": {"measurement_id": measurement_id, "purpose": "p07"},
                },
                "cache": {"operating_point_npz": op_name, "measurement_id": measurement_id,
                          "meta": dict(meta)},
            }

        summary = common.execute_purpose("p07", purpose_module("p07").TITLE, body, ctx)
        return summary, Path(summary["cache"]["operating_point_npz"])

    def hil_p07_fixture(self, *, state, out, arrays, **kwargs):
        """Compliant HIL P07 publication for edge-case payloads (missing Vm, zero TN, ...)."""
        argv = self.hil_argv(out, state)
        station, provider = self.hil_station_provider()
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None, purpose_id="p07")
        summary, op_path = self.publish_p07_fixture(ctx, arrays=arrays, **kwargs)
        common.stop_sim_blackbody()
        return argv, summary, op_path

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
        self.assertTrue(common.latest_summary_path(Path(out) / "p12", state_path=_state_of(ctx)).is_file())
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
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0, measurement_id=measurement_id,
            geometry=[int(frames.shape[-2]), int(frames.shape[-1])])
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
        self.assertEqual(Path(ctx.state.get("v1_frames_npz")), Path(frames_path),
                         "消费不得清除已验证的 frames 引用（可重复复算）")
        self.assertTrue(np.isfinite(summary["components"]["delta_total"]))
        self.assertFalse(list(out.rglob("*.tmp")), "原子写入不得留下 .tmp 残留")
        self.assertTrue((common.latest_summary_path(Path(out) / "p11", state_path=_state_of(ctx)).parent / "report.md").is_file())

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
                meta = common.build_operating_point_meta(
                    ctx, integration_us=1000, frame_hz=25, gpol_v=gpol,
                    measurement_id=measurement_id,
                    geometry=[int(frames.shape[-2]), int(frames.shape[-1])])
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
        # F04: both payloads live inside the immutable attempt (no shared ``state/`` copy).
        self.assertEqual(Path(second["cache"]["v1_frames_npz"]).parent,
                         Path(second["attempt_dir"]))
        self.assertFalse((Path(out) / "state").exists(),
                         "候选载荷不得再写到共享 state/ 目录")
        self.assertFalse(list(Path(second["attempt_dir"]).rglob("*.tmp")))



    def test_dut_change_isolates_measured_parameters(self):
        """Real entry: ``--dut-id DUT-B`` over an owner-less DUT-A state must not inherit parameters.

        No hand-set mask/drop: the context is built exactly like a CLI/GUI run and P07 runs for real
        through the fake provider, so the capture parameters are observed, not assumed.
        """
        state = self.temp / "dut-iso.json"
        out = self.temp / "out-dut-iso"
        # Owner-less legacy state: measured values without any ``dut_id``.
        state.write_text(json.dumps({"Gpol0": 2.7, "Tint0": 7654, "half_well_dn": 4321.0,
                                     "Gpol1": 1.9, "Tint1": 9000, "Tint3": 7000, "Gpol3": 1.1,
                                     "Tint_gpol": 5000}), encoding="utf-8")
        ctx, station, _o, _p = self.make_ctx(out=out, state=state,
                                             extra_argv=("--dut-id", "DUT-B"))
        self.assertEqual(ctx.dut_id, "DUT-B")
        self.assertTrue(ctx.dut_stale_measured, "无主实测值不得当作新样件权威")
        for name in ("Gpol0", "Tint0", "half_well_dn", "Tint_gpol"):
            self.assertIsNone(ctx.state.get(name), f"换件后不得读到旧 {name}")

        p07 = purpose_module("p07")
        summary = common.execute_purpose("p07", p07.TITLE, p07.run, ctx)
        self.assertEqual(summary["status"], "ok")
        # Actual capture conditions prove the run used presets, not the stale parameters.
        self.assertEqual(summary["integration_us"], 1000)
        self.assertEqual(summary["gpol_v"], 1.0)
        self.assertEqual(summary["frame_hz"], 25)

        on_disk = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["dut_id"], "DUT-B", "首次正式提交必须记录权威身份")
        self.assertEqual(on_disk["Tint_op"], 1000, "本次新参数随同一提交发布")
        self.assertEqual(on_disk["Gpol_op"], 1.0)
        self.assertTrue(Path(on_disk["op_npz"]).is_file())
        for stale in ("Gpol0", "Gpol1", "Tint_gpol", "Tint1", "Tint3", "Gpol3"):
            self.assertNotIn(stale, on_disk, f"旧样件实测参数 {stale} 必须被清除而不是复活")
        self.assertEqual(ctx.state.get("Tint_op"), 1000, "提交后本 Context 必须读到新值")
        self.assertFalse(ctx.dut_stale_measured, "成功切换后必须解除本次 mask/drop")
        self.assertEqual(tuple(ctx.dut_drop_on_commit), ())

        # A second commit in the same Context must not delete the freshly published values.
        common.execute_purpose("p13", "关机", lambda _c: {"status": "ok"}, ctx,
                               power_off_only=True)
        after = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(after["Tint_op"], 1000, "第二次提交不得删掉已发布的新参数")
        self.assertEqual(after["dut_id"], "DUT-B")

        reopened = common.StateFile(state)
        self.assertIsNone(reopened.get("Gpol0"), "重开 StateFile 后不得继承旧参数")
        self.assertEqual(reopened.get("dut_id"), "DUT-B")

    def test_same_dut_keeps_measured_parameters(self):
        state = self.temp / "dut-same.json"
        out = self.temp / "out-dut-same"
        state.write_text(json.dumps({"dut_id": "DUT-A", "Gpol0": 2.7, "Tint0": 7654}),
                         encoding="utf-8")
        ctx, _s, _o, _p = self.make_ctx(out=out, state=state, extra_argv=("--dut-id", "DUT-A"))
        self.assertEqual(ctx.state.get("Gpol0"), 2.7, "同一 DUT 必须保留实测参数")
        self.assertFalse(getattr(ctx, "dut_stale_measured", False))
        summary = common.execute_purpose("p07", "工作点测试",
                                        lambda _c: {"status": "ok"}, ctx)
        on_disk = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["Gpol0"], 2.7)
        self.assertEqual(on_disk["Tint0"], 7654)
        self.assertEqual(summary["meta"]["dut_id"], "DUT-A")

    def test_dut_swap_with_a_failing_commit_keeps_the_old_evidence_bytes(self):
        state = self.temp / "dut-swap-fail.json"
        out = self.temp / "out-dut-swap-fail"
        state.write_text(json.dumps({"Gpol0": 2.7, "Tint0": 7654}), encoding="utf-8")
        before = state.read_bytes()
        ctx, _s, _o, _p = self.make_ctx(out=out, state=state, extra_argv=("--dut-id", "DUT-B"))
        real_replace = common._atomic_write_text

        def flaky(path, text):
            if Path(path) == Path(state):
                raise OSError("state replace failed")
            return real_replace(path, text)

        common._atomic_write_text = flaky
        self.addCleanup(setattr, common, "_atomic_write_text", real_replace)
        with self.assertRaises(OSError):
            common.execute_purpose("p07", purpose_module("p07").TITLE,
                                   purpose_module("p07").run, ctx)
        self.assertEqual(state.read_bytes(), before, "提交替换失败不得改动旧状态字节")

    def test_dut_change_refusal_and_failure_leave_old_state_and_evidence_bytes(self):
        state = self.temp / "dut-fail.json"
        out = self.temp / "out-dut-fail"
        state.write_text(json.dumps({"dut_id": "DUT-A", "Gpol0": 2.7, "Tint0": 7654}),
                         encoding="utf-8")
        before = state.read_bytes()
        ctx, _s, _o, _p = self.make_ctx(out=out, state=state)
        ctx.dut_id, ctx.dut_id_source = "DUT-B", "explicit"
        ctx.dut_stale_measured = True
        ctx.dut_drop_on_commit = tuple(sorted(common.DUT_INHERITED_PARAM_KEYS))
        ctx.state.mask(common.DUT_INHERITED_PARAM_KEYS)
        with self.assertRaises(RuntimeError):
            common.execute_purpose("p07", "工作点测试",
                                   lambda _c: (_ for _ in ()).throw(RuntimeError("body boom")), ctx)
        self.assertEqual(state.read_bytes(), before, "失败不得改动旧状态字节")

    def test_p07_outputs_feed_p08_p10_p11_from_the_committed_cache(self):
        """Real P07 output -> P08/P10/P11 consume it through the state commit, no hardware action."""
        state = self.temp / "chain-state.json"
        out = self.temp / "out-chain"
        seed = {"Gpol0": 1.0, "Tint0": 1000}
        ctx, station, _out, _state = self.make_ctx(out=out, state=state, seed_state=seed)
        module = purpose_module("p07")
        p07 = common.execute_purpose("p07", module.TITLE, module.run, ctx)
        self.assertEqual(p07["status"], "ok")
        op_ref = p07["cache"]["operating_point_npz"]
        frames_ref = p07["cache"]["v1_frames_npz"]
        self.assertTrue(Path(op_ref).is_file())
        self.assertTrue(Path(frames_ref).is_file())
        committed = _commit_record(state, "p07")
        self.assertEqual(Path(committed["op_npz"]), Path(op_ref))
        self.assertEqual(Path(committed["v1_frames_npz"]), Path(frames_ref))
        p07_measurement = p07["cache"]["measurement_id"]

        for pid in ("p08", "p10"):
            with self.subTest(consumer=pid):
                consumer_ctx, consumer_station, _o, _s = self.make_ctx(
                    out=out, state=state)
                consumer_ctx.offline_analysis = True
                consumer_station.capture_calls = 0
                mod = purpose_module(pid)
                summary = common.execute_purpose(pid, mod.TITLE, mod.run, consumer_ctx)
                self.assertIn(summary["status"], ("ok", "skipped"), summary)
                self.assertEqual(summary.get("source"), "state_npz",
                                 f"{pid} 必须命中 P07 的提交缓存: {summary.get('source')}")
                self.assertEqual(consumer_station.capture_calls, 0,
                                 f"{pid} 纯离线复算不得触发采集")
                self.assertEqual(consumer_ctx.state.get("op_measurement_id"), p07_measurement)

        # P11 removes the frames reference after consuming it: run it last in its own context.
        p11_ctx, p11_station, _o, _s = self.make_ctx(out=out, state=state)
        p11_ctx.offline_analysis = True
        p11_station.capture_calls = 0
        mod = purpose_module("p11")
        p11 = common.execute_purpose("p11", mod.TITLE, mod.run, p11_ctx)
        self.assertIn(p11["status"], ("ok", "skipped"), p11)
        self.assertEqual(p11_station.capture_calls, 0, "P11 纯离线复算不得触发采集")
        self.assertEqual(p11["frames_cache"]["frames_npz"], frames_ref,
                         "P11 必须消费 P07 归档的那份 frames 证据")



    def test_p07_to_consumers_preflight_hil_classifies_offline_with_no_hardware(self):
        """HIL target (not sim-fpa) so ``purpose_preflight`` really classifies the run.

        After a P07 checkpoint, all three consumers must use the original full evidence.
        Offline recomputation issues no power output, blackbody write, initialisation or capture.
        """
        state = self.temp / "hil-state.json"
        out = self.temp / "out-hil"
        seed = {"Gpol0": 1.0, "Tint0": 1000}
        argv_base = ["--target", "hil", "--fast", "--power-wait-s", "0",
                     "--out-dir", str(out), "--state-file", str(state),
                     "--sdk-dir", str(SDK_BIN_DIR), "--frames", "4", "--discard", "1",
                     "--dut-id", "HIL-FAKE-01"]

        def simulated_station():
            bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"),
                           "camera": "FX3"})
            station = FakeStation(make_config(self.temp, self.profile), bench)
            provider = common.SimProvider(SDK_BIN_DIR)
            self.addCleanup(station.close)
            self.addCleanup(provider.close)
            return station, provider

        def run(pid, argv):
            station, provider = simulated_station()
            mod = purpose_module(pid)
            summary = common.run_purpose(pid, mod.TITLE, mod.run, argv,
                                         station=station, provider=provider)
            return summary, station

        p07, p07_station = run("p07", list(argv_base))
        self.assertEqual(p07["status"], "ok")
        self.assertFalse(p07["meta"]["offline_analysis"])
        p07_measurement = p07["cache"]["measurement_id"]
        committed = artifacts.read_state_commit(state)[0]["p07"]
        self.assertEqual(committed["measurement_id"], p07_measurement)

        # Run a real checkpoint before constructing any consumer context. Only session health
        # and hardware are simulated here. The Station health contract is tested separately.
        station, provider = simulated_station()
        for role in ("cooler_power", "detector_power"):
            station.output(role, True)
        station.output_order.clear()
        checkpoint_ctx = common.build_context(argv_base, station=station, provider=provider)
        checkpoint_ctx.state.set("Tint0", 2345)
        checkpoint_ctx.state.set("Gpol0", 1.7)
        point = common.RestartPoint(purpose_id="p07", step_name="workpoint", reason="20 C recheck",
                                    require_power_cycle=False, temperature_c=20.0)
        p07_module = purpose_module("p07")
        state_before = state.read_bytes()
        evidence_bytes = {key: Path(committed[key]).read_bytes()
                          for key in ("op_npz", "v1_frames_npz")}
        with patch.object(checkpoint_ctx, "expected_geometry", return_value=[1, 1]):
            with self.assertRaisesRegex(RuntimeError, "geometry"):
                common.retest_purpose(checkpoint_ctx, "p07", p07_module.TITLE, p07_module.run, point)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(state.read_bytes(), state_before)
        with patch.object(station, "power_session_health", return_value={"healthy": True}, create=True):
            partial = common.retest_purpose(checkpoint_ctx, "p07", p07_module.TITLE, p07_module.run, point)
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["source_measurement_id"], p07_measurement)
        self.assertNotEqual(partial["_artifacts_dir"], committed["attempt_dir"])
        self.assertFalse(partial["published"])
        self.assertEqual(station.output_order, [])
        self.assertEqual(state.read_bytes(), state_before)
        self.assertEqual(partial["conditions"], {"integration_us": 1000, "gpol_v": 1.0,
                                                 "frame_hz": 25})
        partial_npz, = Path(partial["_artifacts_dir"]).glob("p07_single20_*.npz")
        with np.load(partial_npz) as point_payload:
            self.assertEqual(set(point_payload.files), {"frames", "v1_mean", "v1_noise", "meta_json"})
            self.assertEqual(point_payload["frames"].shape[0], 20)

        for pid in ("p08", "p10", "p11"):
            with self.subTest(consumer=pid):
                summary, station = run(pid, list(argv_base))
                self.assertIn(summary["status"], ("ok", "skipped"), summary)
                self.assertTrue(summary["meta"]["offline_analysis"],
                                f"{pid} 预检必须分类为离线复算: {summary['meta']}")
                self.assertEqual(station.output_order, [], f"{pid} 不得上下电")
                self.assertEqual(station.blackbody_calls, 0, f"{pid} 不得写黑体")
                self.assertEqual(station.init_calls, 0, f"{pid} 不得初始化探测器")
                self.assertEqual(station.capture_calls, 0, f"{pid} 不得采集")
                cache_key, ref_key = (("frames_cache", "v1_frames_npz") if pid == "p11"
                                      else ("operating_point_cache", "op_npz"))
                cache = summary[cache_key]
                self.assertTrue(cache["accepted"])
                self.assertEqual(cache["meta"]["measurement_id"], p07_measurement)
                self.assertEqual(Path(cache["frames_npz" if pid == "p11" else "op_npz"]),
                                 Path(committed[ref_key]))
        self.assertEqual(artifacts.read_state_commit(state)[0]["p07"], committed)
        for key, original in evidence_bytes.items():
            self.assertEqual(Path(committed[key]).read_bytes(), original)

        # P11 twice on the same evidence: both runs succeed with zero hardware.
        for attempt in (1, 2):
            summary, station = run("p11", list(argv_base))
            self.assertIn(summary["status"], ("ok", "skipped"), summary)
            self.assertTrue(summary["meta"]["offline_analysis"])
            self.assertEqual(station.capture_calls, 0, f"P11 第 {attempt} 次复算不得采集")
            self.assertTrue(summary["frames_cache"]["accepted"],
                            "同一已验证 frames 引用必须可重复复算")

    def test_p07_to_consumers_through_the_official_preflight(self):
        """Same chain, but classified by ``run_purpose`` -> ``purpose_preflight`` (no hand-set verdict)."""
        state = self.temp / "preflight-state.json"
        out = self.temp / "out-preflight"
        seed = {"Gpol0": 1.0, "Tint0": 1000}
        ctx, _station, _o, _s = self.make_ctx(out=out, state=state, seed_state=seed)
        module = purpose_module("p07")
        p07 = common.execute_purpose("p07", module.TITLE, module.run, ctx)
        self.assertEqual(p07["status"], "ok")
        p07_measurement = p07["cache"]["measurement_id"]

        def run_through_preflight(pid):
            bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"),
                           "camera": "FX3"})
            station = FakeStation(make_config(self.temp, self.profile), bench)
            provider = common.SimProvider(SDK_BIN_DIR)
            self.addCleanup(station.close)
            self.addCleanup(provider.close)
            argv = ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
                    "--out-dir", str(out), "--state-file", str(state),
                    "--sdk-dir", str(SDK_BIN_DIR), "--frames", "4", "--discard", "1"]
            mod = purpose_module(pid)
            summary = common.run_purpose(pid, mod.TITLE, mod.run, argv,
                                        station=station, provider=provider)
            return summary, station

        for pid in ("p08", "p10"):
            with self.subTest(consumer=pid):
                summary, station = run_through_preflight(pid)
                self.assertIn(summary["status"], ("ok", "skipped"), summary)
                self.assertEqual(summary.get("source"), "state_npz",
                                 f"{pid} 预检必须判为离线命中缓存: {summary.get('source')}")
                self.assertEqual(station.capture_calls, 0, f"{pid} 不得触发采集")

        # P11 last (it used to drop the frames reference): verified identity, zero hardware.
        summary, station = run_through_preflight("p11")
        self.assertIn(summary["status"], ("ok", "skipped"), summary)
        self.assertEqual(station.capture_calls, 0, "P11 不得触发采集")
        self.assertTrue(summary["frames_cache"]["accepted"])
        self.assertEqual(Path(artifacts.read_state_commit(state)[0]["p07"]["op_npz"]).is_file(), True)
        self.assertEqual(artifacts.read_state_commit(state)[0]["p07"]["measurement_id"],
                         p07_measurement)


    def test_p08_bad_npz_and_state_failure_keep_the_previous_evidence(self):
        """P08-specific: a failed NUC archive or a failed state replace keeps the old kb_npz,
        published index and UI pointer."""
        state = self.temp / "p08-fault.json"
        out = self.temp / "out-p08-fault"
        seed = {"Gpol0": 1.0, "Tint0": 1000}
        ctx, _station, _o, _s = self.make_ctx(out=out, state=state, seed_state=seed)
        p07 = common.execute_purpose("p07", purpose_module("p07").TITLE,
                                     purpose_module("p07").run, ctx)
        self.assertEqual(p07["status"], "ok")
        p08 = purpose_module("p08")
        good = common.execute_purpose("p08", p08.TITLE, p08.run, ctx)
        self.assertIn(good["status"], ("ok", "skipped"))
        good_record = dict(artifacts.read_state_commit(state)[0]["p08"])
        good_npz = Path(good_record["kb_npz"])
        self.assertTrue(good_npz.is_file())
        good_bytes = good_npz.read_bytes()

        # (a) second P08 run with a corrupted NUC payload -> no new commit, previous evidence intact
        original_save = artifacts.save_npz_atomic

        def corrupt(path, payload):
            real = original_save(path, payload)
            if "p08" in Path(path).parts:
                path.write_bytes(b"not a zip")
            return real

        artifacts.save_npz_atomic = corrupt
        self.addCleanup(setattr, artifacts, "save_npz_atomic", original_save)
        with self.assertRaises(RuntimeError):
            common.execute_purpose("p08", p08.TITLE, p08.run, ctx)
        current = artifacts.read_state_commit(state)[0]["p08"]
        self.assertEqual(current["attempt_id"], good_record["attempt_id"],
                         "坏 NPZ 不得推进 P08 提交事实")
        self.assertEqual(Path(current["kb_npz"]), good_npz)
        self.assertEqual(good_npz.read_bytes(), good_bytes, "旧 NUC 证据必须字节不变")
        self.assertEqual(Path(ctx.state.get("kb_npz")), good_npz, "业务缓存引用不变")
        self.assertEqual(
            purpose_common_summary(state, "p08"), good_record["attempt_id"],
            "UI/读者索引仍指向上一份有效 attempt")

        # (b) third run: the state replace itself fails -> same guarantees
        artifacts.save_npz_atomic = original_save
        real_replace = common._atomic_write_text

        def flaky(path, text):
            if Path(path) == Path(state):
                raise OSError("state replace failed")
            return real_replace(path, text)

        common._atomic_write_text = flaky
        self.addCleanup(setattr, common, "_atomic_write_text", real_replace)
        with self.assertRaises(OSError):
            common.execute_purpose("p08", p08.TITLE, p08.run, ctx)
        current = artifacts.read_state_commit(state)[0]["p08"]
        self.assertEqual(current["attempt_id"], good_record["attempt_id"],
                         "提交写失败不得推进 P08 索引")
        self.assertEqual(good_npz.read_bytes(), good_bytes)


    def test_live_fast_run_does_not_replace_a_formal_p07_cache(self):
        """Real live path (fake bench, non-offline): formal P07 publishes; a fast P07 is diagnostic
        only -- state bytes and the previous NPZ stay byte-identical."""
        state = self.temp / "live-fast.json"
        out = self.temp / "out-live-fast"
        seed = {"Gpol0": 1.0, "Tint0": 1000}
        formal, _s, _o, _p = self.make_ctx(out=out, state=state, seed_state=seed)
        formal.options.target = "live"
        formal.options.fast = False
        formal.dut_id, formal.dut_id_source = "LIVE-FAKE-01", "explicit"
        p07 = purpose_module("p07")
        good = common.execute_purpose("p07", p07.TITLE, p07.run, formal)
        self.assertEqual(good["status"], "ok")
        self.assertTrue(good["published"], good.get("publication_eligible"))
        good_record = dict(artifacts.read_state_commit(state)[0]["p07"])
        good_npz = Path(good_record["op_npz"])
        good_bytes = good_npz.read_bytes()
        state_bytes = state.read_bytes()

        fast, _s2, _o2, _p2 = self.make_ctx(out=out, state=state)
        fast.options.target = "live"
        fast.dut_id, fast.dut_id_source = "LIVE-FAKE-01", "explicit"
        self.assertTrue(fast.fast)
        diagnostic = common.execute_purpose("p07", p07.TITLE, p07.run, fast)
        self.assertIn(diagnostic["status"], ("ok", "skipped"), diagnostic)
        self.assertTrue(diagnostic["meta"]["diagnostic_only"])
        self.assertFalse(diagnostic["meta"]["counts_as_live_measurement"])
        self.assertFalse(diagnostic["published"], "快测不得成为可复用发布")
        self.assertFalse(diagnostic["publication_eligible"])
        self.assertEqual(state.read_bytes(), state_bytes, "快测不得改写正式状态/工作参数")
        self.assertEqual(good_npz.read_bytes(), good_bytes, "旧正式 NPZ 必须字节不变")
        self.assertEqual(artifacts.read_state_commit(state)[0]["p07"]["attempt_id"],
                         good_record["attempt_id"])
        self.assertTrue(Path(diagnostic["attempt_dir"]).is_dir(), "快测诊断 attempt 必须保留可查看")

    def test_bad_commit_keeps_the_previous_cache_for_consumers(self):
        """After a failed P07 commit (bad payload), P08 still reads the previous good cache."""
        from purposes import artifacts as artifacts_module

        state = self.temp / "bad-state.json"
        out = self.temp / "out-bad"
        seed = {"Gpol0": 1.0, "Tint0": 1000}
        ctx, _station, _out, _state = self.make_ctx(out=out, state=state, seed_state=seed)
        module = purpose_module("p07")
        good = common.execute_purpose("p07", module.TITLE, module.run, ctx)
        good_measurement = good["cache"]["measurement_id"]

        original = artifacts_module.save_npz_atomic

        def corrupt(path, payload):
            real = original(path, payload)
            # Scope the fault to the P07 slice only: a consumer's own NPZ must stay writable.
            if "p07" in Path(path).parts:
                path.write_bytes(b"not a zip")
            return real

        artifacts_module.save_npz_atomic = corrupt
        self.addCleanup(setattr, artifacts_module, "save_npz_atomic", original)
        bad_ctx, _s, _o, _s2 = self.make_ctx(out=out, state=state)
        with self.assertRaises(RuntimeError):
            common.execute_purpose("p07", module.TITLE, module.run, bad_ctx)
        self.assertEqual(_commit_record(state, "p07")["measurement_id"], good_measurement,
                         "坏载荷不得推进提交事实")

        consumer_ctx, consumer_station, _o, _s = self.make_ctx(
            out=out, state=state)
        consumer_ctx.offline_analysis = True
        consumer_station.capture_calls = 0
        p08 = purpose_module("p08")
        summary = common.execute_purpose("p08", p08.TITLE, p08.run, consumer_ctx)
        self.assertEqual(summary.get("source"), "state_npz",
                         "消费者仍必须读到上一份有效缓存")
        self.assertEqual(consumer_ctx.state.get("op_measurement_id"), good_measurement)
        self.assertEqual(consumer_station.capture_calls, 0)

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
                latest_summary = common.latest_summary_path(purpose_dir,
                                                            state_path=_state_of(ctx))
                self.assertTrue(latest_summary.is_file())
                self.assertTrue((latest_summary.parent / "report.md").is_file())
                self.assertTrue(_commit_record(_state_of(ctx), pid),
                                "提交索引是唯一的最新指针（不生成根目录镜像）")
                self.assertFalse((purpose_dir / "latest.json").exists(),
                                 "普通发布不得再写每目的 latest.json")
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
        self.assertTrue(common.latest_summary_path(Path(out) / "p02",
                                                    state_path=_state_of(ctx)).is_file())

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
            self.assertTrue(common.latest_summary_path(out / pid, state_path=state).is_file())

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
        self.assertTrue(common.latest_summary_path(Path(out) / "p08", state_path=_state_of(ctx)).is_file())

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
        nuc_payload = summary["npz_payloads"]["kb_nuc2.npz"]
        with np.load(io.BytesIO(_npz_bytes(nuc_payload))) as data:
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

    # ------------------------------------------- engineering P08 RFPN/TN offline opt-in
    def test_p08_engineering_opt_in_consumes_p07_vm_offline_with_real_plugin(self):
        """Real P07 evidence -> official P08 entry -> real standalone plugin, zero hardware."""
        plugin = self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-state.json"
        out = self.temp / "eng-out"
        argv, p07 = self.hil_p07_evidence(state=state, out=out)
        p07_record = dict(artifacts.read_state_commit(state)[0]["p07"])
        op_path = Path(p07_record["op_npz"])
        op_bytes = op_path.read_bytes()
        with np.load(op_path) as data:
            v1, v2 = np.array(data["v1_mean"]), np.array(data["v2_mean"])
            vm, vm_noise = np.array(data["vm_mean"]), np.array(data["vm_noise"])
        self.assertGreater(float(np.std(vm)), 0.0, "P07 证据必须有非退化的独立 Vm")
        self.assertGreater(float(np.mean(vm_noise)), 0.0, "P07 证据必须有真实噪声")
        self.assertFalse(np.array_equal(v1, vm), "Vm 必须是独立温点而不是 V1 复制")

        station, provider = self.hil_station_provider()
        with patch.object(common, "sim_blackbody_device",
                          side_effect=AssertionError("工程 P08 不得启动黑体")), \
             patch.object(common, "stop_sim_blackbody",
                          side_effect=AssertionError("工程 P08 不得关闭全局黑体")), \
             patch.object(common, "analysis_dll",
                          side_effect=AssertionError("工程 P08 不得经 station.bench 取 DLL")):
            summary = common.run_purpose("p08", purpose_module("p08").TITLE,
                                         purpose_module("p08").run, list(argv),
                                         station=station, provider=provider)
        self.assertEqual(summary["status"], "ok", summary)
        self.assertTrue(summary["meta"]["offline_analysis"])
        self.assertEqual(station.output_order, [], "工程 P08 不得上下电")
        self.assertEqual(station.blackbody_calls, 0, "工程 P08 不得写黑体")
        self.assertEqual(station.init_calls, 0, "工程 P08 不得初始化探测器")
        self.assertEqual(station.capture_calls, 0, "工程 P08 不得采集")

        engineering = summary["rfpn_tn"]
        self.assertEqual(engineering["method"], "plugin:ir_quality.rfpn_tn")
        self.assertEqual(engineering["plugin_path"], str(plugin.resolve()))
        self.assertEqual(engineering["source"], "state_npz")
        self.assertEqual(engineering["source_measurement_id"], p07["cache"]["measurement_id"])
        self.assertEqual(engineering["vm_temperature_c"], 27.5)
        self.assertEqual(engineering["vm_actual_c"], 27.5)
        self.assertEqual(engineering["vm_shape"], list(vm.shape))
        self.assertEqual(engineering["source_measurement_class"], "hil")
        self.assertIn("rfpn_tn_vm.npz", engineering["npz"])
        for key in ("hf_rfpn_dn", "tn_rms_dn", "ratio", "valid_count"):
            self.assertIn(key, engineering["metrics"])
            self.assertTrue(np.isfinite(float(engineering["metrics"][key])), key)
        self.assertGreater(engineering["metrics"]["valid_count"], 0)
        self.assertGreater(engineering["metrics"]["tn_rms_dn"], 0.0)
        self.assertIn("rfpn_pct", summary)

        committed = artifacts.read_state_commit(state)[0]
        published = committed["p08"]
        tn_path = Path(published["attempt_dir"]) / engineering["npz"]
        kb_path = Path(summary["cache"]["kb_npz"])
        self.assertEqual(tn_path.name, "rfpn_tn_vm.npz")
        self.assertEqual(kb_path.name, "kb_nuc2.npz")
        self.assertTrue(tn_path.is_file())
        self.assertTrue(kb_path.is_file())
        with np.load(tn_path) as data:
            self.assertEqual(set(data.files), {"residual_map", "outlier_mask", "valid_mask"})
            residual = np.array(data["residual_map"])
            outlier = np.array(data["outlier_mask"])
            mask = np.array(data["valid_mask"])
            self.assertEqual(residual.shape, vm.shape)
            self.assertEqual(int(mask.sum()), engineering["metrics"]["valid_count"])
            self.assertTrue(np.all(np.isfinite(residual[mask.astype(bool)])))
        with np.load(kb_path) as data:
            k_map, b_map = np.array(data["k_map"]), np.array(data["b_map"])
        calibrated_vm = k_map * vm + b_map
        scaled_noise = np.abs(k_map) * vm_noise
        calibration_delta = v1 - v2
        reference_mask = (
            np.isfinite(v1) & np.isfinite(v2) & np.isfinite(calibration_delta)
            & (calibration_delta != 0.0)
            & np.isfinite(vm) & np.isfinite(vm_noise) & (vm_noise >= 0.0)
            & np.isfinite(k_map) & np.isfinite(b_map)
            & np.isfinite(calibrated_vm) & np.isfinite(scaled_noise)).astype(np.uint8)
        np.testing.assert_array_equal(mask, reference_mask)
        reference = _rfpn_tn_reference(calibrated_vm, scaled_noise, reference_mask)
        np.testing.assert_allclose(residual, reference["residual_map"],
                                   rtol=0.0, atol=1e-9)
        np.testing.assert_array_equal(outlier, reference["outlier_mask"])
        for key in ("hf_rfpn_dn", "tn_rms_dn", "ratio", "valid_count"):
            self.assertAlmostEqual(engineering["metrics"][key],
                                   reference["metrics"][key], places=9)
        self.assertEqual(Path(published["kb_npz"]), kb_path)
        self.assertEqual(published["rfpn_tn_npz"], engineering["npz"])
        self.assertEqual(published["rfpn_tn_source_measurement_id"],
                         p07["cache"]["measurement_id"])
        on_disk = json.loads(state.read_text(encoding="utf-8"))
        self.assertNotIn("rfpn_tn_npz", on_disk,
                         "工程 NPZ 不得成为业务顶层 state 指针")
        self.assertNotIn("rfpn_tn_source_measurement_id", on_disk)
        self.assertEqual(op_path.read_bytes(), op_bytes, "P07 不可变证据必须字节不变")

    def test_p08_engineering_offline_preflight_refuses_missing_vm_even_with_recapture(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-missing-vm.json"
        out = self.temp / "eng-missing-vm-out"
        v1 = np.full((8, 8), 1000.0)
        v2 = np.full((8, 8), 1100.0)
        argv, _p07, op_path = self.hil_p07_fixture(
            state=state, out=out, arrays={"v1_mean": v1, "v2_mean": v2})
        state_bytes = state.read_bytes()

        station, provider = self.hil_station_provider()
        with patch.object(common, "sim_blackbody_device",
                          side_effect=AssertionError("拒绝路径不得启动黑体")), \
             patch.object(common, "stop_sim_blackbody",
                          side_effect=AssertionError("工程 P08 拒绝路径不得关闭全局黑体")):
            with self.assertRaises(common.BlackbodyPreflightError):
                common.run_purpose("p08", purpose_module("p08").TITLE,
                                   purpose_module("p08").run,
                                   list(argv) + ["--allow-live-recapture"],
                                   station=station, provider=provider)
        self.assertEqual(state.read_bytes(), state_bytes, "预检拒绝不得改写已发布状态")
        self.assertEqual(station.output_order, [], "预检拒绝不得上下电")
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(station.init_calls, 0)
        self.assertEqual(station.capture_calls, 0)
        self.assertTrue(op_path.is_file())

    def test_p08_engineering_retest_preflight_refuses_invalid_archive_before_power(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-retest.json"
        out = self.temp / "eng-retest-out"
        argv, _p07, _op_path = self.hil_p07_fixture(
            state=state, out=out,
            arrays={"v1_mean": np.full((8, 8), 1000.0),
                    "v2_mean": np.full((8, 8), 1100.0)})
        state_bytes = state.read_bytes()
        station, provider = self.hil_station_provider()
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None, purpose_id="p08")
        self.assertEqual(ctx.state.path, state)
        point = common.RestartPoint(purpose_id="p08", step_name="rfpn-retest",
                                    reason="offline remeasure", require_power_cycle=False)
        with self.assertRaises(common.BlackbodyPreflightError):
            common.retest_purpose(ctx, "p08", purpose_module("p08").TITLE,
                                  purpose_module("p08").run, point)
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_top_level_op_npz_is_never_the_source(self):
        """A complete decoy at state['op_npz'] must never override published.p07 evidence."""
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-decoysource.json"
        out = self.temp / "eng-decoysource-out"
        argv, p07 = self.hil_p07_evidence(state=state, out=out)
        published_path = Path(artifacts.read_state_commit(state)[0]["p07"]["op_npz"])
        with np.load(published_path) as data:
            published_v1_mean = float(np.mean(data["v1_mean"]))
        published_bytes = published_path.read_bytes()

        # A *complete* alternate NPZ (all four arrays + valid metadata) at the top-level pointer.
        seed_station, seed_provider = self.hil_station_provider()
        seed_ctx = common.build_context(argv, station=seed_station, provider=seed_provider,
                                        log=lambda _message: None, purpose_id="p08")
        decoy = self.temp / "eng-decoy-complete.npz"
        self.seed_operating_point(
            decoy, seed_ctx, integration_us=1000, gpol_v=1.0,
            v1_mean=np.full((8, 8), 2000.0), v2_mean=np.full((8, 8), 2100.0),
            vm_mean=np.full((8, 8), 2050.0), vm_noise=np.full((8, 8), 1.0))
        seed_ctx.state.set("op_npz", str(decoy))
        seed_ctx.state.save()

        station, provider = self.hil_station_provider()
        summary = common.run_purpose("p08", purpose_module("p08").TITLE,
                                     purpose_module("p08").run, list(argv),
                                     station=station, provider=provider)
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(Path(summary["operating_point_cache"]["op_npz"]), published_path)
        self.assertEqual(summary["mean_v1_dn"], round(published_v1_mean, 4))
        self.assertNotEqual(summary["mean_v1_dn"], 2000.0, "不得使用顶层 state['op_npz'] 指针")
        self.assertEqual(summary["rfpn_tn"]["source_measurement_id"],
                         p07["cache"]["measurement_id"])
        self.assertEqual(published_path.read_bytes(), published_bytes)
        self.assertTrue(decoy.is_file(), "顶层诱饵不是来源，也不得被删除/改写")

    def test_p08_engineering_requires_a_published_p07_commit(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-no-p07.json"
        out = self.temp / "eng-no-p07-out"
        argv = self.hil_argv(out, state)
        seed_station, seed_provider = self.hil_station_provider()
        ctx = common.build_context(argv, station=seed_station, provider=seed_provider,
                                   log=lambda _message: None, purpose_id="p08")
        op_npz = self.temp / "eng-no-p07-complete.npz"
        self.seed_operating_point(
            op_npz, ctx, integration_us=1000, gpol_v=1.0,
            v1_mean=np.full((8, 8), 1000.0), v2_mean=np.full((8, 8), 1100.0),
            vm_mean=np.full((8, 8), 1050.0), vm_noise=np.full((8, 8), 10.0))
        ctx.state.update({"op_npz": str(op_npz), "Gpol0": 1.0, "Tint0": 1000})
        ctx.state.save()
        state_bytes = state.read_bytes()
        self.assertNotIn("p07", artifacts.read_state_commit(state)[0],
                         "fixture 必须没有 published.p07 提交")

        station, provider = self.hil_station_provider()
        with self.assertRaises(common.BlackbodyPreflightError):
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(station.init_calls, 0)
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_rejects_record_npz_measurement_mismatch(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-id-mismatch.json"
        out = self.temp / "eng-id-mismatch-out"
        argv, _p07, op_path = self.hil_p07_fixture(
            state=state, out=out,
            arrays={"v1_mean": np.full((8, 8), 1000.0),
                    "v2_mean": np.full((8, 8), 1100.0),
                    "vm_mean": np.full((8, 8), 1050.0),
                    "vm_noise": np.full((8, 8), 10.0)},
            measurement_id="a" * 32)
        with np.load(op_path) as data:
            payload = {key: np.array(data[key]) for key in data.files if key != "meta_json"}
            meta = json.loads(str(data["meta_json"].item()))
        meta["measurement_id"] = "b" * 32
        np.savez_compressed(op_path, **payload, meta_json=np.array(json.dumps(meta)))
        tampered_bytes = op_path.read_bytes()
        state_bytes = state.read_bytes()

        station, provider = self.hil_station_provider()
        with self.assertRaises(common.BlackbodyPreflightError):
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(op_path.read_bytes(), tampered_bytes)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_rejects_all_declared_measurement_id_conflicts(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-id-cache-conflict.json"
        out = self.temp / "eng-id-cache-conflict-out"
        argv, _p07, _op_path = self.hil_p07_fixture(
            state=state, out=out,
            arrays={"v1_mean": np.full((8, 8), 1000.0),
                    "v2_mean": np.full((8, 8), 1100.0),
                    "vm_mean": np.full((8, 8), 1050.0),
                    "vm_noise": np.full((8, 8), 10.0)},
            measurement_id="a" * 32)
        published = artifacts.read_state_commit(state)[0]["p07"]
        summary_path = Path(published["summary_json"])
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["cache"]["measurement_id"], "a" * 32)
        self.assertEqual(payload["cache"]["meta"]["measurement_id"], "a" * 32)
        payload["cache"]["meta"]["measurement_id"] = "b" * 32
        summary_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        summary_bytes = summary_path.read_bytes()
        state_bytes = state.read_bytes()

        station, provider = self.hil_station_provider()
        with self.assertRaises(common.BlackbodyPreflightError) as raised:
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertIn("测量身份不一致", str(raised.exception))
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(summary_path.read_bytes(), summary_bytes)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_rejects_npz_meta_condition_tamper(self):
        """The formal summary/cache.meta conditions are expected; the NPZ alone cannot win."""
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-npz-condition-tamper.json"
        out = self.temp / "eng-npz-condition-tamper-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        published = artifacts.read_state_commit(state)[0]["p07"]
        op_path = Path(published["op_npz"])
        with np.load(op_path) as data:
            payload = {key: np.array(data[key]) for key in data.files if key != "meta_json"}
            meta = json.loads(str(data["meta_json"].item()))
        meta["integration_us"] = 8765
        np.savez_compressed(op_path, **payload, meta_json=np.array(json.dumps(meta)))
        tampered_bytes = op_path.read_bytes()
        state_bytes = state.read_bytes()

        station, provider = self.hil_station_provider()
        with self.assertRaises(common.BlackbodyPreflightError) as raised:
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertIn("integration_us", str(raised.exception))
        self.assertEqual(state.read_bytes(), state_bytes, "拒绝不得改写已发布状态")
        self.assertEqual(op_path.read_bytes(), tampered_bytes, "拒绝不得改写输入证据")
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_rejects_summary_cache_condition_contradiction(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-summary-condition.json"
        out = self.temp / "eng-summary-condition-out"
        argv, _p07, _op_path = self.hil_p07_fixture(
            state=state, out=out,
            arrays={"v1_mean": np.full((8, 8), 1000.0),
                    "v2_mean": np.full((8, 8), 1100.0),
                    "vm_mean": np.full((8, 8), 1050.0),
                    "vm_noise": np.full((8, 8), 10.0)})
        published = artifacts.read_state_commit(state)[0]["p07"]
        summary_path = Path(published["summary_json"])
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["integration_us"], 1000)
        self.assertEqual(payload["cache"]["meta"]["integration_us"], 1000)
        payload["integration_us"] = 9000  # independent summary declaration now contradicts cache.meta
        summary_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        summary_bytes = summary_path.read_bytes()
        state_bytes = state.read_bytes()

        station, provider = self.hil_station_provider()
        with self.assertRaises(common.BlackbodyPreflightError) as raised:
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertIn("integration_us", str(raised.exception))
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(summary_path.read_bytes(), summary_bytes)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_rejects_record_summary_op_path_mismatch(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-op-path-mismatch.json"
        out = self.temp / "eng-op-path-mismatch-out"
        argv, _p07, _op_path = self.hil_p07_fixture(
            state=state, out=out,
            arrays={"v1_mean": np.full((8, 8), 1000.0),
                    "v2_mean": np.full((8, 8), 1100.0),
                    "vm_mean": np.full((8, 8), 1050.0),
                    "vm_noise": np.full((8, 8), 10.0)})
        published = artifacts.read_state_commit(state)[0]["p07"]
        summary_path = Path(published["summary_json"])
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        other = Path(published["attempt_dir"]) / "other_operating_point.npz"
        payload["cache"]["operating_point_npz"] = str(other)
        summary_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        summary_bytes = summary_path.read_bytes()
        state_bytes = state.read_bytes()

        station, provider = self.hil_station_provider()
        with self.assertRaises(common.BlackbodyPreflightError) as raised:
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertIn("op_npz", str(raised.exception))
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(summary_path.read_bytes(), summary_bytes)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.capture_calls, 0)

    def test_p08_engineering_same_context_reexecution_revalidates_and_keeps_old_evidence(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-same-ctx.json"
        out = self.temp / "eng-same-ctx-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        module = purpose_module("p08")
        station, provider = self.hil_station_provider()
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None, purpose_id="p08")
        real_preflight = common._analysis_preflight
        calls = []

        def counting_preflight(current_ctx, purpose_id):
            calls.append(purpose_id)
            return real_preflight(current_ctx, purpose_id)

        with patch.object(common, "_analysis_preflight", side_effect=counting_preflight):
            first = common.execute_purpose("p08", module.TITLE, module.run, ctx)
            self.assertEqual(first["status"], "ok", first)
            published = dict(artifacts.read_state_commit(state)[0]["p08"])
            state_bytes = state.read_bytes()
            kb_path = Path(published["kb_npz"])
            tn_path = Path(published["attempt_dir"]) / published["rfpn_tn_npz"]
            kb_bytes, tn_bytes = kb_path.read_bytes(), tn_path.read_bytes()

            op_path = Path(artifacts.read_state_commit(state)[0]["p07"]["op_npz"])
            with np.load(op_path) as data:
                payload = {key: np.array(data[key]) for key in data.files
                           if key != "meta_json"}
                meta = json.loads(str(data["meta_json"].item()))
            meta["integration_us"] = 8765
            np.savez_compressed(op_path, **payload, meta_json=np.array(json.dumps(meta)))
            tampered_bytes = op_path.read_bytes()

            with self.assertRaises(common.BlackbodyPreflightError):
                common.execute_purpose("p08", module.TITLE, module.run, ctx)
        self.assertEqual(calls, ["p08", "p08"],
                         "同一 ctx 第二次直接执行必须重新预检，不能吃旧快照")
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(artifacts.read_state_commit(state)[0]["p08"], published)
        self.assertEqual(kb_path.read_bytes(), kb_bytes)
        self.assertEqual(tn_path.read_bytes(), tn_bytes)
        self.assertEqual(op_path.read_bytes(), tampered_bytes)
        self.assertEqual(station.output_order, [])

    def test_p08_engineering_preflight_credential_is_invalidated_by_other_purposes(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-interleaved.json"
        out = self.temp / "eng-interleaved-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        module = purpose_module("p08")
        station, provider = self.hil_station_provider()
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None, purpose_id="p08")
        self.assertTrue(common.purpose_preflight(ctx, "p08")["ok"])
        self.assertTrue(ctx.offline_analysis)
        self.assertIsNone(common.purpose_preflight(ctx, "p13"),
                          "p13 maintenance preflight 仍应始终允许")
        self.assertFalse(ctx.offline_analysis)
        with patch.object(common, "sim_blackbody_device",
                          side_effect=AssertionError("交错预检后不得启动仿真黑体")):
            first = common.execute_purpose("p08", module.TITLE, module.run, ctx)
        self.assertEqual(first["status"], "ok", first)
        self.assertTrue(first["meta"]["offline_analysis"])
        self.assertEqual(station.output_order, [], "交错场景不得上下电")
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(station.capture_calls, 0)
        self.assertEqual(station.init_calls, 0)
        self.assertEqual(station.execution_tokens, [], "离线 P08 不得 reserve Station")
        self.assertEqual(station.teardown_tokens, [])
        self.assertEqual(station.stop_requests, 0)
        published = dict(artifacts.read_state_commit(state)[0]["p08"])
        published_dir = Path(published["attempt_dir"])
        state_bytes = state.read_bytes()
        p08_bytes = {path.name: path.read_bytes()
                     for path in published_dir.glob("*") if path.is_file()}

        # A second interleaving with invalidated evidence must refuse before any Station/power use.
        self.assertTrue(common.purpose_preflight(ctx, "p08")["ok"])
        self.assertIsNone(common.purpose_preflight(ctx, "p13"))
        op_path = Path(artifacts.read_state_commit(state)[0]["p07"]["op_npz"])
        with np.load(op_path) as data:
            payload = {key: np.array(data[key]) for key in data.files if key != "meta_json"}
            meta = json.loads(str(data["meta_json"].item()))
        meta["integration_us"] = 8765
        np.savez_compressed(op_path, **payload, meta_json=np.array(json.dumps(meta)))
        tampered_bytes = op_path.read_bytes()
        with patch.object(common, "sim_blackbody_device",
                          side_effect=AssertionError("无效预检后不得启动仿真黑体")):
            with self.assertRaises(common.BlackbodyPreflightError):
                common.execute_purpose("p08", module.TITLE, module.run, ctx)
        self.assertEqual(station.output_order, [])
        self.assertEqual(station.blackbody_calls, 0)
        self.assertEqual(station.capture_calls, 0)
        self.assertEqual(station.init_calls, 0)
        self.assertEqual(station.execution_tokens, [])
        self.assertEqual(station.teardown_tokens, [])
        self.assertEqual(station.stop_requests, 0)
        self.assertEqual(state.read_bytes(), state_bytes)
        self.assertEqual(artifacts.read_state_commit(state)[0]["p08"], published)
        self.assertEqual({path.name: path.read_bytes()
                          for path in published_dir.glob("*") if path.is_file()}, p08_bytes)
        self.assertEqual(op_path.read_bytes(), tampered_bytes)

    def test_p08_engineering_supports_relative_out_dir_and_state_file(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        relative = base.relative_to(Path.cwd())
        state = relative / "relative-state.json"
        out = relative / "relative-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        record = artifacts.read_state_commit(state)[0]["p07"]
        self.assertFalse(Path(record["op_npz"]).is_absolute(),
                         "relative --out-dir 的 record.op_npz 应保持写入方的相对约定")
        summary_payload = json.loads(Path(record["summary_json"])
                                     .read_text(encoding="utf-8"))
        cache_op = Path(summary_payload["cache"]["operating_point_npz"])
        self.assertFalse(cache_op.is_absolute())
        self.assertEqual(cache_op.name, Path(record["op_npz"]).name)

        station, provider = self.hil_station_provider()
        summary = common.run_purpose("p08", purpose_module("p08").TITLE,
                                     purpose_module("p08").run, list(argv),
                                     station=station, provider=provider)
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(Path(summary["operating_point_cache"]["op_npz"]).resolve(),
                         Path(record["op_npz"]).resolve())
        self.assertEqual(summary["source"], "state_npz")

    def test_p08_engineering_revalidates_each_execution_without_duplicate_npz_read(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-revalidate.json"
        out = self.temp / "eng-revalidate-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        published_path = Path(artifacts.read_state_commit(state)[0]["p07"]["op_npz"])
        real_load = np.load
        for execution in (1, 2):
            opened = []

            def counting_load(file, *args, **kwargs):
                try:
                    path = Path(file).resolve()
                except TypeError:
                    path = None
                opened.append(path)
                return real_load(file, *args, **kwargs)

            station, provider = self.hil_station_provider()
            with patch.object(np, "load", side_effect=counting_load):
                summary = common.run_purpose("p08", purpose_module("p08").TITLE,
                                             purpose_module("p08").run, list(argv),
                                             station=station, provider=provider)
            self.assertEqual(summary["status"], "ok", summary)
            self.assertEqual(sum(1 for path in opened if path == published_path), 1,
                             f"第 {execution} 次执行应只读取一次 P07 NPZ")

    def test_p08_engineering_native_failures_and_cancel_keep_published_evidence(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-fail.json"
        out = self.temp / "eng-fail-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        station, provider = self.hil_station_provider()
        good = common.run_purpose("p08", purpose_module("p08").TITLE,
                                  purpose_module("p08").run, list(argv),
                                  station=station, provider=provider)
        self.assertEqual(good["status"], "ok", good)
        published = dict(artifacts.read_state_commit(state)[0]["p08"])
        kb_path = Path(published["kb_npz"])
        kb_bytes = kb_path.read_bytes()
        tn_path = Path(published["attempt_dir"]) / published["rfpn_tn_npz"]
        tn_bytes = tn_path.read_bytes()
        state_bytes = state.read_bytes()

        # (a) real native failure: opt-in enabled but the plugin file is absent.  The path
        # deliberately contains a cancellation-looking substring: only a real SdkCallError with
        # status IR_CANCELLED may ever be translated.
        missing = self.temp / "missing (8) [IR_CANCELLED].dll"
        with patch.dict(os.environ, {"IR_APP_RFPN_TN_PLUGIN": str(missing)}):
            failing_station, failing_provider = self.hil_station_provider()
            with self.assertRaises(FileNotFoundError) as raised:
                common.run_purpose("p08", purpose_module("p08").TITLE,
                                   purpose_module("p08").run, list(argv),
                                   station=failing_station, provider=failing_provider)
            self.assertNotIsInstance(raised.exception, common.PurposeCancelledError)
            self.assertEqual(failing_station.output_order, [])
        self.assertEqual(state.read_bytes(), state_bytes, "原生失败不得推进发布状态")
        self.assertEqual(artifacts.read_state_commit(state)[0]["p08"], published)
        self.assertEqual(kb_path.read_bytes(), kb_bytes)
        self.assertEqual(tn_path.read_bytes(), tn_bytes)
        attempts = sorted((Path(out) / "p08" / "attempts").glob("attempt_*"))
        failed = json.loads((attempts[-1] / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["status"], "error")
        self.assertIn("rfpn_tn 插件文件不存在", failed.get("error", ""))

    def test_p08_engineering_cancel_during_publication_keeps_previous_evidence(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-late-cancel.json"
        out = self.temp / "eng-late-cancel-out"
        argv, _p07 = self.hil_p07_evidence(state=state, out=out)
        station, provider = self.hil_station_provider()
        good = common.run_purpose("p08", purpose_module("p08").TITLE,
                                  purpose_module("p08").run, list(argv),
                                  station=station, provider=provider)
        self.assertEqual(good["status"], "ok", good)
        published = dict(artifacts.read_state_commit(state)[0]["p08"])
        kb_path = Path(published["kb_npz"])
        tn_path = Path(published["attempt_dir"]) / published["rfpn_tn_npz"]
        kb_bytes, tn_bytes = kb_path.read_bytes(), tn_path.read_bytes()
        state_bytes = state.read_bytes()

        import threading
        cancel_event = threading.Event()
        real_build = common.build_context
        captured = {}

        def build_then_arm_write(*args, **kwargs):
            ctx = real_build(*args, **kwargs)
            original_write = ctx.write
            armed = {"done": False}

            def write_then_cancel(*write_args, **write_kwargs):
                written = original_write(*write_args, **write_kwargs)
                if not armed["done"]:
                    armed["done"] = True
                    candidate = Path(written["attempt_dir"])
                    captured["ctx"] = ctx
                    captured["candidate_dir"] = candidate
                    captured["summary_bytes"] = (candidate / "summary.json").read_bytes()
                    captured["npz_bytes"] = {path.name: path.read_bytes()
                                             for path in candidate.glob("*.npz")}
                    cancel_event.set()  # cancel after the successful candidate is fully archived
                return written

            ctx.write = write_then_cancel
            return ctx

        station2, provider2 = self.hil_station_provider()
        with patch.object(common, "build_context", side_effect=build_then_arm_write):
            with self.assertRaises(common.PurposeCancelledError) as raised:
                common.run_purpose("p08", purpose_module("p08").TITLE,
                                   purpose_module("p08").run, list(argv),
                                   station=station2, provider=provider2,
                                   cancel_event=cancel_event)
        self.assertEqual(state.read_bytes(), state_bytes, "发布前取消不得推进状态")
        published_now = dict(artifacts.read_state_commit(state)[0]["p08"])
        self.assertEqual(published_now, published)
        resolved_dir, _summary_path, _record, source = artifacts.resolve_committed(
            state, "p08", purpose_dir=Path(out) / "p08")
        self.assertEqual(source, "state_commit")
        self.assertEqual(Path(resolved_dir), Path(published["attempt_dir"]))
        self.assertEqual(kb_path.read_bytes(), kb_bytes, "旧 NUC 证据必须字节不变")
        self.assertEqual(tn_path.read_bytes(), tn_bytes, "旧工程 NPZ 必须字节不变")

        attempts = sorted((Path(out) / "p08" / "attempts").glob("attempt_*"))
        candidate = Path(captured["candidate_dir"])
        diagnostic_dir = attempts[-1]
        self.assertNotEqual(diagnostic_dir, candidate)
        self.assertFalse(list(Path(out).rglob("cancelled.json")), "不得引入旁车协议")
        # The first candidate stays byte-identical and unpublished.
        self.assertEqual((candidate / "summary.json").read_bytes(), captured["summary_bytes"])
        for name, data in captured["npz_bytes"].items():
            self.assertEqual((candidate / name).read_bytes(), data)
        candidate_summary = json.loads(captured["summary_bytes"].decode("utf-8"))
        self.assertEqual(candidate_summary["status"], "ok")
        self.assertTrue(candidate_summary["publication_eligible"])
        self.assertFalse(candidate_summary.get("published", False))
        self.assertNotEqual(str(candidate), published["attempt_dir"])

        # A real diagnostic attempt with a standard summary.json (no NPZ, no sidecar).
        self.assertEqual({path.name for path in diagnostic_dir.iterdir()},
                         {"summary.json", "report.md"})
        diagnostic = json.loads((diagnostic_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(diagnostic["status"], "cancelled")
        self.assertFalse(diagnostic["publication_eligible"])
        self.assertEqual(diagnostic["candidate_attempt_id"], candidate.name)
        self.assertEqual(raised.exception.summary, diagnostic)
        self.assertEqual(captured["ctx"].last_summary, diagnostic)

    def test_p08_engineering_zero_tn_and_cancel_archive_diagnostics_without_publishing(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())

        def seeded_case(name, *, noise_value):
            state = self.temp / f"eng-{name}.json"
            out = self.temp / f"eng-{name}-out"
            v1 = np.full((8, 8), 1000.0)
            v2 = np.full((8, 8), 1100.0)
            vm = np.full((8, 8), 1050.0)
            noise = np.full((8, 8), float(noise_value))
            argv, _p07, _op_path = self.hil_p07_fixture(
                state=state, out=out,
                arrays={"v1_mean": v1, "v2_mean": v2, "vm_mean": vm, "vm_noise": noise})
            return state, out, argv, state.read_bytes()

        # (b) real native failure: a zero temporal RMS is rejected by the plugin itself.
        state, out, argv, state_bytes = seeded_case("zero-tn", noise_value=0.0)
        station, provider = self.hil_station_provider()
        with self.assertRaises(RuntimeError) as raised:
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider)
        self.assertNotIsInstance(raised.exception, common.PurposeCancelledError)
        self.assertEqual(station.output_order, [])
        self.assertEqual(state.read_bytes(), state_bytes, "零 TN 失败不得发布状态")
        attempts = sorted((Path(out) / "p08" / "attempts").glob("attempt_*"))
        failed = json.loads((attempts[-1] / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["status"], "error")
        self.assertIn("temporal-noise RMS is zero", failed.get("error", ""))

        # (c) a real IR_CANCELLED is translated to PurposeCancelledError and archived.
        import threading
        state, out, argv, state_bytes = seeded_case("cancel", noise_value=10.0)
        cancel_event = threading.Event()
        cancel_event.set()
        station, provider = self.hil_station_provider()
        with self.assertRaises(common.PurposeCancelledError):
            common.run_purpose("p08", purpose_module("p08").TITLE,
                               purpose_module("p08").run, list(argv),
                               station=station, provider=provider,
                               cancel_event=cancel_event)
        self.assertEqual(station.output_order, [])
        self.assertEqual(state.read_bytes(), state_bytes, "取消不得发布状态")
        attempts = sorted((Path(out) / "p08" / "attempts").glob("attempt_*"))
        cancelled = json.loads((attempts[-1] / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled.get("cancelled"))

    def test_p08_engineering_negative_noise_pixels_are_masked(self):
        self.enable_rfpn_plugin(self.rfpn_plugin_snapshot())
        state = self.temp / "eng-negative-noise.json"
        out = self.temp / "eng-negative-noise-out"
        noise = np.full((8, 8), 10.0)
        noise[:4] = -1.0
        argv, _p07, _op_path = self.hil_p07_fixture(
            state=state, out=out,
            arrays={"v1_mean": np.full((8, 8), 1000.0),
                    "v2_mean": np.full((8, 8), 1100.0),
                    "vm_mean": np.full((8, 8), 1050.0),
                    "vm_noise": noise})
        station, provider = self.hil_station_provider()
        summary = common.run_purpose("p08", purpose_module("p08").TITLE,
                                     purpose_module("p08").run, list(argv),
                                     station=station, provider=provider)
        self.assertEqual(summary["status"], "ok", summary)
        published = artifacts.read_state_commit(state)[0]["p08"]
        tn_path = Path(published["attempt_dir"]) / published["rfpn_tn_npz"]
        with np.load(tn_path) as data:
            mask = np.array(data["valid_mask"])
        self.assertEqual(int(mask[:4].sum()), 0, "负噪声像元必须被最终 mask 排除")
        self.assertEqual(int(mask[4:].sum()), 32)
        self.assertEqual(summary["rfpn_tn"]["metrics"]["valid_count"], 32)

    def test_p08_without_engineering_opt_in_keeps_the_original_two_map_path(self):
        with patch.dict(os.environ, {"IR_APP_RFPN_TN_PLUGIN": ""}):
            op_npz = self.temp / "legacy-op.npz"
            ctx, _station, _out, _state = self.make_ctx(
                seed_state={"op_npz": str(op_npz), "Gpol0": 1.0, "Tint0": 1000})
            self.seed_operating_point(op_npz, ctx, integration_us=1000, gpol_v=1.0,
                                      v1_mean=np.full((4, 4), 1000.0),
                                      v2_mean=np.full((4, 4), 1100.0))
            summary = common.execute_purpose("p08", purpose_module("p08").TITLE,
                                             purpose_module("p08").run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["source"], "state_npz")
        self.assertNotIn("rfpn_tn", summary)
        self.assertNotIn("rfpn_tn_npz", summary.get("cache", {}))
        self.assertTrue(Path(summary["cache"]["kb_npz"]).is_file())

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
        written = json.loads(common.latest_summary_path(Path(out) / "p12", state_path=_state_of(ctx)).read_text(encoding="utf-8"))
        self.assert_traceability_meta(written["meta"])

    def assert_traceability_meta(self, meta):
        libraries = load_sdk_libraries(SDK_BIN_DIR)
        self.assertTrue(meta["sdk_station_version"])
        self.assertTrue(meta["sdk_analysis_version"])
        self.assertEqual(meta["sdk_abi_version"], libraries.abi_version)
        self.assertEqual(meta["sdk_build_id"], libraries.build_id)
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
        station.ownership = {"detector_power": SimpleNamespace(ownership_epoch=4)}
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
        self.assertEqual(meta["ownership_epoch"], {"detector_power": 4})
        self.assertNotIn("power_epoch", meta)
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

        legacy = run_case("legacy-epoch", meta_overrides={"power_epoch": {"detector_power": 91}})
        self.assertEqual(legacy["source"], "state_npz")
        legacy_cache = legacy["operating_point_cache"]
        self.assertTrue(legacy_cache["accepted"])
        self.assertEqual(legacy_cache["meta"]["power_epoch"], {"detector_power": 91})
        self.assertNotIn("ownership_epoch", legacy_cache["meta"])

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
        latest = json.loads(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)).read_text(encoding="utf-8"))
        self.assertEqual(latest["attempt_id"], "attempt_001")
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(Path(manifest["attempt_dir"]).name, "attempt_001")
        for name in ("curves.csv", "attempt_probe.npz", "report.md"):
            self.assertFalse((purpose_dir / name).exists(), f"不得生成根目录镜像 {name}")

        second = common.execute_purpose("attempt_probe", "尝试归档", body, ctx)
        attempt_2 = Path(second["attempt_dir"])
        self.assertEqual(attempt_2.name, "attempt_002")
        self.assertNotEqual(attempt_1, attempt_2)
        # Prior attempt artifacts stay byte-identical: re-runs never destroy evidence.
        self.assertEqual((attempt_1 / "summary.json").read_bytes(), attempt_1_summary)
        self.assertEqual((attempt_1 / "report.md").read_bytes(), attempt_1_report)
        for name in ("summary.json", "report.md", "curves.csv", "attempt_probe.npz"):
            self.assertTrue((attempt_2 / name).is_file(), name)
        latest = json.loads(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)).read_text(encoding="utf-8"))
        self.assertEqual(latest["attempt_id"], "attempt_002")
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(manifest["attempt_id"], "attempt_002")
        self.assertEqual(Path(manifest["attempt_dir"]).name, "attempt_002")
        self.assertTrue(manifest["attempt_dir"])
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
            meta = common.build_operating_point_meta(
                ctx, integration_us=1000, frame_hz=25, gpol_v=1.0, geometry=[4, 4])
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

    def test_latest_manifest_is_an_atomic_relative_pointer_to_one_attempt(self):
        ctx, _station, out, _state = self.make_ctx()
        purpose_dir = Path(out) / "latest_probe"

        def with_payload(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 1.5}],
                    "npz_payload": {"probe": np.arange(2)}}

        first = common.execute_purpose("latest_probe", "最新视图", with_payload, ctx)
        attempt_1 = Path(first["attempt_dir"])
        for name in ("curves.csv", "latest_probe.npz", "summary.json", "report.md"):
            self.assertTrue((attempt_1 / name).is_file(), name)
        # No root mirror copies: the attempt dir is the single measurement record.
        for name in ("curves.csv", "latest_probe.npz", "summary.json", "report.md"):
            self.assertFalse((purpose_dir / name).exists(), f"不得生成根目录镜像 {name}")
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(manifest["attempt_id"], "attempt_001")
        self.assertEqual(Path(manifest["attempt_dir"]).name, "attempt_001")
        self.assertTrue(manifest["summary_json"] or manifest["attempt_dir"])
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         attempt_1 / "summary.json")

        def bare(_ctx):
            return {"status": "ok"}

        second = common.execute_purpose("latest_probe", "最新视图", bare, ctx)
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(manifest["attempt_id"], "attempt_002")
        self.assertNotIn("curves_csv", manifest)
        self.assertNotIn("npz", manifest)
        self.assertFalse(list(purpose_dir.rglob("*.tmp")), "原子写入不得留下 .tmp 残留")
        # The previous attempt keeps its own payload untouched.
        self.assertTrue((attempt_1 / "curves.csv").is_file())
        self.assertTrue((attempt_1 / "latest_probe.npz").is_file())

    def test_failed_atomic_writes_leave_no_tmp_files(self):
        text_target = self.temp / "atomic" / "summary.json"
        with patch("purposes.artifacts.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                common._atomic_write_text(text_target, "{}")
        self.assertFalse(text_target.exists())
        self.assertFalse(list(text_target.parent.glob("*.tmp")))

        npz_target = self.temp / "atomic" / "cache.npz"
        with patch("purposes.artifacts.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                common.save_npz_atomic(npz_target, {"a": np.arange(2)})
        self.assertFalse(npz_target.exists())
        self.assertFalse(list(npz_target.parent.glob("*.tmp")))

    def test_manual_review_writes_an_attempt_sidecar_without_touching_evidence(self):
        """APP-D2: a review is an additive sidecar; measurement bytes and latest never move."""
        import hashlib

        ctx, _station, out, _state = self.make_ctx()

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 2.0}],
                    "npz_payload": {"probe": np.arange(3)}}

        first = common.execute_purpose("review_probe", "人工复核", body, ctx)
        purpose_dir = Path(out) / "review_probe"
        attempt_1 = Path(first["attempt_dir"])
        attempt_summary = attempt_1 / "summary.json"
        attempt_report = attempt_1 / "report.md"
        payload = attempt_1 / "review_probe.npz"
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)
        digests = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in (attempt_summary, attempt_report, payload)}

        result = common.record_manual_review(attempt_summary, decision="pass",
                                            operator="操作员 A", note="目视无异常")
        self.assertEqual(result["manual_review"]["decision"], "pass")
        self.assertFalse(result["latest_synced"], "复核不得移动 latest 指针")
        sidecar_path = attempt_1 / "manual_review.json"
        self.assertEqual(result["manual_review_json"], str(sidecar_path))
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(sidecar["attempt_id"], "attempt_001")
        self.assertEqual(sidecar["manual_review"]["operator"], "操作员 A")
        self.assertEqual([item["decision"] for item in sidecar["manual_review_history"]], ["pass"])

        # Measurement evidence is byte-identical and the latest pointer did not move.
        for path, digest in digests.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest,
                             f"复核不得改写测量证据 {path.name}")
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before)

        # Reader-side composition: measurement summary + sidecar verdict.
        view = common.load_manual_review(attempt_summary)
        self.assertEqual(view["source"], "sidecar")
        self.assertEqual(view["manual_review"]["operator"], "操作员 A")

        second = common.execute_purpose("review_probe", "人工复核", body, ctx)
        attempt_2 = Path(second["attempt_dir"])
        common.record_manual_review(attempt_2 / "summary.json", decision="fail",
                                    operator="操作员 B")
        # Each attempt owns its history; reviewing the older attempt never edits the newer one.
        common.record_manual_review(attempt_1 / "summary.json", decision="inconclusive",
                                    operator="操作员 C")
        history_1 = json.loads((attempt_1 / "manual_review.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in history_1["manual_review_history"]],
                         ["pass", "inconclusive"])
        history_2 = json.loads((attempt_2 / "manual_review.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in history_2["manual_review_history"]], ["fail"])
        latest_view = json.loads(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)).read_text(encoding="utf-8"))
        self.assertEqual(latest_view["attempt_id"], "attempt_002")
        self.assertNotIn("manual_review", latest_view, "复核不得回写进测量 summary")
        self.assertFalse(list(purpose_dir.rglob("*.tmp")))

    def test_review_history_accumulates_through_the_latest_pointer_and_the_attempt(self):
        """Codex scenario: reviewing via the latest pointer and the attempt path share one history."""
        ctx, _station, out, _state = self.make_ctx()

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 3.0}]}

        summary = common.execute_purpose("shared_review", "共享复核", body, ctx)
        purpose_dir = Path(out) / "shared_review"
        attempt_dir = Path(summary["attempt_dir"])
        attempt_summary = attempt_dir / "summary.json"
        latest_pointer = common.latest_summary_path(purpose_dir, state_path=_state_of(ctx))
        self.assertEqual(latest_pointer, attempt_summary)

        first = common.record_manual_review(latest_pointer, decision="pass", operator="操作员 A")
        self.assertFalse(first["latest_synced"])
        second = common.record_manual_review(attempt_summary, decision="fail", operator="操作员 B")
        self.assertEqual([item["decision"] for item in second["manual_review_history"]],
                         ["pass", "fail"])
        sidecar = json.loads((attempt_dir / "manual_review.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in sidecar["manual_review_history"]],
                         ["pass", "fail"])
        # A third verdict via the pointer keeps appending.
        third = common.record_manual_review(latest_pointer, decision="inconclusive",
                                           operator="操作员 C")
        self.assertEqual([item["decision"] for item in third["manual_review_history"]],
                         ["pass", "fail", "inconclusive"])
        # The measurement summary itself is never modified by reviews.
        self.assertNotIn("manual_review", json.loads(attempt_summary.read_text(encoding="utf-8")))

    def test_review_history_never_leaks_between_attempts(self):
        """Reviewing attempt_002 first must not seed attempt_001's history with attempt_002's pass."""
        ctx, _station, out, _state = self.make_ctx()

        def body(_ctx):
            return {"status": "ok", "curves_data": [{"index": 0, "value": 4.0}]}

        first = common.execute_purpose("cross_review", "跨尝试复核", body, ctx)
        second = common.execute_purpose("cross_review", "跨尝试复核", body, ctx)
        purpose_dir = Path(out) / "cross_review"
        attempt_1 = Path(first["attempt_dir"])
        attempt_2 = Path(second["attempt_dir"])
        self.assertEqual(attempt_1.name, "attempt_001")
        self.assertEqual(attempt_2.name, "attempt_002")
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)), attempt_2 / "summary.json")

        common.record_manual_review(attempt_2 / "summary.json", decision="pass", operator="操作员 B")
        common.record_manual_review(attempt_1 / "summary.json", decision="fail", operator="操作员 A")
        history_1 = json.loads((attempt_1 / "manual_review.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in history_1["manual_review_history"]], ["fail"],
                         "attempt_001 的历史不得被 attempt_002 的判定污染")
        history_2 = json.loads((attempt_2 / "manual_review.json").read_text(encoding="utf-8"))
        self.assertEqual([item["decision"] for item in history_2["manual_review_history"]], ["pass"])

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
        strict_state = common.StateFile(
            self.temp / "strict_state.json",
            initial={"op_npz": str(op_npz), "Tint0": 5000, "dut_id": "DUT-STRICT"})
        strict_ctx = common.PurposeContext(
            common.PurposeOptions(target="live", fast=False, analysis_config=common.DEFAULT_ANALYSIS,
                                  sdk_dir=SDK_BIN_DIR, dut_id="DUT-STRICT"),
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


class MetricHostPurposeAcceptance(unittest.TestCase):
    """Opt-in acceptance: a real v2 metric plugin consumed by a real purpose run.

    Opt in with ``IR_APP_PLUGIN_HOST=1``.  When enabled, a missing plugin file, a missing official
    ``IR_MetricHost*`` export, or a missing synthetic RAW fixture is a **failure**, never a skip:
    this proves the SDK standalone host can be consumed from the App, so a silent green would be a
    false claim.

    Scope: only the standalone host is exercised (no Recipe, no production CLI switch, no
    publication hook).  Frames and stamps come from a real synthetic RAW16 replay through
    ``Bench.capture``; the scalar travels through the normal ``execute_purpose`` body result into
    the existing attempt/summary archive and the existing ``published.<purpose>`` index.
    """

    METHOD = "plugin:example.mean_dn"
    SCALAR_KEY = ".mean_dn"

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.temp / "profile.jsonc"
        self.profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        self.replay = self._write_replay()

    # ------------------------------------------------------------------ fixtures
    def _write_replay(self):
        """Two RAW16 4x4 frames with a known mean (100 DN) plus their metadata rows."""
        replay = self.temp / "replay"
        replay.mkdir()
        frames = np.full((2, 4, 4), 100, dtype="<u2")
        frames.tofile(replay / "frames.raw")
        header = ("frame_index,width,height,stride_bytes,pixel_format,bit_depth,endianness,"
                  "sequence,timestamp_ns,time_origin,lost_frames")
        rows = [header,
                "0,4,4,8,RAW16_LE,16,little,1,20000000,1,0",
                "1,4,4,8,RAW16_LE,16,little,2,40000000,1,0"]
        (replay / "frames.csv").write_text(chr(10).join(rows) + chr(10), encoding="utf-8")
        return replay

    def _require_opt_in(self):
        if os.environ.get("IR_APP_PLUGIN_HOST") != "1":
            self.skipTest("opt-in: 设置 IR_APP_PLUGIN_HOST=1 启用 SDK 插件宿主验收")

    def _plugin_path(self):
        explicit = os.environ.get("IRSDK_PLUGIN_PATH")
        if explicit:
            path = Path(explicit)
            self.assertTrue(path.is_file(), f"IRSDK_PLUGIN_PATH 不存在: {path}")
            return path
        candidates = [SDK_BIN_DIR / "plugins" / name
                      for name in ("ir_test_plugin_mean_dn.dll", "example_mean_dn.dll",
                                   "ir_test_plugin_mean_dn.so", "example_mean_dn.so")]
        for path in candidates:
            if path.is_file():
                return path
        self.fail(f"启用后必须存在 v2 夹具插件（examined: {[str(c) for c in candidates]}）；"
                  "不接受 skip 或无插件冒充通过")

    def _libs(self):
        import irsdk

        try:
            libs = irsdk.load_sdk(str(SDK_BIN_DIR))
        except ImportError as error:
            self.fail(f"无法加载独立 metric host 所需的 SDK：{error}")
        missing = [name for name in ("IR_MetricHostOpen", "IR_MetricHostClose", "IR_MetricHostRun")
                   if not hasattr(libs.station, name)]
        if missing:
            self.fail(f"当前 IR_station 未导出 {missing}（SDK 独立宿主构建未就绪）；"
                      "启用后不得以 skip 掩盖")
        return irsdk, libs

    def _open_host(self, irsdk, libs, plugin_path):
        import ctypes as c

        options = irsdk.IRMetricHostOptions()
        options.struct_size = c.sizeof(irsdk.IRMetricHostOptions)
        options.plugin_utf8_path = str(plugin_path).encode("utf-8")
        host = c.c_void_p()
        # call_sdk owns the err buffer and raises SdkCallError on failure.
        irsdk.call_sdk(libs.station, "IR_MetricHostOpen", c.byref(options), c.byref(host))
        self.assertTrue(host.value, "IR_MetricHostOpen 必须返回句柄")
        self.addCleanup(libs.station.IR_MetricHostClose, host)  # void export
        return host

    def _capture_frames_and_stamps(self):
        """Real synthetic RAW16 replay through the production capture path."""
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.replay),
                       "camera": "FX3"})
        self.addCleanup(bench.close)
        pixels, stamps, summary, _mono = bench.capture(2, 0)
        self.assertEqual(int(summary[0]), 100.0, "合成 RAW 的两帧均值应为 100 DN")
        self.assertEqual(len(stamps), 2)
        return np.ascontiguousarray(pixels, dtype=np.uint16), stamps

    def _run_mean_dn(self, irsdk, libs, host, frames, stamps, *, geometry=None,
                     include_slot=True, cancelled=False, unit=b"DN"):
        """One host run; returns ``(status_or_None, scalar, result, error)`` without hand err I/O."""
        import ctypes as c

        frame_count, height, width = frames.shape
        view = irsdk.IRSlotView()
        view.slot_kind = irsdk.IR_PLUGIN_SLOT_BATCH
        view.array = irsdk.array_view(frames.ctypes.data, irsdk.IR_TYPE_U16, width, height,
                                      frames=frame_count, byte_size=frames.nbytes)
        view.valid_bits = 16
        view.stamps = c.cast(stamps, c.POINTER(irsdk.IRFrameStamp))

        item = irsdk.IRMetricHostInput()
        item.struct_size = c.sizeof(irsdk.IRMetricHostInput)
        item.io_key = b"frames"
        item.view = view
        item.stamp_capacity = frame_count
        inputs = (irsdk.IRMetricHostInput * 1)(item) if include_slot else None

        scalar = irsdk.IRMetricHostScalar()
        scalar.io_key = self.SCALAR_KEY.encode("utf-8")
        scalar.unit = unit
        scalars = (irsdk.IRMetricHostScalar * 1)(scalar)

        def probe(_ctx):
            return 1 if cancelled else 0

        probe_cb = irsdk.IRMetricHostCancel(probe)
        run = irsdk.IRMetricHostRunOptions()
        run.struct_size = c.sizeof(irsdk.IRMetricHostRunOptions)
        run.method_name = self.METHOD.encode("utf-8")
        run.params_json = None
        geo = geometry or (width, height, 16)
        run.geometry.width = geo[0]
        run.geometry.height = geo[1]
        run.geometry.valid_bits = geo[2]
        run.inputs = inputs
        run.input_count = 1 if include_slot else 0
        run.scalars = scalars
        run.scalar_capacity = 1
        run.max_bytes = 0
        run.is_cancelled = probe_cb
        run.cancel_ctx = None

        result = irsdk.IRMetricHostRunResult()
        result.struct_size = c.sizeof(irsdk.IRMetricHostRunResult)
        try:
            irsdk.call_sdk(libs.station, "IR_MetricHostRun", host, c.byref(run),
                           c.byref(result))
        except irsdk.SdkCallError as error:
            return error.status, scalars[0].value, result, str(error)
        return None, scalars[0].value, result, ""

    def _ctx(self):
        out = self.temp / "out"
        state = self.temp / "state.json"
        argv = ["--target", "sim-fpa", "--power-wait-s", "0", "--out-dir", str(out),
                "--state-file", str(state), "--sdk-dir", str(SDK_BIN_DIR),
                "--frames", "2", "--discard", "0"]
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.replay),
                       "camera": "FX3"})
        station = FakeStation(make_config(self.temp, self.profile), bench)
        provider = common.SimProvider(SDK_BIN_DIR)
        ctx = common.build_context(argv, station=station, provider=provider,
                                   log=lambda _message: None)
        self.addCleanup(ctx.station.close)
        self.addCleanup(provider.close)
        return ctx, out, state

    # ------------------------------------------------------------------ tests
    def test_example_mean_dn_scalar_flows_through_the_purpose_archive(self):
        self._require_opt_in()
        irsdk, libs = self._libs()
        host = self._open_host(irsdk, libs, self._plugin_path())
        frames, stamps = self._capture_frames_and_stamps()

        status, value, result, text = self._run_mean_dn(irsdk, libs, host, frames, stamps)
        self.assertIsNone(status, text)
        self.assertEqual(result.scalars_written, 1)
        self.assertAlmostEqual(value, 100.0, places=9)

        # Real rejection, not a fabricated one: same batch, mismatched geometry.
        bad_status, bad_value, bad_result, bad_text = self._run_mean_dn(
            irsdk, libs, host, frames, stamps, geometry=(frames.shape[2] + 1,
                                                         frames.shape[1], 16))
        self.assertEqual(bad_status, irsdk.IR_BAD_ARGUMENT, bad_text)
        self.assertEqual(bad_result.scalars_written, 0)
        self.assertEqual(bad_value, 0.0)

        # Missing required input slot is also a native rejection.
        slot_status, _slot_value, slot_result, slot_text = self._run_mean_dn(
            irsdk, libs, host, frames, stamps, include_slot=False)
        self.assertEqual(slot_status, irsdk.IR_BAD_ARGUMENT, slot_text)
        self.assertEqual(slot_result.scalars_written, 0)

        # Deterministic synchronous cancellation (host polls the probe on the calling thread).
        cancel_status, cancel_value, cancel_result, cancel_text = self._run_mean_dn(
            irsdk, libs, host, frames, stamps, cancelled=True)
        self.assertEqual(cancel_status, irsdk.IR_CANCELLED, cancel_text)
        self.assertEqual(cancel_result.scalars_written, 0)
        self.assertEqual(cancel_value, 0.0)

        ctx, out, state = self._ctx()

        def body(_ctx):
            status, scalar, _result, text = self._run_mean_dn(irsdk, libs, host, frames, stamps)
            if status is not None:
                raise RuntimeError(f"metric host failed: {status} {text}")
            return {"status": "ok", "mean_dn_dn": scalar,
                    "external_metrics": {"key": self.METHOD, "unit": "DN", "value": scalar}}

        summary = common.execute_purpose("p11", "plugin host acceptance", body, ctx)
        attempt = Path(summary["attempt_dir"])
        published = artifacts.read_state_commit(state)[0]
        self.assertIn("p11", published)
        archive_path = attempt / "summary.json"
        archive_bytes = archive_path.read_bytes()
        archived = json.loads(archive_bytes)
        self.assertEqual(archived["mean_dn_dn"], 100.0)
        self.assertEqual(archived["external_metrics"]["unit"], "DN")
        resolved_dir, resolved_summary, _record, source = artifacts.resolve_committed(
            state, "p11", purpose_dir=out / "p11")
        self.assertEqual(Path(resolved_dir), attempt)
        self.assertEqual(Path(resolved_summary), archive_path)
        self.assertEqual(source, "state_commit")
        version_after_success = published["p11"]
        state_bytes = state.read_bytes()

        def failing_body(_ctx):
            status, _value, _result, text = self._run_mean_dn(
                irsdk, libs, host, frames, stamps,
                geometry=(frames.shape[2] + 1, frames.shape[1], 16))
            self.assertEqual(status, irsdk.IR_BAD_ARGUMENT, text)
            raise RuntimeError(f"IR_BAD_ARGUMENT ({status}): {text}")

        with self.assertRaises(RuntimeError):
            common.execute_purpose("p11", "plugin host failure", failing_body, ctx)
        failure_state = artifacts.read_state_commit(state)[0]
        self.assertEqual(failure_state["p11"], version_after_success, "失败不得推进发布索引")
        self.assertEqual(state.read_bytes(), state_bytes, "失败不得改写共享状态")
        failed_attempts = sorted((out / "p11" / "attempts").glob("attempt_*"))
        latest_failed = json.loads((failed_attempts[-1] / "summary.json")
                                   .read_text(encoding="utf-8"))
        self.assertEqual(latest_failed["status"], "error", "失败 attempt 必须留下诊断")
        self.assertEqual(archive_path.read_bytes(), archive_bytes, "失败不得改写旧证据")

        def cancelled_body(_ctx):
            status, _value, _result, text = self._run_mean_dn(
                irsdk, libs, host, frames, stamps, cancelled=True)
            self.assertEqual(status, irsdk.IR_CANCELLED, text)
            raise common.PurposeCancelledError(f"IR_CANCELLED ({status}): {text}")

        with self.assertRaises(common.PurposeCancelledError):
            common.execute_purpose("p11", "plugin host cancel", cancelled_body, ctx)
        cancel_state = artifacts.read_state_commit(state)[0]
        self.assertEqual(cancel_state["p11"], version_after_success, "取消不得推进发布索引")
        self.assertEqual(state.read_bytes(), state_bytes, "取消不得改写共享状态")
        cancel_attempts = sorted((out / "p11" / "attempts").glob("attempt_*"))
        latest_cancel = json.loads((cancel_attempts[-1] / "summary.json")
                                   .read_text(encoding="utf-8"))
        self.assertEqual(latest_cancel["status"], "cancelled", "取消 attempt 必须留下诊断")
        self.assertEqual(archive_path.read_bytes(), archive_bytes, "取消不得改写旧证据")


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


def _commit_record(state_path, purpose_id):
    """Published index record for one purpose (F04 single commit fact)."""
    return artifacts.read_state_commit(state_path)[0].get(str(purpose_id), {})


def _commit_summary(state_path, purpose_dir):
    attempt_dir, summary_path, _record, _source = artifacts.resolve_committed(
        state_path, Path(purpose_dir).name, purpose_dir=Path(purpose_dir))
    return attempt_dir, summary_path


def _state_of(ctx):
    return getattr(ctx.state, "path", None)


class ArchiveContract(unittest.TestCase):
    """APP-D2: attempts are the only evidence; latest.json is an atomic relative pointer."""

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.temp / "profile.jsonc"
        self.profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")

    def _ctx(self, name="archive_probe"):
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(self.temp / "replay"),
                       "camera": "FX3"})
        station = FakeStation(make_config(self.temp, self.profile), bench)
        self.addCleanup(station.close)
        ctx = common.build_context(
            ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
             "--out-dir", str(self.temp / f"out-{name}"),
             "--sdk-dir", str(SDK_BIN_DIR)],
            station=station, provider=common.SimProvider(SDK_BIN_DIR), log=lambda _m: None)
        self.addCleanup(common.stop_sim_blackbody)
        return ctx, Path(ctx.options.out_dir) / name

    def _body(self, value=1.0):
        return lambda _ctx: {"status": "ok",
                             "curves_data": [{"index": 0, "value": value}],
                             "npz_payload": {"probe": np.arange(3)}}

    def test_two_attempts_advance_the_pointer_and_keep_the_old_evidence_byte_identical(self):
        import hashlib
        ctx, purpose_dir = self._ctx()
        first = common.execute_purpose("archive_probe", "归档", self._body(1.0), ctx)
        attempt_1 = Path(first["attempt_dir"])
        digests = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in attempt_1.iterdir() if p.is_file()}
        second = common.execute_purpose("archive_probe", "归档", self._body(2.0), ctx)
        attempt_2 = Path(second["attempt_dir"])
        self.assertNotEqual(attempt_1, attempt_2)
        for name, digest in digests.items():
            self.assertEqual(hashlib.sha256((attempt_1 / name).read_bytes()).hexdigest(), digest,
                             f"旧 attempt 必须不可变: {name}")
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(manifest["attempt_id"], attempt_2.name)
        self.assertEqual(Path(manifest["attempt_dir"]), attempt_2.resolve())
        self.assertEqual(_commit_summary(_state_of(ctx), purpose_dir)[0], attempt_2)
        self.assertTrue(manifest["summary_json"] or manifest["attempt_dir"])
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)), attempt_2 / "summary.json")
        for name in ("summary.json", "report.md", "curves.csv", "archive_probe.npz"):
            self.assertFalse((purpose_dir / name).exists(), f"不得生成根目录镜像 {name}")

    def test_pointer_write_failure_keeps_the_previous_pointer(self):
        import hashlib
        from unittest.mock import patch
        ctx, purpose_dir = self._ctx()
        first = common.execute_purpose("archive_probe", "归档", self._body(1.0), ctx)
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)

        real_replace = common._atomic_write_text
        state_path = _state_of(ctx)

        def flaky_replace(path, text):
            if Path(path) == Path(state_path):
                raise OSError("pointer write failure")
            return real_replace(path, text)

        with patch.object(common, "_atomic_write_text", side_effect=flaky_replace):
            with self.assertRaisesRegex(OSError, "pointer write failure"):
                common.execute_purpose("archive_probe", "归档", self._body(2.0), ctx)
        # Previous pointer unchanged; the new attempt's evidence is complete on disk.
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before)
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         Path(first["attempt_dir"]) / "summary.json")
        attempts = sorted(p.name for p in (purpose_dir / "attempts").iterdir())
        self.assertEqual(attempts, ["attempt_001", "attempt_002"])
        new_summary = json.loads((purpose_dir / "attempts" / "attempt_002" /
                                  "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(new_summary["attempt_id"], "attempt_002")
        self.assertFalse(list(purpose_dir.rglob("*.tmp")), "失败的指针写入不得留下 .tmp")

    def test_partial_attempt_never_advances_the_pointer(self):
        from unittest.mock import patch
        ctx, purpose_dir = self._ctx()
        first = common.execute_purpose("archive_probe", "归档", self._body(1.0), ctx)
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)
        real_write = artifacts._atomic_write_text

        def flaky_write(path, text):
            if Path(path).name == "report.md":
                raise OSError("simulated report write failure")
            return real_write(path, text)

        with patch.object(artifacts, "_atomic_write_text", side_effect=flaky_write):
            with self.assertRaisesRegex(OSError, "report write failure"):
                common.execute_purpose("archive_probe", "归档", self._body(2.0), ctx)
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before,
                         "残缺 attempt 不得覆盖上一有效指针")
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         Path(first["attempt_dir"]) / "summary.json")
        self.assertFalse(list(purpose_dir.rglob("*.tmp")))


    def test_cancelled_or_failed_runs_keep_the_previous_pointer(self):
        """Diagnostic attempts are archived but never published; the previous valid stays latest."""
        from unittest.mock import patch

        ctx, purpose_dir = self._ctx("publish_probe")
        first = common.execute_purpose("publish_probe", "发布资格", self._body(1.0), ctx)
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)

        def cancelled(_ctx):
            raise common.PurposeCancelledError("操作员已取消当前目的")

        with self.assertRaises(common.PurposeCancelledError):
            common.execute_purpose("publish_probe", "发布资格", cancelled, ctx)
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before,
                         "取消不得推进 latest")
        diagnostic = sorted((purpose_dir / "attempts").glob("attempt_*/summary.json"))[-1]
        saved = json.loads(diagnostic.read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "cancelled")
        self.assertFalse(saved.get("publication_eligible", True),
                         "诊断 attempt 只记录发布资格，不写成功声明")
        self.assertNotIn("published", saved, "不可变 summary 不得预测实际的 latest 事实")
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertNotEqual(manifest["attempt_id"], saved["attempt_id"], "实际结果由原子指针决定")
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         Path(first["attempt_dir"]) / "summary.json",
                         "调用方仍能通过指针定位上一有效测量")

        # Ordinary failure with a cleanup error: same rule.
        def failing(_ctx):
            raise RuntimeError("body boom")

        with self.assertRaises(RuntimeError):
            common.execute_purpose("publish_probe", "发布资格", failing, ctx)
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before)

    def test_corrupt_payload_is_archived_but_never_published(self):
        from unittest.mock import patch

        ctx, purpose_dir = self._ctx("corrupt_probe")
        first = common.execute_purpose("corrupt_probe", "坏载荷", self._body(1.0), ctx)
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)

        real_save = artifacts.save_npz_atomic

        def broken_save(path, payload):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"not a readable npz")
            return Path(path)

        with patch.object(artifacts, "save_npz_atomic", side_effect=broken_save):
            with self.assertRaisesRegex(RuntimeError, "npz"):
                common.execute_purpose("corrupt_probe", "坏载荷", self._body(2.0), ctx)
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before,
                         "损坏的 payload 不得推进 latest")
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         Path(first["attempt_dir"]) / "summary.json")

    def test_first_run_failure_creates_no_pointer(self):
        ctx, purpose_dir = self._ctx("first_fail")

        def cancelled(_ctx):
            raise common.PurposeCancelledError("操作员已取消当前目的")

        with self.assertRaises(common.PurposeCancelledError):
            common.execute_purpose("first_fail", "首次失败", cancelled, ctx)
        self.assertFalse((purpose_dir / "latest.json").exists(),
                         "没有任何有效测量时不得创建 latest 指针")
        self.assertTrue(list((purpose_dir / "attempts").glob("attempt_*/summary.json")),
                        "诊断 attempt 仍必须保留")

    def test_schema2_pointer_must_be_self_consistent(self):
        ctx, purpose_dir = self._ctx("pointer_probe")
        first = common.execute_purpose("pointer_probe", "指针", self._body(1.0), ctx)
        attempt = Path(first["attempt_dir"])
        # Low-level legacy pointer fixture (this test owns ``resolve_latest``, not the commit index).
        manifest = {"schema_version": 2, "purpose_id": "pointer_probe",
                    "attempt_id": attempt.name,
                    "attempt_dir": f"attempts/{attempt.name}",
                    "summary_json": f"attempts/{attempt.name}/summary.json"}

        def write_manifest(payload):
            (purpose_dir / "latest.json").write_text(json.dumps(payload), encoding="utf-8")

        # (a) cross-attempt pointer: attempt_001 manifest pointing at a foreign dir/identity.
        other = purpose_dir / "attempts" / "attempt_777"
        other.mkdir()
        (other / "summary.json").write_text(json.dumps({
            "meta": {"purpose_id": "pointer_probe"}, "status": "ok",
            "attempt_id": "attempt_777", "attempt_dir": str(other)}), encoding="utf-8")
        for bad in (
            {**manifest, "attempt_dir": "attempts/attempt_777"},
            {**manifest, "attempt_dir": "../pointer_probe/attempts/attempt_001"},
            {**manifest, "attempt_dir": str(attempt)},
            {**manifest, "attempt_id": "attempt_777"},
            {**manifest, "summary_json": "attempts/attempt_777/summary.json"},
            {**manifest, "purpose_id": "another_purpose"},
        ):
            with self.subTest(pointer=bad.get("attempt_dir"), summary=bad.get("summary_json")):
                write_manifest(bad)
                summary_path = common.latest_summary_path(purpose_dir, state_path=_state_of(ctx))
                self.assertFalse(summary_path is not None and summary_path.is_file()
                                 and summary_path.parent.name == "attempt_777",
                                 "坏指针不得回读其他 attempt 的测量")
                resolved = common.resolve_latest(purpose_dir)
                self.assertIn(resolved[3], ("invalid_manifest", "legacy_root_summary", "missing"))

        # Distinguishing: the attempt's summary identity itself must match its directory.
        (attempt / "summary.json").write_text(json.dumps({
            "meta": {"purpose_id": "pointer_probe"}, "status": "ok",
            "attempt_id": "attempt_999", "attempt_dir": str(attempt)}), encoding="utf-8")
        write_manifest({**manifest, "summary_json": f"attempts/{attempt.name}/summary.json"})
        self.assertIn(common.resolve_latest(purpose_dir)[3], ("invalid_manifest",))

    def test_review_sidecar_with_a_foreign_attempt_id_is_ignored(self):
        ctx, purpose_dir = self._ctx("sidecar_probe")
        first = common.execute_purpose("sidecar_probe", "复核", self._body(1.0), ctx)
        attempt = Path(first["attempt_dir"])
        common.record_manual_review(attempt / "summary.json", decision="pass", operator="操作员 A")
        # A sidecar that claims another attempt must not be attributed to this one.
        sidecar = attempt / "manual_review.json"
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        payload["attempt_id"] = "attempt_777"
        sidecar.write_text(json.dumps(payload), encoding="utf-8")
        view = common.load_manual_review(attempt / "summary.json")
        self.assertEqual(view["manual_review_history"], [],
                         "attempt_id 不符的 sidecar 不得被读取")
        self.assertIsNone(view["manual_review"])


    def test_npz_with_only_the_wrong_member_is_not_published(self):
        """CRC-valid zip, but the expected payload key is missing."""
        import zipfile
        from unittest.mock import patch

        ctx, purpose_dir = self._ctx("wrong_member")
        first = common.execute_purpose("wrong_member", "错成员", self._body(1.0), ctx)
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)

        def wrong_member_save(path, payload):
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("wrong.npy", np.arange(3))  # a real NPY, but not the expected key
            return path

        with patch.object(artifacts, "save_npz_atomic", side_effect=wrong_member_save):
            with self.assertRaisesRegex(RuntimeError, "缺少"):
                common.execute_purpose("wrong_member", "错成员", self._body(2.0), ctx)
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before)
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         Path(first["attempt_dir"]) / "summary.json")

    def test_npz_with_a_fake_npy_body_is_not_published(self):
        """CRC-valid zip with the right member name but a non-NPY body must be rejected."""
        import zipfile
        from unittest.mock import patch

        ctx, purpose_dir = self._ctx("fake_npy")
        first = common.execute_purpose("fake_npy", "假 NPY", self._body(1.0), ctx)
        manifest_before = json.dumps(_commit_record(_state_of(ctx), purpose_dir.name), sort_keys=True)

        def fake_body_save(path, payload):
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("probe.npy", b"not a numpy array")
            return path

        with patch.object(artifacts, "save_npz_atomic", side_effect=fake_body_save):
            with self.assertRaisesRegex(RuntimeError, r"NPY|magic|\.npy"):
                common.execute_purpose("fake_npy", "假 NPY", self._body(2.0), ctx)
        self.assertEqual(json.dumps(_commit_record(_state_of(ctx), purpose_dir.name),
                             sort_keys=True), manifest_before,
                         "假 NPY 不得推进 latest")
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)),
                         Path(first["attempt_dir"]) / "summary.json")

    def test_valid_npz_headers_are_accepted(self):
        """The normal numeric/text payload passes the header/length verification."""
        ctx, purpose_dir = self._ctx("good_npz")
        summary = common.execute_purpose("good_npz", "正常 NPY", self._body(1.0), ctx)
        self.assertTrue(summary["publication_eligible"])
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(manifest["attempt_id"], Path(summary["attempt_dir"]).name)
        attempt = Path(summary["attempt_dir"])
        self.assertTrue((attempt / "good_npz.npz").is_file())

    def test_legacy_layout_is_still_readable_but_not_recreated(self):
        ctx, purpose_dir = self._ctx()
        attempt = purpose_dir / "attempts" / "attempt_001"
        attempt.mkdir(parents=True)
        payload = {"meta": {"purpose_id": "archive_probe"}, "status": "ok",
                   "attempt_id": "attempt_001", "attempt_dir": str(attempt)}
        (attempt / "summary.json").write_text(json.dumps(payload), encoding="utf-8")
        (attempt / "report.md").write_text("# legacy\n", encoding="utf-8")
        (purpose_dir / "summary.json").write_text(json.dumps(payload), encoding="utf-8")
        (purpose_dir / "latest.json").write_text(json.dumps({
            "attempt_id": "attempt_001", "attempt_dir": str(attempt),
            "summary_json": str(attempt / "summary.json"),
        }), encoding="utf-8")
        self.assertEqual(common.latest_summary_path(purpose_dir, state_path=_state_of(ctx)), attempt / "summary.json")
        _attempt_dir, summary_path, _manifest, source = common.resolve_latest(purpose_dir)
        self.assertEqual(summary_path, attempt / "summary.json")
        self.assertEqual(source, "manifest_legacy", "旧格式读取标记为兼容路径")

        # A fresh run in the same dir writes attempt_002 + a relative pointer, and never
        # re-creates the legacy root mirror files.
        common.execute_purpose("archive_probe", "归档", self._body(3.0), ctx)
        manifest = _commit_record(_state_of(ctx), purpose_dir.name)
        self.assertEqual(manifest["attempt_id"], "attempt_002")
        self.assertEqual(Path(manifest["attempt_dir"]).name, "attempt_002")
        self.assertTrue((purpose_dir / "summary.json").is_file(),
                        "旧镜像保留但不再更新（兼容读取）")
        legacy = json.loads((purpose_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(legacy["attempt_id"], "attempt_001", "不得重写旧镜像")
        self.assertFalse((purpose_dir / "report.md").exists(), "不得生成新的根目录报告镜像")
