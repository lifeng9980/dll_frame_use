"""Pure telemetry state and CSV evidence; no SDK, Qt or device access."""
import csv
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from irworkbench.telemetry import Telemetry, TelemetryCsv


class Clock:
    def __init__(self):
        self.seconds = 10.0
        self.epoch = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def monotonic(self):
        return self.seconds

    def utc_now(self):
        return self.epoch + timedelta(seconds=self.seconds)

    def advance(self, seconds):
        self.seconds += seconds


def make_telemetry(clock):
    return Telemetry((("power", 1), ("dmm", None)), 1000,
                     monotonic=clock.monotonic, utc_now=clock.utc_now)


def test_sources_are_independent_and_disconnect_invalidates_without_faking_an_attempt():
    clock = Clock()
    telemetry = make_telemetry(clock)
    initial = telemetry.snapshot()
    assert isinstance(initial, tuple)
    assert [(s.device_id, s.channel, s.sequence, s.status) for s in initial] == [
        ("power", 1, 0, "disconnected"), ("dmm", None, 0, "disconnected")]
    assert all(s.sampled_at_utc is None and s.last_success_utc is None
               and s.age_s is None and not s.values for s in initial)
    telemetry.success("power", 1, {"output_enabled": True, "measured_a": 0.2})
    first = telemetry.snapshot()[0]
    clock.advance(0.25)
    telemetry.failure("dmm", None, RuntimeError("读取失败, retry\n模式错误"))
    power, dmm = telemetry.snapshot()
    assert power.sequence == 1 and power.status == "fresh" and power.age_s == 0.25
    assert power.values["output_enabled"] is True
    assert dmm.sequence == 1 and dmm.status == "error" and not dmm.values
    assert "读取失败" in dmm.error and dmm.last_success_utc is None
    telemetry.disconnect("power", 1)
    disconnected = telemetry.snapshot()[0]
    assert disconnected.status == "disconnected" and not disconnected.values
    assert disconnected.sequence == first.sequence
    assert disconnected.sampled_at_utc == first.sampled_at_utc
    assert disconnected.last_success_utc == first.last_success_utc
    telemetry.success("power", 1, {"measured_a": 0.3})
    assert telemetry.snapshot()[0].sequence == 2


def test_stale_boundary_failure_history_and_success_recovery():
    clock = Clock()
    telemetry = make_telemetry(clock)
    telemetry.success("dmm", None, {"value": 0.5, "unit": "V", "mode": 4})
    first = telemetry.snapshot()[1]
    clock.advance(1)
    assert telemetry.snapshot()[1].status == "fresh"
    clock.advance(0.001)
    stale = telemetry.snapshot()[1]
    assert stale.status == "stale" and not stale.values
    assert stale.sequence == 1 and stale.last_success_utc == first.last_success_utc
    telemetry.failure("dmm", None, "timeout")
    failed = telemetry.snapshot()[1]
    assert failed.status == "error" and failed.sequence == 2 and not failed.values
    assert failed.sampled_at_utc != first.sampled_at_utc
    assert failed.last_success_utc == first.last_success_utc
    assert failed.age_s == pytest.approx(1.001)
    clock.advance(5)
    assert telemetry.snapshot()[1].status == "error"
    telemetry.success("dmm", None, {"value": 0.6})
    recovered = telemetry.snapshot()[1]
    assert recovered.sequence == 3 and recovered.age_s == 0 and recovered.error is None
    assert recovered.sampled_at_utc == recovered.last_success_utc


def test_snapshots_are_owned_immutable_and_safe_to_pass_to_another_thread():
    clock = Clock()
    telemetry = make_telemetry(clock)
    values = {"value": 0.5, "unit": "V", "valid": True, "optional": None}
    telemetry.success("dmm", None, values)
    snapshot = telemetry.snapshot()
    values["value"] = 99
    with pytest.raises(TypeError):
        snapshot[1].values["value"] = 10
    with pytest.raises(FrozenInstanceError):
        snapshot[1].status = "error"
    telemetry.failure("dmm", None, "failed later")
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(lambda: snapshot[1].values["value"]).result() == 0.5
    assert snapshot[1].status == "fresh"


@pytest.mark.parametrize("values", [{}, {"value": float("nan")}, {"value": float("inf")},
                                    {"value": -float("inf")}, {"value": [1]},
                                    {"value": {"nested": 1}}, {"value": object()},
                                    {1: 2}, {"": 2}, [("value", 1)]])
def test_invalid_success_is_rejected_without_publishing_or_consuming_attempt(values):
    telemetry = make_telemetry(Clock())
    telemetry.success("dmm", None, {"value": 0.5})
    before = telemetry.snapshot()
    with pytest.raises((TypeError, ValueError)):
        telemetry.success("dmm", None, values)
    assert telemetry.snapshot() == before


@pytest.mark.parametrize("stale_ms", [0, -1, True, 1.5])
def test_invalid_freshness_limit_rejected(stale_ms):
    with pytest.raises((TypeError, ValueError)):
        Telemetry([("dmm", None)], stale_ms)


def test_source_validation_and_unknown_source_do_not_create_implicit_rows():
    with pytest.raises(ValueError):
        Telemetry([("dmm", None), ("dmm", None)], 1000)
    telemetry = make_telemetry(Clock())
    for method, args in ((telemetry.success, ({"value": 1},)),
                         (telemetry.failure, ("error",)), (telemetry.disconnect, ())):
        with pytest.raises(KeyError):
            method("unknown", None, *args)
    assert len(telemetry.snapshot()) == 2


