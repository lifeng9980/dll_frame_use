"""Immutable attempt archive, atomic ``latest`` pointer and manual-review sidecar.

Owned responsibilities (extracted verbatim from ``purposes.common`` -- behaviour and schema are
unchanged):

* atomic attempt write + substantive verification (NPZ zip/CRC/NPY header, CSV/report readability);
* ``latest.json`` (schema 2) relative pointer, containment/identity validation and legacy readers;
* manual-review sidecar (``attempts/<id>/manual_review.json``) writer/reader.

This module deliberately imports nothing from ``purposes.common``: the dependency direction is
``common -> artifacts`` only, so the purpose engine keeps a single archive owner without a cycle.
"""
from __future__ import annotations

import ast
import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import zipfile

import numpy as np

REVIEW_DECISIONS = ("pass", "fail", "inconclusive")
MANUAL_REVIEW_HISTORY_LIMIT = 50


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
    for key in ("purpose_id", "target", "measurement_class", "counts_as_live_measurement",
                "blackbody_source", "blackbody_dependency", "profile", "fast_mode",
                "started_utc", "finished_utc", "sdk_dir"):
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


def write_artifacts(out_dir, stem, summary, *, curves=None, notes=None, npz_payload=None,
                    publish=True):
    """Write one immutable ``attempts/attempt_NNN`` dir and publish it as ``latest``.

    ``attempts/<id>/`` is the **only** measurement evidence.  The latest view is a single atomic
    ``latest.json`` manifest holding **relative** pointers; it is advanced only after every attempt
    file was written and re-read successfully.  A failed/partial attempt (or a failed pointer
    write) leaves the previous manifest untouched -- no root mirror copies are produced.
    """
    out_dir = Path(out_dir)
    attempt_dir = _next_attempt_dir(out_dir)
    attempt_id = attempt_dir.name
    summary["attempt_id"] = attempt_id
    summary["attempt_dir"] = str(attempt_dir)
    if notes:
        # Persisted so a later report re-render stays identical.
        summary["notes"] = list(notes)

    npz_name = (stem + ".npz") if stem else "cache.npz"
    payloads = []
    if curves is not None:
        payloads.append(("curves_csv", "curves.csv"))
    if npz_payload is not None:
        payloads.append(("npz", npz_name))

    written = {
        "attempt_id": attempt_id,
        "attempt_dir": str(attempt_dir),
        "summary_json": str(attempt_dir / "summary.json"),
        "report_md": str(attempt_dir / "report.md"),
    }
    for key, name in payloads:
        written[key] = str(attempt_dir / name)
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

    # Substantive verification before any pointer change: a written-but-broken attempt must never
    # become ``latest`` (npz = zip CRC/member check by streaming, csv/md readable).
    npz_keys = sorted((npz_payload or {}).keys()) if npz_payload is not None else []
    _verify_attempt_readable(attempt_dir, attempt_id, payloads, npz_expected_keys=npz_keys)
    written["latest_json"] = str(out_dir / "latest.json")
    written["published"] = bool(publish)
    if publish:
        _write_latest_manifest(out_dir, attempt_dir, attempt_id, summary, payloads)
    return written


def _verify_readable_text(path, *, limit=65536):
    """The file opens and decodes as UTF-8 for a bounded prefix (no full read)."""
    try:
        with Path(path).open("r", encoding="utf-8", errors="strict") as handle:
            handle.read(limit)
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"attempt 归档不可读（{Path(path).name}）: {exc}") from exc


