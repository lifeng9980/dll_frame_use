"""Scan plan contracts only; no SDK, Qt, device IO, or worker threads."""
from dataclasses import FrozenInstanceError
import json

import pytest

from irworkbench.scan import ScanCommand, ScanPlan, load_scan_plan


def plan_data(**changes):
    return {"variable": "tint", "values": [5000, 1000, 5000],
            "frame_hz": 50, "empty_us": 15000, "settle_ms": 0,
            "ready_timeout_ms": 6000, **changes}


def load(tmp_path, data):
    path = tmp_path / "实验计划.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return load_scan_plan(path)


def test_tint_points_preserve_order_duplicates_and_explicit_timing(tmp_path):
    plan = load(tmp_path, plan_data())
    assert isinstance(plan, ScanPlan)
    assert plan.values == (5000, 1000, 5000)
    assert len(plan) == 3
    assert plan.initial_timing is None
    commands = [plan.point(i) for i in range(len(plan))]
    assert commands == [ScanCommand("detector_set_tint", (us, 50, 15000))
                        for us in (5000, 1000, 5000)]
    operation, args = commands[1]
    assert operation == "detector_set_tint"
    assert args == (1000, 50, 15000)  # Never infer empty_us=19000 to maintain 50 Hz.
    assert (plan.settle_ms, plan.ready_timeout_ms) == (0, 6000)


@pytest.mark.parametrize("variable,values,operation", [
    ("gpol", [2.75, 1, 2.75], "detector_set_gpol"),
    ("phase", [70, 10.5, 70], "detector_set_phase"),
])
def test_other_variables_apply_explicit_fixed_timing_separately(tmp_path, variable, values, operation):
    plan = load(tmp_path, plan_data(variable=variable, values=values,
                                   integration_us=5000, settle_ms=200))
    assert plan.initial_timing == ScanCommand("detector_set_tint", (5000, 50, 15000))
    assert [plan.point(i) for i in range(len(plan))] == [
        ScanCommand(operation, (value,)) for value in values]
    assert plan.integration_us == 5000
    assert plan.settle_ms == 200


@pytest.mark.parametrize("variable", ["tint", "gpol", "phase"])
@pytest.mark.parametrize("field", ["variable", "values", "frame_hz", "empty_us",
                                    "settle_ms", "ready_timeout_ms"])
def test_required_fields_have_no_defaults(tmp_path, variable, field):
    data = plan_data(variable=variable)
    if variable != "tint":
        data["integration_us"] = 1000
    del data[field]
    with pytest.raises(ValueError, match=field):
        load(tmp_path, data)


@pytest.mark.parametrize("variable", ["gpol", "phase"])
def test_fixed_tint_is_required_for_other_scans(tmp_path, variable):
    with pytest.raises(ValueError, match="integration_us"):
        load(tmp_path, plan_data(variable=variable))


@pytest.mark.parametrize("value", [None, 1000])
def test_tint_rejects_separate_integration_setting(tmp_path, value):
    with pytest.raises(ValueError, match="integration_us"):
        load(tmp_path, plan_data(integration_us=value))


@pytest.mark.parametrize("field,invalid", [
    ("frame_hz", [True, False, 0, -1, 50.0, "50", None]),
    ("empty_us", [True, False, -1, 0.0, "15000", None]),
    ("settle_ms", [True, False, -1, 0.0, "0", None]),
    ("ready_timeout_ms", [True, False, 0, -1, 6000.0, "6000", None]),
    ("integration_us", [True, False, 0, -1, 1000.0, "1000", None]),
])
def test_timing_integer_contracts(tmp_path, field, invalid):
    for value in invalid:
        data = plan_data(variable="gpol", integration_us=1000)
        data[field] = value
        with pytest.raises(ValueError, match=field):
            load(tmp_path, data)


def test_explicit_zero_empty_and_settle_are_valid(tmp_path):
    plan = load(tmp_path, plan_data(frame_hz=1, empty_us=0, settle_ms=0, ready_timeout_ms=1))
    assert plan.point(0).args == (5000, 1, 0)


@pytest.mark.parametrize("value", [None, {}, "tint", [], [True], [None], ["1000"], [[1000]]])
def test_values_must_be_a_nonempty_ordered_numeric_array(tmp_path, value):
    with pytest.raises(ValueError, match="values"):
        load(tmp_path, plan_data(values=value))


