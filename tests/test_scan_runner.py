"""Scan lifecycle regressions with asynchronous Qt events and no instruments."""

import csv
from dataclasses import replace
import json
from types import SimpleNamespace

import numpy as np
from PySide6 import QtWidgets
import pytest

from irworkbench.gui.scan_runner import ScanRunner
from irworkbench.scan import ScanPlan

from test_station_worker import wait_for


@pytest.fixture
def rig(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    calls, points, outcomes = [], [], []
    plan = ScanPlan("tint", (5000, 1000), 50, 15000, 30, 200)

    class Profile:
        def commands(self, step, settings):
            calls.append(("validate", step, settings))
            if settings.get("integration_us") == 99:
                raise ValueError("integration_us outside detector range")

        def gpol(self, voltage):
            calls.append(("validate", "gpol", voltage))

    def build(plan=plan):
        def submit(operation, *args):
            calls.append(("submit", operation, args))
            return True

        def acquire(destination, metadata):
            calls.append(("acquire", destination, metadata))
            return True

        def cancel():
            calls.append(("cancel",))
            return True

        run = ScanRunner(plan, tmp_path, profile=Profile(), submit=submit, acquire=acquire,
                         cancel=cancel, metadata={"station_id": "fake"})
        run.point_completed.connect(lambda value, mean: points.append((value, mean)))
        run.finished.connect(lambda *args: outcomes.append(args))
        return run

    yield build, plan, calls, points, outcomes
    app.processEvents()


def test_two_points_await_ack_and_settle_then_archive_and_resume(rig):
    build, plan, calls, points, outcomes = rig
    run = build()
    run.start()
    assert calls[:3] == [
        ("validate", "timing", dict(integration_us=5000, frame_hz=50, empty_us=15000)),
        ("validate", "timing", dict(integration_us=1000, frame_hz=50, empty_us=15000)),
        ("submit", "detector_set_tint", (5000, 50, 15000)),
    ]
    for index in range(2):
        run.source_ready(True)
        assert calls[-1][0] == "submit"
        run.configuration_completed("read")
        assert calls[-1][0] == "submit"
        run.configuration_completed("detector_set_tint")
        assert calls[-1][0] == "submit"
        wait_for(lambda: calls[-1][0] == "acquire")
        _, destination, metadata = calls[-1]
        assert metadata["scan_point"] == {"index": index + 1, "variable": "tint", "value": plan.values[index]}
        run.source_ready(False)
        run.capture_completed(destination / f"capture_{index}", SimpleNamespace(
            pixels=np.array([[[1, 5], [3, 7]]], dtype=np.uint16),
        ))
    assert points == [(5000, 4.0), (1000, 4.0)]
    [(status, directory, reason)] = outcomes
    assert (status, reason) == ("completed", "")
    record = json.loads((directory / "record.json").read_text(encoding="utf-8"))
    assert record["scan"]["frame_hz"] == 50 and record["scan"]["empty_us"] == 15000
    assert record["status"] == "completed"
    with (directory / "curves.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [r["capture"] for r in rows] == ["capture_0", "capture_1"]


def test_validate_whole_plan_before_first_submission(rig):
    build, plan, calls, _, outcomes = rig
    run = build(replace(plan, values=(5000, 99)))
    with pytest.raises(ValueError, match="outside detector range"):
        run.start()
    assert [call[0] for call in calls] == ["validate", "validate"]
    assert not outcomes


def test_gpol_waits_for_explicit_initial_timing_and_stops_after_inflight_ack(rig):
    build, plan, calls, _, outcomes = rig
    run = build(replace(plan, variable="gpol", integration_us=1000, values=(2.75, 2.8)))
    run.start()
    assert calls[-1] == ("submit", "detector_set_tint", (1000, 50, 15000))
    run.configuration_completed("detector_set_tint")
    assert calls[-1] == ("submit", "detector_set_gpol", (2.75,))
    run.stop()
    assert not outcomes
    run.configuration_completed("detector_set_gpol")
    assert outcomes[0][0] == "cancelled"
    assert [call[0] for call in calls].count("submit") == 2
    assert all(call[0] not in ("acquire", "cancel") for call in calls)


def test_unready_source_times_out_without_formal_acquisition(rig):
    build, plan, calls, _, outcomes = rig
    run = build(replace(plan, settle_ms=0, ready_timeout_ms=30))
    run.start()
    run.configuration_completed("detector_set_tint")
    wait_for(lambda: outcomes)
    assert outcomes[0][0] == "failed"
    assert "ready" in outcomes[0][2]
    assert all(call[0] != "acquire" for call in calls)


def test_stop_during_capture_waits_for_terminal_result(rig):
    build, plan, calls, _, outcomes = rig
    run = build(replace(plan, settle_ms=0))
    run.start()
    run.configuration_completed("detector_set_tint")
    run.source_ready(True)
    wait_for(lambda: calls[-1][0] == "acquire")
    run.stop()
    run.stop()
    assert len([call for call in calls if call[0] == "cancel"]) == 1
    assert not outcomes
    run.capture_failed("cancel", "IR_CANCELLED")
    assert outcomes[0][0] == "cancelled"
    assert "IR_CANCELLED" in outcomes[0][2]
    assert len([call for call in calls if call[0] == "submit"]) == 1


@pytest.mark.parametrize('phase', ['configuring', 'capturing'])
def test_power_loss_waits_for_owner_terminal_and_never_adds_a_bad_curve_row(rig, phase):
    build, plan, calls, points, outcomes = rig
    run = build(replace(plan, settle_ms=0))
    run.start()
    if phase == 'capturing':
        run.configuration_completed('detector_set_tint')
        run.source_ready(True)
        wait_for(lambda: calls[-1][0] == 'acquire')
    run.station_power_lost('supply evidence expired')
    assert not outcomes
    assert run.stopping
    if phase == 'capturing':
        run.capture_failed('cancel', 'native stopped')
    else:
        run.configuration_completed('detector_set_tint')
    assert outcomes[0][0] == 'failed'
    assert not points
    assert not (outcomes[0][1] / 'curves.csv').exists()
    assert len([call for call in calls if call[0] == 'submit']) == 1
