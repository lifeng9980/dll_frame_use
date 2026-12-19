"""扫描点累加脚本（自包含 · 零 Qt · 零第三方依赖）。

``flow.loop`` 每次迭代都会用本轮输出覆盖同名会话变量，扫描曲线因此只剩最后一个点。
本脚本把每个点的实测指标追加进会话变量中的列表，供 ``cmax_knee.py`` /
``gpol3_select.py`` 以及 TIFF / HTML 导出脚本消费（跨按钮交接的载体就是这些列表）。

契约::

    def run(ctx, inputs, params) -> dict

参数（``params``）：
    list_var        目标列表变量名，默认 ``scan_points``
    reset           ``True`` 时先清空目标列表并直接返回（不追加本点）
    integration_us  本点积分时间（μs）
    gpol_v          本点 GPOL 偏压（V）
    frame_rate_hz   本点帧频（Hz）
    mean_dn         本点图像均值（DN）
    rms_mean_dn     本点 RMS 均值（DN）
    pixel_inverted  像素口径标记（从 ``inputs`` 透传，默认 ``None`` = 未声明）
    p05_dn / median_dn / p95_dn
                    可选的单点分位统计（均值图的 5 % / 50 % / 95 %）。
                    **只要 params 里出现这三个键之一就启用"分位带"记录**：
                    先取参数里的有限数值（例如 ``${gpol_p05_dn}`` 已在会话里存在时），
                    否则用本点的 ``mean_image`` 现算；两者都拿不到就写 ``None``。

上述实测值缺省时回落到 ``inputs`` 中的同名变量；非有限值按 0 处理，绝不写入
``NaN`` / ``Inf``（否则选点脚本与报告都会被污染）。

每个扫描点额外派生以下字段：

* ``rms2_dn2`` —— ``round(rms_mean_dn ** 2, 6)``（RMS 缺失时为 ``None``，不伪造 0）；
* ``pixel_inverted`` —— 与采集口径一致的像素反相标记（缺失时为 ``None``）；
* ``p05_dn`` / ``median_dn`` / ``p95_dn`` —— 仅当本次 append 启用了分位带（见上）。

分位带的意义：GPOL 大范围扫描时常出现"选点失败但曲线本身有信息"的情况，
把 5 %–95 % 分位与中位数随点落盘，报告就能画出**不依赖选点结果**的完整带，
避免因为一次拒判把整条曲线丢掉。

返回：
    目标列表变量名 -> 追加后的列表；另附 ``scan_count``（列表长度）与
    ``last_scan_mean_dn``（本点均值，供日志 / KPI 显示）。
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import struct
import tempfile
from typing import Any, Mapping


def _finite(value: Any) -> float | None:
    """Best-effort finite float; ``None`` for blanks / bools / non-finite text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _number(value: Any, default: float = 0.0) -> float | int:
    """Finite number, keeping integral values as ``int`` so the JSON report stays readable."""
    number = _finite(value)
    if number is None:
        return default
    return int(number) if float(number).is_integer() else number


def _pick(params: Mapping[str, Any], inputs: Mapping[str, Any], key: str) -> Any:
    """``params`` wins over ``inputs``; an explicit ``None`` falls through to ``inputs``."""
    value = params.get(key)
    if value is None:
        value = inputs.get(key)
    return value


BAND_KEYS = ("p05_dn", "median_dn", "p95_dn")


def _percentile(sorted_values: list[float], fraction: float) -> float | None:
    """Linear-interpolation percentile (numpy's default rule) without requiring numpy."""
    count = len(sorted_values)
    if count == 0:
        return None
    if count == 1:
        return float(sorted_values[0])
    position = fraction * (count - 1)
    lower = int(math.floor(position))
    upper = min(lower + 1, count - 1)
    weight = position - lower
    return float(sorted_values[lower] * (1.0 - weight) + sorted_values[upper] * weight)