def _npy_header_size(stream, member_size):
    """Parse one ``.npy`` header from a bounded prefix and return the expected payload length.

    Only the header is materialised; the declared shape/dtype must match the member's uncompressed
    size exactly and object/pickle payloads are rejected (the archive is numeric/text only).
    """
    import ast
    magic = stream.read(6)
    if magic != bytes([0x93]) + b"NUMPY":
        raise RuntimeError("成员不是有效的 .npy（magic 不符）")
    major = stream.read(1)[0]
    stream.read(1)  # minor
    if major == 1:
        header_len = int.from_bytes(stream.read(2), "little")
        header_offset = 10
    elif major in (2, 3):
        header_len = int.from_bytes(stream.read(4), "little")
        header_offset = 12
    else:
        raise RuntimeError(f"不支持 .npy 版本 {major}")
    raw = stream.read(header_len)
    if len(raw) != header_len:
        raise RuntimeError("成员 .npy 头被截断")
    header = ast.literal_eval(raw.decode("latin1"))
    if not isinstance(header, dict) or "descr" not in header or "shape" not in header:
        raise RuntimeError("成员 .npy 头无效")
    descr = header["descr"]
    if isinstance(descr, list) or (isinstance(descr, str) and descr.startswith("|O")):
        raise RuntimeError("不支持 object/pickle 成员")
    try:
        dtype = np.dtype(descr)
        shape = tuple(int(value) for value in header["shape"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"成员 .npy 头无效: {exc}") from exc
    if dtype.hasobject:
        raise RuntimeError("不支持 object/pickle 成员")
    expected_bytes = int(np.prod(shape, dtype=np.int64)) * dtype.itemsize
    if header_offset + header_len + expected_bytes != int(member_size):
        raise RuntimeError("成员 .npy 数据长度与声明不一致")
    return expected_bytes


def _verify_npz_streaming(path, expected_keys):
    """Validate a ``.npz`` by streaming: zip structure, CRCs, member names and NPY headers.

    ``zipfile`` checks every member's CRC while streaming (bounded memory); each ``.npy`` header is
    parsed from a small prefix and its declared shape/dtype must match the stored data length, so a
    CRC-valid archive with the wrong member or a fake NPY body is rejected without loading arrays.
    """
    import zipfile
    path = Path(path)
    wanted = {f"{key}.npy" for key in (expected_keys or ())}
    try:
        with zipfile.ZipFile(path) as archive:
            infos = {info.filename: info for info in archive.infolist()}
            if not infos:
                raise RuntimeError(f"attempt 归档不可读（{path.name} 无成员）")
            missing = sorted(wanted - set(infos))
            if missing:
                raise RuntimeError(f"attempt 归档不可读（{path.name} 缺少 {missing}）")
            if not any(name.endswith(".npy") for name in infos):
                raise RuntimeError(f"attempt 归档不可读（{path.name} 无 .npy 成员）")
            bad = archive.testzip()  # streaming CRC verification, bounded memory
            if bad is not None:
                raise RuntimeError(f"attempt 归档损坏（{path.name} 成员 {bad} CRC 失败）")
            for name, info in infos.items():
                if not name.endswith(".npy"):
                    continue
                with archive.open(info) as member:
                    try:
                        _npy_header_size(member, info.file_size)
                    except RuntimeError as exc:
                        raise RuntimeError(f"attempt 归档不可读（{path.name}/{name}）: {exc}") from exc
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        raise RuntimeError(f"attempt 归档不可读（{path.name}）: {exc}") from exc


def _verify_attempt_readable(attempt_dir, attempt_id, payloads, *, npz_expected_keys=()):
    """Re-read the attempt before it may become ``latest`` (complete + substantively readable)."""
    attempt_dir = Path(attempt_dir)
    summary_path = attempt_dir / "summary.json"
    report_path = attempt_dir / "report.md"
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"attempt 归档不完整（summary.json 不可读）: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("attempt_id") != attempt_id:
        raise RuntimeError(f"attempt 归档不完整（attempt_id 不一致）: {summary_path}")
    if not report_path.is_file() or report_path.stat().st_size <= 0:
        raise RuntimeError(f"attempt 归档不完整（report.md 缺失）: {report_path}")
    _verify_readable_text(report_path)
    for key, name in payloads:
        path = attempt_dir / name
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError(f"attempt 归档不完整（{name} 缺失）: {path}")
        if key == "npz":
            _verify_npz_streaming(path, npz_expected_keys)
        elif key == "curves_csv":
            _verify_readable_text(path)


def _relative_pointer(out_dir, path):
    """POSIX relative pointer (the manifest must not embed machine paths)."""
    try:
        return Path(path).resolve().relative_to(Path(out_dir).resolve()).as_posix()
    except ValueError:
        return str(path)


def _write_latest_manifest(out_dir, attempt_dir, attempt_id, summary, payloads):
    out_dir = Path(out_dir)
    manifest = {
        "schema_version": 2,
        "purpose_id": (summary.get("meta") or {}).get("purpose_id"),
        "attempt_id": attempt_id,
        "attempt_dir": _relative_pointer(out_dir, attempt_dir),
        "summary_json": _relative_pointer(out_dir, Path(attempt_dir) / "summary.json"),
        "report_md": _relative_pointer(out_dir, Path(attempt_dir) / "report.md"),
        "updated_utc": utc_now(),
    }
    for key, name in payloads:
        manifest[key] = _relative_pointer(out_dir, Path(attempt_dir) / name)
    manifest["latest_json"] = "latest.json"
    _write_json_atomic(out_dir / "latest.json", manifest)
    return manifest


def render_summary_report(summary, *, stem=None, curves=None, notes=None):
    """Render ``report.md`` from a summary (the single source for both write paths)."""
    meta = summary.get("meta") or {}
    title = meta.get("title") or stem or meta.get("purpose_id") or "purpose"
    if curves is None:
        curves = summary.get("curves")
    if notes is None and isinstance(summary.get("notes"), list):
        notes = summary["notes"]
    return render_report(title, summary, curves=curves, notes=notes)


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


def _manifest_path(purpose_dir, value):
    """Resolve a manifest pointer: relative (schema 2) or absolute (legacy schema 1)."""
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value)
    return path if path.is_absolute() else (Path(purpose_dir) / path)


