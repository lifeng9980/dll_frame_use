"""Shared engine for the 13 production-test purposes (2nd-class flow, FPA & component sheets).

Design boundaries
- Pure Python on top of ``Station`` / ``Bench`` / ``analysis_api`` (SDK untouched).
- No ``.raw`` archiving: synthetic frames live in a temp dir and are removed immediately.
- Every purpose runs through the strict power-cycle wrapper: off -> on -> init -> purpose -> finally off.
"""
from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
import inspect
import json
import math
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from bench import Bench, DETECTOR_STEPS, PowerReading, commands, read_profile
from ctypes import byref
import urllib.error
import urllib.request
from config_loader import load_analysis_config, load_station, validate_calc_integration_sync
from powers import check_power_off_reading
from sdk_binding import (canonical_sha256, default_sdk_dir, station_config_fingerprint,
                        traceability_metadata)
from station_core import PurposeCancelledError, Station

STATION_DIR = Path(__file__).resolve().parents[1]
USE_ROOT = STATION_DIR.parents[1]
DEFAULT_STATION = USE_ROOT / "station.json"
DEFAULT_SIM_BENCH = USE_ROOT / "config" / "bench.example.jsonc"
DEFAULT_ANALYSIS = USE_ROOT / "config" / "analysis" / "gjb_tc002a.jsonc"
# SDK libraries when the station/purpose config does not pin ``sdk_dir``.  Resolution order:
# IR_SDK_BIN_DIR -> IR_SDK_LIB_DIR -> IRSDK_DIR -> IR_SDK_ROOT -> sibling dev checkout.
SDK_RELEASE_BIN = Path(default_sdk_dir())

DETECTOR_STEPS = tuple(DETECTOR_STEPS)  # canonical order, re-exported from bench

# σ convention used for every station capture (0 = population N, 1 = sample N-1).
CAPTURE_SAMPLE_STD = 0

# Operator manual-review verdicts accepted by :func:`record_manual_review`.
REVIEW_DECISIONS = ("pass", "fail", "inconclusive")
RESTART_HISTORY_LIMIT = 20
MANUAL_REVIEW_HISTORY_LIMIT = 50

POWER_ON_I_DETECTOR_A = 0.01
POWER_ON_I_COOLER_A = 0.1
POWER_OFF_I_DETECTOR_A = 0.01
POWER_OFF_I_COOLER_A = 0.1
COOLER_ON_WAIT_S = 2.0
COOLER_OFF_WAIT_S = 1.0
DETECTOR_OFF_RETRIES = 2
COOLER_OFF_RETRIES = 2
POWER_ON_RETRIES = 2

BLACKBODY_MIN_POINTS = 30
BLACKBODY_TAIL_POINTS = 15
BLACKBODY_RT_TOL_C = 0.002
BLACKBODY_REL_TOL = 0.0004
BLACKBODY_FAST_POINTS = 6
BLACKBODY_FAST_TAIL = 4
BLACKBODY_DRIVER_MAX_C = {"pcn7-lt": 100.0, "dcn1000": 100.0}

DMM_TAIL_POINTS = 10
DMM_TOL_K = 0.01
DMM_TOL_V = 0.003
DMM_FAST_POINTS = 6
DMM_FAST_TAIL = 4
DIODE_MV_PER_K = 2.0

SIM_SIZE = 64
SIM_KNEE_DN = 55000.0
SIM_K_DN_PER_US = 1.54
SIM_TEMPORAL_NOISE_DN = 9.0
SIM_FLICKER_DN = 200.0
SIM_FLICKER_PIXELS = 5
SIM_DMM_DIODE_V = 1.080


_CANCEL_SCOPE = threading.local()
_STATION_SCOPE = threading.local()


def current_cancel_event():
    """Ambient cancellation event published by :func:`cancel_scope` (``None`` outside a suite)."""
    return getattr(_CANCEL_SCOPE, "event", None)


@contextmanager
def cancel_scope(cancel_event):
    """Publish ``cancel_event`` for nested ``run_purpose`` calls (used by the suite runner)."""
    previous = getattr(_CANCEL_SCOPE, "event", None)
    _CANCEL_SCOPE.event = cancel_event
    try:
        yield cancel_event
    finally:
        _CANCEL_SCOPE.event = previous


def current_station():
    """Ambient ``Station`` published by :func:`station_scope` (``None`` outside a scope)."""
    return getattr(_STATION_SCOPE, "station", None)


@contextmanager
def station_scope(station):
    """Publish ``station`` so nested ``build_context`` calls reuse it instead of opening a new one."""
    previous = getattr(_STATION_SCOPE, "station", None)
    _STATION_SCOPE.station = station
    try:
        yield station
    finally:
        _STATION_SCOPE.station = previous


def _wait_or_cancel(cancel_event, seconds):
    """Cancellable wait: raise :class:`PurposeCancelledError` as soon as the event is set."""
    seconds = float(seconds or 0.0)
    if seconds <= 0:
        if cancel_event is not None and cancel_event.is_set():
            raise PurposeCancelledError("操作员已取消当前目的")
        return
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise PurposeCancelledError("操作员已取消当前目的")


def check_cancelled(cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        raise PurposeCancelledError("操作员已取消当前目的")


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _json_default(value):
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.ndarray,)):
        return value.tolist()
    if isinstance(value, Path):
        return str(value)
    return str(value)


# --------------------------------------------------------------------------- criteria


def evaluate_blackbody_stability(samples, setpoint_c, *, fast=False, min_points=None,
                                 tail_points=None, rt_tol_c=None, rel_tol=None):
    """Blackbody criterion from the flow sheet: tail range below 0.002 °C (<=35) or 0.0004*Tset (>35)."""
    min_points = int(min_points if min_points is not None else (BLACKBODY_FAST_POINTS if fast else BLACKBODY_MIN_POINTS))
    tail_points = int(tail_points if tail_points is not None else (BLACKBODY_FAST_TAIL if fast else BLACKBODY_TAIL_POINTS))
    rt_tol_c = BLACKBODY_RT_TOL_C if rt_tol_c is None else float(rt_tol_c)
    rel_tol = BLACKBODY_REL_TOL if rel_tol is None else float(rel_tol)
    values = [float(v) for v in samples if v is not None and math.isfinite(float(v))]
    tolerance = rt_tol_c if float(setpoint_c) <= 35.0 else rel_tol * float(setpoint_c)
    result = {
        "criterion": "blackbody_stability",
        "setpoint_c": float(setpoint_c),
        "sample_count": len(values),
        "required_points": min_points,
        "tail_points": tail_points,
        "tolerance_c": tolerance,
        "tolerance_rule": "abs(0.002)" if float(setpoint_c) <= 35.0 else "0.0004*Tset",
        "fast_mode": bool(fast),
        "tail_range_c": None,
        "mean_c": None,
        "passed": False,
    }
    if len(values) < max(min_points, tail_points):
        return result
    tail = values[-tail_points:]
    tail_range = max(tail) - min(tail)
    result["tail_range_c"] = tail_range
    result["mean_c"] = sum(values) / len(values)
    result["passed"] = tail_range < tolerance
    return result


def evaluate_dmm_stability(samples, *, profile="FPA", fast=False, tail_points=None,
                           tol_k=None, tol_v=None, diode_mv_per_k=None):
    """DMM diode stability: FPA 0.01 K (converted via mV/K) or component 0.003 V."""
    profile = str(profile).lower()
    tail_points = int(tail_points if tail_points is not None else (DMM_FAST_TAIL if fast else DMM_TAIL_POINTS))
    diode_mv_per_k = DIODE_MV_PER_K if diode_mv_per_k is None else float(diode_mv_per_k)
    values = [float(v) for v in samples if v is not None and math.isfinite(float(v))]
    if profile == "component":
        tolerance = DMM_TOL_V if tol_v is None else float(tol_v)
        unit = "V"
    else:
        tolerance = (DMM_TOL_K if tol_k is None else float(tol_k)) * diode_mv_per_k / 1000.0
        unit = "V"
    result = {
        "criterion": "dmm_diode_stability",
        "profile": profile,
        "sample_count": len(values),
        "tail_points": tail_points,
        "tolerance": tolerance,
        "unit": unit,
        "diode_mv_per_k": diode_mv_per_k,
        "fast_mode": bool(fast),
        "tail_range": None,
        "mean": None,
        "passed": False,
    }
    if len(values) < tail_points:
        return result
    tail = values[-tail_points:]
    tail_range = max(tail) - min(tail)
    result["tail_range"] = tail_range
    result["mean"] = sum(values) / len(values)
    result["passed"] = tail_range < tolerance
    return result


def evaluate_power_on(reading, threshold_a):
    current = float(reading.get("current") or 0.0)
    ok = bool(reading.get("enabled")) and current > float(threshold_a)
    return {"phase": "on", "enabled": bool(reading.get("enabled")), "current_a": current,
            "threshold_a": float(threshold_a), "passed": ok}


def evaluate_power_off(reading, threshold_a):
    """Strict off criterion: explicit ``enabled is False`` AND finite ``abs(current) <= threshold``."""
    passed, reason, current = check_power_off_reading(reading, threshold_a)
    return {"phase": "off",
            "enabled": reading.get("enabled") if isinstance(reading, dict) else None,
            "current_a": current,
            "threshold_a": float(threshold_a),
            "reason": reason,
            "passed": bool(passed)}


# --------------------------------------------------------------------------- state file


class StateFile:
    """Cross-purpose parameter relay (Gpol0/1/3, Tint0/1/3, half_well_dn, npz paths).

    An *existing* state file is authoritative input: corrupt JSON, a non-object top level or an
    unreadable file is a hard failure.  Silently ignoring it would let a run continue with lost
    calibration parameters (Gpol0/Tint0/half_well_dn), i.e. with silently wrong measurements.
    A *missing* file is the normal first-run case and simply starts from ``initial``.
    """

    def __init__(self, path=None, initial=None):
        self.path = Path(path) if path else None
        self.values = dict(initial or {})
        if self.path is not None:
            try:
                # Only a *missing* file is the normal first-run case.  Any other failure (EACCES,
                # EISDIR, decoding, JSON) must fail loudly instead of silently dropping the
                # calibration parameters the run depends on.
                text = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = None
            if text is not None:
                try:
                    loaded = json.loads(text)
                except ValueError as exc:  # json.JSONDecodeError / UnicodeDecodeError
                    raise ValueError(
                        f"StateFile 损坏或格式无效 ({self.path}): {exc}") from exc
                if not isinstance(loaded, dict):
                    raise ValueError(
                        f"StateFile 损坏或格式无效 ({self.path}): "
                        f"顶层必须为 JSON 对象，实际为 {type(loaded).__name__}")
                self.values.update(loaded)

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def update(self, mapping):
        self.values.update(mapping)

    def save(self):
        if self.path is None:
            return None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self.path,
            json.dumps(self.values, indent=2, ensure_ascii=False, default=_json_default))
        return self.path

    def snapshot(self):
        return dict(self.values)


# --------------------------------------------------------------------------- artifacts


def _md_table(rows, headers):
    if not rows:
        return ""
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(row.get(h, "")) for h in headers) + " |")
    return "\n".join(out)


def render_report(title, summary, curves=None, notes=None):
    lines = [f"# {title}", ""]
    meta = summary.get("meta", {})
    lines += ["## 运行信息", ""]
    for key in ("purpose_id", "target", "profile", "fast_mode", "started_utc", "finished_utc", "sdk_dir"):
        if key in meta:
            lines.append(f"- {key}: `{meta[key]}`")
    if notes:
        lines += ["", "## 说明", ""] + [f"- {n}" for n in notes]
    lines += ["", "## 结果", "", "```json",
              json.dumps({k: v for k, v in summary.items() if k not in ("curves", "meta")},
                         indent=2, ensure_ascii=False, default=_json_default), "```"]
    if curves:
        headers = list(curves[0].keys())
        lines += ["", "## 曲线数据", "", _md_table(curves, headers)]
    audit = summary.get("power_cycle_audit") or []
    if audit:
        lines += ["", "## 上下电审计", "", _md_table(audit, list(audit[0].keys()))]
    return "\n".join(lines) + "\n"


def _atomic_write_text(path, text):
    """Write ``text`` atomically (temp sibling + ``os.replace``): never a torn summary.json.

    The temp sibling is removed on *any* failure, so a failed write can never leave a ``*.tmp``
    file that the packaging/verification hygiene checks would flag.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        _discard_tmp(tmp)
    return path


def _discard_tmp(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _atomic_copy(src, dst):
    """Copy ``src`` over ``dst`` atomically (temp sibling + ``os.replace``)."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        _discard_tmp(tmp)
    return dst


def _next_attempt_dir(purpose_dir):
    """Create and return the next immutable ``attempts/attempt_NNN`` directory."""
    attempts_root = Path(purpose_dir) / "attempts"
    attempts_root.mkdir(parents=True, exist_ok=True)
    index = 1
    while True:
        candidate = attempts_root / f"attempt_{index:03d}"
        try:
            candidate.mkdir()
        except FileExistsError:
            index += 1
            continue
        return candidate


def _write_curves_csv(out_dir, curves):
    fieldnames = []
    for row in curves:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    fieldnames = fieldnames or ["index"]
    normalized = [{key: row.get(key, "") for key in fieldnames} for row in curves]
    path = Path(out_dir) / "curves.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(normalized)
    return path


