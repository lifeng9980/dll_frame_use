"""FPA 产测 2.0 样板工程（``examples/ws1000-fpa-production-v2``）回归测试。

覆盖三条主线：

1. **5 个零 Qt 脚本的精确契约**——扫描点累加、Cmax 二阶差分选点（1:1 对齐
   ``ProductionPointSelection.cpp::findProductionCmaxTurningPoint``）、GPOL3 平滑主下降段
   前缘选点（1:1 对齐 ``findProductionGpol3``）、无损 TIFF 二进制布局与像素回读、离线
   HTML 报告自包含；
2. **``RunnerEngine`` 仿真端到端**——积分时间扫描攒点并选出 Cmax、GPOL 扫描攒点并跑
   Gpol3 选点、跨按钮经 ``session.runtime_vars`` 交接给 TIFF / HTML 导出、条件人工判定
   门「RMS 未超标自动放行 / 超标必须人工判定」；
3. **声明式工程静态契约与离屏预览**——``validate_ws_project`` 零错误零告警、1008 px
   栅格无重叠、3 个页签离屏渲染出非空白 PNG。

脚本全部直接 ``compile`` 源码执行（不写 ``__pycache__``、不注册 ``sys.modules``）：既不依赖
包安装，也顺带验证脚本自包含（任何 ``PySide6`` / ``silx`` / ``ir_test_designer.gui`` 导入都会在
本模块导入期失败）。
"""
from __future__ import annotations

import base64
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import threading
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import load_project
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import (
    DirectHardwareSession,
    create_runner_registry,
    node_output_to_vars,
)
from ir_test_runner.engine import RunnerEngine, RunnerState
from ir_test_runner.project_tools import (
    inspect_ws_project,
    render_project_preview,
    validate_ws_project,
)
from ir_test_runner.snapshot import load_snapshot
from ir_test_runner.ws_runner_window import WsRunnerWindow

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "ws1000-fpa-production-v2"
SCRIPTS = EXAMPLE / "scripts"

#: 4 个页签的标题与 1008 px 内容栅格（x=16..1024，y=12..680）。
TAB_TITLES = ("双路电源与初始化", "自动扫描与选点", "室温条件门与图像", "TIFF 与 HTML 报告")
GRID_LEFT = 16
GRID_RIGHT = 1024
GRID_BOTTOM = 680
GRID_ROW_GAP = 8

CMA_TINTS = [1000, 3000, 5000, 7000, 9000, 11000, 13000, 15000, 17000]
GPOL_VOLTS = [round(1.5 + 0.1 * index, 2) for index in range(16)]


def _load_script(name: str):
    """Load one example script from source (no ``sys.modules``, no ``__pycache__``).

    Compiling the source directly instead of using a file loader keeps the shipped example
    directory byte-for-byte clean and still proves the script is self-contained: any
    ``PySide6`` / ``silx`` / ``ir_test_designer.gui`` import would fail right here.
    """
    path = SCRIPTS / f"{name}.py"
    module = types.ModuleType(f"fpa_v2_{name}")
    module.__file__ = str(path)
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module


SWEEP = _load_script("build_sweep_list")
APPEND = _load_script("append_scan_point")
CMAX = _load_script("cmax_knee")
GPOL3 = _load_script("gpol3_select")
SAVE_TIFF = _load_script("save_tiff")
EXPORT_HTML = _load_script("export_html_report")


# --------------------------------------------------------------------------- helpers
def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _cmax_points(means_and_tints, *, gpol_v: float = 3.3, frame_hz: int = 50) -> list[dict]:
    return [
        {
            "integration_us": tint,
            "gpol_v": gpol_v,
            "frame_rate_hz": frame_hz,
            "mean_dn": mean,
            "rms_mean_dn": 10.0,
        }
        for tint, mean in means_and_tints
    ]


def _gpol_s_curve(count: int = 41) -> list[dict]:
    """41 点 1.0→3.0 V 的 120 ℃ 型 S 形 GPOL 响应（两端平台 + 明显主下降段）。"""
    points = []
    for index in range(count):
        voltage = round(1.0 + (3.0 - 1.0) * index / (count - 1), 3)
        mean = 30000.0 - 26000.0 / (1.0 + math.exp(-(voltage - 2.0) / 0.11))
        points.append(
            {
                "gpol_v": voltage,
                "mean_dn": round(mean, 3),
                "frame_rate_hz": 50,
                "rms_mean_dn": 10.0,
            }
        )
    return points


def _frame(seed: int, *, mean: float, sigma: float, height: int = 48, width: int = 64) -> np.ndarray:
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:height, 0:width]
    pattern = 30.0 * np.sin(xx / 9.0) + 20.0 * np.cos(yy / 7.0)
    return (mean + pattern + rng.normal(0.0, sigma / 4.0, size=(height, width))).astype("float32")


def _session() -> DirectHardwareSession:
    session = DirectHardwareSession(None)
    assert session.mode == "simulation" and session.has_hardware is False
    return session


def _copy_example_project(dest: Path) -> Path:
    """Copy the shipped example to ``dest`` so a test can export without touching the repo."""
    shutil.copytree(EXAMPLE, dest)
    return dest


def _initial_vars(project, session: DirectHardwareSession, *overrides: dict) -> dict:
    """Parameter defaults + session runtime vars (exactly what the runner seeds a run with)."""
    values = {parameter.name: parameter.default for parameter in project.parameters}
    values.update(session.runtime_vars)
    for extra in overrides:
        values.update(extra)
    return values


def _publish_report_vars(project, session: DirectHardwareSession, report) -> None:
    """Mirror ``WsRunnerWindow._values_from_report``: trace outputs -> session runtime vars."""
    nodes = {
        node.id: node
        for flow in (*project.flows, *project.subflows)
        for node in _nodes_of(flow.nodes)
    }
    for item in report.trace:
        node = nodes.get(item.node_id)
        if node is None:
            continue
        for key, variable in node_output_to_vars(node).items():
            if key in item.outputs:
                session.runtime_vars[variable] = item.outputs[key]


def _nodes_of(nodes):
    for node in nodes:
        yield node
        yield from _nodes_of(node.children)


def _run_flow(project, session: DirectHardwareSession, flow_id: str, initial_vars: dict):
    """Run one button flow and hand its outputs back to the session (cross-button carrier)."""
    ctx = RunContext(initial_vars=dict(initial_vars))
    engine = RunnerEngine(registry=create_runner_registry(), handlers=session.handlers())
    report = engine.run(project, flow_id=flow_id, ctx=ctx)
    if report.state == RunnerState.COMPLETED:
        _publish_report_vars(project, session, report)
    return report, ctx


def _wait_until(predicate, *, timeout_s: float = 20.0, message: str) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


# --------------------------------------------------------------------------- TIFF reader
def _read_tiff(path: Path) -> tuple[bytes, dict[int, tuple[int, int, int]]]:
    """Minimal TIFF 6.0 reader: header + IFD tags (proves the exact binary layout)."""
    data = path.read_bytes()
    assert data[:2] == b"II", "TIFF 必须是 little-endian (II)"
    assert struct.unpack("<H", data[2:4])[0] == 42, "TIFF magic 必须是 42"
    ifd_offset = struct.unpack("<I", data[4:8])[0]
    assert ifd_offset == 8, f"首个 IFD 必须紧跟 8 字节头: {ifd_offset}"
    count = struct.unpack("<H", data[ifd_offset : ifd_offset + 2])[0]
    tags: dict[int, tuple[int, int, int]] = {}
    for index in range(count):
        entry = ifd_offset + 2 + 12 * index
        tag, field_type, tag_count = struct.unpack("<HHI", data[entry : entry + 8])
        value_field = data[entry + 8 : entry + 12]
        value = (
            struct.unpack("<H", value_field[:2])[0]
            if field_type == 3 and tag_count == 1
            else struct.unpack("<I", value_field)[0]
        )
        tags[tag] = (field_type, tag_count, value)
    next_ifd = struct.unpack("<I", data[ifd_offset + 2 + 12 * count : ifd_offset + 6 + 12 * count])[0]
    assert next_ifd == 0, "本工程只写单页 TIFF"
    return data, tags


def _tiff_pixels(data: bytes, tags: dict, dtype: str, shape: tuple[int, int]) -> np.ndarray:
    offset = tags[273][2]
    byte_count = tags[279][2]
    return np.frombuffer(data[offset : offset + byte_count], dtype=dtype).reshape(shape)


def _load_script_copy(name: str, project_root: Path):
    """Load a copy living at ``<project_root>/scripts/<name>.py`` (real ``__file__``)."""
    target = project_root / "scripts" / f"{name}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text((SCRIPTS / f"{name}.py").read_text(encoding="utf-8"), encoding="utf-8")
    module = types.ModuleType(f"fpa_v2_copy_{name}")
    module.__file__ = str(target)
    exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), module.__dict__)
    return module


def _write_tiffs(tmp_path: Path, mean_image, rms_image, **params) -> dict:
    return SAVE_TIFF.run(
        None,
        {"mean_image": mean_image, "rms_image": rms_image},
        {"base_dir": str(tmp_path), "output_dir": "output", "prefix": "fpa", **params},
    )


def _write_report(tmp_path: Path, **inputs) -> dict:
    return EXPORT_HTML.run(
        None,
        inputs,
        {"base_dir": str(tmp_path), "output_dir": "output", "prefix": "fpa"},
    )


def _strip_jsonc(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))


def _png_gray_stats(path: Path) -> tuple[int, float]:
    """Return ``(distinct byte values, luminance stddev)`` of a downscaled PNG snapshot."""
    from PySide6.QtGui import QImage

    image = QImage(str(path))
    assert not image.isNull(), f"无法读取预览 PNG: {path}"
    small = image.scaled(96, 72).convertToFormat(QImage.Format.Format_RGB32)
    buffer = small.constBits()
    raw = np.frombuffer(buffer, dtype=np.uint8, count=small.bytesPerLine() * small.height())
    rows = raw.reshape(small.height(), small.bytesPerLine())[:, : small.width() * 4]
    luminance = rows[:, 0::4].astype(np.float32)
    return int(np.unique(raw).size), float(luminance.std())


# ======================================================================= append_scan_point
def test_append_scan_point_reset_clears_the_target_list() -> None:
    existing = {"scan_points": [{"integration_us": 1000, "mean_dn": 1.0}]}
    result = APPEND.run(None, existing, {"reset": True})
    assert result == {"scan_points": [], "scan_count": 0}
    # reset 只清空 list_var 指定的列表，绝不碰其它扫描列表
    assert APPEND.run(None, {"gpol_points": [{"gpol_v": 1.0}]}, {"reset": True, "list_var": "gpol_points"}) == {
        "gpol_points": [],
        "scan_count": 0,
    }


def test_append_scan_point_appends_one_coerced_point() -> None:
    inputs = {"scan_points": [{"integration_us": 1000, "gpol_v": 3.3, "mean_dn": 1150.0}]}
    params = {
        "integration_us": "3000",
        "gpol_v": 3.3,
        "frame_rate_hz": 50,
        "mean_dn": "3200.4",
        "rms_mean_dn": 11.5,
    }
    result = APPEND.run(None, inputs, params)
    points = result["scan_points"]
    assert len(points) == 2
    assert points[-1] == {
        "integration_us": 3000,
        "gpol_v": 3.3,
        "frame_rate_hz": 50,
        "mean_dn": 3200.4,
        "rms_mean_dn": 11.5,
        # Track 3：每点派生 PTC 纵轴与像素口径
        "rms2_dn2": 132.25,
        "pixel_inverted": None,
    }
    assert result["scan_count"] == 2
    assert result["last_scan_mean_dn"] == 3200.4


def test_append_scan_point_falls_back_to_inputs_and_never_stores_nan() -> None:
    inputs = {
        "scan_points": [],
        "integration_us": 5000,
        "gpol_v": 2.5,
        "frame_rate_hz": 20,
        "mean_dn": 4000.0,
        "rms_mean_dn": 9.0,
    }
    inputs["pixel_inverted"] = True
    result = APPEND.run(None, inputs, {"mean_dn": float("nan"), "rms_mean_dn": float("inf")})
    point = result["scan_points"][0]
    assert (point["integration_us"], point["gpol_v"], point["frame_rate_hz"]) == (5000, 2.5, 20)
    assert point["mean_dn"] == 0.0 and point["rms_mean_dn"] == 0.0
    # 非有限 RMS 绝不伪造 0 DN²：PTC 纵轴保持 None，绘图端会跳过该点
    assert point["rms2_dn2"] is None
    assert point["pixel_inverted"] is True
    numeric = {k: v for k, v in point.items() if v is not None}
    assert all(math.isfinite(value) for value in numeric.values())


def test_append_scan_point_ignores_non_list_target() -> None:
    result = APPEND.run(None, {"scan_points": "corrupted"}, {"integration_us": 1000, "mean_dn": 1.0})
    assert len(result["scan_points"]) == 1


