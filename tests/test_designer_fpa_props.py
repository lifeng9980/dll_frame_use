"""Designer Property Inspector FPA/DMM metadata + project_tools CLI (offscreen, no hardware)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import WidgetSpec, load_project
from ir_test_designer.gui import property_view
from ir_test_designer.gui.property_view import PropertyTreeView
from ir_test_runner.project_tools import DMM_MODE_UNITS

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
FPA_PROJECT = EXAMPLES / "ws1000-fpa-production"
REAL_BENCH_PROJECT = EXAMPLES / "ws1000-real-bench"
CLI_MODULE = "ir_test_runner.project_tools_cli"


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _inspector(project=None) -> PropertyTreeView:
    _app()
    view = PropertyTreeView(create_default_registry())
    if project is not None:
        view.set_project(project)
    return view


def _dmm_widgets(project):
    return [
        (page, widget)
        for page in project.pages
        for widget in page.widgets
        if (widget.bind or {}).get("source") == "dmm_voltage"
    ]


def _summary_row_count(view: PropertyTreeView) -> int:
    for index in range(view.topLevelItemCount()):
        group = view.topLevelItem(index)
        if group.text(0) == property_view.SOURCE_SUMMARY_GROUP:
            return group.childCount()
    return 0


# ------------------------------------------------------- resolved DMM mode badge


@pytest.mark.parametrize("project_dir", [REAL_BENCH_PROJECT, FPA_PROJECT], ids=["real-bench", "fpa-production"])
def test_inspector_resolves_bound_dmm_source_mode(project_dir: Path) -> None:
    project = load_project(project_dir)
    bound = _dmm_widgets(project)
    assert bound, f"{project_dir.name} 没有绑定 dmm_voltage 的控件"

    view = _inspector(project)
    for page, widget in bound:
        view.inspect_widget(widget, page_id=page.id)
        label = view._editors[property_view.SOURCE_SUMMARY_KEY]
        assert label.isReadOnly()
        assert label.text() == "数据源: dmm_voltage · DMM 档位: diode (V)"
        assert label.toolTip() == label.text()
        assert _summary_row_count(view) == 1


def test_inspector_summary_resolves_props_source_and_reports_unresolved() -> None:
    project = load_project(FPA_PROJECT)
    view = _inspector(project)

    from_props = WidgetSpec(id="w_props", kind="kpi", title="props 数据源", props={"source": "dmm_voltage"})
    view.inspect_widget(from_props)
    assert view._editors[property_view.SOURCE_SUMMARY_KEY].text() == (
        "数据源: dmm_voltage · DMM 档位: diode (V)")

    unknown = WidgetSpec(id="w_unknown", kind="kpi", title="未知源", bind={"source": "mean_dn"})
    view.inspect_widget(unknown)
    assert view._editors[property_view.SOURCE_SUMMARY_KEY].text() == (
        "数据源: mean_dn · DMM 档位: 未解析（流程中没有写入该变量的 dmm.read 节点）")

    numpy_bound = WidgetSpec(id="w_num", kind="number_input", title="数值", bind={"source": "vars.target_c"})
    view.inspect_widget(numpy_bound)
    text = view._editors[property_view.SOURCE_SUMMARY_KEY].text()
    assert text.startswith("数据源: vars.target_c · DMM 档位: ")


def test_inspector_without_project_or_source_hides_the_summary() -> None:
    unbound = WidgetSpec(id="w_plain", kind="kpi", title="无数据源")
    view = _inspector()
    view.inspect_widget(unbound)
    assert property_view.SOURCE_SUMMARY_KEY not in view._editors
    assert _summary_row_count(view) == 0

    bound = WidgetSpec(id="w_bound", kind="kpi", title="绑定", bind={"source": "dmm_voltage"})
    view.inspect_widget(bound)
    assert view._editors[property_view.SOURCE_SUMMARY_KEY].text() == (
        "数据源: dmm_voltage · DMM 档位: 无法解析（属性检查器未绑定工程）")


def test_set_project_refreshes_the_resolved_summary() -> None:
    project = load_project(FPA_PROJECT)
    view = _inspector()
    widget = _dmm_widgets(project)[0][1]
    view.inspect_widget(widget)

    assert "无法解析" in view._editors[property_view.SOURCE_SUMMARY_KEY].text()

    view.set_project(project)
    assert view._editors[property_view.SOURCE_SUMMARY_KEY].text() == (
        "数据源: dmm_voltage · DMM 档位: diode (V)")


def test_dmm_mode_table_matches_the_runner_contract() -> None:
    assert property_view._DMM_MODE_UNITS == DMM_MODE_UNITS


# ------------------------------------------------------------ metadata editors


def test_inspector_edits_props_unit_for_measurement_widgets() -> None:
    project = load_project(FPA_PROJECT)
    view = _inspector(project)
    kpi = next(widget for _page, widget in _dmm_widgets(project) if widget.kind == "kpi")
    view.inspect_widget(kpi)

    editor = view._editors["unit"]
    assert editor.text() == "V"
    editor.setText("DN")
    editor.editingFinished.emit()

    assert kpi.props["unit"] == "DN"
    assert view._editors["unit"].text() == "DN"

    for kind in ("plot1d", "number_input"):
        widget = WidgetSpec(id=f"w_{kind}", kind=kind, title=f"{kind} 控件")
        view.inspect_widget(widget)
        assert "unit" in view._editors, f"{kind} 缺少单位编辑器"
        view._editors["unit"].setText("ms")
        view._editors["unit"].editingFinished.emit()
        assert widget.props["unit"] == "ms"

    view.inspect_widget(WidgetSpec(id="w_btn", kind="button", title="按钮"))
    assert "unit" not in view._editors


def test_inspector_edits_props_gate_action_for_buttons() -> None:
    project = load_project(FPA_PROJECT)
    view = _inspector(project)
    button = next(
        page_widget
        for page in project.pages
        for page_widget in page.widgets
        if page_widget.kind == "button" and (page_widget.props or {}).get("gate_action") == "pass"
    )
    view.inspect_widget(button)

    combo = view._editors["gate_action"]
    assert combo.currentData() == "pass"
    assert combo.itemText(combo.findData("")) == "无"
    assert [combo.itemData(i) for i in range(combo.count())] == [
        "", "pass", "retry", "skip", "fail", "toggle_pause", "cancel"]

    combo.setCurrentIndex(combo.findData("fail"))
    assert button.props["gate_action"] == "fail"

    view._editors["gate_action"].setCurrentIndex(view._editors["gate_action"].findData(""))
    assert button.props["gate_action"] == ""

    view.inspect_widget(WidgetSpec(id="w_kpi", kind="kpi", title="KPI"))
    assert "gate_action" not in view._editors


# ------------------------------------------------------------------------- CLI


def _cli(*args: str, timeout: float = 180.0) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "QT_QPA_PLATFORM": "offscreen",
        "PYTHONIOENCODING": "utf-8",
    }
    return subprocess.run(
        [sys.executable, "-m", CLI_MODULE, *args],
        cwd=ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=timeout,
    )


def test_cli_inspect_prints_project_json() -> None:
    result = _cli("inspect", str(FPA_PROJECT))

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["project_id"] == "proj_ws1000_fpa_production"
    assert payload["pages"] and payload["flows"]
    assert any(binding["variable"] == "dmm_voltage" and binding["mode"] == "diode"
               for binding in payload["dmm_bindings"])


def test_cli_validate_exit_code_matches_the_report() -> None:
    healthy = _cli("validate", str(REAL_BENCH_PROJECT))
    assert healthy.returncode == 0, healthy.stderr
    assert json.loads(healthy.stdout)["ok"] is True

    result = _cli("validate", str(FPA_PROJECT))
    payload = json.loads(result.stdout)
    assert set(payload) == {"ok", "errors", "warnings", "summary"}
    assert result.returncode == (0 if payload["ok"] else 1), result.stderr
    assert payload["summary"]["project_dir"].endswith("ws1000-fpa-production")


def test_cli_preview_writes_a_real_png(tmp_path: Path) -> None:
    output = tmp_path / "cli" / "fpa_preview.png"
    result = _cli("preview", str(FPA_PROJECT), "--out", str(output), "--dark")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert Path(payload["png_path"]) == output
    data = output.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(data) > 5 * 1024
    assert payload["bytes"] == len(data)
    assert payload["width"] > 400 and payload["height"] > 300


def test_cli_import_does_not_load_qt() -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    code = (
        "import sys\n"
        f"import {CLI_MODULE}\n"
        "qt = sorted(m for m in sys.modules if m.split('.')[0] in ('PySide6', 'silx'))\n"
        "print(','.join(qt))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
