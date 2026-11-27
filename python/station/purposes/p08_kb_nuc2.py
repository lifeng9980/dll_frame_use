"""p08 KB 校正 2：由 V1/V2 计算两点 NUC 增益 K 与偏置 B，并对比 ORG/NUC 残余非均匀性。"""
try:
    from purposes import common
except ImportError:  # direct script execution
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from purposes import common

import numpy as np
from pathlib import Path

PURPOSE_ID = "p08"
TITLE = "KB 校正 2"


def _rfpn_pct(image):
    image = np.asarray(image, dtype=np.float64)
    mean = float(np.mean(image))
    if not np.isfinite(mean) or mean == 0.0:
        return None
    return float(np.std(image) / abs(mean) * 100.0)


def _load_or_capture(ctx):
    op_npz = ctx.state.get("op_npz")
    if op_npz and Path(op_npz).is_file():
        with np.load(op_npz) as data:
            return data["v1_mean"].copy(), data["v2_mean"].copy(), "state_npz"
    frame_hz = 25
    gpol = float(ctx.state.get("Gpol0", 1.0))
    tint = int(ctx.state.get("Tint0", 1000))
    captured = {}
    for key, temperature in (("v1", 20.0), ("v2", 35.0)):
        ctx.set_blackbody(temperature)
        ctx.wait_blackbody(temperature, timeout_s=600.0 if not ctx.fast else 5.0)
        result = ctx.capture(integration_us=tint, frame_hz=frame_hz, gpol_v=gpol)
        captured[key] = result.mean_map
    return captured["v1"], captured["v2"], "live_capture"


def run(ctx):
    v1, v2, source = _load_or_capture(ctx)
    if v1.shape != v2.shape:
        raise ValueError(f"V1/V2 尺寸不一致: {v1.shape} vs {v2.shape}")
    diff = v2.astype(np.float64) - v1.astype(np.float64)
    safe = np.where(np.abs(diff) < 1e-9, np.nan, diff)
    mean_v1, mean_v2 = float(np.mean(v1)), float(np.mean(v2))
    k_map = (mean_v2 - mean_v1) / safe
    k_map = np.nan_to_num(k_map, nan=1.0, posinf=1.0, neginf=1.0)
    b_map = mean_v1 - k_map * v1.astype(np.float64)
    nuc_v1 = k_map * v1.astype(np.float64) + b_map
    nuc_v2 = k_map * v2.astype(np.float64) + b_map
    summary = {
        "status": "ok",
        "source": source,
        "formula": "K=(MeanV2-MeanV1)/(V2-V1); B=MeanV1-K*V1; NUC=K*V+B",
        "mean_v1_dn": round(mean_v1, 4),
        "mean_v2_dn": round(mean_v2, 4),
        "k_mean": round(float(np.mean(k_map)), 6),
        "b_mean_dn": round(float(np.mean(b_map)), 4),
        "rfpn_pct": {
            "org_v1": _rfpn_pct(v1),
            "nuc_v1": _rfpn_pct(nuc_v1),
            "org_v2": _rfpn_pct(v2),
            "nuc_v2": _rfpn_pct(nuc_v2),
        },
        "spatial_rms_dn": {
            "org_v1": round(float(np.std(v1)), 4),
            "nuc_v1": round(float(np.std(nuc_v1)), 4),
        },
        "residual_mean_shift_dn": {
            "nuc_v1": round(float(np.mean(nuc_v1) - mean_v1), 6),
            "nuc_v2": round(float(np.mean(nuc_v2) - mean_v2), 6),
        },
    }
    nuc_path = common.write_state_npz(ctx, "kb_nuc2", {"k_map": k_map, "b_map": b_map, "nuc_v1": nuc_v1})
    summary["cache"] = {"kb_npz": str(nuc_path)}
    ctx.state.update({"kb_npz": str(nuc_path), "kb_k_mean": summary["k_mean"]})
    ctx.state.save()
    return summary


def main(argv=None):
    return common.run_purpose(PURPOSE_ID, TITLE, run, argv)


if __name__ == "__main__":
    raise SystemExit(common.cli_exit_code(main()))