# ======================================================================= cmax_knee
def test_cmax_matches_the_reference_turning_point() -> None:
    # 二阶差分 = mean[i] - 2*mean[i-1] + mean[i-2]：-100, -200, -300, -300, -200
    points = _cmax_points(
        [(2000, 1000.0), (4000, 2500.0), (6000, 3900.0), (8000, 5100.0), (10000, 6000.0), (12000, 6600.0)]
    )
    result = CMAX.run(None, {"scan_points": points}, {})

    assert result["cmax_valid"] is True
    assert result["cmax_method"] == "mean_minimum_second_difference"
    assert result["cmax_turning_point"] == 5  # 第 5 个扫描点（首个 -300 的最小二阶差分）
    assert result["cmax_turning_integration_us"] == 10000.0
    assert result["cmax_second_difference_dn"] == -300.0
    assert result["cmax_dn"] == 6000.0
    assert result["gpol_v"] == 3.3
    # 半阱 = (Cmin + Cmax) / 2 = (1000 + 6000) / 2，最近实测点 6000 DN -> 6000 μs
    assert result["half_well_dn"] == 3500.0
    assert result["tint_half_well_us"] == 6000.0
    assert result["recommended_hz"] == 50
    assert result["cmax_invalid_reason"] == ""
    assert result["cmax_result"]["cmax_turning_point"] == 5
    assert result["cmax_result"]["half_well_dn"] == 3500.0


def test_cmax_recommends_20hz_when_half_well_exceeds_the_50hz_limit() -> None:
    points = _cmax_points([(10000, 1000.0), (15000, 1100.0), (20000, 20000.0), (25000, 21000.0)])
    result = CMAX.run(None, {}, {"points": points})
    assert result["cmax_valid"] is True
    assert (result["cmax_turning_point"], result["cmax_turning_integration_us"]) == (4, 25000.0)
    assert result["half_well_dn"] == 11000.0
    assert result["tint_half_well_us"] == 20000.0 > 19500
    assert result["recommended_hz"] == 20


def test_cmax_rejects_non_uniform_and_inconsistent_scans() -> None:
    uniform = _cmax_points([(1000, 1000.0), (3000, 2500.0), (5000, 3900.0), (7000, 5100.0)])
    non_uniform = [dict(point) for point in uniform]
    non_uniform[3]["integration_us"] = 8000
    assert CMAX.run(None, {}, {"points": non_uniform})["cmax_invalid_reason"] == "二阶差分要求积分时间等间隔"

    inconsistent = [dict(point) for point in uniform]
    inconsistent[2]["gpol_v"] = 3.0
    assert CMAX.run(None, {}, {"points": inconsistent})["cmax_invalid_reason"] == (
        "扫描积分时间未严格递增或GPOL不一致"
    )

    too_few = CMAX.run(None, {}, {"points": uniform[:2]})
    assert too_few["cmax_valid"] is False
    assert too_few["cmax_invalid_reason"] == "二阶差分至少需要3个有效扫描点"
    assert too_few["cmax_result"] == {
        "cmax_valid": False,
        "cmax_method": "mean_minimum_second_difference",
        "cmax_invalid_reason": "二阶差分至少需要3个有效扫描点",
    }


@pytest.mark.parametrize(
    "field, bad_value",
    [("gpol_v", 3.4), ("gpol_v", -0.1), ("mean_dn", -1), ("mean_dn", 65536), ("integration_us", 0)],
)
def test_cmax_rejects_out_of_range_measurements(field: str, bad_value: float) -> None:
    points = _cmax_points([(1000, 1000.0), (3000, 2500.0), (5000, 3900.0), (7000, 5100.0)])
    points[1][field] = bad_value
    result = CMAX.run(None, {}, {"points": points})
    assert result["cmax_valid"] is False
    assert result["cmax_invalid_reason"] == "扫描数据含无效积分时间、图像均值或GPOL"


def test_cmax_filters_other_frame_rates_before_indexing() -> None:
    base = _cmax_points([(1000, 1000.0), (3000, 2500.0), (5000, 3900.0), (7000, 5100.0), (9000, 6000.0)])
    foreign = [dict(point, frame_rate_hz=20) for point in base[:2]]
    mixed = foreign + base  # 前 2 点是 20 Hz 扫描，必须被 50 Hz 口径跳过
    result = CMAX.run(None, {}, {"points": mixed, "frame_rate_hz": 50})

    assert result["cmax_valid"] is True
    # 选点必须是同一个实测点，序号是它在原始数组中的 1 基下标（被跳过的 20 Hz 点也计数）
    expected = CMAX.run(None, {}, {"points": base})
    assert expected["cmax_turning_point"] == 5
    assert result["cmax_turning_point"] == expected["cmax_turning_point"] + 2
    assert result["cmax_turning_integration_us"] == expected["cmax_turning_integration_us"]
    assert result["cmax_second_difference_dn"] == expected["cmax_second_difference_dn"]
    # 20 Hz 口径下只剩 2 个有效点，必须如实判无效而不是误用 50 Hz 的点
    twenty = CMAX.run(None, {}, {"points": mixed, "frame_rate_hz": 20})
    assert twenty["cmax_valid"] is False
    assert twenty["cmax_invalid_reason"] == "二阶差分至少需要3个有效扫描点"


# ======================================================================= gpol3_select
def test_gpol3_selects_the_leading_edge_of_the_main_drop() -> None:
    points = _gpol_s_curve()
    result = GPOL3.run(None, {"gpol_points": points}, {})

    assert result["gpol3_valid"] is True
    assert result["gpol3_method"] == "smoothed_main_drop_slope_10_percent"
    assert result["gpol3_v"] == 1.55
    assert result["gpol3_point_index"] == 12
    assert result["gpol3_mean_dn"] == 29572.328
    assert result["gpol3_steepest_slope_dn_per_v"] == pytest.approx(-52953.07599999996)
    assert result["gpol3_threshold_slope_dn_per_v"] == pytest.approx(-5295.3075999999965)
    assert result["gpol3_invalid_reason"] == ""
    # 阈值斜率恒为最陡斜率的 10%，选点电压/均值必须是该实测点的原始值
    assert result["gpol3_threshold_slope_dn_per_v"] == pytest.approx(
        result["gpol3_steepest_slope_dn_per_v"] * 0.10
    )
    chosen = points[result["gpol3_point_index"] - 1]
    assert (chosen["gpol_v"], chosen["mean_dn"]) == (result["gpol3_v"], result["gpol3_mean_dn"])
    assert result["gpol3_result"]["gpol3_point_index"] == 12


def test_gpol3_rejects_a_curve_without_a_plateau() -> None:
    # 一路线性下跌到最后一个点：右端没有平台
    ramp = [
        {"gpol_v": round(1.0 + 0.1 * index, 2), "mean_dn": 30000.0 - 900.0 * index, "rms_mean_dn": 5.0}
        for index in range(20)
    ]
    result = GPOL3.run(None, {}, {"points": ramp})
    assert result["gpol3_valid"] is False
    assert result["gpol3_invalid_reason"] == "GPOL曲线缺少明显的主下降段或两端平台"
    assert result["gpol3_result"]["gpol3_valid"] is False


def test_gpol3_rejects_non_uniform_too_few_and_out_of_order_points() -> None:
    points = _gpol_s_curve()
    non_uniform = [dict(point) for point in points]
    non_uniform[5]["gpol_v"] = round(non_uniform[5]["gpol_v"] + 0.02, 3)
    assert GPOL3.run(None, {}, {"points": non_uniform})["gpol3_invalid_reason"] == "GPOL扫描间隔不均匀"

    assert GPOL3.run(None, {}, {"points": points[:11]})["gpol3_invalid_reason"] == (
        "GPOL扫描点不足，无法识别完整下降段"
    )

    out_of_order = [dict(point) for point in points]
    out_of_order[4]["gpol_v"] = 1.05
    assert GPOL3.run(None, {}, {"points": out_of_order})["gpol3_invalid_reason"] == (
        "GPOL曲线含无效数据或电压未严格递增"
    )

    bad_value = [dict(point) for point in points]
    bad_value[2]["mean_dn"] = 70000
    assert GPOL3.run(None, {}, {"points": bad_value})["gpol3_invalid_reason"] == (
        "GPOL曲线含无效数据或电压未严格递增"
    )


def test_gpol3_reads_scan_points_when_no_gpol_list_is_given() -> None:
    points = _gpol_s_curve()
    from_scan_points = GPOL3.run(None, {"scan_points": points}, {})
    from_gpol_points = GPOL3.run(None, {"gpol_points": points, "scan_points": []}, {})
    assert from_scan_points["gpol3_v"] == from_gpol_points["gpol3_v"] == 1.55


def test_selection_scripts_raise_the_exact_reason_when_fail_on_invalid_is_set() -> None:
    """P1-6: ``fail_on_invalid`` 默认软返回，显式开启时抛原因，让流程 FAILED。"""
    flat_gpol = [{"gpol_v": round(1.0 + 0.15 * index, 2), "mean_dn": 3200.0} for index in range(14)]
    non_uniform_cmax = _cmax_points([(1000, 1000.0), (3000, 2500.0), (6000, 3900.0)])

    # 默认：结构化软返回（离线向量核对用）
    assert GPOL3.run(None, {}, {"points": flat_gpol})["gpol3_valid"] is False
    assert CMAX.run(None, {}, {"points": non_uniform_cmax})["cmax_valid"] is False

    with pytest.raises(RuntimeError, match="GPOL曲线缺少明显的主下降段或两端平台"):
        GPOL3.run(None, {}, {"points": flat_gpol, "fail_on_invalid": True})
    with pytest.raises(RuntimeError, match="二阶差分要求积分时间等间隔"):
        CMAX.run(None, {}, {"points": non_uniform_cmax, "fail_on_invalid": True})

    # 字符串 "false" / 0 不得被当成 True
    assert GPOL3.run(None, {}, {"points": flat_gpol, "fail_on_invalid": "false"})["gpol3_valid"] is False
    assert CMAX.run(None, {}, {"points": non_uniform_cmax, "fail_on_invalid": 0})["cmax_valid"] is False
    # 有效选点时 fail_on_invalid 不得误报
    valid = GPOL3.run(None, {}, {"points": _gpol_s_curve(), "fail_on_invalid": True})
    assert valid["gpol3_valid"] is True and valid["gpol3_v"] == 1.55


# ======================================================================= save_tiff
def test_tiff_header_is_a_valid_uncompressed_single_page_float32(tmp_path: Path) -> None:
    # 默认就是 float32（不传 mean_dtype）：全精度、0.0 DN 损失
    mean = np.array([[0.0, 1.5], [65535.0, 1234.25]], dtype="float32")
    result = _write_tiffs(tmp_path, mean, mean / 2.0)

    assert result["saved_ok"] is True
    assert (result["width"], result["height"]) == (2, 2)
    assert result["mean_sample_format"] == 3 and result["rms_sample_format"] == 3

    mean_path = Path(result["mean_tiff_path"])
    assert mean_path.name == "fpa_mean.tiff" and mean_path.is_file()
    data, tags = _read_tiff(mean_path)

    assert tags[256] == (4, 1, 2)   # ImageWidth
    assert tags[257] == (4, 1, 2)   # ImageLength
    assert tags[258] == (3, 1, 32)  # BitsPerSample
    assert tags[259] == (3, 1, 1)   # Compression = none
    assert tags[262] == (3, 1, 1)   # Photometric = BlackIsZero
    assert tags[277] == (3, 1, 1)   # SamplesPerPixel
    assert tags[278] == (4, 1, 2)   # RowsPerStrip
    assert tags[279] == (4, 1, 16)  # StripByteCounts = 2*2*4
    assert tags[282] == (5, 1, 170)  # XResolution RATIONAL offset
    assert tags[283] == (5, 1, 178)  # YResolution RATIONAL offset
    assert tags[296] == (3, 1, 2)    # ResolutionUnit = inch
    assert tags[339] == (3, 1, 3)    # SampleFormat = IEEE float
    assert len(data) == tags[273][2] + tags[279][2]
    assert np.array_equal(_tiff_pixels(data, tags, "<f4", (2, 2)), mean)


def test_tiff_default_float32_preserves_sub_dn_precision(tmp_path: Path) -> None:
    """P1-7: 默认均值图必须是 float32，``2.25`` 回读仍是 ``2.25``（0.0 DN 误差）。"""
    mean = np.array([[2.25, 1234.75], [0.125, 65534.5]], dtype="float32")
    result = _write_tiffs(tmp_path, mean, mean)
    assert result["mean_sample_format"] == 3
    data, tags = _read_tiff(Path(result["mean_tiff_path"]))
    assert tags[258] == (3, 1, 32) and tags[339] == (3, 1, 3)
    pixels = _tiff_pixels(data, tags, "<f4", (2, 2))
    assert np.array_equal(pixels, mean)
    assert float(pixels[0, 0]) == 2.25 and float(pixels[1, 0]) == 0.125
    # 量化是显式 opt-in：同一图像请求 uint16 时才舍入到整数 DN
    quantized = _write_tiffs(tmp_path, mean, mean, mean_dtype="uint16", prefix="quant")
    assert quantized["mean_sample_format"] == 1
    q_data, q_tags = _read_tiff(Path(quantized["mean_tiff_path"]))
    assert _tiff_pixels(q_data, q_tags, "<u2", (2, 2)).tolist() == [[2, 1235], [0, 65534]]


