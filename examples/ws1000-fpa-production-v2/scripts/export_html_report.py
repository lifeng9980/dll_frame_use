"""离线 HTML 产测报告脚本（自包含 · 零 Qt · 零第三方依赖）。

一次运行同时产出两个文件（都先写临时文件再 ``os.replace`` 原子落盘）：

* ``<prefix>_test_information.jsonc``：本轮测试信息（扫描点明细 + 选点结果 + KPI），
  首两行是 ``//`` 注释，供人工阅读，其余部分严格是 JSON；
* ``<prefix>_report.html``：**单文件离线**报告，扫描曲线用纯内嵌 ``<svg>`` 折线绘制，
  含选点标注、KPI 与明细表。报告内不含任何 ``http://`` / ``https://`` 外链，
  也不含 ``<script>`` / 外部字体，断网、离台、拷到 U 盘都能直接双击打开。

契约::

    def run(ctx, inputs, params) -> dict

报告内容（全部离线内嵌，零外链、零 ``<script>``）：

* KPI 表 + 明细表；
* **GPOL3 / Cmax / PTC（``RMS² vs Mean``）三张纯内嵌 SVG 曲线**，含选点标注；GPOL 图在
  扫描点带 ``p05_dn`` / ``p95_dn`` 时自动加**半透明 5 %–95 % 分位带**（``<polygon>``），
  带 ``median_dn`` 时加**中位数虚线**，因此"大范围扫描 + 自动选点拒判"时曲线依然完整可读；
* 均值图与 RMS 噪声图的 **8-bit 灰度 PNG**（``data:image/png;base64,…``）：纯 ``zlib`` +
  ``struct`` 手写编码器，2%–98% 自动拉伸，宽度 > 320 px 时 2× 下采样保持单文件轻巧；
* 抬头与 JSONC 都记录 ``pixel_inverted``（像素反相标记），便于复盘采集口径。

参数（``params``）：
    output_dir       输出根目录（默认 ``output``），**必须严格位于 ``base_dir`` 内**（拒绝 ``..`` 逃逸）
    base_dir         输出根目录的上层；缺省取 ``inputs["base_dir"]``，再缺省取工程目录
                     （``<project>/scripts/<script>.py`` 的 ``parent.parent``），
                     仅当 ``__file__`` 不是真实文件时才回落当前工作目录
    prefix           文件名前缀（默认 ``fpa``）
    title            报告标题（默认 ``WS-1000 FPA 产测报告``）
    timestamp_subdir 默认 ``True``：写 ``<output_dir>/run_YYYYMMDD_HHMMSS/``（同秒冲突加 ``_01``），
                     永不覆盖历史实验；``False`` 时直接写 ``<output_dir>/``
    run_output_dir   复用同一次实验目录（缺省读 ``inputs`` 同名变量，所以先导 TIFF 后导 HTML
                     时两个产物会落在**同一个**时间戳目录里）
    embed_images     默认 ``True``：把 ``mean_image`` / ``rms_image`` 以 base64 PNG 内嵌

返回：
    ``html_report_path``、``info_json_path``、``report_ok``、``run_output_dir``
    （另附 ``embedded_images`` 计数，便于验收“真的嵌了图”）
"""
from __future__ import annotations

import base64
from datetime import datetime
import html
import json
import math
import os
from pathlib import Path
import struct
from typing import Any, Mapping, Sequence
from uuid import uuid4
import zlib

#: SVG 画布尺寸（与报告正文同宽，离线渲染不依赖任何外部样式）。
SVG_WIDTH = 720
SVG_HEIGHT = 260
PAD_LEFT = 64
PAD_RIGHT = 24
PAD_TOP = 24
PAD_BOTTOM = 44


# --------------------------------------------------------------------------- 参数与路径
def _text(value: Any, default: str = "") -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return default
    text = str(value).strip()
    return text or default


def _finite(value: Any) -> float | None:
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


