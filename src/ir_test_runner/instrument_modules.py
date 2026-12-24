"""WS-1000 instrument / data-operation node modules (zero Qt).

This module fills the WS-1000 workflow steps that sit outside the core power / detector /
capture set: blackbody operations (``ProcessBlackBodyParamEditorDlg`` feeding
``BlackBodyOperationTask``), chamber / ventilator operations (``VentilatorOperationTask``),
CSV export (``CsvOperationTask`` / ``ExportTableViewTask``), RAW + metadata persistence
(``DatOperationTask``), the gray-level histogram behind ``HistogramHost`` and the same-batch
mean / RMS dual image statistics (``FPA改`` R12/R14) surfaced by ``production_test.ui``.

Design rules
------------
* Zero Qt: no GUI binding, plotting toolkit or designer GUI import exists in this module, so
  the runner stays importable in a headless shell and the handlers can be reused by any node
  handler host.
* One handler table serves simulation and hardware. Simulation keeps deterministic state on
  the session (``_ws_blackbody`` / ``_ws_chamber``); hardware mode delegates blackbody
  control to the frozen SDK bridge (``session._ensure_sdk()``) and reads RAW data from the
  session's stored batches (``session._batches`` / ``session.pop_latest_frame()``).
* Nothing is hardcoded: file paths always come from node parameters and device access is
  resolved by the session station profile (never an absolute path or a COM port here).
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any

from ir_test_designer.core.modules import (
    ModuleRegistry,
    ModuleSpec,
    OutputPortDef,
    ParamDef,
)
from ir_test_runner.context import NodeHandler, RunContext

try:  # numpy is a declared dependency; keep the module importable without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


CSV_BOM = b"\xef\xbb\xbf"
RAW_SUFFIX = ".raw"
META_SUFFIX = ".json"
DEFAULT_BLACKBODY_TARGET_C = 25.0
DEFAULT_BLACKBODY_AMBIENT_C = 25.0
DEFAULT_BLACKBODY_TOLERANCE_C = 0.1
DEFAULT_BLACKBODY_STABLE_WINDOW_MS = 3000
DEFAULT_BLACKBODY_TIMEOUT_MS = 60000
DEFAULT_CHAMBER_TARGET_C = 25.0
DEFAULT_CHAMBER_TOLERANCE_C = 0.5
DEFAULT_HISTOGRAM_BINS = 64
MAX_HISTOGRAM_BINS = 4096

#: ``ProcessBlackBodyParamEditorDlg`` type combo -> handler operation (with source labels).
BLACKBODY_OPERATIONS = ("standby", "read_abs_temp", "set_abs_temp", "read_ambient_temp")
_BLACKBODY_OPERATION_ALIASES = {
    "standby": "standby",
    "待机": "standby",
    "read_abs_temp": "read_abs_temp",
    "read_absolute_temp": "read_abs_temp",
    "读取绝对温度": "read_abs_temp",
    "set_abs_temp": "set_abs_temp",
    "set_absolute_temp": "set_abs_temp",
    "设置温度": "set_abs_temp",
    "read_ambient_temp": "read_ambient_temp",
    "read_ambient": "read_ambient_temp",
    "读取环境温度": "read_ambient_temp",
}
#: ``VentilatorOperationTask`` operations (with source labels).
CHAMBER_OPERATIONS = ("read_temp", "set_temp", "start", "stop", "wait_stable")
_CHAMBER_OPERATION_ALIASES = {
    "read_temp": "read_temp",
    "读取温度": "read_temp",
    "set_temp": "set_temp",
    "设置温度": "set_temp",
    "start": "start",
    "启动": "start",
    "stop": "stop",
    "停止": "stop",
    "wait_stable": "wait_stable",
    "等待稳定": "wait_stable",
    "wait": "wait_stable",
}

WS1000_EXTRA_MODULES: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        module_id="blackbody.command",
        name="黑体操作",
        category="黑体",
        description="按 WS-1000 黑体参数执行待机 / 读取绝对温度 / 设置温度 / 读取环境温度",
        required_resource_kind="blackbody",
        params=(
            ParamDef(
                "operation",
                "enum",
                "standby",
                choices=BLACKBODY_OPERATIONS,
                description="操作类型 standby/read_abs_temp/set_abs_temp/read_ambient_temp",
            ),
            ParamDef("target_c", "float", DEFAULT_BLACKBODY_TARGET_C, "C", description="目标温度"),
            ParamDef("resource_id", "str", "", description="黑体资源 ID"),
        ),
        outputs=(
            OutputPortDef("actual_c", "float", unit="C"),
            OutputPortDef("setpoint_c", "float", unit="C"),
            OutputPortDef("ambient_c", "float", unit="C"),
            OutputPortDef("standby", "bool"),
            OutputPortDef("operation", "str"),
        ),
    ),
    ModuleSpec(
        module_id="chamber.command",
        name="温箱操作",
        category="温箱",
        description="按 WS-1000 VentilatorOperationTask 执行读温 / 设温 / 启停 / 等待稳定",
        required_resource_kind="chamber",
        params=(
            ParamDef(
                "operation",
                "enum",
                "read_temp",
                choices=CHAMBER_OPERATIONS,
                description="操作类型 read_temp/set_temp/start/stop/wait_stable",
            ),
            ParamDef("target_c", "float", DEFAULT_CHAMBER_TARGET_C, "C", description="目标温度"),
            ParamDef("tolerance_c", "float", DEFAULT_CHAMBER_TOLERANCE_C, "C", description="稳定容差"),
            ParamDef("resource_id", "str", "", description="温箱资源 ID"),
        ),
        outputs=(
            OutputPortDef("actual_c", "float", unit="C"),
            OutputPortDef("setpoint_c", "float", unit="C"),
            OutputPortDef("running", "bool"),
            OutputPortDef("stable", "bool"),
            OutputPortDef("operation", "str"),
        ),
    ),
    ModuleSpec(
        module_id="file.export_csv",
        name="导出 CSV",
        category="文件操作",
        description="将表格/变量行集原子写出为 Excel 友好的 UTF-8-SIG CSV",
        params=(
            ParamDef("output_path", "str", "", description="CSV 输出路径"),
            ParamDef("rows", "list", None, description="行集（字典列表 / 序列列表 / 标量列表）或变量名"),
            ParamDef("columns", "list", None, description="可选列名（缺省按行键推断）"),
            ParamDef("append", "bool", False, description="追加到已有文件"),
        ),
        outputs=(
            OutputPortDef("path", "str"),
            OutputPortDef("row_count", "int"),
            OutputPortDef("ok", "bool"),
        ),
    ),
    ModuleSpec(
        module_id="file.save_raw",
        name="保存 RAW 帧",
        category="文件操作",
        description="原子保存 uint16 小端 RAW 帧与配套 JSON 元数据（宽/高/帧数/均值/时间戳）",
        params=(
            ParamDef("output_path", "str", "", description="RAW 输出路径"),
            ParamDef("batch_ref", "str", "", description="可选批次引用；缺省取最新实时帧或最近批次"),
        ),
        outputs=(
            OutputPortDef("raw_path", "str"),
            OutputPortDef("meta_path", "str"),
            OutputPortDef("frames", "int", unit="frames"),
            OutputPortDef("shape", "array"),
            OutputPortDef("mean_dn", "float", unit="DN"),
        ),
    ),
    ModuleSpec(
        module_id="analysis.frame_stats",
        name="同批帧均值/RMS双图",
        category="分析",
        description="对同一批 RAW 帧计算二维均值图与 RMS 噪声图，并统计越限像素数",
        inputs=(),
        params=(
            ParamDef("batch_ref", "str", "", description="可选批次引用；缺省取最新实时帧或最近批次"),
            ParamDef("img_min", "float", None, "DN", description="均值图下限阈值；留空 / None 表示不判"),
            ParamDef("img_max", "float", None, "DN", description="均值图上限阈值；留空 / None 表示不判"),
            ParamDef("rms_min", "float", None, "DN", description="RMS 图下限阈值；留空 / None 表示不判"),
            ParamDef("rms_max", "float", None, "DN", description="RMS 图上限阈值；留空 / None 表示不判"),
        ),
        outputs=(
            OutputPortDef("mean_image", "array", unit="DN"),
            OutputPortDef("rms_image", "array", unit="DN"),
            OutputPortDef("mean_dn", "float", unit="DN"),
            OutputPortDef("rms_mean_dn", "float", unit="DN"),
            OutputPortDef("img_over_count", "int", unit="px"),
            OutputPortDef("rms_over_count", "int", unit="px"),
            OutputPortDef("pass_check", "bool"),
            OutputPortDef("frames", "int", unit="frames"),
            OutputPortDef("shape", "array"),
        ),
    ),
    ModuleSpec(
        module_id="analysis.histogram",
        name="灰度直方图",
        category="分析",
        description="对已采集 RAW 批次计算灰度直方图（HistogramHost 数据源）",
        inputs=(),
        params=(
            ParamDef("bins", "int", DEFAULT_HISTOGRAM_BINS, description="直方图分组数"),
            ParamDef("batch_ref", "str", "", description="可选批次引用；缺省取最新实时帧或最近批次"),
        ),
        outputs=(
            OutputPortDef("counts", "array"),
            OutputPortDef("bin_edges", "array"),
            OutputPortDef("min_dn", "float", unit="DN"),
            OutputPortDef("max_dn", "float", unit="DN"),
            OutputPortDef("mean_dn", "float", unit="DN"),
        ),
    ),
)


# --------------------------------------------------------------------------- value helpers


def _as_float(value: Any, default: float | None = None) -> float | None:
    """Best-effort finite float; ``default`` is returned for blanks/booleans/non-finite text."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            value = float(text)
        except ValueError:
            return default
    if isinstance(value, (int, float)) and np is not None and np.isfinite(float(value)):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value) if value == value else default  # NaN-tolerant without numpy
    return default