def write_artifacts(out_dir, stem, summary, *, curves=None, notes=None, npz_payload=None):
    """Write one immutable ``attempts/attempt_NNN`` dir plus the atomic "latest" view.

    Re-runs and retests must never destroy earlier evidence, so every call allocates a fresh
    attempt directory that keeps ``summary.json`` / ``report.md`` / ``curves.csv`` /
    ``<stem>.npz`` verbatim.  ``<out_dir>/{summary.json,report.md,curves.csv,<stem>.npz}`` is the
    operator/GUI "latest" view: stale payload files of a previous attempt are removed so a newer
    ``summary.json`` can never sit next to an older ``curves.csv``/``<stem>.npz``, and
    ``<out_dir>/latest.json`` records which attempt the view currently represents.
    """
    out_dir = Path(out_dir)
    attempt_dir = _next_attempt_dir(out_dir)
    summary["attempt_id"] = attempt_dir.name
    summary["attempt_dir"] = str(attempt_dir)
    if notes:
        # Persisted so a later ``record_manual_review`` can re-render an identical report.md.
        summary["notes"] = list(notes)

    npz_name = (stem + ".npz") if stem else "cache.npz"
    payload_names = []
    if curves is not None:
        payload_names.append(("curves_csv", "curves.csv"))
    if npz_payload is not None:
        payload_names.append(("npz", npz_name))
    latest_json = out_dir / "latest.json"
    latest = {key: str(out_dir / name) for key, name in payload_names}
    latest["summary_json"] = str(out_dir / "summary.json")
    latest["report_md"] = str(out_dir / "report.md")
    latest["latest_json"] = str(latest_json)
    written = {key: str(attempt_dir / name) for key, name in payload_names}
    written["summary_json"] = str(attempt_dir / "summary.json")
    written["report_md"] = str(attempt_dir / "report.md")
    written["attempt_dir"] = str(attempt_dir)
    written["latest"] = latest
    summary.setdefault("artifacts", {}).update(written)

    if curves is not None:
        summary["curves"] = list(curves)
        _write_curves_csv(attempt_dir, curves)
    if npz_payload is not None:
        save_npz_atomic(attempt_dir / npz_name, npz_payload)

    summary_text = json.dumps(summary, indent=2, ensure_ascii=False, default=_json_default)
    report_text = render_summary_report(summary, stem=stem)
    _atomic_write_text(attempt_dir / "summary.json", summary_text)
    _atomic_write_text(attempt_dir / "report.md", report_text)

    # Latest view consistency: drop payload files this attempt did not produce.
    _drop_stale_latest_payloads(out_dir, stem=stem, curves=curves, npz_payload=npz_payload)
    for key, _name in payload_names:
        _atomic_copy(written[key], latest[key])
    _atomic_write_text(latest["summary_json"], summary_text)
    _atomic_write_text(latest["report_md"], report_text)
    # Manifest last: it only ever names an attempt whose files are all on disk.
    _write_json_atomic(latest_json, {
        "purpose_id": (summary.get("meta") or {}).get("purpose_id"),
        "attempt_id": attempt_dir.name,
        "attempt_dir": str(attempt_dir),
        "summary_json": written["summary_json"],
        "report_md": written["report_md"],
        "curves_csv": written.get("curves_csv"),
        "npz": written.get("npz"),
        "latest": dict(latest),
        "updated_utc": utc_now(),
    })
    return written


def _drop_stale_latest_payloads(out_dir, *, stem, curves, npz_payload):
    """Remove latest-view payload files the current attempt did not produce."""
    stale = []
    if curves is None:
        stale.append(Path(out_dir) / "curves.csv")
    if npz_payload is None:
        stale.append(Path(out_dir) / ((stem + ".npz") if stem else "cache.npz"))
    for path in stale:
        _discard_tmp(path)
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def render_summary_report(summary, *, stem=None, curves=None, notes=None):
    """Render ``report.md`` from a summary (the single source for both write paths)."""
    meta = summary.get("meta") or {}
    title = meta.get("title") or stem or meta.get("purpose_id") or "purpose"
    if curves is None:
        curves = summary.get("curves")
    if notes is None and isinstance(summary.get("notes"), list):
        notes = summary["notes"]
    return render_report(title, summary, curves=curves, notes=notes)


# --------------------------------------------------------------------------- capture results


@dataclass
class CaptureResult:
    integration_us: int
    frame_hz: int
    gpol_v: float
    frames: int
    mean_dn: float
    temporal_noise_dn: float
    spatial_rms_dn: float
    min_dn: float
    max_dn: float
    saturated_fraction: float
    mean_map: np.ndarray = field(repr=False)
    noise_map: np.ndarray = field(repr=False)
    pixels: np.ndarray | None = field(default=None, repr=False)
    started_mono_ns: int = 0

    def to_summary(self):
        return {
            "integration_us": self.integration_us,
            "frame_hz": self.frame_hz,
            "gpol_v": round(float(self.gpol_v), 6),
            "frames": self.frames,
            "mean_dn": round(float(self.mean_dn), 4),
            "temporal_noise_dn": round(float(self.temporal_noise_dn), 4),
            "spatial_rms_dn": round(float(self.spatial_rms_dn), 4),
            "min_dn": round(float(self.min_dn), 4),
            "max_dn": round(float(self.max_dn), 4),
            "saturated_fraction": round(float(self.saturated_fraction), 6),
        }


def _result_from_maps(integration_us, frame_hz, gpol_v, frames, mean_map, noise_map, summary, pixels, mono):
    sat_threshold = 65535.0 * 0.995
    saturated = float(np.mean(mean_map >= sat_threshold)) if mean_map.size else 0.0
    return CaptureResult(
        integration_us=int(integration_us),
        frame_hz=int(frame_hz),
        gpol_v=float(gpol_v),
        frames=int(frames),
        mean_dn=float(summary[0]),
        temporal_noise_dn=float(summary[1]),
        spatial_rms_dn=float(np.sqrt(np.mean((mean_map - float(np.mean(mean_map))) ** 2))) if mean_map.size else 0.0,
        min_dn=float(np.min(pixels)) if pixels is not None else float(np.min(mean_map)),
        max_dn=float(np.max(pixels)) if pixels is not None else float(np.max(mean_map)),
        saturated_fraction=saturated,
        mean_map=np.asarray(mean_map, dtype=np.float64),
        noise_map=np.asarray(noise_map, dtype=np.float64),
        pixels=pixels,
        started_mono_ns=int(mono),
    )


# --------------------------------------------------------------------------- synthetic model


_PRNU_CACHE = {}


def _prnu_maps(size):
    if size not in _PRNU_CACHE:
        rng = np.random.default_rng(20261127)
        prnu = 1.0 + 0.03 * rng.standard_normal((size, size))
        fpn = 200.0 * rng.standard_normal((size, size))
        flicker = np.zeros(size * size, dtype=bool)
        flicker[rng.choice(size * size, size=SIM_FLICKER_PIXELS, replace=False)] = True
        _PRNU_CACHE[size] = (prnu, fpn, flicker.reshape(size, size))
    return _PRNU_CACHE[size]


def sim_response_dn(integration_us, gpol_v, blackbody_c, *, k=SIM_K_DN_PER_US):
    """Monotonic, integration-linear response with a soft knee above 55000 DN."""
    bb_factor = 1.0 + max(0.0, float(blackbody_c) - 20.0) / 50.0
    gpol_factor = 1.0 / max(0.1, float(gpol_v))
    raw = float(k) * float(integration_us) * bb_factor * gpol_factor
    if raw > SIM_KNEE_DN:
        raw = SIM_KNEE_DN + 0.02 * (raw - SIM_KNEE_DN)
    return raw


def synthesize_frames(*, integration_us, gpol_v, blackbody_c, frames, size=SIM_SIZE):
    prnu, fpn, flicker = _prnu_maps(size)
    level = sim_response_dn(integration_us, gpol_v, blackbody_c)
    mean_map = level * prnu + fpn
    seed = (int(level * 1000) ^ int(float(gpol_v) * 1000) ^ int(integration_us) ^ int(frames)) & 0x7FFFFFFF
    rng = np.random.default_rng(seed)
    out = np.empty((int(frames), size, size), dtype=np.float64)
    for index in range(int(frames)):
        frame = mean_map + SIM_TEMPORAL_NOISE_DN * rng.standard_normal((size, size))
        frame[flicker] += SIM_FLICKER_DN
        out[index] = frame
    np.clip(out, 0.0, 65535.0, out=out)
    return out.astype(np.uint16)


# --------------------------------------------------------------------------- providers