def _image_band(value: Any) -> dict[str, float | None]:
    """5 % / 50 % / 95 % of one frame (NumPy fast path, pure-stdlib fallback)."""
    if value is None:
        return {}
    flat: list[float] | None = None
    try:  # NumPy is a declared platform dependency: use it when available
        import numpy as np

        array = np.asarray(value, dtype="float64").ravel()
        array = array[np.isfinite(array)]
        if array.size == 0:
            return {}
        p05, median, p95 = (float(np.percentile(array, q)) for q in (5.0, 50.0, 95.0))
        return {"p05_dn": round(p05, 6), "median_dn": round(median, 6), "p95_dn": round(p95, 6)}
    except Exception:  # pragma: no cover - pure stdlib fallback
        flat = []
        try:
            for item in value if not hasattr(value, "tolist") else value.tolist():
                number = _finite(item)
                if number is None:
                    continue
                if isinstance(item, (list, tuple)):  # nested list row
                    flat.extend(v for v in (_finite(x) for x in item) if v is not None)
                else:
                    flat.append(number)
        except Exception:
            return {}
    if not flat:
        return {}
    flat.sort()
    return {
        "p05_dn": round(_percentile(flat, 0.05) or 0.0, 6),
        "median_dn": round(_percentile(flat, 0.50) or 0.0, 6),
        "p95_dn": round(_percentile(flat, 0.95) or 0.0, 6),
    }


def _band_values(
    params: Mapping[str, Any], inputs: Mapping[str, Any]
) -> dict[str, float | None]:
    """Resolve the per-point band: explicit finite params win, else derive from the image."""
    explicit: dict[str, float | None] = {}
    for key in BAND_KEYS:
        explicit[key] = _finite(_pick(params, inputs, key))
    if all(explicit[key] is not None for key in BAND_KEYS):
        return {key: round(float(explicit[key]), 6) for key in BAND_KEYS}
    derived = _image_band(_pick(params, inputs, "mean_image"))
    if not derived:
        return {key: explicit[key] for key in BAND_KEYS}
    # 参数里已给出某一路就尊重它，其余用图像现算补齐
    return {
        key: round(float(explicit[key]), 6) if explicit[key] is not None else derived.get(key)
        for key in BAND_KEYS
    }


def _write_tiff_f32(path: Path, image: Any) -> str:
    """Write a minimal uncompressed single-page little-endian float32 TIFF (zero Qt)."""
    try:
        import numpy as np

        arr = np.ascontiguousarray(image, dtype="<f4")
        if arr.ndim != 2 or arr.size == 0 or not np.all(np.isfinite(arr)):
            return ""
        height, width = int(arr.shape[0]), int(arr.shape[1])
        pixels = arr.tobytes()
    except Exception:  # pragma: no cover - pure stdlib fallback not needed with numpy
        return ""

    entries = [
        (256, 4, 1, struct.pack("<I", width)),
        (257, 4, 1, struct.pack("<I", height)),
        (258, 3, 1, struct.pack("<HH", 32, 0)),
        (259, 3, 1, struct.pack("<HH", 1, 0)),
        (262, 3, 1, struct.pack("<HH", 1, 0)),
        (273, 4, 1, struct.pack("<I", 8 + 2 + 12 * 10 + 4)),
        (277, 3, 1, struct.pack("<HH", 1, 0)),
        (278, 4, 1, struct.pack("<I", height)),
        (279, 4, 1, struct.pack("<I", len(pixels))),
        (339, 3, 1, struct.pack("<HH", 3, 0)),
    ]
    header = struct.pack("<2sHI", b"II", 42, 8)
    ifd = struct.pack("<H", len(entries))
    for tag, typ, cnt, val in entries:
        ifd += struct.pack("<HHII", tag, typ, cnt, struct.unpack("<I", val)[0])
    ifd += struct.pack("<I", 0)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(header + ifd + pixels)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return str(path)


