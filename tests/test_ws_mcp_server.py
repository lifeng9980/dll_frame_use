"""Tests for the thin local stdio MCP server (`ws_mcp_server.py`) and review hardening."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from ir_test_runner import ws_mcp_server
from ir_test_runner.project_tools import project_revision, render_project_preview

REPO_ROOT = Path(__file__).resolve().parents[1]
FPA_EXAMPLE = REPO_ROOT / "examples" / "ws1000-fpa-production"


def test_ws_mcp_server_import_is_zero_qt() -> None:
    code = (
        "import sys, ir_test_runner.ws_mcp_server; "
        "bad = [m for m in sys.modules if m.startswith(('PySide6', 'silx', 'ir_test_designer.gui'))]; "
        "assert not bad, bad"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_list_inspect_and_validate_tools() -> None:
    mods = ws_mcp_server.list_ws_modules()
    assert mods["count"] >= 25
    ids = {m["module_id"] for m in mods["modules"]}
    assert {"flow.manual_gate", "analysis.frame_stats", "analysis.kb_nuc", "file.export_fpa_report"} <= ids

    inspected = ws_mcp_server.inspect_ws_project(str(FPA_EXAMPLE))
    assert inspected["project_id"] == "proj_ws1000_fpa_production"
    assert len(inspected["pages"]) == 3
    assert len(inspected["revision"]) == 64

    val = ws_mcp_server.validate_ws_project(str(FPA_EXAMPLE))
    assert val["ok"] is True
    assert val["errors"] == []


def test_preview_cannot_overwrite_project_manifest(tmp_path: Path) -> None:
    proj_copy = tmp_path / "proj"
    shutil.copytree(FPA_EXAMPLE, proj_copy)
    manifest = proj_copy / "project.json"
    before_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="png|工程目录"):
        render_project_preview(proj_copy, manifest)
    with pytest.raises(ValueError, match="工程目录"):
        render_project_preview(proj_copy, proj_copy / "inside.png")

    assert hashlib.sha256(manifest.read_bytes()).hexdigest() == before_sha


def test_concurrent_edits_detect_revision_conflict_and_preserve_scripts(tmp_path: Path) -> None:
    proj_copy = tmp_path / "proj"
    shutil.copytree(FPA_EXAMPLE, proj_copy)
    # Add an untouched script file inside the project directory to verify manifest edits don't touch it.
    scripts_dir = proj_copy / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    script_file = scripts_dir / "helper.py"
    script_file.write_text("def run(ctx, vars, params):\n    return {'ok': True}\n", encoding="utf-8")
    before_script = script_file.read_text(encoding="utf-8")

    # Both editors inspect at rev0.
    rev0 = ws_mcp_server.inspect_ws_project(str(proj_copy))["revision"]

    # Editor 1 changes a button title -> succeeds with rev1.
    res1 = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([{"op": "update_widget", "widget_id": "w_btn_room_check", "patch": {"title": "启动产测"}}]),
        expected_revision=rev0,
    )
    assert res1["saved"] is True
    assert res1["conflict"] is False
    rev1 = res1["revision"]
    assert rev1 != rev0

    # Editor 2 submits using stale rev0 -> receives conflict=True, Editor 1's edit stays intact.
    conflict_res = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([{"op": "update_widget", "widget_id": "w_plot_dmm_curve", "patch": {"bind": {"source": "dmm_voltgae"}}}]),
        expected_revision=rev0,
    )
    assert conflict_res["saved"] is False
    assert conflict_res["conflict"] is True
    assert conflict_res["current_revision"] == rev1

    # Editor 2 re-reads rev1 and replays its edit -> succeeds, warns about typo'd source, BOTH edits survive!
    res2 = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([{"op": "update_widget", "widget_id": "w_plot_dmm_curve", "patch": {"bind": {"source": "dmm_voltgae"}}}]),
        expected_revision=rev1,
    )
    assert res2["saved"] is True
    assert any("dmm_voltgae" in w for w in res2["validation"]["warnings"])

    final_info = ws_mcp_server.inspect_ws_project(str(proj_copy))
    widgets = {w["id"]: w for p in final_info["pages"] for w in p["widgets"]}
    assert widgets["w_btn_room_check"]["title"] == "启动产测"
    assert widgets["w_plot_dmm_curve"]["bind"]["source"] == "dmm_voltgae"
    assert script_file.read_text(encoding="utf-8") == before_script


def test_unknown_patch_field_and_dangling_flow_rejected(tmp_path: Path) -> None:
    proj_copy = tmp_path / "proj"
    shutil.copytree(FPA_EXAMPLE, proj_copy)
    before_rev = project_revision(proj_copy)

    # Typo'd patch key 'lable' must raise ValueError instead of silently succeeding.
    with pytest.raises(ValueError, match="未知字段.*lable"):
        ws_mcp_server.apply_ws_project_edits(
            str(proj_copy),
            json.dumps([{"op": "update_widget", "widget_id": "w_kpi_mean_dn", "patch": {"lable": "错字段"}}]),
        )

    # Invalid dangling flow_id is rejected without mutating disk.
    bad_res = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([
            {
                "op": "add_widget",
                "page_id": "page_fpa_summary",
                "widget": {
                    "id": "w_bad_btn",
                    "kind": "button",
                    "title": "坏按钮",
                    "x": 20,
                    "y": 500,
                    "w": 120,
                    "h": 36,
                    "bind": {"flow_id": "flow_does_not_exist"},
                },
            }
        ]),
    )
    assert bad_res["saved"] is False
    assert bad_res["validation"]["ok"] is False
    assert project_revision(proj_copy) == before_rev


def test_concurrent_render_ws_preview_in_isolated_offscreen_subprocesses(monkeypatch) -> None:
    # Even if the parent desktop shell set QT_QPA_PLATFORM=windows, subprocess forces offscreen.
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    before_rev = project_revision(FPA_EXAMPLE)

    def _render_page(page_idx: int) -> dict:
        return ws_mcp_server.render_ws_preview(
            str(FPA_EXAMPLE),
            page_index=page_idx,
            dark=(page_idx == 1),
            sample_vars_json=json.dumps({"mean_dn": 31750.0, "rms_mean_dn": 48.2, "dmm_voltage": 0.9621}),
            include_synthetic_frames=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f0 = pool.submit(_render_page, 0)
        f1 = pool.submit(_render_page, 1)
        r0 = f0.result(timeout=60)
        r1 = f1.result(timeout=60)

    for res in (r0, r1):
        png = Path(res["png_path"])
        assert png.is_file()
        assert png.stat().st_size > 5000
        assert png.suffix.lower() == ".png"
        assert res["width"] > 0 and res["height"] > 0
        # Ensure preview landed outside the project directory.
        with pytest.raises(ValueError):
            png.resolve().relative_to(FPA_EXAMPLE.resolve())
        png.unlink(missing_ok=True)

    assert len(r0["rendered_plot2d"]) == 2
    assert len(r1["rendered_plot2d"]) == 1
    assert project_revision(FPA_EXAMPLE) == before_rev


def test_edit_ws_project_with_external_script_file_keeps_script_untouched(tmp_path: Path) -> None:
    """Editing a project that owns ``scripts/*.py`` validates in place and never rewrites them."""
    proj_copy = tmp_path / "proj"
    shutil.copytree(FPA_EXAMPLE, proj_copy)
    scripts_dir = proj_copy / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    step_script = scripts_dir / "step.py"
    step_script.write_text(
        '"""外部脚本: 由工程清单引用，编辑工程不得覆盖它。"""\n\n\ndef run(ctx, inputs, params):\n    return {"step": "ok"}\n',
        encoding="utf-8",
    )
    before_script = step_script.read_bytes()

    manifest_path = proj_copy / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scripts"] = [
        {"id": "scr_step", "name": "步骤脚本", "path": "scripts/step.py", "entry": "run"}
    ]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    rev0 = ws_mcp_server.inspect_ws_project(str(proj_copy))["revision"]
    assert ws_mcp_server.validate_ws_project(str(proj_copy))["ok"] is True

    result = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([{"op": "update_widget", "widget_id": "w_btn_room_check", "patch": {"title": "带外部脚本"}}]),
        expected_revision=rev0,
    )

    assert result["saved"] is True, result
    assert result["conflict"] is False
    assert result["validation"]["ok"] is True, result["validation"]
    assert result["validation"]["errors"] == []
    assert step_script.read_bytes() == before_script
    inspected = ws_mcp_server.inspect_ws_project(str(proj_copy))
    assert [s["path"] for s in inspected["scripts"]] == ["scripts/step.py"]
    widgets = {w["id"]: w for p in inspected["pages"] for w in p["widgets"]}
    assert widgets["w_btn_room_check"]["title"] == "带外部脚本"


def _two_page_same_source_project(tmp_path: Path) -> Path:
    """Two pages whose ``plot2d`` widgets both bind the same runtime source (``live``)."""
    from ir_test_designer.core.project import PageSpec, ProjectSpec, WidgetSpec, save_project

    project_dir = tmp_path / "same_source"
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
                        WidgetSpec(id="w_p0_kpi", kind="kpi", title="页0数值", x=400, y=20, w=160, h=80, bind={"source": "live"}),
                    ],
                ),
                PageSpec(
                    id="page_1",
                    title="页 1",
                    widgets=[
                        WidgetSpec(id="w_p1_frame", kind="plot2d", title="页1图像", x=20, y=20, w=360, h=260, bind={"source": "live"}),
                        WidgetSpec(id="w_p1_kpi", kind="kpi", title="页1数值", x=400, y=20, w=160, h=80, bind={"source": "live"}),
                    ],
                ),
            ],
        ),
        project_dir,
    )
    return project_dir


def test_render_ws_preview_synthetic_frames_target_requested_page(tmp_path: Path) -> None:
    """Page 1 must get its own frame when page 0 binds the same ``live`` source."""
    project_dir = _two_page_same_source_project(tmp_path)

    page1 = ws_mcp_server.render_ws_preview(
        str(project_dir), page_index=1, include_synthetic_frames=True
    )
    try:
        assert page1["rendered_plot2d"] == ["w_p1_frame"]
        assert Path(page1["png_path"]).is_file()
    finally:
        Path(page1["png_path"]).unlink(missing_ok=True)

    page0 = ws_mcp_server.render_ws_preview(
        str(project_dir), page_index=0, include_synthetic_frames=True
    )
    try:
        assert page0["rendered_plot2d"] == ["w_p0_frame"]
    finally:
        Path(page0["png_path"]).unlink(missing_ok=True)


def test_render_ws_preview_streams_large_sample_vars_without_argv_limit(tmp_path: Path) -> None:
    """A ~65k-character curve payload must travel over stdin (no Windows ``WinError 206``)."""
    curve = [round(3.30000123456789 + index * 1.0e-9, 14) for index in range(5000)]
    sample_vars_json = json.dumps(
        {"dmm_voltage": curve, "dmm_unit": "V", "mean_dn": 5120.4, "rms_mean_dn": 38.2},
        ensure_ascii=False,
    )
    assert len(sample_vars_json) > 65000, len(sample_vars_json)

    result = ws_mcp_server.render_ws_preview(
        str(FPA_EXAMPLE), page_index=0, sample_vars_json=sample_vars_json
    )
    try:
        png = Path(result["png_path"])
        assert png.is_file()
        assert png.stat().st_size > 5000
        assert result["rendered_plot1d"] == ["w_plot_dmm_curve"]
    finally:
        Path(result["png_path"]).unlink(missing_ok=True)


def _project_with_external_script(tmp_path: Path, *, inline_content: bool = False) -> tuple[Path, Path]:
    """Copy the FPA example and declare an external ``scripts/step.py`` in its manifest."""
    proj_copy = tmp_path / "proj"
    shutil.copytree(FPA_EXAMPLE, proj_copy)
    scripts_dir = proj_copy / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    step_script = scripts_dir / "step.py"
    step_script.write_text(
        '"""外部脚本"""\n\n\ndef run(ctx, inputs, params):\n    return {"step": "ok"}\n',
        encoding="utf-8",
    )
    entry: dict = {"id": "scr_step", "name": "步骤脚本", "path": "scripts/step.py", "entry": "run"}
    if inline_content:
        entry["content"] = 'def run(ctx, inputs, params):\n    return {"inline": True}\n'
    manifest_path = proj_copy / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scripts"] = [entry]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return proj_copy, step_script


def test_apply_ws_project_edits_rejects_inline_script_content(tmp_path: Path) -> None:
    """P2-5: an on-disk manifest with inline script ``content`` is rejected, not honoured."""
    proj_copy, step_script = _project_with_external_script(tmp_path, inline_content=True)
    script_before = step_script.read_bytes()
    manifest_before = (proj_copy / "project.json").read_bytes()

    with pytest.raises(ValueError, match="内联 content"):
        ws_mcp_server.inspect_ws_project(str(proj_copy))
    with pytest.raises(ValueError, match="内联 content"):
        ws_mcp_server.apply_ws_project_edits(
            str(proj_copy),
            json.dumps([{"op": "update_widget", "widget_id": "w_btn_room_check", "patch": {"title": "内联脚本"}}]),
        )
    assert step_script.read_bytes() == script_before
    assert (proj_copy / "project.json").read_bytes() == manifest_before


def test_external_script_change_bumps_revision_and_blocks_stale_edit(tmp_path: Path) -> None:
    """Script edits move the shared revision: a stale ``expected_revision`` must conflict."""
    proj_copy, step_script = _project_with_external_script(tmp_path)
    rev0 = ws_mcp_server.inspect_ws_project(str(proj_copy))["revision"]
    manifest_before = (proj_copy / "project.json").read_bytes()

    changed_script = '"""外部脚本"""\n\n\ndef run(ctx, inputs, params):\n    return {"step": "changed"}\n'
    step_script.write_text(changed_script, encoding="utf-8")

    rev1 = ws_mcp_server.inspect_ws_project(str(proj_copy))["revision"]
    assert rev1 != rev0, "外部脚本变更必须立即改变修订号"
    assert (proj_copy / "project.json").read_bytes() == manifest_before

    stale = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([{"op": "update_widget", "widget_id": "w_btn_room_check", "patch": {"title": "旧修订编辑"}}]),
        expected_revision=rev0,
    )
    assert stale["saved"] is False
    assert stale["conflict"] is True
    assert stale["current_revision"] == rev1
    assert step_script.read_text(encoding="utf-8") == changed_script

    refreshed = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([{"op": "update_widget", "widget_id": "w_btn_room_check", "patch": {"title": "新修订编辑"}}]),
        expected_revision=rev1,
    )
    assert refreshed["saved"] is True, refreshed
    assert refreshed["previous_revision"] == rev1
    assert step_script.read_text(encoding="utf-8") == changed_script


def test_render_ws_preview_with_plot2d_at_45th_widget(tmp_path: Path) -> None:
    """P2-4: synthetic frames still render when a ``plot2d`` sits at widget 45."""
    from ir_test_designer.core.project import PageSpec, ProjectSpec, WidgetSpec, save_project

    widgets = [
        WidgetSpec(id=f"w_label_{index}", kind="label", title=f"标签{index}", x=20, y=20 + index * 18, w=120, h=16)
        for index in range(44)
    ]
    widgets.append(
        WidgetSpec(id="w_frame_45", kind="plot2d", title="第45个控件", x=320, y=20, w=360, h=260, bind={"source": "live"})
    )
    project_dir = tmp_path / "widget_45"
    save_project(
        ProjectSpec(
            project_id="proj_widget_45",
            name="第45个控件工程",
            pages=[PageSpec(id="page_main", title="主页", widgets=widgets)],
        ),
        project_dir,
    )

    result = ws_mcp_server.render_ws_preview(str(project_dir), page_index=0, include_synthetic_frames=True)
    try:
        assert result["rendered_plot2d"] == ["w_frame_45"]
        assert Path(result["png_path"]).is_file()
    finally:
        Path(result["png_path"]).unlink(missing_ok=True)


def test_mcp_edit_lock_serialises_with_the_designer_lock(tmp_path: Path) -> None:
    """The MCP tools must take the Designer's lock, not a second disjoint one."""
    import threading
    import time

    from ir_test_designer.core.project import project_write_lock as designer_lock
    from ir_test_runner.project_tools import _project_write_lock as mcp_lock

    proj_copy, _step_script = _project_with_external_script(tmp_path)
    holding = threading.Event()
    released = threading.Event()

    def _hold_designer_lock() -> None:
        with designer_lock(proj_copy):
            holding.set()
            time.sleep(0.5)
        released.set()

    holder = threading.Thread(target=_hold_designer_lock, daemon=True)
    holder.start()
    try:
        assert holding.wait(10), "Designer 锁未能获取"
        start = time.monotonic()
        with mcp_lock(proj_copy):
            waited = time.monotonic() - start
    finally:
        holder.join(10)

    assert released.is_set()
    assert waited >= 0.25, f"MCP 锁未与 Designer 锁互斥（仅等待 {waited:.3f}s）"


def test_mcp_stdio_handshake_lists_and_calls_tools() -> None:
    """Real stdio JSON-RPC handshake against ``python -m ir_test_runner.ws_mcp_server``."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "ir_test_runner.ws_mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        def _send(msg: dict) -> None:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        _send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        })
        init_resp = json.loads(proc.stdout.readline())
        assert init_resp["id"] == 1
        assert "result" in init_resp

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        list_resp = json.loads(proc.stdout.readline())
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        assert tool_names == {
            "list_ws_modules",
            "inspect_ws_project",
            "inspect_detector_profile",
            "validate_ws_project",
            "render_ws_preview",
            "apply_ws_project_edits",
            "test_ws_script",
        }
        assert len(list_resp["result"]["tools"]) == 7

        _send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "validate_ws_project",
                "arguments": {"project_dir": str(FPA_EXAMPLE)},
            },
        })
        call_resp = json.loads(proc.stdout.readline())
        assert call_resp["id"] == 3
        assert call_resp["result"].get("isError") is not True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
