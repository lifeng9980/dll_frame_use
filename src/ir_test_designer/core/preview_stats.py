"""Shared DN sampling contract for a displayed image and the Runner KPIs."""
import math
from typing import Any


def preview_stats(frame: Any, *, invert: bool = False, full: bool = False) -> dict[str, Any]:
    import numpy as np

    array = np.asarray(frame)
    if array.ndim != 2 or not array.size:
        return {}
    stride = 1 if full or array.size <= 4096 else max(2, math.ceil(max(array.shape) / 128))
    sample = np.asarray(array[::stride, ::stride], dtype=np.float64)
    sample = sample[np.isfinite(sample)]
    if not sample.size:
        return {}
    if invert:
        sample = np.clip(65535.0 - sample, 0, 65535)
    p05, p95 = np.percentile(sample, (5, 95))
    scope = "抽样" if stride > 1 else "全阵列"
    return {
        "mean_dn": float(sample.mean()), "p05_dn": float(p05), "p95_dn": float(p95),
        "saturation_ratio": float(np.mean(sample >= 65535)),
        "sample_scope": f"{scope} {sample.size}/{array.size}", "sampled": stride > 1,
        "sample_pixels": int(sample.size), "total_pixels": int(array.size),
    }