def _project_dir() -> Path:
    """Deterministic output root: ``<project>/scripts/<script>.py`` → ``<project>``.

    Falls back to the current working directory only when ``__file__`` is absent (engine
    ``exec`` namespace) or not a real file (unsaved candidate source in a temp dir), so the
    same project always writes its report next to the project instead of the launch dir.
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
    """Create ``<base_output>/run_YYYYMMDD_HHMMSS``; 同秒冲突加 ``_01``/``_02`` 后缀。"""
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

    Reuses the session-carried ``run_output_dir`` only when none of ``target_names``
    already exist there, so TIFF + HTML for the same experiment stay paired while a
    subsequent export automatically allocates a fresh timestamped folder.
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


def _rows(value: Any) -> list[dict]:
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _kpi_text(value: Any, unit: str = "") -> str:
    number = _finite(value)
    if number is None:
        return "--"
    if float(number).is_integer() and abs(number) < 1e12:
        text = str(int(number))
    else:
        text = f"{number:.6g}"
    return f"{text} {unit}".strip()


# --------------------------------------------------------------------------- SVG 折线
def _svg_scan(
    rows: Sequence[Mapping[str, Any]],
    *,
    x_key: str,
    y_key: str,
    aria_label: str,
    x_label: str,
    y_label: str,
    marker: tuple[float, float, str] | None = None,
    unit: str = "",
    band_low_key: str = "",
    band_high_key: str = "",
    extra_key: str = "",
    extra_label: str = "",
) -> str:
    """Render one scan curve as inline SVG (axes + grid + polyline + point markers).

    When ``band_low_key`` / ``band_high_key`` are given, a semi-transparent
    ``<polygon>`` (e.g. GPOL 5 %–95 % 分位带) is filled first; ``extra_key`` adds a
    dashed polyline (e.g. 中位数). Both are optional per row: rows missing the extra
    fields simply fall back to the plain mean curve.
    """
    samples: list[tuple[float, float]] = []
    band: list[tuple[float, float, float]] = []
    extra: list[tuple[float, float]] = []
    for row in rows:
        x_value = _finite(row.get(x_key))
        y_value = _finite(row.get(y_key))
        if x_value is None or y_value is None:
            continue
        samples.append((x_value, y_value))
        if band_low_key and band_high_key:
            low = _finite(row.get(band_low_key))
            high = _finite(row.get(band_high_key))
            if low is not None and high is not None:
                band.append((x_value, min(low, high), max(low, high)))
        if extra_key:
            extra_value = _finite(row.get(extra_key))
            if extra_value is not None:
                extra.append((x_value, extra_value))
    if not samples:
        return (
            f'<p class="empty">暂无扫描数据（{html.escape(aria_label)}）</p>'
        )

    xs = [sample[0] for sample in samples]
    ys = [sample[1] for sample in samples]
    for _x, low, high in band:
        ys.extend((low, high))
    ys.extend(value for _x, value in extra)
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    if x_max - x_min <= 0:
        x_min, x_max = x_min - 1.0, x_max + 1.0
    if y_max - y_min <= 0:
        y_min, y_max = y_min - 1.0, y_max + 1.0
    y_span = y_max - y_min
    y_low, y_high = y_min - y_span * 0.08, y_max + y_span * 0.08
    plot_width = SVG_WIDTH - PAD_LEFT - PAD_RIGHT
    plot_height = SVG_HEIGHT - PAD_TOP - PAD_BOTTOM

    def sx(value: float) -> float:
        return PAD_LEFT + (value - x_min) / (x_max - x_min) * plot_width

    def sy(value: float) -> float:
        return PAD_TOP + (y_high - value) / (y_high - y_low) * plot_height

    parts: list[str] = [
        f'<svg viewBox="0 0 {SVG_WIDTH} {SVG_HEIGHT}" role="img" '
        f'aria-label="{html.escape(aria_label)}">',
        f'<rect x="0" y="0" width="{SVG_WIDTH}" height="{SVG_HEIGHT}" fill="#ffffff"/>',
    ]
    for index in range(4):
        fraction = index / 3.0
        y_tick = y_low + (y_high - y_low) * fraction
        line_y = sy(y_tick)
        parts.append(
            f'<line x1="{PAD_LEFT:.1f}" y1="{line_y:.1f}" '
            f'x2="{SVG_WIDTH - PAD_RIGHT:.1f}" y2="{line_y:.1f}" '
            'stroke="#e5e7eb" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{PAD_LEFT - 8:.1f}" y="{line_y + 4:.1f}" text-anchor="end" '
            f'font-size="11" fill="#6b7280">{y_tick:.4g}</text>'
        )
    parts.append(
        f'<line x1="{PAD_LEFT:.1f}" y1="{PAD_TOP + plot_height:.1f}" '
        f'x2="{SVG_WIDTH - PAD_RIGHT:.1f}" y2="{PAD_TOP + plot_height:.1f}" '
        'stroke="#9ca3af" stroke-width="1"/>'
    )
    for index in range(4):
        fraction = index / 3.0
        x_tick = x_min + (x_max - x_min) * fraction
        parts.append(
            f'<text x="{sx(x_tick):.1f}" y="{SVG_HEIGHT - PAD_BOTTOM + 18:.1f}" '
            f'text-anchor="middle" font-size="11" fill="#6b7280">{x_tick:.4g}</text>'
        )
    if band:
        upper = " ".join(f"{sx(x):.1f},{sy(high):.1f}" for x, _low, high in band)
        lower = " ".join(f"{sx(x):.1f},{sy(low):.1f}" for x, low, _high in reversed(band))
        parts.append(
            f'<polygon points="{upper} {lower}" fill="#4f6df5" fill-opacity="0.16" '
            'stroke="#93a2f6" stroke-width="1"/>'
        )
    if extra:
        extra_points = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in extra)
        parts.append(
            f'<polyline points="{extra_points}" fill="none" stroke="#f59e0b" '
            'stroke-width="1.6" stroke-dasharray="6 4"/>'
        )
    points = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in samples)
    parts.append(f'<polyline points="{points}" fill="none" stroke="#4f6df5" stroke-width="2"/>')
    for x, y in samples:
        parts.append(
            f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3" fill="#4f6df5"/>'
        )
    if marker is not None:
        marker_x, marker_y, marker_label = marker
        parts.append(
            f'<circle cx="{sx(marker_x):.1f}" cy="{sy(marker_y):.1f}" r="7" '
            'fill="#dc2626" fill-opacity="0.18" stroke="#dc2626" stroke-width="2"/>'
        )
        parts.append(
            f'<text x="{sx(marker_x):.1f}" y="{sy(marker_y) - 12:.1f}" '
            f'text-anchor="middle" font-size="12" fill="#b91c1c">'
            f'{html.escape(marker_label)}</text>'
        )
    if band or extra:
        legend_x = PAD_LEFT + 10
        legend_y = PAD_TOP + 12
        entries: list[tuple[str, str, str]] = []
        entries.append(("均值", "#4f6df5", "2"))
        if band:
            entries.append((f"{band_low_key.upper()}–{band_high_key.upper()} 分位带", "#93a2f6", "8"))
        if extra:
            entries.append((extra_label or extra_key, "#f59e0b", "2"))
        for index, (label, color, width) in enumerate(entries):
            line_y = legend_y + index * 14
            parts.append(
                f'<line x1="{legend_x:.1f}" y1="{line_y:.1f}" x2="{legend_x + 18:.1f}" '
                f'y2="{line_y:.1f}" stroke="{color}" stroke-width="{width}"/>'
            )
            parts.append(
                f'<text x="{legend_x + 24:.1f}" y="{line_y + 4:.1f}" font-size="10" '
                f'fill="#4b5563">{html.escape(label)}</text>'
            )
    parts.append(
        f'<text x="{SVG_WIDTH / 2:.1f}" y="{SVG_HEIGHT - 8:.1f}" text-anchor="middle" '
        f'font-size="12" fill="#374151">{html.escape(x_label)}</text>'
    )
    parts.append(
        f'<text x="14" y="{PAD_TOP + plot_height / 2:.1f}" text-anchor="middle" '
        f'font-size="12" fill="#374151" transform="rotate(-90 14 {PAD_TOP + plot_height / 2:.1f})">'
        f'{html.escape(y_label)}{(" / " + html.escape(unit)) if unit else ""}</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------- 内嵌 PNG
#: 内嵌图最大宽度（> 320 px 时 2× 下采样，保证单文件 HTML 不臃肿）。
PNG_MAX_WIDTH = 320


def _stretch_u8(array: Any) -> Any:
    """2%–98% 分位自动拉伸到 0–255（``numpy`` 不可用时返回 ``None``）。"""
    try:  # import locally: the report stays importable without NumPy
        import numpy as np
    except Exception:  # pragma: no cover - NumPy is a declared dependency
        return None
    values = np.asarray(array, dtype="float64")
    if values.ndim != 2 or values.size == 0:
        return None
    finite = values[np.isfinite(values)]
    if finite.size == 0:
        return None
    low, high = np.percentile(finite, [2.0, 98.0])
    if not (high > low):
        low = float(finite.min())
        high = float(finite.max())
    if high <= low:
        return np.zeros(values.shape, dtype=np.uint8)
    scaled = (np.clip(values, low, high) - low) * (255.0 / (high - low))
    return np.nan_to_num(scaled, nan=0.0, posinf=255.0, neginf=0.0).astype(np.uint8)


def png_gray_bytes(array: Any) -> bytes | None:
    """Encode a 2-D array as an 8-bit grayscale PNG using only ``zlib`` + ``struct``."""
    try:
        import numpy as np
    except Exception:  # pragma: no cover
        return None
    gray = _stretch_u8(array)
    if gray is None:
        return None
    if gray.shape[1] > PNG_MAX_WIDTH:  # 2× 下采样（简单步进，避免重采样依赖）
        gray = gray[::2, ::2]
    if gray.size == 0:
        return None
    height, width = int(gray.shape[0]), int(gray.shape[1])
    raw = b"".join(b"\x00" + bytes(row) for row in np.ascontiguousarray(gray).tolist())

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)  # 8-bit gray, no interlace
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _image_data_uri(array: Any) -> str:
    """``data:image/png;base64,…`` for one frame (empty string when unusable)."""
    payload = png_gray_bytes(array)
    if not payload:
        return ""
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


def _flag_text(value: Any) -> str:
    """Human readable ``pixel_inverted`` marker (``True`` / ``False`` / ``未声明``)."""
    if value is None:
        return "未声明"
    if isinstance(value, bool):
        return "已反相（pixel_inverted=true）" if value else "未反相（pixel_inverted=false）"
    text = str(value).strip()
    if not text:
        return "未声明"
    lowered = text.lower()
    if lowered in ("1", "true", "yes", "on", "是", "真"):
        return "已反相（pixel_inverted=true）"
    if lowered in ("0", "false", "no", "off", "否", "假"):
        return "未反相（pixel_inverted=false）"
    return text


# --------------------------------------------------------------------------- 报告正文
def _table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, css: str = "data") -> str:
    head = "".join(f"<th>{html.escape(str(item))}</th>" for item in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(cell))}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return (
        f'<table class="{css}"><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table>"
    )


def _kpi_rows(inputs: Mapping[str, Any], cmax: Mapping[str, Any], gpol3: Mapping[str, Any]) -> list[tuple[str, str]]:
    rows = [
        ("Cmax 转折点", _kpi_text(cmax.get("cmax_turning_point"), "点")),
        ("Cmax 积分时间", _kpi_text(cmax.get("cmax_turning_integration_us"), "μs")),
        ("Cmax 均值", _kpi_text(cmax.get("cmax_dn"), "DN")),
        ("Cmax 二阶差分", _kpi_text(cmax.get("cmax_second_difference_dn"), "DN")),
        ("半阱目标", _kpi_text(inputs.get("half_well_dn", cmax.get("half_well_dn")), "DN")),
        ("半阱积分时间", _kpi_text(inputs.get("tint_half_well_us", cmax.get("tint_half_well_us")), "μs")),
        ("推荐帧频", _kpi_text(inputs.get("recommended_hz", cmax.get("recommended_hz")), "Hz")),
        ("GPOL3 电压", _kpi_text(gpol3.get("gpol3_v"), "V")),
        ("GPOL3 点序号", _kpi_text(gpol3.get("gpol3_point_index"), "点")),
        ("GPOL3 均值", _kpi_text(gpol3.get("gpol3_mean_dn"), "DN")),
        ("GPOL3 最陡斜率", _kpi_text(gpol3.get("gpol3_steepest_slope_dn_per_v"), "DN/V")),
        ("GPOL3 判定阈值斜率", _kpi_text(gpol3.get("gpol3_threshold_slope_dn_per_v"), "DN/V")),
        ("当前均值 DN", _kpi_text(inputs.get("mean_dn"), "DN")),
        ("当前 RMS 均值", _kpi_text(inputs.get("rms_mean_dn"), "DN")),
        ("IMG 超标像元", _kpi_text(inputs.get("img_over_count"), "px")),
        ("RMS 超标像元", _kpi_text(inputs.get("rms_over_count"), "px")),
        ("Cmax 结论", "有效" if cmax.get("cmax_valid") else f"无效：{cmax.get('cmax_invalid_reason') or '未扫描'}"),
        ("GPOL3 结论", "有效" if gpol3.get("gpol3_valid") else f"无效：{gpol3.get('gpol3_invalid_reason') or '未扫描'}"),
    ]
    return rows


def _detail_rows(rows: Sequence[Mapping[str, Any]], gpol: bool = False) -> list[list[str]]:
    detail: list[list[str]] = []
    for index, row in enumerate(rows, start=1):
        detail.append(
            [
                str(index),
                _kpi_text(row.get("gpol_v"), "V") if gpol else _kpi_text(row.get("integration_us"), "μs"),
                _kpi_text(row.get("mean_dn"), "DN"),
                _kpi_text(row.get("rms_mean_dn"), "DN"),
                _kpi_text(row.get("frame_rate_hz"), "Hz"),
            ]
        )
    return detail


def _build_html(
    *,
    title: str,
    inputs: Mapping[str, Any],
    cmax: Mapping[str, Any],
    gpol3: Mapping[str, Any],
    scan_points: Sequence[Mapping[str, Any]],
    gpol_points: Sequence[Mapping[str, Any]],
    generated_at: str,
    embedded_images: Mapping[str, str] | None = None,
    pixel_inverted: Any = None,
) -> str:
    cmax_marker = None
    if cmax.get("cmax_valid"):
        cmax_x = _finite(cmax.get("cmax_turning_integration_us"))
        cmax_y = _finite(cmax.get("cmax_dn"))
        if cmax_x is not None and cmax_y is not None:
            cmax_marker = (cmax_x, cmax_y, f"Cmax {cmax_x:.4g} μs")
    gpol_marker = None
    if gpol3.get("gpol3_valid"):
        gpol_x = _finite(gpol3.get("gpol3_v"))
        gpol_y = _finite(gpol3.get("gpol3_mean_dn"))
        if gpol_x is not None and gpol_y is not None:
            gpol_marker = (gpol_x, gpol_y, f"GPOL3 {gpol_x:.4g} V")

    cmax_svg = _svg_scan(
        scan_points,
        x_key="integration_us",
        y_key="mean_dn",
        aria_label="Cmax 积分时间扫描曲线",
        x_label="积分时间 / μs",
        y_label="图像均值",
        marker=cmax_marker,
        unit="DN",
    )
    gpol_svg = _svg_scan(
        gpol_points,
        x_key="gpol_v",
        y_key="mean_dn",
        aria_label="GPOL3 电压扫描曲线",
        x_label="GPOL 偏压 / V",
        y_label="图像均值",
        marker=gpol_marker,
        unit="DN",
        band_low_key="p05_dn",
        band_high_key="p95_dn",
        extra_key="median_dn",
        extra_label="中位数",
    )
    ptc_svg = _svg_scan(
        scan_points,
        x_key="mean_dn",
        y_key="rms2_dn2",
        aria_label="PTC 曲线（RMS² vs 均值）",
        x_label="均值 / DN",
        y_label="RMS²",
        unit="DN²",
    )
    kpi_table = _table(("指标", "数值"), _kpi_rows(inputs, cmax, gpol3), css="kpi")
    images = dict(embedded_images or {})
    image_cards: list[str] = []
    for label, key in (("均值图（mean_image）", "mean"), ("RMS 噪声图（rms_image）", "rms")):
        uri = images.get(key) or ""
        if not uri:
            image_cards.append(f'<p class="empty">{html.escape(label)}：本批次没有可用图像。</p>')
            continue
        image_cards.append(
            '<div class="card">'
            f'<div class="img-title">{html.escape(label)}</div>'
            f'<img alt="{html.escape(label)}" src="{uri}">'
            "</div>"
        )
    cmax_detail = _table(
        ("序号", "积分时间", "图像均值", "RMS 均值", "帧频"),
        _detail_rows(scan_points),
    ) if scan_points else '<p class="empty">本批次未产生积分时间扫描点。</p>'
    gpol_detail = _table(
        ("序号", "GPOL 偏压", "图像均值", "RMS 均值", "帧频"),
        _detail_rows(gpol_points, gpol=True),
    ) if gpol_points else '<p class="empty">本批次未产生 GPOL 扫描点。</p>'

    style = (
        "body{font-family:'Microsoft YaHei','PingFang SC','Noto Sans CJK SC',sans-serif;"
        "margin:24px auto;max-width:780px;color:#111827;background:#f8fafc;padding:0 16px;}"
        "h1{font-size:22px;margin:0 0 4px;}h2{font-size:16px;margin:28px 0 8px;color:#1f2937;}"
        ".meta{color:#6b7280;font-size:12px;margin:0 0 16px;}"
        ".card{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:12px;margin:8px 0;}"
        "table{border-collapse:collapse;width:100%;font-size:13px;background:#fff;}"
        "th,td{border:1px solid #e5e7eb;padding:6px 8px;text-align:left;}"
        "th{background:#eef2ff;color:#3730a3;font-weight:600;}"
        ".empty{color:#9ca3af;font-size:13px;}"
        "footer{margin:28px 0 8px;color:#9ca3af;font-size:12px;}"
        "svg{width:100%;height:auto;border:1px solid #e5e7eb;border-radius:8px;background:#fff;}"
        "img{width:100%;image-rendering:pixelated;border:1px solid #e5e7eb;border-radius:6px;}"
        ".img-title{font-size:12px;color:#4b5563;margin:0 0 6px;}"
    )
    sections = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{html.escape(title)}</title>",
        f"<style>{style}</style>",
        "</head><body>",
        f"<h1>{html.escape(title)}</h1>",
        f'<p class="meta">工程：{html.escape(_text(inputs.get("project_name"), "ws1000-fpa-production-v2"))}'
        f" ｜ 生成时间：{html.escape(generated_at)} ｜ 选点方法：二阶差分最小均值 / 平滑主下降段 10% 前缘"
        f" ｜ 像素口径：{html.escape(_flag_text(pixel_inverted))}</p>",
        "<h2>关键指标</h2>",
        f'<div class="card">{kpi_table}</div>',
        "<h2>Cmax 积分时间扫描</h2>",
        f'<div class="card">{cmax_svg}</div>',
        "<h2>GPOL3 电压扫描</h2>",
        f'<div class="card">{gpol_svg}</div>',
        "<h2>PTC 曲线（RMS² vs 均值）</h2>",
        f'<div class="card">{ptc_svg}</div>',
        "<h2>均值图与 RMS 噪声图（内嵌 PNG）</h2>",
        "".join(image_cards),
        "<h2>Cmax 扫描点明细</h2>",
        f'<div class="card">{cmax_detail}</div>',
        "<h2>GPOL 扫描点明细</h2>",
        f'<div class="card">{gpol_detail}</div>',
        "<footer>本报告由 ir_test_runner 产测脚本离线生成：单文件、无外部链接、无脚本，"
        "可直接归档或离线复核。</footer>",
        "</body></html>",
    ]
    return "\n".join(sections)


def _atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    temp = target.with_name(f".{target.name}.{token}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


# --------------------------------------------------------------------------- 入口
def run(ctx: Any, inputs: Mapping[str, Any] | None, params: Mapping[str, Any] | None) -> dict:
    """Write the JSONC test information and the single-file offline HTML report."""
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
        target_names=(f"{prefix}_report.html", f"{prefix}_test_information.jsonc"),
    )
    title = _text(params.get("title"), "WS-1000 FPA 产测报告")
    pixel_inverted = inputs.get("pixel_inverted")
    embedded: dict[str, str] = {}
    if _flag(params.get("embed_images"), True):
        for key, name in (("mean", "mean_image"), ("rms", "rms_image")):
            uri = _image_data_uri(inputs.get(name))
            if uri:
                embedded[key] = uri

    scan_points = _rows(inputs.get("scan_points"))
    gpol_points = _rows(inputs.get("gpol_points"))
    cmax = dict(inputs.get("cmax_result")) if isinstance(inputs.get("cmax_result"), Mapping) else {}
    gpol3 = dict(inputs.get("gpol3_result")) if isinstance(inputs.get("gpol3_result"), Mapping) else {}
    if not cmax and "cmax_valid" in inputs:
        cmax = {
            key: inputs.get(key)
            for key in (
                "cmax_valid",
                "cmax_turning_point",
                "cmax_turning_integration_us",
                "cmax_second_difference_dn",
                "cmax_dn",
                "gpol_v",
                "half_well_dn",
                "tint_half_well_us",
                "recommended_hz",
                "cmax_invalid_reason",
            )
        }
    if not gpol3 and "gpol3_valid" in inputs:
        gpol3 = {
            key: inputs.get(key)
            for key in (
                "gpol3_valid",
                "gpol3_v",
                "gpol3_point_index",
                "gpol3_mean_dn",
                "gpol3_steepest_slope_dn_per_v",
                "gpol3_threshold_slope_dn_per_v",
                "gpol3_invalid_reason",
            )
        }

    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    information = {
        "report": {
            "title": title,
            "generated_at": generated_at,
            "project_name": _text(inputs.get("project_name"), "ws1000-fpa-production-v2"),
            "offline": True,
            "cmax_method": _text(cmax.get("cmax_method"), "mean_minimum_second_difference"),
            "gpol3_method": _text(gpol3.get("gpol3_method"), "smoothed_main_drop_slope_10_percent"),
            "pixel_inverted": pixel_inverted,
            "run_output_dir": str(output_dir),
            "embedded_images": sorted(embedded),
            "gpol_band": {"low": "p05_dn", "high": "p95_dn", "extra": "median_dn"},
            "ptc_curve": {"x": "mean_dn", "y": "rms2_dn2", "unit": "DN^2"},
        },
        "kpi": {
            "cmax_turning_point": cmax.get("cmax_turning_point"),
            "cmax_turning_integration_us": cmax.get("cmax_turning_integration_us"),
            "cmax_dn": cmax.get("cmax_dn"),
            "cmax_second_difference_dn": cmax.get("cmax_second_difference_dn"),
            "half_well_dn": inputs.get("half_well_dn", cmax.get("half_well_dn")),
            "tint_half_well_us": inputs.get("tint_half_well_us", cmax.get("tint_half_well_us")),
            "recommended_hz": inputs.get("recommended_hz", cmax.get("recommended_hz")),
            "gpol3_v": gpol3.get("gpol3_v"),
            "gpol3_mean_dn": gpol3.get("gpol3_mean_dn"),
            "mean_dn": _finite(inputs.get("mean_dn")),
            "rms_mean_dn": _finite(inputs.get("rms_mean_dn")),
            "img_over_count": _finite(inputs.get("img_over_count")),
            "rms_over_count": _finite(inputs.get("rms_over_count")),
        },
        "cmax": cmax,
        "gpol3": gpol3,
        "scan_points": scan_points,
        "gpol_points": gpol_points,
    }

    html_text = _build_html(
        title=title,
        inputs=inputs,
        cmax=cmax,
        gpol3=gpol3,
        scan_points=scan_points,
        gpol_points=gpol_points,
        generated_at=generated_at,
        embedded_images=embedded,
        pixel_inverted=pixel_inverted,
    )
    info_text = (
        "// WS-1000 FPA 产测 2.0 测试信息（本行与下一行为注释，其余为严格 JSON）\n"
        f"// 生成时间：{generated_at}；离线报告不含任何外部资源引用\n"
        + json.dumps(information, ensure_ascii=False, indent=2)
        + "\n"
    )

    html_path = output_dir / f"{prefix}_report.html"
    info_path = output_dir / f"{prefix}_test_information.jsonc"
    _atomic_write(html_path, html_text)
    _atomic_write(info_path, info_text)

    # Remember the run directory so a later TIFF export joins the same experiment folder.
    setter = getattr(ctx, "set_var", None)
    if callable(setter):
        try:
            setter("run_output_dir", str(output_dir))
        except Exception:  # pragma: no cover - never break export on a hostile ctx
            pass
    return {
        "html_report_path": str(html_path),
        "info_json_path": str(info_path),
        "report_ok": True,
        "run_output_dir": str(output_dir),
        "embedded_images": len(embedded),
    }