def _timing_settings(ctx, integration_us, frame_hz, settings=None):
    """ctx.settings + declared overrides + (integration_us, frame_hz), defaulting ``empty_us``.

    ``empty_us`` is derived from the frame rate only when the caller did not declare an explicit
    override, so a replay point can pin the exact register value the detector must see.
    """
    integration_us, frame_hz = int(integration_us), int(frame_hz)
    overrides = dict(settings or {})
    merged = dict(ctx.settings)
    merged.update(overrides)
    merged.update(integration_us=integration_us, frame_hz=frame_hz)
    if "empty_us" not in overrides:
        merged["empty_us"] = max(0, 1_000_000 // frame_hz - integration_us)
    return merged


class SimProvider:
    """Synthetic FPA target: model -> temp RAW -> real IR_station/IR_analysis C ABI."""

    name = "sim-fpa"

    def __init__(self, sdk_dir=None, *, size=SIM_SIZE, control_port=None, use_server=False):
        self.sdk_dir = Path(sdk_dir or SDK_RELEASE_BIN)
        self.size = int(size)
        self.control_port = int(control_port) if control_port is not None else None
        self.use_server = bool(use_server)
        self.blackbody_target_c = 20.0
        self.blackbody_actual_c = 20.0
        self.dmm_voltage_v = SIM_DMM_DIODE_V
        self.dmm_jitter_v = 0.0
        self._dmm_tick = 0
        self.gpol_v = 1.0
        self.integration_us = 1000
        self.frame_hz = 50
        self._bench = None

    # ---- virtual-bench plumbing
    def _station_bench(self, ctx):
        return ctx.station.bench()

    def _role_device(self, ctx, role_name):
        role = ctx.role(role_name)
        dev_id = role.get("device") if role else None
        if dev_id is None:
            raise RuntimeError(f"虚拟台架模式需要配置 {role_name} 设备")
        return dev_id, ctx.device(dev_id)

    def prepare(self, ctx):
        # Program the IT6332A channel limits before the power-cycle precheck (virtual default is 1.0 A).
        if not self.use_server:
            return
        cool_role = ctx.role("cooler_power") or {}
        det_role = ctx.role("detector_power") or {}
        dev_id = det_role.get("device") or cool_role.get("device")
        if dev_id is None:
            return
        bench = self._station_bench(ctx)
        handle = bench.open_device(dev_id, ctx.device(dev_id))
        reading = PowerReading()
        for role, default_channel, default_amps in ((cool_role, 1, 2.0), (det_role, 2, 1.5)):
            if not role:
                continue
            channel = int(role.get("channel") or default_channel)
            volts = float(role.get("expected_voltage_v", 12.0))
            amps = float(role.get("expected_current_a", default_amps))
            bench.call("IR_SetPowerChannel", handle, channel, volts, amps, byref(reading))
            ctx.log(f"[sim] IR_SetPowerChannel CH{channel} {volts:.2f}V/{amps:.3f}A")

    def _server_state(self):
        if self.control_port is None:
            raise RuntimeError("SimProvider(use_server=True) 需要 control_port")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(f"http://127.0.0.1:{self.control_port}/state")
        try:
            with opener.open(request, timeout=5) as reply:
                return json.loads(reply.read().decode("utf-8"))
        except (urllib.error.URLError, OSError) as err:
            raise RuntimeError(f"无法读取虚拟台架 /state: {err}") from err

    # blackbody / dmm
    def set_blackbody(self, ctx, target_c):
        if self.use_server:
            dev_id, dev_cfg = self._role_device(ctx, "blackbody")
            setpoint = self._station_bench(ctx).set_blackbody(dev_id, dev_cfg, float(target_c))
            self.blackbody_target_c = float(target_c)
            self.blackbody_actual_c = float(setpoint)
            ctx.log(f"[sim] IR_SetBlackbody {target_c:.3f} °C -> {self.blackbody_actual_c:.3f}")
            return {"actual_c": self.blackbody_actual_c, "setpoint_c": self.blackbody_actual_c, "stable": True}
        self.blackbody_target_c = float(target_c)
        self.blackbody_actual_c = float(target_c)
        ctx.log(f"[sim] blackbody setpoint -> {target_c:.3f} °C")
        return {"actual_c": self.blackbody_actual_c, "setpoint_c": self.blackbody_target_c, "stable": True}

    def read_blackbody(self, ctx):
        if self.use_server:
            dev_id, dev_cfg = self._role_device(ctx, "blackbody")
            return self._station_bench(ctx).read_blackbody(dev_id, dev_cfg)
        return {"actual_c": self.blackbody_actual_c, "setpoint_c": self.blackbody_target_c, "stable": True}

    def read_dmm(self, ctx):
        if self.use_server:
            dev_id, dev_cfg = self._role_device(ctx, "dmm")
            return float(self._station_bench(ctx).read_dmm(dev_id, dev_cfg))
        value = float(self.dmm_voltage_v)
        if self.dmm_jitter_v:
            value += self.dmm_jitter_v if self._dmm_tick % 2 else -self.dmm_jitter_v
            self._dmm_tick += 1
        return value

    # detector knobs
    def initialize(self, ctx):
        if self.use_server:
            ctx.log("[sim] detector initialisation over COM16 (6 steps / 25 commands)")
            dev_id, dev_cfg = ctx.detector_device()
            bench = self._station_bench(ctx)
            for step in ctx.steps:
                bench.apply(commands(step, ctx.settings, ctx.profile_data), ctx.log, dev_id, dev_cfg)
            return
        ctx.log("[sim] detector initialisation skipped (synthetic RAW replay)")

    def set_gpol(self, ctx, gpol_v):
        self.gpol_v = float(gpol_v)
        if self.use_server:
            dev_id, dev_cfg = ctx.detector_device()
            self._station_bench(ctx).set_detector_gpol(dev_id, dev_cfg, float(gpol_v))

    def apply_timing(self, ctx, integration_us, frame_hz, settings=None):
        self.integration_us = int(integration_us)
        self.frame_hz = int(frame_hz)
        if self.use_server:
            dev_id, dev_cfg = ctx.detector_device()
            merged = _timing_settings(ctx, integration_us, frame_hz, settings)
            self._station_bench(ctx).apply(commands("timing", merged, ctx.profile_data),
                                           ctx.log, dev_id, dev_cfg)

    def close(self):
        if self._bench is not None:
            try:
                self._bench.close()
            except Exception:  # pragma: no cover
                pass
            self._bench = None

    def capture(self, ctx, *, integration_us, frame_hz, gpol_v, frames, discard, keep=False):
        if self.use_server:
            state = self._server_state()
            detector = state.get("detector") or {}
            power = state.get("power") or {}
            outputs = power.get("output") or []
            if not detector.get("powered"):
                raise RuntimeError("虚拟台架 state.detector.powered=False，拒绝合成采集")
            if len(outputs) < 2 or not outputs[1]:
                raise RuntimeError("虚拟台架 state.power.output[1]=False（探测器通道未上电），拒绝合成采集")
            self.set_gpol(ctx, gpol_v)
            overrides = ctx.timing_override_for(integration_us, frame_hz)
            if overrides:
                self.apply_timing(ctx, integration_us, frame_hz, settings=overrides)
            else:
                self.apply_timing(ctx, integration_us, frame_hz)
            state = self._server_state()
            detector = state.get("detector") or {}
            blackbody = state.get("blackbody") or {}
            if blackbody.get("actual_c") is not None:
                self.blackbody_actual_c = float(blackbody["actual_c"])
            integration_us = int(detector.get("integration_us") or integration_us)
            gpol_v = float(detector.get("gpol_v") if detector.get("gpol_v") is not None else gpol_v)
        total = int(frames) + int(discard)
        data = synthesize_frames(integration_us=integration_us, gpol_v=gpol_v,
                                 blackbody_c=self.blackbody_actual_c, frames=total, size=self.size)
        tmp = Path(tempfile.mkdtemp(prefix="ir_purpose_raw_"))
        try:
            (tmp / "frames.raw").write_bytes(data.tobytes())
            with (tmp / "frames.csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                                 "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
                for index in range(total):
                    writer.writerow([index, self.size, self.size, self.size * 2, "RAW16_LE", 16, "little",
                                     index + 1, (index + 1) * 20_000_000, 1, 0])
            if self._bench is None:
                self._bench = Bench({"sdk_dir": str(self.sdk_dir), "raw_source": str(tmp), "camera": "FX3"})
            else:
                self._bench.config["raw_source"] = str(tmp)
            pixels, _stamps, mean_map, noise_map, summary, mono = self._bench.capture_with_maps(
                int(frames), int(discard), sample_std=CAPTURE_SAMPLE_STD, keep=bool(keep))
        finally:
            if self._bench is not None:
                try:
                    self._bench.close_camera()
                except Exception:  # pragma: no cover
                    pass
            shutil.rmtree(tmp, ignore_errors=True)
        return _result_from_maps(integration_us, frame_hz, gpol_v, frames, mean_map, noise_map, summary,
                                 pixels if keep else None, mono)


class LiveProvider:
    """Real bench: detector serial writes + FX3 capture through the single guarded ``Station`` path."""

    name = "live"

    @staticmethod
    def _station_op(ctx, name):
        """Unified ``Station`` hardware method, or ``None`` for a legacy test stub.

        Lightweight mock/stub stations in the unit tests only expose ``bench()``; they keep working
        through the explicit fallback while every production path goes through ``Station``.
        """
        return getattr(ctx.station, name, None)

    def initialize(self, ctx):
        ctx.log("[live] detector initialisation (6 steps)")
        method = self._station_op(ctx, "initialize_detector")
        if method is not None:
            method(ctx.steps, ctx.settings, ctx.profile_data, log_fn=ctx.log,
                   cancel_event=getattr(ctx, "cancel_event", None))
        else:
            det_id, det_cfg = ctx.detector_device()
            bench = ctx.station.bench()
            for step in ctx.steps:
                wire = commands(step, ctx.settings, ctx.profile_data)
                bench.apply(wire, ctx.log, det_id, det_cfg)
        ctx.state.set("detector_initialized", True)

    def set_gpol(self, ctx, gpol_v):
        method = self._station_op(ctx, "set_gpol")
        if method is not None:
            return method(float(gpol_v), cancel_event=getattr(ctx, "cancel_event", None))
        det_id, det_cfg = ctx.detector_device()
        return ctx.station.bench().set_detector_gpol(det_id, det_cfg, float(gpol_v))

    def apply_timing(self, ctx, integration_us, frame_hz, settings=None):
        merged = _timing_settings(ctx, integration_us, frame_hz, settings)
        method = self._station_op(ctx, "apply_timing")
        if method is not None:
            return method(merged, ctx.profile_data, log_fn=ctx.log,
                          cancel_event=getattr(ctx, "cancel_event", None))
        det_id, det_cfg = ctx.detector_device()
        wire = commands("timing", merged, ctx.profile_data)
        return ctx.station.bench().apply(wire, ctx.log, det_id, det_cfg)

    def capture(self, ctx, *, integration_us, frame_hz, gpol_v, frames, discard, keep=False):
        self.set_gpol(ctx, gpol_v)
        overrides = ctx.timing_override_for(integration_us, frame_hz)
        if overrides:
            self.apply_timing(ctx, integration_us, frame_hz, settings=overrides)
        else:
            self.apply_timing(ctx, integration_us, frame_hz)
        method = self._station_op(ctx, "capture_measurement")
        if method is not None:
            result = method(int(frames), int(discard), sample_std=CAPTURE_SAMPLE_STD,
                            keep_pixels=bool(keep))
        else:
            result = ctx.station.bench().capture_with_maps(
                int(frames), int(discard), sample_std=CAPTURE_SAMPLE_STD, keep=bool(keep))
        pixels, _stamps, mean_map, noise_map, summary, mono = result
        return _result_from_maps(integration_us, frame_hz, gpol_v, frames, mean_map, noise_map, summary,
                                 pixels if keep else None, mono)


# --------------------------------------------------------------------------- context


@dataclass
class PurposeOptions:
    target: str = "sim-fpa"
    profile: str = "FPA"
    out_dir: Path = Path("runs/purposes")
    state_file: Path | None = None
    use_hub: bool = False
    control_port: int = 29101
    fast: bool = False
    skip: bool = False
    power_wait_s: float = COOLER_ON_WAIT_S
    frames: int = 0
    discard: int | None = None
    station: Path = DEFAULT_STATION
    sim_bench: Path = DEFAULT_SIM_BENCH
    analysis_config: Path = DEFAULT_ANALYSIS
    sdk_dir: Path | None = None


class PurposeContext:
    def __init__(self, options, station, provider, state, log=None, cancel_event=None,
                 owns_station=True):
        self.options = options
        self.station = station
        self.provider = provider
        self.state = state
        self._log_fn = log
        self.cancel_event = cancel_event
        # ``False`` when the Station was injected (GUI authoritative session): never close it.
        self.owns_station = bool(owns_station)
        self.audit = []
        # Populated by run_with_power_cycle when a shutdown (power-off) step fails.
        self.cleanup_error = None
        # Last explicitly declared timing overrides, replayed by capture() so ``empty_us`` survives.
        self._timing_overrides = None
        self.profile_data = read_profile(self.config.get("profile"))
        self.steps = list(self.config.get("steps") or DETECTOR_STEPS)
        self.settings = dict(self.config.get("settings") or {})
        self.sdk_dir = Path(self.config.get("sdk_dir") or (options.sdk_dir or SDK_RELEASE_BIN))
        self.blackbody_c = float(state.get("blackbody_c", 20.0))
        # Context-scoped simulated blackbody for a reused Station without a ``blackbody`` role.
        # ``None`` until first use so a configured bench never opens a loopback socket.
        self._bb_fallback = None
        self._bb_requested_c = None
        self._bb_effective_c = None
        self._bb_clamped = False
        self._bb_driver_max_c = None

    # ---- logging / config helpers
    def log(self, message):
        if self._log_fn is not None:
            self._log_fn(str(message))
        else:
            print(message, flush=True)

    @property
    def config(self):
        return self.station.config

    @property
    def fast(self):
        return bool(self.options.fast)

    # ---- cancellation
    def resolve_cancel_event(self, cancel_event=None):
        return self.cancel_event if cancel_event is None else cancel_event

    def check_cancel(self, cancel_event=None):
        check_cancelled(self.resolve_cancel_event(cancel_event))

    # Canonical spelling used by the purpose engine / power-cycle wrapper.
    check_cancelled = check_cancel

    def wait_interval(self, seconds, *, cancel_event=None):
        """Cancellable wait (the only sleep allowed in the purpose engine)."""
        _wait_or_cancel(self.resolve_cancel_event(cancel_event), seconds)

    def role(self, name):
        return (self.config.get("roles") or {}).get(name) or {}

    def device(self, name):
        return (self.config.get("devices") or {}).get(name) or {}

    def detector_device(self):
        role = self.role("detector")
        dev_id = role.get("device")
        if dev_id is None:
            raise RuntimeError("工位配置缺少 detector 设备")
        return dev_id, self.device(dev_id)

    def default_frames(self, default=8):
        if self.options.frames:
            return int(self.options.frames)
        if self.fast:
            return min(int(default), int(self.settings.get("frames") or default) if self.settings else default)
        return int(self.settings.get("frames") or default)

    def default_discard(self, default=12):
        return int(default if self.options.discard is None else self.options.discard)

    # ---- power / detector lifecycle primitives
    def power(self, role):
        return self.station.supply(role).read()

    def output(self, role, enabled):
        return self.station.output(role, enabled).get(role)

    def close_detector(self):
        self.station.close_detector_connections()

    def initialize(self):
        self.check_cancelled()
        self._timing_overrides = None
        self.provider.initialize(self)

    @staticmethod
    def _call_station_hw(method, *args, **kwargs):
        """Call a unified ``Station`` hardware method, dropping kwargs a legacy stub lacks."""
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):  # pragma: no cover - builtins / C callables
            parameters = {}
        accepts_extra = any(parameter.kind is inspect.Parameter.VAR_KEYWORD
                            for parameter in parameters.values())
        accepted = {} if accepts_extra else {
            key: value for key, value in kwargs.items() if key in parameters}
        return method(*args, **accepted)

    def set_gpol(self, gpol_v):
        """Re-apply the detector GPOL bias (provider override or the single guarded Station path)."""
        self.check_cancelled()
        provider_set = getattr(self.provider, "set_gpol", None)
        if provider_set is not None:
            return provider_set(self, float(gpol_v))
        method = getattr(self.station, "set_gpol", None)
        if method is not None:
            return self._call_station_hw(method, float(gpol_v), cancel_event=self.cancel_event)
        det_id, det_cfg = self.detector_device()
        return self.station.bench().set_detector_gpol(det_id, det_cfg, float(gpol_v))

    def apply_timing(self, integration_us, frame_hz, settings=None):
        """Re-apply integration/frame timing exactly once.

        ``settings`` carries extra timing overrides (``empty_us`` / clock …).  The provider timing
        hook owns the detector write path and merges ``ctx.settings`` + overrides internally; only
        when no provider hook exists is the timing frame written through the SDK C ABI here.
        """
        self.check_cancelled()
        integration_us, frame_hz = int(integration_us), int(frame_hz)
        overrides = dict(settings or {})
        if overrides:
            self._timing_overrides = ((integration_us, frame_hz), dict(overrides))
        else:
            self._timing_overrides = None
        provider_apply = getattr(self.provider, "apply_timing", None)
        if provider_apply is not None:
            parameters = inspect.signature(provider_apply).parameters
            accepts_settings = "settings" in parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            if accepts_settings:
                return provider_apply(self, integration_us, frame_hz, settings=overrides)
            if overrides:
                # Never silently drop declared overrides on a legacy provider stub.
                raise TypeError("provider.apply_timing does not accept settings overrides")
            return provider_apply(self, integration_us, frame_hz)
        if self.role("detector").get("device") is None:
            return None
        merged = _timing_settings(self, integration_us, frame_hz, overrides)
        method = getattr(self.station, "apply_timing", None)
        if method is not None:
            return self._call_station_hw(method, merged, self.profile_data, log_fn=self.log,
                                         cancel_event=self.cancel_event)
        det_id, det_cfg = self.detector_device()
        return self.station.bench().apply(commands("timing", merged, self.profile_data),
                                          self.log, det_id, det_cfg)

    def timing_override_for(self, integration_us, frame_hz):
        """Declared timing overrides matching this capture (``None`` when none were declared)."""
        if self._timing_overrides is None:
            return None
        key, overrides = self._timing_overrides
        return dict(overrides) if key == (int(integration_us), int(frame_hz)) else None

    # ---- blackbody / dmm
    def has_blackbody_role(self):
        return bool((self.config.get("roles") or {}).get("blackbody"))

    def blackbody_fallback(self):
        """Return ``(device_id, device_cfg)`` for the context-scoped simulated blackbody.

        A reused authoritative ``Station`` (GUI session) may have been loaded from a config without
        a ``blackbody`` role (the tracked ``station.json``).  The purpose engine then talks to an
        in-process simulated blackbody only, without mutating ``station.config``/``ownership``.
        """
        if self._bb_fallback is None:
            self._bb_fallback = sim_blackbody_device()
        return self._bb_fallback

    def prepare_blackbody_fallback(self):
        """Start the fallback eagerly so a live run fails before any power change."""
        return self.blackbody_fallback()

    def close_blackbody_fallback(self):
        """Evict the cached fallback device handle so a restarted simulator is really reopened.

        The fallback simulator binds a new TCP port on every start; keeping the previous ``bb_sim``
        handle would point at a dead port for the next purpose in the same reused ``Station``.
        """
        if self._bb_fallback is None:
            return False
        device_id = self._bb_fallback[0]
        self._bb_fallback = None
        sdk = getattr(self.station, "sdk", None)
        close_device = getattr(sdk, "close_device", None) if sdk is not None else None
        if not callable(close_device):
            return False
        return bool(close_device(device_id))

    def _fallback_blackbody(self, setpoint_c=None):
        """Read (``setpoint_c is None``) or set the context-scoped simulated blackbody."""
        device_id, device_cfg = self.blackbody_fallback()
        bench = self.station.bench()
        if setpoint_c is None:
            return bench.read_blackbody(device_id, device_cfg)
        return bench.set_blackbody(device_id, device_cfg, float(setpoint_c))

    def _resolve_blackbody_setpoint(self, target_c):
        requested = float(target_c)
        if isinstance(self.provider, SimProvider) and not self.provider.use_server:
            return requested, False, None
        bb_role = self.role("blackbody")
        bb_id = bb_role.get("device")
        bb_dev = self.device(bb_id) if bb_id else {}
        driver = bb_dev.get("driver")
        max_c = BLACKBODY_DRIVER_MAX_C.get(driver)
        if max_c is not None and requested > max_c:
            if self.fast or self.options.target == "sim-fpa" or bb_dev.get("source") == "simulated":
                self.log(f"[warn] 黑体驱动 {driver} 软件上限 {max_c:.1f} °C < 目标 {requested:.1f} °C，"
                         f"按上限 {max_c:.1f} °C 控温并记录 clamped=True")
                return float(max_c), True, float(max_c)
            raise ValueError(
                f"黑体目标 {requested:.1f} °C 超过 {driver} 软件上限 {max_c:.1f} °C；"
                "非 --fast 实测请改用高温黑体/人工控温或显式覆盖目标"
            )
        return requested, False, float(max_c) if max_c is not None else None

    def set_blackbody(self, target_c):
        target_c = float(target_c)
        effective_c, clamped, max_c = self._resolve_blackbody_setpoint(target_c)
        self._bb_requested_c = target_c
        self._bb_effective_c = effective_c
        self._bb_clamped = clamped
        self._bb_driver_max_c = max_c
        provider_set = getattr(self.provider, "set_blackbody", None)
        if provider_set is not None:
            reading = provider_set(self, effective_c)
        else:
            bb_role = self.role("blackbody")
            bb_id = bb_role.get("device")
            method = getattr(self.station, "set_blackbody", None)
            if not self.has_blackbody_role():
                # No blackbody role on the authoritative station: context-scoped simulated device.
                reading = self._fallback_blackbody(effective_c)
            elif method is not None:
                reading = method(effective_c)
            else:
                reading = self.station.bench().set_blackbody(bb_id, self.device(bb_id), effective_c)
        if not isinstance(reading, dict):
            val = float(reading if reading is not None else effective_c)
            reading = {"actual_c": val, "setpoint_c": val, "stable": True}
        else:
            reading = dict(reading)
        reading["requested_c"] = target_c
        reading["effective_setpoint_c"] = float(effective_c)
        reading["clamped"] = bool(clamped)
        if max_c is not None:
            reading["driver_max_c"] = float(max_c)
        self.blackbody_c = float(reading.get("actual_c", effective_c))
        self.state.set("blackbody_c", self.blackbody_c)
        return reading

    def read_blackbody(self):
        provider_read = getattr(self.provider, "read_blackbody", None)
        if provider_read is not None:
            reading = provider_read(self)
        else:
            method = getattr(self.station, "read_blackbody", None)
            if not self.has_blackbody_role():
                reading = self._fallback_blackbody()
            elif method is not None:
                reading = method()
            else:
                bb_role = self.role("blackbody")
                bb_id = bb_role.get("device")
                reading = self.station.bench().read_blackbody(bb_id, self.device(bb_id))
        if isinstance(reading, dict) and reading.get("actual_c") is not None:
            self.blackbody_c = float(reading["actual_c"])
        return reading

    def read_dmm(self):
        provider_read = getattr(self.provider, "read_dmm", None)
        if provider_read is not None:
            return float(provider_read(self))
        method = getattr(self.station, "read_dmm", None)
        if method is not None:
            return float(method())
        dmm_role = self.role("dmm")
        dmm_id = dmm_role.get("device")
        if dmm_id is None:
            raise RuntimeError("工位配置缺少 dmm 设备，无法读取 DMM")
        return float(self.station.bench().read_dmm(dmm_id, self.device(dmm_id)))

    def sample_blackbody(self, *, points, interval_s):
        out = []
        for index in range(int(points)):
            reading = self.read_blackbody()
            out.append(float(reading["actual_c"]))
            if index + 1 < int(points) and interval_s > 0:
                self.wait_interval(float(interval_s))
        return out

    def sample_dmm(self, *, points, interval_s):
        out = []
        for index in range(int(points)):
            out.append(self.read_dmm())
            if index + 1 < int(points) and interval_s > 0:
                self.wait_interval(float(interval_s))
        return out

    def wait_blackbody(self, setpoint_c, *, timeout_s=600.0, interval_s=None, criteria_kwargs=None,
                       cancel_event=None):
        cancel_event = self.resolve_cancel_event(cancel_event)
        fast = self.fast
        interval_s = 0.05 if interval_s is None else float(interval_s)
        requested_c = float(setpoint_c)
        clamped_match = (
            self._bb_clamped
            and self._bb_requested_c is not None
            and abs(requested_c - self._bb_requested_c) < 1e-6
        )
        effective = float(self._bb_effective_c) if clamped_match else requested_c
        points = int((criteria_kwargs or {}).get("min_points") or (BLACKBODY_FAST_POINTS if fast else BLACKBODY_MIN_POINTS))
        deadline = time.monotonic() + float(timeout_s)
        samples = []
        result = None
        check_cancelled(cancel_event)
        while True:
            samples.append(float(self.read_blackbody()["actual_c"]))
            # A cancel arriving during the read must not be reported as a stability verdict.
            check_cancelled(cancel_event)
            result = evaluate_blackbody_stability(samples, effective, fast=fast, **(criteria_kwargs or {}))
            if clamped_match:
                result["requested_c"] = requested_c
                result["effective_setpoint_c"] = effective
                result["clamped"] = True
                result["driver_max_c"] = self._bb_driver_max_c
            if result["passed"]:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError(f"黑体 {effective:.2f} °C 稳定超时: {json.dumps(result, ensure_ascii=False)}")
            if len(samples) > max(4000, points * 4):
                samples = samples[-max(points * 2, 64):]
            _wait_or_cancel(cancel_event, interval_s)

    def wait_dmm_stable(self, *, timeout_s, interval_s=None, criteria_kwargs=None,
                        alarm_on_timeout=False, cancel_event=None):
        cancel_event = self.resolve_cancel_event(cancel_event)
        fast = self.fast
        interval_s = 0.05 if interval_s is None else float(interval_s)
        points = int((criteria_kwargs or {}).get("tail_points") or (DMM_FAST_POINTS if fast else DMM_TAIL_POINTS))
        deadline = time.monotonic() + float(timeout_s)
        samples = []
        check_cancelled(cancel_event)
        while True:
            samples.append(self.read_dmm())
            # A cancel arriving during the read must not be reported as a stability verdict.
            check_cancelled(cancel_event)
            result = evaluate_dmm_stability(samples, profile=self.options.profile, fast=fast, **(criteria_kwargs or {}))
            if result["passed"]:
                return result
            if time.monotonic() >= deadline:
                if alarm_on_timeout:
                    result["alarm"] = True
                    result["alarm_reason"] = "dmm_stable_timeout_fast_mode"
                    self.log(f"[warn] DMM 温稳超时（--fast 容错继续）: {json.dumps(result, ensure_ascii=False)}")
                    return result
                raise TimeoutError(f"DMM 温稳超时: {json.dumps(result, ensure_ascii=False)}")
            if len(samples) > max(4000, points * 4):
                samples = samples[-max(points * 2, 64):]
            _wait_or_cancel(cancel_event, interval_s)

    # ---- capture
    def capture(self, *, integration_us, frame_hz, gpol_v, frames=None, discard=None, keep=False):
        self.check_cancelled()
        frames = int(frames if frames is not None else self.default_frames())
        discard = int(discard if discard is not None else self.default_discard())
        return self.provider.capture(self, integration_us=int(integration_us), frame_hz=int(frame_hz),
                                     gpol_v=float(gpol_v), frames=frames, discard=discard, keep=keep)

    # ---- artifact helpers
    def out_dir(self, purpose_id):
        return Path(self.options.out_dir) / purpose_id

    def write(self, purpose_id, title, summary, *, curves=None, notes=None, npz_payload=None):
        return write_artifacts(self.out_dir(purpose_id), purpose_id, summary, curves=curves, notes=notes,
                               npz_payload=npz_payload)


# --------------------------------------------------------------------------- power cycle


def _record(audit, action, role, detail, ok):
    entry = {"timestamp_utc": utc_now(), "action": action, "role": role, "detail": detail, "ok": bool(ok)}
    audit.append(entry)
    return entry


def _residual_current(reading):
    """Measured current magnitude, or ``None`` when the reading cannot prove the channel is off."""
    value = (reading or {}).get("current")
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _wait_step(ctx, seconds, *, cancellable=True):
    """Interruptible wait for the power-cycle engine (never interruptible in the safe-off)."""
    if not seconds:
        return
    if not cancellable:
        time.sleep(float(seconds))
        return
    _wait_or_cancel(getattr(ctx, "cancel_event", None), seconds)


def _safe_off(ctx, role, *, threshold, wait_s, retries, audit, cancellable=True):
    check = None
    for _attempt in range(1, int(retries) + 2):
        force_off = False
        try:
            reading = ctx.power(role)
        except Exception as exc:
            _record(audit, "read_before_off", role, f"读取失败: {exc}", False)
            ctx.log(f"[warn] 读取 {role} 状态失败，仍执行断电: {exc}")
            reading = {}
            force_off = True
        residual = _residual_current(reading)
        if force_off or reading.get("enabled") or residual is None or abs(residual) > float(threshold):
            try:
                ctx.output(role, False)
            except Exception as exc:
                # An ambiguous OFF command must not abort the remaining retries/readback.
                _record(audit, "safe_off_cmd", role, f"断电命令失败: {exc}", False)
            if wait_s:
                _wait_step(ctx, wait_s, cancellable=cancellable)
        try:
            check = evaluate_power_off(ctx.power(role), threshold)
        except Exception as exc:
            _record(audit, "safe_off", role, f"回读失败: {exc}", False)
            check = None
            continue
        _record(audit, "safe_off", role, json.dumps(check, ensure_ascii=False), check["passed"])
        if check["passed"]:
            return check
    detail = json.dumps(check, ensure_ascii=False) if check is not None else "无有效断电回读"
    raise RuntimeError(f"{role} 关断未通过电流门槛: {detail}")


def _safe_on(ctx, role, *, threshold, wait_s, retries, audit, cancellable=True):
    for _attempt in range(1, int(retries) + 2):
        ctx.output(role, True)
        if wait_s:
            _wait_step(ctx, wait_s, cancellable=cancellable)
        check = evaluate_power_on(ctx.power(role), threshold)
        _record(audit, "safe_on", role, json.dumps(check, ensure_ascii=False), check["passed"])
        if check["passed"]:
            return check
    raise RuntimeError(f"{role} 上电未通过电流门槛: {json.dumps(check, ensure_ascii=False)}")


safe_power_on = _safe_on


def _verify_reuse_power(ctx, *, skip_detector_on_initially=False):
    """Prove the reused rails are really ON before a ``require_power_cycle=False`` retest.

    This verifies the *live ON state* (plus a finite current when the rail reports one) instead of
    requiring the initial inrush threshold used by the regular power-on phase: a rail powered for
    hours legitimately draws far less than the cold-start threshold.

    Mode-appropriate evidence:
    * unbound ``manual`` rail -> fresh operator attestation (``source == "manual"``, fresh,
      ``enabled is True``);
    * ``managed`` / ``attach`` / bound ``manual`` -> live readback with ``enabled is True``.
    """
    roles = ctx.config.get("roles") or {}
    if not roles:  # no role topology configured: nothing to prove
        return True
    audit = ctx.audit
    for role, required in (("cooler_power", True),
                           ("detector_power", not skip_detector_on_initially)):
        if not required:
            continue
        if role not in roles:
            raise RuntimeError(
                f"reuse_power_state 需要 {role} 角色保持上电，工位配置缺少该角色，拒绝保电重测")
        role_cfg = roles.get(role) or {}
        role_mode = getattr(ctx.station, "_role_mode", None)
        mode = role_mode(role) if callable(role_mode) else role_cfg.get("mode", "managed")
        if mode == "manual" and role_cfg.get("device") is None:
            observation = ctx.station.supply(role).observation
            reading = observation.last_reading or {}
            fresh = observation.source == "manual" and observation.is_fresh()
            enabled = reading.get("enabled") is True
            ok = bool(fresh and enabled)
            _record(audit, "verify_reuse_power", role,
                    json.dumps({"mode": mode, "source": observation.source, "fresh": bool(fresh),
                                "reading": reading}, ensure_ascii=False, default=_json_default), ok)
            if not ok:
                raise RuntimeError(
                    f"reuse_power_state 要求 {role} 有新鲜的人工上电确认，"
                    "当前缺失/已陈旧/为断开，拒绝保电重测")
            continue
        reading = ctx.power(role) or {}
        enabled = reading.get("enabled") is True
        current = reading.get("current")
        finite_current = current is None or (
            not isinstance(current, bool) and isinstance(current, (int, float))
            and math.isfinite(float(current)))
        ok = bool(enabled and finite_current)
        _record(audit, "verify_reuse_power", role,
                json.dumps({"mode": mode, "enabled": enabled, "current": current,
                            "reading": reading}, ensure_ascii=False, default=_json_default), ok)
        if not enabled:
            raise RuntimeError(
                f"reuse_power_state 要求 {role} 保持上电，实测 enabled=False，拒绝在未知供电状态下重测")
        if not finite_current:
            raise RuntimeError(
                f"reuse_power_state 要求 {role} 回读电流有效，实测 current={current!r}，拒绝保电重测")
    return True


def run_with_power_cycle(ctx, body, *, skip_detector_on_initially=False, power_off_only=False,
                         cooler_wait_s=None, reuse_power_state=False, power_off_on_exit=None):
    """Strict lifecycle: pre-off -> safe on -> init -> body -> finally safe off (detector before cooler).

    ``reuse_power_state=True`` is used by :func:`retest_purpose` for a ``RestartPoint`` that declares
    ``require_power_cycle=False``: the current power state is kept, but the detector link is closed
    and the full initialisation sequence is replayed so no register write is assumed reversible.

    ``power_off_on_exit`` defaults to ``not reuse_power_state``: a normal run always cuts both
    supplies in the ``finally`` block, while a power-preserving retest leaves a healthy, powered
    and connected detector running.  Pass ``power_off_on_exit=True`` to force the strict safe-off
    after a reuse run, or ``False`` to keep the supplies up after a regular run.
    """
    audit = ctx.audit
    if reuse_power_state and power_off_only:
        raise ValueError(
            "reuse_power_state=True 与 power_off_only=True 互斥：保电重测不能以关断收尾为目标")
    # Station-wide preflight BEFORE prepare()/close_detector()/any power command: a paused,
    # running, isolated or write_uncertain session must never touch the bench.
    assert_operable = getattr(ctx.station, "assert_operable", None)
    if callable(assert_operable):
        assert_operable("purpose")
    ctx.cleanup_error = None
    body_error = None
    lifecycle_entered = False
    cooler_wait_s = COOLER_ON_WAIT_S if cooler_wait_s is None else float(cooler_wait_s)
    if power_off_on_exit is None:
        power_off_on_exit = not reuse_power_state
    power_off_on_exit = bool(power_off_on_exit)
    try:
        # From here on every failure must still end with the strict safe-off.
        lifecycle_entered = True
        prepare = getattr(ctx.provider, "prepare", None)
        if callable(prepare):
            prepare(ctx)
        ctx.close_detector()
        _record(audit, "close_detector", None, "释放探测器串口与 FX3", True)
        if reuse_power_state:
            _record(audit, "reuse_power_state", None, "保持当前供电，按 RestartPoint 重放前置条件", True)
            # Never cycle OFF/ON on entry: only prove the reused state is really ON.
            _verify_reuse_power(ctx, skip_detector_on_initially=skip_detector_on_initially)
            ctx.check_cancelled()
            if not skip_detector_on_initially:
                ctx.initialize()
        else:
            ctx.check_cancelled()
            _safe_off(ctx, "detector_power", threshold=POWER_OFF_I_DETECTOR_A, wait_s=0.0,
                      retries=DETECTOR_OFF_RETRIES, audit=audit)
            _safe_off(ctx, "cooler_power", threshold=POWER_OFF_I_COOLER_A, wait_s=COOLER_OFF_WAIT_S,
                      retries=COOLER_OFF_RETRIES, audit=audit)
            if not power_off_only:
                # No rail may be energized after a cancel: check before every ON command.
                ctx.check_cancelled()
                _safe_on(ctx, "cooler_power", threshold=POWER_ON_I_COOLER_A, wait_s=cooler_wait_s,
                         retries=POWER_ON_RETRIES, audit=audit)
                if not skip_detector_on_initially:
                    ctx.check_cancelled()
                    _safe_on(ctx, "detector_power", threshold=POWER_ON_I_DETECTOR_A, wait_s=0.0,
                             retries=POWER_ON_RETRIES, audit=audit)
                    ctx.check_cancelled()
                    wait_s = float(ctx.config.get("detector_boot_wait_sec", 0) or 0)
                    if wait_s > 0:
                        _record(audit, "detector_boot_wait", "detector_power", f"等待 {wait_s}s", True)
                        _wait_or_cancel(getattr(ctx, "cancel_event", None), wait_s)
                    ctx.check_cancelled()
                    ctx.initialize()
        ctx.check_cancelled()
        return body()
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        if lifecycle_entered:
            cleanup_error = None
            if power_off_on_exit:
                try:
                    ctx.close_detector()
                    _record(audit, "close_detector", None, "收尾释放探测器串口与 FX3", True)
                except Exception as exc:  # pragma: no cover
                    _record(audit, "close_detector", None, f"失败: {exc}", False)
                try:
                    # Never cancellable: a pending cancel must not skip the strict safe-off.
                    _safe_off(ctx, "detector_power", threshold=POWER_OFF_I_DETECTOR_A, wait_s=0.0,
                              retries=DETECTOR_OFF_RETRIES, audit=audit, cancellable=False)
                except Exception as exc:
                    # Fail-closed interlock: never cut the cooler while the detector supply state is unproven.
                    cleanup_error = exc
                    _record(audit, "safe_off_blocked", "cooler_power",
                            "detector_power 断电校验失败，保持 cooler_power 运行", False)
                if cleanup_error is None:
                    try:
                        _safe_off(ctx, "cooler_power", threshold=POWER_OFF_I_COOLER_A, wait_s=COOLER_OFF_WAIT_S,
                                  retries=COOLER_OFF_RETRIES, audit=audit, cancellable=False)
                    except Exception as exc:
                        cleanup_error = exc
                        _record(audit, "safe_off", "cooler_power", f"失败: {exc}", False)
                if cleanup_error is not None:
                    ctx.cleanup_error = f"{type(cleanup_error).__name__}: {cleanup_error}"
                    # Tag the safe-off failure onto the exception we are about to propagate (also
                    # when the body itself succeeded) so the suite/GUI never suppress the alert.
                    try:
                        cleanup_error.cleanup_error = ctx.cleanup_error
                    except AttributeError:  # pragma: no cover - exotic exception types
                        pass
                    if body_error is None:
                        # A failed power-off must never be reported as a successful purpose run.
                        raise cleanup_error
                    if isinstance(body_error, PurposeCancelledError):
                        # Cleanup failure ALWAYS has precedence over cancellation: the rails are NOT
                        # proven off, so this can never be reported as a quiet operator cancel.
                        escalated = RuntimeError(
                            "目的已取消，但安全断电失败（电源状态未证实）: " + ctx.cleanup_error)
                        escalated.cleanup_error = ctx.cleanup_error
                        escalated.cancelled = True
                        raise escalated from cleanup_error
                    # Attach the failed safe-off to the ORIGINAL body exception (diagnostic context
                    # preserved) so the suite/GUI never suppress a "安全断电失败" alert.
                    try:
                        body_error.cleanup_error = ctx.cleanup_error
                    except AttributeError:  # pragma: no cover - exotic exception types
                        pass
            else:
                # Power-preserving exit: no OFF command may be issued here.
                _record(audit, "preserve_power_on_exit", None,
                        "保持 detector_power / cooler_power 上电，不执行上下电收尾", True)
                if body_error is not None:
                    # Only a failed body closes the detector link; a clean exit keeps it healthy.
                    try:
                        ctx.close_detector()
                        _record(audit, "close_detector", None, "异常收尾释放探测器串口与 FX3", True)
                    except Exception as exc:  # pragma: no cover
                        _record(audit, "close_detector", None, f"失败: {exc}", False)


# --------------------------------------------------------------------------- restart points


@dataclass
class RestartPoint:
    """Explicit description of where a purpose must be re-entered from after a failure.

    A restart point never assumes that hardware state can be rolled back: it declares every
    precondition (power state, blackbody target, GPOL bias, integration/frame timing) that must be
    re-applied from scratch before the retest captures anything.
    """

    purpose_id: str
    step_name: str
    reason: str
    blackbody_c: float | None = None
    gpol_v: float | None = None
    integration_us: int | None = None
    frame_hz: int | None = None
    require_power_cycle: bool = True
    notes: str | None = None
    settings: dict = field(default_factory=dict)
    created_utc: str = field(default_factory=utc_now)

    def __post_init__(self):
        for name in ("purpose_id", "step_name", "reason"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"RestartPoint.{name} 必须为非空字符串，当前为 {value!r}")
        if not isinstance(self.require_power_cycle, bool):
            raise ValueError(f"RestartPoint.require_power_cycle 必须为布尔值，当前为 {self.require_power_cycle!r}")
        for name in ("blackbody_c", "gpol_v"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"RestartPoint.{name} 必须为有限数值，当前为 {value!r}")
            setattr(self, name, float(value))
        for name in ("integration_us", "frame_hz"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"RestartPoint.{name} 必须为正整数，当前为 {value!r}")
        if (self.integration_us is None) != (self.frame_hz is None):
            raise ValueError("RestartPoint 重放 timing 需要同时声明 integration_us 与 frame_hz")
        if self.settings is None:
            self.settings = {}
        if not isinstance(self.settings, dict):
            raise ValueError("RestartPoint.settings 必须为对象")
        if self.notes is not None and not isinstance(self.notes, str):
            raise ValueError("RestartPoint.notes 必须为字符串或 None")
        if not isinstance(self.created_utc, str) or not self.created_utc.strip():
            raise ValueError("RestartPoint.created_utc 必须为 ISO 时间字符串")

    def to_dict(self):
        return {
            "purpose_id": self.purpose_id,
            "step_name": self.step_name,
            "reason": self.reason,
            "blackbody_c": self.blackbody_c,
            "gpol_v": self.gpol_v,
            "integration_us": self.integration_us,
            "frame_hz": self.frame_hz,
            "require_power_cycle": self.require_power_cycle,
            "notes": self.notes,
            "settings": dict(self.settings),
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict):
            raise ValueError("RestartPoint 必须为对象")
        known = {"purpose_id", "step_name", "reason", "blackbody_c", "gpol_v", "integration_us",
                 "frame_hz", "require_power_cycle", "notes", "settings", "created_utc"}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"RestartPoint 存在未知字段: {', '.join(unknown)}")
        return cls(**raw)


