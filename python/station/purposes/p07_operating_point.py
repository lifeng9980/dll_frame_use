"""p07 工作点测试：25 Hz、Gpol0/Gpol1、Tint0/Tint1，依次稳态采集 35/27.5/20 °C 并保存轻量缓存。"""
try:
    from purposes import artifacts, common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import artifacts, common

import json
from pathlib import Path
import uuid

import numpy as np

PURPOSE_ID = "p07"
TITLE = "工作点测试"


SINGLE_POINT_TEMPERATURES_C = (20.0,)


def _single_point_payloads(measurement_id, maps, frames_payload, meta_json):
    """Checkpoint evidence: this point's maps *and* its frames, or a refusal (never mean-only)."""
    frames = (frames_payload or {}).get("frames")
    if frames is None or getattr(frames, "size", 0) == 0:
        raise RuntimeError("单点恢复缺少帧证据，拒绝归档（不能只保存均值/噪声）")
    return {f"p07_single20_{measurement_id}.npz":
            {"v1_mean": maps["v1_mean"], "v1_noise": maps["v1_noise"],
             "frames": frames, "meta_json": meta_json}}


def _validate_single_point(value):
    """Only the explicit 20 °C checkpoint is supported (no arbitrary Goto, no silent fallback)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"p07 单点恢复温度必须为数值，实际为 {value!r}")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"p07 单点恢复温度必须为有限数值，实际为 {value!r}")
    if number not in SINGLE_POINT_TEMPERATURES_C:
        raise ValueError(
            f"p07 只支持 20.0 °C 检查点恢复，实际请求 {number!r}；不支持任意温度游标")
    return number


def validate_checkpoint(ctx, restart_point):
    """Resolve and validate the complete published evidence required for 20 °C re-capture."""
    try:
        records, _schema = artifacts.read_state_commit(ctx.state.path)
    except Exception as err:
        raise RuntimeError(f"无法读取已发布的工作点证据: {err}") from err
    record = records.get(PURPOSE_ID) or {}
    if not record.get("attempt_id"):
        raise RuntimeError("没有已发布的完整 P07 工作点证据，拒绝单点恢复（不做全扫回退）")
    attempt_dir, summary_path, record, source = artifacts.resolve_committed(
        ctx.state.path, PURPOSE_ID, purpose_dir=ctx.out_dir(PURPOSE_ID))
    if source != "state_commit":
        raise RuntimeError("已发布的工作点不是本状态域的提交证据，拒绝单点恢复")
    payload = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    if payload.get("status") not in ("ok", "skipped") or payload.get("partial"):
        raise RuntimeError("已发布的工作点不是一次成功的完整测量，拒绝单点恢复")
    prior_record = {**record, "attempt_id": record.get("attempt_id"),
                    "summary_path": str(summary_path),
                    "station_config_hash": record.get("station_config_hash")
                    or (payload.get("meta") or {}).get("station_config_hash")}
    # The measurement identity must agree across the frozen sources (record / state / summary /
    # archive) -- never be taken from the very NPZ being validated.
    summary_meta = (payload.get("meta") or {}) if isinstance(payload, dict) else {}
    candidates = {"record": record.get("measurement_id"),
                  "summary": summary_meta.get("measurement_id")
                  or payload.get("cache", {}).get("measurement_id"),
                  "state": ctx.state.get("op_measurement_id")}
    if any(not value for value in candidates.values()):
        raise RuntimeError(f"工作点测量身份不完整 {candidates}，拒绝单点恢复")
    if len({str(value) for value in candidates.values()}) != 1:
        raise RuntimeError(f"工作点测量身份不一致 {candidates}，拒绝单点恢复")
    record_measurement_id = str(candidates["record"])
    op_path = Path(str(record.get("op_npz") or ""))
    if (not str(record.get("attempt_dir") or "").strip()
            or not op_path.resolve().is_relative_to(attempt_dir.resolve())):
        raise RuntimeError("工作点 NPZ 不在所验证的 attempt 目录下，拒绝单点恢复")
    if not op_path.is_file():
        raise RuntimeError("已发布的工作点 NPZ 不存在，拒绝单点恢复")
    try:
        with np.load(op_path, allow_pickle=False) as data:
            archived_meta, meta_error = common._parse_operating_point_meta(data)
    except Exception as err:
        raise RuntimeError(f"已发布的工作点归档不可读（{err}），拒绝单点恢复") from err
    if meta_error or not isinstance(archived_meta, dict):
        raise RuntimeError(f"已发布的工作点 meta 不可读（{meta_error}），拒绝单点恢复")
    for key in ("integration_us", "frame_hz", "gpol_v"):
        if archived_meta.get(key) is None:
            raise RuntimeError(f"已发布的工作点缺少采集条件 {key}，拒绝单点恢复")
    maps, status = common.load_operating_point(
        ctx, integration_us=int(archived_meta["integration_us"]),
        frame_hz=int(archived_meta["frame_hz"]), gpol_v=float(archived_meta["gpol_v"]),
        keys=("v1_mean", "v2_mean", "vm_mean"),
        expected_temperatures=common.OPERATING_POINT_TEMPERATURES_C,
        expected_measurement_id=record_measurement_id,
        expected_geometry=ctx.expected_geometry(),
        cache_path=record.get("op_npz"))
    if maps is None or not status.get("accepted"):
        raise RuntimeError(
            f"已发布的工作点归档未通过校验（{status.get('reason')}），拒绝单点恢复")
    meta = status.get("meta") or archived_meta
    if str(meta.get("measurement_id")) != record_measurement_id:
        raise RuntimeError("工作点归档的测量身份与记录不一致，拒绝单点恢复")
    conditions = {"gpol_v": float(archived_meta["gpol_v"]),
                  "integration_us": int(archived_meta["integration_us"]),
                  "frame_hz": int(archived_meta["frame_hz"])}
    for key in ("gpol_v", "integration_us", "frame_hz"):
        declared = getattr(restart_point, key, None)
        if declared is not None and (
                float(declared) != float(conditions[key]) if key == "gpol_v"
                else int(declared) != int(conditions[key])):
            raise ValueError(
                f"RestartPoint.{key}={declared!r} 与已发布工作点 {conditions[key]!r} 不一致")
    prior_record["conditions"] = conditions
    return prior_record


def run(ctx, *, checkpoint=None, prior=None):
    """Full operating point, or the explicit 20 °C checkpoint when ``checkpoint`` is given.

    ``checkpoint``/``prior`` are per-call parameters (no shared context state): the full path is
    unchanged when they are omitted.
    """
    single_temperature = _validate_single_point(checkpoint)
    frozen = dict((prior or {}).get("conditions") or {})
    if single_temperature is not None and not frozen:
        raise RuntimeError("单点恢复缺少已校验的冻结条件，拒绝执行")
    frame_hz = int(frozen.get("frame_hz", 25))
    # Provenance: the checkpoint runs under the *archived* conditions, not the current working state.
    gpol = float(frozen["gpol_v"]) if single_temperature is not None else float(ctx.state.get("Gpol0", 1.0))
    tint = int(frozen["integration_us"]) if single_temperature is not None else int(ctx.state.get("Tint0", 1000))
    frames = 20 if ctx.fast else 100
    settle_s = 0.2 if ctx.fast else 10.0
    points = {"v2": 35.0, "vm": 27.5, "v1": 20.0}
    if single_temperature is not None:
        # Only the requested checkpoint is (re)captured; the full 35 -> 27.5 -> 20 scan is untouched.
        points = {"v1": single_temperature}
    results = {}
    maps = {}
    frames_payload = {}
    for key, temperature in points.items():
        ctx.set_blackbody(temperature)
        bb = ctx.wait_blackbody(temperature, timeout_s=600.0 if not ctx.fast else 5.0)
        dmm = ctx.wait_dmm_stable(
            timeout_s=(300.0 if ctx.options.profile == "component" else 600.0) if not ctx.fast else 5.0,
            alarm_on_timeout=ctx.fast,
        )
        if settle_s > 0:
            ctx.log(f"[p07] {temperature} °C 达稳后再等 {settle_s}s")
            # Cancellable settle: a bare time.sleep() would ignore an operator cancel for 10 s.
            ctx.wait_interval(settle_s)
        keep = key == "v1"
        result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol,
                             frames=frames, keep=keep)
        maps[f"{key}_mean"] = result.mean_map
        maps[f"{key}_noise"] = result.noise_map
        results[key] = {"temperature_c": temperature, "blackbody": bb, "dmm": dmm,
                        "capture": result.to_summary()}
        if keep and result.pixels is not None:
            frames_payload = {"frames": result.pixels}
    # The measurement id is generated *before* anything is written so both caches carry the same
    # provenance and a re-run can never overwrite this attempt's evidence.
    measurement_id = uuid.uuid4().hex
    # Measured (not nominal) readings travel with the cache: a recompute must be able to prove the
    # thermal condition actually established at capture time.
    actuals = {}
    for key, item in results.items():
        reading = item.get("blackbody") or {}
        actual = common.finite_number(reading.get("mean_c"))
        if actual is None:
            actual = common.finite_number(reading.get("actual_c"))
        if actual is None:
            raise RuntimeError(f"p07 缺少 {key} 的实测黑体读数，拒绝写入可复用缓存: {reading!r}")
        actuals[key] = actual
    shape = maps["v1_mean"].shape
    op_meta = common.build_operating_point_meta(
        ctx, integration_us=tint, frame_hz=frame_hz, gpol_v=gpol, temperatures_c=points,
        measurement_id=measurement_id, blackbody_actual_c=actuals,
        geometry=[int(shape[0]), int(shape[1])],
        # A checkpoint meta only promises the captured temperature set.
        require_all_temperatures=single_temperature is None)
    meta_json = json.dumps(op_meta, ensure_ascii=False, sort_keys=True)
    maps["meta_json"] = meta_json
    if single_temperature is not None:
        # Single-point re-capture: a *new* attempt carries only this point's evidence and frames.
        # It never publishes reusable state (see the executor's diagnostic gate) and the published
        # full operating point stays exactly as it was.
        source_record = dict(prior or {})
        return {
            "status": "ok",
            "partial": True,
            "completed_points": [float(single_temperature)],
            "source_full_attempt": source_record.get("attempt_id"),
            # Frozen provenance: never read the mutable Context while auditing the checkpoint.
            "source_measurement_id": source_record.get("measurement_id"),
            "conditions": {"integration_us": tint, "frame_hz": frame_hz, "gpol_v": gpol},
            "point": results["v1"],
            "npz_payloads": _single_point_payloads(
                measurement_id, maps, frames_payload, meta_json),
        }
    frames_payload["meta_json"] = meta_json
    # F04: the candidate payloads belong to the immutable attempt, never to a shared ``state/`` dir.
    # ``write_artifacts`` streams + verifies each NPZ (NPY header/length/CRC) inside the attempt and
    # the commit record only references files that passed that verification.
    op_name = f"{common.OPERATING_POINT_NPZ}_{measurement_id}.npz"
    npz_payloads = {op_name: maps}
    frames_name = None
    if "frames" in frames_payload:
        frames_name = f"{common.FRAMES_NPZ}_{measurement_id}.npz"
        npz_payloads[frames_name] = frames_payload
    # F04: the body only *proposes* the state; the executor commits it atomically after the
    # attempt is archived and verified (a failed/cancelled run must not publish reusable refs).
    state_patch = {
        # Filled with the archived attempt paths at commit time (see ``commit_paths`` below).
        "op_npz": None,
        "op_measurement_id": measurement_id,
        "v1_frames_npz": None,
        "Tint_op": tint,
        "Gpol_op": gpol,
        "Hz_op": frame_hz,
        "V1_mean_dn": results["v1"]["capture"]["mean_dn"],
        "V2_mean_dn": results["v2"]["capture"]["mean_dn"],
        "Vm_mean_dn": results["vm"]["capture"]["mean_dn"],
    }
    return {
        "npz_payloads": npz_payloads,
        "state_commit": {"patch": state_patch,
                         "refs": {"op_npz": op_name, "v1_frames_npz": frames_name},
                         "summary_keys": {"op_npz": "operating_point_npz"},
                         "record": {"measurement_id": measurement_id,
                                    "purpose": "p07"}},
        "status": "ok",
        "frame_hz": frame_hz,
        "gpol_v": gpol,
        "integration_us": tint,
        "frames_per_point": frames,
        "settle_s": settle_s,
        "dmm_alarm": any(bool(item["dmm"].get("alarm")) for item in results.values()),
        "points": results,
        "cache": {"operating_point_npz": op_name,
                  "v1_frames_npz": frames_name,
                  "measurement_id": measurement_id,
                  "meta": op_meta},
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
