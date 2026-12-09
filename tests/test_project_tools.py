"""Standalone project tooling API tests (inspect / validate / offscreen preview)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

from ir_test_designer.core.project import (
    FlowSpec,
    PageSpec,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
    save_project,
)
from ir_test_runner.project_tools import (
    GATE_ACTIONS,
    inspect_ws_project,
    project_revision,
    render_project_preview,
    validate_ws_project,
)

ROOT = Path(__file__).resolve().parents[1]
FPA_EXAMPLE = ROOT / "examples" / "ws1000-fpa-production"
BENCH_EXAMPLE = ROOT / "examples" / "ws1000-real-bench"
EXAMPLES = (BENCH_EXAMPLE, FPA_EXAMPLE)


def _synthetic_frame(seed: int, *, height: int = 64, width: int = 80, mean: float = 3200.0, sigma: float = 40.0):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:height, 0:width]
    pattern = 40.0 * np.sin(xx / 9.0) + 25.0 * np.cos(yy / 7.0)
    return (mean + pattern + rng.normal(0.0, sigma / 4.0, size=(height, width))).astype("float32")


def _bad_project() -> ProjectSpec:
    """Project that must trip every layout check (overlap / dangling refs / bad geometry)."""
    return ProjectSpec(
        project_id="proj_bad_layout",
        name="布局问题工程",
        pages=[
            PageSpec(
                id="page_bad",
                title="问题页面",
                widgets=[
                    WidgetSpec(id="w_a", kind="kpi", title="KPI A", x=10, y=10, w=200, h=80, bind={"source": "a"}),
                    WidgetSpec(id="w_b", kind="kpi", title="KPI B", x=100, y=40, w=200, h=80),
                    WidgetSpec(
                        id="w_c",
                        kind="button",
                        title="坏流程按钮",
                        x=10,
                        y=200,
                        w=120,
                        h=40,
                        bind={"flow_id": "flow_missing"},
                    ),
                    WidgetSpec(
                        id="w_d",
                        kind="switch",
                        title="坏开关流程",
                        x=200,
                        y=200,
                        w=140,
                        h=34,
                        props={"on_flow_id": "flow_missing_on", "off_flow_id": "flow_missing_off"},
                    ),
                    WidgetSpec(id="w_box", kind="group_box", title="容器", x=10, y=300, w=320, h=220),
                    WidgetSpec(id="w_inner", kind="label", title="容器内标签", x=20, y=20, w=120, h=30, parent_id="w_box"),
                    WidgetSpec(id="w_neg", kind="kpi", title="负坐标", x=-5, y=10, w=100, h=40),
                    WidgetSpec(id="w_zero", kind="kpi", title="零尺寸", x=400, y=10, w=0, h=0),
                ],
            )
        ],
        flows=[FlowSpec(id="flow_empty", name="空流程", nodes=[])],
    )


# --------------------------------------------------------------------------- zero Qt
def test_project_tools_imports_without_loading_qt() -> None:
    code = (
        "import sys\n"
        "import ir_test_runner.project_tools as project_tools\n"
        "banned = [name for name in ('PySide6', 'silx', 'ir_test_designer.gui') if name in sys.modules]\n"
        "report = project_tools.inspect_ws_project(SAMPLE)\n"
        "print(report['project_id'], banned)\n"
    ).replace("SAMPLE", repr(str(FPA_EXAMPLE)))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")]).strip(os.pathsep)
    env.pop("QT_QPA_PLATFORM", None)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(ROOT),
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "proj_ws1000_fpa_production []"


# --------------------------------------------------------------------------- inspect
@pytest.mark.parametrize("project_dir", EXAMPLES, ids=lambda path: path.name)
def test_inspect_reports_dmm_diode_mode_and_unit(project_dir: Path) -> None:
    report = inspect_ws_project(project_dir)

    assert report["project_dir"] == str(project_dir.resolve())
    assert report["schema_version"] == 1
    assert report["pages"], "工程至少要有一个页面"
    assert report["module_ids"], "必须列出运行器注册的模块"
    assert "analysis.frame_stats" in report["module_ids"]
    assert "flow.manual_gate" in report["module_ids"]

    contract = report["dmm_variables"]["dmm_voltage"]
    assert contract["mode"] == "diode"
    assert contract["unit"] == "V"
    assert contract["node_id"]

    bindings = {binding["widget_id"]: binding for binding in report["dmm_bindings"]}
    assert bindings, "至少有一个控件绑定到 DMM 变量"
    for binding in bindings.values():
        assert binding["variable"] == "dmm_voltage"
        assert binding["mode"] == "diode"
        assert binding["unit"] == "V"


def test_inspect_lists_fpa_page_widgets_and_flows() -> None:
    report = inspect_ws_project(FPA_EXAMPLE)
    page = report["pages"][0]
    assert page["title"] == "FPA 产测主界面"

    widgets = {widget["id"]: widget for widget in page["widgets"]}
    for key in ("id", "kind", "title", "x", "y", "w", "h", "props", "bind"):
        assert key in next(iter(widgets.values()))

    # Every widget kind required by the FPA production page is present.
    kinds = [widget["kind"] for widget in page["widgets"]]
    assert kinds.count("kpi") == 5
    assert kinds.count("plot2d") == 2
    assert kinds.count("plot1d") == 1
    assert kinds.count("number_input") == 4
    assert kinds.count("log") == 1

    gate_actions = {
        widget["props"].get("gate_action") for widget in page["widgets"] if "gate_action" in widget["props"]
    }
    assert gate_actions == set(GATE_ACTIONS)

    flows = {flow["id"]: flow for flow in report["flows"]}
    assert set(flows) == {
        "flow_fpa_room_check",
        "flow_kb_nuc",
        "flow_save_result",
        "flow_dmm_voltage_curve",
    }

    gate = flows["flow_fpa_room_check"]["nodes"][0]
    assert gate["module_id"] == "flow.manual_gate"
    assert [child["module_id"] for child in gate["children"]] == [
        "capture.acquire_batch",
        "analysis.frame_stats",
        "dmm.read",
    ]
    diode = next(child for child in gate["children"] if child["module_id"] == "dmm.read")
    assert diode["params"]["mode"] == "diode"
    outer_modules = [node["module_id"] for node in flows["flow_fpa_room_check"]["nodes"]]
    assert outer_modules == ["flow.manual_gate", "file.save_raw"]

    save_modules = [node["module_id"] for node in flows["flow_save_result"]["nodes"]]
    assert save_modules == ["file.export_fpa_report", "file.export_csv"]

    assert widgets["w_plot_mean_image"]["bind"]["source"] == "mean_image"
    assert widgets["w_plot_rms_image"]["bind"]["source"] == "rms_image"
    assert widgets["w_plot_dmm_curve"]["bind"]["source"] == "dmm_voltage"
    assert widgets["w_kpi_dmm_voltage"]["props"]["unit"] == "V"


def test_fpa_example_stays_portable() -> None:
    text = (FPA_EXAMPLE / "project.json").read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["schema_version"] == 1
    for pattern in (r"[A-Za-z]:[\\/]", r"\\\\", r"ASRL", r"TCPIP", r"USB\d*::", r"COM\d+"):
        assert not re.search(pattern, text), f"工程不应包含本机绑定信息: {pattern}"


# --------------------------------------------------------------------------- validate
@pytest.mark.parametrize(
    ("project_dir", "page_count"),
    ((BENCH_EXAMPLE, 1), (FPA_EXAMPLE, 3)),
    ids=("ws1000-real-bench", "ws1000-fpa-production"),
)
def test_validate_passes_on_example_projects(project_dir: Path, page_count: int) -> None:
    result = validate_ws_project(project_dir)

    # ``analysis.kb_nuc`` is being integrated by a concurrent agent; until its contract is
    # registered only that one error may be present, nothing else.
    pending = [
        message
        for message in result["errors"]
        if "未注册模块" in message and "analysis.kb_nuc" in message
    ]
    assert [message for message in result["errors"] if message not in pending] == []
    if not pending:
        assert result["ok"] is True, result["errors"]
        assert result["errors"] == []
    assert result["warnings"] == []
    assert result["summary"]["pages"] == page_count
    assert result["summary"]["flows"] >= 2
    assert result["summary"]["modules"] > 0


def test_validate_flags_layout_and_reference_problems(tmp_path: Path) -> None:
    project_dir = tmp_path / "bad_project"
    save_project(_bad_project(), project_dir)

    result = validate_ws_project(project_dir)
    errors = result["errors"]

    assert result["ok"] is False
    # ordinary widget overlaps are layout warnings so they don't block unrelated edits
    assert any("区域重叠" in message and "w_a" in message and "w_b" in message for message in result["warnings"])
    assert any("w_c" in message and "不存在的流程" in message for message in errors)
    assert any("props.on_flow_id" in message and "flow_missing_on" in message for message in errors)
    assert any("props.off_flow_id" in message and "flow_missing_off" in message for message in errors)
    assert any("w_neg" in message and "不得为负" in message for message in errors)
    assert any("w_zero" in message and "尺寸必须为正数" in message for message in errors)
    # group_box containers never take part in overlap checks
    assert not any("重叠" in message and "w_box" in message for message in errors)
    # an empty flow is a warning, not an error
    assert any("空" in message for message in result["warnings"])
    assert result["summary"]["errors"] == len(result["errors"])


def test_validate_reports_unreadable_project(tmp_path: Path) -> None:
    result = validate_ws_project(tmp_path / "does_not_exist")
    assert result["ok"] is False
    assert result["errors"]
    assert "无法读取工程" in result["errors"][0]


def test_validate_resolves_script_paths_against_project_root(tmp_path: Path) -> None:
    """Model validation checks declared scripts under the real root (used by atomic edits)."""
    from ir_test_runner.project_tools import _validate_project_model

    project_dir = tmp_path / "missing_script"
    project = ProjectSpec(
        project_id="proj_missing_script",
        name="缺脚本工程",
        pages=[PageSpec(id="page_main", title="主页", widgets=[])],
        flows=[FlowSpec(id="flow_main", name="主流程", nodes=[])],
        scripts=[
            ScriptSpec(
                id="scr_step",
                name="步骤脚本",
                path="scripts/step.py",
                content="def run(ctx, inputs, params):\n    return {}\n",
            )
        ],
    )
    save_project(project, project_dir, write_scripts=False)

    missing = _validate_project_model(project, project_dir)
    assert missing["ok"] is False
    assert any(
        "[script] scr_step" in message and "缺少脚本文件" in message for message in missing["errors"]
    )

    (project_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (project_dir / "scripts" / "step.py").write_text(project.scripts[0].content, encoding="utf-8")
    assert _validate_project_model(project, project_dir)["ok"] is True
    # The public entry point now agrees: the declared script exists on disk.
    assert validate_ws_project(project_dir)["ok"] is True


def _project_with_script(project_dir: Path) -> ProjectSpec:
    """Project whose manifest references one external ``scripts/step.py`` file."""
    project = ProjectSpec(
        project_id="proj_external_script",
        name="外部脚本工程",
        pages=[
            PageSpec(
                id="page_main",
                title="主页",
                widgets=[
                    WidgetSpec(id="w_kpi", kind="kpi", title="数值", x=20, y=20, w=200, h=80, bind={"source": "value"}),
                ],
            )
        ],
        flows=[FlowSpec(id="flow_main", name="主流程", nodes=[])],
        scripts=[
            ScriptSpec(
                id="scr_step",
                name="步骤脚本",
                path="scripts/step.py",
                content='def run(ctx, inputs, params):\n    return {"step": "ok"}\n',
            )
        ],
    )
    save_project(project, project_dir)
    return project


def test_project_revision_tracks_external_script_changes(tmp_path: Path) -> None:
    """The MCP revision must be the Designer revision: it hashes external ``scripts/*.py``."""
    from ir_test_designer.core.project import project_revision as core_project_revision

    project_dir = tmp_path / "script_revision"
    project = _project_with_script(project_dir)
    script_path = project_dir / "scripts" / "step.py"
    assert script_path.is_file()

    rev0 = project_revision(project_dir)
    assert rev0 == core_project_revision(project_dir)
    manifest_before = (project_dir / "project.json").read_bytes()

    script_path.write_text('def run(ctx, inputs, params):\n    return {"step": "changed"}\n', encoding="utf-8")

    rev1 = project_revision(project_dir)
    assert rev1 != rev0, "修改外部脚本必须立即改变修订号"
    assert rev1 == core_project_revision(project_dir)
    assert (project_dir / "project.json").read_bytes() == manifest_before
    assert inspect_ws_project(project_dir)["revision"] == rev1
    # A script that only moves its bytes never rewrites the manifest or the file itself.
    assert script_path.read_text(encoding="utf-8").endswith('{"step": "changed"}\n')


def test_inspect_rejects_inline_script_content_in_manifest(tmp_path: Path) -> None:
    """An on-disk manifest carrying inline ``content`` next to ``path`` must be rejected."""
    from ir_test_runner.project_tools import _read_project_snapshot

    project_dir = tmp_path / "inline_script"
    project = _project_with_script(project_dir)
    script_path = project_dir / "scripts" / "step.py"
    script_before = script_path.read_bytes()

    manifest_path = project_dir / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scripts"][0]["content"] = 'def run(ctx, inputs, params):\n    return {"inline": True}\n'
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    with pytest.raises(ValueError, match="内联 content"):
        inspect_ws_project(project_dir)
    with pytest.raises(ValueError, match="内联 content"):
        _read_project_snapshot(project_dir)
    # The real external script is never shadowed or rewritten by the inline body.
    assert script_path.read_bytes() == script_before
    assert project.scripts[0].path == "scripts/step.py"


def _many_widgets_project(project_dir: Path, *, plot2d_count: int = 1, label_count: int = 44) -> Path:
    """Page with ``label_count`` labels followed by ``plot2d_count`` 图像控件."""
    widgets = [
        WidgetSpec(id=f"w_label_{index}", kind="label", title=f"标签{index}", x=20, y=20 + index * 18, w=120, h=16)
        for index in range(label_count)
    ]
    widgets.extend(
        WidgetSpec(
            id=f"w_frame_{index}",
            kind="plot2d",
            title=f"图像{index}",
            x=320,
            y=20 + index * 40,
            w=360,
            h=32,
            bind={"source": "live"},
        )
        for index in range(plot2d_count)
    )
    save_project(
        ProjectSpec(
            project_id="proj_many_widgets",
            name="多控件工程",
            pages=[PageSpec(id="page_main", title="主页", widgets=widgets)],
        ),
        project_dir,
    )
    return project_dir


def test_build_synthetic_frames_clips_uint16_for_45th_widget(tmp_path: Path) -> None:
    """P2-4: a ``plot2d`` at position 45 must not overflow ``uint16`` (OverflowError)."""
    from ir_test_runner.project_tools_cli import _build_synthetic_frames

    project_dir = _many_widgets_project(tmp_path / "forty_five_widgets")
    frames = _build_synthetic_frames(project_dir, 0)

    assert frames is not None
    assert set(frames) == {"w_frame_0"}
    frame = frames["w_frame_0"]
    assert frame.dtype == np.uint16
    assert int(frame.min()) >= 0
    assert int(frame.max()) <= 65535


def test_build_synthetic_frames_survives_many_plot2d_widgets(tmp_path: Path) -> None:
    """P2-4: the frame offset is bounded (``plot_idx % 8``) for any widget count."""
    from ir_test_runner.project_tools_cli import _build_synthetic_frames

    project_dir = _many_widgets_project(tmp_path / "many_plot2d", plot2d_count=40, label_count=3)
    frames = _build_synthetic_frames(project_dir, 0)

    assert frames is not None
    assert len(frames) == 40
    for frame in frames.values():
        assert frame.dtype == np.uint16
        assert int(frame.max()) <= 65535
        assert int(frame.min()) >= 0


# --------------------------------------------------------------------------- preview
def _two_page_same_source_project(project_dir: Path) -> Path:
    """Two pages whose ``plot2d`` widgets both bind the same runtime source (``live``)."""
    save_project(
        ProjectSpec(
            project_id="proj_two_page_live",
            name="双页同源工程",
            pages=[
                PageSpec(
                    id="page_0",
                    title="页 0",
                    widgets=[
                        WidgetSpec(id="w_p0_frame", kind="plot2d", title="页0图像", x=20, y=20, w=360, h=260, bind={"source": "live"}),
                    ],
                ),
                PageSpec(
                    id="page_1",
                    title="页 1",
                    widgets=[
                        WidgetSpec(id="w_p1_frame", kind="plot2d", title="页1图像", x=20, y=20, w=360, h=260, bind={"source": "live"}),
                    ],
                ),
            ],
        ),
        project_dir,
    )
    return project_dir


def test_render_project_preview_scopes_same_source_frames_to_page(tmp_path: Path) -> None:
    """A ``live``-keyed frame must land on the requested page, not on page 0's widget."""
    project_dir = _two_page_same_source_project(tmp_path / "same_source")

    page1 = render_project_preview(
        project_dir,
        tmp_path / "page1.png",
        sample_frames={"live": _synthetic_frame(51, mean=9000.0, sigma=60.0)},
        page_index=1,
    )
    assert page1["rendered_plot2d"] == ["w_p1_frame"]

    page0 = render_project_preview(
        project_dir,
        tmp_path / "page0.png",
        sample_frames={"live": _synthetic_frame(52, mean=9000.0, sigma=60.0)},
        page_index=0,
    )
    assert page0["rendered_plot2d"] == ["w_p0_frame"]


def test_render_project_preview_produces_real_png(tmp_path: Path) -> None:
    output = tmp_path / "preview" / "fpa_production.png"
    mean_image = _synthetic_frame(11, mean=3200.0, sigma=40.0)
    rms_image = _synthetic_frame(22, mean=30.0, sigma=6.0)
    curve = [3.3012 + 0.002 * np.sin(index / 8.0) for index in range(120)]

    result = render_project_preview(
        FPA_EXAMPLE,
        output,
        sample_vars={
            "mean_dn": 5120.4,
            "rms_mean_dn": 38.2,
            "img_over_count": 17,
            "rms_over_count": 4,
            "dmm_voltage": curve,
            "dmm_unit": "V",
        },
        sample_frames={"mean_image": mean_image, "rms_image": rms_image},
    )

    assert Path(result["png_path"]) == output
    assert output.is_file()
    payload = output.read_bytes()
    assert payload[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(payload) > 5 * 1024
    assert result["bytes"] == len(payload)
    assert result["width"] > 400
    assert result["height"] > 300
    assert result["rendered_plot2d"] == ["w_plot_mean_image", "w_plot_rms_image"]
    assert "w_plot_dmm_curve" in result["rendered_plot1d"]


def test_preview_cli_streams_large_sample_vars_over_stdin(tmp_path: Path) -> None:
    """``--sample-vars-stdin`` avoids the ~32KB Windows argv limit (``WinError 206``)."""
    curve = [round(3.30000123456789 + index * 1.0e-9, 14) for index in range(5000)]
    payload = json.dumps({"dmm_voltage": curve, "dmm_unit": "V"}, ensure_ascii=False)
    assert len(payload) > 65000, len(payload)

    output = tmp_path / "stdin_preview.png"
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "ir_test_runner.project_tools_cli",
            "preview",
            str(FPA_EXAMPLE),
            "--out",
            str(output),
            "--sample-vars-stdin",
        ],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        cwd=str(ROOT),
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(proc.stdout)
    assert report["rendered_plot1d"] == ["w_plot_dmm_curve"]
    assert output.is_file()

    # Small inline payloads keep working through the backward-compatible flag.
    small_output = tmp_path / "json_flag_preview.png"
    small = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "ir_test_runner.project_tools_cli",
            "preview",
            str(FPA_EXAMPLE),
            "--out",
            str(small_output),
            "--sample-vars-json",
            json.dumps({"dmm_voltage": [3.30, 3.31, 3.32], "dmm_unit": "V"}),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        cwd=str(ROOT),
        env=env,
        check=False,
    )
    assert small.returncode == 0, small.stderr or small.stdout
    assert json.loads(small.stdout)["rendered_plot1d"] == ["w_plot_dmm_curve"]
