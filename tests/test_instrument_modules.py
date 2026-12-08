"""WS-1000 instrument / data-operation modules: zero-Qt guarantee, handlers, file formats.

The module under test must stay importable without Qt, must run every WS-1000 instrument
operation in simulation and hardware modes through the same handler table, must write
Excel-friendly CSV and byte-exact ``uint16`` RAW files with JSON metadata, and must derive
the per-batch mean / RMS images with over-threshold pixel counts.
"""
from __future__ import annotations

import ast
import csv
import io
import json
import os
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from ir_test_designer.core.modules import create_default_registry
from ir_test_runner import instrument_modules
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession
from ir_test_runner.instrument_modules import (
    BLACKBODY_OPERATIONS,
    CHAMBER_OPERATIONS,
    WS1000_EXTRA_MODULES,
    build_ws1000_instrument_handlers,
    register_ws1000_instrument_modules,
    resolve_raw_frames,
)

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "ir_test_runner" / "instrument_modules.py"
)
FORBIDDEN_IMPORT_ROOTS = ("PySide6", "silx", "ir_test_designer.gui")
CSV_BOM = b"\xef\xbb\xbf"


# --------------------------------------------------------------------------- helpers


def _imported_modules(path: Path) -> list[str]:
    """Every module name referenced by an ``Import`` / ``ImportFrom`` statement."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def _handlers(session: Any = None) -> dict[str, Any]:
    return build_ws1000_instrument_handlers(session)


def _frames(count: int = 3, height: int = 4, width: int = 5, base: int = 1000) -> np.ndarray:
    """Deterministic RAW stack used by the save/histogram assertions."""
    values = np.arange(count * height * width, dtype=np.uint16).reshape(count, height, width)
    return values + np.uint16(base)


class _StubSdk:
    """Frozen-SDK stand-in recording ``blackbody_wait_stable`` arguments."""

    def __init__(self, actual_offset: float = -0.2) -> None:
        self.calls: list[tuple[float, float, int, int]] = []
        self.actual_offset = actual_offset

    def blackbody_wait_stable(
        self, target_c: float, tolerance_c: float, window_ms: int, timeout_ms: int
    ) -> dict[str, Any]:
        self.calls.append((target_c, tolerance_c, window_ms, timeout_ms))
        return {
            "actual_c": target_c + self.actual_offset,
            "setpoint_c": target_c,
            "stable": True,
        }


class _HardwareSession:
    """Minimal hardware session exposing ``_ensure_sdk`` (no Qt, no DLL)."""

    mode = "hardware"

    def __init__(self) -> None:
        self.sdk = _StubSdk()
        self.ensure_calls = 0

    def _ensure_sdk(self) -> _StubSdk:
        self.ensure_calls += 1
        return self.sdk


class _SimulationSession:
    """Session that must never touch the frozen SDK while simulating."""

    mode = "simulation"

    def _ensure_sdk(self) -> Any:  # pragma: no cover - must not be called
        raise AssertionError("仿真模式不得加载冻结 SDK")


def _csv_rows(payload: bytes) -> list[list[str]]:
    text = payload.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text)))


# --------------------------------------------------------------------------- zero-Qt guarantee


def test_module_source_has_no_qt_imports() -> None:
    modules = _imported_modules(MODULE_PATH)
    assert modules, "expected explicit imports in instrument_modules.py"
    offenders = [
        module
        for module in modules
        if any(module == root or module.startswith(f"{root}.") for root in FORBIDDEN_IMPORT_ROOTS)
    ]
    assert offenders == [], f"forbidden Qt imports in instrument_modules.py: {offenders}"
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in ("PySide6", "silx", "ir_test_designer.gui"):
        assert token not in source


def test_module_imports_without_loading_qt() -> None:
    code = (
        "import sys\n"
        "import ir_test_runner.instrument_modules as module\n"
        "banned = [name for name in ('PySide6', 'silx', 'ir_test_designer.gui') if name in sys.modules]\n"
        "print(module.WS1000_EXTRA_MODULES[0].module_id, banned)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(MODULE_PATH.parents[2] / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    env.pop("QT_QPA_PLATFORM", None)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "blackbody.command []"


# --------------------------------------------------------------------------- registry / specs


def test_extra_modules_are_registered_idempotently() -> None:
    registry = create_default_registry()
    same = register_ws1000_instrument_modules(registry)
    assert same is registry
    register_ws1000_instrument_modules(registry)
    expected = {
        "blackbody.command",
        "chamber.command",
        "file.export_csv",
        "file.save_raw",
        "analysis.histogram",
        "analysis.frame_stats",
    }
    assert {spec.module_id for spec in WS1000_EXTRA_MODULES} == expected
    for module_id in expected:
        assert registry.has(module_id)
        assert registry.get(module_id) == next(
            spec for spec in WS1000_EXTRA_MODULES if spec.module_id == module_id
        )
    assert len([s for s in registry.list_all() if s.module_id in expected]) == len(expected)


def test_module_specs_declare_ws1000_params_and_outputs() -> None:
    specs = {spec.module_id: spec for spec in WS1000_EXTRA_MODULES}
    blackbody = specs["blackbody.command"]
    assert (blackbody.name, blackbody.category) == ("黑体操作", "黑体")
    assert blackbody.params[0].name == "operation"
    assert blackbody.params[0].choices == BLACKBODY_OPERATIONS
    assert [out.name for out in blackbody.outputs] == [
        "actual_c",
        "setpoint_c",
        "ambient_c",
        "standby",
        "operation",
    ]

    chamber = specs["chamber.command"]
    assert (chamber.name, chamber.category) == ("温箱操作", "温箱")
    assert chamber.params[0].choices == CHAMBER_OPERATIONS
    assert [out.name for out in chamber.outputs] == [
        "actual_c",
        "setpoint_c",
        "running",
        "stable",
        "operation",
    ]

    csv_spec = specs["file.export_csv"]
    assert (csv_spec.name, csv_spec.category) == ("导出 CSV", "文件操作")
    assert [param.name for param in csv_spec.params] == [
        "output_path",
        "rows",
        "columns",
        "append",
    ]
    assert [out.name for out in csv_spec.outputs] == ["path", "row_count", "ok"]

    raw_spec = specs["file.save_raw"]
    assert (raw_spec.name, raw_spec.category) == ("保存 RAW 帧", "文件操作")
    assert [out.name for out in raw_spec.outputs] == [
        "raw_path",
        "meta_path",
        "frames",
        "shape",
        "mean_dn",
    ]

    histogram = specs["analysis.histogram"]
    assert (histogram.name, histogram.category) == ("灰度直方图", "分析")
    assert [out.name for out in histogram.outputs] == [
        "counts",
        "bin_edges",
        "min_dn",
        "max_dn",
        "mean_dn",
    ]

    frame_stats = specs["analysis.frame_stats"]
    assert (frame_stats.name, frame_stats.category) == ("同批帧均值/RMS双图", "分析")
    assert [(param.name, param.type) for param in frame_stats.params] == [
        ("batch_ref", "str"),
        ("img_min", "float"),
        ("img_max", "float"),
        ("rms_min", "float"),
        ("rms_max", "float"),
    ]
    assert all(param.default is None for param in frame_stats.params[1:])
    assert [out.name for out in frame_stats.outputs] == [
        "mean_image",
        "rms_image",
        "mean_dn",
        "rms_mean_dn",
        "img_over_count",
        "rms_over_count",
        "pass_check",
        "frames",
        "shape",
    ]


def test_handler_table_covers_every_declared_module() -> None:
    handlers = _handlers(DirectHardwareSession(None))
    assert set(handlers) == {spec.module_id for spec in WS1000_EXTRA_MODULES}
    assert all(callable(handler) for handler in handlers.values())


# --------------------------------------------------------------------------- blackbody.command


def test_blackbody_command_simulation_reads_and_sets() -> None:
    session = DirectHardwareSession(None)
    handlers = _handlers(session)
    ctx = RunContext()

    initial = handlers["blackbody.command"](ctx, {"operation": "read_abs_temp"})
    assert initial["actual_c"] == pytest.approx(25.0)
    assert initial["setpoint_c"] == pytest.approx(25.0)
    assert initial["ambient_c"] == pytest.approx(25.0)
    assert initial["standby"] is False
    assert initial["operation"] == "read_abs_temp"

    setpoint = handlers["blackbody.command"](
        ctx, {"operation": "set_abs_temp", "target_c": 40.5, "resource_id": "res_bb"}
    )
    assert setpoint["actual_c"] == pytest.approx(40.5)
    assert setpoint["setpoint_c"] == pytest.approx(40.5)
    assert setpoint["operation"] == "set_abs_temp"
    assert setpoint["standby"] is False

    # State is tracked deterministically on the session between nodes.
    readback = handlers["blackbody.command"](ctx, {"operation": "read_abs_temp"})
    assert readback["actual_c"] == pytest.approx(40.5)
    assert readback["setpoint_c"] == pytest.approx(40.5)
    assert session._blackbody["actual_c"] == pytest.approx(40.5)
    assert session._blackbody["stable"] is True

    ambient = handlers["blackbody.command"](ctx, {"operation": "read_ambient_temp"})
    assert ambient["ambient_c"] == pytest.approx(25.0)
    assert ambient["operation"] == "read_ambient_temp"

    standby = handlers["blackbody.command"](ctx, {"operation": "standby"})
    assert standby["standby"] is True
    assert standby["operation"] == "standby"
    # Standby releases the loop: the head relaxes to ambient, the setpoint is kept.
    assert standby["actual_c"] == pytest.approx(25.0)
    assert standby["setpoint_c"] == pytest.approx(40.5)
    assert session._blackbody["stable"] is False

    resumed = handlers["blackbody.command"](ctx, {"operation": "set_abs_temp", "target_c": 30.0})
    assert resumed["standby"] is False
    assert resumed["actual_c"] == pytest.approx(30.0)


def test_blackbody_command_accepts_source_labels_and_defaults() -> None:
    handlers = _handlers(DirectHardwareSession(None))
    ctx = RunContext()

    labelled = handlers["blackbody.command"](ctx, {"operation": "SET ABSOLUTE TEMP", "target_c": 33.0})
    assert labelled["operation"] == "set_abs_temp"
    assert labelled["actual_c"] == pytest.approx(33.0)

    chinese = handlers["blackbody.command"](ctx, {"operation": "读取绝对温度"})
    assert chinese["operation"] == "read_abs_temp"
    assert chinese["actual_c"] == pytest.approx(33.0)

    # Empty operation falls back to the declared default (standby).
    default = handlers["blackbody.command"](ctx, {"operation": "", "target_c": 33.0})
    assert default["operation"] == "standby"
    assert default["setpoint_c"] == pytest.approx(33.0)


def test_blackbody_command_rejects_unknown_operation() -> None:
    handlers = _handlers(DirectHardwareSession(None))
    with pytest.raises(ValueError, match="未知的黑体操作"):
        handlers["blackbody.command"](RunContext(), {"operation": "make_coffee"})


def test_blackbody_command_delegates_to_frozen_sdk_in_hardware_mode() -> None:
    session = _HardwareSession()
    handlers = _handlers(session)
    outputs = handlers["blackbody.command"](
        RunContext(), {"operation": "set_abs_temp", "target_c": 50.0, "tolerance_c": 0.2}
    )
    assert session.ensure_calls == 1
    assert len(session.sdk.calls) == 1
    target, tolerance, window_ms, timeout_ms = session.sdk.calls[0]
    assert target == pytest.approx(50.0)
    assert tolerance == pytest.approx(0.2)
    assert (window_ms, timeout_ms) == (3000, 60000)
    assert outputs["actual_c"] == pytest.approx(49.8)
    assert outputs["setpoint_c"] == pytest.approx(50.0)
    assert outputs["standby"] is False
    assert outputs["operation"] == "set_abs_temp"


def test_blackbody_command_never_loads_sdk_while_simulating() -> None:
    session = _SimulationSession()
    handlers = _handlers(session)
    outputs = handlers["blackbody.command"](
        RunContext(), {"operation": "set_abs_temp", "target_c": 12.0}
    )
    assert outputs["actual_c"] == pytest.approx(12.0)
    assert getattr(session, "_ws_blackbody")["actual_c"] == pytest.approx(12.0)


def test_blackbody_command_seeds_ambient_from_station_profile() -> None:
    session = SimpleNamespace(
        station={"blackbody": {"ambient_c": 21.5, "target_c": 26.0}},
        mode="simulation",
    )
    handlers = _handlers(session)
    outputs = handlers["blackbody.command"](RunContext(), {"operation": "read_ambient_temp"})
    assert outputs["ambient_c"] == pytest.approx(21.5)
    assert outputs["setpoint_c"] == pytest.approx(26.0)


# --------------------------------------------------------------------------- chamber.command


def test_chamber_command_simulation_operations() -> None:
    session = DirectHardwareSession(None)
    handlers = _handlers(session)
    ctx = RunContext()

    read = handlers["chamber.command"](ctx, {"operation": "read_temp"})
    assert read == {
        "actual_c": pytest.approx(25.0),
        "setpoint_c": pytest.approx(25.0),
        "running": False,
        "stable": False,
        "operation": "read_temp",
    }
    assert session._ws_chamber["running"] is False

    # Setting a temperature while stopped keeps the measured value and stays unstable.
    set_temp = handlers["chamber.command"](ctx, {"operation": "set_temp", "target_c": 5.0})
    assert set_temp["setpoint_c"] == pytest.approx(5.0)
    assert set_temp["actual_c"] == pytest.approx(25.0)
    assert set_temp["running"] is False
    assert set_temp["stable"] is False

    started = handlers["chamber.command"](ctx, {"operation": "start", "tolerance_c": 0.3})
    assert started["running"] is True
    assert started["actual_c"] == pytest.approx(5.0)
    assert started["stable"] is True
    assert session._ws_chamber["tolerance_c"] == pytest.approx(0.3)

    # A running chamber follows a new setpoint immediately in simulation.
    retarget = handlers["chamber.command"](ctx, {"operation": "set_temp", "target_c": -20.0})
    assert retarget["actual_c"] == pytest.approx(-20.0)
    assert retarget["setpoint_c"] == pytest.approx(-20.0)
    assert retarget["stable"] is True

    stable = handlers["chamber.command"](ctx, {"operation": "wait_stable"})
    assert stable["stable"] is True
    assert stable["actual_c"] == pytest.approx(-20.0)
    assert stable["operation"] == "wait_stable"

    stopped = handlers["chamber.command"](ctx, {"operation": "stop"})
    assert stopped["running"] is False
    assert stopped["stable"] is False
    assert stopped["actual_c"] == pytest.approx(-20.0)
    assert stopped["setpoint_c"] == pytest.approx(-20.0)
    assert stopped["operation"] == "stop"

    after_stop = handlers["chamber.command"](ctx, {"operation": "wait_stable"})
    assert after_stop["stable"] is False
    assert after_stop["running"] is False


def test_chamber_command_state_survives_without_session_and_accepts_labels() -> None:
    handlers = _handlers(None)
    ctx = RunContext()
    started = handlers["chamber.command"](ctx, {"operation": "启动", "target_c": 60.0})
    assert started["operation"] == "start"
    assert started["running"] is True
    assert started["actual_c"] == pytest.approx(60.0)

    read = handlers["chamber.command"](ctx, {"operation": "读取温度"})
    assert read["operation"] == "read_temp"
    assert read["actual_c"] == pytest.approx(60.0)
    assert read["stable"] is True

    with pytest.raises(ValueError, match="未知的温箱操作"):
        handlers["chamber.command"](ctx, {"operation": "spin"})


def test_chamber_command_bridges_to_session_hook() -> None:
    calls: list[dict[str, Any]] = []

    def bridge(params: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(params))
        return {"actual_c": 12.5, "setpoint_c": 13.0, "running": True, "stable": True}

    session = SimpleNamespace(chamber_command=bridge)
    handlers = _handlers(session)
    outputs = handlers["chamber.command"](RunContext(), {"operation": "read_temp"})
    assert calls and calls[0]["operation"] == "read_temp"
    assert outputs["actual_c"] == pytest.approx(12.5)
    assert outputs["setpoint_c"] == pytest.approx(13.0)
    assert outputs["running"] is True
    assert outputs["stable"] is True
    assert outputs["operation"] == "read_temp"


# --------------------------------------------------------------------------- file.export_csv


def test_export_csv_writes_utf8_sig_with_dict_rows(tmp_path: Path) -> None:
    handlers = _handlers(DirectHardwareSession(None))
    target = tmp_path / "rows.csv"
    outputs = handlers["file.export_csv"](
        RunContext(),
        {
            "output_path": str(target),
            "rows": [{"sn": "A1", "mean_dn": 3200.5}, {"sn": "A2", "extra": 7}],
        },
    )
    assert outputs == {"path": str(target), "row_count": 2, "ok": True}
    payload = target.read_bytes()
    assert payload.startswith(CSV_BOM)
    rows = _csv_rows(payload)
    assert rows[0] == ["sn", "mean_dn", "extra"]
    assert rows[1] == ["A1", "3200.5", ""]
    assert rows[2] == ["A2", "", "7"]
    # The write is atomic: only the final artefact remains in the folder.
    assert [path.name for path in tmp_path.iterdir()] == ["rows.csv"]


def test_export_csv_columns_and_scalar_rows(tmp_path: Path) -> None:
    handlers = _handlers(DirectHardwareSession(None))
    with_columns = tmp_path / "scalars.csv"
    handlers["file.export_csv"](
        RunContext(),
        {"output_path": str(with_columns), "rows": [1, 2.5, None], "columns": ["value"]},
    )
    rows = _csv_rows(with_columns.read_bytes())
    assert rows == [["value"], ["1"], ["2.5"], [""]]

    # No explicit columns and a single scalar column -> data only, still BOM-prefixed.
    bare = tmp_path / "bare.csv"
    handlers["file.export_csv"](
        RunContext(), {"output_path": str(bare), "rows": [True, False]}
    )
    assert bare.read_bytes().startswith(CSV_BOM)
    assert _csv_rows(bare.read_bytes()) == [["True"], ["False"]]


def test_export_csv_resolves_variable_rows_and_columns(tmp_path: Path) -> None:
    handlers = _handlers(DirectHardwareSession(None))
    ctx = RunContext({"table": [{"station": "TC002A", "noise": 1.42}]})
    target = tmp_path / "vars.csv"
    handlers["file.export_csv"](
        ctx, {"output_path": str(target), "rows": "table", "columns": ["station", "noise"]}
    )
    assert _csv_rows(target.read_bytes()) == [["station", "noise"], ["TC002A", "1.42"]]

    with pytest.raises(KeyError, match="未找到导出行集变量"):
        handlers["file.export_csv"](
            ctx, {"output_path": str(tmp_path / "missing.csv"), "rows": "no_such_var"}
        )
    assert not (tmp_path / "missing.csv").exists()


def test_export_csv_appends_with_a_single_bom(tmp_path: Path) -> None:
    handlers = _handlers(DirectHardwareSession(None))
    target = tmp_path / "append.csv"
    handlers["file.export_csv"](
        RunContext(), {"output_path": str(target), "rows": [{"v": 1}], "columns": ["v"]}
    )
    second = handlers["file.export_csv"](
        RunContext(),
        {"output_path": str(target), "rows": [{"v": 2}], "columns": ["v"], "append": True},
    )
    assert second["row_count"] == 1
    payload = target.read_bytes()
    assert payload.count(CSV_BOM) == 1
    assert _csv_rows(payload) == [["v"], ["1"], ["2"]]
    assert [path.name for path in tmp_path.iterdir()] == ["append.csv"]


def test_export_csv_requires_output_path() -> None:
    handlers = _handlers(DirectHardwareSession(None))
    with pytest.raises(ValueError, match="output_path"):
        handlers["file.export_csv"](RunContext(), {"rows": [1]})


# --------------------------------------------------------------------------- file.save_raw


def test_save_raw_writes_byte_exact_uint16_and_metadata(tmp_path: Path) -> None:
    frames = _frames(count=3, height=4, width=5, base=1000)
    session = SimpleNamespace(_batches={"b1": frames}, _last_batch_ref="b1")
    handlers = _handlers(session)
    outputs = handlers["file.save_raw"](
        RunContext(), {"output_path": str(tmp_path / "capture"), "batch_ref": "b1"}
    )

    raw_path = Path(outputs["raw_path"])
    meta_path = Path(outputs["meta_path"])
    assert raw_path == tmp_path / "capture.raw"
    assert meta_path == tmp_path / "capture.json"
    assert outputs["frames"] == 3
    assert outputs["shape"] == [3, 4, 5]
    assert outputs["mean_dn"] == pytest.approx(float(frames.astype("float64").mean()))
    assert raw_path.stat().st_size == frames.size * 2

    # Byte-exact little-endian uint16 roundtrip.
    roundtrip = np.fromfile(raw_path, dtype="<u2").reshape(outputs["shape"])
    assert np.array_equal(roundtrip, frames)
    assert roundtrip.dtype == np.dtype("uint16")

    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    assert metadata["width"] == 5
    assert metadata["height"] == 4
    assert metadata["frames"] == 3
    assert metadata["dtype"] == "uint16"
    assert metadata["mean_dn"] == pytest.approx(outputs["mean_dn"])
    assert datetime.fromisoformat(metadata["timestamp"]).tzinfo is not None
    assert sorted(path.name for path in tmp_path.iterdir()) == ["capture.json", "capture.raw"]


def test_save_raw_falls_back_to_latest_live_frame(tmp_path: Path) -> None:
    live = np.arange(4 * 6, dtype=np.uint16).reshape(4, 6) + np.uint16(200)
    session = SimpleNamespace(pop_latest_frame=lambda: live)
    outputs = _handlers(session)["file.save_raw"](
        RunContext(), {"output_path": str(tmp_path / "live.raw")}
    )
    assert outputs["frames"] == 1
    assert outputs["shape"] == [1, 4, 6]
    roundtrip = np.fromfile(outputs["raw_path"], dtype="<u2").reshape([1, 4, 6])
    assert np.array_equal(roundtrip[0], live)


def test_save_raw_falls_back_to_last_batch(tmp_path: Path) -> None:
    frames = _frames(count=2, height=2, width=3, base=7)
    session = SimpleNamespace(
        pop_latest_frame=lambda: None,
        _batches={"older": _frames(count=1, base=1), "newer": frames},
        _last_batch_ref="newer",
    )
    outputs = _handlers(session)["file.save_raw"](
        RunContext(), {"output_path": str(tmp_path / "last")}
    )
    assert outputs["frames"] == 2
    raw = np.fromfile(outputs["raw_path"], dtype="<u2").reshape(outputs["shape"])
    assert np.array_equal(raw, frames)


def test_save_raw_consumes_session_batches(tmp_path: Path) -> None:
    session = DirectHardwareSession(None)
    handlers = _handlers(session)
    ctx = RunContext()
    batch = session.capture_acquire_batch(ctx, {"frames": 4, "discard": 0})
    outputs = handlers["file.save_raw"](
        ctx, {"output_path": str(tmp_path / "session.raw"), "batch_ref": batch["batch_ref"]}
    )
    assert outputs["frames"] == 4
    assert outputs["shape"] == [4, 48, 64]
    stored = np.asarray(session._batches[batch["batch_ref"]], dtype="float64")
    expected = np.rint(stored).astype("uint16")
    raw = np.fromfile(outputs["raw_path"], dtype="<u2").reshape(outputs["shape"])
    assert np.array_equal(raw, expected)
    assert outputs["mean_dn"] == pytest.approx(float(expected.astype("float64").mean()))


def test_save_raw_rounds_float_frames_and_rejects_empty_data(tmp_path: Path) -> None:
    floats = np.array([[[1.4, 1.6], [-3.0, 70000.0]]], dtype="float32")
    session = SimpleNamespace(_batches={"f": floats}, _last_batch_ref="f")
    outputs = _handlers(session)["file.save_raw"](
        RunContext(), {"output_path": str(tmp_path / "float"), "batch_ref": "f"}
    )
    rounded = np.fromfile(outputs["raw_path"], dtype="<u2").reshape(outputs["shape"])
    assert rounded.tolist() == [[[1, 2], [0, 65535]]]

    empty = SimpleNamespace(pop_latest_frame=lambda: None)
    with pytest.raises(RuntimeError, match="尚未采集 RAW 数据"):
        _handlers(empty)["file.save_raw"](RunContext(), {"output_path": str(tmp_path / "x")})

    unknown = SimpleNamespace(_batches={})
    with pytest.raises(KeyError, match="未找到 RAW 批次"):
        _handlers(unknown)["file.save_raw"](
            RunContext(), {"output_path": str(tmp_path / "y"), "batch_ref": "ghost"}
        )


def test_resolve_raw_frames_prefers_explicit_batch() -> None:
    session = SimpleNamespace(
        pop_latest_frame=lambda: np.zeros((2, 2), dtype="uint16"),
        _batches={"b": np.ones((3, 2, 2), dtype="uint16")},
        _last_batch_ref="b",
    )
    array, source = resolve_raw_frames(session, {"batch_ref": "b"})
    assert source == "batch"
    assert array.shape == (3, 2, 2)
    array, source = resolve_raw_frames(session, {})
    assert source == "live"
    assert array.shape == (1, 2, 2)


# --------------------------------------------------------------------------- analysis.histogram


def test_histogram_64_bins_cover_every_pixel() -> None:
    frames = np.stack(
        [
            np.full((6, 7), 1000 + index * 10, dtype=np.uint16)
            for index in range(8)
        ]
    )
    session = SimpleNamespace(_batches={"h": frames}, _last_batch_ref="h")
    handlers = _handlers(session)
    outputs = handlers["analysis.histogram"](RunContext(), {"batch_ref": "h"})
    assert len(outputs["counts"]) == 64
    assert len(outputs["bin_edges"]) == 65
    assert sum(outputs["counts"]) == frames.size == 8 * 6 * 7
    assert outputs["min_dn"] == pytest.approx(1000.0)
    assert outputs["max_dn"] == pytest.approx(1070.0)
    assert outputs["mean_dn"] == pytest.approx(float(frames.astype("float64").mean()))
    expected_counts, expected_edges = np.histogram(frames.astype("float64").ravel(), bins=64)
    assert outputs["counts"] == expected_counts.tolist()
    assert outputs["bin_edges"] == expected_edges.tolist()


def test_histogram_bin_count_is_configurable_and_deterministic() -> None:
    frames = np.arange(4 * 5, dtype=np.uint16).reshape(1, 4, 5) + np.uint16(500)
    session = SimpleNamespace(pop_latest_frame=lambda: frames)
    handlers = _handlers(session)
    ctx = RunContext()
    first = handlers["analysis.histogram"](ctx, {"bins": 16})
    second = handlers["analysis.histogram"](ctx, {"bins": 16})
    assert len(first["counts"]) == 16
    assert sum(first["counts"]) == frames.size
    assert first == second

    clamped = handlers["analysis.histogram"](ctx, {"bins": 0})
    assert len(clamped["counts"]) == 1
    assert sum(clamped["counts"]) == frames.size


def test_histogram_rejects_missing_data_and_unknown_batch() -> None:
    handlers = _handlers(SimpleNamespace(pop_latest_frame=lambda: None))
    with pytest.raises(RuntimeError, match="灰度直方图"):
        handlers["analysis.histogram"](RunContext(), {})

    with_batches = _handlers(SimpleNamespace(_batches={}))
    with pytest.raises(KeyError, match="未找到 RAW 批次"):
        with_batches["analysis.histogram"](RunContext(), {"batch_ref": "ghost"})


def test_histogram_reads_direct_hardware_simulation_batch() -> None:
    session = DirectHardwareSession(None)
    handlers = _handlers(session)
    ctx = RunContext()
    batch = session.capture_acquire_batch(ctx, {"frames": 5, "discard": 0})
    outputs = handlers["analysis.histogram"](ctx, {"bins": 64, "batch_ref": batch["batch_ref"]})
    assert sum(outputs["counts"]) == 5 * 48 * 64
    stored = np.asarray(session._batches[batch["batch_ref"]], dtype="float64")
    assert outputs["mean_dn"] == pytest.approx(float(stored.mean()))
    assert outputs["min_dn"] == pytest.approx(float(stored.min()))
    assert outputs["max_dn"] == pytest.approx(float(stored.max()))


# --------------------------------------------------------------------------- analysis.frame_stats


def _stats_frames() -> np.ndarray:
    """Three frames whose mean image is an exact integer pattern and RMS is 20*sqrt(2/3)."""
    base = np.array(
        [[0, 10, 20, 30], [40, 50, 60, 70], [80, 90, 100, 110]], dtype=np.uint16
    )
    return np.stack([base + np.uint16(offset) for offset in (1000, 1020, 1040)])


def test_frame_stats_mean_and_rms_images_match_numpy() -> None:
    frames = _stats_frames()
    session = SimpleNamespace(_batches={"s": frames}, _last_batch_ref="s")
    outputs = _handlers(session)["analysis.frame_stats"](RunContext(), {"batch_ref": "s"})

    data = frames.astype("float64")
    expected_mean = data.mean(axis=0).astype(np.float32)
    expected_rms = data.std(axis=0).astype(np.float32)
    assert outputs["mean_image"].shape == (3, 4)
    assert outputs["rms_image"].shape == (3, 4)
    assert outputs["mean_image"].dtype == np.float32
    assert outputs["rms_image"].dtype == np.float32
    np.testing.assert_array_equal(outputs["mean_image"], expected_mean)
    np.testing.assert_array_equal(outputs["rms_image"], expected_rms)
    assert outputs["mean_dn"] == pytest.approx(float(expected_mean.mean()))
    assert outputs["rms_mean_dn"] == pytest.approx(float(expected_rms.mean()))
    assert outputs["frames"] == 3
    assert outputs["shape"] == [3, 3, 4]
    # The mean image is the exact base + 20 pattern; every pixel carries the same RMS.
    np.testing.assert_array_equal(
        outputs["mean_image"],
        (frames[0].astype("float32") + np.float32(20)),
    )
    assert outputs["rms_mean_dn"] == pytest.approx(20 * np.sqrt(2 / 3))


def test_frame_stats_thresholds_count_pixels_and_drive_pass_check() -> None:
    frames = _stats_frames()
    session = SimpleNamespace(_batches={"s": frames}, _last_batch_ref="s")
    handlers = _handlers(session)
    data = frames.astype("float64")
    mean_image = data.mean(axis=0).astype(np.float32)
    rms_image = data.std(axis=0).astype(np.float32)

    tight = handlers["analysis.frame_stats"](
        RunContext(),
        {"batch_ref": "s", "img_min": float(mean_image.min()), "img_max": float(mean_image.max())},
    )
    assert tight["img_over_count"] == 0
    assert tight["rms_over_count"] == 0
    assert tight["pass_check"] is True

    banded = handlers["analysis.frame_stats"](
        RunContext(),
        {
            "batch_ref": "s",
            "img_min": 1050.0,
            "img_max": 1100.0,
            "rms_min": 10.0,
            "rms_max": 100.0,
        },
    )
    expected_img = int(np.count_nonzero((mean_image < 1050.0) | (mean_image > 1100.0)))
    expected_rms = int(np.count_nonzero((rms_image < 10.0) | (rms_image > 100.0)))
    assert expected_img == 6 and expected_rms == 0
    assert banded["img_over_count"] == expected_img
    assert banded["rms_over_count"] == expected_rms
    assert banded["pass_check"] is False

    noisy = handlers["analysis.frame_stats"](
        RunContext(), {"batch_ref": "s", "rms_min": 100.0}
    )
    assert noisy["img_over_count"] == 0
    assert noisy["rms_over_count"] == mean_image.size
    assert noisy["pass_check"] is False


def test_frame_stats_disabled_bounds_never_flag_pixels() -> None:
    frames = _stats_frames()
    session = SimpleNamespace(pop_latest_frame=lambda: frames)
    # Blank / ``None`` disable a bound; ``-1e18`` is the documented "no lower bound" sentinel.
    outputs = _handlers(session)["analysis.frame_stats"](
        RunContext(),
        {"img_min": "-1e18", "img_max": None, "rms_min": "  ", "rms_max": ""},
    )
    assert outputs["img_over_count"] == 0
    assert outputs["rms_over_count"] == 0
    assert outputs["pass_check"] is True


@pytest.mark.parametrize("param", ["img_min", "img_max", "rms_min", "rms_max"])
def test_frame_stats_single_frame_batch_has_zero_rms_image(param: str) -> None:
    frame = np.arange(4 * 5, dtype=np.uint16).reshape(1, 4, 5) + np.uint16(700)
    session = SimpleNamespace(pop_latest_frame=lambda: frame)
    outputs = _handlers(session)["analysis.frame_stats"](RunContext(), {param: 0.0})

    assert outputs["frames"] == 1
    assert outputs["shape"] == [1, 4, 5]
    np.testing.assert_array_equal(outputs["rms_image"], np.zeros((4, 5), dtype=np.float32))
    assert outputs["rms_mean_dn"] == 0.0
    np.testing.assert_array_equal(
        outputs["mean_image"], frame[0].astype(np.float32)
    )
    # A zero RMS never exceeds a lower bound of 0 nor an upper bound of 0 (strict compare).
    assert outputs["rms_over_count"] == 0


def test_frame_stats_rejects_missing_data_and_unknown_batch() -> None:
    handlers = _handlers(SimpleNamespace(pop_latest_frame=lambda: None))
    with pytest.raises(RuntimeError, match="均值/RMS"):
        handlers["analysis.frame_stats"](RunContext(), {})

    with_batches = _handlers(SimpleNamespace(_batches={}))
    with pytest.raises(KeyError, match="未找到 RAW 批次"):
        with_batches["analysis.frame_stats"](RunContext(), {"batch_ref": "ghost"})


def test_frame_stats_reads_direct_hardware_simulation_batch() -> None:
    session = DirectHardwareSession(None)
    handlers = _handlers(session)
    ctx = RunContext()
    batch = session.capture_acquire_batch(ctx, {"frames": 5, "discard": 0})
    outputs = handlers["analysis.frame_stats"](
        ctx, {"batch_ref": batch["batch_ref"], "img_min": -1e18, "rms_max": 1e18}
    )
    stored = np.asarray(session._batches[batch["batch_ref"]], dtype="float64")
    assert outputs["shape"] == [5, 48, 64]
    assert outputs["frames"] == 5
    assert outputs["mean_image"].shape == (48, 64)
    np.testing.assert_array_equal(
        outputs["mean_image"], stored.mean(axis=0).astype(np.float32)
    )
    np.testing.assert_array_equal(
        outputs["rms_image"], stored.std(axis=0).astype(np.float32)
    )
    assert outputs["pass_check"] is True


# --------------------------------------------------------------------------- misc parity


def test_extra_modules_do_not_hardcode_paths_or_ports() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "COM1" not in source and "C:\\" not in source
    assert instrument_modules.RAW_SUFFIX == ".raw"