def test_tiff_uint16_mean_is_bit_exact_and_rms_stays_float32(tmp_path: Path) -> None:
    mean = np.array([[100, 2000], [30000, 65535]], dtype="uint16")
    rms = np.array([[0.5, 1.75], [12.25, 40.125]], dtype="float32")
    result = _write_tiffs(tmp_path, mean, rms, mean_dtype="uint16")

    assert result["mean_sample_format"] == 1 and result["rms_sample_format"] == 3
    mean_data, mean_tags = _read_tiff(Path(result["mean_tiff_path"]))
    rms_data, rms_tags = _read_tiff(Path(result["rms_tiff_path"]))

    assert mean_tags[258] == (3, 1, 16)
    assert mean_tags[339] == (3, 1, 1)  # SampleFormat = unsigned int
    assert mean_tags[279] == (4, 1, 8)
    assert np.array_equal(_tiff_pixels(mean_data, mean_tags, "<u2", (2, 2)), mean)

    assert rms_tags[258] == (3, 1, 32)
    assert rms_tags[339] == (3, 1, 3)
    assert np.array_equal(_tiff_pixels(rms_data, rms_tags, "<f4", (2, 2)), rms)


def test_tiff_uint16_clamps_and_rounds_non_integer_values(tmp_path: Path) -> None:
    mean = np.array([[70000.0, -5.0], [float("nan"), 10.4]], dtype="float32")
    result = _write_tiffs(tmp_path, mean, mean, mean_dtype="uint16")
    data, tags = _read_tiff(Path(result["mean_tiff_path"]))
    pixels = _tiff_pixels(data, tags, "<u2", (2, 2))
    assert pixels.tolist() == [[65535, 0], [0, 10]]


@pytest.mark.parametrize("output_dir", ["../escape", "output/../../escape"])
def test_tiff_rejects_output_dir_escape(tmp_path: Path, output_dir: str) -> None:
    mean = np.zeros((2, 2), dtype="uint16")
    with pytest.raises(ValueError):
        SAVE_TIFF.run(
            None,
            {"mean_image": mean, "rms_image": mean},
            {"base_dir": str(tmp_path), "output_dir": output_dir},
        )
    # 绝对路径落在 base_dir 之外同样必须被拒绝
    with pytest.raises(ValueError):
        SAVE_TIFF.run(
            None,
            {"mean_image": mean, "rms_image": mean},
            {"base_dir": str(tmp_path), "output_dir": str(tmp_path.parent / "escape")},
        )
    assert not (tmp_path.parent / "escape").exists()


def test_tiff_rejects_path_separator_prefix(tmp_path: Path) -> None:
    mean = np.zeros((2, 2), dtype="uint16")
    with pytest.raises(ValueError):
        _write_tiffs(tmp_path, mean, mean, prefix="../evil")
    assert not (tmp_path / "evil_mean.tiff").exists()


