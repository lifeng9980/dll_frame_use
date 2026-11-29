"""Offline tests for the L4 explicit ``RestartPoint`` retest contract and manual-review write-back.

The retest runs against a recording provider and a fake ``Station`` power shell, so every hardware
precondition replay is asserted by call order/count instead of touching real instruments.  No
``.raw`` file is created: the provider synthesises nothing and ``archive_raw`` is never used.
"""
import json
import os

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402
import sys  # noqa: E402
from types import SimpleNamespace  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
from unittest.mock import patch  # noqa: E402

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

from bench import Bench, commands  # noqa: E402
from purposes import artifacts, common, providers, purpose_module  # noqa: E402
from station_core import Station  # noqa: E402
from sdk_binding import _library_names, default_sdk_dir  # noqa: E402

# Unified discovery so ``$env:IRSDK_DIR`` alone never loads a different SDK directory.
SDK_BIN_DIR = Path(default_sdk_dir())
_MISSING = object()  # 'drop this metadata key' sentinel
SDK_READY = all((SDK_BIN_DIR / name).is_file() for name in _library_names())


class FakeBinding:
    def __init__(self, station, role):
        self._station = station
        self.role = role

    def read(self):
        return dict(self._station.states[self.role])


class FakeStation:
    """Minimal Station surface: power roles, detector release and the analysis DLL handle."""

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

    # ---- power (role bindings)
    def supply(self, role):
        return FakeBinding(self, role)

    def note_session_dut(self, dut_id):
        self.session_dut_id = dut_id

    # ---- S04/S07 health evidence (mirrors Station.power_session_health; the real contract is
    # exercised against a real Station in test_station_layers).
    def power_session_health(self, *, steps=None, expected_profile_hash=None,
                             expected_dut_id=None):
        reason = None
        if getattr(self, "state", "READY") in ("PAUSED", "AWAITING_RETEST_DECISION", "TEARDOWN",
                                               "CLOSED", "HANDOFF_PENDING", "RUNNING"):
            reason = f"工位状态 {self.state} 不允许普通测量"
        elif getattr(self, "write_uncertain", False):
            reason = "上次寄存器写入状态未知 (write_uncertain)"
        elif not getattr(self, "applied", None):
            reason = "本次会话语义中没有完整的初始化证据"
        elif expected_dut_id is not None and getattr(self, "session_dut_id", expected_dut_id) != expected_dut_id:
            reason = "会话 DUT 与本次不一致"
        else:
            for name, state in self.states.items():
                if not state.get("enabled"):
                    reason = f"{name} 读回未开启，不能视为健康保电"
                    break
                if state.get("current") is None:
                    reason = f"{name} 电流读回无效"
                    break
        return {"healthy": reason is None, "reason": reason, "checks": {}}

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

    # ---- detector / camera (delegate to the bench, like Station's guarded ops)
    def initialize_detector(self, steps, settings, profile_data, *, acknowledge_uncertain=False,
                            log_fn=None, cancel_event=None, dut_id=None):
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
        return self._bench.capture_with_maps(int(frames), int(discard),
                                            sample_std=int(sample_std), keep=bool(keep_pixels))

    def close_detector_connections(self):
        self.detector_close_count += 1

    def _detector(self):
        role = (self.config.get("roles") or {}).get("detector") or {}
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


class RecordingProvider:
    """Records every hardware precondition replay in call order."""

    name = "recording"

    def __init__(self):
        self.calls = []
        self.blackbody_c = 20.0
        self.captures = 0
        self.fail_capture = False

    def initialize(self, ctx, dut_id=None):
        self.calls.append(("initialize",))

    def set_blackbody(self, ctx, target_c):
        self.calls.append(("set_blackbody", float(target_c)))
        self.blackbody_c = float(target_c)
        return {"actual_c": float(target_c), "setpoint_c": float(target_c), "stable": True}

    def read_blackbody(self, ctx):
        return {"actual_c": self.blackbody_c, "setpoint_c": self.blackbody_c, "stable": True}

    def set_gpol(self, ctx, gpol_v):
        self.calls.append(("set_gpol", float(gpol_v)))

    def apply_timing(self, ctx, integration_us, frame_hz):
        self.calls.append(("apply_timing", int(integration_us), int(frame_hz)))

    def capture(self, ctx, *, integration_us, frame_hz, gpol_v, frames, discard, keep=False):
        self.calls.append(("capture", int(integration_us), int(frame_hz), float(gpol_v)))
        self.captures += 1
        if self.fail_capture:
            raise RuntimeError("simulated capture failure")
        return common.CaptureResult(
            integration_us=int(integration_us), frame_hz=int(frame_hz), gpol_v=float(gpol_v),
            frames=int(frames), mean_dn=1200.0, temporal_noise_dn=3.0, spatial_rms_dn=12.0,
            min_dn=900.0, max_dn=1500.0, saturated_fraction=0.0,
            mean_map=None, noise_map=None, pixels=None, started_mono_ns=0,
        )

    def close(self):
        pass

    def actions(self):
        return [call[0] for call in self.calls]


def make_config(tmp, profile):
    return {
        "sdk_dir": str(SDK_BIN_DIR),
        "output_dir": str(Path(tmp) / "attempts"),
        "profile": str(profile),
        "steps": list(common.DETECTOR_STEPS),
        "settings": {"clock_mhz": 10, "sample": 3, "phase_ns": 70, "integration_us": 1000,
                     "frame_hz": 50, "empty_us": 15000, "frames": 2, "discard": 0},
        "detector_boot_wait_sec": 0,
        "blackbody_settle_timeout_s": 5,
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


class RestartPointContract(unittest.TestCase):
    def test_roundtrip_and_validation(self):
        point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="RMS 超差",
                                    blackbody_c=20.0, gpol_v=1.5, integration_us=1200, frame_hz=50,
                                    require_power_cycle=False, notes="目视确认后再测")
        payload = point.to_dict()
        self.assertEqual(common.RestartPoint.from_dict(payload).to_dict(), payload)
        self.assertEqual(common.RestartPoint.from_dict(payload).blackbody_c, 20.0)
        for bad, message in [
            (dict(purpose_id="", step_name="s", reason="r"), "purpose_id"),
            (dict(purpose_id="p01", step_name="", reason="r"), "step_name"),
            (dict(purpose_id="p01", step_name="s", reason=""), "reason"),
            (dict(purpose_id="p01", step_name="s", reason="r", blackbody_c=float("nan")), "blackbody_c"),
            (dict(purpose_id="p01", step_name="s", reason="r", integration_us=0), "integration_us"),
            (dict(purpose_id="p01", step_name="s", reason="r", require_power_cycle=1), "require_power_cycle"),
            (dict(purpose_id="p01", step_name="s", reason="r", settings=[1]), "settings"),
        ]:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, message):
                    common.RestartPoint(**bad)
        with self.assertRaisesRegex(ValueError, "未知字段"):
            common.RestartPoint.from_dict({**payload, "bogus": 1})
        with self.assertRaisesRegex(ValueError, "RestartPoint"):
            common.RestartPoint.from_dict([1, 2])


def _power_on(station):
    """Seed a FakeStation whose two supplies are really ON (required by the reuse path)."""
    for role, current in (("detector_power", 0.25), ("cooler_power", 0.5)):
        station.states[role].update(enabled=True, voltage=12.0, current=current)


def _context(case, *, provider, argv_extra=(), target="sim-fpa", replay=False):
    temp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    profile = temp / "profile.jsonc"
    profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
    bench_cfg = {"sdk_dir": str(SDK_BIN_DIR), "camera": "FX3"}
    if replay:
        bench_cfg["raw_source"] = str(temp / "replay")
    bench = Bench(bench_cfg)
    station = FakeStation(make_config(temp, profile), bench)
    case.addCleanup(station.close)
    # ``FORMAL`` asks for a formal (non-fast) run: fast is diagnostic-only.
    fast_flag = [] if "FORMAL" in argv_extra else ["--fast"]
    extra = [item for item in argv_extra if item != "FORMAL"]
    argv = ["--target", target, *fast_flag, "--power-wait-s", "0", "--out-dir", str(temp / "out"),
            "--state-file", str(temp / "state.json"), "--sdk-dir", str(SDK_BIN_DIR),
            "--frames", "2", "--discard", "0", *extra]
    ctx = common.build_context(argv, station=station, provider=provider, log=lambda _m: None)
    ctx.temp = temp
    return ctx


