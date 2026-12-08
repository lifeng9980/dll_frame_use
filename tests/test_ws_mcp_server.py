"""Tests for the thin local stdio MCP server (`ws_mcp_server.py`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from ir_test_runner import ws_mcp_server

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

    val = ws_mcp_server.validate_ws_project(str(FPA_EXAMPLE))
    assert val["ok"] is True
    assert val["errors"] == []


def test_render_ws_preview_generates_png_with_sample_data(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    out_png = tmp_path / "mcp_preview.png"
    res = ws_mcp_server.render_ws_preview(
        str(FPA_EXAMPLE),
        str(out_png),
        page_index=0,
        dark=False,
        sample_vars_json=json.dumps({"mean_dn": 31750.0, "rms_mean_dn": 48.2, "dmm_voltage": 0.9621}),
        include_synthetic_frames=True,
    )
    assert out_png.is_file()
    assert out_png.stat().st_size > 5000
    assert res["width"] > 0 and res["height"] > 0
    assert len(res["rendered_plot2d"]) == 2


def test_apply_ws_project_edits_atomic_and_validation_gated(tmp_path: Path) -> None:
    proj_copy = tmp_path / "proj"
    shutil.copytree(FPA_EXAMPLE, proj_copy)
    before_text = (proj_copy / "project.json").read_text(encoding="utf-8")

    # 1. Valid edit: update parameter default and widget title -> saved=True
    ok_res = ws_mcp_server.apply_ws_project_edits(
        str(proj_copy),
        json.dumps([
            {"op": "update_parameter", "name": "manual_wait_s", "default": 5},
            {"op": "update_widget", "widget_id": "w_kpi_mean_dn", "patch": {"title": "均值 DN (已更新)"}},
        ]),
    )
    assert ok_res["saved"] is True
    assert ok_res["validation"]["ok"] is True
    inspected = ws_mcp_server.inspect_ws_project(str(proj_copy))
    params = {p["name"]: p["default"] for p in inspected["parameters"]}
    assert params["manual_wait_s"] == 5

    # 2. Invalid edit: add button referencing non-existent flow -> saved=False, disk unchanged
    saved_text = (proj_copy / "project.json").read_text(encoding="utf-8")
    assert saved_text != before_text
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
    assert (proj_copy / "project.json").read_text(encoding="utf-8") == saved_text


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