def _as_restart_point(value):
    return value if isinstance(value, RestartPoint) else RestartPoint.from_dict(value)


def apply_restart_point(ctx, restart_point, *, blackbody_timeout_s=None):
    """Re-apply every precondition declared by ``restart_point`` (never assume reversibility)."""
    rp = _as_restart_point(restart_point)
    audit = ctx.audit
    applied = []
    if rp.blackbody_c is not None:
        reading = ctx.set_blackbody(float(rp.blackbody_c))
        _record(audit, "restart_blackbody_set", "blackbody",
                json.dumps({"target_c": float(rp.blackbody_c), "reading": reading}, ensure_ascii=False,
                           default=_json_default), True)
        timeout_s = float(blackbody_timeout_s if blackbody_timeout_s is not None
                          else ctx.config.get("blackbody_settle_timeout_s", 600.0))
        stable = ctx.wait_blackbody(float(rp.blackbody_c), timeout_s=timeout_s)
        passed = bool(stable.get("passed"))
        _record(audit, "restart_blackbody_stable", "blackbody",
                json.dumps(stable, ensure_ascii=False, default=_json_default), passed)
        if not passed:
            raise RuntimeError(f"重启点黑体 {rp.blackbody_c:.3f} °C 未达稳，拒绝重测采集")
        applied.append({"action": "blackbody", "target_c": float(rp.blackbody_c),
                        "actual_c": reading.get("actual_c") if isinstance(reading, dict) else None,
                        "tolerance_c": stable.get("tolerance_c")})
    if rp.gpol_v is not None:
        ctx.set_gpol(float(rp.gpol_v))
        _record(audit, "restart_gpol", "detector", f"GPOL -> {rp.gpol_v:.4f} V", True)
        applied.append({"action": "gpol", "gpol_v": float(rp.gpol_v)})
    if rp.integration_us is not None and rp.frame_hz is not None:
        ctx.apply_timing(int(rp.integration_us), int(rp.frame_hz), settings=rp.settings)
        detail = {"integration_us": int(rp.integration_us), "frame_hz": int(rp.frame_hz),
                  "settings": dict(rp.settings)}
        _record(audit, "restart_timing", "detector", json.dumps(detail, ensure_ascii=False), True)
        applied.append({"action": "timing", **detail})
    elif rp.integration_us is not None or rp.frame_hz is not None:
        raise ValueError("RestartPoint 重放 timing 需要同时声明 integration_us 与 frame_hz")
    return applied