@pytest.mark.parametrize("value", [0, -1, 1.0, 1.5, True])
def test_tint_values_are_strictly_positive_integers(tmp_path, value):
    with pytest.raises(ValueError, match="values"):
        load(tmp_path, plan_data(values=[value]))


@pytest.mark.parametrize("variable", ["gpol", "phase"])
@pytest.mark.parametrize("value", [True, False, None, "1", [], {}])
def test_non_tint_values_reject_non_numbers(tmp_path, variable, value):
    with pytest.raises(ValueError, match="values"):
        load(tmp_path, plan_data(variable=variable, integration_us=1000, values=[value]))


@pytest.mark.parametrize("variable", ["gpol", "phase"])
def test_dut_range_is_left_for_detector_profile(tmp_path, variable):
    plan = load(tmp_path, plan_data(variable=variable, integration_us=1000,
                                   values=[-1, 0, 1e100]))
    assert plan.values == (-1, 0, 1e100)


@pytest.mark.parametrize("value", ["Tint", "unknown", "", None, True, [], 1])
def test_only_explicit_supported_variable_names(tmp_path, value):
    with pytest.raises(ValueError, match="variable"):
        load(tmp_path, plan_data(variable=value))


@pytest.mark.parametrize("data", [[], None, True, 1, "plan"])
def test_top_level_object_required(tmp_path, data):
    with pytest.raises(ValueError, match="object"):
        load(tmp_path, data)


@pytest.mark.parametrize("field", ["frame_rate", "device", "power", "steps"])
def test_unknown_fields_rejected_instead_of_ignored(tmp_path, field):
    with pytest.raises(ValueError, match=field):
        load(tmp_path, plan_data(**{field: 1}))


@pytest.mark.parametrize("suffix", [', "frame_hz": 100', ', "values": [1]'])
def test_duplicate_fields_are_rejected(tmp_path, suffix):
    path = tmp_path / "duplicate.json"
    path.write_text(json.dumps(plan_data())[:-1] + suffix + "}", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        load_scan_plan(path)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_nonfinite_numbers_are_rejected(tmp_path, number):
    path = tmp_path / "nonfinite.json"
    data = plan_data(variable="phase", integration_us=1000)
    path.write_text(json.dumps(data).replace("[5000, 1000, 5000]", "[" + number + "]"),
                    encoding="utf-8")
    with pytest.raises(ValueError):
        load_scan_plan(path)


def test_utf8_bom_file_and_pathlike_input(tmp_path):
    path = tmp_path / "带空格 的计划.json"
    path.write_text(json.dumps(plan_data()), encoding="utf-8-sig")
    assert load_scan_plan(path).values == load_scan_plan(str(path)).values


def test_malformed_or_missing_file_does_not_return_a_partial_plan(tmp_path):
    path = tmp_path / "malformed.json"
    path.write_text('{"variable": "tint",', encoding="utf-8")
    with pytest.raises(ValueError):
        load_scan_plan(path)
    with pytest.raises(FileNotFoundError):
        load_scan_plan(tmp_path / "missing.json")


def test_immutable_plan_detaches_values_from_callers():
    values = [1000, 2000]
    plan = ScanPlan(variable="tint", values=values, frame_hz=50, empty_us=15000,
                    settle_ms=0, ready_timeout_ms=6000)
    values.append(3000)
    assert plan.values == (1000, 2000)
    with pytest.raises(FrozenInstanceError):
        plan.frame_hz = 100
    with pytest.raises(AttributeError):
        plan.point(0).args = (1,)


def test_direct_construction_cannot_bypass_validation():
    with pytest.raises(ValueError, match="frame_hz"):
        ScanPlan(**plan_data(frame_hz=True))
    with pytest.raises(ValueError, match="integration_us"):
        ScanPlan(**plan_data(variable="gpol"))
    with pytest.raises(ValueError, match="values"):
        ScanPlan(**plan_data(variable="phase", integration_us=1000, values=[float("inf")]))


@pytest.mark.parametrize("index", [-1, 3, 100])
def test_point_index_does_not_wrap_or_repeat_outside_the_plan(tmp_path, index):
    plan = load(tmp_path, plan_data())
    with pytest.raises(IndexError):
        plan.point(index)


@pytest.mark.parametrize("index", [True, 1.0, "1", None])
def test_point_index_is_a_strict_integer(tmp_path, index):
    plan = load(tmp_path, plan_data())
    with pytest.raises(TypeError):
        plan.point(index)