def test_csv_is_exclusive_and_records_each_source_attempt_and_current_values(tmp_path):
    clock = Clock()
    telemetry = make_telemetry(clock)
    path = tmp_path / "遥测.csv"
    log = TelemetryCsv(path, utc_now=clock.utc_now)
    with pytest.raises(FileExistsError):
        TelemetryCsv(path)
    values = {"output_enabled": True, "setpoint_v": 12.0, "current_limit_a": 2.0,
              "measured_v": 12.1, "measured_a": 0.2, "value": 0.6, "mode": 4,
              "unit": "V", "actual_c": 25.1, "setpoint_c": 25.0, "stable": True,
              "voltage_mv": 600.0, "raw_value": 60000, "extra": "温度"}
    telemetry.success("power", 1, values)
    telemetry.failure("dmm", None, "读取失败,\n模式错误")
    log.write(telemetry.snapshot())
    # write flushes: evidence is readable before close.
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    for key, value in values.items():
        if key != "extra":
            assert rows[0][key] == str(value)
    assert json.loads(rows[0]["values_json"]) == values
    assert rows[0]["snapshot_time"] == rows[0]["sampled_at_utc"]
    assert rows[0]["sequence"] == "1" and rows[0]["age_s"] == "0.0"
    assert rows[1]["channel"] == "" and rows[1]["status"] == "error"
    assert rows[1]["error"] == "读取失败,\n模式错误"
    assert rows[1]["value"] == "" and rows[1]["measured_a"] == ""
    clock.advance(2)
    log.write(telemetry.snapshot())
    telemetry.disconnect("power", 1)
    log.write(telemetry.snapshot())
    log.close()
    log.close()
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["status"] for row in rows] == ["fresh", "error", "stale", "error", "disconnected", "error"]
    assert all(row["measured_a"] == "" and row["value"] == "" for row in rows[2:])
    assert rows[2]["last_success_utc"] == rows[0]["last_success_utc"]
    assert rows[2]["snapshot_time"] != rows[0]["snapshot_time"]
    with pytest.raises(ValueError):
        log.write(telemetry.snapshot())
    assert telemetry.snapshot()[0].status == "disconnected"


def test_channels_of_one_supply_keep_separate_history():
    clock = Clock()
    telemetry = Telemetry([("it6332a", 1), ("it6332a", 2)], 1000,
                          monotonic=clock.monotonic, utc_now=clock.utc_now)
    telemetry.success("it6332a", 1, {"measured_a": 0.1})
    clock.advance(0.5)
    telemetry.success("it6332a", 2, {"measured_a": 0.2})
    clock.advance(0.6)
    first, second = telemetry.snapshot()
    assert first.status == "stale" and not first.values
    assert second.status == "fresh" and second.values["measured_a"] == 0.2
    telemetry.failure("it6332a", 1, "channel 1 read failed")
    assert telemetry.snapshot()[1] == second


def test_age_uses_monotonic_clock_and_utc_is_normalized():
    clock = Clock()
    offset = timezone(timedelta(hours=8))
    telemetry = Telemetry([("dmm", None)], 1000, monotonic=clock.monotonic,
                          utc_now=lambda: clock.utc_now().astimezone(offset))
    telemetry.success("dmm", None, {"value": 0.5})
    original = telemetry.snapshot()[0]
    assert original.sampled_at_utc == "2026-01-02T00:00:10+00:00"
    clock.epoch -= timedelta(days=1)  # UTC adjustment must not renew a stale sample.
    clock.advance(2)
    assert telemetry.snapshot()[0].status == "stale"
    assert telemetry.snapshot()[0].age_s == 2.0
    assert telemetry.snapshot()[0].last_success_utc == original.last_success_utc


def test_csv_flush_failure_is_reported_without_changing_telemetry(tmp_path, monkeypatch):
    telemetry = make_telemetry(Clock())
    telemetry.success("dmm", None, {"value": 0.5})
    before = telemetry.snapshot()
    log = TelemetryCsv(tmp_path / "flush.csv")
    original = log._stream

    class FailFlush:
        def write(self, text):
            return original.write(text)
        def flush(self):
            raise OSError("flush failed")
        def close(self):
            original.close()

    monkeypatch.setattr(log, "_stream", FailFlush())
    try:
        with pytest.raises(OSError, match="flush failed"):
            log.write(before)
        assert telemetry.snapshot() == before
    finally:
        log.close()


def test_csv_write_and_close_failures_propagate(tmp_path, monkeypatch):
    log = TelemetryCsv(tmp_path / "telemetry.csv")
    telemetry = make_telemetry(Clock())
    class BrokenStream:
        def write(self, text):
            raise OSError("disk full")
        def flush(self):
            raise OSError("flush failed")
        def close(self):
            raise OSError("close failed")
    # Keep the real stream for deterministic release after injecting I/O failure.
    original = log._stream
    monkeypatch.setattr(log, "_stream", BrokenStream())
    try:
        with pytest.raises(OSError):
            log.write(telemetry.snapshot())
        with pytest.raises(OSError, match="close failed"):
            log.close()
    finally:
        original.close()
