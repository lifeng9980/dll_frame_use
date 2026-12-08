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
            "validate_ws_project",
            "render_ws_preview",
            "apply_ws_project_edits",
        }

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
