"""Atomic JSON persistence for drift long-run journal and calibration index (zero Qt).

Extracted from :mod:`ir_test_runner.drift_service` to separate durable storage from
orchestration state transitions.  All error classes and serialization helpers are passed
in (or imported lazily without cycles) so :mod:`ir_test_runner.drift_service` remains the
single public error hierarchy.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SCHEMA = "ir.drift.journal/1"
CALIBRATION_INDEX_SCHEMA = "ir.drift.calibration-index/1"

__all__ = [
    "SCHEMA",
    "CALIBRATION_INDEX_SCHEMA",
    "atomic_write_text",
    "utc_now_iso",
    "iso_from_epoch",
    "DriftJournal",
    "CalibrationIndex",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")


def atomic_write_text(path: Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    item_fn = getattr(value, "item", None)
    if callable(item_fn):
        try:
            return _jsonable(item_fn())
        except Exception:
            pass
    return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class DriftJournal:
    """Single JSON journal rewritten atomically on every committed point."""

    def __init__(
        self,
        path: Path,
        plan: Any,
        *,
        clock_source: str,
        time_base_epoch: float,
        write_text: Callable[[Path, str], None] | None = None,
        now_iso: Callable[[], str] | None = None,
        existing: Mapping[str, Any] | None = None,
    ) -> None:
        self.path = Path(path)
        self.plan = plan
        self.clock_source = clock_source
        self.time_base_epoch = float(time_base_epoch)
        self._write_text = write_text or atomic_write_text
        self._now_iso = now_iso or utc_now_iso
        if existing is not None:
            self.data = json.loads(_canonical_json(existing))
        else:
            created = iso_from_epoch(self.time_base_epoch)
            self.data = {
                "schema": SCHEMA,
                "plan": plan.to_dict(include_runtime=True),
                "plan_fingerprint": plan.fingerprint(),
                "time_base_epoch": self.time_base_epoch,
                "clock_source": clock_source,
                "created_at": created,
                "updated_at": created,
                "state": "idle",
                "phase": "idle",
                "error": "",
                "hold_started_at": "",
                "hold_start_epoch": None,
                "next_slot": 0,
                "rows": [],
                "calibration_rows": [],
                "missed": [],
                "events": [],
                "notes": [],
                "exports": {},
                "calibration_ids": [],
                "paused_total_s": 0.0,
            }

    @classmethod
    def load(
        cls,
        path: Path,
        plan: Any,
        *,
        commit_error_cls: type[Exception] = RuntimeError,
        config_error_cls: type[Exception] = ValueError,
    ) -> "DriftJournal":
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise commit_error_cls(f"读取长测日志失败 {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise commit_error_cls(f"长测日志损坏 {path}: {exc}") from exc
        if not isinstance(payload, Mapping) or payload.get("schema") != SCHEMA:
            raise config_error_cls(f"不是长测日志: {path}")
        journal = cls(
            Path(path),
            plan,
            clock_source=str(payload.get("clock_source") or "wall"),
            time_base_epoch=float(payload.get("time_base_epoch") or 0.0),
            existing=payload,
        )
        stored = str(payload.get("plan_fingerprint") or "")
        if stored and stored != plan.fingerprint():
            raise config_error_cls(
                "长测日志的配方/计划指纹与当前计划不一致，拒绝恢复（不会覆盖已有结果）"
            )
        return journal

    @property
    def rows(self) -> list[dict[str, Any]]:
        rows = self.data.get("rows")
        return rows if isinstance(rows, list) else []

    @property
    def calibration_rows(self) -> list[dict[str, Any]]:
        rows = self.data.get("calibration_rows")
        return rows if isinstance(rows, list) else []

    @property
    def missed(self) -> list[dict[str, Any]]:
        rows = self.data.get("missed")
        return rows if isinstance(rows, list) else []

    @property
    def events(self) -> list[dict[str, Any]]:
        rows = self.data.get("events")
        return rows if isinstance(rows, list) else []

    @property
    def notes(self) -> list[dict[str, Any]]:
        rows = self.data.get("notes")
        return rows if isinstance(rows, list) else []

    @property
    def next_slot(self) -> int:
        return max(0, _as_int(self.data.get("next_slot"), 0))

    def set_state(self, state: str, *, phase: str | None = None, error: str = "") -> None:
        self.data["state"] = str(state)
        if phase is not None:
            self.data["phase"] = str(phase)
        if error or state in {"finished", "failed", "stopped"}:
            self.data["error"] = str(error)
        self.save()

    def set_hold_start(self, epoch: float) -> None:
        self.data["hold_start_epoch"] = float(epoch)
        self.data["hold_started_at"] = iso_from_epoch(epoch)
        self.save()

    def append_point_row(self, row: Mapping[str, Any]) -> None:
        self.rows.append(_jsonable(dict(row)))
        self.save()

    def finish_slot(self, slot_index: int) -> None:
        slot = int(slot_index)
        if slot < 0:
            return
        self.data["next_slot"] = max(self.next_slot, slot + 1)
        self.save()

    def rows_for_slot(self, slot_index: int) -> list[dict[str, Any]]:
        slot = int(slot_index)
        return [row for row in self.rows if _as_int(row.get("slot_index"), -1) == slot]

    def append_calibration_row(self, row: Mapping[str, Any]) -> None:
        self.calibration_rows.append(_jsonable(dict(row)))
        self.save()

    def record_missed(self, slot_index: int, reason: str, *, at: str = "") -> None:
        slot = int(slot_index)
        if any(_as_int(item.get("slot_index"), -1) == slot for item in self.missed):
            return
        self.missed.append(
            {
                "slot_index": slot,
                "reason": str(reason or "missed"),
                "at": at or self._now_iso(),
            }
        )
        self.data["next_slot"] = max(self.next_slot, slot + 1)
        self.save()

    def event(
        self, message: str, *, level: str = "info", phase: str = "", slot_index: int = -1
    ) -> None:
        at = self._now_iso()
        item = {
            "at": at,
            "level": str(level),
            "message": str(message),
            "phase": str(phase or self.data.get("phase") or ""),
            "slot_index": int(slot_index),
        }
        limit = max(10, int(self.plan.max_log_lines))
        self.events.append(item)
        if len(self.events) > limit:
            del self.events[: len(self.events) - limit]
        note = {"at": at, "level": item["level"], "message": item["message"]}
        self.notes.append(note)
        if len(self.notes) > limit:
            del self.notes[: len(self.notes) - limit]

    def set_exports(self, exports: Mapping[str, Any]) -> None:
        self.data["exports"] = {str(k): str(v) for k, v in exports.items()}
        self.save()

    def set_paused_total(self, seconds: float) -> None:
        self.data["paused_total_s"] = max(0.0, float(seconds))

    def save(self) -> None:
        self.data["updated_at"] = self._now_iso()
        try:
            self._write_text(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))
        except OSError as exc:
            from ir_test_runner.drift_service import DriftCommitError

            raise DriftCommitError(f"原子提交长测日志失败 {self.path}: {exc}") from exc


class CalibrationIndex:
    """Per-work-point K/B + independent Bₙ records, atomically persisted."""

    def __init__(
        self,
        path: Path,
        plan: Any,
        *,
        write_text: Callable[[Path, str], None] | None = None,
        now_iso: Callable[[], str] | None = None,
    ) -> None:
        self.path = Path(path)
        self.plan = plan
        self._write_text = write_text or atomic_write_text
        self._now_iso = now_iso or utc_now_iso
        self.records: list[dict[str, Any]] = []
        self.updated_at = ""
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                from ir_test_runner.drift_service import DriftCommitError

                raise DriftCommitError(f"读取标定索引失败 {self.path}: {exc}") from exc
            if isinstance(payload, Mapping):
                stored = payload.get("records")
                if isinstance(stored, list):
                    self.records = [dict(item) for item in stored if isinstance(item, Mapping)]
                self.updated_at = str(payload.get("updated_at") or "")

    def find(self, point: Any) -> dict[str, Any] | None:
        key = point.calibration_key(self.plan)
        for record in self.records:
            if str(record.get("calibration_key") or "") == key:
                return record
        return None

    def require(self, points: Sequence[Any]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        missing: list[str] = []
        failed: list[str] = []
        for point in points:
            record = self.find(point)
            if record is None:
                missing.append(point.point_id)
                continue
            if _as_bool(record.get("bn_passed"), False) is not True:
                failed.append(point.point_id)
                continue
            found.append(record)
        if missing or failed:
            from ir_test_runner.drift_service import DriftCalibrationError

            detail = []
            if missing:
                detail.append(f"缺少标定: {', '.join(missing)}")
            if failed:
                detail.append(f"独立 Bₙ 验证未通过: {', '.join(failed)}")
            raise DriftCalibrationError("；".join(detail))
        return found

    def record(self, record: Mapping[str, Any]) -> None:
        item = _jsonable(dict(record))
        key = str(item.get("calibration_key") or "")
        calibration_id = str(item.get("calibration_id") or "")
        self.records = [
            existing
            for existing in self.records
            if str(existing.get("calibration_key") or "") != key
            and str(existing.get("calibration_id") or "") != calibration_id
        ]
        self.records.append(item)
        self.updated_at = self._now_iso()
        self.save()

    def save(self) -> None:
        payload = {
            "schema": CALIBRATION_INDEX_SCHEMA,
            "recipe_id": self.plan.recipe_id,
            "recipe_version": self.plan.recipe_version,
            "plan_fingerprint": self.plan.fingerprint(),
            "updated_at": self.updated_at or utc_now_iso(),
            "records": self.records,
        }
        try:
            self._write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError as exc:
            from ir_test_runner.drift_service import DriftCommitError

            raise DriftCommitError(f"原子提交标定索引失败 {self.path}: {exc}") from exc
