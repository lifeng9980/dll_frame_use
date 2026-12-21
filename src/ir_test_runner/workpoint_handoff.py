"""Relaxed cross-project workpoint handoff contract and FPA改 timing/flicker guards (zero Qt).

Design rules:
* **No SHA-256 file lock** — handoff JSON/JSONC files remain human-editable under SOP; any
  legacy ``sha256`` field is ignored instead of rejecting manual TE edits.
* **Physical & runtime safety enforced** — ``integration_us <= 1_000_000 // frame_hz``,
  ``frame_hz`` and ``readout_mode`` propagate verbatim into ``DriftWorkPoint``, active
  runs/streams reject mid-run handoff overrides, and incompatible array geometry or pixel
  polarity is blocked when known.  Chip/calibration/rule labels surface as non-blocking
  SOP differences by default.
* **ACK-verified temporary power integration restore** — caps temporary integration at
  ``min(tint0_us, 19500)`` (switching to ``temp_frame_hz`` when needed), verifies ``ack_ok``
  on both enter and exit, and raises :class:`CriticalFaultError` if restoration fails or NAKs.
* **Zero-frame flicker skip** — ``frame_count <= 0`` always returns ``"skipped"`` (``"跳过"``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Mapping, Sequence

from ir_test_runner.context import CriticalFaultError

__all__ = [
    "HANDOFF_MANIFEST_KIND",
    "HANDOFF_SCHEMA_VERSION",
    "POWER_TEMP_TINT_CAP_US",
    "TemporaryPowerIntegrationScope",
    "WorkpointCandidate",
    "WorkpointHandoffError",
    "WorkpointHandoffManifest",
    "build_handoff_manifest",
    "evaluate_flicker_verdict",
    "is_handoff_manifest_mapping",
    "load_handoff_manifest",
    "normalize_readout_mode",
    "plan_temporary_power_integration",
    "save_handoff_manifest_atomic",
    "validate_handoff_for_import",
]

HANDOFF_SCHEMA_VERSION = 1
HANDOFF_MANIFEST_KIND = "ws1000.workpoint_handoff"
POWER_TEMP_TINT_CAP_US = 19500
VALID_POLARITIES = frozenset({"normal", "inverted"})
VALID_READOUT_MODES = frozenset({"IWR", "ITR"})

_JSONC_COMMENT_RE = re.compile(
    r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/',
    re.MULTILINE,
)


class WorkpointHandoffError(ValueError):
    """Raised when a workpoint handoff violates physical timing or active-runtime safety."""


def _strip_jsonc_text(text: str) -> str:
    stripped = _JSONC_COMMENT_RE.sub(lambda m: m.group(1) or "", text)
    return re.sub(r",(\s*[}\]])", r"\1", stripped)


def _require_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or value is None:
        raise WorkpointHandoffError(f"{label} 必须是整数")
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkpointHandoffError(f"{label} 必须是整数: {value!r}") from exc
    if isinstance(value, float) and not value.is_integer():
        raise WorkpointHandoffError(f"{label} 不能为小数: {value!r}")
    return num


def normalize_readout_mode(raw: Any, *, allow_empty: bool = False) -> str:
    """Normalize ``IWR``/``ITR`` tokens (including ``0 (IWR/默认)`` and ``1 (ITR)``)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if allow_empty:
            return ""
        return "IWR"
    if isinstance(raw, bool):
        raise WorkpointHandoffError(f"readout_mode 不支持布尔值: {raw!r}")
    if isinstance(raw, (int, float)):
        if raw in (0, 1):
            return "ITR" if int(raw) == 1 else "IWR"
        raise WorkpointHandoffError(f"readout_mode 只支持 0/1 或 IWR/ITR: {raw!r}")
    text = str(raw).strip()
    lower = text.casefold()
    if lower in ("iwr", "0") or lower.startswith("0 ") or "iwr" in lower:
        return "IWR"
    if lower in ("itr", "1") or lower.startswith("1 ") or "itr" in lower:
        return "ITR"
    raise WorkpointHandoffError(f"readout_mode 不支持: {raw!r}")


