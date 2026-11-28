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

from bench import Bench  # noqa: E402
from purposes import common  # noqa: E402
from station_core import Station  # noqa: E402
from sdk_binding import default_sdk_dir  # noqa: E402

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


class RecordingProvider:
    """Records every hardware precondition replay in call order."""

    name = "recording"

    def __init__(self):
        self.calls = []
        self.blackbody_c = 20.0
        self.captures = 0
        self.fail_capture = False

    def initialize(self, ctx):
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


def _context(case, *, provider, argv_extra=()):
    temp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    profile = temp / "profile.jsonc"
    profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
    bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(temp / "replay"), "camera": "FX3"})
    station = FakeStation(make_config(temp, profile), bench)
    case.addCleanup(station.close)
    argv = ["--target", "sim-fpa", "--fast", "--power-wait-s", "0", "--out-dir", str(temp / "out"),
            "--state-file", str(temp / "state.json"), "--sdk-dir", str(SDK_BIN_DIR),
            "--frames", "2", "--discard", "0", *argv_extra]
    ctx = common.build_context(argv, station=station, provider=provider, log=lambda _m: None)
    ctx.temp = temp
    return ctx


@unittest.skipUnless(SDK_READY, f"SDK release bin not found: {SDK_BIN_DIR}")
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

        saved = json.loads((ctx.out_dir("p01") / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["restart_point"], point.to_dict())
        self.assertEqual(saved["retest_of"], "p01#7")
        self.assertEqual(saved["status"], "ok")
        state = json.loads(Path(ctx.state.path).read_text(encoding="utf-8"))
        self.assertEqual(state["restart_point"], point.to_dict())
        self.assertEqual(state["retest_of"], "p01#7")
        self.assertEqual(state["restart_history"][-1]["retest_of"], "p01#7")
        self.assertEqual(state["last_restart"]["applied"], ["blackbody", "gpol", "timing"])
        self.assertEqual(state["last_restart"]["status"], "ok")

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
        saved = json.loads((ctx.out_dir("p02") / "summary.json").read_text(encoding="utf-8"))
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
        saved = json.loads((ctx.out_dir("p02") / "summary.json").read_text(encoding="utf-8"))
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

    def test_failure_still_records_the_restart_traceability(self):
        provider = RecordingProvider()
        ctx = _context(self, provider=provider)
        with self.assertRaisesRegex(RuntimeError, "purpose body failed"):
            self._run(ctx, raise_inside=True)
        saved = json.loads((ctx.out_dir("p01") / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["restart_point"]["step_name"], "capture")
        self.assertEqual(saved["retest_of"], "p01#7")
        self.assertEqual(saved["restart_applied"][-1]["action"], "timing")
        state = json.loads(Path(ctx.state.path).read_text(encoding="utf-8"))
        self.assertEqual(state["last_restart"]["status"], "error")
        self.assertEqual(state["restart_point"]["reason"], "RMS 超差重测")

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
        saved = json.loads((ctx.out_dir("p01") / "summary.json").read_text(encoding="utf-8"))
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
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["manual_review"]["operator"], "操作员 B")
        self.assertEqual([item["decision"] for item in saved["manual_review_history"]], ["pass", "fail"])
        self.assertEqual(saved["status"], "ok")  # untouched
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
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["manual_review_history"]), common.MANUAL_REVIEW_HISTORY_LIMIT)
        self.assertEqual(saved["manual_review_history"][-1]["operator"],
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
        real_output = ctx.output
        calls = []

        def output(role, enabled):
            calls.append((role, enabled))
            if len(calls) == 1:
                raise TimeoutError("COM5 write timeout")
            return real_output(role, enabled)

        ctx.output = output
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
        saved = json.loads((ctx.out_dir("p02") / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["cleanup_error"], summary["cleanup_error"])

    def test_execute_purpose_marks_cleanup_failure_as_error(self):
        ctx, _station = self._cooler_off_that_never_drops()
        with self.assertRaisesRegex(RuntimeError, "cooler_power"):
            common.execute_purpose("p01", "室温测试", lambda current: {"status": "ok"}, ctx)
        summary = ctx.last_summary
        self.assertEqual(summary["status"], "error")
        self.assertIn("cleanup_error", summary)
        saved = json.loads((ctx.out_dir("p01") / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["cleanup_error"], summary["cleanup_error"])

    def _cooler_off_that_never_drops(self):
        ctx = _context(self, provider=RecordingProvider())
        station = ctx.station
        real_output = ctx.output

        def output(role, enabled):
            if role == "cooler_power" and not enabled:
                # OFF command acknowledged but the supply never actually drops.
                return None
            return real_output(role, enabled)

        ctx.output = output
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
            cancel_event=None: calls.append(("initialize_detector", list(steps), cancel_event)))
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
        saved = json.loads((ctx.out_dir("p02") / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "cancelled")
        self.assertTrue(saved["cancelled"])
        self.assertIn("PurposeCancelledError", saved["error"])

    def test_cancel_escalates_to_error_when_the_safe_off_fails(self):
        ctx = _context(self, provider=RecordingProvider())
        real_output = ctx.output

        def output(role, enabled):
            if role == "cooler_power" and not enabled:
                return None  # acknowledged but the supply never drops
            return real_output(role, enabled)

        ctx.output = output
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
        saved = json.loads((ctx.out_dir("p02") / "summary.json").read_text(encoding="utf-8"))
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
            self.skipTest(f"SDK release bin not found: {SDK_BIN_DIR}")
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
        with self.assertRaisesRegex(RuntimeError, "人工上电确认"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"}, reuse_power_state=True,
                                        skip_detector_on_initially=True)

        station.fresh = True
        station.last_reading = {"enabled": False, "current": 0.0}
        with self.assertRaisesRegex(RuntimeError, "人工上电确认"):
            common.run_with_power_cycle(ctx, lambda: {"status": "ok"}, reuse_power_state=True,
                                        skip_detector_on_initially=True)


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



class SimulatedBlackbodyFallback(unittest.TestCase):
    """Codex Major #1: a reused Station without a blackbody role still gets a blackbody source."""

    def _reused_context(self, tmp):
        profile = Path(tmp) / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        config = make_config(tmp, profile)
        config["sdk_dir"] = str(SDK_BIN_DIR)
        station = Station(config, lambda _m: None)
        self.addCleanup(station.close)
        self.assertNotIn("blackbody", station.config.get("roles") or {})
        ctx = common.build_context(
            ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
             "--out-dir", str(Path(tmp) / "out"), "--sdk-dir", str(SDK_BIN_DIR)],
            station=station, provider=common.LiveProvider(), log=lambda _m: None)
        self.addCleanup(common.stop_sim_blackbody)
        return ctx, station

    @unittest.skipUnless(SDK_READY, f"SDK release bin not found: {SDK_BIN_DIR}")
    def test_set_and_read_blackbody_use_a_context_scoped_simulated_device(self):
        import copy

        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx, station = self._reused_context(temp)
        config_before = copy.deepcopy(station.config)
        ownership_before = {name: own.to_dict() for name, own in station.ownership.items()}

        reading = ctx.set_blackbody(33.0)
        self.assertAlmostEqual(reading["actual_c"], 33.0, places=3)
        self.assertAlmostEqual(ctx.read_blackbody()["actual_c"], 33.0, places=3)
        self.assertEqual(ctx._bb_fallback[0], common.SIM_BLACKBODY_DEVICE_ID)

        self.assertEqual(station.config, config_before, "禁止污染权威 Station 的配置")
        self.assertEqual({name: own.to_dict() for name, own in station.ownership.items()},
                         ownership_before, "禁止污染权威 Station 的所有权状态")

    def test_live_fallback_startup_failure_happens_before_any_power_change(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = temp / "profile.jsonc"
        profile.write_text('{"schema_version":1,"detector":{"id":"test"}}', encoding="utf-8")
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR), "raw_source": str(temp / "replay"),
                       "camera": "FX3"})
        station = FakeStation(make_config(temp, profile), bench)
        self.addCleanup(station.close)
        with patch.object(common, "start_sim_blackbody",
                          side_effect=RuntimeError("sim blackbody port unavailable")):
            with self.assertRaisesRegex(RuntimeError, "sim blackbody"):
                common.build_context(["--target", "live", "--out-dir", str(temp / "out")],
                                     station=station, provider=common.LiveProvider(),
                                     log=lambda _m: None)
        self.assertEqual(station.output_order, [], "回退启动失败必须发生在任何电源动作之前")

    @unittest.skipUnless(SDK_READY, f"SDK release bin not found: {SDK_BIN_DIR}")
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
        argv = ["--target", "sim-fpa", "--fast", "--power-wait-s", "0",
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
        ctx, station = self._reused_context(temp)
        station.config["roles"]["blackbody"] = {"device": "bb_real", "mode": "attach"}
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