def _resolve_tiff_dir(ctx: Any, raw_dir: Any) -> Path | None:
    text = str(raw_dir or "").strip()
    if not text:
        return None
    target = Path(text)
    if target.is_absolute():
        return target
    if ".." in target.parts:
        raise ValueError(f"tiff_dir 不允许包含 '..' 越界路径: {text}")
    proj_dir = None
    getter = getattr(ctx, "get_var", None)
    if callable(getter):
        proj_dir = getter("$project_dir")
    base = Path(str(proj_dir)) if proj_dir else Path.cwd()
    return (base / target).resolve()


def _maybe_save_2d_tiffs(
    ctx: Any,
    params: Mapping[str, Any],
    inputs: Mapping[str, Any],
    entry: Mapping[str, Any],
    index: int,
) -> dict[str, str]:
    """Opt-in per-step float32 mean/RMS TIFF archive for health-card / vignetting analysis."""
    if not bool(params.get("save_2d_tiff", False)):
        return {}
    out_dir = _resolve_tiff_dir(ctx, params.get("tiff_dir") or "output/scan_tiffs")
    if out_dir is None:
        return {}
    tag = (
        f"idx{index:03d}_g{float(entry.get('gpol_v') or 0.0):.3f}"
        f"_t{int(entry.get('integration_us') or 0)}us"
    )
    saved: dict[str, str] = {}
    mean_img = _pick(params, inputs, "mean_image")
    if mean_img is not None:
        p = _write_tiff_f32(out_dir / f"{tag}_mean.tiff", mean_img)
        if p:
            saved["mean_tiff_path"] = p
    rms_img = _pick(params, inputs, "rms_image")
    if rms_img is not None:
        p = _write_tiff_f32(out_dir / f"{tag}_rms.tiff", rms_img)
        if p:
            saved["rms_tiff_path"] = p
    return saved


def _list_var(params: Mapping[str, Any]) -> str:
    name = str(params.get("list_var") or "").strip()
    return name or "scan_points"


def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Append one measured scan point to the session list named by ``list_var``."""
    inputs = inputs if isinstance(inputs, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    list_var = _list_var(params)

    if bool(params.get("reset", False)):
        # Reset 分支只清空目标列表：默认变量名 => {"scan_points": [], "scan_count": 0}
        return {list_var: [], "scan_count": 0}

    existing = inputs.get(list_var)
    points = list(existing) if isinstance(existing, (list, tuple)) else []
    rms_value = _finite(_pick(params, inputs, "rms_mean_dn"))
    entry = {
        "integration_us": _number(_pick(params, inputs, "integration_us"), 0),
        "gpol_v": float(_finite(_pick(params, inputs, "gpol_v")) or 0.0),
        "frame_rate_hz": int(_number(_pick(params, inputs, "frame_rate_hz"), 0)),
        "mean_dn": float(_finite(_pick(params, inputs, "mean_dn")) or 0.0),
        "rms_mean_dn": float(rms_value or 0.0),
        # PTC（RMS² vs Mean）直接读这一列：缺失 RMS 时保持 None，绝不伪造 0 让曲线失真
        "rms2_dn2": round(rms_value ** 2, 6) if rms_value is not None else None,
        # 像素口径随点落盘，报告抬头与 JSONC 都会引用
        "pixel_inverted": inputs.get("pixel_inverted"),
    }
    # 分位带是"按节点显式开启"的：GPOL 扫描节点会传 p05_dn/median_dn/p95_dn 三个键
    if any(key in params for key in BAND_KEYS):
        entry.update(_band_values(params, inputs))
    # 可选逐档 2D float32 TIFF 落盘（供去渐晕 V90/V50 与 20 °C plat1 新版四联体检卡使用）
    entry.update(_maybe_save_2d_tiffs(ctx, params, inputs, entry, len(points)))
    points.append(entry)
    return {
        list_var: points,
        "scan_count": len(points),
        "last_scan_mean_dn": entry["mean_dn"],
    }