def _contained_relative(purpose_dir, value, *, allow_absolute):
    """Resolve a manifest pointer, enforcing containment for the schema-2 format."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = Path(value)
    if raw.is_absolute():
        return raw if allow_absolute else None
    if not allow_absolute and ".." in raw.parts:
        return None
    resolved = (Path(purpose_dir) / raw)
    if not allow_absolute:
        try:
            resolved.resolve().relative_to(Path(purpose_dir).resolve())
        except (ValueError, OSError):
            return None
    return resolved


def _validated_attempt_dir(purpose_dir, manifest, attempt_id):
    """Schema-2 identity check: ``attempts/<attempt_id>`` under this purpose dir, summary inside."""
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        return None
    purpose_dir = Path(purpose_dir)
    attempt_dir = purpose_dir / "attempts" / attempt_id
    raw = manifest.get("attempt_dir")
    if not isinstance(raw, str) or raw.strip() in ("", "."):
        return None
    if Path(raw).is_absolute() or ".." in Path(raw).parts:
        return None
    if Path(raw).as_posix().rstrip("/") != f"attempts/{attempt_id}":
        return None
    try:
        attempt_dir.resolve().relative_to((purpose_dir / "attempts").resolve())
    except (ValueError, OSError):
        return None
    return attempt_dir


def resolve_latest(purpose_dir):
    """Unified reader: ``(attempt_dir | None, summary_path, manifest, source)``.

    Schema 2 is authoritative and must be self-consistent (relative ``attempts/<attempt_id>``,
    summary inside that attempt, matching ``attempt_id``/``purpose_id``); an inconsistent pointer is
    never followed so a bad manifest cannot read another sample's evidence.  The legacy format
    (absolute pointers, root ``summary.json`` mirror) stays readable for compatibility.
    """
    purpose_dir = Path(purpose_dir)
    manifest = latest_manifest(purpose_dir)
    schema = manifest.get("schema_version")
    attempt_id = manifest.get("attempt_id")
    if schema == 2:
        attempt_dir = _validated_attempt_dir(purpose_dir, manifest, attempt_id)
        summary_path = _contained_relative(purpose_dir, manifest.get("summary_json"),
                                          allow_absolute=False)
        if attempt_dir is not None and summary_path is not None and summary_path.is_file():
            try:
                summary_path.resolve().relative_to(attempt_dir.resolve())
            except (ValueError, OSError):
                summary_path = None
            if summary_path is not None:
                payload = _read_summary_dict(summary_path)
                expected_purpose = manifest.get("purpose_id")
                actual_purpose = (payload.get("purpose_id")
                                  or (payload.get("meta") or {}).get("purpose_id"))
                consistent = (
                    payload.get("attempt_id") == attempt_id
                    and (expected_purpose is None or str(actual_purpose or "") == str(expected_purpose))
                )
                if consistent:
                    return attempt_dir, summary_path, manifest, "manifest"
        # A malformed/mismatched schema-2 pointer must not fall back to arbitrary files.
        return attempt_dir, None, manifest, "invalid_manifest"
    attempt_dir = _manifest_path(purpose_dir, manifest.get("attempt_dir"))
    summary_path = _manifest_path(purpose_dir, manifest.get("summary_json"))
    if summary_path is not None and summary_path.is_file():
        return attempt_dir, summary_path, manifest, "manifest_legacy"
    if attempt_dir is not None:
        candidate = attempt_dir / "summary.json"
        if candidate.is_file():
            return attempt_dir, candidate, manifest, "manifest_legacy"
    legacy = purpose_dir / "summary.json"
    if legacy.is_file():
        return attempt_dir, legacy, manifest, "legacy_root_summary"
    return attempt_dir, (summary_path or legacy), manifest, "missing"


def _read_summary_dict(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def latest_summary_path(purpose_dir):
    """``summary.json`` the latest manifest points at (legacy root mirror fallback)."""
    _attempt_dir, summary_path, _manifest, _source = resolve_latest(purpose_dir)
    return summary_path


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


def _attempt_review_path(attempt_dir):
    return Path(attempt_dir) / "manual_review.json"


def _review_sidecar_path(purpose_dir, attempt_dir):
    """Attempt-scoped review sidecar (a purpose-level summary without an attempt dir falls back)."""
    return _attempt_review_path(attempt_dir if attempt_dir is not None else purpose_dir)


def _read_review_history(purpose_dir, attempt_id, attempt_dir, summary):
    """Seed an attempt's review history: attempt sidecar -> legacy aggregate -> summary fields."""
    candidates = [("sidecar", _review_sidecar_path(purpose_dir, attempt_dir)),
                  ("legacy", Path(purpose_dir) / "manual_reviews.json")]
    for source, path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if source == "sidecar":
            # A sidecar belongs to exactly one attempt: a foreign/mismatched attempt_id is ignored
            # (a bad or copied file must never donate another sample's verdicts).
            if (isinstance(payload, dict)
                    and str(payload.get("attempt_id") or "") == str(attempt_id)
                    and isinstance(payload.get("manual_review_history"), list)):
                return [dict(item) for item in payload["manual_review_history"] if isinstance(item, dict)]
            continue
        attempts = payload.get("attempts") if isinstance(payload, dict) else None
        entry = attempts.get(attempt_id) if isinstance(attempts, dict) else None
        if isinstance(entry, dict) and isinstance(entry.get("manual_review_history"), list):
            return [dict(item) for item in entry["manual_review_history"] if isinstance(item, dict)]
    history = summary.get("manual_review_history")
    if isinstance(history, list):
        return [dict(item) for item in history if isinstance(item, dict)]
    current = summary.get("manual_review")
    return [dict(current)] if isinstance(current, dict) else []


