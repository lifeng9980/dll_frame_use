"""无损 TIFF 导出脚本（自包含 · 零 Qt · 仅标准库 + NumPy）。

不引入 Pillow / tifffile 等任何新依赖：直接按 TIFF 6.0 规范写出**未压缩、单页、小端**
（``II`` + 42）灰度 TIFF。

* ``<prefix>_mean.tiff``：均值图，**默认 ``float32``（SampleFormat=3，0.0 DN 精度损失）**；
  需要量化存档时才显式选择 ``uint16``（SampleFormat=1）；
* ``<prefix>_rms.tiff``：RMS 噪声图，恒为 ``float32``（SampleFormat=3，保留亚 DN 精度）。

两文件都先写同目录临时文件再 ``os.replace`` 原子落盘，断电/异常不会留下半个 TIFF。

输出根目录是**确定性**的：显式 ``base_dir`` → 脚本所在工程目录
（``<project>/scripts/<script>.py`` 的 ``parent.parent``）→ 当前工作目录（仅当 ``__file__``
不是真实文件时，例如 ``test_ws_script`` 在临时目录里跑的未落盘候选源码）。因此从不同目录
启动 Runner 不会把产测产物散落到启动目录。

契约::

    def run(ctx, inputs, params) -> dict

参数（``params``）：
    output_dir      输出根目录（默认 ``output``），**必须严格位于 ``base_dir`` 内**（拒绝 ``..`` 逃逸）
    base_dir        输出根目录的上层；缺省取 ``inputs["base_dir"]``，再缺省取工程目录（见上）
    prefix          文件名前缀（默认 ``fpa``），只允许纯文件名，不含路径分隔符
    mean_var        均值图变量名（默认 ``mean_image``）
    rms_var         RMS 图变量名（默认 ``rms_image``）
    mean_dtype      均值图位深 ``float32``（默认，全精度）或显式 ``uint16``（量化存档）
    timestamp_subdir 默认 ``True``：在 ``<output_dir>/run_YYYYMMDD_HHMMSS/`` 下落盘，
                    同秒冲突自动加 ``_01``/``_02`` 后缀，**永不覆盖上一次实验**；
                    显式传 ``False`` 时直接写 ``<output_dir>/``（向后兼容）。
    run_output_dir  显式指定本次实验子目录（优先于时间戳）；缺省读 ``inputs`` 同名变量，
                    因此先导 TIFF 后再导 HTML 会复用**同一个**时间戳目录（成组、不覆盖）。

返回：
    ``mean_tiff_path``、``rms_tiff_path``、``width``、``height``、``saved_ok``、
    ``run_output_dir``（本次实验目录，供报告脚本复用）；
    另附 ``mean_sample_format`` / ``rms_sample_format`` / ``mean_bytes`` 便于报告引用。
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import struct
from typing import Any, Mapping
from uuid import uuid4

import numpy as np

SAMPLE_FORMAT_UINT = 1
SAMPLE_FORMAT_IEEE_FLOAT = 3


# --------------------------------------------------------------------------- 参数与路径
def _text(value: Any, default: str = "") -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return default
    text = str(value).strip()
    return text or default


def _project_dir() -> Path:
    """Deterministic output root: ``<project>/scripts/<script>.py`` → ``<project>``.

    ``RunnerEngine`` executes project scripts from a bare ``exec`` namespace (no
    ``__file__``), and ``test_ws_script`` may run an unsaved candidate source from a temp
    dir, so fall back to the current working directory whenever ``__file__`` is missing or
    not a real file. Never guess from ``os.getcwd()`` while a real script path exists: that
    is exactly what scattered 产测产物 across launch directories before.
    """
    raw = globals().get("__file__")
    if isinstance(raw, str) and raw.strip():
        try:
            candidate = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError):
            candidate = None
        if candidate is not None and candidate.is_file():
            return candidate.parent.parent
    return Path.cwd()


def _base_dir(params: Mapping[str, Any], inputs: Mapping[str, Any]) -> Path:
    raw = (
        _text(params.get("base_dir"))
        or _text(inputs.get("base_dir"))
        or _text(inputs.get("$project_dir"))
    )
    if raw:
        return Path(raw).expanduser().resolve()
    return _project_dir().resolve()


def _safe_prefix(params: Mapping[str, Any]) -> str:
    prefix = _text(params.get("prefix"), "fpa")
    if prefix in (".", "..") or "/" in prefix or "\\" in prefix or Path(prefix).name != prefix:
        raise ValueError(f"文件名前缀不能包含路径分隔符: {prefix!r}")
    return prefix


def _output_dir(params: Mapping[str, Any], base_dir: Path) -> Path:
    """Resolve ``output_dir`` and prove it stays strictly inside ``base_dir``."""
    raw = _text(params.get("output_dir"), "output")
    if ".." in Path(raw).parts:
        raise ValueError(f"输出目录禁止包含 .. 路径逃逸: {raw!r}")
    candidate = Path(raw)
    target = candidate.resolve() if candidate.is_absolute() else (base_dir / candidate).resolve()
    if target != base_dir and not target.is_relative_to(base_dir):
        raise ValueError(f"输出目录必须位于工程输出根目录内: {target}（根目录 {base_dir}）")
    return target


def _flag(value: Any, default: bool) -> bool:
    """Tolerant boolean so a JSON ``"false"`` / ``"0"`` never flips a default on."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "是", "真"):
        return True
    if text in ("", "0", "false", "no", "off", "否", "假"):
        return False
    return default