def retest_purpose(ctx, purpose_id, title, run_fn, restart_point, *, retest_of=None, notes=None,
                   skip_detector_on_initially=False, power_off_only=False):
    """Re-run a purpose from an explicit :class:`RestartPoint` and record the traceability."""
    rp = _as_restart_point(restart_point)
    if rp.purpose_id != purpose_id:
        raise ValueError(f"RestartPoint.purpose_id {rp.purpose_id!r} 与重测目的 {purpose_id!r} 不一致")
    retest_of = str(retest_of or purpose_id)
    trace = {"restart_point": rp.to_dict(), "retest_of": retest_of, "restart_applied": []}
    _record(ctx.audit, "retest_start", rp.step_name,
            f"retest_of={retest_of}; purpose={purpose_id}; reason={rp.reason}", True)
    ctx.state.set("restart_point", rp.to_dict())
    ctx.state.set("retest_of", retest_of)
    history = list(ctx.state.get("restart_history") or [])
    history.append({"purpose_id": purpose_id, "retest_of": retest_of, "restart_point": rp.to_dict(),
                    "requested_utc": utc_now()})
    ctx.state.set("restart_history", history[-RESTART_HISTORY_LIMIT:])
    ctx.state.save()

    def body(_ctx=None):
        trace["restart_applied"] = apply_restart_point(ctx, rp)
        _record(ctx.audit, "restart_preconditions", rp.step_name,
                json.dumps([item["action"] for item in trace["restart_applied"]]), True)
        result = run_fn(ctx)
        return result if isinstance(result, dict) else {}

    summary = None
    try:
        summary = execute_purpose(purpose_id, title, body, ctx,
                                  skip_detector_on_initially=skip_detector_on_initially,
                                  power_off_only=power_off_only,
                                  reuse_power_state=not rp.require_power_cycle,
                                  trace_extra=trace)
        return summary
    finally:
        ctx.state.set("last_restart", {
            "purpose_id": purpose_id,
            "retest_of": retest_of,
            "restart_point": rp.to_dict(),
            "applied": [item["action"] for item in trace["restart_applied"]],
            "status": (summary or {}).get("status", "error"),
            "finished_utc": utc_now(),
        })
        ctx.state.save()


