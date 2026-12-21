"""Offline DN diagnostics on frame-major .npy files. No device session or release verdict."""
import argparse
import json
from pathlib import Path

import numpy as np


def replay(frames, reference, blind_mask=None, *, threshold_dn, min_hits, chunk_size=32):
    """Compare a fixed reference and each pixel's temporal mean on identical frames."""
    if frames.ndim != 3 or frames.dtype.kind not in "uif" or len(frames) < 2:
        raise ValueError("需要至少两帧数值型 T×H×W 数据")
    if not np.isfinite(threshold_dn) or threshold_dn <= 0 or not 1 <= min_hits <= len(frames):
        raise ValueError("阈值须为有限正数，超限帧数须在评价帧数范围内")
    if chunk_size < 1:
        raise ValueError("分块长度必须为正")
    shape = frames.shape[1:]
    if reference.shape != shape or reference.dtype.kind not in "uif":
        raise ValueError("B 必须是同尺寸、同 DN 域的二维参考均值图")
    valid = np.ones(shape, dtype=bool)
    if blind_mask is not None:
        if blind_mask.shape != shape or not np.isfinite(blind_mask).all():
            raise ValueError("盲元掩膜与帧尺寸不符或含非有限值")
        valid = blind_mask == 0
    if not valid.any() or not np.isfinite(reference[valid]).all():
        raise ValueError("有效参考像元为空或含非有限值")

    def chunks():
        for start in range(0, len(frames), chunk_size):
            yield np.asarray(frames[start:start + chunk_size], dtype=np.float64)

    mean = np.zeros(shape)
    for block in chunks():
        mean += block.sum(axis=0)
    mean /= len(frames)
    if not np.isfinite(mean[valid]).all():
        raise ValueError("有效像元含非有限值")
    fixed = (np.abs(mean - reference) > threshold_dn) & valid
    temporal_hits = np.zeros(shape, dtype=np.int64)
    reference_hits = np.zeros_like(temporal_hits)
    transitions = 0
    last = None
    for block in chunks():
        reference_hits += (np.abs(block - reference) > threshold_dn).sum(axis=0)
        active = (np.abs(block - mean) > threshold_dn) & valid
        temporal_hits += active.sum(axis=0)
        if last is not None:
            transitions += np.count_nonzero(last != active[0])
        transitions += np.count_nonzero(active[1:] != active[:-1])
        last = active[-1].copy()
    temporal = temporal_hits >= min_hits
    return {
        "source": "replay", "eval_frames": len(frames), "valid_pixels": int(valid.sum()),
        "mask_supplied": blind_mask is not None, "threshold_dn": threshold_dn, "min_hits": min_hits,
        "fixed_pixels": int(fixed.sum()), "temporal_pixels": int(temporal.sum()),
        "intersection_pixels": int((fixed & temporal).sum()),
        "reference_exceed_pixels": int(((reference_hits >= min_hits) & valid).sum()),
        "transition_count": int(transitions),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("frames", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--reference", type=Path, help="外部独立 B 均值图 .npy")
    parser.add_argument("--blind-mask", type=Path, help="非零表示盲元 .npy")
    parser.add_argument("--threshold-dn", type=float, required=True)
    parser.add_argument("--min-hits", type=int, required=True)
    args = parser.parse_args(argv)
    frames = np.load(args.frames, mmap_mode="r", allow_pickle=False)
    if args.reference:
        reference = np.load(args.reference, allow_pickle=False)
    else:
        if frames.ndim != 3 or frames.dtype.kind not in "uif" or len(frames) != 200:
            raise ValueError("无外部 B 时必须提供连续 200 帧，前 100 求 B，后 100 评价")
        reference = frames[:100].mean(axis=0, dtype=np.float64)
        frames = frames[100:]
    mask = np.load(args.blind_mask, allow_pickle=False) if args.blind_mask else None
    report = replay(frames, reference, mask, threshold_dn=args.threshold_dn, min_hits=args.min_hits)
    report.update(reference="external" if args.reference else "first_100",
                  input_file=args.frames.name,
                  reference_file=args.reference.name if args.reference else None,
                  mask_file=args.blind_mask.name if args.blind_mask else None)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