def _confine(raw: str, base_dir: Path, *, what: str) -> Path:
    """Resolve one caller-supplied directory and prove it stays inside ``base_dir``."""
    if ".." in Path(raw).parts:
        raise ValueError(f"{what} 禁止包含 .. 路径逃逸: {raw!r}")
    candidate = Path(raw).expanduser()
    target = candidate.resolve() if candidate.is_absolute() else (base_dir / candidate).resolve()
    if target != base_dir and not target.is_relative_to(base_dir):
        raise ValueError(f"{what} 必须位于工程输出根目录内: {target}（根目录 {base_dir}）")
    return target


def _unique_run_dir(base_output: Path) -> Path:
    """Create ``<base_output>/run_YYYYMMDD_HHMMSS``; 同秒冲突加 ``_01``/``_02`` 后缀。

    ``mkdir(exist_ok=False)`` 让并发导出在同一个秒内也能原子占位——不存在“两个实验写进
    同一个目录”的窗口，因此历史归档永不被覆盖。
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_output.mkdir(parents=True, exist_ok=True)
    names = [f"run_{stamp}"] + [f"run_{stamp}_{index:02d}" for index in range(1, 100)]
    for name in names:
        candidate = base_output / name
        try:
            candidate.mkdir(exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    # 同一秒内 100 次导出：退化为微秒级后缀，仍然保证不覆盖。
    fallback = base_output / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
    fallback.mkdir(exist_ok=False)
    return fallback


def _run_output_dir(
    params: Mapping[str, Any],
    inputs: Mapping[str, Any],
    base_dir: Path,
    base_output: Path,
    ctx: Any,
    *,
    target_names: tuple[str, ...] = (),
) -> Path:
    """Resolve the per-run archive directory (timestamped unless explicitly disabled).

    Reuse order: explicit ``params.run_output_dir`` → the session-carried
    ``run_output_dir`` **only when none of ``target_names`` already exist there**
    (so TIFF + HTML of the same experiment share a folder, while a second export
    never overwrites the previous experiment's artifacts) → a fresh
    ``run_YYYYMMDD_HHMMSS`` directory.
    """
    explicit_param = _text(params.get("run_output_dir"))
    if explicit_param:
        return _confine(explicit_param, base_dir, what="本次实验目录")
    timestamped = _flag(params.get("timestamp_subdir"), True)
    inherited = _text(inputs.get("run_output_dir"))
    if not inherited and ctx is not None:
        getter = getattr(ctx, "get_var", None)
        if callable(getter):
            try:
                inherited = _text(getter("run_output_dir"))
            except Exception:  # pragma: no cover - a hostile ctx must never break export
                inherited = ""
    if inherited:
        candidate = _confine(inherited, base_dir, what="本次实验目录")
        if not timestamped or not any((candidate / name).exists() for name in target_names):
            return candidate
    if not timestamped:
        return base_output
    return _unique_run_dir(base_output)


# --------------------------------------------------------------------------- TIFF 编码
def _image_array(value: Any, name: str) -> np.ndarray:
    if value is None:
        raise ValueError(f"缺少图像数据: {name}（请先完成一次采集/统计）")
    array = np.asarray(value)
    if array.ndim != 2 or array.size == 0:
        raise ValueError(f"图像数据必须是二维非空数组: {name} 当前形状 {array.shape}")
    return array


def tiff_bytes(array: np.ndarray, *, sample_format: int) -> bytes:
    """Serialize one 2-D array as an uncompressed single-strip little-endian TIFF."""
    if array.ndim != 2 or array.size == 0:
        raise ValueError("TIFF 只支持二维非空图像")
    height, width = int(array.shape[0]), int(array.shape[1])
    if sample_format == SAMPLE_FORMAT_IEEE_FLOAT:
        pixels = np.ascontiguousarray(array, dtype="<f4").tobytes()
        bits_per_sample = 32
    else:
        # NaN / Inf / 负值 / 超 65535 一律夹到合法 uint16 范围，绝不写出未定义字节。
        finite = np.nan_to_num(
            np.asarray(array, dtype="float64"), nan=0.0, posinf=65535.0, neginf=0.0
        )
        clamped = np.clip(np.rint(finite), 0.0, 65535.0)
        pixels = np.ascontiguousarray(clamped, dtype="<u2").tobytes()
        bits_per_sample = 16

    entries = [
        (256, 4, 1, width),                     # ImageWidth
        (257, 4, 1, height),                    # ImageLength
        (258, 3, 1, bits_per_sample),           # BitsPerSample
        (259, 3, 1, 1),                         # Compression = none
        (262, 3, 1, 1),                         # PhotometricInterpretation = BlackIsZero
        (273, 4, 1, 0),                         # StripOffsets (patched below)
        (277, 3, 1, 1),                         # SamplesPerPixel
        (278, 4, 1, height),                    # RowsPerStrip (single strip)
        (279, 4, 1, len(pixels)),               # StripByteCounts
        (282, 5, 1, 0),                         # XResolution (offset patched below)
        (283, 5, 1, 0),                         # YResolution (offset patched below)
        (296, 3, 1, 2),                         # ResolutionUnit = inch
        (339, 3, 1, sample_format),             # SampleFormat
    ]
    ifd_offset = 8
    resolution_offset = ifd_offset + 2 + 12 * len(entries) + 4
    strip_offset = resolution_offset + 16  # two RATIONAL (numerator/denominator) pairs

    header = b"II" + struct.pack("<H", 42) + struct.pack("<I", ifd_offset)
    body = bytearray(struct.pack("<H", len(entries)))
    for tag, field_type, count, value in entries:
        if tag == 273:
            value = strip_offset
        elif tag == 282:
            value = resolution_offset
        elif tag == 283:
            value = resolution_offset + 8
        if field_type == 3 and count == 1:
            # SHORT value is left-justified inside the 4-byte value field.
            body += struct.pack("<HHI", tag, field_type, count) + struct.pack("<H", value) + b"\x00\x00"
        else:
            body += struct.pack("<HHII", tag, field_type, count, value)
    body += struct.pack("<I", 0)  # no next IFD
    body += struct.pack("<II", 72, 1)  # XResolution = 72/1 dpi
    body += struct.pack("<II", 72, 1)  # YResolution = 72/1 dpi
    return header + bytes(body) + pixels


def _atomic_write(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    temp = target.with_name(f".{target.name}.{token}.tmp")
    try:
        temp.write_bytes(payload)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


# --------------------------------------------------------------------------- 入口
def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Write ``<prefix>_mean.tiff`` (uint16/float32) and ``<prefix>_rms.tiff`` (float32)."""
    inputs = inputs if isinstance(inputs, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    base_dir = _base_dir(params, inputs)
    base_output = _output_dir(params, base_dir)
    prefix = _safe_prefix(params)
    output_dir = _run_output_dir(
        params,
        inputs,
        base_dir,
        base_output,
        ctx,
        target_names=(f"{prefix}_mean.tiff", f"{prefix}_rms.tiff"),
    )

    mean_name = _text(params.get("mean_var"), "mean_image")
    rms_name = _text(params.get("rms_var"), "rms_image")
    mean_dtype = _text(params.get("mean_dtype"), "float32").lower()
    if mean_dtype not in ("uint16", "float32"):
        raise ValueError(f"mean_dtype 只支持 float32（默认）/ uint16: {mean_dtype!r}")

    mean_array = _image_array(inputs.get(mean_name), mean_name)
    rms_array = _image_array(inputs.get(rms_name), rms_name)
    if mean_array.shape != rms_array.shape:
        raise ValueError(
            f"均值图与 RMS 图形状必须一致: {mean_array.shape} != {rms_array.shape}"
        )

    mean_payload = tiff_bytes(mean_array, sample_format=(
        SAMPLE_FORMAT_IEEE_FLOAT if mean_dtype == "float32" else SAMPLE_FORMAT_UINT
    ))
    rms_payload = tiff_bytes(rms_array, sample_format=SAMPLE_FORMAT_IEEE_FLOAT)

    mean_path = output_dir / f"{prefix}_mean.tiff"
    rms_path = output_dir / f"{prefix}_rms.tiff"
    _atomic_write(mean_path, mean_payload)
    _atomic_write(rms_path, rms_payload)

    height, width = int(mean_array.shape[0]), int(mean_array.shape[1])
    # Remember the run directory for the sibling HTML export (same experiment = same folder).
    setter = getattr(ctx, "set_var", None)
    if callable(setter):
        try:
            setter("run_output_dir", str(output_dir))
        except Exception:  # pragma: no cover - never break export on a hostile ctx
            pass
    return {
        "mean_tiff_path": str(mean_path),
        "rms_tiff_path": str(rms_path),
        "width": width,
        "height": height,
        "saved_ok": True,
        "run_output_dir": str(output_dir),
        "mean_sample_format": (
            SAMPLE_FORMAT_IEEE_FLOAT if mean_dtype == "float32" else SAMPLE_FORMAT_UINT
        ),
        "rms_sample_format": SAMPLE_FORMAT_IEEE_FLOAT,
        "mean_bytes": len(mean_payload),
        "rms_bytes": len(rms_payload),
    }