def test_tiff_requires_2d_images(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _write_tiffs(tmp_path, np.zeros((4,), dtype="uint16"), np.zeros((4,), dtype="uint16"))
    with pytest.raises(ValueError):
        SAVE_TIFF.run(None, {"rms_image": np.zeros((2, 2))}, {"base_dir": str(tmp_path)})


def test_relative_output_dir_follows_the_project_dir_not_the_launch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-3: 相对 ``output_dir`` 解析到工程目录（``<project>/scripts`` 的上一级），不是 ``cwd``。"""
    project_root = tmp_path / "copied_project"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir()
    save_tiff = _load_script_copy("save_tiff", project_root)
    export_html = _load_script_copy("export_html_report", project_root)
    mean = np.full((2, 2), 2.25, dtype="float32")

    monkeypatch.chdir(launch_dir)

    # 默认：归档到 <project>/output/run_YYYYMMDD_HHMMSS/（时间戳子目录，永不覆盖历史）
    tiff = save_tiff.run(None, {"mean_image": mean, "rms_image": mean}, {"prefix": "fpa"})
    run_dir = Path(tiff["run_output_dir"]).resolve()
    assert run_dir.parent == (project_root / "output").resolve()
    assert run_dir.name.startswith("run_")
    assert Path(tiff["mean_tiff_path"]).resolve() == (run_dir / "fpa_mean.tiff")
    assert Path(tiff["mean_tiff_path"]).is_file()

    # 平铺模式（显式关闭时间戳）仍然写 <project>/output/，向后兼容
    flat = save_tiff.run(
        None, {"mean_image": mean, "rms_image": mean}, {"prefix": "flat", "timestamp_subdir": False}
    )
    assert Path(flat["mean_tiff_path"]).resolve() == (project_root / "output" / "flat_mean.tiff")
    assert Path(flat["run_output_dir"]).resolve() == (project_root / "output").resolve()

    report = export_html.run(None, {}, {"prefix": "fpa"})
    assert Path(report["html_report_path"]).resolve() == (
        Path(report["run_output_dir"]).resolve() / "fpa_report.html"
    )
    assert Path(report["html_report_path"]).is_file()
    assert not (launch_dir / "output").exists(), "产物不得散落到启动目录"

    # 显式 base_dir 优先于 __file__ 推断（runner 里的 `${base_dir}` 口径）
    explicit = tmp_path / "explicit_root"
    explicit_tiff = SAVE_TIFF.run(
        None,
        {"mean_image": mean, "rms_image": mean},
        {"base_dir": str(explicit), "prefix": "explicit"},
    )
    explicit_run = Path(explicit_tiff["run_output_dir"]).resolve()
    assert explicit_run.parent == (explicit / "output").resolve() and explicit_run.name.startswith("run_")
    assert Path(explicit_tiff["mean_tiff_path"]).resolve() == (explicit_run / "explicit_mean.tiff")
    explicit_report = EXPORT_HTML.run(
        None, {}, {"base_dir": str(explicit), "output_dir": "report", "prefix": "explicit"}
    )
    explicit_report_dir = Path(explicit_report["run_output_dir"]).resolve()
    assert explicit_report_dir.parent == (explicit / "report").resolve()
    assert Path(explicit_report["html_report_path"]).resolve() == (explicit_report_dir / "explicit_report.html")
    assert not (launch_dir / "output").exists()

    # 逃逸仍必须被拒绝（base_dir 也救不了 ../）
    with pytest.raises(ValueError):
        save_tiff.run(
            None,
            {"mean_image": mean, "rms_image": mean},
            {"base_dir": str(project_root), "output_dir": "../escape"},
        )
    with pytest.raises(ValueError):
        export_html.run(None, {}, {"base_dir": str(project_root), "output_dir": "../escape"})
    assert not (project_root.parent / "escape").exists()


# ======================================================================= export_html_report
def test_html_report_is_offline_self_contained_and_carries_the_kpis(tmp_path: Path) -> None:
    scan_points = _cmax_points(
        [(2000, 1000.0), (4000, 2500.0), (6000, 3900.0), (8000, 5100.0), (10000, 6000.0)]
    )
    gpol_points = _gpol_s_curve()
    cmax = CMAX.run(None, {}, {"points": scan_points})
    gpol3 = GPOL3.run(None, {"gpol_points": gpol_points}, {})

    result = _write_report(
        tmp_path,
        scan_points=scan_points,
        gpol_points=gpol_points,
        cmax_result=cmax["cmax_result"],
        gpol3_result=gpol3["gpol3_result"],
        half_well_dn=cmax["half_well_dn"],
        tint_half_well_us=cmax["tint_half_well_us"],
        recommended_hz=cmax["recommended_hz"],
        mean_dn=4321.5,
        rms_mean_dn=17.25,
        img_over_count=3,
        rms_over_count=0,
    )

    assert result["report_ok"] is True
    html_path = Path(result["html_report_path"])
    info_path = Path(result["info_json_path"])
    assert html_path.name == "fpa_report.html" and html_path.is_file()
    assert info_path.name == "fpa_test_information.jsonc" and info_path.is_file()
    assert html_path.parent == info_path.parent
    assert html_path.parent.parent == (tmp_path / "output").resolve()
    assert html_path.parent.name.startswith("run_")

    text = html_path.read_text(encoding="utf-8")
    assert text.startswith("<!DOCTYPE html>")
    assert "http://" not in text and "https://" not in text, "离线报告不允许任何外链"
    assert "<script" not in text.lower(), "离线报告不允许任何脚本"
    assert "<svg" in text and "<polyline" in text and "<circle" in text
    assert text.count("<svg") == 2, "Cmax 与 GPOL3 各一条内嵌 SVG 曲线"
    assert "Cmax 积分时间" in text and "10000" in text
    assert "GPOL3 电压" in text and "1.55" in text
    assert "半阱目标" in text and "3500" in text
    assert "推荐帧频" in text and "50" in text
    assert "ws1000-fpa-production-v2" in text

    information = json.loads(_strip_jsonc(info_path.read_text(encoding="utf-8")))
    assert information["report"]["offline"] is True
    assert information["kpi"]["cmax_turning_integration_us"] == 10000.0
    assert information["kpi"]["gpol3_v"] == 1.55
    assert len(information["scan_points"]) == 5
    assert len(information["gpol_points"]) == 41


def test_html_report_survives_missing_scans(tmp_path: Path) -> None:
    result = _write_report(tmp_path)
    text = Path(result["html_report_path"]).read_text(encoding="utf-8")
    assert result["report_ok"] is True
    assert text.count("暂无扫描数据") == 3  # GPOL / Cmax / PTC 三条曲线都给出空数据提示而不是崩溃
    information = json.loads(_strip_jsonc(Path(result["info_json_path"]).read_text(encoding="utf-8")))
    assert information["scan_points"] == [] and information["gpol_points"] == []


@pytest.mark.parametrize("output_dir", ["../escape", "out/../../../escape"])
def test_html_report_rejects_output_dir_escape(tmp_path: Path, output_dir: str) -> None:
    with pytest.raises(ValueError):
        EXPORT_HTML.run(None, {}, {"base_dir": str(tmp_path), "output_dir": output_dir})
    assert not (tmp_path.parent / "escape").exists()


# ======================================================================= engine end-to-end
def test_engine_scan_cmax_accumulates_nine_points_and_selects_the_knee() -> None:
    project = load_project(EXAMPLE)
    session = _session()
    report, ctx = _run_flow(project, session, "flow_scan_cmax", _initial_vars(project, session))

    assert report.state == RunnerState.COMPLETED, report.error
    points = ctx.vars["scan_points"]
    assert len(points) == 9
    assert [point["integration_us"] for point in points] == CMA_TINTS
    assert {point["frame_rate_hz"] for point in points} == {50}
    assert {point["gpol_v"] for point in points} == {2.75}
    assert all(math.isfinite(point["mean_dn"]) for point in points)

    # 循环内累加 9 次，最后才调用 cmax_knee.py
    assert [item.node_id for item in report.trace].count("n_v2_cmax_append") == 9
    assert report.trace[-1].node_id == "n_v2_cmax_knee"
    assert report.trace[-1].status == "COMPLETED"

    assert ctx.vars["cmax_valid"] is True
    assert ctx.vars["cmax_turning_point"] == 3
    assert ctx.vars["cmax_turning_integration_us"] == 5000.0
    assert ctx.vars["recommended_hz"] == 50.0
    assert ctx.vars["cmax_method"] == "mean_minimum_second_difference"
    assert ctx.vars["scan_count"] == 9
    # 每点派生 PTC 纵轴（RMS²），供 PTC 曲线/报告直接消费
    assert all(point["rms2_dn2"] is not None for point in points)
    # 循环内产出最新一批的均值/RMS 图，供第 3 页导出按钮复用
    assert isinstance(ctx.vars["mean_image"], np.ndarray)
    assert isinstance(ctx.vars["rms_image"], np.ndarray)


def test_engine_scan_gpol3_keeps_the_curve_and_reason_when_selection_is_invalid() -> None:
    """选点拒判时**保留完整曲线**并把原因写进会话变量（Track B：大范围不丢曲线）。"""
    project = load_project(EXAMPLE)
    session = _session()
    report, ctx = _run_flow(project, session, "flow_scan_gpol3", _initial_vars(project, session))

    # 仿真采集不建模 GPOL 响应 => 曲线无跨度；fail_on_invalid=false ⇒ 流程正常收尾
    assert report.state == RunnerState.COMPLETED, report.error
    assert report.error == ""
    points = ctx.vars["gpol_points"]
    assert len(points) == 16 >= 12
    assert [point["gpol_v"] for point in points] == GPOL_VOLTS
    assert all(math.isfinite(point["mean_dn"]) for point in points)
    assert [item.node_id for item in report.trace].count("n_v2_gpol_append") == 16
    assert report.trace[-1].node_id == "n_v2_gpol_select"
    assert report.trace[-1].status == "COMPLETED"
    # 拒判原因必须落在会话变量里（报告/JSONC 直接引用）
    assert ctx.vars["gpol3_valid"] is False
    assert ctx.vars["gpol3_invalid_reason"] == "GPOL曲线缺少明显的主下降段或两端平台"
    assert ctx.vars["gpol3_result"]["gpol3_valid"] is False
    # 5%–95% 分位带随点落盘（每个点都有三列）
    for point in points:
        assert point["p05_dn"] is not None and point["p95_dn"] is not None
        assert point["p05_dn"] <= point["median_dn"] <= point["p95_dn"]
    assert ctx.vars["scan_count"] == 16


    # 大范围 1.0–3.0 V / 0.05 V（41 点，双台阶形状）同样保留曲线 + 原因
    wide_session = _session()
    wide_report, wide_ctx = _run_flow(
        project,
        wide_session,
        "flow_scan_gpol3",
        _initial_vars(project, wide_session, {"gpol_start_v": 1.0, "gpol_stop_v": 3.0, "gpol_step_v": 0.05}),
    )
    assert wide_report.state == RunnerState.COMPLETED, wide_report.error
    wide_points = wide_ctx.vars["gpol_points"]
    assert len(wide_points) == 41
    assert wide_ctx.vars["gpol3_valid"] is False
    assert wide_ctx.vars["gpol3_invalid_reason"]
    assert all(point["p05_dn"] is not None for point in wide_points), "大范围扫描不得丢分位带"


def test_runner_window_keeps_the_gpol_curve_and_shows_the_rejection_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """运行器侧：选点拒判不再中断流程，但原因必须可见（变量 + 日志），曲线保留。"""
    monkeypatch.chdir(tmp_path)  # 任何相对输出都落在临时目录，不污染仓库
    app = _app()
    window = WsRunnerWindow(load_project(EXAMPLE), simulation=True)
    try:
        window.show()
        app.processEvents()
        window.tab_widget.set_current_index(1)  # 停在 Tab2，曲线才会立即渲染
        app.processEvents()
        window.run_flow("flow_scan_gpol3")
        assert window.wait_for_idle(120000), "GPOL 扫描流程未在超时内结束"

        report = window.last_report
        assert report is not None
        assert report.state == RunnerState.COMPLETED, report.error
        assert report.vars["gpol3_valid"] is False
        assert report.vars["gpol3_invalid_reason"] == "GPOL曲线缺少明显的主下降段或两端平台"

        status = window.status_label.text()
        assert "完成" in status

        # 曲线仍在：GPOL 曲线拿到 16 个点（X=电压，Y=均值），分位带字段同点携带
        window._poll_live_values()
        app.processEvents()
        points = window.session.runtime_vars["gpol_points"]
        assert len(points) == 16
        assert all(point["p05_dn"] is not None for point in points)
        records = {record.spec.id: record for record in window.bound_widgets}
        canvas = records["w_v2_plot_gpol3"].widget
        legends = canvas.getAllCurves(just_legend=True)
        assert legends, "拒判后 GPOL 曲线不得为空"
        xs, ys = canvas.getCurve(legends[0]).getData()
        assert len(xs) == len(ys) == 16

        # 拒判原因仍然写进未绑定的日志面板（操作员可见）
        logs = [
            record.widget.toPlainText()
            for record in window.bound_widgets
            if record.spec.kind == "log" and hasattr(record.widget, "toPlainText")
        ]
        assert any("完成：" in text for text in logs)
    finally:
        window.close()
        app.processEvents()


def test_engine_cross_button_handoff_feeds_tiff_and_html_exports(tmp_path: Path, monkeypatch) -> None:
    import shutil

    proj_copy = tmp_path / "proj"
    shutil.copytree(EXAMPLE, proj_copy)
    launch_cwd = tmp_path / "launch_cwd"
    launch_cwd.mkdir()
    monkeypatch.chdir(launch_cwd)  # 从另一启动目录运行，产物必须仍落在工程目录内，绝不随 cwd 漂移
    project = load_project(proj_copy)
    session = _session()

    scan_report, _ctx = _run_flow(project, session, "flow_scan_cmax", _initial_vars(project, session))
    assert scan_report.state == RunnerState.COMPLETED, scan_report.error
    # 跨按钮交接的真实载体：trace 输出已回写到 session.runtime_vars
    assert len(session.runtime_vars["scan_points"]) == 9
    assert session.runtime_vars["cmax_valid"] is True
    assert isinstance(session.runtime_vars["mean_image"], np.ndarray)

    tiff_report, tiff_ctx = _run_flow(project, session, "flow_export_tiff", _initial_vars(project, session))
    assert tiff_report.state == RunnerState.COMPLETED, tiff_report.error
    assert tiff_ctx.vars["saved_ok"] is True
    mean_path = Path(tiff_ctx.vars["mean_tiff_path"])
    rms_path = Path(tiff_ctx.vars["rms_tiff_path"])
    assert mean_path.is_file() and rms_path.is_file()
    # Track 3：默认归档到 run_YYYYMMDD_HHMMSS 子目录，仍严格位于工程 output/ 内
    tiff_run_dir = Path(tiff_ctx.vars["run_output_dir"])
    assert tiff_run_dir.name.startswith("run_")
    assert tiff_run_dir.resolve().parent == (proj_copy / "output").resolve()
    assert mean_path.resolve().parent == rms_path.resolve().parent == tiff_run_dir.resolve()
    assert not (launch_cwd / "output").exists(), "Runner 导出目录不得随启动 cwd 漂移"
    assert mean_path.name == "ws1000_fpa_mean.tiff"
    mean_data, mean_tags = _read_tiff(mean_path)
    # P1-7: 流程默认导出 float32 均值图，且像素级与运行时会话图像完全一致（0.0 DN 误差）
    assert mean_tags[339] == (3, 1, 3) and mean_tags[258] == (3, 1, 32)
    assert mean_tags[256] == (4, 1, tiff_ctx.vars["width"])
    assert mean_tags[257] == (4, 1, tiff_ctx.vars["height"])
    exported = _tiff_pixels(mean_data, mean_tags, "<f4", (
        int(tiff_ctx.vars["height"]),
        int(tiff_ctx.vars["width"]),
    ))
    runtime_image = np.asarray(session.runtime_vars["mean_image"], dtype="float32")
    assert np.array_equal(exported, runtime_image), "均值 TIFF 必须无损保留 float32 原始值"
    fractional = np.abs(runtime_image - np.rint(runtime_image))
    assert float(fractional.max()) > 0.0, "仿真均值本身含小数，uint16 默认会造成量化误差"
    assert _read_tiff(rms_path)[1][339] == (3, 1, 3)  # RMS 图 float32

    html_report, html_ctx = _run_flow(project, session, "flow_export_html", _initial_vars(project, session))
    assert html_report.state == RunnerState.COMPLETED, html_report.error
    assert html_ctx.vars["report_ok"] is True
    html_path = Path(html_ctx.vars["html_report_path"])
    info_path = Path(html_ctx.vars["info_json_path"])
    # TIFF 与 HTML 必须落在**同一个**时间戳目录（同一次实验成组归档）
    assert Path(html_ctx.vars["run_output_dir"]).resolve() == tiff_run_dir.resolve()
    assert html_path.resolve().parent == info_path.resolve().parent == tiff_run_dir.resolve()
    assert not (launch_cwd / "output").exists(), "HTML 报告导出不得随启动 cwd 漂移"
    text = html_path.read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text
    assert "Cmax 积分时间" in text
    # 报告读到的正是前两个按钮留下的扫描结果
    information = json.loads(
        _strip_jsonc(Path(html_ctx.vars["info_json_path"]).read_text(encoding="utf-8"))
    )
    assert len(information["scan_points"]) == 9
    assert information["kpi"]["cmax_turning_integration_us"] == 5000.0


def test_load_snapshot_run_anchors_exports_to_the_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``load_snapshot(dir)`` + ``RunnerEngine()``（不传 ``project_dir``）也必须锚定工程目录。

    覆盖任何“先快照、再随手建引擎”的调用方（CI、自定义脚本、旧的 headless 包装器）：
    ``RunSnapshot.root_dir`` 会作为脚本 ``__file__`` / ``$project_dir`` 的回退根目录，
    因此相对 ``output_dir`` 永远不会解析到外部启动目录。
    """
    proj_copy = _copy_example_project(tmp_path / "proj")
    launch_cwd = tmp_path / "launch_cwd"
    launch_cwd.mkdir()
    monkeypatch.chdir(launch_cwd)

    project = load_project(proj_copy)
    parameters = {parameter.name: parameter.default for parameter in project.parameters}
    image = np.full((4, 6), 2.25, dtype="float32")
    session = _session()
    ctx = RunContext(initial_vars={**parameters, "mean_image": image, "rms_image": image})
    engine = RunnerEngine(registry=create_runner_registry(), handlers=session.handlers())
    assert engine.project_dir is None, "本用例必须验证 root_dir 回退，而不是显式 project_dir"

    report = engine.run(load_snapshot(proj_copy), flow_id="flow_export_tiff", ctx=ctx)

    assert report.state == RunnerState.COMPLETED, report.error
    mean_path = Path(ctx.vars["mean_tiff_path"]).resolve()
    rms_path = Path(ctx.vars["rms_tiff_path"]).resolve()
    assert mean_path.is_relative_to((proj_copy / "output").resolve())
    assert rms_path.is_relative_to((proj_copy / "output").resolve())
    assert mean_path.is_file() and rms_path.is_file()
    assert not (launch_cwd / "output").exists(), "快照执行不得把产物写到启动目录"
    # float32 默认位深不因锚定修复而变化
    assert _read_tiff(mean_path)[1][339] == (3, 1, 3)


def test_runner_window_project_dir_argument_anchors_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``WsRunnerWindow(project, project_dir=...)`` 记录工程目录，并让导出落盘到工程内。

    对应用户路径 ``python -m ir_test_runner --gui <project-dir>``：构造期就要把工程目录
    传给窗口（进而传给 ``RunnerEngine(project_dir=...)``），不能等到“工程选择…”才生效。
    """
    proj_copy = _copy_example_project(tmp_path / "proj")
    launch_cwd = tmp_path / "launch_cwd"
    launch_cwd.mkdir()
    monkeypatch.chdir(launch_cwd)

    app = _app()
    project = load_project(proj_copy)
    window = WsRunnerWindow(project, simulation=True, project_dir=proj_copy)
    try:
        assert window.project_dir is not None
        assert Path(window.project_dir) == proj_copy.resolve()
        window.show()
        app.processEvents()

        image = np.full((4, 6), 3.5, dtype="float32")
        window.session.runtime_vars["mean_image"] = image
        window.session.runtime_vars["rms_image"] = image
        window.run_flow("flow_export_tiff")
        assert window.wait_for_idle(120000), "导出流程未在超时内结束"
        report = window.last_report
        assert report is not None and report.state == RunnerState.COMPLETED, report.error

        mean_path = Path(report.vars["mean_tiff_path"]).resolve()
        assert mean_path.is_relative_to((proj_copy / "output").resolve())
        assert mean_path.is_file()
        assert not (launch_cwd / "output").exists(), "直启 Runner 的导出不得落在启动目录"
    finally:
        window.close()
        app.processEvents()


def test_engine_conditional_gate_auto_bypasses_when_rms_is_clean() -> None:
    project = load_project(EXAMPLE)
    session = _session()
    report, ctx = _run_flow(
        project, session, "flow_room_conditional_gate", _initial_vars(project, session)
    )

    assert report.state == RunnerState.COMPLETED, report.error
    assert ctx.vars["rms_over_count"] == 0
    assert ctx.vars["decision"] == "auto_bypass"
    assert ctx.vars["triggered"] is False
    assert ctx.vars["passed"] is True
    assert ctx.vars["attempts"] == 1
    assert report.trace[-1].node_id == "n_v2_room_gate"
    assert report.trace[-1].status == "COMPLETED"
    # 三个判定子节点都真的跑过（不是靠 only_when 跳过），门节点最后才写入自己的 trace
    child_ids = [item.node_id for item in report.trace[:-1]]
    assert child_ids == ["n_v2_room_acquire", "n_v2_room_stats", "n_v2_room_dmm_diode"]


def test_engine_conditional_gate_waits_when_rms_is_over() -> None:
    project = load_project(EXAMPLE)
    session = _session()
    initial = _initial_vars(project, session, {"rms_max": 1})  # 仿真 RMS ~12 DN 全部超标
    ctx = RunContext(initial_vars=initial)
    engine = RunnerEngine(registry=create_runner_registry(), handlers=session.handlers())
    box: dict[str, object] = {}

    def target() -> None:
        box["report"] = engine.run(project, flow_id="flow_room_conditional_gate", ctx=ctx)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    try:
        _wait_until(
            lambda: ctx.manual_gate.state().active,
            message="RMS 超标时条件人工判定门必须阻塞等待",
        )
        assert ctx.manual_gate.state().node_id == "n_v2_room_gate"
        assert ctx.manual_gate.submit("fail") is True
    finally:
        worker.join(30)
    assert not worker.is_alive(), "人工判定后流程未结束"

    report = box["report"]
    assert report.state == RunnerState.FAILED
    assert report.vars["triggered"] is True
    assert report.vars["decision"] == "fail"
    assert report.vars["passed"] is False


def test_engine_rejects_an_unknown_flow_id() -> None:
    project = load_project(EXAMPLE)
    session = _session()
    report, _ctx = _run_flow(project, session, "flow_not_here", _initial_vars(project, session))
    assert report.state == RunnerState.FAILED


# ======================================================================= declarative project
def test_project_validates_with_zero_errors_and_zero_warnings() -> None:
    validated = validate_ws_project(EXAMPLE)
    assert validated["ok"] is True
    assert validated["errors"] == []
    assert validated["warnings"] == []
    summary = validated["summary"]
    assert (summary["pages"], summary["flows"], summary["scripts"]) == (4, 15, 6)
    assert summary["widgets"] >= 40
    assert summary["subflows"] == 0


def test_three_tab_titles_and_the_1008px_grid() -> None:
    report = inspect_ws_project(EXAMPLE)
    assert [page["title"] for page in report["pages"]] == list(TAB_TITLES)

    for page in report["pages"]:
        rects = [(w["id"], w["x"], w["y"], w["w"], w["h"]) for w in page["widgets"]]
        assert min(x for _, x, _, _, _ in rects) == GRID_LEFT, page["id"]
        expected_right = 1536 if page["id"] == "page_v2_scan" else GRID_RIGHT
        assert max(x + w for _, x, _, w, _ in rects) == expected_right, page["id"]
        assert max(y + h for _, _, y, _, h in rects) == GRID_BOTTOM, page["id"]

        for index, (first_id, ax, ay, aw, ah) in enumerate(rects):
            assert aw > 0 and ah > 0, first_id
            for second_id, bx, by, bw, bh in rects[index + 1 :]:
                overlap = min(ax + aw, bx + bw) > max(ax, bx) and min(ay + ah, by + bh) > max(ay, by)
                assert not overlap, (page["id"], first_id, second_id, "控件重叠")

        # The scan page has an independent live-preview column, so vertical row-gap
        # checks apply to the original 1008 px work area only.
        layout_widgets = [
            widget for widget in page["widgets"]
            if page["id"] != "page_v2_scan" or widget["x"] < GRID_RIGHT
        ]
        bands = sorted({(w["y"], w["h"]) for w in layout_widgets})
        for (y, height), (next_y, _next_height) in zip(bands, bands[1:]):
            assert next_y - (y + height) == GRID_ROW_GAP, (page["id"], y, next_y)


def test_tab_one_is_the_automated_scan_and_selection_page() -> None:
    report = inspect_ws_project(EXAMPLE)
    page = report["pages"][1]
    assert page["id"] == "page_v2_scan"
    widgets = {widget["id"]: widget for widget in page["widgets"]}

    live_preview = widgets["w_v2_plot_live_fx3_scan"]
    assert live_preview["kind"] == "plot2d"
    assert live_preview["bind"]["source"] == "live"
    assert live_preview["x"] >= GRID_RIGHT

    assert widgets["w_v2_btn_scan_cmax"]["bind"]["flow_id"] == "flow_scan_cmax"
    assert widgets["w_v2_btn_scan_gpol3"]["bind"]["flow_id"] == "flow_scan_gpol3"
    assert widgets["w_v2_btn_stop"]["props"]["gate_action"] == "cancel"

    kpi_sources = {widget["bind"]["source"] for widget in page["widgets"] if widget["kind"] == "kpi"}
    assert kpi_sources == {
        "cmax_turning_integration_us",
        "tint_half_well_us",
        "gpol3_v",
        "recommended_hz",
        # 固定帧频下自动配对的空白时间（时限与模式控制行）
        "blank_us",
        "gpol_applied_v",
        "applied_integration_us",
        "live_mean_dn",
        "live_p05_dn",
        "live_p95_dn",
    }
    # 时序/模式与区间配置控件的绑定必须齐全
    assert widgets["w_v2_btn_apply_timing"]["bind"]["flow_id"] == "flow_apply_timing"
    assert widgets["w_v2_btn_switch_itr"]["bind"]["flow_id"] == "flow_switch_itr_iwr"
    assert widgets["w_v2_combo_itr_mode"]["bind"]["param_id"] == "prm_itr_mode"
    assert widgets["w_v2_combo_itr_mode"]["props"]["items"] == "0 (IWR/默认),1 (ITR)"
    range_params = {
        widgets[widget_id]["bind"]["param_id"]
        for widget_id in (
            "w_v2_in_gpol_start",
            "w_v2_in_gpol_stop",
            "w_v2_in_gpol_step",
            "w_v2_in_cmax_start",
            "w_v2_in_cmax_stop",
            "w_v2_in_cmax_step",
        )
    }
    assert range_params == {
        "prm_gpol_start_v",
        "prm_gpol_stop_v",
        "prm_gpol_step_v",
        "prm_cmax_start_us",
        "prm_cmax_stop_us",
        "prm_cmax_step_us",
    }
    curves = {widget["bind"]["source"] for widget in page["widgets"] if widget["kind"] == "plot1d"}
    assert curves == {"gpol_points", "scan_points"}
    assert {widget["bind"]["source"] for widget in page["widgets"] if widget["kind"] == "table"} == {
        "scan_points"
    }


def test_tab_one_flows_reset_loop_and_select_in_that_order() -> None:
    report = inspect_ws_project(EXAMPLE)
    flows = {flow["id"]: flow for flow in report["flows"]}

    cmax_nodes = flows["flow_scan_cmax"]["nodes"]
    assert [node["module_id"] for node in cmax_nodes] == [
        "script.python",
        "script.python",
        "detector.set_gpol",
        "flow.loop",
        "script.python",
    ]
    # Track B：积分扫描前必须先把 GPOL 拉回工作点（否则扫完 GPOL 停在关断态，DN 全卡住）
    set_gpol = cmax_nodes[2]
    assert set_gpol["id"] == "n_v2_cmax_set_gpol"
    assert set_gpol["params"]["voltage_v"] == "${cmax_gpol_v}"
    reset = cmax_nodes[0]
    assert reset["params"]["reset"] is True
    assert reset["params"]["list_var"] == "scan_points"
    assert reset["params"]["script_id"] == "scr_append_scan_point"

    # 扫描区间改由 build_sweep_list.py 按参数生成（不再是写死的列表）
    sweep = cmax_nodes[1]
    assert sweep["params"]["script_id"] == "scr_build_sweep_list"
    assert sweep["params"]["kind"] == "integration"
    assert sweep["params"]["start"] == "${cmax_start_us}"
    assert sweep["params"]["stop"] == "${cmax_stop_us}"
    assert sweep["params"]["step"] == "${cmax_step_us}"
    assert sweep["params"]["frame_hz"] == "${cmax_frame_hz}"

    loop = cmax_nodes[3]
    assert loop["params"]["mode"] == "items"
    assert loop["params"]["items"] == "${cmax_sweep_items}"
    assert loop["params"]["var_name"] == "cmax_tint"
    assert [child["module_id"] for child in loop["children"]] == [
        "detector.set_integration_time",
        "capture.acquire_batch",
        "analysis.frame_stats",
        "script.python",
    ]
    assert loop["children"][0]["params"]["integration_us"] == "${cmax_tint}"
    assert loop["children"][-1]["params"]["script_id"] == "scr_append_scan_point"
    assert cmax_nodes[-1]["params"]["script_id"] == "scr_cmax_knee"
    # P1-6: 无效 Cmax 选点必须让按钮流程 FAILED，而不是静默「完成」
    assert cmax_nodes[-1]["params"]["fail_on_invalid"] is True

    gpol_nodes = flows["flow_scan_gpol3"]["nodes"]
    assert gpol_nodes[0]["params"] == {
        "script_id": "scr_append_scan_point",
        "list_var": "gpol_points",
        "reset": True,
        "_output_to_vars": {
            "gpol_points": "gpol_points",
            "scan_count": "scan_count",
            "last_scan_mean_dn": "last_scan_mean_dn",
        },
    }
    gpol_sweep = next(node for node in gpol_nodes if node["id"] == "n_v2_gpol_sweep")
    assert gpol_sweep["params"]["script_id"] == "scr_build_sweep_list"
    assert gpol_sweep["params"]["kind"] == "gpol"
    assert gpol_sweep["params"]["start"] == "${gpol_start_v}"
    assert gpol_sweep["params"]["stop"] == "${gpol_stop_v}"
    assert gpol_sweep["params"]["step"] == "${gpol_step_v}"
    # sweep 必须在 loop 之前（否则 items 变量不存在）
    gpol_ids = [node["id"] for node in gpol_nodes]
    assert gpol_ids.index("n_v2_gpol_sweep") < gpol_ids.index("n_v2_gpol_loop")

    gpol_loop = next(node for node in gpol_nodes if node["module_id"] == "flow.loop")
    assert gpol_loop["params"]["items"] == "${gpol_sweep_items}"
    assert [child["module_id"] for child in gpol_loop["children"]] == [
        "detector.set_gpol",
        "capture.acquire_batch",
        "analysis.frame_stats",
        "script.python",
    ]
    gpol_nodes[-1]["params"]["script_id"] == "scr_gpol3_select"
    # Track B：GPOL 选点改为"软失败"——拒判只记录原因，绝不让流程失败丢掉曲线/分位带
    assert gpol_nodes[-1]["params"]["fail_on_invalid"] is False


def test_tab_one_detector_init_placeholders_resolve_to_declared_parameters() -> None:
    """Tab 1「探测器初始化」的 ``${...}`` 必须能解析到已声明参数。

    历史缺陷：节点写的是 `${gpol_integration_us}` / `${frame_rate_hz}`，而工程参数表里是
    `gpol_tint_us` / `cmax_frame_hz`——变量不存在时运行器会把字面量当成参数值下发，
    `detector.init` 最终静默回落到 5000 μs / 50 Hz，页面参数完全失效。
    """
    manifest = json.loads((EXAMPLE / "project.json").read_text(encoding="utf-8"))
    declared = {parameter["name"] for parameter in manifest["parameters"]}
    flow = next(flow for flow in manifest["flows"] if flow["id"] == "flow_detector_init")

    placeholders: set[str] = set()
    for node in flow["nodes"]:
        for value in (node.get("params") or {}).values():
            if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
                placeholders.add(value[2:-1])
    assert placeholders, "flow_detector_init 应当引用参数化占位符"
    assert placeholders <= declared, f"存在未声明的占位符: {sorted(placeholders - declared)}"

    node = flow["nodes"][0]
    assert node["module_id"] == "detector.init"
    assert node["params"]["integration_us"] == "${gpol_tint_us}"
    assert node["params"]["frame_hz"] == "${cmax_frame_hz}"

    # 运行期确认：占位符已解析成真实数值（而不是字面量字符串）
    project = load_project(EXAMPLE)
    session = _session()
    report, _ctx = _run_flow(
        project, session, "flow_detector_init", _initial_vars(project, session)
    )
    assert report.state == RunnerState.COMPLETED, report.error
    resolved = report.trace[0].params
    assert resolved["integration_us"] == 5000
    assert resolved["frame_hz"] == 50
    assert not any(isinstance(value, str) and value.startswith("${") for value in resolved.values())


def test_tab_two_declares_the_strict_conditional_gate() -> None:
    report = inspect_ws_project(EXAMPLE)
    page = report["pages"][2]
    assert page["id"] == "page_v2_room"
    widgets = {widget["id"]: widget for widget in page["widgets"]}

    assert widgets["w_v2_btn_room_gate"]["bind"]["flow_id"] == "flow_room_conditional_gate"
    gate_actions = {
        widget["id"]: widget["props"]["gate_action"]
        for widget in page["widgets"]
        if "gate_action" in (widget["props"] or {})
    }
    assert gate_actions == {
        "w_v2_btn_room_stop": "cancel",
        "w_v2_gate_pass": "pass",
        "w_v2_gate_retry": "retry",
        "w_v2_gate_skip": "skip",
        "w_v2_gate_fail": "fail",
        "w_v2_gate_pause": "toggle_pause",
    }
    assert {widget["bind"]["source"] for widget in page["widgets"] if widget["kind"] == "plot2d"} == {
        "mean_image",
        "rms_image",
    }
    assert {widget["bind"]["source"] for widget in page["widgets"] if widget["kind"] == "kpi"} == {
        "mean_dn",
        "rms_mean_dn",
        "img_over_count",
        "rms_over_count",
    }

    flow = next(flow for flow in report["flows"] if flow["id"] == "flow_room_conditional_gate")
    gate = flow["nodes"][0]
    assert gate["module_id"] == "flow.manual_gate"
    assert gate["result"] == "self"
    assert gate["params"]["only_when"] == "rms_over_count > 0"
    assert gate["params"]["allow_auto_pass"] is False
    assert gate["params"]["timeout_s"] == "${manual_wait_s}"
    assert [child["module_id"] for child in gate["children"]] == [
        "capture.acquire_batch",
        "analysis.frame_stats",
        "dmm.read",
    ]


def test_tab_three_exports_tiff_and_offline_html() -> None:
    report = inspect_ws_project(EXAMPLE)
    page = report["pages"][3]
    assert page["id"] == "page_v2_report"
    widgets = {widget["id"]: widget for widget in page["widgets"]}

    assert widgets["w_v2_btn_export_tiff"]["bind"]["flow_id"] == "flow_export_tiff"
    assert widgets["w_v2_btn_export_html"]["bind"]["flow_id"] == "flow_export_html"
    assert widgets["w_v2_log_report"]["kind"] == "log"
    table_sources = {
        widget["bind"]["source"] for widget in page["widgets"] if widget["kind"] == "table"
    }
    assert table_sources == {"scan_points", "gpol_points"}

    flows = {flow["id"]: flow for flow in report["flows"]}
    tiff_node = flows["flow_export_tiff"]["nodes"][0]
    assert tiff_node["params"]["script_id"] == "scr_save_tiff"
    assert tiff_node["params"]["output_dir"] == "${output_dir}"
    assert tiff_node["params"]["prefix"] == "${output_prefix}"
    # P1-7: 样板工程必须请求全精度 float32 均值图（uint16 只能显式 opt-in）
    assert tiff_node["params"]["mean_dtype"] == "float32"
    html_node = flows["flow_export_html"]["nodes"][0]
    assert html_node["params"]["script_id"] == "scr_export_html_report"

    # 工程内不含任何本机路径 / 串口号（用正则匹配，避免测试自身出现真实端口号）
    manifest = json.loads((EXAMPLE / "project.json").read_text(encoding="utf-8"))
    text = json.dumps(manifest, ensure_ascii=False)
    sep_class = "[" + chr(92) + chr(92) + "/]"  # 反斜杠或正斜杠，避免源码里出现盘符字面量
    assert re.search("[A-Za-z]:" + sep_class, text) is None, "工程内不得出现本机盘符路径"
    assert re.search("COM[0-9]", text, flags=re.IGNORECASE) is None, "工程内不得出现真实串口号"
    assert "ASRL" not in text, "工程内不得出现真实 VISA 串口地址"


def test_every_script_is_declared_on_disk_and_zero_qt() -> None:
    report = inspect_ws_project(EXAMPLE)
    assert {script["path"] for script in report["scripts"]} == {
        "scripts/append_scan_point.py",
        "scripts/cmax_knee.py",
        "scripts/gpol3_select.py",
        "scripts/save_tiff.py",
        "scripts/export_html_report.py",
        "scripts/build_sweep_list.py",
    }
    for script in report["scripts"]:
        source = (EXAMPLE / script["path"]).read_text(encoding="utf-8")
        assert "PySide6" not in source and "silx" not in source
        assert "ir_test_designer.gui" not in source
        assert f"def {script['entry']}(" in source
        compile(source, script["path"], "exec")


# ======================================================================= Track 3 体验打磨
def test_every_tab_has_a_step_guide_bar() -> None:
    """4 个页签顶部都有一条步骤引导横条（高亮当前步骤 + 下一步操作）。"""
    report = inspect_ws_project(EXAMPLE)
    expected = {
        "page_v2_power": ("w_v2_guide_power", 1, "双路手动上电与初始化"),
        "page_v2_scan": ("w_v2_guide_scan", 2, "自动扫描与选点"),
        "page_v2_room": ("w_v2_guide_room", 3, "室温条件门与图像复核"),
        "page_v2_report": ("w_v2_guide_report", 4, "无损 TIFF 与离线 HTML 归档"),
    }
    assert [page["id"] for page in report["pages"]] == list(expected)

    for page in report["pages"]:
        widget_id, step, current = expected[page["id"]]
        guide = next(item for item in page["widgets"] if item["id"] == widget_id)
        assert guide["kind"] == "label", "引导条必须是现有 label 控件（不新增控件类型）"
        assert (guide["x"], guide["y"], guide["w"], guide["h"]) == (16, 12, 1008, 28)
        assert guide["bind"] == {}, "引导条是纯提示，不绑定流程/参数/数据源"
        assert (guide["props"]["step"], guide["props"]["steps"]) == (step, 4)
        assert guide["props"]["role"] == "step-guide"

        title = guide["title"]
        assert f"第 {step}/4 步" in title and "▶" in title and current in title
        # 引导条独占第一行（12+28），下方内容从 48 起，行距保持 8 px、不重叠
        assert min(w["y"] for w in page["widgets"] if w["id"] != widget_id) == 48


def test_tab_two_follows_physics_order_and_declares_axis_fields() -> None:
    """Tab2 先 GPOL 后积分扫描，三条曲线用 props.x_field/y_field 声明坐标语义。"""
    report = inspect_ws_project(EXAMPLE)
    page = report["pages"][1]
    assert page["id"] == "page_v2_scan"
    widgets = {widget["id"]: widget for widget in page["widgets"]}

    gpol_btn = widgets["w_v2_btn_scan_gpol3"]
    cmax_btn = widgets["w_v2_btn_scan_cmax"]
    assert gpol_btn["x"] < cmax_btn["x"], "GPOL 选点排在积分时间扫描之前（物理顺序）"
    assert gpol_btn["bind"]["flow_id"] == "flow_scan_gpol3"
    assert cmax_btn["bind"]["flow_id"] == "flow_scan_cmax"
    assert gpol_btn["title"].startswith("①") and cmax_btn["title"].startswith("②")

    expected = {
        "w_v2_plot_gpol3": ("gpol_v", "mean_dn", "GPOL (V)", "均值 (DN)"),
        "w_v2_plot_cmax": ("integration_us", "mean_dn", "积分时间 (μs)", "均值 (DN)"),
        "w_v2_plot_ptc": ("mean_dn", "rms2_dn2", "均值 (DN)", "RMS² (DN²)"),
    }
    for widget_id, fields in expected.items():
        props = widgets[widget_id]["props"]
        actual = (props["x_field"], props["y_field"], props["x_label"], props["y_label"])
        assert actual == fields, (widget_id, actual)

    ptc = widgets["w_v2_plot_ptc"]
    assert ptc["kind"] == "plot1d", "PTC 是轻量一维曲线，不引入 2D ROI 控件"
    assert ptc["bind"] == {"source": "scan_points"}
    curves = sorted(
        (widget for widget in page["widgets"] if widget["kind"] == "plot1d"),
        key=lambda widget: widget["x"],
    )
    assert [widget["id"] for widget in curves] == [
        "w_v2_plot_gpol3",
        "w_v2_plot_cmax",
        "w_v2_plot_ptc",
    ]
    assert curves[0]["x"] == 16 and curves[-1]["x"] + curves[-1]["w"] == 1024


def test_tiff_and_html_share_one_timestamped_run_dir(tmp_path: Path) -> None:
    """时间戳归档：同一次实验共用一个 ``run_*`` 目录，新实验自动换目录、绝不覆盖。"""

    class _WritableCtx:
        """Engine 的最小可写 ctx 替身：脚本只用 ``set_var`` / ``get_var``。"""

        def __init__(self) -> None:
            self.vars: dict[str, object] = {}

        def set_var(self, name: str, value: object) -> None:
            self.vars[str(name)] = value

        def get_var(self, name: str, default: object = None) -> object:
            return self.vars.get(str(name), default)

    image = np.full((6, 8), 2.25, dtype="float32")

    # 同一会话：脚本把 run_output_dir 写进 ctx → HTML 落进同一个实验目录
    tiff_ctx = _WritableCtx()
    tiff_result = SAVE_TIFF.run(
        tiff_ctx,
        {"mean_image": image, "rms_image": image},
        {"base_dir": str(tmp_path), "prefix": "fpa"},
    )
    shared_dir = Path(tiff_result["run_output_dir"]).resolve()
    assert tiff_ctx.get_var("run_output_dir") == str(shared_dir)

    report = EXPORT_HTML.run(
        tiff_ctx,
        {"mean_image": image, "rms_image": image},
        {"base_dir": str(tmp_path), "prefix": "fpa"},
    )
    assert Path(report["run_output_dir"]).resolve() == shared_dir
    assert sorted(path.name for path in shared_dir.iterdir()) == [
        "fpa_mean.tiff",
        "fpa_report.html",
        "fpa_rms.tiff",
        "fpa_test_information.jsonc",
    ], "一次实验的 4 个产物必须成组落在同一个时间戳目录"

    # 新实验：没有 run_output_dir → 新目录（同秒加 _01），历史归档不会被覆盖
    second = _write_tiffs(tmp_path, image, image)
    assert Path(second["run_output_dir"]).resolve() != shared_dir
    assert (shared_dir / "fpa_mean.tiff").is_file(), "上一次实验的 TIFF 不得被覆盖"

    # 显式关闭时间戳 → 平铺到 <output>/（向后兼容）
    flat = SAVE_TIFF.run(
        None,
        {"mean_image": image, "rms_image": image},
        {"base_dir": str(tmp_path), "prefix": "flat", "timestamp_subdir": False},
    )
    assert Path(flat["mean_tiff_path"]).resolve() == (tmp_path / "output" / "flat_mean.tiff")
    assert Path(flat["run_output_dir"]).resolve() == (tmp_path / "output").resolve()


def test_html_report_embeds_valid_png_and_renders_the_ptc_card(tmp_path: Path) -> None:
    """HTML 单文件内嵌 base64 PNG（均值 + RMS）并渲染 PTC（RMS² vs Mean）卡片。"""
    scan_points = [
        {
            "integration_us": tint,
            "gpol_v": 3.3,
            "frame_rate_hz": 50,
            "mean_dn": mean,
            "rms_mean_dn": rms,
            "rms2_dn2": round(rms * rms, 6),
            "pixel_inverted": False,
        }
        for tint, mean, rms in [
            (1000, 1150.0, 11.5),
            (3000, 3200.0, 11.8),
            (5000, 5100.0, 12.1),
            (7000, 6800.0, 12.4),
        ]
    ]
    mean_image = (np.arange(48 * 64, dtype="float32").reshape(48, 64) % 4000.0)
    rms_image = (np.arange(48 * 64, dtype="float32").reshape(48, 64) % 20.0)

    result = EXPORT_HTML.run(
        None,
        {
            "scan_points": scan_points,
            "gpol_points": [],
            "mean_image": mean_image,
            "rms_image": rms_image,
            "pixel_inverted": True,
        },
        {"base_dir": str(tmp_path), "prefix": "fpa"},
    )
    assert result["report_ok"] is True
    assert result["embedded_images"] == 2, "均值图与 RMS 图各应内嵌一张 PNG"

    text = Path(result["html_report_path"]).read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text and "<script" not in text.lower()
    assert "已反相" in text, "抬头必须记录 pixel_inverted 口径"

    uris = re.findall(r'src="data:image/png;base64,([A-Za-z0-9+/=]+)"', text)
    assert len(uris) == 2
    for uri in uris:
        payload = base64.b64decode(uri)
        assert payload[:8] == b"\x89PNG\r\n\x1a\n", "内嵌图必须是合法 PNG"
        assert payload[12:16] == b"IHDR"
        width, height = struct.unpack(">II", payload[16:24])
        assert 0 < width <= 320 and height > 0, (width, height)
        assert payload[24] == 8 and payload[25] == 0, "必须是 8-bit 灰度（color type 0）"

    # PTC 卡片：标题 + 与扫描点数一致的折线
    assert "PTC 曲线（RMS² vs 均值）" in text
    ptc_section = text.split("PTC 曲线（RMS² vs 均值）", 1)[1].split("<h2>", 1)[0]
    assert "<polyline" in ptc_section
    polyline = re.search(r'<polyline points="([^"]+)"', ptc_section)
    assert polyline is not None
    assert len(polyline.group(1).split()) == len(scan_points)

    information = json.loads(
        _strip_jsonc(Path(result["info_json_path"]).read_text(encoding="utf-8"))
    )
    assert information["report"]["pixel_inverted"] is True
    assert information["report"]["ptc_curve"] == {"x": "mean_dn", "y": "rms2_dn2", "unit": "DN^2"}
    assert information["report"]["embedded_images"] == ["mean", "rms"]
    assert [row["rms2_dn2"] for row in information["scan_points"]] == [
        row["rms2_dn2"] for row in scan_points
    ]


#: 内联 TC002A GPOL Golden Vector：1.50→3.00 V、0.01 V 步进（与产测程序同一扫描步长），
#: 151 个均值采样点。不含任何外部文件依赖，可直接回归 ``gpol3_select`` 的选点位置。
TC002A_GPOL_GOLDEN_MEAN_DN = [
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000,
    30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 30000.000, 29999.999, 29999.998, 29999.997,
    29999.995, 29999.992, 29999.986, 29999.976, 29999.958, 29999.927, 29999.872, 29999.777, 29999.611, 29999.323, 29998.820, 29997.943,
    29996.415, 29993.752, 29989.112, 29981.029, 29966.954, 29942.457, 29899.873, 29825.986, 29698.210, 29478.504, 29104.425, 28478.041,
    27457.912, 25869.403, 23560.741, 20521.013, 17000.000, 13478.987, 10439.259, 8130.597, 6542.088, 5521.959, 4895.575, 4521.496,
    4301.790, 4174.014, 4100.127, 4057.543, 4033.046, 4018.971, 4010.888,
]

TC002A_GPOL_TWO_STEP_MEAN_DN = [
    29967.856, 29947.088, 29912.993, 29857.170, 29766.179, 29618.941, 29383.464, 29013.844, 28450.362, 27628.468, 26503.762, 25091.971,
    23500.000, 21908.029, 20496.238, 19371.532, 18549.638, 17986.156, 17616.536, 17381.059, 17233.821, 17142.830, 17087.007, 17052.912,
    17032.144, 17019.515, 17011.844, 17007.186, 17004.360, 17002.645, 17001.604, 17000.973, 17000.590, 17000.358, 17000.217, 17000.132,
    17000.080, 17000.048, 17000.029, 17000.018, 17000.011, 17000.007, 17000.004, 17000.002, 17000.001, 17000.001, 17000.001, 17000.000,
    17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000,
    17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000,
    17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000,
    17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000,
    17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000, 17000.000,
    16999.999, 16999.999, 16999.999, 16999.998, 16999.996, 16999.993, 16999.989, 16999.982, 16999.971, 16999.952, 16999.920, 16999.868,
    16999.783, 16999.642, 16999.410, 16999.027, 16998.396, 16997.355, 16995.640, 16992.814, 16988.156, 16980.485, 16967.856, 16947.088,
    16912.993, 16857.170, 16766.179, 16618.941, 16383.464, 16013.844, 15450.362, 14628.468, 13503.762, 12091.971, 10500.000, 8908.029,
    7496.238, 6371.532, 5549.638, 4986.156, 4616.536, 4381.059, 4233.821,
]


def _golden_gpol_points(mean_dn: list[float]) -> list[dict]:
    return [
        {
            "gpol_v": round(1.5 + 0.01 * index, 4),
            "mean_dn": value,
            "frame_rate_hz": 50,
            "rms_mean_dn": 12.0,
        }
        for index, value in enumerate(mean_dn)
    ]


def test_gpol3_golden_vector_hits_the_279_v_plateau_step() -> None:
    """真实 TC002A GPOL 形状（1.5–3.0 V，主下降段在 2.8 V 附近）命中 ~2.79 V。"""
    points = _golden_gpol_points(TC002A_GPOL_GOLDEN_MEAN_DN)
    result = GPOL3.run(None, {"gpol_points": points}, {})

    assert result["gpol3_valid"] is True, result["gpol3_invalid_reason"]
    assert result["gpol3_v"] == pytest.approx(2.79, abs=1e-9)
    assert result["gpol3_point_index"] == 130  # 1 基：第 130 点 = 1.50 + 129 × 0.01 V
    assert result["gpol3_mean_dn"] == points[129]["mean_dn"]
    assert result["gpol3_steepest_slope_dn_per_v"] == pytest.approx(-308602.88, rel=1e-6)
    assert result["gpol3_threshold_slope_dn_per_v"] == pytest.approx(
        result["gpol3_steepest_slope_dn_per_v"] * 0.10, rel=1e-12
    )
    # fail_on_invalid=true 时有效向量不得误报
    assert GPOL3.run(None, {}, {"points": points, "fail_on_invalid": True})["gpol3_v"] == pytest.approx(2.79)


def test_gpol3_rejects_a_two_step_curve_spanning_the_whole_window() -> None:
    """全窗双台阶（两端都在下降、没有平台）必须拒判，避免选到假前缘。"""
    points = _golden_gpol_points(TC002A_GPOL_TWO_STEP_MEAN_DN)
    result = GPOL3.run(None, {"gpol_points": points}, {})

    assert result["gpol3_valid"] is False
    assert result["gpol3_invalid_reason"] == "GPOL曲线缺少明显的主下降段或两端平台"
    with pytest.raises(RuntimeError, match="GPOL曲线缺少明显的主下降段或两端平台"):
        GPOL3.run(None, {}, {"points": points, "fail_on_invalid": True})


# ======================================================================= 可配扫描区间 / IWR-ITR / 时序配对
def test_build_sweep_list_gpol_is_exact_and_drift_free() -> None:
    """GPOL 等步长用 Decimal 生成，绝不出现 0.30000000000000004 类浮点漂移。"""
    result = SWEEP.run(None, {}, {"kind": "gpol", "start": 1.5, "stop": 3.0, "step": 0.1})

    items = result["gpol_sweep_items"]
    assert result["gpol_sweep_count"] == len(items) == 16
    assert items[0] == 1.5 and items[-1] == 3.0
    # 逐点与一位小数的十进制字面量完全一致（无 1.5999999999999999 之类）
    assert [f"{value:.1f}" for value in items] == [f"{1.5 + 0.1 * index:.1f}" for index in range(16)]
    assert all(float(f"{value:.1f}") == value for value in items)
    # 相邻步长严格相等（浮点比较仍是精确的，因为值本身就是十进制短小数）
    steps = [round(b - a, 10) for a, b in zip(items, items[1:])]
    assert set(steps) == {0.1}


def test_build_sweep_list_integration_rejects_samples_beyond_the_frame_period() -> None:
    """固定帧频下积分时间绝不允许超过帧周期（50 Hz → 20000 μs）。"""
    ok = SWEEP.run(
        None, {}, {"kind": "integration", "frame_hz": 50, "start": 1000, "stop": 17000, "step": 2000}
    )
    assert ok["cmax_sweep_items"] == [1000, 3000, 5000, 7000, 9000, 11000, 13000, 15000, 17000]
    assert ok["cmax_sweep_count"] == 9
    assert ok["frame_period_us"] == 20000
    assert ok["blank_us_at_stop"] == 3000  # 20000 - 17000

    with pytest.raises(ValueError, match="帧周期"):
        SWEEP.run(
            None, {}, {"kind": "integration", "frame_hz": 50, "start": 1000, "stop": 21000, "step": 2000}
        )
    # 20 Hz → 50000 μs，同一上限就合法了
    assert SWEEP.run(
        None, {}, {"kind": "integration", "frame_hz": 20, "start": 1000, "stop": 21000, "step": 2000}
    )["blank_us_at_stop"] == 50000 - 21000


@pytest.mark.parametrize(
    "params, message",
    [
        ({"kind": "gpol", "start": 1.5, "stop": 3.4, "step": 0.1}, "3.3"),
        ({"kind": "gpol", "start": 3.0, "stop": 1.5, "step": 0.1}, "起始"),
        ({"kind": "gpol", "start": 1.5, "stop": 3.0, "step": 0}, "步长"),
        ({"kind": "integration", "frame_hz": 50, "start": 1000, "stop": 20000, "step": 10}, "上限"),
        ({"kind": "integration", "frame_hz": 50, "start": 1000, "stop": 1500, "step": 2000}, "2 个扫描点"),
        ({"kind": "nope"}, "kind"),
    ],
)
def test_build_sweep_list_rejects_invalid_ranges(params: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SWEEP.run(None, {}, params)


def test_build_sweep_list_timing_preview_auto_pairs_the_blank_time() -> None:
    """``blank_us = 1_000_000 // frame_hz − integration_us``（与 0x50/0x51 编码同口径）。"""
    preview = SWEEP.run(None, {}, {"kind": "timing_preview", "frame_hz": 50, "integration_us": 15000})
    assert preview == {"frame_period_us": 20000, "blank_us": 5000, "integration_us": 15000, "frame_hz": 50}

    low = SWEEP.run(None, {}, {"kind": "timing_preview", "frame_hz": 20, "integration_us": 30000})
    assert (low["frame_period_us"], low["blank_us"]) == (50000, 20000)

    with pytest.raises(ValueError, match="帧周期"):
        SWEEP.run(None, {}, {"kind": "timing_preview", "frame_hz": 50, "integration_us": 20001})
    with pytest.raises(ValueError, match="帧频"):
        SWEEP.run(None, {}, {"kind": "timing_preview", "frame_hz": 0, "integration_us": 1000})


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("0 (IWR/默认)", "0"),
        ("1 (ITR)", "1"),
        ("IWR", "0"),
        ("ITR", "1"),
        ("0", "0"),
        ("1", "1"),
        (0, "0"),
        (1, "1"),
        (True, "1"),
        ("  itr  ", "1"),
    ],
)
def test_build_sweep_list_normalizes_the_itr_dropdown(mode, expected) -> None:
    assert SWEEP.run(None, {}, {"kind": "itr_value", "mode": mode})["itr_bit"] == expected