def _check_frame_period(integration_us: int, frame_hz: int, label: str) -> int:
    if frame_hz <= 0 or frame_hz > 1_000_000:
        raise WorkpointHandoffError(f"{label} 帧频越界: {frame_hz} Hz")
    period_us = 1_000_000 // frame_hz
    if integration_us <= 0 or integration_us > period_us:
        raise WorkpointHandoffError(
            f"{label} 积分时间 {integration_us} μs 超过 {frame_hz} Hz 的帧周期 {period_us} μs"
        )
    return period_us


@dataclass(frozen=True)
class WorkpointCandidate:
    """Single candidate workpoint entry with validated physical frame-period timing."""

    point_id: str
    gpol_mv: int
    integration_us: int
    readout_mode: str = "IWR"
    frame_hz: int = 50
    source_stage: str = ""
    batch_ref: str = ""

    def __post_init__(self) -> None:
        pid = str(self.point_id or "").strip()
        if not pid:
            raise WorkpointHandoffError("point_id 不能为空")
        object.__setattr__(self, "point_id", pid)

        mv = _require_int(self.gpol_mv, "gpol_mv")
        if not (0 <= mv <= 3300):
            raise WorkpointHandoffError(f"工作点 {pid} gpol_mv 越界 (0..3300): {mv}")
        object.__setattr__(self, "gpol_mv", mv)

        tint = _require_int(self.integration_us, "integration_us")
        hz = _require_int(self.frame_hz, "frame_hz")
        _check_frame_period(tint, hz, f"工作点 {pid}")
        object.__setattr__(self, "integration_us", tint)
        object.__setattr__(self, "frame_hz", hz)

        mode = normalize_readout_mode(self.readout_mode)
        object.__setattr__(self, "readout_mode", mode)
        object.__setattr__(self, "source_stage", str(self.source_stage or "").strip())
        object.__setattr__(self, "batch_ref", str(self.batch_ref or "").strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "point_id": self.point_id,
            "gpol_mv": self.gpol_mv,
            "integration_us": self.integration_us,
            "readout_mode": self.readout_mode,
            "frame_hz": self.frame_hz,
            "source_stage": self.source_stage,
            "batch_ref": self.batch_ref,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "WorkpointCandidate":
        if not isinstance(data, Mapping):
            raise WorkpointHandoffError("候选工作点必须是对象")
        raw_mv = data.get("gpol_mv")
        if raw_mv is None and data.get("gpol_v") is not None:
            raw_mv = round(float(data["gpol_v"]) * 1000)
        return cls(
            point_id=str(data.get("point_id") or data.get("id") or ""),
            gpol_mv=_require_int(raw_mv, "gpol_mv"),
            integration_us=_require_int(
                data.get("integration_us", data.get("tint_us")),
                "integration_us",
            ),
            readout_mode=normalize_readout_mode(data.get("readout_mode", data.get("itr_mode", "IWR"))),
            frame_hz=_require_int(data.get("frame_hz", data.get("frame_rate_hz", 50)), "frame_hz"),
            source_stage=str(data.get("source_stage") or ""),
            batch_ref=str(data.get("batch_ref") or ""),
        )


@dataclass(frozen=True)
class WorkpointHandoffManifest:
    """Human-editable workpoint handoff manifest between short-test and drift projects."""

    work_points: tuple[WorkpointCandidate, ...]
    schema_version: int = HANDOFF_SCHEMA_VERSION
    manifest_kind: str = HANDOFF_MANIFEST_KIND
    source_project_id: str = ""
    run_id: str = ""
    device_id: str = ""
    geometry: tuple[int, int] = (0, 0)
    polarity: str = ""
    calibration_version: str = ""
    source_mode: str = ""
    candidate_rule: str = ""
    rule_approved: bool = False
    release_authorized: bool = False
    created_at: str = ""

    def __post_init__(self) -> None:
        if self.schema_version != HANDOFF_SCHEMA_VERSION:
            raise WorkpointHandoffError(
                f"不支持的交接清单 schema_version: {self.schema_version!r}"
            )
        if self.manifest_kind and self.manifest_kind != HANDOFF_MANIFEST_KIND:
            raise WorkpointHandoffError(
                f"不支持的交接清单类型: {self.manifest_kind!r}"
            )
        object.__setattr__(self, "manifest_kind", HANDOFF_MANIFEST_KIND)
        object.__setattr__(self, "source_project_id", str(self.source_project_id or "").strip())
        object.__setattr__(self, "run_id", str(self.run_id or "").strip())
        object.__setattr__(self, "device_id", str(self.device_id or "").strip())

        if not self.geometry:
            geom_tuple = (0, 0)
        else:
            if not isinstance(self.geometry, (tuple, list)) or len(self.geometry) != 2:
                raise WorkpointHandoffError("geometry 必须是 [width, height]")
            w = _require_int(self.geometry[0], "geometry.width")
            h = _require_int(self.geometry[1], "geometry.height")
            if (w == 0 and h == 0):
                geom_tuple = (0, 0)
            elif w > 0 and h > 0:
                geom_tuple = (w, h)
            else:
                raise WorkpointHandoffError(f"geometry 尺寸必须同时为正整数: {(w, h)}")
        object.__setattr__(self, "geometry", geom_tuple)

        pol = str(self.polarity or "").strip().lower()
        if pol and pol not in VALID_POLARITIES:
            raise WorkpointHandoffError(f"polarity 无效: {self.polarity!r}")
        object.__setattr__(self, "polarity", pol)
        object.__setattr__(self, "calibration_version", str(self.calibration_version or "").strip())
        object.__setattr__(self, "source_mode", str(self.source_mode or "").strip().lower())
        object.__setattr__(self, "candidate_rule", str(self.candidate_rule or "").strip())

        pts = tuple(self.work_points)
        if len(pts) < 2:
            raise WorkpointHandoffError("交接清单至少需要 2 个候选工作点")
        ids = [p.point_id for p in pts]
        if len(set(ids)) != len(ids):
            raise WorkpointHandoffError("交接清单存在重复的 point_id")
        combos = [(p.gpol_mv, p.integration_us, p.readout_mode, p.frame_hz) for p in pts]
        if len(set(combos)) != len(combos):
            raise WorkpointHandoffError("交接清单存在完全重复的 (GPOL, 积分, 模式, 帧率) 工作点")
        object.__setattr__(self, "work_points", pts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_kind": self.manifest_kind,
            "source_project_id": self.source_project_id,
            "run_id": self.run_id,
            "device_id": self.device_id,
            "geometry": [self.geometry[0], self.geometry[1]],
            "polarity": self.polarity,
            "calibration_version": self.calibration_version,
            "source_mode": self.source_mode,
            "candidate_rule": self.candidate_rule,
            "rule_approved": bool(self.rule_approved),
            "release_authorized": bool(self.release_authorized),
            "created_at": self.created_at,
            "work_points": [p.to_dict() for p in self.work_points],
        }

    def to_drift_work_points(
        self,
        *,
        high_c: float = 35.0,
        low_c: float = 20.0,
        hold_c: float = 27.5,
    ) -> list[dict[str, Any]]:
        for name, val in (("high_c", high_c), ("low_c", low_c), ("hold_c", hold_c)):
            if not math.isfinite(float(val)):
                raise WorkpointHandoffError(f"{name} 非有限值: {val!r}")
        if float(high_c) <= float(low_c):
            raise WorkpointHandoffError("high_c 必须高于 low_c")
        temps: list[tuple[str, float]] = [("high", float(high_c))]
        if abs(float(hold_c) - float(high_c)) > 1e-6 and abs(float(hold_c) - float(low_c)) > 1e-6:
            temps.append(("hold", float(hold_c)))
        temps.append(("low", float(low_c)))

        width, height = self.geometry
        expanded: list[dict[str, Any]] = []
        for wp in self.work_points:
            for role, temp_val in temps:
                expanded.append(
                    {
                        "point_id": f"{wp.point_id}_{role}",
                        "temperature_c": temp_val,
                        "gpol_v": round(wp.gpol_mv / 1000.0, 6),
                        "integration_us": wp.integration_us,
                        "frame_hz": wp.frame_hz,
                        "readout_mode": wp.readout_mode,
                        "width": width,
                        "height": height,
                        "note": (
                            f"handoff:{self.device_id or 'dut'}:{wp.readout_mode}:{wp.frame_hz}Hz:"
                            f"{wp.batch_ref or wp.source_stage or 'prefill'}"
                        ),
                    }
                )
        return expanded


def is_handoff_manifest_mapping(data: Any) -> bool:
    return isinstance(data, Mapping) and data.get("manifest_kind") == HANDOFF_MANIFEST_KIND


def build_handoff_manifest(
    *,
    work_points: Sequence[WorkpointCandidate | Mapping[str, Any]],
    source_project_id: str = "",
    run_id: str = "",
    device_id: str = "",
    geometry: tuple[int, int] | Sequence[int] = (0, 0),
    polarity: str = "",
    calibration_version: str = "",
    source_mode: str = "",
    candidate_rule: str = "",
    rule_approved: bool = False,
    release_authorized: bool = False,
    created_at: str | None = None,
) -> WorkpointHandoffManifest:
    candidates = tuple(
        wp if isinstance(wp, WorkpointCandidate) else WorkpointCandidate.from_mapping(wp)
        for wp in work_points
    )
    stamp = (
        str(created_at)
        if created_at is not None
        else datetime.now(timezone.utc).isoformat()
    )
    geom = (int(geometry[0]), int(geometry[1])) if len(geometry) == 2 else (0, 0)
    return WorkpointHandoffManifest(
        work_points=candidates,
        schema_version=HANDOFF_SCHEMA_VERSION,
        manifest_kind=HANDOFF_MANIFEST_KIND,
        source_project_id=source_project_id,
        run_id=run_id,
        device_id=device_id,
        geometry=geom,
        polarity=polarity,
        calibration_version=calibration_version,
        source_mode=source_mode,
        candidate_rule=candidate_rule,
        rule_approved=rule_approved,
        release_authorized=release_authorized,
        created_at=stamp,
    )


def load_handoff_manifest(source: Path | str | Mapping[str, Any]) -> WorkpointHandoffManifest:
    """Load a handoff JSON/JSONC file or mapping (manual edits allowed; no SHA-256 lock)."""
    if isinstance(source, Mapping):
        raw = dict(source)
    else:
        path = Path(source)
        if not path.is_file():
            raise WorkpointHandoffError(f"交接清单文件不存在: {path}")
        try:
            raw = json.loads(_strip_jsonc_text(path.read_text(encoding="utf-8-sig")))
        except Exception as exc:
            raise WorkpointHandoffError(f"交接清单不是合法 JSON/JSONC: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise WorkpointHandoffError("交接清单根节点必须是 JSON 对象")

    raw_pts = raw.get("work_points", raw.get("points"))
    if not isinstance(raw_pts, Sequence) or isinstance(raw_pts, (str, bytes)):
        raise WorkpointHandoffError("交接清单缺少 work_points 列表")

    geom_raw = raw.get("geometry")
    if geom_raw is None:
        geom = (0, 0)
    elif isinstance(geom_raw, Sequence) and not isinstance(geom_raw, (str, bytes)) and len(geom_raw) == 2:
        geom = (_require_int(geom_raw[0], "geometry.width"), _require_int(geom_raw[1], "geometry.height"))
    else:
        raise WorkpointHandoffError("交接清单 geometry 必须是长度为 2 的数组 [width, height]")

    schema_ver = _require_int(raw.get("schema_version", HANDOFF_SCHEMA_VERSION), "schema_version")
    return WorkpointHandoffManifest(
        work_points=tuple(WorkpointCandidate.from_mapping(item) for item in raw_pts),
        schema_version=schema_ver,
        manifest_kind=str(raw.get("manifest_kind") or HANDOFF_MANIFEST_KIND),
        source_project_id=str(raw.get("source_project_id") or ""),
        run_id=str(raw.get("run_id") or ""),
        device_id=str(raw.get("device_id") or ""),
        geometry=geom,
        polarity=str(raw.get("polarity") or ""),
        calibration_version=str(raw.get("calibration_version") or ""),
        source_mode=str(raw.get("source_mode") or ""),
        candidate_rule=str(raw.get("candidate_rule") or ""),
        rule_approved=bool(raw.get("rule_approved", False)),
        release_authorized=bool(raw.get("release_authorized", False)),
        created_at=str(raw.get("created_at") or ""),
    )


def save_handoff_manifest_atomic(target: Path | str, manifest: WorkpointHandoffManifest) -> Path:
    """Atomically write ``manifest`` to ``target`` without overwriting an existing file."""
    out = Path(target)
    if out.exists():
        raise WorkpointHandoffError(f"交接清单目标文件已存在，禁止覆盖: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        manifest.to_dict(),
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=str(out.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if out.exists():
            raise WorkpointHandoffError(f"交接清单目标文件已存在，禁止覆盖: {out}")
        os.replace(tmp_name, out)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return out


def validate_handoff_for_import(
    source: WorkpointHandoffManifest | Path | str | Mapping[str, Any],
    *,
    runner_busy: bool = False,
    expected_device_id: str = "",
    expected_geometry: tuple[int, int] | Sequence[int] | None = None,
    expected_polarity: str = "",
    expected_calibration_version: str = "",
    target_mode: str = "simulation",
    strict_identity: bool = False,
    high_c: float = 35.0,
    low_c: float = 20.0,
    hold_c: float = 27.5,
) -> dict[str, Any]:
    """Validate physical/runtime compatibility and return SOP advisory differences.

    Hard blocks (always enforced):
    * ``runner_busy=True`` (running / paused / active stream)
    * ``integration_us > 1_000_000 // frame_hz``
    * explicit array geometry mismatch (e.g. 640x512 vs 320x256)
    * explicit pixel polarity mismatch (normal vs inverted)

    SOP advisory differences (non-blocking unless ``strict_identity=True``):
    * ``device_id`` / ``calibration_version`` differences, ``rule_approved=False``,
      and ``source_mode == "synthetic"``.
    """
    if runner_busy:
        raise WorkpointHandoffError("运行、暂停、清理或设备取流占用期间禁止导入工作点交接清单")
    manifest = (
        source
        if isinstance(source, WorkpointHandoffManifest)
        else load_handoff_manifest(source)
    )

    if expected_geometry is not None and len(expected_geometry) == 2:
        exp_g = (int(expected_geometry[0]), int(expected_geometry[1]))
        if exp_g != (0, 0) and manifest.geometry != (0, 0) and manifest.geometry != exp_g:
            raise WorkpointHandoffError(
                f"阵列几何不匹配: 清单为 {manifest.geometry}，当前工位为 {exp_g}"
            )
    if expected_polarity and manifest.polarity and manifest.polarity != expected_polarity.strip().lower():
        raise WorkpointHandoffError(
            f"像素极性不匹配: 清单为 {manifest.polarity!r}，当前工位为 {expected_polarity.strip().lower()!r}"
        )

    warnings: list[str] = []
    differences: dict[str, dict[str, Any]] = {}
    if expected_device_id and manifest.device_id != expected_device_id.strip():
        msg = (
            f"[SOP 核对] 器件编号差异: 清单为 {manifest.device_id or '<未填>'!r}，"
            f"当前工位为 {expected_device_id.strip()!r}"
        )
        warnings.append(msg)
        differences["device_id"] = {"manifest": manifest.device_id, "current": expected_device_id.strip()}
    if (
        expected_calibration_version
        and manifest.calibration_version != expected_calibration_version.strip()
    ):
        msg = (
            f"[SOP 核对] 标定版本差异: 清单为 {manifest.calibration_version or '<未填>'!r}，"
            f"当前为 {expected_calibration_version.strip()!r}"
        )
        warnings.append(msg)
        differences["calibration_version"] = {
            "manifest": manifest.calibration_version,
            "current": expected_calibration_version.strip(),
        }
    if not manifest.rule_approved:
        warnings.append("[SOP 核对] 候选生成规则尚未签批 (rule_approved=false)，请人工确认后执行")
    if str(target_mode).strip().lower() == "hardware" and manifest.source_mode == "synthetic":
        warnings.append("[SOP 核对] 清单来源为合成演示数据 (synthetic)，实机测试前请确认工作点")

    if strict_identity and warnings:
        raise WorkpointHandoffError("；".join(warnings))

    drift_points = manifest.to_drift_work_points(
        high_c=high_c,
        low_c=low_c,
        hold_c=hold_c,
    )
    return {
        "prefill_only": True,
        "manifest": manifest,
        "device_id": manifest.device_id,
        "geometry": manifest.geometry,
        "polarity": manifest.polarity,
        "calibration_version": manifest.calibration_version,
        "rule_approved": manifest.rule_approved,
        "release_authorized": False,
        "warnings": warnings,
        "differences": differences,
        "candidate_count": len(manifest.work_points),
        "drift_work_points": drift_points,
    }


def plan_temporary_power_integration(
    tint0_us: int,
    *,
    frame_hz: int = 50,
    temp_frame_hz: int | None = None,
    blank_us: int | None = None,
    cap_us: int = POWER_TEMP_TINT_CAP_US,
) -> dict[str, Any]:
    """Compute physically valid temporary power-test timing ``min(Tint0, 19500 us)`` and restore plan."""
    orig_tint = _require_int(tint0_us, "tint0_us")
    orig_hz = _require_int(frame_hz, "frame_hz")
    cap = _require_int(cap_us, "cap_us")
    if cap <= 0:
        raise ValueError(f"临时积分上限必须为正整数: {cap}")
    orig_period_us = _check_frame_period(orig_tint, orig_hz, "原工作点")
    orig_blank = (
        orig_period_us - orig_tint
        if blank_us is None
        else _require_int(blank_us, "blank_us")
    )
    if orig_blank < 0:
        raise ValueError(f"原空白时间不能为负数: {orig_blank}")

    work_hz = orig_hz if temp_frame_hz is None else _require_int(temp_frame_hz, "temp_frame_hz")
    temp_tint = min(orig_tint, cap)
    temp_period_us = _check_frame_period(temp_tint, work_hz, "功耗临时工作点")
    temp_blank = temp_period_us - temp_tint
    return {
        "original_tint_us": orig_tint,
        "original_frame_hz": orig_hz,
        "original_blank_us": orig_blank,
        "temporary_tint_us": temp_tint,
        "temporary_frame_hz": work_hz,
        "temporary_blank_us": temp_blank,
        "capped": temp_tint < orig_tint or work_hz != orig_hz,
        "cap_us": cap,
    }


def _verify_timing_ack(reply: Any, stage_label: str) -> None:
    if not isinstance(reply, Mapping):
        raise CriticalFaultError(f"{stage_label}未返回有效回执对象: {reply!r}")
    ack = reply.get("ack_ok")
    if ack is None:
        ack = reply.get("ok")
    if ack is not True:
        raise CriticalFaultError(f"{stage_label}未获明确布尔 ACK (ack_ok=True): {dict(reply)}")


class TemporaryPowerIntegrationScope:
    """Context manager guaranteeing ACK-verified restoration of original ``(tint, hz, blank)``."""

    def __init__(
        self,
        *,
        tint0_us: int,
        frame_hz: int,
        apply_fn: Callable[[int, int, int], Any],
        temp_frame_hz: int | None = None,
        blank_us: int | None = None,
        cap_us: int = POWER_TEMP_TINT_CAP_US,
    ) -> None:
        if not callable(apply_fn):
            raise TypeError("apply_fn 必须是可调用的时序下发函数")
        self.plan = plan_temporary_power_integration(
            tint0_us,
            frame_hz=frame_hz,
            temp_frame_hz=temp_frame_hz,
            blank_us=blank_us,
            cap_us=cap_us,
        )
        self._apply_fn = apply_fn
        self.entered = False
        self.restored = False

    def __enter__(self) -> dict[str, Any]:
        reply = self._apply_fn(
            int(self.plan["temporary_tint_us"]),
            int(self.plan["temporary_frame_hz"]),
            int(self.plan["temporary_blank_us"]),
        )
        _verify_timing_ack(
            reply,
            f"功耗临时时序下发 ({self.plan['temporary_tint_us']} μs @ {self.plan['temporary_frame_hz']} Hz) ",
        )
        self.entered = True
        return dict(self.plan)

    def __exit__(self, exc_type, exc, _tb) -> bool:
        if not self.entered:
            return False
        self.restored = False
        try:
            reply = self._apply_fn(
                int(self.plan["original_tint_us"]),
                int(self.plan["original_frame_hz"]),
                int(self.plan["original_blank_us"]),
            )
            _verify_timing_ack(
                reply,
                f"功耗测试退出恢复原时序 ({self.plan['original_tint_us']} μs @ {self.plan['original_frame_hz']} Hz) ",
            )
            self.restored = True
        except Exception as restore_exc:
            msg = (
                f"功耗测试退出后恢复原时序 ({self.plan['original_tint_us']} μs @ "
                f"{self.plan['original_frame_hz']} Hz) 失败: {restore_exc}"
            )
            if exc is not None:
                raise CriticalFaultError(msg) from exc
            if isinstance(restore_exc, CriticalFaultError):
                raise
            raise CriticalFaultError(msg) from restore_exc
        return False


def evaluate_flicker_verdict(
    frame_count: int | None,
    flicker_count: int | None = None,
    *,
    max_allowed: int | None = None,
) -> dict[str, Any]:
    """Evaluate flicker batch verdict; 0-frame batches MUST report ``skipped``, never ``pass``."""
    frames = 0 if frame_count is None else _require_int(frame_count, "frame_count")
    if frames <= 0:
        return {
            "status": "skipped",
            "label": "跳过",
            "passed": None,
            "frame_count": 0,
            "flicker_count": None,
            "max_allowed": max_allowed,
        }
    if flicker_count is None:
        raise ValueError("有效帧数大于 0 时必须提供闪元计数 flicker_count")
    count = _require_int(flicker_count, "flicker_count")
    if count < 0:
        raise ValueError("flicker_count 不能为负数")
    if max_allowed is None:
        return {
            "status": "pending_criterion",
            "label": "待复核",
            "passed": None,
            "frame_count": frames,
            "flicker_count": count,
            "max_allowed": None,
        }
    limit = _require_int(max_allowed, "max_allowed")
    passed = count <= limit
    return {
        "status": "pass" if passed else "fail",
        "label": "通过" if passed else "超限",
        "passed": passed,
        "frame_count": frames,
        "flicker_count": count,
        "max_allowed": limit,
    }
