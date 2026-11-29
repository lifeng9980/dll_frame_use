"""p07 工作点测试：25 Hz、Gpol0/Gpol1、Tint0/Tint1，依次稳态采集 35/27.5/20 °C 并保存轻量缓存。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

import json
import uuid

PURPOSE_ID = "p07"
TITLE = "工作点测试"


def run(ctx):
    frame_hz = 25
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    frames = 20 if ctx.fast else 100
    settle_s = 0.2 if ctx.fast else 10.0
    points = {"v2": 35.0, "vm": 27.5, "v1": 20.0}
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
        geometry=[int(shape[0]), int(shape[1])])
    meta_json = json.dumps(op_meta, ensure_ascii=False, sort_keys=True)
    maps["meta_json"] = meta_json
    frames_payload["meta_json"] = meta_json
    # Immutable, measurement-scoped paths: a second p07 run writes new files instead of
    # destroying attempt 1's operating point / 100-frame evidence.
    op_path = common.write_state_npz(ctx, common.OPERATING_POINT_NPZ, maps, suffix=measurement_id)
    frames_path = None
    if "frames" in frames_payload:
        frames_path = common.write_state_npz(ctx, common.FRAMES_NPZ, frames_payload,
                                             suffix=measurement_id)
    # Single atomic publish: no consumer can ever observe a half-updated state file.
    ctx.state.update({
        "op_npz": str(op_path),
        "op_measurement_id": measurement_id,
        "v1_frames_npz": str(frames_path) if frames_path else None,
        "Tint_op": tint,
        "Gpol_op": gpol,
        "Hz_op": frame_hz,
        "V1_mean_dn": results["v1"]["capture"]["mean_dn"],
        "V2_mean_dn": results["v2"]["capture"]["mean_dn"],
        "Vm_mean_dn": results["vm"]["capture"]["mean_dn"],
    })
    ctx.state.save()
    return {
        "status": "ok",
        "frame_hz": frame_hz,
        "gpol_v": gpol,
        "integration_us": tint,
        "frames_per_point": frames,
        "settle_s": settle_s,
        "dmm_alarm": any(bool(item["dmm"].get("alarm")) for item in results.values()),
        "points": results,
        "cache": {"operating_point_npz": str(op_path),
                  "v1_frames_npz": str(frames_path) if frames_path else None,
                  "measurement_id": measurement_id,
                  "meta": op_meta},
    }


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