def test_build_sweep_list_rejects_an_unknown_itr_mode() -> None:
    with pytest.raises(ValueError, match="IWR/ITR"):
        SWEEP.run(None, {}, {"kind": "itr_value", "mode": "2"})


def test_flow_apply_timing_publishes_the_auto_blank_and_rejects_over_period() -> None:
    """「下发帧频与积分/空白」按钮：自动空白随积分时间变化，超帧周期明确失败。"""
    project = load_project(EXAMPLE)
    session = _session()
    report, ctx = _run_flow(
        project,
        session,
        "flow_apply_timing",
        _initial_vars(project, session, {"gpol_tint_us": 15000, "cmax_frame_hz": 50}),
    )
    assert report.state == RunnerState.COMPLETED, report.error
    assert ctx.vars["frame_period_us"] == 20000
    assert ctx.vars["blank_us"] == 5000
    assert [item.module_id for item in report.trace] == ["script.python", "detector.set_integration_time"]
    assert report.trace[-1].outputs["integration_us"] == 15000

    # 20 Hz 下同样的积分时间 → 帧周期 50000，空白 35000
    slow, slow_ctx = _run_flow(
        project,
        session,
        "flow_apply_timing",
        _initial_vars(project, session, {"gpol_tint_us": 15000, "cmax_frame_hz": 20}),
    )
    assert slow.state == RunnerState.COMPLETED, slow.error
    assert (slow_ctx.vars["frame_period_us"], slow_ctx.vars["blank_us"]) == (50000, 35000)

    # 超过帧周期 → 流程 FAILED（状态栏直接显示中文原因）
    over, _over_ctx = _run_flow(
        project,
        session,
        "flow_apply_timing",
        _initial_vars(project, session, {"gpol_tint_us": 21000, "cmax_frame_hz": 50}),
    )
    assert over.state == RunnerState.FAILED
    assert "帧周期" in over.error