def _as_int(value: Any, default: int) -> int:
    number = _as_float(value, None)
    return default if number is None else int(number)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是", "真"}:
        return True
    if text in {"0", "false", "no", "off", "否", "假"}:
        return False
    return default


def _as_text(value: Any, default: str = "") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip()
    return text or default


def _normalize_operation(value: Any, aliases: dict[str, str], family: str) -> str:
    """Map a WS-1000 combo value (english or translated label) onto a handler operation."""
    text = _as_text(value).lower()
    if not text:
        return ""
    key = aliases.get(text) or aliases.get(text.replace(" ", "_").replace("-", "_"))
    if key:
        return key
    raise ValueError(f"未知的{family}操作: {value!r}（可选 {', '.join(sorted(set(aliases.values())))}）")


def _reading_dict(result: Any) -> dict[str, Any]:
    """Mapping view over a driver / SDK reply (dict, dataclass or plain object)."""
    if isinstance(result, dict):
        return dict(result)
    if result is None:
        return {}
    data = getattr(result, "__dict__", None)
    if isinstance(data, dict):
        return {key: value for key, value in data.items() if not key.startswith("_")}
    return {}


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` through a same-directory temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _output_path(params: dict[str, Any], what: str) -> Path:
    text = _as_text(params.get("output_path"))
    if not text:
        raise ValueError(f"{what}需要 output_path")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    return path


# --------------------------------------------------------------------------- session plumbing


def _session_mode(session: Any) -> str:
    mode = getattr(session, "mode", "")
    return mode if isinstance(mode, str) and mode else "simulation"


def _session_sdk(session: Any) -> Any | None:
    """Frozen SDK bridge for hardware sessions (``None`` while simulating).

    A session that is not explicitly simulating may expose ``_ensure_sdk``; the call is not
    wrapped in a bare ``except`` so a genuinely broken DLL surfaces as a node failure
    instead of silently pretending the blackbody was set.
    """
    if session is None:
        return None
    ensure = getattr(session, "_ensure_sdk", None)
    if not callable(ensure):
        return None
    mode = _session_mode(session)
    if mode and mode != "hardware":
        return None
    return ensure()


def _first_callable(owners: tuple[Any, ...], names: tuple[str, ...]) -> Any | None:
    for owner in owners:
        for name in names:
            candidate = getattr(owner, name, None) if owner is not None else None
            if callable(candidate):
                return candidate
    return None


class _InstrumentState:
    """Deterministic simulation state for the WS-1000 instrument nodes.

    The state lives on the session (``_ws_blackbody`` / ``_ws_chamber``) so repeated flows
    in one runner window observe the same temperatures they set. When no session is given
    the state stays inside this helper for the lifetime of the handler table.
    """

    def __init__(self, session: Any) -> None:
        self.session = session
        self._local: dict[str, dict[str, Any]] = {}

    # -- storage -----------------------------------------------------------
    def _mapping(self, attribute: str, defaults: dict[str, Any], seed: Any = None) -> dict[str, Any]:
        existing = getattr(self.session, attribute, None) if self.session is not None else None
        if isinstance(existing, dict):
            return existing
        state = dict(defaults)
        if callable(seed):
            seed(state)
        if self.session is not None:
            try:
                setattr(self.session, attribute, state)
            except Exception:  # pragma: no cover - exotic session without writable attrs
                return self._local.setdefault(attribute, state)
            return state
        return self._local.setdefault(attribute, state)

    def blackbody(self) -> dict[str, Any]:
        return self._mapping(
            "_ws_blackbody",
            {
                "target_c": DEFAULT_BLACKBODY_TARGET_C,
                "actual_c": DEFAULT_BLACKBODY_TARGET_C,
                "ambient_c": DEFAULT_BLACKBODY_AMBIENT_C,
                "standby": False,
            },
            seed=self._seed_blackbody,
        )

    def chamber(self) -> dict[str, Any]:
        return self._mapping(
            "_ws_chamber",
            {
                "target_c": DEFAULT_CHAMBER_TARGET_C,
                "actual_c": DEFAULT_CHAMBER_TARGET_C,
                "running": False,
                "tolerance_c": DEFAULT_CHAMBER_TOLERANCE_C,
            },
            seed=self._seed_chamber,
        )

    # -- seeding / syncing -------------------------------------------------
    def _seed_blackbody(self, state: dict[str, Any]) -> None:
        """Adopt the temperature the session's own blackbody node already tracked."""
        existing = getattr(self.session, "_blackbody", None)
        if isinstance(existing, dict):
            state["target_c"] = _as_float(existing.get("target_c"), state["target_c"])
            state["actual_c"] = _as_float(existing.get("actual_c"), state["actual_c"])
        station = getattr(self.session, "station", None)
        if isinstance(station, dict):
            section = station.get("blackbody")
            if isinstance(section, dict):
                state["target_c"] = _as_float(section.get("target_c"), state["target_c"])
                state["ambient_c"] = _as_float(section.get("ambient_c"), state["ambient_c"])

    def _seed_chamber(self, state: dict[str, Any]) -> None:
        station = getattr(self.session, "station", None)
        if isinstance(station, dict):
            section = station.get("chamber") or station.get("ventilator")
            if isinstance(section, dict):
                state["target_c"] = _as_float(section.get("target_c"), state["target_c"])
                state["actual_c"] = _as_float(section.get("actual_c"), state["target_c"])
                state["tolerance_c"] = _as_float(
                    section.get("tolerance_c"), state["tolerance_c"]
                )

    def sync_blackbody(self, state: dict[str, Any]) -> None:
        """Mirror the tracked temperature into ``session._blackbody`` when present."""
        existing = getattr(self.session, "_blackbody", None)
        if isinstance(existing, dict):
            existing["target_c"] = state["target_c"]
            existing["actual_c"] = state["actual_c"]
            existing["stable"] = not state["standby"]


# --------------------------------------------------------------------------- RAW / batch access


def _frames_array(value: Any) -> Any | None:
    """Coerce a batch / driver reply into a NumPy array (``None`` when numpy is absent)."""
    if np is None:  # pragma: no cover - numpy is a declared dependency
        return None
    if isinstance(value, dict):
        value = value.get("frames", value.get("data", value.get("array")))
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and value and not isinstance(value[0], (int, float, bool)):
        try:
            value = np.stack([np.asarray(frame) for frame in value])
        except Exception:
            value = np.asarray(value)
    array = np.asarray(value)
    if array.ndim == 2:
        array = array[None, ...]
    return array if array.size else None


def _batch_frames(batch: Any) -> Any:
    """Frame payload of a stored batch (ndarray, ``{"frames": ...}`` or object with frames)."""
    if isinstance(batch, dict):
        return batch.get("frames", batch.get("data", batch))
    frames = getattr(batch, "frames", None)
    return frames if frames is not None else batch


def _lookup_batch(session: Any, batch_ref: str) -> Any | None:
    if not batch_ref:
        return None
    batches = getattr(session, "_batches", None) if session is not None else None
    if isinstance(batches, dict):
        return batches.get(batch_ref)
    getter = getattr(session, "get_batch", None) if session is not None else None
    return getter(batch_ref) if callable(getter) else None


def _last_batch(session: Any) -> Any | None:
    """Most recently stored batch (``_last_batch_ref`` first, then insertion order)."""
    if session is None:
        return None
    last = _lookup_batch(session, _as_text(getattr(session, "_last_batch_ref", "")))
    if last is not None:
        return last
    batches = getattr(session, "_batches", None)
    if isinstance(batches, dict) and batches:
        return list(batches.values())[-1]
    return None


def resolve_raw_frames(session: Any, params: dict[str, Any]) -> tuple[Any | None, str]:
    """Resolve the RAW payload for a node: explicit batch -> live frame -> last batch.

    Returns ``(array, source)`` where ``source`` is a short diagnostic
    (``batch`` / ``live`` / ``last_batch`` / ``""``).
    """
    batch_ref = _as_text(params.get("batch_ref"))
    if batch_ref:
        batch = _lookup_batch(session, batch_ref)
        if batch is None:
            raise KeyError(f"未找到 RAW 批次: {batch_ref}")
        return _frames_array(_batch_frames(batch)), "batch"
    pop = getattr(session, "pop_latest_frame", None) if session is not None else None
    if callable(pop):
        array = _frames_array(pop())
        if array is not None:
            return array, "live"
    array = _frames_array(_batch_frames(_last_batch(session)))
    return array, "last_batch" if array is not None else ""


# --------------------------------------------------------------------------- handler builder


def build_ws1000_instrument_handlers(session: Any) -> dict[str, NodeHandler]:
    """Build the WS-1000 instrument / data-operation handler table for ``session``.

    ``session`` is normally a :class:`ir_test_runner.direct_hardware.DirectHardwareSession`
    (or ``None`` for a pure in-memory table). Only duck-typed attributes are used, so test
    doubles and future sessions work unchanged.
    """
    state = _InstrumentState(session)

    # -- blackbody ---------------------------------------------------------
    def blackbody_command(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        operation = _normalize_operation(params.get("operation"), _BLACKBODY_OPERATION_ALIASES, "黑体")
        operation = operation or "standby"
        tracked = state.blackbody()
        target = _as_float(params.get("target_c"), None)
        tolerance = _as_float(params.get("tolerance_c"), DEFAULT_BLACKBODY_TOLERANCE_C)
        window_ms = _as_int(params.get("stable_window_ms"), DEFAULT_BLACKBODY_STABLE_WINDOW_MS)
        timeout_ms = _as_int(params.get("timeout_ms"), DEFAULT_BLACKBODY_TIMEOUT_MS)
        python_driver = None
        if getattr(session, "mode", None) == "hardware":
            factory = getattr(session, "_ensure_python_blackbody", None)
            if callable(factory):
                python_driver = factory(params)
        sdk = _session_sdk(session) if python_driver is None else None

        if operation == "set_abs_temp":
            setpoint = target if target is not None else _as_float(tracked["target_c"], DEFAULT_BLACKBODY_TARGET_C)
            settle = (python_driver.wait_stable if python_driver is not None
                      else _first_callable((sdk,), ("blackbody_wait_stable",)))
            if settle is not None:
                reply = _reading_dict(settle(setpoint, tolerance, window_ms, timeout_ms))
                actual = _as_float(reply.get("actual_c"), setpoint)
                readback = _as_float(reply.get("setpoint_c"), setpoint)
                tracked.update({"target_c": readback, "actual_c": actual, "standby": False})
            else:
                # Simulation: the setpoint is reached deterministically and instantly.
                tracked.update({"target_c": setpoint, "actual_c": setpoint, "standby": False})
        elif operation == "standby":
            if python_driver is not None:
                raise RuntimeError("当前黑体驱动未提供待机命令")
            tracked["standby"] = True
            # A standby blackbody relaxes to ambient (the cooling loop is released).
            tracked["actual_c"] = _as_float(tracked.get("ambient_c"), DEFAULT_BLACKBODY_AMBIENT_C)
        elif operation == "read_abs_temp":
            read_abs = python_driver.read_status if python_driver is not None else _first_callable(
                (session, sdk), ("blackbody_read", "read_blackbody", "blackbody_read_temperature")
            )
            if read_abs is not None:
                reply = _reading_dict(read_abs())
                tracked["actual_c"] = _as_float(reply.get("actual_c"), tracked["actual_c"])
                tracked["standby"] = _as_bool(reply.get("standby"), tracked["standby"])
        elif operation == "read_ambient_temp":
            if python_driver is not None:
                if not hasattr(python_driver, "read_ambient_temp"):
                    raise RuntimeError("当前黑体驱动未提供环境温度回读")
                tracked["ambient_c"] = python_driver.read_ambient_temp()
            read_ambient = _first_callable(
                (session, sdk), ("ambient_read", "read_ambient_temp", "blackbody_ambient")
            )
            if read_ambient is not None:
                reply = _reading_dict(read_ambient())
                tracked["ambient_c"] = _as_float(reply.get("ambient_c"), tracked["ambient_c"])
        state.sync_blackbody(tracked)
        return {
            "actual_c": _as_float(tracked["actual_c"], DEFAULT_BLACKBODY_TARGET_C),
            "setpoint_c": _as_float(tracked["target_c"], DEFAULT_BLACKBODY_TARGET_C),
            "ambient_c": _as_float(tracked["ambient_c"], DEFAULT_BLACKBODY_AMBIENT_C),
            "standby": bool(tracked["standby"]),
            "operation": operation,
        }

    # -- chamber -----------------------------------------------------------
    def chamber_command(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        operation = _normalize_operation(params.get("operation"), _CHAMBER_OPERATION_ALIASES, "温箱")
        operation = operation or "read_temp"
        tracked = state.chamber()
        target = _as_float(params.get("target_c"), None)
        tolerance = _as_float(params.get("tolerance_c"), None)
        if tolerance is None:
            tolerance = _as_float(tracked.get("tolerance_c"), DEFAULT_CHAMBER_TOLERANCE_C)
        tracked["tolerance_c"] = tolerance

        bridge = getattr(session, "chamber_command", None) if session is not None else None
        if callable(bridge):
            reply = _reading_dict(bridge(dict(params)))
            if reply:
                tracked["target_c"] = _as_float(reply.get("setpoint_c", reply.get("target_c")), tracked["target_c"])
                tracked["actual_c"] = _as_float(reply.get("actual_c"), tracked["actual_c"])
                tracked["running"] = _as_bool(reply.get("running"), bool(tracked["running"]))
                result = dict(reply)
                result["operation"] = operation
                result.setdefault("actual_c", _as_float(tracked["actual_c"], DEFAULT_CHAMBER_TARGET_C))
                result.setdefault("setpoint_c", _as_float(tracked["target_c"], DEFAULT_CHAMBER_TARGET_C))
                result.setdefault("running", bool(tracked["running"]))
                result.setdefault("stable", _chamber_stable(tracked, tolerance))
                return result

        if operation == "set_temp":
            setpoint = target if target is not None else _as_float(tracked["target_c"], DEFAULT_CHAMBER_TARGET_C)
            tracked["target_c"] = setpoint
            if bool(tracked["running"]):
                tracked["actual_c"] = setpoint
        elif operation == "start":
            if target is not None:
                tracked["target_c"] = target
            tracked["running"] = True
            tracked["actual_c"] = _as_float(tracked["target_c"], DEFAULT_CHAMBER_TARGET_C)
        elif operation == "stop":
            tracked["running"] = False
        elif operation == "wait_stable":
            if bool(tracked["running"]):
                tracked["actual_c"] = _as_float(tracked["target_c"], DEFAULT_CHAMBER_TARGET_C)
        # "read_temp" only reports the tracked values.
        return {
            "actual_c": _as_float(tracked["actual_c"], DEFAULT_CHAMBER_TARGET_C),
            "setpoint_c": _as_float(tracked["target_c"], DEFAULT_CHAMBER_TARGET_C),
            "running": bool(tracked["running"]),
            "stable": _chamber_stable(tracked, tolerance),
            "operation": operation,
        }

    # -- file.export_csv ---------------------------------------------------
    def export_csv(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        path = _output_path(params, "导出 CSV ")
        rows = _resolve_rows(params.get("rows"), ctx, session)
        columns = _resolve_columns(params.get("columns"))
        append = _as_bool(params.get("append"), False)
        header, body = _csv_table(rows, columns)

        payload = bytearray()
        existing = path.read_bytes() if append and path.exists() else b""
        if existing:
            payload += existing
            if not existing.endswith((b"\n", b"\r")):
                payload += b"\r\n"
            skip_header = True
        else:
            payload += CSV_BOM
            skip_header = False
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        if header and not skip_header:
            writer.writerow(header)
        for row in body:
            writer.writerow(row)
        payload += buffer.getvalue().encode("utf-8")
        _atomic_write_bytes(path, bytes(payload))
        return {"path": str(path), "row_count": len(body), "ok": True}

    # -- file.save_raw -----------------------------------------------------
    def save_raw(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        path = _normalize_raw_path(_output_path(params, "保存 RAW 帧 "))
        if np is None:  # pragma: no cover - numpy is a declared dependency
            raise RuntimeError("保存 RAW 帧需要 NumPy")
        frames, _source = resolve_raw_frames(session, params)
        if frames is None:
            raise RuntimeError("尚未采集 RAW 数据，无法保存 .raw 帧")
        data = _to_uint16_stack(frames)
        meta_path = path.with_suffix(META_SUFFIX)
        mean_dn = float(np.asarray(data, dtype="float64").mean())
        metadata = {
            "width": int(data.shape[-1]),
            "height": int(data.shape[-2]),
            "frames": int(data.shape[0]),
            "dtype": "uint16",
            "mean_dn": mean_dn,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        _atomic_write_bytes(path, data.tobytes(order="C"))
        _atomic_write_bytes(
            meta_path,
            json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
        )
        return {
            "raw_path": str(path),
            "meta_path": str(meta_path),
            "frames": int(data.shape[0]),
            "shape": [int(value) for value in data.shape],
            "mean_dn": mean_dn,
        }

    # -- analysis.histogram ------------------------------------------------
    def histogram(_ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        if np is None:  # pragma: no cover - numpy is a declared dependency
            raise RuntimeError("灰度直方图需要 NumPy")
        bins = _as_int(params.get("bins"), DEFAULT_HISTOGRAM_BINS)
        bins = max(1, min(bins, MAX_HISTOGRAM_BINS))
        frames, _source = resolve_raw_frames(session, params)
        if frames is None:
            raise RuntimeError("尚未采集 RAW 数据，无法计算灰度直方图")
        flat = np.asarray(frames, dtype="float64").ravel()
        if flat.size == 0:  # pragma: no cover - defensive
            raise RuntimeError("RAW 数据为空，无法计算灰度直方图")
        counts, bin_edges = np.histogram(flat, bins=bins)
        return {
            "counts": [int(value) for value in counts],
            "bin_edges": [float(value) for value in bin_edges],
            "min_dn": float(flat.min()),
            "max_dn": float(flat.max()),
            "mean_dn": float(flat.mean()),
        }

    # -- analysis.frame_stats ----------------------------------------------
    def frame_stats(ctx: RunContext, params: dict[str, Any]) -> dict[str, Any]:
        """One acquired batch -> 2D mean image + 2D RMS image + over-threshold pixel counts.

        The frames are consumed **as stored by ``capture.acquire_batch``**: the capture layer
        already normalized them to the station's pixel polarity (``image.pixels_inverted``),
        so this handler must never apply a second ``65535 - x``.  It only *reports* the
        polarity the batch was normalized to, which keeps the KPI/scan curves and the live
        display reconcilable.
        """
        if np is None:  # pragma: no cover - numpy is a declared dependency
            raise RuntimeError("同批帧均值/RMS 双图需要 NumPy")
        frames, _source = resolve_raw_frames(session, params)
        if frames is None:
            raise RuntimeError("尚未采集 RAW 数据，无法计算同批帧均值/RMS 双图")
        data = np.asarray(frames, dtype="float64")
        if data.ndim == 2:
            data = data[None, ...]
        if data.ndim != 3:
            raise RuntimeError(
                f"RAW 帧形状不受支持: {tuple(int(value) for value in data.shape)}"
            )
        if data.size == 0:  # pragma: no cover - defensive
            raise RuntimeError("RAW 数据为空，无法计算同批帧均值/RMS 双图")

        mean_image = data.mean(axis=0).astype(np.float32)
        # ``std`` of a single frame is exactly 0 over the frame axis (the N == 1 fallback).
        rms_image = data.std(axis=0).astype(np.float32)
        img_min = _as_float(params.get("img_min"), None)
        # ``img_limit`` / ``rms_limit`` are the legacy parameter names still used by
        # shipped projects; the explicit ``*_max`` names keep precedence.
        img_max = _as_float(
            params.get("img_max") if params.get("img_max") is not None else params.get("img_limit"),
            None,
        )
        rms_min = _as_float(params.get("rms_min"), None)
        rms_max = _as_float(
            params.get("rms_max") if params.get("rms_max") is not None else params.get("rms_limit"),
            None,
        )
        img_over_count = _count_out_of_bounds(mean_image, img_min, img_max)
        rms_over_count = _count_out_of_bounds(rms_image, rms_min, rms_max)
        rms_mean_dn = float(rms_image.mean())
        # Distribution shape of the same mean image: three scalars (no extra image copy) so
        # an XY/PTC curve can carry a 5 %–95 % band around its median without a second pass.
        # They are published as node output values (``ctx.vars`` / ``report.vars``) like every
        # other handler key; the frozen WS-1000 output-port list stays untouched.
        p05_dn, median_dn, p95_dn = _percentiles_linear(mean_image)
        return {
            "mean_image": mean_image,
            "rms_image": rms_image,
            "mean_dn": float(mean_image.mean()),
            "rms_mean_dn": rms_mean_dn,
            # RMS^2 (variance) is drawn directly by PTC (RMS² vs Mean) without a second pass.
            "rms2_mean_dn2": float(rms_mean_dn ** 2),
            "p05_dn": p05_dn,
            "median_dn": median_dn,
            "p95_dn": p95_dn,
            "img_over_count": img_over_count,
            "rms_over_count": rms_over_count,
            "pass_check": bool(img_over_count == 0 and rms_over_count == 0),
            "frames": int(data.shape[0]),
            "shape": [int(value) for value in data.shape],
            "pixel_inverted": _batch_pixel_inverted(ctx, session, params),
        }

    return {
        "blackbody.command": blackbody_command,
        "chamber.command": chamber_command,
        "file.export_csv": export_csv,
        "file.save_raw": save_raw,
        "analysis.histogram": histogram,
        "analysis.frame_stats": frame_stats,
    }


def _batch_pixel_inverted(ctx: RunContext | None, session: Any, params: dict[str, Any]) -> bool:
    """Pixel polarity the consumed batch was already normalized to (never re-applied here).

    Lookup order keeps the capture layer the single source of truth:

    1. an explicit node param ``pixel_inverted`` (a flow may pin it for a legacy batch);
    2. the per-batch metadata recorded by ``DirectHardwareSession.batch_pixel_inverted``;
    3. the ``ctx.vars`` mirror that ``capture.acquire_batch`` publishes every run;
    4. the session-wide ``pixels_inverted`` property;
    5. ``False`` for hand-built test doubles with no polarity information.
    """
    explicit = params.get("pixel_inverted") if isinstance(params, dict) else None
    if isinstance(explicit, bool):
        return explicit
    ref = _as_text((params or {}).get("batch_ref"))
    reader = getattr(session, "batch_pixel_inverted", None) if session is not None else None
    if callable(reader):
        try:
            value = reader(ref)
        except Exception:
            value = None
        if isinstance(value, bool):
            return value
    if ctx is not None:
        for key in ("pixel_inverted", "pixels_inverted"):
            value = ctx.vars.get(key)
            if isinstance(value, bool):
                return value
    if session is not None:
        value = getattr(session, "pixels_inverted", None)
        if isinstance(value, bool):
            return value
    return False


def _percentiles_linear(image: Any, qs: tuple[float, ...] = (5.0, 50.0, 95.0)) -> tuple[float, ...]:
    """Exact linear-interpolated percentiles of one image (``np.percentile`` equivalent).

    Semantics are identical to ``np.percentile(image, list(qs))`` — the same order
    statistics and the same linear interpolation between them — but a single ``np.sort`` of
    the flattened frame is measurably cheaper than the per-quantile partitions
    ``np.percentile`` performs, which is what keeps ``analysis.frame_stats`` inside its
    2 ms budget on a 512×640 frame. Only the requested quantiles are returned, so no
    additional image-sized result is allocated beyond the transient sorted copy.
    """
    values = np.asarray(image)
    flat = np.sort(values.ravel())
    count = int(flat.size)
    if count == 0:  # pragma: no cover - defensive: callers reject empty frames first
        return tuple(float("nan") for _ in qs)
    results: list[float] = []
    for q in qs:
        position = min(max(float(q), 0.0), 100.0) / 100.0 * (count - 1)
        lower = int(math.floor(position))
        upper = min(lower + 1, count - 1)
        low_value = float(flat[lower])
        if lower == upper:
            results.append(low_value)
            continue
        results.append(low_value + (float(flat[upper]) - low_value) * (position - lower))
    return tuple(results)


def _count_out_of_bounds(image: Any, lower: float | None, upper: float | None) -> int:
    """Pixels outside ``[lower, upper]``; ``None`` bounds are disabled and never counted."""
    if lower is None and upper is None:
        return 0
    values = np.asarray(image)
    mask = np.zeros(values.shape, dtype=bool)
    if lower is not None:
        mask |= values < lower
    if upper is not None:
        mask |= values > upper
    return int(np.count_nonzero(mask))


def _chamber_stable(tracked: dict[str, Any], tolerance: float) -> bool:
    """A chamber is stable only while running and inside the tolerance band."""
    if not bool(tracked.get("running")):
        return False
    actual = _as_float(tracked.get("actual_c"), DEFAULT_CHAMBER_TARGET_C)
    setpoint = _as_float(tracked.get("target_c"), DEFAULT_CHAMBER_TARGET_C)
    return abs(actual - setpoint) <= abs(tolerance) + 1e-9


# --------------------------------------------------------------------------- CSV / RAW helpers


def _resolve_rows(value: Any, ctx: RunContext, session: Any) -> Any:
    """Resolve ``rows``; a string names a flow variable (``ctx.vars`` then ``runtime_vars``)."""
    if not isinstance(value, str):
        return value
    name = value.strip()
    if not name:
        return None
    if name in ctx.vars:
        return ctx.vars[name]
    runtime = getattr(session, "runtime_vars", None) if session is not None else None
    if isinstance(runtime, dict):
        if name in runtime:
            return runtime[name]
        for outputs in runtime.values():
            if isinstance(outputs, dict) and name in outputs:
                return outputs[name]
    raise KeyError(f"未找到导出行集变量: {name}")


def _resolve_columns(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        return [_as_text(item) for item in value if _as_text(item)]
    return []


def _csv_cell(value: Any) -> Any:
    """Spreadsheet-friendly cell: blanks for ``None``, plain text/number otherwise."""
    if value is None:
        return ""
    if isinstance(value, float) and value != value:  # NaN without importing numpy
        return ""
    if isinstance(value, (int, float)) and np is not None and not np.isfinite(float(value)):
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)
    return value


def _csv_table(rows: Any, columns: list[str]) -> tuple[list[str], list[list[Any]]]:
    """Normalize rows into ``(header, body)``.

    * dict rows -> header from ``columns`` (or the ordered union of keys); missing keys blank
    * sequence rows -> ``columns`` is used verbatim as the header when given
    * scalar rows -> a single column (header only when ``columns`` is supplied)
    A header is emitted when ``columns`` was supplied or the rows are dicts.
    """
    if rows is None:
        return list(columns), []
    if isinstance(rows, dict):
        rows = [rows]
    elif not isinstance(rows, (list, tuple)):
        rows = [rows]
    items = list(rows)
    if not items:
        return list(columns), []

    if all(isinstance(item, dict) for item in items):
        keys: list[Any] = list(columns)
        if not keys:
            keys = []
            for item in items:
                for key in item:
                    if key not in keys:
                        keys.append(key)
        header = [_as_text(key) for key in keys]
        body = [[_csv_cell(item.get(key)) for key in keys] for item in items]
        return header, body

    body: list[list[Any]] = []
    for item in items:
        if isinstance(item, (list, tuple)):
            body.append([_csv_cell(value) for value in item])
        else:
            body.append([_csv_cell(item)])
    if columns:
        return list(columns), body
    width = max(len(row) for row in body)
    if width > 1:
        return [f"column{index + 1}" for index in range(width)], body
    return [], body


def _normalize_raw_path(path: Path) -> Path:
    """Ensure ``*.raw``: keep the suffix when present, otherwise append it."""
    return path if path.suffix.lower() == RAW_SUFFIX else path.with_name(path.name + RAW_SUFFIX)


def _to_uint16_stack(frames: Any) -> Any:
    """Normalize frames to a C-contiguous little-endian ``uint16`` ``(N, H, W)`` stack."""
    if np is None:  # pragma: no cover - numpy is a declared dependency
        raise RuntimeError("保存 RAW 帧需要 NumPy")
    data = np.asarray(frames)
    if data.ndim == 2:
        data = data[None, ...]
    if data.ndim != 3:
        raise RuntimeError(f"RAW 帧形状不受支持: {tuple(int(v) for v in data.shape)}")
    if data.dtype == np.uint16:
        return np.ascontiguousarray(data, dtype="<u2")
    normalized = np.nan_to_num(np.asarray(data, dtype="float64"), nan=0.0, posinf=65535.0, neginf=0.0)
    return np.rint(np.clip(normalized, 0.0, 65535.0)).astype("<u2", copy=False)


# --------------------------------------------------------------------------- registry


def register_ws1000_instrument_modules(registry: ModuleRegistry) -> ModuleRegistry:
    """Register the WS-1000 instrument / data-operation modules (idempotent)."""
    for spec in WS1000_EXTRA_MODULES:
        if not registry.has(spec.module_id):
            registry.register(spec)
    return registry


__all__ = [
    "WS1000_EXTRA_MODULES",
    "build_ws1000_instrument_handlers",
    "register_ws1000_instrument_modules",
    "resolve_raw_frames",
]