def record_manual_review(summary_path, *, decision, operator, note=None):
    """Append an operator verdict to the attempt's **independent** review sidecar.

    The measurement evidence (``summary.json`` / ``report.md`` / payload files) is never rewritten
    and ``latest.json`` is never moved: a review is an additive annotation of one immutable
    attempt.  Legacy layouts (root mirror + ``manual_reviews.json``) are read for history seeding
    only; they are not written any more.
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
    layout = _manual_review_layout(path, summary)
    purpose_dir = layout["purpose_dir"]
    attempt_dir = layout["attempt_dir"]
    attempt_id = layout["attempt_id"]
    record = {
        "purpose_id": (summary.get("meta") or {}).get("purpose_id"),
        "attempt_id": attempt_id,
        "decision": decision,
        "operator": operator,
        "note": note.strip() if isinstance(note, str) and note.strip() else None,
        "reviewed_utc": utc_now(),
    }
    history = _read_review_history(purpose_dir, attempt_id, attempt_dir, summary)
    history.append(dict(record))
    history = history[-MANUAL_REVIEW_HISTORY_LIMIT:]
    sidecar_path = _review_sidecar_path(purpose_dir, attempt_dir)
    _write_json_atomic(sidecar_path, {
        "schema_version": 2,
        "purpose_id": record["purpose_id"],
        "attempt_id": attempt_id,
        "attempt_dir": _relative_pointer(purpose_dir, attempt_dir) if attempt_dir is not None else None,
        "manual_review": dict(record),
        "manual_review_history": [dict(item) for item in history],
        "updated_utc": utc_now(),
    })
    return {
        "summary_json": str(path),
        "attempt_id": attempt_id,
        "attempt_dir": str(attempt_dir) if attempt_dir is not None else summary.get("attempt_dir"),
        "purpose_dir": str(purpose_dir),
        "attempt_summary_json": str(layout["attempt_summary"]) if layout["attempt_summary"] else None,
        "latest_summary_json": None,
        "manual_review": dict(record),
        "manual_review_history": [dict(item) for item in history],
        "manual_review_json": str(sidecar_path),
        "manual_reviews_json": str(sidecar_path),
        "report_md": str(Path(attempt_dir) / "report.md") if attempt_dir is not None else None,
        "latest_synced": False,
    }


def load_manual_review(summary_path):
    """Reader-side composition: measurement summary + the attempt's independent review sidecar."""
    path = Path(summary_path)
    summary = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            summary = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            summary = {}
    layout = _manual_review_layout(path, summary)
    purpose_dir = layout["purpose_dir"]
    attempt_dir = layout["attempt_dir"]
    history = _read_review_history(purpose_dir, layout["attempt_id"], attempt_dir, summary)
    source = "summary"
    sidecar_path = _review_sidecar_path(purpose_dir, attempt_dir)
    if sidecar_path.is_file():
        try:
            raw_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_sidecar = None
        if (isinstance(raw_sidecar, dict)
                and str(raw_sidecar.get("attempt_id") or "") == str(layout["attempt_id"])):
            source = "sidecar"
    elif (Path(purpose_dir) / "manual_reviews.json").is_file():
        source = "legacy"
    return {
        "manual_review": history[-1] if history else None,
        "manual_review_history": history,
        "source": source,
        "attempt_id": layout["attempt_id"],
        "attempt_dir": str(attempt_dir) if attempt_dir is not None else None,
        "manual_review_json": str(sidecar_path) if sidecar_path.is_file() else None,
    }

# --------------------------------------------------------------------------- legacy review helpers
# Kept with the archive owner for compatibility (root-mirror/report-sync layouts are read-only
# legacy paths now; the sidecar writer above never rewrites measurement evidence).
def _summary_attempt_id(payload):
    return payload.get("attempt_id") if isinstance(payload, dict) else None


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