def test_flow_switch_itr_iwr_normalizes_and_writes_the_config_bit() -> None:
    """IWR/ITR 下拉 → 规范化 0/1 → 写 0x52 ITR 位（默认 IWR）。"""
    project = load_project(EXAMPLE)
    session = _session()

    default_report, default_ctx = _run_flow(
        project, session, "flow_switch_itr_iwr", _initial_vars(project, session)
    )
    assert default_report.state == RunnerState.COMPLETED, default_report.error
    assert default_ctx.vars["itr_bit"] == "0"
    assert [item.node_id for item in default_report.trace] == ["n_v2_itr_normalize", "n_v2_itr_write"]
    assert default_report.trace[-1].module_id == "detector.set_config_field"
    assert default_report.trace[-1].params["field_id"] == "ITR"
    assert default_report.trace[-1].params["value"] == "0"

    itr_report, itr_ctx = _run_flow(
        project,
        session,
        "flow_switch_itr_iwr",
        _initial_vars(project, session, {"itr_mode": "1 (ITR)"}),
    )
    assert itr_report.state == RunnerState.COMPLETED, itr_report.error
    assert itr_ctx.vars["itr_bit"] == "1"
    assert itr_report.trace[-1].params["value"] == "1"


def test_configured_sweep_ranges_change_the_actual_scan_point_count() -> None:
    """改 `cmax_start_us/stop_us/step_us` 与 GPOL 起/止/步长后，实际扫描点数随之变化。"""
    project = load_project(EXAMPLE)
    session = _session()

    report, ctx = _run_flow(
        project,
        session,
        "flow_scan_cmax",
        _initial_vars(
            project, session, {"cmax_start_us": 1000, "cmax_stop_us": 5000, "cmax_step_us": 2000}
        ),
    )
    assert report.state == RunnerState.COMPLETED, report.error
    assert [point["integration_us"] for point in ctx.vars["scan_points"]] == [1000, 3000, 5000]
    assert ctx.vars["cmax_sweep_count"] == 3
    assert ctx.vars["blank_us_at_stop"] == 20000 - 5000

    wide, wide_ctx = _run_flow(
        project,
        session,
        "flow_scan_cmax",
        _initial_vars(
            project, session, {"cmax_start_us": 2000, "cmax_stop_us": 10000, "cmax_step_us": 4000}
        ),
    )
    assert wide.state == RunnerState.COMPLETED, wide.error
    assert [point["integration_us"] for point in wide_ctx.vars["scan_points"]] == [2000, 6000, 10000]

    # GPOL：默认 1.5→3.0/0.1 = 16 点；收窄到 2.0→2.5/0.1 = 6 点（选点拒判但曲线保留）
    gpol_report, gpol_ctx = _run_flow(
        project,
        session,
        "flow_scan_gpol3",
        _initial_vars(project, session, {"gpol_start_v": 2.0, "gpol_stop_v": 2.5, "gpol_step_v": 0.1}),
    )
    assert [point["gpol_v"] for point in gpol_ctx.vars["gpol_points"]] == [2.0, 2.1, 2.2, 2.3, 2.4, 2.5]
    assert gpol_ctx.vars["gpol_sweep_count"] == 6
    # 6 点 < 算法下限 12 点 → 如实记录"点数不足"，但流程正常收尾、点全部保留
    assert gpol_report.state == RunnerState.COMPLETED, gpol_report.error
    assert gpol_report.trace[-1].status == "COMPLETED"
    assert gpol_ctx.vars["gpol3_valid"] is False
    assert "GPOL扫描点不足" in gpol_ctx.vars["gpol3_invalid_reason"]