@unittest.skipUnless(SDK_READY, f"SDK library pair not found: {SDK_BIN_DIR}")
class RestartReplay(unittest.TestCase):
    def _run(self, ctx, *, raise_inside=False):
        def run_fn(current):
            current.state.set("measured", True)
            if raise_inside:
                raise RuntimeError("purpose body failed")
            result = current.capture(integration_us=1200, frame_hz=50, gpol_v=1.5)
            return {"measured": True, "mean_dn": result.mean_dn}

        point = common.RestartPoint(
            purpose_id="p01", step_name="capture", reason="RMS 超差重测", blackbody_c=20.0,
            gpol_v=1.5, integration_us=1200, frame_hz=50, notes="重启点：黑体+GPOL+timing")
        return common.retest_purpose(ctx, "p01", "室温测试", run_fn, point, retest_of="p01#7"), point

    def test_retest_replays_every_precondition_after_a_full_power_cycle(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        summary, point = self._run(ctx)

        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["restart_point"], point.to_dict())
        self.assertEqual(summary["retest_of"], "p01#7")
        self.assertEqual([item["action"] for item in summary["restart_applied"]],
                         ["blackbody", "gpol", "timing"])

        actions = provider.actions()
        power_cycle = [entry["action"] for entry in summary["power_cycle_audit"]]
        self.assertIn("safe_off", power_cycle)
        self.assertIn("safe_on", power_cycle)
        self.assertEqual(actions.count("initialize"), 1)
        # blackbody -> gpol -> timing -> capture, all after the detector initialisation
        self.assertLess(actions.index("initialize"), actions.index("set_blackbody"))
        self.assertLess(actions.index("set_blackbody"), actions.index("set_gpol"))
        self.assertLess(actions.index("set_gpol"), actions.index("apply_timing"))
        self.assertLess(actions.index("apply_timing"), actions.index("capture"))
        self.assertEqual(provider.calls[actions.index("set_blackbody")], ("set_blackbody", 20.0))
        self.assertEqual(provider.calls[actions.index("set_gpol")], ("set_gpol", 1.5))
        self.assertEqual(provider.calls[actions.index("apply_timing")], ("apply_timing", 1200, 50))
        self.assertEqual(ctx.provider.captures, 1)

        audit_actions = [entry["action"] for entry in ctx.audit]
        for expected in ("retest_start", "restart_blackbody_set", "restart_blackbody_stable",
                         "restart_gpol", "restart_timing", "restart_preconditions"):
            self.assertIn(expected, audit_actions)
        self.assertLess(audit_actions.index("restart_blackbody_set"), audit_actions.index("restart_gpol"))
        self.assertLess(audit_actions.index("restart_gpol"), audit_actions.index("restart_timing"))

        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p01")).read_text(encoding="utf-8"))
        self.assertEqual(saved["restart_point"], point.to_dict())
        self.assertEqual(saved["retest_of"], "p01#7")
        self.assertEqual(saved["status"], "ok")
        state = json.loads(Path(ctx.state.path).read_text(encoding="utf-8"))
        self.assertEqual(state["restart_point"], point.to_dict())
        self.assertEqual(state["retest_of"], "p01#7")
        self.assertEqual(state["restart_history"][-1]["retest_of"], "p01#7")
        self.assertEqual(state["last_restart"]["applied"], ["blackbody", "gpol", "timing"])
        self.assertEqual(state["last_restart"]["restart_point"]["step_name"], "capture")


    def test_healthy_reacquire_keeps_power_and_skips_reinit(self):
        """S04/S07 first slice: a provably healthy session is reused -- no OFF/ON, no close/reopen,
        no full re-init; only the explicitly declared measurement conditions are rebuilt."""
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        _power_on(ctx.station)
        # Prove the session: both rails ON with finite current and a complete init evidence set.
        ctx.station.applied = {step: [["00", "aa"]] for step in ("voltage", "clock", "config",
                                                                 "timing", "sample", "phase")}
        ctx.station.detector_ready_after = 0.0
        point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="保电复测",
                                    blackbody_c=None, gpol_v=1.25,
                                    integration_us=900, frame_hz=50,
                                    require_power_cycle=False)

        health = ctx.station.power_session_health()
        self.assertTrue(health["healthy"], health)

        summary = common.retest_purpose(ctx, "p02", "关断测试",
                                        lambda _c: {"status": "ok", "measured": True},
                                        point, retest_of="p02#11",
                                        healthy_reacquire=True)
        actions = [entry["action"] for entry in summary["power_cycle_audit"]]
        self.assertIn("reacquire_health", actions)
        self.assertIn("reacquire_skip_init", actions)
        self.assertNotIn("close_detector", actions, "健康复用不得关闭/重开连接")
        self.assertNotIn("safe_on", actions, "健康复用不得上下电")
        self.assertNotIn("safe_off", actions)
        # Only the declared measurement conditions are replayed (no blackbody, no init, no capture).
        calls = [call for call in provider.calls
                 if call[0] in ("set_blackbody", "set_gpol", "apply_timing", "initialize")]
        self.assertEqual([c[0] for c in calls], ["set_gpol", "apply_timing"],
                         f"只允许重建明示条件: {calls}")
        self.assertEqual(provider.captures, 0)

    def test_unknown_health_is_refused_with_evidence(self):
        """Default deny: write_uncertain / isolated / missing init evidence / unreadable rail."""
        cases = {
            "write_uncertain": lambda st: setattr(st, "write_uncertain", True),
            "no_init_evidence": lambda st: setattr(st, "applied", {}),
            "blocked_state": lambda st: setattr(st, "state", "PAUSED"),
        }
        for name, breaker in cases.items():
            with self.subTest(case=name):
                provider = RecordingProvider()
                ctx = _context(self, provider=provider)
                _power_on(ctx.station)
                ctx.station.applied = {step: [] for step in ("voltage", "clock", "config",
                                                            "timing", "sample", "phase")}
                ctx.station.detector_ready_after = 0.0
                breaker(ctx.station)
                health = ctx.station.power_session_health()
                self.assertFalse(health["healthy"], f"{name} 不得判为健康: {health}")
                self.assertTrue(health["reason"])
                point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="x",
                                            blackbody_c=None, gpol_v=1.25,
                                            integration_us=900, frame_hz=50,
                                            require_power_cycle=False)
                with self.assertRaisesRegex(RuntimeError, "健康保电会话"):
                    common.retest_purpose(ctx, "p02", "关断测试",
                                          lambda _c: {"status": "ok"}, point,
                                          healthy_reacquire=True)
                self.assertEqual([c for c in provider.calls
                                  if c[0] in ("set_blackbody", "set_gpol", "apply_timing")], [],
                                 "拒绝时不得重放任何条件")


    def test_dut_mismatch_is_refused_before_any_provider_write(self):
        """健康复用还要求同一 DUT：不匹配时必须在 provider.prepare 之前拒绝。"""
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        _power_on(ctx.station)
        ctx.station.applied = {step: [] for step in ("voltage", "clock", "config", "timing",
                                                    "sample", "phase")}
        ctx.station.detector_ready_after = 0.0
        ctx.dut_id, ctx.dut_id_source = "DUT-B", "explicit"
        ctx.state.set("dut_id", "DUT-A")
        point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="x",
                                    blackbody_c=None, gpol_v=1.25,
                                    integration_us=900, frame_hz=50, require_power_cycle=False)
        with self.assertRaisesRegex(RuntimeError, "健康保电会话"):
            common.retest_purpose(ctx, "p02", "关断测试", lambda _c: {"status": "ok"}, point,
                                  healthy_reacquire=True)
        self.assertEqual(provider.calls, [], "拒绝必须先于任何 provider 写动作（含 prepare）")

    def test_require_power_cycle_false_keeps_power_but_replays_initialisation(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        _power_on(ctx.station)
        point = common.RestartPoint(
            purpose_id="p02", step_name="capture", reason="保电重测", blackbody_c=20.0, gpol_v=1.1,
            integration_us=800, frame_hz=50, require_power_cycle=False)

        summary = common.retest_purpose(ctx, "p02", "关断测试", lambda current: {"measured": True},
                                       point, retest_of="p02#3")

        audit_actions = [entry["action"] for entry in summary["power_cycle_audit"]]
        self.assertIn("reuse_power_state", audit_actions)
        # D2: true power preservation — no OFF/ON on entry and no OFF on exit.
        self.assertNotIn("safe_on", audit_actions)
        self.assertNotIn("safe_off", audit_actions)
        self.assertIn("preserve_power_on_exit", audit_actions)
        self.assertLess(audit_actions.index("verify_reuse_power"),
                        audit_actions.index("preserve_power_on_exit"))
        verified = [entry["role"] for entry in summary["power_cycle_audit"]
                    if entry["action"] == "verify_reuse_power"]
        self.assertEqual(verified, ["cooler_power", "detector_power"])
        self.assertTrue(all(entry["ok"] for entry in summary["power_cycle_audit"]
                            if entry["action"] == "verify_reuse_power"))
        self.assertEqual(ctx.station.output_order, [], "保电重测禁止下发任何电源开关命令")
        self.assertTrue(ctx.station.states["detector_power"]["enabled"])
        self.assertTrue(ctx.station.states["cooler_power"]["enabled"])
        # clean exit keeps the healthy detector connection open (only the entry closed it)
        self.assertEqual(ctx.station.detector_close_count, 1)
        self.assertEqual(provider.actions().count("initialize"), 1)
        self.assertEqual(provider.calls[provider.actions().index("set_gpol")], ("set_gpol", 1.1))
        self.assertEqual(summary["status"], "ok")
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p02")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "ok")

    def test_reuse_power_state_refuses_to_start_when_the_supply_is_off(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        # FakeStation starts with both supplies OFF: the reuse path must fail closed.
        point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="保电重测",
                                    require_power_cycle=False)
        with self.assertRaisesRegex(RuntimeError, "保持上电"):
            common.retest_purpose(ctx, "p02", "关断测试", lambda current: {"measured": True}, point)
        verified = [entry for entry in ctx.audit if entry["action"] == "verify_reuse_power"]
        self.assertEqual([entry["role"] for entry in verified], ["cooler_power"])
        self.assertFalse(verified[0]["ok"])
        self.assertEqual(provider.calls, [], "供电未核实前禁止初始化/写入探测器")
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p02")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")

    def test_reuse_power_state_preserves_power_even_after_a_body_error(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        _power_on(ctx.station)
        point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="保电重测",
                                    require_power_cycle=False)

        def boom(_current):
            raise RuntimeError("purpose body failed")

        with self.assertRaisesRegex(RuntimeError, "purpose body failed"):
            common.retest_purpose(ctx, "p02", "关断测试", boom, point)
        audit_actions = [entry["action"] for entry in ctx.audit]
        self.assertIn("preserve_power_on_exit", audit_actions)
        self.assertNotIn("safe_off", audit_actions)
        self.assertEqual(ctx.station.output_order, [])
        # a failed body closes the detector link (2 x close: entry + failed-body teardown)
        self.assertEqual(ctx.station.detector_close_count, 2)

    def test_power_off_on_exit_override_forces_the_strict_safe_off(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        _power_on(ctx.station)

        def body():
            return {"measured": True}

        summary = common.execute_purpose(
            "p02", "关断测试", lambda _current: body(), ctx,
            reuse_power_state=True, power_off_on_exit=True)
        audit = summary["power_cycle_audit"]
        actions = [entry["action"] for entry in audit]
        self.assertIn("safe_off", actions)
        self.assertNotIn("preserve_power_on_exit", actions)
        off_roles = [entry["role"] for entry in audit
                     if entry["action"] == "safe_off" and entry["ok"]]
        self.assertEqual(off_roles[-2:], ["detector_power", "cooler_power"])
        self.assertEqual(ctx.station.output_order,
                         [("detector_power", False), ("cooler_power", False)])
        self.assertFalse(ctx.station.states["detector_power"]["enabled"])
        self.assertFalse(ctx.station.states["cooler_power"]["enabled"])
        self.assertEqual(summary["status"], "ok")




    def test_strict_live_quality_matrix_rejects_unproven_and_contradictory_caches(self):
        """Stage gate: formal P08/P10/P11 on the same cache — only trustworthy quality evidence is
        accepted; fast / unknown / malformed / contradictory shapes are refused with zero device I/O."""
        shapes = {
            "formal": {"fast_mode": False, "quality_level": "formal", "expect": True},
            "fast_true": {"fast_mode": True, "quality_level": "diagnostic_fast", "expect": False},
            "unknown": {"expect": False},
            "string_bool": {"fast_mode": "true", "quality_level": "diagnostic_fast", "expect": False},
            "contradictory": {"fast_mode": False, "quality_level": "diagnostic_fast",
                              "expect": False},
        }
        for purpose_id in ("p08", "p10", "p11"):
            for name, shape in shapes.items():
                with self.subTest(purpose=purpose_id, shape=name):
                    ctx = _context(self, provider=RecordingProvider(), argv_extra=("FORMAL",),
                                   target="live")
                    station = ctx.station
                    ctx.dut_id, ctx.dut_id_source = "DUT-LIVE-01", "explicit"
                    op_npz = Path(ctx.temp) / f"op_{name}_{purpose_id}.npz"
                    meta = common.build_operating_point_meta(
                        ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
                        blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
                    for field in ("fast_mode", "quality_level"):
                        meta.pop(field, None)
                    for key, value in shape.items():
                        if key != "expect":
                            meta[key] = value
                    np.savez(op_npz, v1_mean=np.full((4, 4), 1000.0),
                             v2_mean=np.full((4, 4), 1100.0),
                             vm_mean=np.full((4, 4), 1050.0),
                             v1_noise=np.full((4, 4), 5.0),
                             meta_json=np.array(json.dumps(meta, sort_keys=True)))

                    maps, status = common.validate_operating_point_cache(
                        ctx, purpose_id=purpose_id, integration_us=1000, frame_hz=25,
                        gpol_v=1.0, cache_path=op_npz)
                    if shape["expect"]:
                        self.assertIsNotNone(maps, f"{purpose_id}/{name} 应接受: {status!r}")
                        self.assertTrue(status["accepted"])
                    else:
                        self.assertIsNone(maps, f"{purpose_id}/{name} 必须拒绝: {status!r}")
                        self.assertFalse(status["accepted"])
                        self.assertIsNotNone(status["cache_rejected_reason"])
                    self.assertEqual(station.output_order, [], "质量校验不得触发上下电")
                    self.assertEqual(station.detector_close_count, 0)

    def test_fast_cache_is_rejected_for_a_formal_consumer(self):
        """Quality gate: a cache whose meta declares ``fast_mode=True`` is diagnostic only."""
        from unittest.mock import patch as _patch

        def write_cache(owner, name):
            meta = common.build_operating_point_meta(
                owner, integration_us=1000, frame_hz=25, gpol_v=1.0,
                blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
            meta["fast_mode"] = True
            meta["quality_level"] = "diagnostic_fast"
            path = Path(owner.temp) / name
            np.savez(path, v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                     vm_mean=np.full((4, 4), 1050.0),
                     meta_json=np.array(json.dumps(meta, sort_keys=True)))
            return path

        # Formal (non-fast) consumer: a diagnostics sample is never evidence.
        formal = _context(self, provider=RecordingProvider(), argv_extra=("FORMAL",),
                          target="live")
        self.assertFalse(formal.fast)
        formal.dut_id, formal.dut_id_source = "DUT-LIVE-01", "explicit"
        formal_npz = write_cache(formal, "op_fast_formal.npz")
        maps, status = common.load_operating_point(
            formal, integration_us=1000, frame_hz=25, gpol_v=1.0, cache_path=formal_npz)
        self.assertIsNone(maps, f"正式消费者不得读取快测诊断缓存: {status!r}")
        self.assertFalse(status["accepted"])
        self.assertIn("fast", str(status["reason"]))

        # The diagnostic (fast) chain keeps working on its own evidence.
        fast = _context(self, provider=RecordingProvider())
        self.assertTrue(fast.fast)
        fast.dut_id, fast.dut_id_source = "DUT-LIVE-01", "explicit"
        fast_npz = write_cache(fast, "op_fast_reader.npz")
        maps_fast, status_fast = common.load_operating_point(
            fast, integration_us=1000, frame_hz=25, gpol_v=1.0, cache_path=fast_npz)
        self.assertIsNotNone(maps_fast, status_fast)


    def _p11_frames_cache(self, count, *, ctx=None, target="live"):
        import numpy as np

        ctx = ctx or _context(self, provider=RecordingProvider(), argv_extra=("FORMAL",),
                              target=target)
        ctx.dut_id, ctx.dut_id_source = "DUT-LIVE-01", "explicit"
        frames = np.zeros((count, 4, 4), dtype=np.uint16)
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4],
            require_all_temperatures=False)
        path = Path(ctx.temp) / f"frames_{count}.npz"
        np.savez(path, frames=frames, meta_json=np.array(json.dumps(meta, sort_keys=True)))
        ctx.state.set("op_measurement_id", meta["measurement_id"])
        ctx.state.set("v1_frames_npz", str(path))
        ctx.state.set("Gpol0", 1.0)
        ctx.state.set("Tint0", 1000)
        return ctx, path, meta

    def test_p11_formal_minimum_frames_come_from_the_validated_config(self):
        """20/99 refused, 100 accepted for a formal run; diagnostics keep the 2-frame floor."""
        module = purpose_module("p11")
        accepted = {}
        for count in (20, 99, 100):
            ctx, _path, _meta = self._p11_frames_cache(count)
            frames, status = module._load_frames_cache(ctx, integration_us=1000, frame_hz=25,
                                                       gpol_v=1.0)
            accepted[count] = (frames is not None, status.get("frame_count"),
                               status.get("required_frames"), status.get("cache_rejected_reason"))
        self.assertFalse(accepted[20][0], accepted[20])
        self.assertFalse(accepted[99][0], accepted[99])
        self.assertTrue(accepted[100][0], accepted[100])
        self.assertEqual(accepted[100][2], 100)

        dash, _path, _meta = self._p11_frames_cache(
            20, ctx=_context(self, provider=RecordingProvider()))
        frames, status = module._load_frames_cache(dash, integration_us=1000, frame_hz=25,
                                                   gpol_v=1.0)
        self.assertIsNotNone(frames, f"fast/诊断链保持 >=2: {status}")
        self.assertEqual(status["required_frames"], 2)

    def test_p11_preflight_enforces_the_formal_frame_requirement(self):
        """Real ``common.purpose_preflight`` entry: refusal before any device action, 100 accepted."""
        provider = RecordingProvider()
        ctx = _context(self, provider=provider, argv_extra=("FORMAL",), target="live")
        ctx.dut_id, ctx.dut_id_source = "DUT-LIVE-01", "explicit"
        with self.assertRaises(common.BlackbodyPreflightError):
            common.purpose_preflight(ctx, "p11")   # no cache and no authorisation
        self.assertEqual(provider.calls, [], "无缓存拒绝必须零硬件动作")

        for count in (20, 99):
            with self.subTest(count=count):
                short = _context(self, provider=RecordingProvider(), argv_extra=("FORMAL",),
                                 target="live")
                with patch.object(short, "blackbody_source_label", return_value="real"):
                    self._p11_frames_cache(count, ctx=short)
                    with self.assertRaisesRegex(common.BlackbodyPreflightError, f"{count}<100"):
                        common.purpose_preflight(short, "p11")
                self.assertEqual(short.station.output_order, [])
                self.assertEqual(short.provider.calls, [])

        good, _path, _meta = self._p11_frames_cache(100)
        verdict = common.purpose_preflight(good, "p11")
        self.assertTrue(verdict.get("ok"), verdict)
        self.assertEqual(verdict.get("frame_count"), 100)

    def _set_p11_frame_requirement(self, ctx, frames):
        import json5

        source = Path(ctx.options.analysis_config)
        analysis = json5.loads(source.read_text(encoding="utf-8-sig"))
        analysis["noise3d_criteria"]["frames"] = frames
        path = ctx.temp / "analysis.json"
        path.write_text(json.dumps(analysis), encoding="utf-8")
        ctx.options.analysis_config = str(path)

    def test_p11_invalid_frame_requirement_refuses_an_authorized_recapture(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider,
                       argv_extra=("FORMAL", "--allow-live-recapture", "--dut-id", "DUT-LIVE-01"),
                       target="live")
        self._set_p11_frame_requirement(ctx, 1)
        with patch.object(ctx, "blackbody_source_label", return_value="real"):
            with self.assertRaisesRegex(ValueError, r"noise3d_criteria\.frames"):
                common.purpose_preflight(ctx, "p11")
        with self.assertRaisesRegex(ValueError, r"noise3d_criteria\.frames"):
            purpose_module("p11").run(ctx)
        self.assertEqual(ctx.station.output_order, [])
        self.assertEqual(provider.calls, [])

    def test_p11_authorized_capture_checks_the_actual_frame_count(self):
        """Authorised re-capture: 99 is refused after capture, 100/longer accepted, diagnostics
        keep their historical request."""
        module = purpose_module("p11")

        def run_with(count, *, argv_extra=(), target="live", configured_frames=None):
            provider = RecordingProvider()
            provider.capture_frames = []
            original = provider.capture

            def capture(current, **kwargs):
                provider.capture_frames.append(int(kwargs["frames"]))
                frames = np.zeros((count, 4, 4), dtype=np.uint16)
                base = original(current, **kwargs)
                base.pixels = frames
                base.frames = count
                return base

            provider.capture = capture
            ctx = _context(self, provider=provider, argv_extra=argv_extra, target=target)
            ctx.dut_id, ctx.dut_id_source = "DUT-LIVE-01", "explicit"
            if configured_frames is not None:
                self._set_p11_frame_requirement(ctx, configured_frames)
            if "--allow-live-recapture" in argv_extra:
                with patch.object(ctx, "blackbody_source_label", return_value="real"):
                    self.assertIsNone(common.purpose_preflight(ctx, "p11"))
            try:
                frames, _path, _source, _status = module._load_or_capture(ctx)
                return frames.shape[0], provider.capture_frames
            except RuntimeError as error:
                self.assertIn(f"本次采集帧数 {count}", str(error))
                return None, provider.capture_frames

        formal = ("FORMAL", "--allow-live-recapture")
        self.assertEqual(run_with(99, argv_extra=formal), (None, [100]),
                         "正式补采按配置请求 100 帧，实际 99 必须拒绝")
        self.assertEqual(run_with(100, argv_extra=formal), (100, [100]))
        self.assertEqual(run_with(150, argv_extra=formal), (150, [100]),
                         "较长批次不截断")
        self.assertEqual(run_with(79, argv_extra=formal, configured_frames=80), (None, [80]))
        self.assertEqual(run_with(80, argv_extra=formal, configured_frames=80), (80, [80]))

        # Diagnostic chains keep their historical capture request (fast 20, non-fast HIL/sim 100).
        status, requested = run_with(20)
        self.assertEqual((status, requested), (20, [20]))
        status, requested = run_with(100, argv_extra=("FORMAL",), target="hil")
        self.assertEqual((status, requested), (100, [100]),
                         "非 fast HIL 诊断链保持 100 帧请求")


    def test_loaded_operating_point_arrays_survive_the_closed_archive(self):
        """No extra copy: the arrays outlive the NpzFile, are reusable, and two reads agree."""
        import numpy as np

        ctx = _context(self, provider=RecordingProvider(), argv_extra=("FORMAL",), target="live")
        ctx.dut_id, ctx.dut_id_source = "DUT-LIVE-01", "explicit"
        op_npz = Path(ctx.temp) / "op_copy.npz"
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        np.savez(op_npz,
                 v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                 vm_mean=np.full((4, 4), 1050.0), v1_noise=np.full((4, 4), 5.0),
                 meta_json=np.array(json.dumps(meta, sort_keys=True)))

        validated = {}
        validate = common._validate_arrays

        def record_arrays(*args, **kwargs):
            arrays, reason = validate(*args, **kwargs)
            validated.update(arrays)
            return arrays, reason

        with patch.object(common, "_validate_arrays", side_effect=record_arrays):
            maps, status = common.load_operating_point(
                ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
                keys=("v1_mean", "v2_mean"), cache_path=op_npz)
        self.assertIsNotNone(maps, status)
        self.assertIs(maps["v1_mean"], validated["v1_mean"])
        self.assertIs(maps["v2_mean"], validated["v2_mean"])
        self.assertTrue(maps["v1_mean"].flags.writeable,
                        "保持 NumPy 默认可写性，不强制只读")
        self.assertEqual(maps["v1_mean"].dtype, np.float64)
        self.assertTrue(maps["v1_mean"].flags.c_contiguous)
        # The archive handle is already closed here: the arrays must still be valid.
        self.assertEqual(float(maps["v1_mean"][0, 0]), 1000.0)
        self.assertEqual(int(np.count_nonzero(maps["v2_mean"] - maps["v1_mean"])), 16)

        again, status2 = common.load_operating_point(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            keys=("v1_mean", "v2_mean"), cache_path=op_npz)
        self.assertTrue(status2["accepted"])
        self.assertIs(again["v1_mean"], maps["v1_mean"])
        np.testing.assert_array_equal(again["v1_mean"], maps["v1_mean"])
        np.testing.assert_array_equal(again["v2_mean"], maps["v2_mean"])


    def test_dp100_serial_identity_contract_is_validated_at_config_time(self):
        """Explicit ``driver_id='dp100'`` must carry a printable ASCII serial (bridge contract)."""
        from config_loader import normalize_station_config

        base = {
            "schemav": 1,
            "roles": {"detector_power": {"device": "dp100_main", "channel": 1},
                      "cooler_power": {"device": "cooler_supply", "channel": 1}},
            "steps": ["timing"], "settings": {"integration_us": 1000, "frame_hz": 50},
        }

        def device(serial, path="drv/ir_dp100_bridge.dll", driver_id="dp100"):
            config = {"dll_path": "ATK-DP100DLL(x64).dll"}
            if serial is not None:
                config["serial"] = serial
            identity = {"driver_id": driver_id} if driver_id is not None else {}
            return {"driver": "external-power", "connection": {
                "type": "external", "driver_path": path, "driver_config": config, **identity}}

        def normalize(first, **aliases):
            cooler = {"driver": "udp6730", "connection": {"type": "serial", "port": "COM9"}}
            devices = {"dp100_main": first, "cooler_supply": cooler, **aliases}
            return normalize_station_config({**base, "devices": devices})

        good = normalize(device("1427A905"))
        self.assertEqual(good["devices"]["dp100_main"]["connection"]["driver_config"]["serial"],
                         "1427A905")

        for bad in (None, "", 123, "1427 905", "1427\t905", "序列号", "1427A905\n", "\x7f"):
            with self.subTest(serial=bad):
                with self.assertRaisesRegex(ValueError, r"dp100_main\.connection\.driver_config\.serial"):
                    normalize(device(bad))

        with self.assertRaisesRegex(ValueError, "物理端点冲突"):
            normalize(device("1427A905"),
                      dp100_copy=device("1427a905", path="other/ir_dp100_bridge.dll"))

        separate = normalize(device("1427A905"),
                             dp100_other=device("1427A906", path="other/ir_dp100_bridge.dll"))
        self.assertEqual(set(separate["devices"]), {"dp100_main", "dp100_other", "cooler_supply"})

        for driver_id in (None, "vendor-example"):
            with self.subTest(driver_id=driver_id):
                generic = normalize(device(None, path="vendor_generic.dll", driver_id=driver_id))
                conn = generic["devices"]["dp100_main"]["connection"]
                self.assertNotIn("serial", conn["driver_config"])

    def test_retest_is_refused_by_the_same_preflight_as_a_formal_run(self):
        """F06 red probes: live+replay and live without an authoritative DUT must be refused by the
        retest entry exactly like the formal entry -- zero hardware, zero shared-state write."""
        point = common.RestartPoint(purpose_id="p01", step_name="capture", reason="重测",
                                    blackbody_c=20.0, gpol_v=1.1,
                                    integration_us=800, frame_hz=50)

        cases = {
            "live_replay": ("live", {"replay": True}),
            "live_no_dut": ("live", {"replay": False}),
        }
        for name, (target, flags) in cases.items():
            with self.subTest(case=name):
                provider = RecordingProvider()
                ctx = _context(self, provider=provider, target=target,
                               replay=flags["replay"])
                ctx.state.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.json"
                before = ctx.state.snapshot()
                with self.assertRaises((common.BlackbodyPreflightError, common.DutIdentityError)):
                    common.retest_purpose(ctx, "p01", "室温测试", lambda _c: {"status": "ok"}, point)
                self.assertEqual(provider.captures, 0, f"{name}: 不得采集")
                self.assertEqual(ctx.station.output_order, [], f"{name}: 不得上下电")
                self.assertEqual([c for c in provider.calls
                                  if c[0] in ("set_blackbody", "set_gpol", "apply_timing",
                                              "initialize")], [],
                                 f"{name}: 不得重放硬件前置条件")
                self.assertFalse(Path(ctx.state.path).exists(), f"{name}: 不得写共享状态")
                self.assertEqual(ctx.state.snapshot(), before)

    def test_successful_retest_publishes_the_restart_with_the_state_commit(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        point = common.RestartPoint(purpose_id="p02", step_name="capture", reason="保电重测",
                                    blackbody_c=20.0, gpol_v=1.1,
                                    integration_us=800, frame_hz=50)
        summary = common.retest_purpose(
            ctx, "p02", "关断测试",
            lambda _c: {"status": "ok", "state_commit": {"patch": {"Tint0": 4321},
                                                         "record": {"purpose": "p02"}}},
            point, retest_of="p02#9")
        state = json.loads(Path(ctx.state.path).read_text(encoding="utf-8"))
        self.assertEqual(state["Tint0"], 4321, "run_fn 的候选必须保留")
        self.assertEqual(state["retest_of"], "p02#9")
        self.assertEqual(state["last_restart"]["applied"], ["blackbody", "gpol", "timing"])
        self.assertEqual(state["published"]["p02"]["retest_of"], "p02#9")
        self.assertIn("restart_point", summary)

    def test_offline_retest_never_replays_hardware_preconditions(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)

        # The verdict comes from preflight (recompute classification), not from a hand-set flag:
        # ``purpose_preflight`` refreshes it on every call.
        real_preflight = common.purpose_preflight

        def offline_verdict(current, purpose_id):
            current.offline_analysis = True
            current.offline_analysis_status = {"ok": True, "reason": "validated_archive"}
            return current.offline_analysis_status

        with patch.object(common, "purpose_preflight", side_effect=offline_verdict):
            summary = common.retest_purpose(ctx, "p02", "关断测试", lambda _c: {"status": "ok"},
                                            common.RestartPoint(
                                                purpose_id="p02", step_name="capture",
                                                reason="离线重算", blackbody_c=20.0, gpol_v=1.1,
                                                integration_us=800, frame_hz=50))

        actions = [entry["action"] for entry in summary["power_cycle_audit"]]
        self.assertIn("restart_skipped_offline", actions)
        self.assertNotIn("restart_blackbody_set", actions)
        self.assertNotIn("restart_gpol", actions)
        self.assertNotIn("restart_timing", actions)
        self.assertNotIn("safe_on", actions)
        self.assertEqual([c for c in provider.calls
                          if c[0] in ("set_blackbody", "set_gpol", "apply_timing", "initialize")], [],
                         "离线重测不得重放硬件前置条件")

    def test_failure_still_records_the_restart_traceability(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        with self.assertRaisesRegex(RuntimeError, "purpose body failed"):
            self._run(ctx, raise_inside=True)
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p01")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["restart_point"]["step_name"], "capture")
        self.assertEqual(saved["retest_of"], "p01#7")
        self.assertEqual(saved["restart_applied"][-1]["action"], "timing")
        # F06: the failed retest keeps its trace in the attempt and publishes no shared state.
        self.assertFalse(Path(ctx.state.path).exists(),
                         "失败重测不得写 state.json（审计只入 attempt）")

    def test_half_declared_timing_is_rejected_before_any_write(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        with self.assertRaisesRegex(ValueError, "integration_us 与 frame_hz"):
            common.RestartPoint(purpose_id="p01", step_name="capture", reason="r",
                                integration_us=1000, gpol_v=1.5)
        with self.assertRaisesRegex(ValueError, "integration_us 与 frame_hz"):
            common.apply_restart_point(ctx, {"purpose_id": "p01", "step_name": "capture",
                                             "reason": "r", "integration_us": 1000})
        self.assertEqual(provider.calls, [])
        self.assertEqual(ctx.audit, [])

    def test_purpose_id_mismatch_is_refused(self):
        ctx = _context(self, provider=RecordingProvider())
        point = common.RestartPoint(purpose_id="p03", step_name="capture", reason="r")
        with self.assertRaisesRegex(ValueError, "不一致"):
            common.retest_purpose(ctx, "p01", "室温测试", lambda current: {}, point)

    def test_unstable_blackbody_blocks_the_retest_capture(self):
        class UnstableProvider(RecordingProvider):
            def read_blackbody(self, ctx):
                return {"actual_c": 21.5, "setpoint_c": 20.0, "stable": False}

        provider = UnstableProvider()
        ctx = _context(self, provider=provider)
        point = common.RestartPoint(purpose_id="p01", step_name="capture", reason="r", blackbody_c=20.0)
        ctx.config["blackbody_settle_timeout_s"] = 0.05
        with self.assertRaises((TimeoutError, RuntimeError)):
            common.retest_purpose(ctx, "p01", "室温测试", lambda current: {"measured": True}, point)
        self.assertEqual(provider.captures, 0)
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p01")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["restart_point"]["blackbody_c"], 20.0)
        self.assertEqual(saved["restart_applied"], [])


class ManualReview(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _summary(self, *, purpose_id="p01", name="summary.json", extra=None):
        path = self.temp / purpose_id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"meta": {"purpose_id": purpose_id, "title": "室温测试"}, "status": "ok",
                   "curves": [{"integration_us": 1000, "mean_dn": 1200.0}]}
        payload.update(extra or {})
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def test_verdict_is_written_and_history_accumulates(self):
        path = self._summary()
        first = common.record_manual_review(path, decision="pass", operator="操作员 A",
                                            note="目视无异常")
        self.assertEqual(first["manual_review"]["decision"], "pass")
        self.assertEqual(first["manual_review"]["purpose_id"], "p01")
        self.assertIn("reviewed_utc", first["manual_review"])
        second = common.record_manual_review(path, decision="FAIL", operator="操作员 B")
        self.assertEqual(second["manual_review"]["decision"], "fail")
        self.assertIsNone(second["manual_review"]["note"])
        view = common.load_manual_review(path)
        self.assertEqual(view["manual_review"]["operator"], "操作员 B")
        self.assertEqual([item["decision"] for item in view["manual_review_history"]], ["pass", "fail"])
        measurement = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(measurement["status"], "ok")  # measurement summary untouched
        self.assertNotIn("manual_review", measurement, "复核不得回写测量 summary")
        self.assertFalse(path.with_name("summary.json.tmp").exists())

    def test_invalid_arguments_are_rejected_before_touching_the_file(self):
        path = self._summary()
        before = path.read_text(encoding="utf-8")
        for kwargs, message in [
            (dict(decision="ok", operator="A"), "decision"),
            (dict(decision="pass", operator="  "), "operator"),
            (dict(decision="pass", operator="A", note=7), "note"),
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    common.record_manual_review(path, **kwargs)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        with self.assertRaises(FileNotFoundError):
            common.record_manual_review(self.temp / "missing" / "summary.json", decision="pass",
                                        operator="A")

    def test_history_is_bounded(self):
        path = self._summary()
        for index in range(common.MANUAL_REVIEW_HISTORY_LIMIT + 5):
            common.record_manual_review(path, decision="pass", operator=f"op{index}")
        view = common.load_manual_review(path)
        self.assertEqual(len(view["manual_review_history"]), common.MANUAL_REVIEW_HISTORY_LIMIT)
        self.assertEqual(view["manual_review_history"][-1]["operator"],
                         f"op{common.MANUAL_REVIEW_HISTORY_LIMIT + 4}")


class SafetyOffInterlock(unittest.TestCase):
    """D1 P0-1: fail-closed power-off interlock for detector -> cooler ordering."""

    def test_read_failure_before_off_still_forces_output_off(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        failures = {"remaining": 1}

        def power(role):
            if failures["remaining"]:
                failures["remaining"] -= 1
                raise TimeoutError("COM3 read timeout")
            return {"enabled": False, "current": 0.0}

        ctx.power = power
        audit = []
        check = common._safe_off(ctx, "detector_power", threshold=0.01, wait_s=0.0, retries=1,
                                audit=audit)
        self.assertTrue(check["passed"])
        self.assertIn(("detector_power", False), station.output_order)
        read_before = [entry for entry in audit if entry["action"] == "read_before_off"]
        self.assertEqual(len(read_before), 1)
        self.assertFalse(read_before[0]["ok"])
        self.assertIn("COM3 read timeout", read_before[0]["detail"])
        self.assertEqual([entry["ok"] for entry in audit if entry["action"] == "safe_off"], [True])

    def test_residual_current_with_output_disabled_still_issues_output_off(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        readings = iter([{"enabled": False, "current": 0.4}])

        def power(role):
            return next(readings, {"enabled": False, "current": 0.0})

        ctx.power = power
        audit = []
        check = common._safe_off(ctx, "detector_power", threshold=0.01, wait_s=0.0, retries=1,
                                audit=audit)
        self.assertTrue(check["passed"])
        self.assertIn(("detector_power", False), station.output_order)

    def test_detector_off_failure_blocks_cooler_off_and_records_audit(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station

        def power(role):
            if role == "detector_power":
                raise TimeoutError("detector supply read timeout")
            return {"enabled": False, "current": 0.0}

        ctx.power = power
        with self.assertRaisesRegex(RuntimeError, "detector_power"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertNotIn(("cooler_power", False), station.output_order)
        self.assertFalse([entry for entry in station.output_order
                          if entry == ("cooler_power", False)])
        blocked = [entry for entry in ctx.audit if entry["action"] == "safe_off_blocked"]
        self.assertTrue(blocked)
        self.assertEqual(blocked[0]["role"], "cooler_power")
        self.assertEqual(blocked[0]["detail"],
                         "detector_power 断电校验失败，保持 cooler_power 运行")
        self.assertFalse(blocked[0]["ok"])
        self.assertFalse([entry for entry in ctx.audit
                          if entry["action"] == "safe_off" and entry["role"] == "cooler_power"])


class TimingSingleWrite(unittest.TestCase):
    """D1 P1-2: provider owns the timing write; no duplicated bench().apply()."""

    @staticmethod
    def _spy(ctx):
        applied = []
        ctx.station.bench().apply = (
            lambda frames, _progress, device_id, _device_cfg: applied.append((device_id, list(frames)))
        )
        return applied

    def test_sim_provider_without_server_never_writes_the_bench(self):
        provider = common.SimProvider(use_server=False)
        ctx = _context(self, provider=provider)
        applied = self._spy(ctx)
        result = ctx.apply_timing(1000, 50, settings={"empty_us": 500})
        self.assertIsNone(result)
        self.assertEqual(applied, [])
        self.assertEqual((provider.integration_us, provider.frame_hz), (1000, 50))

    def test_live_provider_writes_timing_exactly_once_with_declared_empty_us(self):
        ctx = _context(self, provider=common.LiveProvider())
        applied = self._spy(ctx)
        ctx.apply_timing(1000, 50, settings={"empty_us": 500})
        self.assertEqual(len(applied), 1)
        device_id, frames = applied[0]
        self.assertEqual(device_id, "det")
        self.assertEqual([code for code, _payload in frames], [0x50, 0x51])
        self.assertEqual(int.from_bytes(frames[1][1], "little"), 500)

    def test_legacy_provider_without_settings_kwarg_is_still_supported(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        applied = self._spy(ctx)
        ctx.apply_timing(1000, 50)
        self.assertIn(("apply_timing", 1000, 50), provider.calls)
        self.assertEqual(applied, [])

    def test_legacy_provider_without_settings_kwarg_rejects_declared_overrides(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        applied = self._spy(ctx)
        with self.assertRaisesRegex(TypeError, "does not accept settings overrides"):
            ctx.apply_timing(1000, 50, settings={"empty_us": 500})
        self.assertEqual(provider.calls, [])
        self.assertEqual(applied, [])

    def test_restart_point_empty_us_survives_live_capture(self):
        ctx = _context(self, provider=common.LiveProvider())
        ctx.profile_data = {
            "schema_version": 1,
            "detector": "TEST",
            "voltage_config": {
                "fine": [3.6, 3.3, 5.0, 3.3],
                "normal": [1.5, 1.5, 1.5, 3.3],
                "bias": [2.75, 1.0, 3.3, 3.6, 0, 0, 0, 0, 2.0, 1.92, 1.92],
            },
            "config_data": {
                "command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
                "fields": [{"id": "size", "start_bit": 3, "bit_length": 2, "value": "11"}],
            },
        }
        bench = ctx.station.bench()
        applied = []
        bench.apply = lambda frames, _progress, device_id, _device_cfg: applied.append(
            (device_id, list(frames)))
        bench.set_detector_gpol = lambda device_id, device_cfg, gpol_v: None
        pixels = np.zeros((2, 2, 2), dtype=np.uint16)
        mean_map = np.zeros((2, 2), dtype=np.float64)
        noise_map = np.zeros((2, 2), dtype=np.float64)
        bench.capture_with_maps = lambda count, discard, sample_std=0, keep=True: (
            pixels if keep else None, [], mean_map, noise_map, (0.0, 0.0), 1)
        point = common.RestartPoint(purpose_id="p01", step_name="capture", reason="r",
                                    integration_us=1200, frame_hz=50,
                                    settings={"empty_us": 500})

        def run(current):
            result = current.capture(integration_us=1200, frame_hz=50, gpol_v=1.5)
            return {"measured": True, "mean_dn": result.mean_dn}

        summary = common.retest_purpose(ctx, "p01", "室温测试", run, point)
        self.assertEqual(summary["status"], "ok")
        empty_values = [int.from_bytes(frames[1][1], "little") for _device, frames in applied
                        if [code for code, _payload in frames] == [0x50, 0x51]]
        self.assertEqual(empty_values.count(500), 2,
                         "restart timing + capture timing must both keep empty_us=500")
        self.assertEqual(empty_values[-2:], [500, 500])


class StrictPowerOff(unittest.TestCase):
    """D1 review: one strict predicate; missing/negative/non-finite currents never pass."""

    def test_evaluate_power_off_rejects_missing_and_invalid_currents(self):
        threshold = 0.01
        for reading in ({"enabled": False, "current": None},
                        {"enabled": False, "current": float("-inf")},
                        {"enabled": False, "current": float("nan")},
                        {"enabled": False},
                        {"enabled": True, "current": 0.0},
                        {"current": 0.0},
                        {"enabled": False, "current": True},
                        {"enabled": False, "current": "0.0"}):
            with self.subTest(reading=reading):
                result = common.evaluate_power_off(reading, threshold)
                self.assertFalse(result["passed"])
                self.assertEqual(result["phase"], "off")
                self.assertIn("reason", result)
                self.assertIsNone(result["current_a"])
        self.assertFalse(common.evaluate_power_off(
            {"enabled": False, "current": -0.3}, threshold)["passed"])
        self.assertFalse(common.evaluate_power_off(
            {"enabled": False, "current": 0.3}, threshold)["passed"])

    def test_evaluate_power_off_reasons_are_distinguishable(self):
        threshold = 0.01
        self.assertEqual(common.evaluate_power_off({"enabled": True, "current": 0.0}, threshold)["reason"],
                         "enabled_output")
        self.assertEqual(common.evaluate_power_off({"current": 0.0}, threshold)["reason"],
                         "missing_or_enabled_output")
        self.assertEqual(common.evaluate_power_off({"enabled": False}, threshold)["reason"],
                         "invalid_current")
        self.assertEqual(common.evaluate_power_off(
            {"enabled": False, "current": 0.3}, threshold)["reason"],
            "residual_current_exceeded")
        self.assertTrue(common.evaluate_power_off(
            {"enabled": False, "current": 0.009}, threshold)["passed"])
        ok = common.evaluate_power_off({"enabled": False, "current": 0.009}, threshold)
        self.assertTrue(ok["passed"])
        self.assertIsNone(ok["reason"])
        self.assertAlmostEqual(ok["current_a"], 0.009)
        self.assertEqual(ok["threshold_a"], threshold)
        with self.assertRaises(ValueError):
            common.evaluate_power_off({"enabled": False, "current": 0.0}, float("nan"))

    def test_safe_off_retries_after_ambiguous_off_command(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        station.states["detector_power"].update(enabled=True, voltage=12.0, current=0.25)
        real_output = station.output
        calls = []

        def output(role, enabled):
            calls.append((role, enabled))
            if len(calls) == 1:
                raise TimeoutError("COM5 write timeout")
            return real_output(role, enabled)

        station.output = output
        audit = []
        check = common._safe_off(ctx, "detector_power", threshold=0.01, wait_s=0.0, retries=1,
                                audit=audit)
        self.assertTrue(check["passed"])
        self.assertEqual(calls, [("detector_power", False), ("detector_power", False)])
        cmd = [entry for entry in audit if entry["action"] == "safe_off_cmd"]
        self.assertEqual(len(cmd), 1)
        self.assertFalse(cmd[0]["ok"])
        self.assertIn("COM5 write timeout", cmd[0]["detail"])

    def test_body_error_is_preserved_when_cleanup_also_fails(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        phase = {"value": "setup"}

        def power(role):
            if phase["value"] == "cleanup" and role == "detector_power":
                raise TimeoutError("detector read timeout during cleanup")
            return dict(station.states[role])

        ctx.power = power

        def body():
            phase["value"] = "cleanup"
            raise RuntimeError("body boom")

        with self.assertRaisesRegex(RuntimeError, "body boom"):
            common.run_with_power_cycle(ctx, body)
        self.assertIsNotNone(ctx.cleanup_error)
        self.assertIn("detector_power", ctx.cleanup_error)
        self.assertTrue([entry for entry in ctx.audit if entry["action"] == "safe_off_blocked"])

    def test_failed_cooler_off_after_ok_body_fails_the_run(self):
        ctx, station = self._cooler_off_that_never_drops()
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertIsNotNone(ctx.cleanup_error)
        self.assertIn("cooler_power", ctx.cleanup_error)
        self.assertTrue([entry for entry in ctx.audit
                         if entry["action"] == "safe_off" and entry["role"] == "cooler_power"
                         and not entry["ok"]])

    def test_clean_body_with_a_failed_safe_off_carries_the_cleanup_error(self):
        ctx, _station = self._cooler_off_that_never_drops()
        with self.assertRaisesRegex(RuntimeError, "cooler_power") as raised:
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertIsNotNone(ctx.cleanup_error)
        self.assertEqual(raised.exception.cleanup_error, ctx.cleanup_error,
                         "body 成功但安全断电失败时，抛出的异常必须携带 cleanup_error")

    def test_clean_body_with_a_failed_safe_off_surfaces_through_the_suite(self):
        import purposes.run_all_purposes as run_all

        ctx, _station = self._cooler_off_that_never_drops()
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "suite"

        class StubModule:
            def main(self, _argv):
                return common.execute_purpose("p02", "关断测试",
                                              lambda _current: {"status": "ok"}, ctx)

        with patch.object(run_all, "purpose_module", side_effect=lambda _pid: StubModule()):
            with self.assertRaisesRegex(RuntimeError, "cooler_power") as raised:
                run_all.main(["--only", "01,02", "--out-dir", str(out)], cancel_event=None)
        self.assertIsNotNone(raised.exception.cleanup_error,
                             "re-raise 必须保留 cleanup_error")
        self.assertIn("cooler_power", raised.exception.cleanup_error)
        saved = json.loads((out / "suite_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["purposes"][0]["status"], "error")
        self.assertEqual(saved["purposes"][0]["cleanup_error"], raised.exception.cleanup_error)

    def test_ordinary_body_error_keeps_the_cleanup_error(self):
        ctx, _station = self._cooler_off_that_never_drops()

        def body():
            raise RuntimeError("purpose body boom")

        with self.assertRaisesRegex(RuntimeError, "purpose body boom") as raised:
            common.run_with_power_cycle(ctx, body)
        self.assertIsNotNone(ctx.cleanup_error)
        self.assertEqual(raised.exception.cleanup_error, ctx.cleanup_error)
        self.assertIn("cooler_power", raised.exception.cleanup_error)

    def test_execute_purpose_records_cleanup_error_for_an_ordinary_body_error(self):
        ctx, _station = self._cooler_off_that_never_drops()

        def body(_current):
            raise RuntimeError("purpose body boom")

        with self.assertRaisesRegex(RuntimeError, "purpose body boom"):
            common.execute_purpose("p02", "关断测试", body, ctx)
        summary = ctx.last_summary
        self.assertEqual(summary["status"], "error")
        self.assertIn("cooler_power", summary["cleanup_error"])
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p02")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["cleanup_error"], summary["cleanup_error"])

    def test_execute_purpose_marks_cleanup_failure_as_error(self):
        ctx, _station = self._cooler_off_that_never_drops()
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            common.execute_purpose("p01", "室温测试", lambda current: {"status": "ok"}, ctx)
        summary = ctx.last_summary
        self.assertEqual(summary["status"], "error")
        self.assertIn("cleanup_error", summary)
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p01")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["cleanup_error"], summary["cleanup_error"])

    def _cooler_off_that_never_drops(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        real_output = station.output

        def output(role, enabled):
            if role == "cooler_power" and not enabled:
                # OFF command acknowledged but the supply never actually drops.
                return {role: dict(station.states[role])}
            return real_output(role, enabled)

        station.output = output
        return ctx, station


class StationRoutedLiveProvider(unittest.TestCase):
    """Phase D2: the live provider must never bypass the unified ``Station`` hardware methods."""

    def test_live_provider_routes_every_hardware_action_through_station(self):
        provider = common.LiveProvider()
        ctx = _context(self, provider=provider)
        calls = []

        def capture_measurement(frames, discard, sample_std=0, keep_pixels=True):
            calls.append(("capture_measurement", int(frames), int(discard), int(sample_std),
                          bool(keep_pixels)))
            return (None if not keep_pixels else np.zeros((int(frames), 2, 2), np.uint16),
                    [], np.zeros((2, 2)), np.zeros((2, 2)), (0.0, 0.0), 1)

        station = ctx.station
        station.initialize_detector = (
            lambda steps, settings, profile_data, acknowledge_uncertain=False, log_fn=None,
            cancel_event=None, dut_id=None:
            calls.append(("initialize_detector", list(steps), cancel_event)))
        station.set_gpol = (
            lambda gpol_v, cancel_event=None: calls.append(("set_gpol", float(gpol_v), cancel_event)))
        station.apply_timing = (
            lambda settings, profile_data, log_fn=None, cancel_event=None:
            calls.append(("apply_timing", dict(settings), cancel_event)))
        station.capture_measurement = capture_measurement

        ctx.initialize()
        ctx.set_gpol(1.5)
        ctx.apply_timing(1200, 50, settings={"empty_us": 400})
        result = ctx.capture(integration_us=1200, frame_hz=50, gpol_v=1.5, frames=2, discard=0,
                             keep=False)

        names = [call[0] for call in calls]
        self.assertEqual(names, ["initialize_detector", "set_gpol", "apply_timing", "set_gpol",
                                 "apply_timing", "capture_measurement"])
        self.assertEqual(calls[0][1], list(ctx.steps))
        self.assertEqual(calls[0][2], ctx.cancel_event)
        self.assertEqual(calls[1], ("set_gpol", 1.5, ctx.cancel_event))
        self.assertEqual(calls[2][1]["empty_us"], 400)
        self.assertEqual(calls[2][2], ctx.cancel_event)
        self.assertEqual(calls[-1], ("capture_measurement", 2, 0, common.CAPTURE_SAMPLE_STD, False))
        self.assertIsNone(result.pixels)


class Cancellation(unittest.TestCase):
    """Phase D2: operator cancellation is prompt but never skips a strict safe power-off."""

    def test_wait_blackbody_stops_at_once_when_cancelled(self):
        ctx = _context(self, provider=RecordingProvider())
        event = threading.Event()
        ctx.cancel_event = event
        event.set()
        started = time.monotonic()
        with self.assertRaises(common.PurposeCancelledError):
            ctx.wait_blackbody(20.0, timeout_s=30.0, interval_s=5.0)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_wait_dmm_stable_stops_at_once_when_cancelled(self):
        class DmmProvider(RecordingProvider):
            def read_dmm(self, _ctx):
                return 1.080

        ctx = _context(self, provider=DmmProvider())
        event = threading.Event()
        ctx.cancel_event = event
        event.set()
        started = time.monotonic()
        with self.assertRaises(common.PurposeCancelledError):
            ctx.wait_dmm_stable(timeout_s=30.0, interval_s=5.0)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_cancel_mid_body_still_runs_the_strict_safe_power_off(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        event = threading.Event()
        ctx.cancel_event = event

        def body(current):
            event.set()
            current.check_cancel()
            raise AssertionError("cancellation must raise before returning")

        with self.assertRaises(common.PurposeCancelledError):
            common.execute_purpose("p02", "关断测试", body, ctx)
        summary = ctx.last_summary
        self.assertEqual(summary["status"], "cancelled")
        self.assertTrue(summary.get("cancelled"))
        audit = summary["power_cycle_audit"]
        off_roles = [entry["role"] for entry in audit if entry["action"] == "safe_off" and entry["ok"]]
        self.assertEqual(off_roles[-2:], ["detector_power", "cooler_power"])
        self.assertEqual(station.output_order[-2:],
                         [("detector_power", False), ("cooler_power", False)])
        self.assertFalse(station.states["detector_power"]["enabled"])
        self.assertFalse(station.states["cooler_power"]["enabled"])
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p02")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "cancelled")
        self.assertTrue(saved["cancelled"])
        self.assertIn("PurposeCancelledError", saved["error"])

    def test_cancel_escalates_to_error_when_the_safe_off_fails(self):
        ctx = _context(self, provider=RecordingProvider())
        real_output = ctx.station.output

        def output(role, enabled):
            if role == "cooler_power" and not enabled:
                return {role: dict(ctx.station.states[role])}  # acknowledged but never drops
            return real_output(role, enabled)

        ctx.station.output = output
        event = threading.Event()
        ctx.cancel_event = event

        def body(current):
            event.set()
            current.check_cancel()

        # Cleanup failure ALWAYS outranks the cancellation: a loud, non-cancel RuntimeError.
        with self.assertRaisesRegex(RuntimeError, "安全断电失败") as raised:
            common.execute_purpose("p02", "关断测试", body, ctx)
        self.assertNotIsInstance(raised.exception, common.PurposeCancelledError)
        self.assertIn("cooler_power", raised.exception.cleanup_error)
        summary = ctx.last_summary
        self.assertEqual(summary["status"], "error")
        self.assertTrue(summary["cancelled"])
        self.assertIn("cleanup_error", summary)
        self.assertIn("cooler_power", summary["cleanup_error"])
        saved = json.loads((lambda d: (common.latest_summary_path(d) if common.latest_summary_path(d).is_file()
                     else sorted((Path(d) / "attempts").glob("attempt_*/summary.json"))[-1])
             )(ctx.out_dir("p02")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertTrue(saved["cancelled"])
        self.assertIn("cleanup_error", saved)

    def test_build_context_and_run_purpose_propagate_the_cancel_event(self):
        ctx = _context(self, provider=RecordingProvider())
        event = threading.Event()
        captured = {}

        def fake_build(argv=None, **kwargs):
            captured.update(kwargs)
            return ctx

        with patch.object(common, "build_context", side_effect=fake_build):
            with common.cancel_scope(event):
                summary = common.run_purpose("p02", "关断测试",
                                             lambda _current: {"status": "ok"},
                                             ["--target", "sim-fpa"])
        self.assertIs(captured["cancel_event"], event)
        self.assertEqual(summary["status"], "ok")

        direct = common.build_context(["--target", "sim-fpa"], station=ctx.station,
                                      provider=RecordingProvider(), cancel_event=event)
        self.assertIs(direct.cancel_event, event)


class SuiteCancellation(unittest.TestCase):
    """Phase D2: ``run_all_purposes`` stops cleanly between purposes on cancellation."""

    def _suite(self, case, stub, cancel_event):
        import purposes.run_all_purposes as run_all

        temp = Path(case.enterContext(tempfile.TemporaryDirectory()))
        out = temp / "suite"
        with patch.object(run_all, "purpose_module", side_effect=stub):
            suite = run_all.main(["--only", "01,02,03", "--out-dir", str(out),
                                  "--state-file", str(temp / "state.json")],
                                 cancel_event=cancel_event)
        return suite, out

    def test_cancellation_stops_between_purposes_and_writes_the_suite_summary(self):
        started = []
        cancel_event = threading.Event()

        class StubModule:
            def __init__(self, purpose_id):
                self.purpose_id = purpose_id

            def main(self, _argv):
                started.append(self.purpose_id)
                cancel_event.set()  # operator pressed cancel during the first purpose
                return {"status": "ok", "_artifacts_dir": str(self.purpose_id)}

        suite, out = self._suite(self, lambda pid: StubModule(pid), cancel_event)
        self.assertEqual(started, ["p01"])
        self.assertEqual(suite["status"], "cancelled")
        self.assertTrue(suite["meta"]["cancelled"])
        self.assertEqual([item["purpose_id"] for item in suite["purposes"]], ["p01"])
        saved = json.loads((out / "suite_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "cancelled")
        self.assertTrue(saved["meta"]["cancelled"])

    def test_a_cancelled_purpose_is_recorded_and_ends_the_suite(self):
        started = []
        cancel_event = threading.Event()

        class StubModule:
            def __init__(self, purpose_id):
                self.purpose_id = purpose_id

            def main(self, _argv):
                started.append(self.purpose_id)
                raise common.PurposeCancelledError("操作员已取消当前目的")

        suite, out = self._suite(self, lambda pid: StubModule(pid), cancel_event)
        self.assertEqual(started, ["p01"])
        self.assertEqual(suite["status"], "cancelled")
        self.assertEqual([item["status"] for item in suite["purposes"]], ["cancelled"])
        saved = json.loads((out / "suite_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["purposes"][0]["status"], "cancelled")

    def test_an_already_cancelled_suite_runs_nothing(self):
        started = []
        cancel_event = threading.Event()
        cancel_event.set()

        def stub(purpose_id):
            started.append(purpose_id)
            return None

        suite, out = self._suite(self, stub, cancel_event)
        self.assertEqual(started, [])
        self.assertEqual(suite["status"], "cancelled")
        self.assertEqual(suite["purposes"], [])
        self.assertTrue((out / "suite_report.md").is_file())


class ZeroCopyProviderCapture(unittest.TestCase):
    """Phase D2: ``keep=False`` captures never materialise the full frame batch."""

    def test_sim_provider_keep_false_returns_no_pixels(self):
        if not SDK_READY:
            self.skipTest(f"SDK library pair not found: {SDK_BIN_DIR}")
        provider = common.SimProvider(SDK_BIN_DIR)
        try:
            result = provider.capture(None, integration_us=1000, frame_hz=50, gpol_v=1.0,
                                      frames=2, discard=0, keep=False)
            self.assertIsNone(result.pixels)
            self.assertEqual(result.frames, 2)
            self.assertGreater(result.mean_dn, 0.0)
            kept = provider.capture(None, integration_us=1000, frame_hz=50, gpol_v=1.0,
                                    frames=2, discard=0, keep=True)
            self.assertIsNotNone(kept.pixels)
            self.assertEqual(kept.pixels.shape[0], 2)
        finally:
            provider.close()




class PreActionCancellation(unittest.TestCase):
    """Codex Major #3 / Minor #2: no rail is energized and no register is written after a cancel."""

    def test_pre_cancelled_run_never_energizes_a_rail(self):
        ctx = _context(self, provider=RecordingProvider(), argv_extra=("--power-wait-s", "0"))
        event = threading.Event()
        event.set()
        ctx.cancel_event = event
        ctx.config["detector_boot_wait_sec"] = 0
        with self.assertRaises(common.PurposeCancelledError):
            common.execute_purpose("p02", "关断测试", lambda _current: {"status": "ok"}, ctx)
        self.assertEqual(ctx.station.output_order, [], "取消后不得下发任何 ON/OFF 命令")
        self.assertEqual([entry for entry in ctx.audit if entry["action"] == "safe_on"], [])
        summary = ctx.last_summary
        self.assertEqual(summary["status"], "cancelled")
        # The finally block still ran the strict (non-cancellable) safe-off and closed the link.
        self.assertIn("close_detector", [entry["action"] for entry in summary["power_cycle_audit"]])

    def test_cancel_before_gpol_and_capture_blocks_the_write(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        event = threading.Event()
        ctx.cancel_event = event
        event.set()
        for action in (lambda: ctx.set_gpol(1.2),
                       lambda: ctx.apply_timing(1000, 50),
                       lambda: ctx.capture(integration_us=1000, frame_hz=50, gpol_v=1.0),
                       lambda: ctx.initialize()):
            with self.subTest(action=action):
                with self.assertRaises(common.PurposeCancelledError):
                    action()
        self.assertEqual(provider.calls, [])

    def test_wait_blackbody_checks_cancel_after_the_read(self):
        ctx = _context(self, provider=RecordingProvider())
        event = threading.Event()
        ctx.cancel_event = event
        provider = ctx.provider
        reads = {"count": 0}

        def read_blackbody(_ctx):
            reads["count"] += 1
            event.set()  # operator presses cancel while the read is in flight
            return {"actual_c": 20.0, "setpoint_c": 20.0, "stable": True}

        provider.read_blackbody = read_blackbody
        with self.assertRaises(common.PurposeCancelledError):
            ctx.wait_blackbody(20.0, timeout_s=5.0, interval_s=0.0)
        self.assertEqual(reads["count"], 1, "读后必须立刻检查取消而不是给出稳定判定")

    def test_wait_dmm_checks_cancel_after_the_read(self):
        class DmmProvider(RecordingProvider):
            def read_dmm(self, _ctx):
                return 1.080

        ctx = _context(self, provider=DmmProvider())
        event = threading.Event()
        ctx.cancel_event = event
        reads = {"count": 0}
        provider = ctx.provider

        def read_dmm(_ctx):
            reads["count"] += 1
            event.set()
            return 1.080

        provider.read_dmm = read_dmm
        with self.assertRaises(common.PurposeCancelledError):
            ctx.wait_dmm_stable(timeout_s=5.0, interval_s=0.0)
        self.assertEqual(reads["count"], 1)

    def test_p02_boot_wait_is_cancellable(self):
        class DmmProvider(RecordingProvider):
            def read_dmm(self, _ctx):
                return 1.080

        from purposes import purpose_module

        module = purpose_module("p02")
        ctx = _context(self, provider=DmmProvider())
        _power_on(ctx.station)
        ctx.config["detector_boot_wait_sec"] = 30.0
        event = threading.Event()
        ctx.cancel_event = event
        station = ctx.station
        real_output = station.output

        def output(role, enabled):
            result = real_output(role, enabled)
            if role == "detector_power" and enabled:
                event.set()  # cancel arrives right after the detector rail is energized
            return result

        station.output = output
        started = time.monotonic()
        with self.assertRaises(common.PurposeCancelledError):
            module.run(ctx)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, f"p02 启动等待必须可取消，实际耗时 {elapsed:.2f}s")
        self.assertIn(("detector_power", True), station.output_order)


class ReusePowerMatrix(unittest.TestCase):
    """Codex Major #4: the reuse flag matrix and mode-appropriate ON evidence."""

    def test_reuse_with_power_off_only_is_rejected_before_any_hardware_action(self):
        ctx = _context(self, provider=RecordingProvider())
        with self.assertRaisesRegex(ValueError, "互斥"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"},
                                        reuse_power_state=True, power_off_only=True)
        self.assertEqual(ctx.station.output_order, [])
        self.assertEqual(ctx.station.detector_close_count, 0)
        self.assertEqual(ctx.audit, [])

    def test_reuse_with_skipped_detector_verifies_only_the_cooler_and_skips_initialize(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        _power_on(ctx.station)
        summary = common.execute_purpose("p02", "关断测试", lambda _current: {"status": "ok"}, ctx,
                                         reuse_power_state=True, skip_detector_on_initially=True)
        self.assertEqual(summary["status"], "ok")
        self.assertNotIn("initialize", provider.actions())
        verified = [entry["role"] for entry in summary["power_cycle_audit"]
                    if entry["action"] == "verify_reuse_power"]
        self.assertEqual(verified, ["cooler_power"])
        self.assertEqual(ctx.station.output_order, [])

    def test_reuse_requires_every_needed_rail_to_exist(self):
        ctx = _context(self, provider=RecordingProvider())
        _power_on(ctx.station)
        del ctx.config["roles"]["detector_power"]
        with self.assertRaisesRegex(RuntimeError, "缺少该角色"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"}, reuse_power_state=True)
        self.assertEqual(ctx.station.output_order, [])

    def test_reuse_accepts_fresh_manual_attestation_and_rejects_a_stale_one(self):
        class ManualStation(FakeStation):
            def __init__(self, config, bench):
                super().__init__(config, bench)
                self.fresh = True
                self.last_reading = {"enabled": True, "current": 0.05,
                                     "set_voltage": 12.0, "set_current": 1.5,
                                     "voltage": 12.0}

            def _role_mode(self, role):
                return "manual" if role == "cooler_power" else "managed"

            def supply(self, role):
                if role == "cooler_power":
                    return SimpleNamespace(observation=SimpleNamespace(
                        source="manual", last_reading=self.last_reading,
                        is_fresh=lambda: self.fresh))
                return super().supply(role)

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(temp / "replay"),
                       "camera": "FX3"})
        config = make_config(temp, profile)
        config["roles"]["cooler_power"] = {"device": None, "mode": "manual"}
        config["roles"]["detector_power"]["mode"] = "managed"
        station = ManualStation(config, bench)
        self.addCleanup(station.close)
        _power_on(station)
        ctx = common.build_context(["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
                                    "--out-dir", str(temp / "out"),
                                    "--sdk-dir", str(SDK_BIN_DIR)],
                                   station=station, provider=RecordingProvider(),
                                   log=lambda _m: None)
        ctx.cancel_event = None

        summary = common.run_with_power_cycle(
            ctx, lambda: {"status": "ok"}, reuse_power_state=True,
            skip_detector_on_initially=True)
        self.assertEqual(summary["status"], "ok")
        self.assertTrue([entry for entry in ctx.audit
                         if entry["action"] == "verify_reuse_power" and entry["ok"]])

        station.fresh = False
        ctx.audit.clear()
        with self.assertRaisesRegex(RuntimeError, "人工供电确认"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"}, reuse_power_state=True,
                                        skip_detector_on_initially=True)

        station.fresh = True
        station.last_reading = {"enabled": False, "current": 0.0}
        with self.assertRaisesRegex(RuntimeError, "人工供电确认"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"}, reuse_power_state=True,
                                        skip_detector_on_initially=True)


class PurposeCompletionCommit(unittest.TestCase):
    """APP-C: a purpose only archives ``ok`` after the atomic success commitment."""

    def test_accepted_stop_before_body_return_is_cancelled_with_ordered_shutdown(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        _power_on(station)
        station.output_order.clear()

        def body(current):
            # The operator's stop is accepted *inside* the body, just before it returns.
            self.assertTrue(current.station.request_stop())
            return {"status": "ok"}

        with self.assertRaises(common.PurposeCancelledError):
            common.execute_purpose("p02", "关断测试", body, ctx)

        # Ordered shutdown still runs (detector first, then cooler) and there is no cleanup error.
        self.assertEqual([role for role, _on in station.output_order][-2:],
                         ["detector_power", "cooler_power"])
        self.assertIsNone(ctx.cleanup_error)
        last = json.loads((Path(ctx.last_summary["_artifacts_dir"]) / "summary.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(last["status"], "cancelled")
        self.assertFalse(last["meta"]["counts_as_live_measurement"])
        self.assertIsNone(station.execution_state()["owner"])

    def test_stop_arriving_after_the_commit_is_refused(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        _power_on(station)
        accepted = {}

        real_action = station.power_off_action

        def power_off_action(role, **kwargs):
            # The final safe-off runs after the body's success was committed (phase=teardown):
            # a stop arriving here must be refused.
            owner = station.execution_state()["owner"]
            if owner is not None and owner["phase"] == "teardown":
                accepted.setdefault("late", station.request_stop())
            return real_action(role, **kwargs)

        station.power_off_action = power_off_action
        summary = common.execute_purpose("p02", "关断测试", lambda _c: {"status": "ok"}, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertIs(accepted.get("late"), False,
                      "结果已承诺后，安全收尾期间到达的 stop 必须返回 False")




class DetectorLinkCloseUncertain(unittest.TestCase):
    """``IR_CloseDevice`` = IO_ERROR means the physical state is unknown: fail closed."""

    def _ctx(self):
        import bench as bench_module
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

        class UncertainLinkStation(FakeStation):
            def close_detector_connections(self):
                self.detector_close_count += 1
                raise bench_module.DeviceCloseError(
                    "det", status=bench_module.CLOSE_DEVICE_IO_ERROR, evicted=True,
                    text="driver close failed")

        profile = temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(temp / "replay"),
                       "camera": "FX3"})
        station = UncertainLinkStation(make_config(temp, profile), bench)
        self.addCleanup(station.close)
        ctx = common.build_context(
            ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
             "--out-dir", str(temp / "out"), "--sdk-dir", str(SDK_BIN_DIR)],
            station=station, provider=RecordingProvider(), log=lambda _m: None)
        _power_on(station)
        return ctx, station

    def test_io_error_never_counts_as_detector_off_and_keeps_the_cooler(self):
        ctx, station = self._ctx()
        station.output_order.clear()
        audit = []
        with self.assertRaisesRegex(RuntimeError, "关断未通过电流门槛"):
            common._safe_off(ctx, "detector_power", threshold=0.01, wait_s=0.0, retries=0,
                             audit=audit)
        blocked = [entry for entry in audit if entry["action"] == "safe_off_cmd"]
        self.assertTrue(blocked, "关闭链路 IO_ERROR 必须记入审计")
        self.assertIn("status=6", blocked[0]["detail"])
        self.assertNotIn(("cooler_power", False), station.output_order)
        self.assertTrue(station.states["detector_power"]["enabled"],
                        "关闭失败不得当成功（不得假定探测器已断电）")

    def test_run_cycle_keeps_the_cooler_and_reports_the_cleanup_error(self):
        ctx, station = self._ctx()
        station.output_order.clear()
        with self.assertRaises(RuntimeError) as raised:
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"})
        self.assertNotIn(("cooler_power", False), station.output_order,
                         "探测器链路关闭状态未知时不得关断制冷机")
        self.assertTrue(station.states["cooler_power"]["enabled"])
        self.assertTrue(getattr(raised.exception, "cleanup_error", None))
        self.assertIn("detector_power", raised.exception.cleanup_error)





class CacheIdentityContract(unittest.TestCase):
    """APP-D: the operating-point cache is bound to DUT / source / temperature / evidence set."""

    def _config(self, tmp):
        profile = Path(tmp) / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = make_config(tmp, profile)
        config["sdk_dir"] = str(SDK_BIN_DIR)
        return config

    def _fake_ctx(self, tmp, *, target, configure=None, provider=None):
        config = self._config(tmp)
        if configure is not None:
            configure(config)
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(Path(tmp) / "replay"),
                       "camera": "FX3"})
        station = FakeStation(config, bench)
        self.addCleanup(station.close)
        argv = ["--target", target, "--fast", "--power-wait-s", "0", "--dut-id", "DUT-TEST-001",
                "--out-dir", str(Path(tmp) / "out"), "--sdk-dir", str(SDK_BIN_DIR)]
        ctx = common.build_context(argv, station=station,
                                   provider=provider or RecordingProvider(),
                                   log=lambda _m: None)
        self.addCleanup(common.stop_sim_blackbody)
        return ctx, station

    def _meta(self, ctx, **overrides):
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        for key, value in overrides.items():
            if value is _MISSING:
                meta.pop(key, None)
            else:
                meta[key] = value
        return meta

    def _seed(self, ctx, path, *, meta=None, **overrides):
        meta = meta if meta is not None else self._meta(ctx, **overrides)
        np.savez(path,
                 v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                 vm_mean=np.full((4, 4), 1050.0), v1_noise=np.full((4, 4), 5.0),
                 meta_json=np.array(json.dumps(meta, sort_keys=True)))
        return path

    def _validate(self, ctx, path, *, purpose_id="p10"):
        return common.validate_operating_point_cache(
            ctx, purpose_id=purpose_id, integration_us=1000, frame_hz=25, gpol_v=1.0,
            keys=("v1_mean", "v2_mean", "vm_mean", "v1_noise"),
            expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
            expected_geometry=ctx.expected_geometry(), cache_path=str(path))


    def _recontext(self, ctx, *, dut_id, suffix="other"):
        """Same bench/provider, a different explicit DUT registration (formal argv entry)."""
        argv = ["--target", ctx.options.target, "--fast", "--power-wait-s", "0",
                "--out-dir", str(Path(ctx.options.out_dir) / suffix),
                "--state-file", str(Path(ctx.options.out_dir) / f"{suffix}_state.json"),
                "--sdk-dir", str(SDK_BIN_DIR)]
        if dut_id is not None:
            argv += ["--dut-id", dut_id]
        return common.build_context(argv, station=ctx.station, provider=ctx.provider,
                                    log=lambda _m: None)

    def test_valid_cache_is_accepted_without_any_hardware_io(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz")
        station.output_order.clear()
        maps, status = self._validate(ctx, path)
        self.assertIsNotNone(maps)
        self.assertTrue(status["accepted"])
        self.assertEqual(station.output_order, [], "离线校验不得产生任何电源动作")
        self.assertEqual(station.detector_close_count, 0)
        self.assertEqual(station.stop_requests, 0)
        self.assertIsNone(getattr(station, "sdk", None), "不得创建/打开 SDK 句柄")

    def test_same_model_dut_swap_is_rejected(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz")
        swapped = self._recontext(ctx, dut_id="DUT-OTHER-002")
        self.assertEqual(swapped.dut_id, "DUT-OTHER-002")
        maps, status = self._validate(swapped, path)
        self.assertIsNone(maps)
        self.assertIn("dut_id", status["cache_rejected_reason"])

    def test_unregistered_current_dut_is_rejected(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz")
        anonymous = self._recontext(ctx, dut_id=None)  # no explicit registration, fresh state
        self.assertIsNone(anonymous.dut_id)
        maps, status = self._validate(anonymous, path)
        self.assertIsNone(maps)
        self.assertIn("未登记 DUT", status["cache_rejected_reason"])

    def test_cross_source_cache_is_rejected(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        for override in ({"acquisition_source": "hil"}, {"blackbody_source": "simulated"},
                         {"statistics_mode": "sample"}):
            with self.subTest(override=override):
                path = self._seed(ctx, Path(temp) / f"op_{list(override)[0]}.npz", **override)
                maps, status = self._validate(ctx, path)
                self.assertIsNone(maps, f"{override} 必须拒绝")
                self.assertIn(list(override)[0], status["cache_rejected_reason"])

    def test_cross_temperature_actuals_are_rejected(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz",
                          blackbody_actual_c={"v1": 25.0, "v2": 35.0, "vm": 27.5})
        maps, status = self._validate(ctx, path)
        self.assertIsNone(maps)
        self.assertIn("blackbody_actual_c.v1", status["cache_rejected_reason"])

    def test_legacy_record_without_identity_evidence_is_invalidated(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz", **{
            "dut_id": _MISSING, "dut_model": _MISSING, "acquisition_source": _MISSING,
            "blackbody_actual_c": _MISSING, "blackbody_source": _MISSING,
            "statistics_mode": _MISSING, "sample_std": _MISSING,
        })
        maps, status = self._validate(ctx, path)
        self.assertIsNone(maps)
        reason = status["cache_rejected_reason"]
        for key in ("dut_id", "acquisition_source", "blackbody_actual_c", "statistics_mode"):
            self.assertIn(key, reason)

    def test_geometry_mismatch_is_rejected_when_the_bench_declares_it(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        ctx.config["geometry"] = [512, 640]
        path = self._seed(ctx, Path(temp) / "op.npz", geometry=[4, 4])
        maps, status = self._validate(ctx, path)
        self.assertIsNone(maps)
        self.assertIn("geometry", status["cache_rejected_reason"])

    def test_live_capture_cannot_write_a_cache_without_dut_and_actuals(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        anonymous = self._recontext(ctx, dut_id=None)  # no explicit registration, fresh state
        self.assertIsNone(anonymous.dut_id)
        with self.assertRaisesRegex(RuntimeError, "被测样件"):
            common.build_operating_point_meta(
                anonymous, integration_us=1000, frame_hz=25, gpol_v=1.0,
                blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C)
        with self.assertRaisesRegex(RuntimeError, "blackbody_actual_c"):
            common.build_operating_point_meta(ctx, integration_us=1000, frame_hz=25, gpol_v=1.0)

    def test_geometry_is_required_and_must_match_the_actual_arrays(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="live")
        good = self._seed(ctx, Path(temp) / "op_ok.npz")  # geometry [4, 4]
        for purpose_id in ("p08", "p10"):
            maps, status = self._validate(ctx, good, purpose_id=purpose_id)
            self.assertIsNotNone(maps, purpose_id)

        # (a) missing geometry evidence -> every entry rejects it.
        missing = self._seed(ctx, Path(temp) / "op_nogeo.npz", geometry=_MISSING)
        for purpose_id in ("p08", "p10"):
            with self.subTest(case="missing", purpose=purpose_id):
                maps, status = self._validate(ctx, missing, purpose_id=purpose_id)
                self.assertIsNone(maps)
                self.assertIn("geometry", status["cache_rejected_reason"])

        # (b) meta claims a geometry the arrays do not have -> rejected (meta alone is no evidence).
        lying = self._seed(ctx, Path(temp) / "op_lie.npz", geometry=[512, 640])
        for purpose_id in ("p08", "p10"):
            with self.subTest(case="meta-vs-arrays", purpose=purpose_id):
                maps, status = self._validate(ctx, lying, purpose_id=purpose_id)
                self.assertIsNone(maps)
                self.assertIn("geometry", status["cache_rejected_reason"])

        # (c) explicit bench target 512x640 must reject a 4x4 cache.
        ctx.config["geometry"] = [512, 640]
        maps, status = self._validate(ctx, good)
        self.assertIsNone(maps)
        self.assertIn("geometry", status["cache_rejected_reason"])

        # (d) an *invalid* explicit bench geometry is a config error, never a silent "no target".
        ctx.config["geometry"] = [0, 640]
        with self.assertRaisesRegex(ValueError, "geometry"):
            ctx.expected_geometry()
        with self.assertRaisesRegex(ValueError, "geometry"):
            common.purpose_preflight(ctx, "p10")

    def test_geometry_entry_points_reject_three_ways(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        good = self._seed(ctx, Path(temp) / "op_ok.npz")
        ctx.state.set("op_npz", str(good))
        ctx.state.set("Tint0", 1000)
        ctx.state.set("Gpol0", 1.0)
        ctx.state.set("op_measurement_id", None)
        # P11 frames cache uses the same validator; a lying geometry is rejected there too.
        frames_meta = self._meta(ctx, geometry=[512, 640])
        frames_npz = Path(temp) / "frames.npz"
        np.savez(frames_npz, frames=np.zeros((4, 4, 4), dtype=np.uint16),
                 meta_json=np.array(json.dumps(frames_meta, sort_keys=True)))
        ctx.state.set("v1_frames_npz", str(frames_npz))
        ctx.state.set("op_measurement_id", frames_meta["measurement_id"])
        maps, status = common.validate_operating_point_cache(
            ctx, purpose_id="p11", integration_us=1000, frame_hz=25, gpol_v=1.0,
            keys=("frames",), ndim=3, cache_path=str(frames_npz),
            expected_dtypes={"frames": np.dtype(np.uint16)},
            expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
            expected_geometry=ctx.expected_geometry())
        self.assertIsNone(maps)
        self.assertIn("geometry", status["cache_rejected_reason"])
        self.assertEqual(station.output_order, [])


    # ---------------------------------------------------------------- APP-D1: P08 offline contract

    def test_p08_is_analysis_and_exposes_the_shared_preflight(self):
        from purposes import BLACKBODY_DEPENDENCY, purpose_module
        self.assertEqual(BLACKBODY_DEPENDENCY["p08"], "analysis",
                         "P08 与 P10/P11 共用离线判据（有效证据才离线）")
        self.assertTrue(callable(getattr(purpose_module("p08"), "preflight", None)))

    def test_p08_valid_cache_runs_offline_without_power_cycle(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz", meta=self._meta(ctx, geometry=[4, 4]))
        ctx.state.set("op_npz", str(path))
        ctx.state.set("Tint0", 1000)
        ctx.state.set("Gpol0", 1.0)
        provider = ctx.provider
        station.output_order.clear()
        provider.calls.clear()

        self.assertTrue(common.purpose_preflight(ctx, "p08")["ok"])
        self.assertTrue(ctx.offline_analysis)
        summary = common.execute_purpose("p08", "KB 校正 2", purpose_module("p08").run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["source"], "state_npz", "有效缓存必须离线复算")
        self.assertEqual(summary["meta"]["measurement_class"], "analysis")
        self.assertEqual(station.output_order, [], "离线复算不得上下电")
        actions = provider.actions()
        self.assertNotIn("set_blackbody", actions)
        self.assertNotIn("capture", actions)

    def test_p08_bad_cache_is_refused_before_any_hardware_action(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def configure(config):
            config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
            config["devices"]["bb_real"] = {"driver": "pcn7-lt", "source": "real"}

        ctx, station = self._fake_ctx(temp, target="live", configure=configure)
        old_cache = str(temp / "previous_kb.npz")
        ctx.state.commit(
            {"dut_id": "DUT-TEST-001", "Tint0": 1000, "op_npz": str(temp / "missing.npz"),
             "kb_npz": old_cache},
            purpose_id="p08", record={"attempt_id": "attempt_001"},
        )
        state_path = ctx.state.path
        state_before = state_path.read_bytes()
        provider = ctx.provider
        provider.calls.clear()
        argv = ["--target", "live", "--dut-id", "DUT-TEST-001",
                "--out-dir", str(temp / "out"), "--state-file", str(state_path),
                "--sdk-dir", str(SDK_BIN_DIR)]
        with self.assertRaisesRegex(common.BlackbodyPreflightError, "allow-live-recapture"):
            common.run_purpose("p08", "KB 校正 2", purpose_module("p08").run, argv,
                               station=station, provider=provider, log=lambda _message: None)
        self.assertEqual(station.output_order, [])
        self.assertEqual(provider.calls, [])
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertFalse((temp / "out" / "p08" / "attempts").exists())

    def test_p08_explicit_recapture_authorisation_uses_the_live_path(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

        # The live capture path needs two distinct temperature maps (V1/V2).
        class TwoMapProvider(RecordingProvider):
            def capture(self, ctx, *, integration_us, frame_hz, gpol_v, frames, discard, keep=False):
                self.captures += 1
                self.calls.append(("capture", int(integration_us), int(frame_hz), float(gpol_v)))
                temperature = getattr(self, "blackbody_c", 20.0)
                value = 1000.0 if temperature <= 20.0 else 1100.0
                mean = np.full((4, 4), value)
                return common.CaptureResult(
                    integration_us=int(integration_us), frame_hz=int(frame_hz),
                    gpol_v=float(gpol_v), frames=int(frames), mean_dn=value,
                    temporal_noise_dn=1.0, spatial_rms_dn=1.0, min_dn=0.0, max_dn=2000.0,
                    saturated_fraction=0.0, mean_map=mean,
                    noise_map=np.full((4, 4), 0.5), pixels=None, started_mono_ns=0)

        provider = TwoMapProvider()
        config = self._config(temp)
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(Path(temp) / "replay"),
                       "camera": "FX3"})
        station = FakeStation(config, bench)
        self.addCleanup(station.close)
        ctx = common.build_context(
            ["--target", "live", "--power-wait-s", "0", "--allow-live-recapture",
             "--dut-id", "DUT-TEST-001",
             "--out-dir", str(Path(temp) / "out"), "--sdk-dir", str(SDK_BIN_DIR)],
            station=station, provider=provider, log=lambda _m: None)
        ctx.state.set("Tint0", 1000)
        ctx.state.set("Gpol0", 1.0)
        ctx.state.set("op_npz", str(Path(temp) / "missing.npz"))
        ctx.config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
        ctx.config["devices"]["bb_real"] = {"driver": "pcn7-lt", "source": "real"}

        self.assertIsNone(common.purpose_preflight(ctx, "p08"), "显式授权才允许现场补采")
        self.assertFalse(ctx.offline_analysis)
        summary = common.execute_purpose("p08", "KB 校正 2", purpose_module("p08").run, ctx)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["source"], "live_capture")
        self.assertEqual(provider.captures, 2, "显式授权时仍走原有 V1/V2 现场采集")
        self.assertIn("set_blackbody", provider.actions())

    def test_p08_offline_classification_survives_evidence_loss_without_recapture(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        ctx.state.set("Tint0", 1000)
        ctx.state.set("Gpol0", 1.0)
        ctx.state.set("op_npz", str(Path(temp) / "gone.npz"))
        ctx.offline_analysis = True
        provider = ctx.provider
        provider.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "拒绝现场补采"):
            purpose_module("p08").run(ctx)
        self.assertEqual(station.output_order, [])
        self.assertEqual(provider.calls, [])

    def test_p08_p10_share_the_same_rejection(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        path = self._seed(ctx, Path(temp) / "op.npz")
        swapped = self._recontext(ctx, dut_id="DUT-OTHER-002")
        swapped.state.set("op_npz", str(path))
        swapped.state.set("Tint0", 1000)
        p08_maps, p08_status = self._validate(swapped, path, purpose_id="p08")
        p10_maps, p10_status = self._validate(swapped, path, purpose_id="p10")
        self.assertIsNone(p08_maps)
        self.assertIsNone(p10_maps)
        self.assertEqual(p08_status["cache_rejected_reason"], p10_status["cache_rejected_reason"],
                         "P08 与 P10 必须共用同一失效判据")
        self.assertIn("dut_id", p10_status["cache_rejected_reason"])
        with self.assertRaises(common.BlackbodyPreflightError):
            common.purpose_preflight(swapped, "p10")
        self.assertEqual(station.output_order, [], "不得因坏缓存接触硬件")



class DutRegistration(unittest.TestCase):
    """APP-D2: register the current DUT through the formal entries; stale state never wins."""

    def _ctx(self, temp, *, argv_extra=(), seed_state=None, target="live", configure=None):
        profile = Path(temp) / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = make_config(temp, profile)
        if configure is not None:
            configure(config)
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(Path(temp) / "replay"),
                       "camera": "FX3"})
        station = FakeStation(config, bench)
        self.addCleanup(station.close)
        state_file = Path(temp) / "state.json"
        if seed_state:
            state_file.write_text(json.dumps(seed_state), encoding="utf-8")
        # ``FORMAL`` in ``argv_extra`` asks for a formal (non-fast) recapture run: fast is
        # diagnostic-only and is refused for an authorised on-site re-capture.
        fast_flag = [] if "FORMAL" in argv_extra else ["--fast"]
        extra = [item for item in argv_extra if item != "FORMAL"]
        argv = ["--target", target, *fast_flag, "--power-wait-s", "0",
                "--out-dir", str(Path(temp) / "out"), "--state-file", str(state_file),
                "--sdk-dir", str(SDK_BIN_DIR), *extra]
        ctx = common.build_context(argv, station=station, provider=RecordingProvider(),
                                   log=lambda _m: None)
        self.addCleanup(common.stop_sim_blackbody)
        return ctx, station


    def _seed(self, ctx, path, *, geometry=(4, 4)):
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=list(geometry))
        np.savez(path,
                 v1_mean=np.full(geometry, 1000.0), v2_mean=np.full(geometry, 1100.0),
                 vm_mean=np.full(geometry, 1050.0), v1_noise=np.full(geometry, 5.0),
                 meta_json=np.array(json.dumps(meta, sort_keys=True)))
        return path

    def test_explicit_registration_overrides_stale_state_and_is_recorded(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._ctx(temp, argv_extra=("--dut-id", "DUT-NEW-002"),
                                  seed_state={"dut_id": "DUT-OLD-001"})
        self.assertEqual(ctx.dut_id, "DUT-NEW-002", "本次登记必须覆盖旧 state")
        self.assertEqual(ctx.dut_id_source, "explicit")
        self.assertEqual(ctx.dut_state_pending["dut_id"], "DUT-NEW-002",
                         "身份变更暂存，随合法提交发布（拒绝时零写）")
        self.assertEqual(ctx.state.get("dut_id"), "DUT-OLD-001",
                         "暂存阶段不得提前改写共享状态")
        self.assertEqual(ctx.dut_state_conflict["previous"], "DUT-OLD-001")
        summary = common.execute_purpose("p13", "停机", purpose_module("p13").run, ctx,
                                         power_off_only=True)
        meta = summary["meta"]
        self.assertEqual(meta["dut_id"], "DUT-NEW-002")
        self.assertEqual(meta["dut_id_source"], "explicit")
        self.assertEqual(meta["dut_state_conflict"]["previous"], "DUT-OLD-001")

    def test_state_is_only_a_fallback_for_offline_analysis(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._ctx(temp, seed_state={"dut_id": "DUT-STATE-003"})
        self.assertEqual(ctx.dut_id, "DUT-STATE-003")
        self.assertEqual(ctx.dut_id_source, "state")

    def test_bench_identity_outranks_the_persisted_state(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._ctx(temp, seed_state={"dut_id": "DUT-OLD-001"})
        ctx.config["dut_id"] = "DUT-BENCH-004"
        resolved = ctx._resolve_dut_identity()
        self.assertEqual(resolved, ("DUT-BENCH-004", "config"))

    def test_suite_and_single_purpose_argv_carry_the_registration(self):
        try:
            import gui
        except ModuleNotFoundError as error:
            if error.name != "PySide6":
                raise
            self.skipTest("gui.py needs PySide6; the argv builder itself is Qt-free")
        import purposes.run_all_purposes as run_all
        kind, argv = gui.build_purpose_argv(["p01"], target="live", dut_id="DUT-X9")
        self.assertEqual(kind, "purpose")
        self.assertIn("--dut-id", argv)
        self.assertEqual(argv[argv.index("--dut-id") + 1], "DUT-X9")
        kind, argv = gui.build_purpose_argv(["p01", "p02"], dut_id="DUT-X9")
        self.assertEqual(kind, "suite")
        self.assertEqual(argv[-2:], ["--only", "01,02"])
        self.assertIn("--dut-id", argv)
        parsed = run_all.parse_args(["--only", "01", "--dut-id", "DUT-X9"])
        self.assertEqual(parsed.dut_id, "DUT-X9")



    def test_state_only_identity_never_authorises_a_live_capture(self):
        """Persisted state selects historical evidence only -- never a live/HIL capture."""
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._ctx(temp, seed_state={"dut_id": "OLD-DUT"})
        self.assertEqual((ctx.dut_id, ctx.dut_id_source), ("OLD-DUT", "state"))
        self.assertFalse(ctx.dut_identity_is_authoritative())
        provider = ctx.provider
        provider.calls.clear()

        with self.assertRaisesRegex(common.DutIdentityError, "持久 state|未登记"):
            common.purpose_preflight(ctx, "p07")
        recapture, recapture_station = self._ctx(
            Path(self.enterContext(tempfile.TemporaryDirectory())),
            argv_extra=("--allow-live-recapture", "FORMAL"),
            seed_state={"dut_id": "OLD-DUT"})
        for purpose_id in ("p08", "p10", "p11"):
            with self.subTest(purpose=purpose_id):
                with self.assertRaisesRegex(common.DutIdentityError, "持久 state|未登记"):
                    common.purpose_preflight(recapture, purpose_id)
        self.assertEqual(recapture_station.output_order, [], "显式补采也必须先过身份门禁")
        self.assertEqual(station.output_order, [], "拒绝必须发生在任何硬件动作之前")
        self.assertEqual(provider.calls, [], "不得触发黑体/采集")
        self.assertEqual(station.detector_close_count, 0)

        # The final defensive guard also refuses to stamp a reusable cache with the stale label.
        with self.assertRaisesRegex(RuntimeError, "持久 state|被测样件"):
            common.build_operating_point_meta(
                ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
                blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])

    def test_state_only_identity_still_selects_historical_offline_evidence(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The archive was produced earlier under an explicit registration of OLD-DUT; the current
        # offline analysis only has the persisted state label.
        writer, _writer_station = self._ctx(temp, argv_extra=("--dut-id", "OLD-DUT"))
        path = self._seed(writer, Path(temp) / "op.npz")
        ctx, station = self._ctx(temp, seed_state={"dut_id": "OLD-DUT"})
        ctx.state.set("op_npz", str(path))
        ctx.state.set("Tint0", 1000)
        ctx.state.set("Gpol0", 1.0)
        station.output_order.clear()
        self.assertTrue(common.purpose_preflight(ctx, "p10")["ok"],
                        "历史离线证据仍可按 state 身份复算")
        self.assertTrue(ctx.offline_analysis)
        summary = common.execute_purpose("p10", "国军标计算", lambda _c: {"status": "ok"}, ctx)
        self.assertEqual(summary["meta"]["measurement_class"], "analysis")
        self.assertEqual(station.output_order, [], "离线复算不得上下电")

    def test_registered_live_capture_writes_an_authoritative_cache(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._ctx(
            temp, argv_extra=("--dut-id", "NEW-DUT-9"), seed_state={"dut_id": "OLD-DUT"},
            configure=lambda config: config["roles"].__setitem__(
                "blackbody", {"device": None, "mode": "manual"}))
        self.assertTrue(ctx.dut_identity_is_authoritative())
        self.assertIsNone(common.purpose_preflight(ctx, "p07"))
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        self.assertEqual(meta["dut_id"], "NEW-DUT-9")
        self.assertEqual(meta["dut_id_source"], "explicit")

    def test_maintenance_shutdown_is_not_blocked_by_a_state_only_identity(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._ctx(temp, seed_state={"dut_id": "OLD-DUT"})
        self.assertIsNone(common.purpose_preflight(ctx, "p13"))

    def test_sim_fpa_never_inherits_a_real_persisted_identity(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._ctx(temp, target="sim-fpa", seed_state={"dut_id": "OLD-DUT"})
        self.assertEqual((ctx.dut_id, ctx.dut_id_source), ("sim-fpa", "simulation"))
        self.assertEqual(ctx.state.get("dut_id"), "OLD-DUT",
                         "虚拟目标不得改写真实 state 身份")


class StationOwnership(unittest.TestCase):
    """Codex Blocker #1 / Major #2: an injected Station is never closed by the purpose engine."""

    def test_run_purpose_never_closes_an_injected_station(self):
        ctx = _context(self, provider=RecordingProvider())
        _power_on(ctx.station)
        self.assertFalse(ctx.owns_station)
        closed = []
        ctx.station.close = lambda: closed.append("closed")
        with patch.object(common, "build_context", side_effect=lambda *a, **k: ctx):
            summary = common.run_purpose("p02", "关断测试", lambda _current: {"status": "ok"},
                                         ["--target", "sim-fpa", "--power-wait-s", "0"])
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(closed, [], "注入的权威 Station 不得被目的引擎关闭")

    def test_run_purpose_closes_a_station_it_owns(self):
        ctx = _context(self, provider=RecordingProvider())
        _power_on(ctx.station)
        ctx.owns_station = True
        closed = []
        ctx.station.close = lambda: closed.append("closed")
        with patch.object(common, "build_context", side_effect=lambda *a, **k: ctx):
            common.run_purpose("p02", "关断测试", lambda _current: {"status": "ok"},
                               ["--target", "sim-fpa", "--power-wait-s", "0"])
        self.assertEqual(closed, ["closed"])

    def test_build_context_reuses_the_scoped_station(self):
        ctx = _context(self, provider=RecordingProvider())
        with common.station_scope(ctx.station):
            scoped = common.build_context(["--target", "live"], provider=RecordingProvider(),
                                          log=lambda _m: None)
        self.assertIs(scoped.station, ctx.station)
        self.assertFalse(scoped.owns_station)
        self.assertIs(common.current_station(), None)


class SuiteEscalation(unittest.TestCase):
    """Codex Blocker #2: a failed safe-off outranks cancellation and always surfaces loudly."""

    def test_cancelled_child_cleanup_failure_marks_the_suite_as_error(self):
        import purposes.run_all_purposes as run_all

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        out = temp / "suite"

        class StubModule:
            def main(self, _argv):
                exc = common.PurposeCancelledError("操作员已取消当前目的")
                exc.cleanup_error = "RuntimeError: cooler_power 关断未通过电流门槛"
                exc.summary = {"status": "error", "cleanup_error": exc.cleanup_error}
                raise exc

        with patch.object(run_all, "purpose_module", side_effect=lambda _pid: StubModule()):
            with self.assertRaises(common.PurposeCancelledError) as raised:
                run_all.main(["--only", "01,02", "--out-dir", str(out)],
                             cancel_event=threading.Event())
        self.assertTrue(raised.exception.cleanup_error)
        saved = json.loads((out / "suite_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error", "安全断电失败绝不能记成 cancelled")
        self.assertEqual(saved["purposes"][0]["status"], "error")
        self.assertIn("cooler_power", saved["purposes"][0]["error"])
        self.assertFalse(saved["meta"]["cancelled"])

    def test_ordinary_child_error_with_a_failed_safe_off_records_cleanup_error(self):
        import purposes.run_all_purposes as run_all

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        out = temp / "suite"
        cleanup_error = "RuntimeError: cooler_power 关断未通过电流门槛"

        class StubModule:
            def main(self, _argv):
                exc = RuntimeError("purpose body boom")
                exc.cleanup_error = cleanup_error
                raise exc

        with patch.object(run_all, "purpose_module", side_effect=lambda _pid: StubModule()):
            with self.assertRaisesRegex(RuntimeError, "purpose body boom") as raised:
                run_all.main(["--only", "01,02", "--out-dir", str(out)], cancel_event=None)
        self.assertEqual(raised.exception.cleanup_error, cleanup_error,
                         "重抛异常必须保留 cleanup_error")
        saved = json.loads((out / "suite_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["purposes"][0]["status"], "error")
        self.assertEqual(saved["purposes"][0]["cleanup_error"], cleanup_error)
        self.assertEqual(len(saved["purposes"]), 1, "失败后必须停止套件")

    def test_non_cancel_child_failure_is_recorded_and_reraised(self):
        import purposes.run_all_purposes as run_all

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        out = temp / "suite"

        class StubModule:
            def main(self, _argv):
                raise RuntimeError("cooler_power 关断未通过电流门槛")

        with patch.object(run_all, "purpose_module", side_effect=lambda _pid: StubModule()):
            with self.assertRaisesRegex(RuntimeError, "cooler_power"):
                run_all.main(["--only", "01,02", "--out-dir", str(out)], cancel_event=None)
        saved = json.loads((out / "suite_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["purposes"][0]["status"], "error")
        self.assertIn("cooler_power", saved["purposes"][0]["error"])
        self.assertEqual(len(saved["purposes"]), 1, "失败后必须停止套件")



class BlackbodyContract(unittest.TestCase):
    """No implicit simulation: ``live`` needs a real/manual blackbody; HIL is an explicit target."""

    def _config(self, tmp):
        profile = Path(tmp) / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = make_config(tmp, profile)
        config["sdk_dir"] = str(SDK_BIN_DIR)
        return config

    def _fake_ctx(self, tmp, *, target, configure=None, provider=None):
        config = self._config(tmp)
        if configure is not None:
            configure(config)
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(Path(tmp) / "replay"),
                       "camera": "FX3"})
        station = FakeStation(config, bench)
        self.addCleanup(station.close)
        argv = ["--target", target, "--fast", "--power-wait-s", "0", "--dut-id", "DUT-TEST-001",
                "--out-dir", str(Path(tmp) / "out"), "--sdk-dir", str(SDK_BIN_DIR)]
        ctx = common.build_context(argv, station=station,
                                   provider=provider or RecordingProvider(),
                                   log=lambda _m: None)
        self.addCleanup(common.stop_sim_blackbody)
        return ctx, station

    def test_live_without_blackbody_is_refused_before_any_write(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(providers, "start_sim_blackbody",
                          side_effect=AssertionError("live 不得启动仿真黑体")):
            ctx, station = self._fake_ctx(temp, target="live")
        self.assertIsNone(ctx._bb_fallback, "live 目标不得隐式创建仿真黑体")
        with self.assertRaisesRegex(common.BlackbodyPreflightError, "黑体"):
            common.purpose_preflight(ctx, "p01")
        self.assertEqual(station.output_order, [], "拒绝必须发生在任何电源/串口写之前")

    def test_live_rejects_a_configured_simulated_or_replay_blackbody(self):
        for source in ("simulated", "replay"):
            with self.subTest(source=source):
                temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

                def configure(config, source=source):
                    config["roles"]["blackbody"] = {"device": "bb_decl", "mode": "managed"}
                    config["devices"]["bb_decl"] = {"driver": "pcn7-lt", "source": source}

                ctx, station = self._fake_ctx(temp, target="live", configure=configure,
                                              provider=common.LiveProvider())
                with self.assertRaisesRegex(common.BlackbodyPreflightError, source):
                    common.purpose_preflight(ctx, "p01")
                with self.assertRaisesRegex(RuntimeError, source):
                    ctx.set_blackbody(20.0)
                self.assertEqual(station.output_order, [])

    def test_live_accepts_real_and_operator_attested_manual_blackbody(self):
        for kind in ("real", "manual"):
            with self.subTest(kind=kind):
                temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

                def configure(config, kind=kind):
                    if kind == "manual":
                        config["roles"]["blackbody"] = {"device": None, "mode": "manual"}
                        return
                    config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
                    config["devices"]["bb_real"] = {"driver": "pcn7-lt", "source": "real",
                                                    "connection": {"type": "tcp", "host": "127.0.0.1",
                                                                   "tcp_port": 2101}}

                ctx, _station = self._fake_ctx(temp, target="live", configure=configure)
                self.assertEqual(ctx.blackbody_source_label(), kind)
                self.assertIsNone(common.purpose_preflight(ctx, "p01"))
                self.assertEqual(common.measurement_class(ctx, "p01"), "live")

    def test_hil_target_uses_the_simulator_and_is_never_live(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="hil")
        self.assertTrue(ctx.simulated_blackbody_enabled)
        self.assertEqual(ctx.blackbody_source_label(), "simulated")
        self.assertIsNone(common.purpose_preflight(ctx, "p01"))
        self.assertEqual(common.measurement_class(ctx, "p01"), "hil")

    def test_shutdown_is_not_blocked_by_a_missing_blackbody(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        _power_on(station)
        module = purpose_module("p13")
        # The preflight lets maintenance through, and p13 skips the standby setpoint instead of
        # failing: the orderly detector->cooler power-off still runs.
        self.assertIsNone(common.purpose_preflight(ctx, "p13"))
        summary = common.execute_purpose("p13", module.TITLE, module.run, ctx, power_off_only=True)
        self.assertEqual(summary["status"], "ok")
        self.assertIsNone(summary["blackbody_set"])
        self.assertEqual(summary["meta"]["measurement_class"], "maintenance")
        self.assertEqual([role for role, _on in station.output_order],
                         ["detector_power", "cooler_power"], "必须仍能按顺序安全关机")

    def test_shutdown_with_a_configured_simulated_blackbody_still_shuts_down_ordered(self):
        for source in ("simulated", "replay"):
            with self.subTest(source=source):
                temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

                def configure(config, source=source):
                    config["roles"]["blackbody"] = {"device": "bb_decl", "mode": "managed"}
                    config["devices"]["bb_decl"] = {"driver": "pcn7-lt", "source": source}

                ctx, station = self._fake_ctx(temp, target="live", configure=configure)
                _power_on(station)
                self.assertEqual(ctx.blackbody_source_label(), source)
                # p01..p12 stay refused, but a safe ordered shutdown must never be blocked.
                with self.assertRaises(common.BlackbodyPreflightError):
                    common.purpose_preflight(ctx, "p01")
                self.assertIsNone(common.purpose_preflight(ctx, "p13"))
                module = purpose_module("p13")
                summary = common.execute_purpose("p13", module.TITLE, module.run, ctx,
                                                 power_off_only=True)
                self.assertEqual(summary["status"], "ok")
                self.assertIsNone(summary["blackbody_set"], "不得驱动非实时黑体")
                self.assertEqual(summary["meta"]["measurement_class"], "maintenance")
                self.assertFalse(summary["meta"]["counts_as_live_measurement"])
                self.assertEqual([role for role, _on in station.output_order],
                                 ["detector_power", "cooler_power"],
                                 "必须先关探测器、再关制冷机")

    def test_hil_summary_is_recorded_as_hil_not_live(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="hil")
        _power_on(station)
        module = purpose_module("p13")
        summary = common.execute_purpose("p13", module.TITLE, module.run, ctx, power_off_only=True)
        self.assertEqual(summary["meta"]["target"], "hil")
        self.assertEqual(summary["meta"]["measurement_class"], "hil")
        self.assertFalse(summary["meta"]["counts_as_live_measurement"])
        self.assertEqual(summary["meta"]["blackbody_source"], "simulated")
        self.assertEqual([role for role, _on in station.output_order],
                         ["detector_power", "cooler_power"], "HIL 停机同样先探测器再制冷机")
        report = (Path(summary["_artifacts_dir"]) / "report.md").read_text(encoding="utf-8")
        self.assertIn("measurement_class", report)
        self.assertIn("`hil`", report)

    def test_live_analysis_from_a_valid_archive_skips_the_power_cycle(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        ctx.state.set("Tint0", 1000)
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        op_npz = Path(temp) / "op_valid.npz"
        np.savez(op_npz,
                 v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                 vm_mean=np.full((4, 4), 1050.0), v1_noise=np.full((4, 4), 5.0),
                 meta_json=np.array(json.dumps(meta)))
        ctx.state.set("op_npz", str(op_npz))

        verdict = common.purpose_preflight(ctx, "p10")
        self.assertTrue(verdict["ok"])
        self.assertTrue(ctx.offline_analysis, "有效归档必须走纯离线复算")
        summary = common.execute_purpose("p10", "国军标计算", lambda _c: {"status": "ok"}, ctx)
        self.assertEqual(station.output_order, [], "离线复算不得上下电")
        self.assertEqual(summary["meta"]["measurement_class"], "analysis")
        self.assertFalse(summary["meta"]["counts_as_live_measurement"])
        self.assertTrue(summary["meta"]["offline_analysis"])

    @unittest.skipUnless(SDK_READY, f"SDK library pair not found: {SDK_BIN_DIR}")
    def test_p10_offline_analysis_consumes_the_validated_archive_only(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        ctx.state.set("Tint0", 1000)
        # The archive carries its own provenance; here it is built by the same ctx and then reused.
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[8, 8])
        op_npz = Path(temp) / "op_p10.npz"
        np.savez(op_npz,
                 v1_mean=np.full((8, 8), 1000.0), v2_mean=np.full((8, 8), 1200.0),
                 vm_mean=np.full((8, 8), 1100.0), v1_noise=np.full((8, 8), 5.0),
                 meta_json=np.array(json.dumps(meta)))
        ctx.state.set("op_npz", str(op_npz))

        self.assertTrue(common.purpose_preflight(ctx, "p10")["ok"])
        module = purpose_module("p10")
        result = module.run(ctx)
        self.assertEqual(result["source"], "state_npz", "不得在现场补采")
        self.assertEqual(result["cache_measurement_class"], meta["measurement_class"])
        self.assertEqual(station.output_order, [], "离线复算不得上下电")
        self.assertEqual(station.detector_close_count, 0, "离线复算不得释放/重开探测器链路")

        # Cross-source: a **live**-sourced archive must not be reused by a HIL run (and vice versa).
        hil_ctx, _hil_station = self._fake_ctx(temp, target="hil")
        hil_ctx.state.set("Tint0", 1000)
        hil_ctx.state.set("op_npz", str(op_npz))
        with self.assertRaises(common.BlackbodyPreflightError):
            common.purpose_preflight(hil_ctx, "p10")
        self.assertFalse(hil_ctx.offline_analysis, "跨来源缓存不得被当作离线复算证据")

        # A HIL-sourced archive *is* reusable by that same HIL source (no pointless power cycle).
        hil_meta = common.build_operating_point_meta(
            hil_ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        hil_npz = Path(temp) / "op_hil.npz"
        np.savez(hil_npz,
                 v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                 vm_mean=np.full((4, 4), 1050.0), v1_noise=np.full((4, 4), 5.0),
                 meta_json=np.array(json.dumps(hil_meta)))
        hil_ctx.state.set("op_npz", str(hil_npz))
        self.assertTrue(common.purpose_preflight(hil_ctx, "p10")["ok"])
        self.assertTrue(hil_ctx.offline_analysis)

    def test_live_analysis_refuses_an_invalid_archive_without_any_power_cycle(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        broken = Path(temp) / "broken_op.npz"
        np.savez(broken, v1_mean=np.zeros((4, 4)), v2_mean=np.zeros((4, 4)),
                 vm_mean=np.zeros((4, 4)), v1_noise=np.zeros((4, 4)),
                 meta_json=np.array("not-json"))

        def configure(config):
            pass

        ctx, station = self._fake_ctx(temp, target="live", configure=configure)
        ctx.state.set("op_npz", str(broken))
        ctx.state.set("Tint0", 1000)
        with self.assertRaisesRegex(common.BlackbodyPreflightError, "归档不可用"):
            common.purpose_preflight(ctx, "p10")
        self.assertFalse(getattr(ctx, "offline_analysis", False))
        self.assertEqual(station.output_order, [], "坏归档不得先上下电再报错")

    def test_replay_bench_is_refused_for_hardware_runs_but_not_for_maintenance(self):
        temp_root = [Path(self.enterContext(tempfile.TemporaryDirectory()))]

        def replay(config):
            config["raw_source"] = str(temp_root[0] / "replay")

        for target in ("live", "hil"):
            with self.subTest(target=target):
                temp_root[0] = Path(self.enterContext(tempfile.TemporaryDirectory()))
                ctx, station = self._fake_ctx(temp_root[0], target=target, configure=replay)
                with self.assertRaisesRegex(common.BlackbodyPreflightError, "raw_source"):
                    common.purpose_preflight(ctx, "p01")
                self.assertEqual(station.output_order, [], "拒绝必须发生在任何上下电之前")
        # Maintenance (shutdown) must never be blocked by a replay-only bench config.
        temp_root[0] = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp_root[0], target="live", configure=replay)
        self.assertIsNone(common.purpose_preflight(ctx, "p13"))
        _power_on(station)
        module = purpose_module("p13")
        summary = common.execute_purpose("p13", module.TITLE, module.run, ctx, power_off_only=True)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual([role for role, _on in station.output_order],
                         ["detector_power", "cooler_power"])

    def test_replay_bench_does_not_block_a_validated_offline_recompute(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(
            temp, target="live",
            configure=lambda config: config.__setitem__("raw_source", str(temp / "replay")))
        ctx.state.set("Tint0", 1000)
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        op_npz = Path(temp) / "op_replay.npz"
        np.savez(op_npz,
                 v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                 vm_mean=np.full((4, 4), 1050.0), v1_noise=np.full((4, 4), 5.0),
                 meta_json=np.array(json.dumps(meta)))
        ctx.state.set("op_npz", str(op_npz))
        self.assertTrue(common.purpose_preflight(ctx, "p10")["ok"])
        self.assertTrue(ctx.offline_analysis)
        common.execute_purpose("p10", "国军标计算", lambda _c: {"status": "ok"}, ctx)
        self.assertEqual(station.output_order, [])

    def test_live_provider_has_no_bench_escape_hatch(self):
        self.assertFalse(hasattr(common.LiveProvider, "_station_op"),
                         "LiveProvider 不得保留 getattr/Bench 旁路")
        calls = []

        class BenchOnlyStation:
            def bench(self):
                return SimpleNamespace(set_detector_gpol=lambda *a: calls.append(a))

        ctx = SimpleNamespace(station=BenchOnlyStation(), cancel_event=None)
        with self.assertRaises(AttributeError):
            common.LiveProvider().set_gpol(ctx, 1.0)
        self.assertEqual(calls, [], "缺少 Station 接口时必须显式失败，而不是静默写 Bench")

    def test_live_analysis_with_a_real_blackbody_refuses_by_default(self):
        """A real/manual blackbody is NOT authorisation for on-site re-capture."""
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        broken = Path(temp) / "broken_op2.npz"
        np.savez(broken, v1_mean=np.zeros((4, 4)), v2_mean=np.zeros((4, 4)),
                 vm_mean=np.zeros((4, 4)), v1_noise=np.zeros((4, 4)),
                 meta_json=np.array("not-json"))

        def configure(config):
            config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
            config["devices"]["bb_real"] = {"driver": "pcn7-lt", "source": "real"}

        ctx, station = self._fake_ctx(temp, target="live", configure=configure)
        ctx.state.set("op_npz", str(broken))
        with self.assertRaisesRegex(common.BlackbodyPreflightError, "allow-live-recapture"):
            common.purpose_preflight(ctx, "p10")
        self.assertFalse(ctx.offline_analysis)
        self.assertEqual(station.output_order, [], "拒绝必须发生在任何硬件动作之前")

        # Explicit test-strategy authorisation is the only way to allow on-site re-capture.
        allowed = common.build_context(
            ["--target", "live", "--power-wait-s", "0", "--allow-live-recapture",
             "--dut-id", "DUT-TEST-001",
             "--out-dir", str(Path(temp) / "out_allowed")],
            station=station, provider=RecordingProvider(), log=lambda _m: None)
        allowed.state.set("op_npz", str(broken))
        self.assertIsNone(common.purpose_preflight(allowed, "p10"))
        self.assertFalse(allowed.offline_analysis)

    # ------------------------------------------------------------------ APP-D2: geometry / offline-first

    def _purpose_entry_rejects(self, name, ctx, purpose_id):
        """Run the real preflight entry and return the rejection reason."""
        if purpose_id in ("p10", "p11"):
            with self.assertRaises(common.BlackbodyPreflightError) as raised:
                common.purpose_preflight(ctx, purpose_id)
            return str(raised.exception)
        # p08 has no analysis preflight; it consumes the shared validator directly.
        from purposes import p08_kb_nuc2
        _v1, _v2, source, status = p08_kb_nuc2._load_or_capture(ctx)
        self.assertEqual(source, "live_capture")
        return str(status.get("cache_rejected_reason"))

    def test_offline_analysis_with_a_real_blackbody_never_captures_by_default(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def configure(config):
            config["roles"]["blackbody"] = {"device": "bb_real", "mode": "managed"}
            config["devices"]["bb_real"] = {"driver": "pcn7-lt", "source": "real"}

        for purpose_id in ("p10", "p11"):
            with self.subTest(purpose=purpose_id):
                ctx, station = self._fake_ctx(
                    Path(self.enterContext(tempfile.TemporaryDirectory())),
                    target="live", configure=configure)
                ctx.state.set("Tint0", 1000)
                ctx.state.set("op_npz", str(Path(temp) / "missing.npz"))
                ctx.state.set("v1_frames_npz", str(Path(temp) / "missing_frames.npz"))
                ctx.state.set("op_measurement_id", "deadbeef")
                with self.assertRaises(common.BlackbodyPreflightError) as raised:
                    common.purpose_preflight(ctx, purpose_id)
                self.assertIn("allow-live-recapture", str(raised.exception))
                self.assertEqual(station.output_order, [], "坏证据绝不允许任何硬件动作")
                self.assertFalse(ctx.offline_analysis)

    def test_offline_classification_survives_evidence_loss_without_recapture(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp, target="live")
        ctx.state.set("Tint0", 1000)
        ctx.state.set("Gpol0", 1.0)
        # Preflight classified this run as offline (validated archive), but the evidence is gone
        # before the body runs: it must refuse instead of capturing on the spot.
        ctx.offline_analysis = True
        for module_id in ("p10", "p11"):
            with self.subTest(purpose=module_id):
                module = purpose_module(module_id)
                with self.assertRaisesRegex(RuntimeError, "拒绝现场补采"):
                    module.run(ctx)
        self.assertEqual(station.output_order, [], "离线运行不得上下电")
        self.assertEqual(station.detector_close_count, 0)

    def test_live_analysis_refuses_an_invalid_archive_without_any_power_cycle(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        broken = Path(temp) / "broken_op.npz"
        np.savez(broken, v1_mean=np.zeros((4, 4)), v2_mean=np.zeros((4, 4)),
                 vm_mean=np.zeros((4, 4)), v1_noise=np.zeros((4, 4)),
                 meta_json=np.array("not-json"))

        def configure(config):
            pass

        ctx, station = self._fake_ctx(temp, target="live", configure=configure)
        ctx.state.set("op_npz", str(broken))
        ctx.state.set("Tint0", 1000)
        with self.assertRaisesRegex(common.BlackbodyPreflightError, "归档不可用"):
            common.purpose_preflight(ctx, "p10")
        self.assertFalse(getattr(ctx, "offline_analysis", False))
        self.assertEqual(station.output_order, [], "坏归档不得先上下电再报错")

    def test_replay_bench_is_refused_for_hardware_runs_but_not_for_maintenance(self):
        temp_root = [Path(self.enterContext(tempfile.TemporaryDirectory()))]

        def replay(config):
            config["raw_source"] = str(temp_root[0] / "replay")

        for target in ("live", "hil"):
            with self.subTest(target=target):
                temp_root[0] = Path(self.enterContext(tempfile.TemporaryDirectory()))
                ctx, station = self._fake_ctx(temp_root[0], target=target, configure=replay)
                with self.assertRaisesRegex(common.BlackbodyPreflightError, "raw_source"):
                    common.purpose_preflight(ctx, "p01")
                self.assertEqual(station.output_order, [], "拒绝必须发生在任何上下电之前")
        # Maintenance (shutdown) must never be blocked by a replay-only bench config.
        temp_root[0] = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(temp_root[0], target="live", configure=replay)
        self.assertIsNone(common.purpose_preflight(ctx, "p13"))
        _power_on(station)
        module = purpose_module("p13")
        summary = common.execute_purpose("p13", module.TITLE, module.run, ctx, power_off_only=True)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual([role for role, _on in station.output_order],
                         ["detector_power", "cooler_power"])

    def test_replay_bench_does_not_block_a_validated_offline_recompute(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(
            temp, target="live",
            configure=lambda config: config.__setitem__("raw_source", str(temp / "replay")))
        ctx.state.set("Tint0", 1000)
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        op_npz = Path(temp) / "op_replay.npz"
        np.savez(op_npz,
                 v1_mean=np.full((4, 4), 1000.0), v2_mean=np.full((4, 4), 1100.0),
                 vm_mean=np.full((4, 4), 1050.0), v1_noise=np.full((4, 4), 5.0),
                 meta_json=np.array(json.dumps(meta)))
        ctx.state.set("op_npz", str(op_npz))
        self.assertTrue(common.purpose_preflight(ctx, "p10")["ok"])
        self.assertTrue(ctx.offline_analysis)
        common.execute_purpose("p10", "国军标计算", lambda _c: {"status": "ok"}, ctx)
        self.assertEqual(station.output_order, [])

    def test_live_provider_has_no_bench_escape_hatch(self):
        self.assertFalse(hasattr(common.LiveProvider, "_station_op"),
                         "LiveProvider 不得保留 getattr/Bench 旁路")
        calls = []

        class BenchOnlyStation:
            def bench(self):
                return SimpleNamespace(set_detector_gpol=lambda *a: calls.append(a))

        ctx = SimpleNamespace(station=BenchOnlyStation(), cancel_event=None)
        with self.assertRaises(AttributeError):
            common.LiveProvider().set_gpol(ctx, 1.0)
        self.assertEqual(calls, [], "缺少 Station 接口时必须显式失败，而不是静默写 Bench")

    def test_analysis_archive_metadata_carries_the_measurement_class(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, _station = self._fake_ctx(temp, target="hil")
        meta = common.build_operating_point_meta(
            ctx, integration_us=1000, frame_hz=25, gpol_v=1.0,
            blackbody_actual_c=common.OPERATING_POINT_TEMPERATURES_C, geometry=[4, 4])
        self.assertEqual(meta["measurement_class"], "hil")
        self.assertEqual(meta["blackbody_source"], "simulated")

    @unittest.skipUnless(SDK_READY, f"SDK library pair not found: {SDK_BIN_DIR}")
    def test_set_and_read_blackbody_use_a_context_scoped_simulated_device(self):
        import copy

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = make_config(temp, profile)
        config["sdk_dir"] = str(SDK_BIN_DIR)
        station = Station(config, lambda _m: None)
        self.addCleanup(station.close)
        self.addCleanup(common.stop_sim_blackbody)
        self.assertNotIn("blackbody", station.config.get("roles") or {})
        ctx = common.build_context(
            ["--target", "hil", "--fast", "--power-wait-s", "0",
             "--out-dir", str(Path(temp) / "out"), "--sdk-dir", str(SDK_BIN_DIR)],
            station=station, provider=common.LiveProvider(), log=lambda _m: None)
        config_before = copy.deepcopy(station.config)
        ownership_before = {name: own.to_dict() for name, own in station.ownership.items()}

        reading = ctx.set_blackbody(33.0)
        self.assertAlmostEqual(reading["actual_c"], 33.0, places=3)
        self.assertAlmostEqual(ctx.read_blackbody()["actual_c"], 33.0, places=3)
        self.assertEqual(ctx._bb_fallback[0], common.SIM_BLACKBODY_DEVICE_ID)

        self.assertEqual(station.config, config_before, "禁止污染权威 Station 的配置")
        self.assertEqual({name: own.to_dict() for name, own in station.ownership.items()},
                         ownership_before, "禁止污染权威 Station 的所有权状态")

    def test_hil_simulator_startup_failure_happens_before_any_power_change(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(temp / "replay"),
                       "camera": "FX3"})
        station = FakeStation(self._config(temp), bench)
        self.addCleanup(station.close)
        with patch.object(providers, "start_sim_blackbody",
                          side_effect=RuntimeError("sim blackbody port unavailable")):
            with self.assertRaisesRegex(RuntimeError, "sim blackbody"):
                common.build_context(["--target", "hil", "--out-dir", str(temp / "out")],
                                     station=station, provider=common.LiveProvider(),
                                     log=lambda _m: None)
        self.assertEqual(station.output_order, [], "仿真黑体启动失败必须发生在任何电源动作之前")

    @unittest.skipUnless(SDK_READY, f"SDK library pair not found: {SDK_BIN_DIR}")
    def test_consecutive_purposes_on_a_reused_station_reopen_the_new_simulator(self):
        import socket

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = make_config(temp, profile)
        config["sdk_dir"] = str(SDK_BIN_DIR)
        station = Station(config, lambda _m: None)
        self.addCleanup(station.close)
        self.addCleanup(common.stop_sim_blackbody)
        argv = ["--target", "hil", "--fast", "--power-wait-s", "0",
                "--out-dir", str(temp / "out"), "--sdk-dir", str(SDK_BIN_DIR)]

        ports = []
        for index, target_c in enumerate((20.0, 21.5)):
            ctx = common.build_context(argv, station=station, provider=common.LiveProvider(),
                                       log=lambda _m: None)
            _device_id, device_cfg = ctx.blackbody_fallback()
            ports.append(int(device_cfg["connection"]["tcp_port"]))
            self.assertAlmostEqual(ctx.set_blackbody(target_c)["actual_c"], target_c, places=3)
            self.assertAlmostEqual(ctx.read_blackbody()["actual_c"], target_c, places=3)
            self.assertEqual(json.loads(station.sdk.handle_payloads[common.SIM_BLACKBODY_DEVICE_ID])
                             ["tcp_port"], ports[-1],
                             "缓存的黑体句柄必须指向本轮的模拟器端口")
            # Emulate run_purpose's finally: evict the handle, then stop the simulator.
            if index == 0:
                self.assertTrue(ctx.close_blackbody_fallback(),
                                "必须关闭并淘汰缓存的黑体句柄")
                self.assertNotIn(common.SIM_BLACKBODY_DEVICE_ID, station.sdk.handles)
            ctx.close_blackbody_fallback()
            common.stop_sim_blackbody()

        self.assertNotEqual(ports[0], ports[1], "第二个目的必须启动新的模拟黑体端口")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", ports[0]), timeout=0.5).close()

    def test_configured_blackbody_still_uses_the_guarded_station_method(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._fake_ctx(
            temp, target="live",
            configure=lambda config: (
                config["roles"].__setitem__("blackbody", {"device": "bb_real", "mode": "attach"}),
                config["devices"].__setitem__("bb_real", {"driver": "pcn7-lt", "source": "real"})),
            provider=common.LiveProvider())
        calls = []
        station.set_blackbody = lambda target_c: calls.append(("set", float(target_c))) or {
            "actual_c": float(target_c), "setpoint_c": float(target_c), "stable": True}
        station.read_blackbody = lambda: calls.append(("read",)) or {
            "actual_c": 20.5, "setpoint_c": 20.0, "stable": True}
        ctx.set_blackbody(20.0)
        ctx.read_blackbody()
        self.assertEqual([call[0] for call in calls], ["set", "read"])
        self.assertIsNone(ctx._bb_fallback, "配置了黑体角色时不得启动模拟回退")


if __name__ == "__main__":
    unittest.main()