# --------------------------------------------------------------------------- manual review


def _write_json_atomic(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=_json_default),
                       encoding="utf-8")
        os.replace(tmp, path)
    finally:
        _discard_tmp(tmp)
    return path


def _is_attempt_dir(path):
    path = Path(path)
    return path.name.startswith("attempt_") and path.parent.name == "attempts"


def latest_manifest(purpose_dir):
    """Parsed ``latest.json`` of a purpose dir (``{}`` when absent or unreadable)."""
    manifest_path = Path(purpose_dir) / "latest.json"
    if not manifest_path.is_file():
        return {}
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def latest_summary_path(purpose_dir):
    """``summary.json`` the ``latest.json`` manifest points at (fallback: ``root/summary.json``)."""
    purpose_dir = Path(purpose_dir)
    manifest = latest_manifest(purpose_dir)
    summary_json = manifest.get("summary_json")
    if isinstance(summary_json, str) and summary_json.strip():
        return Path(summary_json)
    return purpose_dir / "summary.json"


def _current_latest_attempt(purpose_dir):
    """``attempt_id`` the latest view currently represents (``latest.json`` first, then summary)."""
    purpose_dir = Path(purpose_dir)
    manifest = latest_manifest(purpose_dir)
    if manifest.get("attempt_id"):
        return str(manifest["attempt_id"])
    summary_path = purpose_dir / "summary.json"
    if summary_path.is_file():
        try:
            payload = json.loads(summary_path.read_text(encoding="utf-8"))
        except ValueError:
            return None
        if isinstance(payload, dict) and payload.get("attempt_id"):
            return str(payload["attempt_id"])
    return None


def _read_summary_review(path, *, attempt_id, allow_unidentified=False):
    """``manual_review_history`` of a summary, but only when it provably belongs to ``attempt_id``.

    Seeding from a summary that records a *different* attempt would copy that attempt's verdicts
    into this one (e.g. the root ``summary.json`` of ``attempt_002`` leaking ``pass`` into
    ``attempt_001``'s history).  A summary without any ``attempt_id`` may only be used when it is
    the very file the caller reviewed (``allow_unidentified``).
    """
    if path is None:
        return []
    path = Path(path)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    recorded_id = payload.get("attempt_id")
    if recorded_id is None:
        if not allow_unidentified:
            return []
    elif str(recorded_id) != str(attempt_id):
        return []
    history = payload.get("manual_review_history")
    return [item for item in history if isinstance(item, dict)] if isinstance(history, list) else []


def _manual_review_layout(summary_path, summary):
    """Canonical identity of a reviewed summary, whichever view the caller pointed at.

    Works for both ``<out>/<pid>/summary.json`` (latest view) and
    ``<out>/<pid>/attempts/attempt_NNN/summary.json`` (archived attempt).
    """
    path = Path(summary_path)
    attempt_dir = path.parent if _is_attempt_dir(path) else None
    if attempt_dir is None and summary.get("attempt_dir"):
        candidate = Path(str(summary["attempt_dir"]))
        if candidate.name.startswith("attempt_"):
            attempt_dir = candidate
    if attempt_dir is not None:
        purpose_dir = attempt_dir.parent.parent if attempt_dir.parent.name == "attempts" else path.parent
    else:
        purpose_dir = path.parent
    attempt_id = str(summary.get("attempt_id") or (attempt_dir.name if attempt_dir else "latest"))
    attempt_summary = None
    if attempt_dir is not None:
        candidate = Path(attempt_dir) / "summary.json"
        attempt_summary = candidate if candidate.is_file() else None
    return {
        "purpose_dir": Path(purpose_dir),
        "attempt_id": attempt_id,
        "attempt_dir": Path(attempt_dir) if attempt_dir is not None else None,
        "attempt_summary": attempt_summary,
        "root_summary": Path(purpose_dir) / "summary.json",
    }