def test_tab_two_lays_out_three_control_rows_without_overlap() -> None:
    """Tab2 紧凑排布：引导条 + 主按钮行 + 时序行 + 区间行 + KPI 行 + 三条曲线 + 数据表。"""
    report = inspect_ws_project(EXAMPLE)
    page = report["pages"][1]
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    rects = [(w["id"], w["x"], w["y"], w["w"], w["h"]) for w in page["widgets"]]

    # 7 个行带、8 px 行距、右边界 1024、底部 680
    left_widgets = [widget for widget in page["widgets"] if widget["x"] < GRID_RIGHT]
    right_widgets = [widget for widget in page["widgets"] if widget["x"] >= GRID_RIGHT]
    left_bands = sorted({(w["y"], w["h"]) for w in left_widgets})
    right_bands = sorted({(w["y"], w["h"]) for w in right_widgets})
    assert [band[0] for band in left_bands] == [12, 48, 96, 156, 200, 272, 500]
    assert [band[0] for band in right_bands] == [48, 96, 168, 464, 536]
    for bands in (left_bands, right_bands):
        for (y, height), (next_y, _next_h) in zip(bands, bands[1:]):
            assert next_y - (y + height) == 8
    assert max(y + height for _i, _x, y, _w, height in rects) == 680
    assert max(x + width for _i, x, _y, width, _h in rects) == 1536

    for index, (first_id, ax, ay, aw, ah) in enumerate(rects):
        for second_id, bx, by, bw, bh in rects[index + 1 :]:
            overlap = min(ax + aw, bx + bw) > max(ax, bx) and min(ay + ah, by + bh) > max(ay, by)
            assert not overlap, (first_id, second_id, "控件重叠")

    # 时序行与区间行各 6 列、等宽铺满
    for band_y, widget_ids in (
        (96, ["w_v2_in_frame_hz", "w_v2_in_gpol_tint", "w_v2_kpi_blank_us",
              "w_v2_btn_apply_timing", "w_v2_combo_itr_mode", "w_v2_btn_switch_itr"]),
        (156, ["w_v2_in_gpol_start", "w_v2_in_gpol_stop", "w_v2_in_gpol_step",
               "w_v2_in_cmax_start", "w_v2_in_cmax_stop", "w_v2_in_cmax_step"]),
    ):
        row = sorted((widgets[widget_id] for widget_id in widget_ids), key=lambda w: w["x"])
        assert [w["id"] for w in row] == widget_ids
        assert {w["y"] for w in row} == {band_y}
        cursor = 16
        for widget in row:
            assert widget["x"] == cursor
            cursor += widget["w"] + 12
        assert cursor - 12 == 1024

    # KPI 行：4 个 KPI + 每点帧数 + GPOL 输入(72) + 下发 GPOL(80)，右边界正好 1024
    kpi_row = sorted((w for w in page["widgets"] if w["y"] == 200), key=lambda w: w["x"])
    assert [w["id"] for w in kpi_row] == [
        "w_v2_kpi_cmax_tint",
        "w_v2_kpi_half_well",
        "w_v2_kpi_gpol3",
        "w_v2_kpi_recommended_hz",
        "w_v2_in_scan_frames",
        "w_v2_in_cmax_gpol_v",
        "w_v2_btn_apply_gpol",
    ]
    gpol_input = widgets["w_v2_in_cmax_gpol_v"]
    gpol_button = widgets["w_v2_btn_apply_gpol"]
    assert (gpol_input["x"], gpol_input["w"]) == (866, 66)
    assert (gpol_button["x"], gpol_button["w"]) == (938, 86)
    assert gpol_input["x"] + gpol_input["w"] + 6 == gpol_button["x"]
    assert gpol_button["x"] + gpol_button["w"] == 1024
    assert gpol_button["bind"]["flow_id"] == "flow_apply_gpol"
    assert gpol_input["bind"]["param_id"] == "prm_cmax_gpol_v"

    # 三条曲线同排且都不被压扁
    curves = sorted(
        (w for w in page["widgets"] if w["kind"] == "plot1d"), key=lambda w: w["x"]
    )
    assert [w["id"] for w in curves] == ["w_v2_plot_gpol3", "w_v2_plot_cmax", "w_v2_plot_ptc"]
    assert {w["y"] for w in curves} == {272}
    assert all(w["h"] >= 200 for w in curves), "三条曲线不得被压扁"
    assert widgets["w_v2_table_scan"]["y"] >= 480


