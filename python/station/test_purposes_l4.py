"""Offline tests for the L4 explicit ``RestartPoint`` retest contract and manual-review write-back.

The retest runs against a recording provider and a fake ``Station`` power shell, so every hardware
precondition replay is asserted by call order/count instead of touching real instruments.  No
``.raw`` file is created: the provider synthesises nothing and ``archive_raw`` is never used.
"""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

from bench import Bench  # noqa: E402
from purposes import common  # noqa: E402

SDK_BIN_DIR = Path(os.environ.get("IR_SDK_BIN_DIR")
                   or (STATION_DIR.parents[2] / "dll_frame" / "实验" / "build-release" / "bin"))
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
        point = common.RestartPoint(
            purpose_id="p02", step_name="capture", reason="保电重测", blackbody_c=20.0, gpol_v=1.1,
            integration_us=800, frame_hz=50, require_power_cycle=False)

        summary = common.retest_purpose(ctx, "p02", "关断测试", lambda current: {"measured": True},
                                       point, retest_of="p02#3")

        audit_actions = [entry["action"] for entry in summary["power_cycle_audit"]]
        self.assertIn("reuse_power_state", audit_actions)
        # no power-on happened: the reused state is kept until the wrapper's final safe-off
        self.assertNotIn("safe_on", audit_actions)
        self.assertLess(audit_actions.index("reuse_power_state"), audit_actions.index("safe_off"))
        self.assertEqual(provider.actions().count("initialize"), 1)
        self.assertEqual(provider.calls[provider.actions().index("set_gpol")], ("set_gpol", 1.1))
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
        ctx.config["blackbody_settle_timeout_s"] = 0.2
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


if __name__ == "__main__":
    unittest.main()