def _load_manual_reviews(purpose_dir):
    """Load (or initialize) the authoritative ``manual_reviews.json`` sidecar."""
    sidecar_path = Path(purpose_dir) / "manual_reviews.json"
    payload = {}
    if sidecar_path.is_file():
        try:
            loaded = json.loads(sidecar_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(
                f"manual_reviews.json 损坏或格式无效 ({sidecar_path}): {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(
                f"manual_reviews.json 损坏或格式无效 ({sidecar_path}): 顶层必须为 JSON 对象")
        payload = loaded
    attempts = payload.get("attempts")
    payload["attempts"] = attempts if isinstance(attempts, dict) else {}
    return sidecar_path, payload


def _write_summary_and_report(summary_path, summary_text, report_text):
    """Atomically write a summary and re-render its ``report.md`` when one already exists."""
    summary_path = Path(summary_path)
    _atomic_write_text(summary_path, summary_text)
    report_path = summary_path.with_name("report.md")
    if report_path.is_file():
        _atomic_write_text(report_path, report_text)
        return str(report_path)
    return None


def record_manual_review(summary_path, *, decision, operator, note=None):
    """Append an operator manual-review verdict and propagate it to every view of the attempt.

    ``manual_reviews.json`` (per attempt id) is the single authoritative, append-only history:
    reviewing ``<out>/<pid>/summary.json`` and then ``<out>/<pid>/attempts/attempt_NNN/summary.json``
    (or the other way round) accumulates a shared ``[#1, #2, ...]`` history instead of each view
    keeping its own baseline.  The resolved attempt summary (+ its report) always receives the
    verdict, and the purpose-level latest view is rewritten too when that attempt is the current
    ``latest.json`` target.
    """
    if isinstance(decision, str):
        decision = decision.strip().lower()
    if decision not in REVIEW_DECISIONS:
        raise ValueError(f"decision 必须为 {', '.join(REVIEW_DECISIONS)} 之一，当前为 {decision!r}")
    operator = str(operator or "").strip()
    if not operator:
        raise ValueError("operator 不能为空")
    if note is not None and not isinstance(note, str):
        raise ValueError("note 必须为字符串或 None")
    path = Path(summary_path)
    if not path.is_file():
        raise FileNotFoundError(f"未找到 summary.json: {path}")
    summary = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(summary, dict):
        raise ValueError(f"summary.json 顶层必须为对象: {path}")
    record = {
        "purpose_id": (summary.get("meta") or {}).get("purpose_id"),
        "decision": decision,
        "operator": operator,
        "note": note.strip() if isinstance(note, str) and note.strip() else None,
        "reviewed_utc": utc_now(),
    }

    layout = _manual_review_layout(path, summary)
    purpose_dir = layout["purpose_dir"]
    attempt_id = layout["attempt_id"]
    sidecar_path, sidecar = _load_manual_reviews(purpose_dir)
    attempts = sidecar["attempts"]
    entry = attempts.get(attempt_id)
    if isinstance(entry, dict) and isinstance(entry.get("manual_review_history"), list):
        # Authoritative: never re-seed from a summary that may lag behind the sidecar.
        history = [item for item in entry["manual_review_history"] if isinstance(item, dict)]
    else:
        # Seed only from a summary that belongs to *this* attempt: a root summary that mirrors a
        # different attempt must never leak its verdicts into this attempt's history.
        history = (_read_summary_review(layout["attempt_summary"], attempt_id=attempt_id)
                   or _read_summary_review(layout["root_summary"], attempt_id=attempt_id)
                   or _read_summary_review(path, attempt_id=attempt_id,
                                           allow_unidentified=True))
    history.append(dict(record))
    history = history[-MANUAL_REVIEW_HISTORY_LIMIT:]
    attempts[attempt_id] = {
        "purpose_id": (summary.get("meta") or {}).get("purpose_id"),
        "attempt_dir": str(layout["attempt_dir"]) if layout["attempt_dir"] else summary.get("attempt_dir"),
        "manual_review": dict(record),
        "manual_review_history": [dict(item) for item in history],
        "updated_utc": utc_now(),
    }
    sidecar["attempts"] = attempts
    sidecar["updated_utc"] = utc_now()
    _write_json_atomic(sidecar_path, sidecar)

    summary["attempt_id"] = summary.get("attempt_id") or attempt_id
    if layout["attempt_dir"] is not None:
        summary.setdefault("attempt_dir", str(layout["attempt_dir"]))
    summary["manual_review"] = dict(record)
    summary["manual_review_history"] = [dict(item) for item in history]
    summary_text = json.dumps(summary, indent=2, ensure_ascii=False, default=_json_default)
    report_text = render_summary_report(summary)

    written = {"summary_json": str(path), "report_md": None}
    written["report_md"] = _write_summary_and_report(path, summary_text, report_text)

    attempt_summary = layout["attempt_summary"]
    if attempt_summary is not None and attempt_summary.resolve() != path.resolve():
        written["attempt_summary_json"] = str(attempt_summary)
        written["attempt_report_md"] = _write_summary_and_report(
            attempt_summary, summary_text, report_text)
    elif attempt_summary is not None:
        written["attempt_summary_json"] = str(attempt_summary)

    root_summary = layout["root_summary"]
    latest_synced = False
    if _current_latest_attempt(purpose_dir) == attempt_id:
        written["latest_summary_json"] = str(root_summary)
        if root_summary.resolve() != path.resolve():
            written["latest_report_md"] = _write_summary_and_report(
                root_summary, summary_text, report_text)
        else:
            written["latest_report_md"] = written["report_md"]
        latest_synced = True

    return {
        "summary_json": written["summary_json"],
        "attempt_id": attempt_id,
        "attempt_dir": str(layout["attempt_dir"]) if layout["attempt_dir"] else summary.get("attempt_dir"),
        "purpose_dir": str(purpose_dir),
        "attempt_summary_json": written.get("attempt_summary_json"),
        "latest_summary_json": written.get("latest_summary_json"),
        "manual_review": summary["manual_review"],
        "manual_review_history": summary["manual_review_history"],
        "manual_reviews_json": str(sidecar_path),
        "report_md": written.get("report_md") or written.get("attempt_report_md"),
        "latest_synced": latest_synced,
    }


# --------------------------------------------------------------------------- scan helpers


def _capture_slope_probes(ctx, *, gpol_v, frame_hz, lo_us, hi_us, frames, discard, tolerance_dn):
    """Probe the response polarity (``mean_dn`` vs ``integration_us``) with <=3 captures."""
    lo, hi = int(lo_us), int(hi_us)
    points = [lo] if lo >= hi else [lo, (lo + hi) // 2, hi]
    probes = []
    for integration in points:
        result = ctx.capture(integration_us=integration, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        probes.append({"integration_us": integration, **result.to_summary()})
    threshold = max(abs(float(tolerance_dn)), 1e-9)
    best = None
    for earlier, later in zip(probes, probes[1:]):
        delta = float(later["mean_dn"]) - float(earlier["mean_dn"])
        if abs(delta) > threshold and (best is None or abs(delta) > abs(best)):
            best = delta
    if best is None:
        return 1, "auto_fallback", probes
    return (1 if best > 0 else -1), "auto", probes


def find_integration_for_target(ctx, target_dn, tolerance_dn, *, gpol_v, frame_hz, lo_us, hi_us,
                                frames=None, discard=None, max_iterations=14, slope_sign="auto"):
    """Bisect ``integration_us`` for ``target_dn``, honouring the detector response polarity.

    ``slope_sign`` is ``+1`` (mean DN rises with integration time), ``-1`` (TC002A real bench: mean
    DN falls as integration grows) or ``"auto"`` (default: probe the endpoints first).  A fixed sign
    keeps the historical call-sites free of extra captures while still searching in the right
    direction; ``"auto"`` costs at most three probe captures.
    """
    lo, hi = int(lo_us), int(hi_us)
    if lo > hi:
        raise ValueError(f"lo_us ({lo}) 不能大于 hi_us ({hi})")
    target = float(target_dn)
    tolerance = abs(float(tolerance_dn))
    history = []
    probes = []
    if slope_sign == "auto" or slope_sign is None:
        sign, source, probes = _capture_slope_probes(
            ctx, gpol_v=gpol_v, frame_hz=frame_hz, lo_us=lo, hi_us=hi, frames=frames,
            discard=discard, tolerance_dn=tolerance)
        history.extend(probes)
    else:
        if isinstance(slope_sign, bool) or slope_sign not in (-1, 1):
            raise ValueError(f"slope_sign 只能为 +1、-1 或 'auto'，当前为 {slope_sign!r}")
        sign, source = int(slope_sign), "explicit"
    best = None
    for _ in range(int(max_iterations)):
        mid = (lo + hi) // 2
        result = ctx.capture(integration_us=mid, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        history.append({"integration_us": mid, **result.to_summary()})
        delta = result.mean_dn - target
        if best is None or abs(delta) < abs(best[1]):
            best = (mid, delta, result)
        if abs(delta) <= tolerance:
            break
        rising = delta > 0
        if (sign > 0 and rising) or (sign < 0 and not rising):
            hi = mid - 1
        else:
            lo = mid + 1
        if lo > hi:
            break
    if best is None:  # max_iterations <= 0 - still capture the midpoint once
        result = ctx.capture(integration_us=(lo + hi) // 2, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        history.append({"integration_us": (lo + hi) // 2, **result.to_summary()})
        best = ((lo + hi) // 2, result.mean_dn - target, result)
    integration, _delta, result = best
    return {
        "target_dn": target,
        "tolerance_dn": tolerance,
        "integration_us": int(integration),
        "mean_dn": float(result.mean_dn),
        "delta_dn": float(result.mean_dn - target),
        "reached": abs(result.mean_dn - target) <= tolerance,
        "gpol_v": float(gpol_v),
        "frame_hz": int(frame_hz),
        "slope_sign": int(sign),
        "slope_sign_source": source,
        "slope_probes": probes,
        "history": history,
    }


def scan_integration(ctx, values, *, gpol_v, frame_hz, frames=None, discard=None):
    rows = []
    for integration in values:
        result = ctx.capture(integration_us=integration, frame_hz=frame_hz, gpol_v=gpol_v,
                             frames=frames, discard=discard)
        rows.append(result.to_summary())
    return rows


def scan_gpol(ctx, values, *, integration_us, frame_hz, frames=None, discard=None):
    rows = []
    for gpol in values:
        result = ctx.capture(integration_us=integration_us, frame_hz=frame_hz, gpol_v=gpol,
                             frames=frames, discard=discard)
        rows.append(result.to_summary())
    return rows


def pick_row(rows, target_dn):
    return min(rows, key=lambda row: abs(float(row["mean_dn"]) - float(target_dn)))


def frange(start, stop, step):
    values = []
    current = float(start)
    while current <= float(stop) + 1e-9:
        values.append(int(round(current)))
        current += float(step)
    return values


# --------------------------------------------------------------------------- sim blackbody server


class SimBlackbodyServer:
    """Minimal DOC058 TCP blackbody used for the ``live`` target when no real blackbody is configured."""

    def __init__(self, temperature=20.0, host="127.0.0.1"):
        sys.path.insert(0, str(USE_ROOT.parent / "dll_frame" / "simulators"))
        from ir_sim_devices import Blackbody  # noqa: E402
        self.bb = Blackbody(tcp=True, temperature=float(temperature), stable=True)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind((host, 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _serve(self):
        self.srv.settimeout(0.1)
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.1)
                buf = b""
                while not self.stop.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\r" in buf:
                        request, buf = buf.split(b"\r", 1)
                        reply = self.bb.handle(request)
                        if reply:
                            conn.sendall(reply)

    def close(self):
        self.stop.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self.thread.join(2)


# --------------------------------------------------------------------------- context builder


def build_parser(default_out="runs/purposes"):
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--target", choices=("live", "sim-fpa"), default="sim-fpa")
    parser.add_argument("--profile", choices=("FPA", "component"), default="FPA")
    parser.add_argument("--out-dir", default=default_out)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--use-hub", action="store_true")
    parser.add_argument("--control-port", type=int, default=29101)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--skip", action="store_true")
    parser.add_argument("--power-wait-s", type=float, default=COOLER_ON_WAIT_S)
    parser.add_argument("--frames", type=int, default=0)
    parser.add_argument("--discard", type=int, default=None)
    parser.add_argument("--station", default=str(DEFAULT_STATION))
    parser.add_argument("--sim-bench", default=str(DEFAULT_SIM_BENCH))
    parser.add_argument("--analysis-config", default=str(DEFAULT_ANALYSIS))
    parser.add_argument("--sdk-dir", default=None)
    return parser


def options_from_args(args):
    return PurposeOptions(
        target=args.target,
        profile=args.profile,
        out_dir=Path(args.out_dir),
        state_file=Path(args.state_file) if args.state_file else None,
        use_hub=bool(args.use_hub),
        control_port=int(args.control_port),
        fast=bool(args.fast),
        skip=bool(args.skip),
        power_wait_s=float(args.power_wait_s),
        frames=int(args.frames or 0),
        discard=args.discard,
        station=Path(args.station),
        sim_bench=Path(args.sim_bench),
        analysis_config=Path(args.analysis_config),
        sdk_dir=Path(args.sdk_dir) if args.sdk_dir else None,
    )


SIM_FPA_SERIAL_PORTS = {
    "it6332a": ("COM10", 115200),
    "udp6730": ("COM10", 9600),
    "dmm6500": ("COM14", 115200),
    "detector-serial": ("COM16", 115200),
    "dcn1000": ("COM20", 9600),
}

_SIM_BLACKBODY = None

SIM_BLACKBODY_DEVICE_ID = "bb_sim"


def start_sim_blackbody(temperature=20.0):
    """Start (or reuse) the in-process DOC058 simulated blackbody and return its server."""
    global _SIM_BLACKBODY
    if _SIM_BLACKBODY is None:
        _SIM_BLACKBODY = SimBlackbodyServer(float(temperature)).start()
    return _SIM_BLACKBODY


def stop_sim_blackbody():
    global _SIM_BLACKBODY
    if _SIM_BLACKBODY is not None:
        try:
            _SIM_BLACKBODY.close()
        finally:
            _SIM_BLACKBODY = None


def sim_blackbody_device(server=None, device_id=SIM_BLACKBODY_DEVICE_ID):
    """Return ``(device_id, device_cfg)`` for the in-process simulated blackbody."""
    server = start_sim_blackbody() if server is None else server
    return device_id, {
        "driver": "pcn7-lt",
        "source": "simulated",
        "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": server.port,
                       "timeout_ms": 1500},
    }


def _make_station(options):
    global _SIM_BLACKBODY
    if options.target == "sim-fpa":
        config = load_station(options.sim_bench, "fpa_station")
        config["output_dir"] = str(Path(options.out_dir) / "attempts")
        config["raw_source"] = str(Path(options.out_dir) / "replay")
        config["allow_simulated_capture"] = True
        config["detector_boot_wait_sec"] = 0.2
        if options.sdk_dir is not None:
            config["sdk_dir"] = str(Path(options.sdk_dir))
        if not options.use_hub:
            # Point the virtual FPA bench (ir_virtual_station --mode serial-map) at its COM endpoints
            # and keep only the devices actually referenced by the selected system roles.
            config.pop("hub", None)
            used = {role.get("device") for role in (config.get("roles") or {}).values() if role.get("device")}
            devices = {}
            for dev_id, dev in config["devices"].items():
                if dev_id not in used:
                    continue
                dev["shared"] = False
                driver = dev.get("driver")
                if driver in ("pcn7-lt", "dcn1000"):
                    dev["driver"] = "dcn1000"
                    dev["connection"] = {"type": "serial", "port": "COM20", "timeout_ms": 1500}
                elif driver in SIM_FPA_SERIAL_PORTS:
                    port, baud = SIM_FPA_SERIAL_PORTS[driver]
                    dev["connection"] = {"type": "serial", "port": port, "baud_rate": baud,
                                         "timeout_ms": 1500}
                devices[dev_id] = dev
            config["devices"] = devices
    else:
        config = load_station(options.station)
        config["output_dir"] = str(Path(options.out_dir) / "attempts")
        if "blackbody" not in (config.get("roles") or {}):
            device_id, device_cfg = sim_blackbody_device()
            config.setdefault("devices", {})[device_id] = device_cfg
            config.setdefault("roles", {})["blackbody"] = {"device": device_id,
                                                           "mode": "managed"}
    return config


def build_context(argv=None, *, station=None, provider=None, station_factory=None, provider_factory=None,
                  log=None, cancel_event=None):
    args = build_parser().parse_args(argv)
    options = options_from_args(args)
    if station is None:
        # An injected/scoped Station (GUI authoritative session) must be reused, never replaced.
        station = current_station()
    owns_station = station is None
    custom_station = station is not None or station_factory is not None
    state = StateFile(options.state_file)
    if station is None:
        if station_factory is not None:
            station = station_factory(options)
        else:
            station = Station(_make_station(options), log or (lambda _m: None))
    if provider is None:
        if provider_factory is not None:
            provider = provider_factory(options)
        elif options.target == "sim-fpa":
            provider = SimProvider(options.sdk_dir or SDK_RELEASE_BIN,
                                   control_port=options.control_port,
                                   use_server=not custom_station)
        else:
            provider = LiveProvider()
    ctx = PurposeContext(options, station, provider, state, log=log, cancel_event=cancel_event,
                         owns_station=owns_station)
    if options.target == "live" and not ctx.has_blackbody_role():
        # The live flow must not power-cycle hardware and then discover it has no blackbody source.
        ctx.prepare_blackbody_fallback()
    return ctx


def execute_purpose(purpose_id, title, run_fn, ctx, *, skip_detector_on_initially=False,
                    power_off_only=False, notes=None, reuse_power_state=False, trace_extra=None,
                    power_off_on_exit=None):
    ctx.state.set("last_purpose", purpose_id)
    started = utc_now()
    body_result = {}
    error = None
    cancelled = False
    cancel_error = None
    try:
        body_result = run_with_power_cycle(
            ctx, lambda: run_fn(ctx), skip_detector_on_initially=skip_detector_on_initially,
            power_off_only=power_off_only, cooler_wait_s=ctx.options.power_wait_s,
            reuse_power_state=reuse_power_state, power_off_on_exit=power_off_on_exit)
        if body_result is None:
            body_result = {}
    except PurposeCancelledError as exc:
        # Cancellation is not a failure: record it and keep the diagnostic artifacts.
        cancelled = True
        cancel_error = exc
        error = f"{type(exc).__name__}: {exc}"
        body_result = {"error": error, "cancelled": True}
        raise
    except Exception as exc:  # keep artifacts for diagnosis
        error = f"{type(exc).__name__}: {exc}"
        body_result = {"error": error}
        if getattr(exc, "cancelled", False):
            # A cancel whose safe power-off failed is escalated to a hard error upstream.
            cancelled = True
            cancel_error = exc
        raise
    finally:
        summary = dict(body_result or {})
        trace = traceability_metadata(ctx.config, sample_std=CAPTURE_SAMPLE_STD,
                                      profile=ctx.profile_data, sdk_dir=ctx.sdk_dir)
        summary["meta"] = {
            "purpose_id": purpose_id,
            "title": title,
            "target": ctx.options.target,
            "profile": ctx.options.profile,
            "fast_mode": ctx.fast,
            "use_hub": ctx.options.use_hub,
            "started_utc": started,
            "finished_utc": utc_now(),
            "sdk_dir": str(ctx.sdk_dir),
            "state_file": str(ctx.state.path) if ctx.state.path else None,
            "python": sys.version.split()[0],
            "sdk_station_version": trace["sdk_station_version"],
            "sdk_analysis_version": trace["sdk_analysis_version"],
            "sdk_version_error": trace["sdk_version_error"],
            "sdk_library_dir": trace["sdk_dir"],
            "station_config_hash": trace["station_config_hash"],
            "detector_profile_hash": trace["detector_profile_hash"],
            "statistics_mode": trace["statistics_mode"],
        }
        summary["power_cycle_audit"] = list(ctx.audit)
        summary["state"] = ctx.state.snapshot()
        cleanup_error = getattr(ctx, "cleanup_error", None)
        if cancelled:
            summary["cancelled"] = True
        if cleanup_error:
            # A failed safe-off always escalates a cancelled run to a hard error.
            summary["cleanup_error"] = cleanup_error
            summary["status"] = "error"
            if cancel_error is not None:
                cancel_error.cleanup_error = cleanup_error
                cancel_error.summary = summary
        elif cancelled:
            summary["status"] = "cancelled"
            if cancel_error is not None:
                cancel_error.cleanup_error = None
                cancel_error.summary = summary
        elif error:
            summary["status"] = "error"
        else:
            summary.setdefault("status", "ok")
        for key, value in (trace_extra or {}).items():
            summary.setdefault(key, value)
        curves = summary.pop("curves_data", None)
        npz_payload = summary.pop("npz_payload", None)
        ctx.state.set(f"last_{purpose_id}_status", summary["status"])
        ctx.state.save()
        written = ctx.write(purpose_id, title, summary, curves=curves, notes=notes,
                            npz_payload=npz_payload)
        # ``_artifacts_dir`` is the immutable attempt (evidence); ``_latest_dir`` is the
        # operator/GUI view that every re-run refreshes atomically.
        summary["_artifacts_dir"] = written.get("attempt_dir") or str(ctx.out_dir(purpose_id))
        summary["_latest_dir"] = str(ctx.out_dir(purpose_id))
        ctx.last_summary = summary
    return ctx.last_summary


def run_purpose(purpose_id, title, run_fn, argv=None, *, skip_detector_on_initially=False,
                power_off_only=False, notes=None, cancel_event=None, **context_kwargs):
    if cancel_event is None:
        cancel_event = current_cancel_event()
    ctx = build_context(argv, cancel_event=cancel_event, **context_kwargs)
    try:
        summary = execute_purpose(purpose_id, title, run_fn, ctx,
                                  skip_detector_on_initially=skip_detector_on_initially,
                                  power_off_only=power_off_only, notes=notes)
    finally:
        close_provider = getattr(ctx.provider, "close", None)
        if callable(close_provider):
            try:
                close_provider()
            except Exception:  # pragma: no cover
                pass
        try:
            # Close the cached bb_sim handle BEFORE the simulator socket is torn down.
            ctx.close_blackbody_fallback()
        except Exception as exc:  # pragma: no cover - never mask the purpose result
            ctx.log(f"[warn] 释放模拟黑体句柄失败: {exc}")
        stop_sim_blackbody()
        if getattr(ctx, "owns_station", True):
            # An injected Station (GUI authoritative session) keeps its handles/ownership state.
            try:
                ctx.station.close()
            except Exception:  # pragma: no cover
                pass
    print(f"[{purpose_id}] {summary['status']} -> {summary['_artifacts_dir']}", flush=True)
    return summary


def cli_exit_code(result):
    return 0 if isinstance(result, dict) and result.get("status") in ("ok", "skipped") else 1


def analysis_dll(ctx):
    return ctx.station.bench().analysis


def frame_statistics_maps(frames_u16, ctx, sample_std=0):
    import analysis_api
    return analysis_api.compute_frame_stats(analysis_dll(ctx), frames_u16, sample_std=sample_std)


def finite_number(value):
    """Finite ``float`` for a real (non-bool) number, else ``None``.

    ``None``/``bool``/strings/NaN/inf are rejected instead of being coerced to ``0.0``, so a
    missing instrument reading can never masquerade as a valid measurement.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def save_npz_atomic(path, payload):
    """Write a compressed ``.npz`` atomically (temp sibling + ``os.replace``).

    ``np.savez_compressed`` appends ``.npz`` to bare stems, so the archive is always written
    through an explicit file handle and renamed into place.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("wb") as handle:
            np.savez_compressed(handle, **payload)
        os.replace(tmp, path)
    finally:
        _discard_tmp(tmp)
    return path


def write_state_npz(ctx, name, payload, *, suffix=None):
    """Write ``state/<name>[_<suffix>].npz`` atomically and return its path."""
    filename = f"{name}_{suffix}.npz" if suffix else f"{name}.npz"
    return save_npz_atomic(Path(ctx.options.out_dir) / "state" / filename, payload)


# ------------------------------------------------------------------ operating point cache binding

OPERATING_POINT_NPZ = "operating_point"
FRAMES_NPZ = "v1_frames_u16"
#: Conditions that bind a cached ``operating_point.npz`` to the run that produced it.  A cache
#: whose metadata does not match the *current* ctx conditions must never feed NUC/GJB math.
OPERATING_POINT_CONDITION_KEYS = ("integration_us", "frame_hz", "gpol_v", "detector_profile_hash")
OPERATING_POINT_TEMPERATURES_C = {"v2": 35.0, "vm": 27.5, "v1": 20.0}
#: Metadata keys every cache must carry (string identity + provenance).
OPERATING_POINT_IDENTITY_KEYS = ("measurement_id", "created_utc")
TEMPERATURE_TOL_C = 1e-6
GPOL_ABS_TOL_V = 1e-9


def detector_profile_hash(profile_data):
    """Canonical SHA-256 of ``ctx.profile_data`` (``None`` when no profile is bound)."""
    return canonical_sha256(profile_data) if profile_data is not None else None


def operating_point_conditions(ctx, *, integration_us, frame_hz, gpol_v):
    """The current run conditions a cached operating point has to match to be reusable.

    ``gpol_v`` is stored verbatim (no rounding): the validator compares it with ``math.isclose``
    so a rounded cache can never be mistaken for an exact match.
    """
    return {
        "integration_us": int(integration_us),
        "frame_hz": int(frame_hz),
        "gpol_v": float(gpol_v),
        "detector_profile_hash": detector_profile_hash(ctx.profile_data),
        "station_config_hash": station_config_fingerprint(ctx.config),
    }


def build_operating_point_meta(ctx, *, integration_us, frame_hz, gpol_v, temperatures_c=None,
                               measurement_id=None):
    """Metadata scalar embedded in ``operating_point.npz`` / ``v1_frames_u16.npz`` meta_json."""
    meta = operating_point_conditions(ctx, integration_us=integration_us, frame_hz=frame_hz,
                                      gpol_v=gpol_v)
    meta.update({
        "measurement_id": str(measurement_id or uuid.uuid4().hex),
        "created_utc": utc_now(),
        "temperatures_c": dict(temperatures_c or OPERATING_POINT_TEMPERATURES_C),
    })
    return meta


def _parse_operating_point_meta(data):
    """Decode the ``meta_json`` scalar of an open npz; returns ``(meta, error_reason)``."""
    if "meta_json" not in getattr(data, "files", ()):
        return None, "meta_json 缺失"
    try:
        scalar = data["meta_json"]
        text = scalar.item() if hasattr(scalar, "item") else scalar
    except (TypeError, ValueError) as exc:
        return None, f"meta_json 读取失败: {exc}"
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            return None, f"meta_json 非 UTF-8: {exc}"
    if not isinstance(text, str):
        return None, f"meta_json 必须为字符串，实际为 {type(text).__name__}"
    try:
        meta = json.loads(text)
    except ValueError as exc:
        return None, f"meta_json 非法 JSON: {exc}"
    if not isinstance(meta, dict):
        return None, f"meta_json 顶层必须为 JSON 对象，实际为 {type(meta).__name__}"
    return meta, None


def _meta_condition_problem(key, meta, current):
    """Return a mismatch description for one condition key, or ``""`` when it matches."""
    if not isinstance(meta, dict) or key not in meta:
        return f"{key} 缺失"
    value = meta.get(key)
    if key in ("integration_us", "frame_hz"):
        # Strict ints: ``True`` and ``1000.9`` must never pass as 1000.
        if type(value) is not int or type(current) is not int:
            return f"{key} 必须为整数类型，缓存={value!r}"
        if value != current:
            return f"{key} 缓存={value!r} 当前={current!r}"
        return ""
    if key == "gpol_v":
        number = finite_number(value)
        if number is None:
            return f"gpol_v 必须为有限数值，缓存={value!r}"
        if current is None or not math.isclose(number, float(current), rel_tol=0.0,
                                               abs_tol=GPOL_ABS_TOL_V):
            return f"gpol_v 缓存={value!r} 当前={current!r}"
        return ""
    if str(value or "") != str(current or ""):
        return f"{key} 缓存={value!r} 当前={current!r}"
    return ""


def _validate_meta(meta, expected, *, expected_temperatures=None, expected_measurement_id=None):
    """Full strict-metadata check; returns a mismatch description (``""`` when valid)."""
    problems = []
    for key in OPERATING_POINT_CONDITION_KEYS:
        problem = _meta_condition_problem(key, meta, expected.get(key))
        if problem:
            problems.append(problem)
    station_hash = expected.get("station_config_hash")
    if str(meta.get("station_config_hash") or "") != str(station_hash or ""):
        problems.append(f"station_config_hash 缓存={meta.get('station_config_hash')!r} "
                        f"当前={station_hash!r}")
    for key in OPERATING_POINT_IDENTITY_KEYS:
        value = meta.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{key} 必须为非空字符串，缓存={value!r}")
    if expected_measurement_id is not None:
        if str(meta.get("measurement_id") or "") != str(expected_measurement_id):
            problems.append(f"measurement_id 缓存={meta.get('measurement_id')!r} "
                            f"当前={expected_measurement_id!r}")
    temperatures = meta.get("temperatures_c")
    if not isinstance(temperatures, dict):
        problems.append(f"temperatures_c 必须为对象，缓存={temperatures!r}")
    else:
        parsed = {}
        for key in ("v1", "v2", "vm"):
            number = finite_number(temperatures.get(key))
            if number is None:
                problems.append(f"temperatures_c.{key} 必须为有限数值，"
                                f"缓存={temperatures.get(key)!r}")
            else:
                parsed[key] = number
        if expected_temperatures is not None and len(parsed) == 3:
            for key in ("v1", "v2", "vm"):
                try:
                    target = float(expected_temperatures[key])
                except (KeyError, TypeError, ValueError):
                    problems.append(f"expected_temperatures.{key} 缺失或非数值")
                    continue
                if not math.isclose(parsed[key], target, rel_tol=0.0, abs_tol=TEMPERATURE_TOL_C):
                    problems.append(f"temperatures_c.{key} 缓存={parsed[key]!r} 当前={target!r}")
    return "; ".join(problems)


def _validate_arrays(data, keys, ndim, expected_dtypes=None):
    """Validate every required array: ndim, non-empty, numeric dtype, shared shape, all finite.

    ``expected_dtypes`` can pin the exact dtype of specific arrays (e.g. ``frames`` must be
    ``uint16``); a mismatch is reported as ``<key>_dtype_mismatch`` so callers never hand a wrong
    dtype to the SDK (which would raise a ``TypeError`` mid-computation instead of falling back).
    """
    arrays = {}
    problems = []
    available = getattr(data, "files", ())
    pinned = {key: np.dtype(value) for key, value in (expected_dtypes or {}).items()}
    for key in keys:
        if key not in available:
            problems.append(f"{key} 缺失")
            break
        array = np.asarray(data[key])
        if array.ndim != int(ndim):
            problems.append(f"{key} 必须为 {int(ndim)} 维，实际 {array.ndim} 维")
            continue
        if array.size <= 0:
            problems.append(f"{key} 不得为空")
            continue
        if array.dtype.kind not in ("f", "i", "u"):
            problems.append(f"{key} 必须为数值 dtype，实际 {array.dtype}")
            continue
        if key in pinned and array.dtype != pinned[key]:
            problems.append(f"{key}_dtype_mismatch")
            continue
        if not np.all(np.isfinite(array)):
            problems.append(f"{key} 含非有限值（NaN/inf）")
            continue
        arrays[key] = array
    if problems:
        return None, "; ".join(problems)
    shapes = {key: array.shape for key, array in arrays.items()}
    if len(set(shapes.values())) > 1:
        return None, f"数组形状不一致: {shapes}"
    return arrays, ""


def load_operating_point(ctx, *, integration_us, frame_hz, gpol_v, keys=("v1_mean", "v2_mean"),
                         ndim=2, expected_temperatures=None, expected_measurement_id=None,
                         cache_path=None, expected_dtypes=None):
    """Load a ``state/*.npz`` cache only when its metadata *and* payload are fully valid.

    Returns ``(maps, status)``; ``maps`` is ``None`` whenever the cache is absent, unreadable, has
    a malformed/stale ``meta_json`` or a payload that fails the strict array checks.  ``status``
    records the evidence (``accepted``/``reason``/``meta``/``conditions``) for the summary.
    ``cache_path`` overrides the ``ctx.state['op_npz']`` lookup (used for the archived frames).
    """
    status = {"op_npz": None, "accepted": False, "reason": None, "meta": None,
              "conditions": None, "cache_rejected_reason": None,
              "source": "live_capture"}
    op_npz = cache_path if cache_path is not None else ctx.state.get("op_npz")
    if not op_npz:
        status["reason"] = "no_cache_path"
        return None, status
    path = Path(op_npz)
    status["op_npz"] = str(path)
    if not path.is_file():
        status["reason"] = "cache_file_missing"
        return None, status
    expected = operating_point_conditions(ctx, integration_us=integration_us,
                                         frame_hz=frame_hz, gpol_v=gpol_v)
    status["conditions"] = expected
    try:
        with np.load(path) as data:
            meta, meta_error = _parse_operating_point_meta(data)
            status["meta"] = meta
            if meta_error:
                status["reason"] = f"meta_json_invalid:{meta_error}"
                return None, status
            problem = _validate_meta(meta, expected,
                                     expected_temperatures=expected_temperatures,
                                     expected_measurement_id=expected_measurement_id)
            if problem:
                status["reason"] = f"metadata_mismatch:{problem}"
                return None, status
            arrays, array_problem = _validate_arrays(data, tuple(keys), ndim,
                                                     expected_dtypes=expected_dtypes)
            if array_problem:
                status["reason"] = f"cache_payload_invalid:{array_problem}"
                return None, status
            maps = {key: np.array(array, copy=True) for key, array in arrays.items()}
    except Exception as exc:  # a damaged cache degrades to live capture, never crashes the run
        status["reason"] = f"cache_unreadable:{type(exc).__name__}: {exc}"
        return None, status
    status["accepted"] = True
    status["source"] = "state_npz"
    return maps, status


def validate_operating_point_cache(ctx, *, purpose_id, integration_us, frame_hz, gpol_v,
                                  keys=("v1_mean", "v2_mean"), ndim=2,
                                  expected_temperatures=None, expected_measurement_id=None,
                                  cache_path=None, expected_dtypes=None):
    """Load + validate a cached npz, logging a clear warning and falling back on rejection."""
    maps, status = load_operating_point(ctx, integration_us=integration_us, frame_hz=frame_hz,
                                       gpol_v=gpol_v, keys=keys, ndim=ndim,
                                       expected_temperatures=expected_temperatures,
                                       expected_measurement_id=expected_measurement_id,
                                       cache_path=cache_path,
                                       expected_dtypes=expected_dtypes)
    if maps is None:
        reason = status.get("reason") or "unknown"
        status["cache_rejected_reason"] = reason
        status["accepted"] = False
        status["source"] = "live_capture"
        ctx.log(f"[warn] {purpose_id} 拒绝缓存（{reason}），改为现场重新采集")
    return maps, status