# ======================================================================= offscreen previews
PREVIEW_CASES = {
    0: {
        "sample_vars": {
            "cooler_power_w": [7.1, 7.2, 7.3],
            "det_power_w": [1.8, 1.9, 1.85],
            "dmm_voltage": [0.91, 0.92, 0.918],
            "cooler_current_a": 0.61,
            "det_current_a": 0.15,
        },
        "sample_frames": {
            "live": _frame(55, mean=32000.0, sigma=200.0),
        },
        "plot2d": ["w_v2_plot_live_fx3"],
        "plot1d": ["w_v2_plot_cooler_w", "w_v2_plot_det_w", "w_v2_plot_dmm_v"],
    },
    1: {
        "sample_vars": {
            "cmax_mean_dn": [1150.0, 3200.0, 5100.0, 6800.0, 8300.0, 9300.0],
            "gpol_mean_dn": [29800.0, 29750.0, 29600.0, 29000.0, 26000.0, 19000.0, 9000.0],
            "cmax_turning_integration_us": 5000.0,
            "tint_half_well_us": 3000.0,
            "gpol3_v": 2.05,
            "recommended_hz": 50,
            "gpol_points": [
                {
                    "integration_us": 5000,
                    "gpol_v": voltage,
                    "frame_rate_hz": 50,
                    "mean_dn": mean,
                    "rms_mean_dn": 10.0,
                }
                for voltage, mean in [
                    (1.5, 29800.0),
                    (2.0, 26000.0),
                    (2.5, 22800.0),
                    (2.75, 22030.0),
                    (2.9, 9000.0),
                    (3.0, 5317.0),
                ]
            ],
            "scan_points": [
                {
                    "integration_us": tint,
                    "gpol_v": 3.3,
                    "frame_rate_hz": 50,
                    "mean_dn": mean,
                    "rms_mean_dn": 11.8,
                    "rms2_dn2": round(11.8 ** 2, 6),
                    "pixel_inverted": False,
                }
                for tint, mean in [
                    (1000, 1150.0),
                    (3000, 3200.0),
                    (5000, 5100.0),
                    (7000, 6800.0),
                    (9000, 8300.0),
                    (11000, 9300.0),
                ]
            ],
        },
        "sample_frames": {"live": _frame(77, mean=32000.0, sigma=200.0)},
        "plot2d": ["w_v2_plot_live_fx3_scan"],
        "plot1d": ["w_v2_plot_gpol3", "w_v2_plot_cmax", "w_v2_plot_ptc"],
    },
    2: {
        "sample_vars": {
            "mean_dn": 5120.4,
            "rms_mean_dn": 38.2,
            "img_over_count": 17,
            "rms_over_count": 4,
        },
        "sample_frames": {
            "mean_image": _frame(101, mean=3200.0, sigma=40.0),
            "rms_image": _frame(202, mean=30.0, sigma=6.0),
        },
        "plot2d": ["w_v2_plot_mean_image", "w_v2_plot_rms_image"],
        "plot1d": [],
    },
    3: {
        "sample_vars": {
            "half_well_dn": 5225.0,
            "recommended_hz": 50,
            "cmax_turning_integration_us": 11000.0,
            "gpol3_v": 2.05,
            "html_report_path": "output/ws1000_fpa_report.html",
            "mean_tiff_path": "output/ws1000_fpa_mean.tiff",
            "gpol_points": [
                {
                    "integration_us": 5000,
                    "gpol_v": voltage,
                    "frame_rate_hz": 50,
                    "mean_dn": mean,
                    "rms_mean_dn": 10.0,
                }
                for voltage, mean in [
                    (1.5, 29800.0),
                    (2.0, 26000.0),
                    (2.5, 22800.0),
                    (2.75, 22030.0),
                    (2.9, 9000.0),
                    (3.0, 5317.0),
                ]
            ],
            "scan_points": [
                {
                    "integration_us": tint,
                    "gpol_v": 3.3,
                    "frame_rate_hz": 50,
                    "mean_dn": mean,
                    "rms_mean_dn": 11.8,
                }
                for tint, mean in [(1000, 1150.0), (3000, 3200.0), (5000, 5100.0)]
            ],
            "gpol_points": [
                {
                    "integration_us": 5000,
                    "gpol_v": voltage,
                    "frame_rate_hz": 50,
                    "mean_dn": 30000.0 - 900.0 * index,
                    "rms_mean_dn": 10.0,
                }
                for index, voltage in enumerate(GPOL_VOLTS[:6])
            ],
        },
        "sample_frames": {},
        "plot2d": [],
        "plot1d": [],
    },
}


@pytest.mark.parametrize("page_index", sorted(PREVIEW_CASES))
def test_render_each_tab_to_a_non_blank_png(tmp_path: Path, page_index: int) -> None:
    _app()  # ensure a QApplication exists before the offscreen render
    case = PREVIEW_CASES[page_index]
    output = tmp_path / f"tab{page_index}.png"

    result = render_project_preview(
        EXAMPLE,
        output,
        sample_vars=case["sample_vars"],
        sample_frames=case["sample_frames"],
        page_index=page_index,
    )

    payload = output.read_bytes()
    assert payload[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(payload) > 5 * 1024, f"tab {page_index} 预览 PNG 过小: {len(payload)} bytes"
    assert result["bytes"] == len(payload)
    assert result["rendered_plot2d"] == case["plot2d"]
    assert result["rendered_plot1d"] == case["plot1d"]

    distinct, luminance_std = _png_gray_stats(output)
    assert distinct > 32, f"tab {page_index} 预览疑似空白（仅 {distinct} 种取值）"
    assert luminance_std > 8.0, f"tab {page_index} 预览对比度过低（std {luminance_std:.2f}）"


def test_second_tiff_export_with_inherited_run_dir_allocates_new_folder(tmp_path: Path) -> None:
    """P1-2 regression: session-carried run_output_dir must not overwrite previous TIFFs."""
    save_tiff = _load_script("save_tiff")
    export_html = _load_script("export_html_report")

    first_mean = np.full((8, 8), 1234.5, dtype=np.float32)
    first_rms = np.full((8, 8), 11.25, dtype=np.float32)
    res1 = save_tiff.run(
        None,
        {"mean_image": first_mean, "rms_image": first_rms},
        {"base_dir": str(tmp_path), "output_dir": "output", "prefix": "ws1000_fpa"},
    )
    run_dir_1 = Path(res1["run_output_dir"])
    # Paired HTML export in the same experiment reuses run_dir_1 (report.html not there yet).
    html1 = export_html.run(
        None,
        {"run_output_dir": str(run_dir_1), "mean_image": first_mean, "rms_image": first_rms},
        {"base_dir": str(tmp_path), "output_dir": "output", "prefix": "ws1000_fpa"},
    )
    assert Path(html1["run_output_dir"]) == run_dir_1

    # Second experiment inherits run_dir_1 from session.runtime_vars: must allocate run_dir_2!
    second_mean = np.full((8, 8), 5678.25, dtype=np.float32)
    second_rms = np.full((8, 8), 22.5, dtype=np.float32)
    res2 = save_tiff.run(
        None,
        {"run_output_dir": str(run_dir_1), "mean_image": second_mean, "rms_image": second_rms},
        {"base_dir": str(tmp_path), "output_dir": "output", "prefix": "ws1000_fpa"},
    )
    run_dir_2 = Path(res2["run_output_dir"])
    assert run_dir_2 != run_dir_1
    # Experiment 1 TIFF bytes are untouched!
    raw1, tags1 = _read_tiff(Path(res1["mean_tiff_path"]))
    raw2, tags2 = _read_tiff(Path(res2["mean_tiff_path"]))
    assert _tiff_pixels(raw1, tags1, "<f4", (8, 8))[0, 0] == pytest.approx(1234.5)
    assert _tiff_pixels(raw2, tags2, "<f4", (8, 8))[0, 0] == pytest.approx(5678.25)

    # Experiment 2 HTML pairs with run_dir_2.
    html2 = export_html.run(
        None,
        {"run_output_dir": str(run_dir_2), "mean_image": second_mean, "rms_image": second_rms},
        {"base_dir": str(tmp_path), "output_dir": "output", "prefix": "ws1000_fpa"},
    )
    assert Path(html2["run_output_dir"]) == run_dir_2
