"""Ownership epochs, pause-boundary degradation rules, and crash-safe handoff audit ledger."""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from powers import expect_rating


ALLOWED_DEGRADATIONS = {
    ("managed", "attach"),
    ("managed", "manual"),
    ("attach", "manual"),
}

SHUTDOWN_OWNER_FOR_MODE = {
    "managed": "software",
    "attach": "external",
    "manual": "operator",
}


@dataclass
class RoleOwnership:
    role: str
    mode: str
    write_authority: bool
    shutdown_owner: str
    ownership_epoch: int
    device_id: str | None
    channel: int | None
    isolated: bool = False
    isolated_reason: str | None = None
    degraded_from: str | None = None
    last_handoff_utc: str | None = None

    @classmethod
    def from_role(cls, role_name: str, role_cfg: dict) -> "RoleOwnership":
        mode = role_cfg.get("mode", "managed")
        if mode not in SHUTDOWN_OWNER_FOR_MODE:
            raise ValueError(f"roles.{role_name}.mode={mode!r} 无效")
        return cls(
            role=role_name,
            mode=mode,
            write_authority=(mode == "managed"),
            shutdown_owner=SHUTDOWN_OWNER_FOR_MODE[mode],
            ownership_epoch=0,
            device_id=role_cfg.get("device"),
            channel=role_cfg.get("channel"),
        )

    def to_dict(self) -> dict:
        return asdict(self)


def validate_degradation_transition(old_mode: str, new_mode: str) -> None:
    if old_mode == new_mode:
        return
    if (old_mode, new_mode) not in ALLOWED_DEGRADATIONS:
        raise PermissionError(
            f"同一次已开始会话禁止从 {old_mode!r} 反向恢复到 {new_mode!r}；如需收回写权限请新建会话"
        )


def validate_symmetric_power_handoff(det_reading: dict, cool_reading: dict, det_cfg: dict, cool_cfg: dict) -> None:
    det_on = bool(det_reading["enabled"])
    cool_on = bool(cool_reading["enabled"])
    if det_on != cool_on:
        raise RuntimeError(
            f"电源处于非对称状态 (detector_power.enabled={det_on}, cooler_power.enabled={cool_on})，禁止带半路状态移交所有权"
        )
    if det_on:
        expect_rating(det_reading, float(det_cfg.get("expected_voltage_v", 12.0)), float(det_cfg.get("expected_current_a", 2.0)))
        expect_rating(cool_reading, float(cool_cfg.get("expected_voltage_v", 12.0)), float(cool_cfg.get("expected_current_a", 2.0)))


class LedgerCorruptError(ValueError):
    """Raised when a persisted handoff_ledger.jsonl line cannot be parsed cleanly."""


class HandoffLedger:
    """Append-only fsynced JSONL audit ledger for ownership transitions and fault isolations."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def append(self, entry: dict) -> dict:
        record = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            **entry,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return record

    def read_all(self) -> list[dict]:
        if not self.path.is_file():
            return []
        entries = []
        for idx, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as err:
                raise LedgerCorruptError(f"handoff_ledger 第 {idx} 行损坏或截断: {err}") from err
            if not isinstance(item, dict):
                raise LedgerCorruptError(f"handoff_ledger 第 {idx} 行不是有效的 JSON 对象")
            entries.append(item)
        return entries
