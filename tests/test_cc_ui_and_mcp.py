"""Detector CC UI layer: opt-in ``props.on_commit``, Designer row, profile inspector, layout.

Covers the universal Detector CC command layer from the UI/tooling side:

* Runner: ``on_commit`` defaults **off** so a wheel tick / arrow key never spams a serial
  command; only an explicit operator commit (Enter/focus loss, item activation, click,
  slider release) dispatches ``bind.flow``.
* Designer: ``提交时触发流程`` (``props.on_commit``) is offered for input widgets only.
* Project Tools/MCP: ``inspect_detector_profile`` lists every ``0x52`` field (+
  ``integration_mode``) of a ``.jsonc`` profile before a project is edited.
* Real-bench project: Tab 2 lays out the new 下发积分时间 button with zero overlap and the
  ``analysis.frame_stats`` nodes use the explicit ``img_max`` / ``rms_max`` parameters.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QSpinBox

from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ParamSpec,
    ProjectSpec,
    WidgetSpec,
    load_project,
)
from ir_test_designer.gui.property_view import (
    FPA_METADATA_GROUP,
    PropertyTreeView,
)
from ir_test_runner import ws_mcp_server
from ir_test_runner.project_tools import inspect_detector_profile
from ir_test_runner import project_tools
from ir_test_runner.ws_runner_window import WsRunnerWindow


EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "ws1000-full-bench-control"
COMMIT_LABEL = "提交时触发流程"
CANVAS_LIMITS = (1024, 680)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


# ------------------------------------------------------------------- runner side
def _commit_project(
    on_commit: bool | None,
    *,
    kind: str = "number_input",
    props: dict | None = None,
    bind: dict | None = None,
    param_name: str = "integration_us",
    extra_page: bool = False,
    project_id: str = "proj_cc_ui",
    name: str = "CC UI 测试工程",
) -> ProjectSpec:
    """Minimal project with one input widget bound to ``flow_apply`` + a runtime param."""
    widget_props: dict = {"min_val": 0, "max_val": 20000, "step": 100, "value": 5000}
    if on_commit is not None:
        widget_props["on_commit"] = on_commit
    widget_props.update(props or {})
    widget = WidgetSpec(
        id="w_in",
        kind=kind,
        title="积分时间",
        x=16,
        y=12,
        w=240,
        h=36,
        props=widget_props,
        bind=(
            dict(bind)
            if bind is not None
            else {"param_id": "prm_integration", "flow_id": "flow_apply"}
        ),
    )
    flow = FlowSpec(
        id="flow_apply",
        name="下发积分时间",
        nodes=[
            FlowNodeSpec(id="n_wait", module_id="flow.countdown", name="等待", params={"duration_ms": 1})
        ],
    )
    pages = [PageSpec(id="page_cc", title="CC 控制", widgets=[widget])]
    if extra_page:
        pages.append(PageSpec(id="page_other", title="其他页", widgets=[]))
    return ProjectSpec(
        project_id=project_id,
        name=name,
        pages=pages,
        flows=[flow],
        parameters=[ParamSpec(id="prm_integration", name=param_name, type="int", default=5000)],
    )


def _window(project: ProjectSpec, *, show: bool = True) -> WsRunnerWindow:
    _app()
    window = WsRunnerWindow(project, simulation=True)
    if show:
        # The commit guard rejects an invisible page, exactly like a hidden tab.  A shown
        # offscreen window makes the widgets `isVisible()` like on a real desktop.
        window.show()
        QApplication.processEvents()
    return window


def _record(window: WsRunnerWindow):
    return next(record for record in window.bound_widgets if record.spec.id == "w_in")


def _spy_dispatches(window: WsRunnerWindow) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def _fake_dispatch(flow_id: str, title: str) -> None:
        calls.append((flow_id, title))

    window._dispatch_flow = _fake_dispatch  # type: ignore[method-assign]
    return calls


def test_on_commit_default_false_never_dispatches_the_bound_flow() -> None:
    """Explicit clicks only: an un-flagged (or explicit false) input stays flow-free."""
    for flag in (None, False):
        window = _window(_commit_project(flag))
        try:
            calls = _spy_dispatches(window)
            record = _record(window)
            assert isinstance(record.widget, QSpinBox)
            spin = record.widget
            assert window._commit_flow_id(record.spec) == ""

            spin.setValue(int(spin.value()) + 500)
            spin.editingFinished.emit()
            assert calls == [], "on_commit=False must never dispatch bind.flow"
            assert window.session.runtime_vars["integration_us"] == int(spin.value())
            assert window.presenter.queue_snapshot() == []
        finally:
            window.close()
            QApplication.processEvents()


def test_on_commit_true_dispatches_only_on_editing_finished() -> None:
    """Spin boxes dispatch on Enter / focus loss, never on valueChanged or re-render."""
    window = _window(_commit_project(True))
    try:
        calls = _spy_dispatches(window)
        record = _record(window)
        spin = record.widget
        assert window._commit_flow_id(record.spec) == "flow_apply"

        # Wheel / arrow / typing tick: value + runtime var only, no serial dispatch.
        spin.setValue(6500)
        spin.valueChanged.emit(6500)
        assert calls == []
        assert window.session.runtime_vars["integration_us"] == 6500

        # Programmatic re-render from a live snapshot also never dispatches *and* marks
        # the widget clean, so a later focus loss can not commit the stale typed value.
        window._apply_values({"integration_us": 7200})
        assert spin.value() == 7200
        spin.editingFinished.emit()
        assert calls == [], "a snapshot re-render must never arm a commit"

        # A real operator edit followed by Enter / focus loss is the operator commit.
        spin.setValue(7300)
        spin.editingFinished.emit()
        assert calls == [("flow_apply", "积分时间")]
        assert window.session.runtime_vars["integration_us"] == 7300
        assert window.presenter.queue_snapshot() == []
    finally:
        window.close()
        QApplication.processEvents()


def test_on_commit_true_wires_combo_checkbox_and_slider_commit_signals() -> None:
    """Combo (activated), checkbox (clicked) and slider (sliderReleased) are user commits."""
    cases = (
        ("combo", {"choices": ["0", "1"], "value": "0"}),
        ("checkbox", {"checked": False}),
        ("slider", {"min_val": 0, "max_val": 100, "value": 10}),
    )
    for kind, props in cases:
        window = _window(
            _commit_project(
                True,
                kind=kind,
                props=props,
                bind={"flow_id": "flow_apply"} if kind == "checkbox" else None,
            )
        )
        try:
            calls = _spy_dispatches(window)
            widget = _record(window).widget
            if kind == "combo":
                assert isinstance(widget, QComboBox)
                widget.setCurrentIndex(1)
                assert calls == [], "setCurrentIndex is programmatic"
                widget.activated.emit(1)
            elif kind == "checkbox":
                assert widget.isChecked() is False
                widget.setChecked(True)
                assert calls == [], "setChecked is programmatic"
                widget.click()
            else:
                widget.setValue(42)
                assert calls == [], "setValue is programmatic"
                # ``ValueSlider`` wraps a real QSlider: release is the operator commit.
                release_owner = getattr(widget, "slider", widget)
                release_owner.sliderReleased.emit()
            assert calls == [("flow_apply", "积分时间")], kind
        finally:
            window.close()
            QApplication.processEvents()


def test_on_commit_true_without_bound_flow_never_dispatches() -> None:
    """``on_commit`` alone is not enough: an input without ``bind.flow`` stays inert."""
    project = _commit_project(True)
    project.pages[0].widgets[0].bind = {"param_id": "prm_integration"}
    window = _window(project)
    try:
        calls = _spy_dispatches(window)
        spin = _record(window).widget
        spin.setValue(8100)
        spin.editingFinished.emit()
        assert calls == []
        assert window.session.runtime_vars["integration_us"] == 8100
    finally:
        window.close()
        QApplication.processEvents()


# ---------------------------------------------- 6.2astra P1-2 regression probes
def test_focus_loss_after_project_switch_never_dispatches_a_stale_value() -> None:
    """Probe 1: A is focused + re-rendered, then A -> B; B must see **0** dispatches."""
    project_a = _commit_project(True, param_name="gain", project_id="proj_a", name="工程 A")
    project_b = _commit_project(True, param_name="gain", project_id="proj_b", name="工程 B")
    window = _window(project_a)
    try:
        calls = _spy_dispatches(window)
        spin = _record(window).widget
        spin.setFocus()
        QApplication.processEvents()
        assert spin.hasFocus() is True

        # A live snapshot lands in the focused box *before* the project is swapped.
        window._apply_values({"gain": 42})
        assert spin.value() == 42

        assert window.set_project(project_b) is True
        QApplication.processEvents()

        assert calls == [], "the stale A value must never dispatch on project B"
        assert window.is_running is False
        assert window.presenter.queue_snapshot() == []
        assert window.project is project_b

        # B's own widget still commits normally (the guard is not over-blocking).
        b_spin = _record(window).widget
        b_spin.setValue(1234)
        b_spin.editingFinished.emit()
        assert calls == [("flow_apply", "积分时间")]
    finally:
        window.close()
        QApplication.processEvents()


def test_enter_commit_is_not_double_fired_by_tab_switch_or_blur() -> None:
    """Probe 2: Enter dispatches once; the following tab-switch/blur must not re-fire."""
    window = _window(_commit_project(True, extra_page=True))
    try:
        calls = _spy_dispatches(window)
        spin = _record(window).widget
        spin.setFocus()
        QApplication.processEvents()

        spin.setValue(6800)
        spin.editingFinished.emit()  # Enter
        assert calls == [("flow_apply", "积分时间")]

        # Tab switch hides page 0; its focus loss must not dispatch again.
        window.tab_widget.set_current_index(1)
        QApplication.processEvents()
        spin.editingFinished.emit()
        assert len(calls) == 1
        assert spin.isVisible() is False

        # Back on page 0 a plain blur without a new edit also stays silent.
        window.tab_widget.set_current_index(0)
        QApplication.processEvents()
        assert spin.isVisible() is True
        spin.editingFinished.emit()
        assert len(calls) == 1
    finally:
        window.close()
        QApplication.processEvents()


def test_uncommitted_edit_is_dropped_on_window_close() -> None:
    """Probe 3: typing without Enter, then closing the window, dispatches **0** times."""
    window = _window(_commit_project(True))
    calls = _spy_dispatches(window)
    spin = _record(window).widget
    spin.setFocus()
    QApplication.processEvents()
    spin.setValue(6900)
    assert getattr(spin, "_commit_dirty", False) is True
    assert calls == []

    window.close()
    QApplication.processEvents()

    assert calls == [], "window close must never dispatch a pending edit"
    # Teardown made the old widget inert: even an explicit emit is swallowed.
    spin.editingFinished.emit()
    assert calls == []


# ------------------------------------------------------------------ designer side
def _inspector() -> PropertyTreeView:
    _app()
    return PropertyTreeView(create_default_registry())


def _row_labels(view: PropertyTreeView, group: str) -> list[str]:
    index = view.group_titles().index(group)
    item = view.topLevelItem(index)
    return [item.child(i).text(0) for i in range(item.childCount())]


def test_designer_exposes_on_commit_for_input_widgets_only() -> None:
    view = _inspector()
    for kind in ("number_input", "combo", "checkbox", "radio", "slider"):
        widget = WidgetSpec(id=f"w_{kind}", kind=kind, title=f"{kind} 控件")
        view.inspect_widget(widget)
        assert COMMIT_LABEL in _row_labels(view, FPA_METADATA_GROUP), kind
        editor = view._editors["on_commit"]
        assert isinstance(editor, QCheckBox), kind
        assert editor.isChecked() is False, kind
        editor.setChecked(True)
        assert widget.props["on_commit"] is True, kind
        assert view._editors["on_commit"].isChecked() is True
        view._editors["on_commit"].setChecked(False)
        assert widget.props["on_commit"] is False

    for kind in ("button", "kpi", "plot1d", "text_input"):
        widget = WidgetSpec(id=f"w_{kind}", kind=kind, title=f"{kind} 控件")
        view.inspect_widget(widget)
        assert "on_commit" not in view._editors, kind
        labels = _row_labels(view, FPA_METADATA_GROUP) if FPA_METADATA_GROUP in view.group_titles() else []
        assert COMMIT_LABEL not in labels, kind


def test_designer_on_commit_row_keeps_existing_fpa_group_order() -> None:
    """The new row must not disturb the WS-1000 button group rows or their order."""
    view = _inspector()
    button = WidgetSpec(id="w_btn", kind="button", title="按钮")
    view.inspect_widget(button)
    assert _row_labels(view, FPA_METADATA_GROUP) == ["列入测试流程", "人工判定动作", "后台遥测动作", "运行控制动作"]

    number_input = WidgetSpec(id="w_num", kind="number_input", title="数值")
    view.inspect_widget(number_input)
    assert _row_labels(view, FPA_METADATA_GROUP) == ["单位", COMMIT_LABEL]


# ---------------------------------------------------------- detector profile tool
#: Real WS-1000 detector profile schema: ``detector`` identity, ``integration_time_config``
#: mode and a ``config_data.fields`` list whose entries are *bit segments* of logical fields.
TC002A_PROFILE = """// TC002A 探测器配置（0x52，默认积分时间模式）
{
  "schema_version": 1,
  "detector": {
    "id": "TC002A",
    "name": "TC002A 长波红外探测器",
    "revision": "rev-a",
  },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": 1,
    "undefined_bit_value": 0,
    "fields": [
      { "id": "ITR", "name": "积分时间档位", "start_bit": 0, "bit_length": 4, "value": "0100" },
      { "id": "SPARE_LOW", "name": "保留位", "start_bit": 4, "bit_length": 4, "value": "0000" },
    ],
  },
}
"""

HMS10_PROFILE = """/* HMS10 探测器配置：积分时间由 TINT_LOW / TINT_HIGH 位字段拼接，TINT_LOW 跨两个不连续段 */
{
  "schema_version": 1,
  "detector": {
    "id": "HMS10",
    "name": "HMS10 短波红外探测器",
    "revision": "3",
  },
  "integration_time_config": {
    "mode": "fields",
    "integration_field_ids": ["TINT_LOW", "TINT_HIGH"],
    "blank_field_ids": ["FORCE0"],
  },
  "config_data": {
    "command": "0x52",
    "byte_length": 2,
    "fields": [
      { "id": "ITR", "name": "积分档位", "start_bit": 0, "bit_length": 2, "value": "01" },
      { "id": "TINT_LOW", "name": "积分时间低位", "start_bit": 2, "bit_length": 2, "value": "11" },
      { "id": "TINT_HIGH", "name": "积分时间高位", "start_bit": 4, "bit_length": 2, "value": "10" },
      { "id": "TINT_LOW", "name": "积分时间低位", "start_bit": 6, "bit_length": 2, "value": "01" },
      { "id": "FORCE0", "name": "强制 0 填充位", "start_bit": 8, "bit_length": 2, "value": "00" },
    ],
  },
}
"""


def _write_profile(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_inspect_detector_profile_reads_default_integration_mode(tmp_path: Path) -> None:
    path = _write_profile(tmp_path, "tc002a.jsonc", TC002A_PROFILE)
    result = inspect_detector_profile(path)

    assert result["ok"] is True
    assert result["profile_path"] == str(path)
    assert result["detector_id"] == "TC002A"
    assert result["detector_name"] == "TC002A 长波红外探测器"
    assert result["revision"] == "rev-a"
    assert result["integration_mode"] == "default"
    assert result["integration_field_ids"] == []
    assert result["blank_field_ids"] == ["SPARE_LOW"]
    assert result["command"] == "0x52"
    assert result["byte_length"] == 1
    assert result["fields"] == [
        {
            "id": "ITR",
            "name": "积分时间档位",
            "total_bits": 4,
            "segments": [[0, 4]],
            "current_bits": "0100",
            # bit k of the field = bits[k], so "0100" is the integer 2 (LSB-first CC layout).
            "current_int": 2,
        },
        {
            "id": "SPARE_LOW",
            "name": "保留位",
            "total_bits": 4,
            "segments": [[4, 4]],
            "current_bits": "0000",
            "current_int": 0,
        },
    ]
    # Read-only: never writes back into the profile file.
    assert path.read_text(encoding="utf-8") == TC002A_PROFILE


def test_inspect_detector_profile_reads_split_tint_fields(tmp_path: Path) -> None:
    path = _write_profile(tmp_path, "hms10.jsonc", HMS10_PROFILE)
    result = inspect_detector_profile(str(path))

    assert result["detector_id"] == "HMS10"
    assert result["detector_name"] == "HMS10 短波红外探测器"
    assert result["revision"] == "3"
    assert result["integration_mode"] == "fields"
    assert result["integration_field_ids"] == ["TINT_LOW", "TINT_HIGH"]
    assert result["blank_field_ids"] == ["FORCE0"]
    assert result["command"] == "0x52"
    assert result["byte_length"] == 2
    assert [field["id"] for field in result["fields"]] == [
        "ITR",
        "TINT_LOW",
        "TINT_HIGH",
        "FORCE0",
    ]
    by_id = {field["id"]: field for field in result["fields"]}
    # TINT_LOW is one logical field split across bits [2,4) and [6,8).
    assert by_id["TINT_LOW"]["total_bits"] == 4
    assert by_id["TINT_LOW"]["segments"] == [[2, 2], [6, 2]]
    assert by_id["TINT_LOW"]["current_bits"] == "1101"
    assert by_id["TINT_LOW"]["current_int"] == int("1011", 2) == 11
    assert by_id["TINT_HIGH"]["segments"] == [[4, 2]]
    assert by_id["TINT_HIGH"]["current_bits"] == "10"
    assert by_id["TINT_HIGH"]["current_int"] == 1
    assert by_id["ITR"]["current_bits"] == "01"
    assert by_id["ITR"]["current_int"] == 2
    assert by_id["FORCE0"]["current_bits"] == "00"


def test_inspect_detector_profile_fallback_matches_the_profile_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The self-contained JSONC parser produces the same summary as the profile model."""
    for name, text in (("tc002a.jsonc", TC002A_PROFILE), ("hms10.jsonc", HMS10_PROFILE)):
        path = _write_profile(tmp_path, name, text)
        from_model = inspect_detector_profile(path)
        monkeypatch.setattr(project_tools, "_detector_profile_model", lambda: None)
        from_fallback = project_tools.inspect_detector_profile(path)
        monkeypatch.undo()
        assert from_fallback == from_model, name


def test_inspect_detector_profile_rejects_missing_and_malformed_profiles(
    tmp_path: Path,
) -> None:
    with pytest.raises(FileNotFoundError):
        inspect_detector_profile(tmp_path / "missing.jsonc")
    bad = _write_profile(tmp_path, "bad.jsonc", '{"schema_version": 2, "fields": []}')
    with pytest.raises(ValueError):
        inspect_detector_profile(bad)
    broken = _write_profile(tmp_path, "broken.jsonc", "{ not json ")
    with pytest.raises(ValueError):
        inspect_detector_profile(broken)


#: 6.2astra probe: two fields claiming the same bit range must be rejected.
OVERLAP_PROFILE = """\
{
  "schema_version": 1,
  "detector": { "id": "OVERLAP", "name": "重叠位域探测器" },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": 1,
    "fields": [
      { "id": "FIELD_A", "start_bit": 0, "bit_length": 2, "value": "01" },
      { "id": "FIELD_B", "start_bit": 1, "bit_length": 2, "value": "01" },
    ],
  },
}
"""

#: 6.2astra probe: segments listed 6 -> 0 must come back sorted 0 -> 6.
OUT_OF_ORDER_PROFILE = """\
{
  "schema_version": 1,
  "detector": { "id": "ORDERED", "name": "乱序位域探测器" },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": 1,
    "fields": [
      { "id": "TINT", "start_bit": 6, "bit_length": 2, "value": "01" },
      { "id": "TINT", "start_bit": 0, "bit_length": 2, "value": "10" },
    ],
  },
}
"""


def test_inspect_detector_profile_rejects_overlapping_bitfields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Probe 4: overlapping 0x52 fields raise ``ValueError`` (model *and* fallback)."""
    path = _write_profile(tmp_path, "overlap.jsonc", OVERLAP_PROFILE)
    with pytest.raises(ValueError):
        inspect_detector_profile(path)
    wrapped = ws_mcp_server.inspect_detector_profile(str(path))
    assert wrapped["ok"] is False
    assert "重叠" in wrapped["error"] or "overlap" in wrapped["error"].lower()

    # The ImportError-only fallback must be just as strict, never launder the error away.
    monkeypatch.setattr(project_tools, "_detector_profile_model", lambda: None)
    with pytest.raises(ValueError):
        project_tools.inspect_detector_profile(path)


def test_inspect_detector_profile_sorts_out_of_order_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Probe 5: ``6 -> 0`` segments come back ``[[0, 2], [6, 2]]`` with the model's int."""
    path = _write_profile(tmp_path, "out-of-order.jsonc", OUT_OF_ORDER_PROFILE)
    result = inspect_detector_profile(path)
    field = next(item for item in result["fields"] if item["id"] == "TINT")
    assert field["segments"] == [[0, 2], [6, 2]]
    assert field["total_bits"] == 4
    assert field["current_bits"] == "1001"
    # bit k of the field = bits[k] (LSB-first): "1001" == 9, identical to the model.
    assert field["current_int"] == int("1001"[::-1], 2) == 9

    # The fallback parser must sort and value the same document identically.
    monkeypatch.setattr(project_tools, "_detector_profile_model", lambda: None)
    fallback = project_tools.inspect_detector_profile(path)
    assert fallback == result


def test_mcp_tool_wrapper_returns_the_same_summary_and_never_raises(tmp_path: Path) -> None:
    path = _write_profile(tmp_path, "tc002a.jsonc", TC002A_PROFILE)
    assert ws_mcp_server.inspect_detector_profile(str(path)) == inspect_detector_profile(path)

    missing = ws_mcp_server.inspect_detector_profile(str(tmp_path / "missing.jsonc"))
    assert missing["ok"] is False
    assert "missing.jsonc" in missing["error"]

    bad = _write_profile(tmp_path, "bad.jsonc", '{"schema_version": 2}')
    malformed = ws_mcp_server.inspect_detector_profile(str(bad))
    assert malformed["ok"] is False
    assert "schema_version" in malformed["error"]
    assert "inspect_detector_profile" in ws_mcp_server.__all__


# ------------------------------------------------------------------- project layout
def _project_json() -> dict:
    return json.loads((EXAMPLE_DIR / "project.json").read_text(encoding="utf-8"))


def test_full_bench_tab2_layout_is_overlap_free_and_inside_the_canvas() -> None:
    project = _project_json()
    max_x, max_y = CANVAS_LIMITS
    for page in project["pages"]:
        widgets = page["widgets"]
        assert widgets
        for widget in widgets:
            assert 0 <= widget["x"], (page["id"], widget["id"])
            assert widget["x"] + widget["w"] <= max_x, (page["id"], widget["id"])
            assert 0 <= widget["y"], (page["id"], widget["id"])
            assert widget["y"] + widget["h"] <= max_y, (page["id"], widget["id"])
        for index, left in enumerate(widgets):
            for right in widgets[index + 1 :]:
                if left.get("parent_id") != right.get("parent_id"):
                    continue
                if "group_box" in (left["kind"], right["kind"]):
                    continue
                overlaps = not (
                    left["x"] + left["w"] <= right["x"]
                    or right["x"] + right["w"] <= left["x"]
                    or left["y"] + left["h"] <= right["y"]
                    or right["y"] + right["h"] <= left["y"]
                )
                assert not overlaps, (page["id"], left["id"], right["id"])


def test_full_bench_tab2_wires_the_integration_and_itr_commands() -> None:
    project = _project_json()
    pages = {page["id"]: page for page in project["pages"]}
    fx3_page = pages["page_fx3_rms"]
    by_id = {widget["id"]: widget for widget in fx3_page["widgets"]}

    apply_button = by_id["w_btn_apply_tint"]
    assert apply_button["title"] == "下发积分时间"
    assert apply_button["bind"]["flow_id"] == "flow_set_integration_time"
    assert apply_button["y"] == 12
    # Top control row: five 192 px widgets with a clean 12 px gutter, ending at 1024.
    top_row = sorted(
        (widget for widget in fx3_page["widgets"] if widget["y"] == 12),
        key=lambda widget: widget["x"],
    )
    assert [widget["x"] for widget in top_row] == [16, 220, 424, 628, 832]
    assert {widget["w"] for widget in top_row} == {192}
    assert top_row[-1]["x"] + top_row[-1]["w"] == 1024

    tint_input = by_id["w_spin_tint"]
    assert tint_input["kind"] == "number_input"
    assert tint_input["props"]["on_commit"] is False

    flows = {flow["id"]: flow for flow in project["flows"]}
    integration = flows["flow_set_integration_time"]["nodes"][0]
    assert integration["module_id"] == "detector.set_integration_time"
    assert integration["params"] == {
        "integration_us": "${integration_us}",
        "frame_hz": 50,
        "clock_mhz": 10,
    }
    itr = flows["flow_set_itr_field"]["nodes"][0]
    assert itr["module_id"] == "detector.set_config_field"
    assert itr["params"] == {"field_id": "itr", "value": "${itr_mode}"}
    parameters = {param["name"]: param for param in project["parameters"]}
    assert parameters["itr_mode"]["default"] == "0"
    assert parameters["itr_mode"]["type"] == "str"


def test_full_bench_frame_stats_uses_explicit_img_and_rms_max() -> None:
    project = _project_json()
    stats_nodes = [
        node
        for flow in project["flows"]
        for node in flow["nodes"]
        if node["module_id"] == "analysis.frame_stats"
    ]
    assert stats_nodes, "工程缺少 analysis.frame_stats 节点"
    for node in stats_nodes:
        params = node["params"]
        assert params["img_max"] == "${img_limit}", node["id"]
        assert params["rms_max"] == "${rms_limit}", node["id"]
        assert "img_limit" not in params and "rms_limit" not in params, node["id"]


def test_full_bench_project_validates_cleanly() -> None:
    result = project_tools.validate_ws_project(EXAMPLE_DIR)
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["warnings"] == []
    loaded = load_project(EXAMPLE_DIR)
    assert any(flow.id == "flow_set_integration_time" for flow in loaded.flows)
    assert any(flow.id == "flow_set_itr_field" for flow in loaded.flows)


def test_on_commit_survives_station_switch_and_failed_project_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1: station switch and rolled-back set_project() must keep live widgets committable."""
    qapp = _app()
    project_a = _commit_project(True)
    bad_b = ProjectSpec(
        project_id="proj_bad_b",
        name="损坏工程 B",
        pages=[
            PageSpec(
                id="page_bad",
                title="坏页",
                widgets=[
                    WidgetSpec(
                        id="w_bad_spin",
                        kind="number_input",
                        title="非法控件",
                        x=16,
                        y=16,
                        w=160,
                        h=36,
                        props={"min_val": "not_a_number"},
                    )
                ],
            )
        ],
    )
    window = WsRunnerWindow(project_a, station_path=None)
    dispatched: list[tuple[str, int]] = []
    monkeypatch.setattr(
        window,
        "_dispatch_flow",
        lambda flow_id, label="": dispatched.append(
            (flow_id, int(window.session.runtime_vars.get("integration_us", -1)))
        ),
    )
    try:
        window.show()
        qapp.processEvents()
        spin = next(item.widget for item in window.bound_widgets if item.spec.id == "w_in")
        assert isinstance(spin, QSpinBox)

        # Baseline commit works.
        spin.setFocus()
        qapp.processEvents()
        spin.setValue(4100)
        spin.editingFinished.emit()
        assert dispatched == [("flow_apply", 4100)]

        # Station switch bumps _project_generation, NOT _ui_generation.
        window.set_station_path(None)
        qapp.processEvents()
        spin.setValue(4200)
        spin.editingFinished.emit()
        assert dispatched == [("flow_apply", 4100), ("flow_apply", 4200)]

        # Failed set_project rolls back _ui_generation so A's live widget stays functional.
        assert window.set_project(bad_b) is False
        qapp.processEvents()
        spin.setValue(4300)
        spin.editingFinished.emit()
        assert dispatched == [("flow_apply", 4100), ("flow_apply", 4200), ("flow_apply", 4300)]
    finally:
        window.close()


def test_inspect_detector_profile_fallback_ignores_conflicting_current_int(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2: fallback parser must compute current_int from sorted segment bits, not stale JSON int."""
    conflicting = """
    {
      "schema_version": 1,
      "detector": { "id": "CONF", "name": "CONF", "revision": "1.0" },
      "config_data": {
        "command": "0x52",
        "byte_length": "0x01",
        "undefined_bit_value": 0,
        "fields": [
          { "id": "TINT", "name": "积分", "start_bit": 6, "bit_length": 2, "value": "10", "current_int": 3 },
          { "id": "TINT", "name": "积分", "start_bit": 0, "bit_length": 2, "value": "01", "current_int": 3 }
        ]
      }
    }
    """
    path = _write_profile(tmp_path, "conflicting.jsonc", conflicting)
    strict = inspect_detector_profile(path)
    monkeypatch.setattr(project_tools, "_detector_profile_model", lambda: None)
    fallback = project_tools.inspect_detector_profile(path)
    assert fallback == strict
    field = next(item for item in fallback["fields"] if item["id"] == "TINT")
    assert field["segments"] == [[0, 2], [6, 2]]
    assert field["current_bits"] == "0110"
    assert field["current_int"] == 6


def test_full_bench_spinboxes_with_bind_param_write_runtime_vars() -> None:
    """``bind.param`` (used by full-bench spinboxes) must resolve and update runtime_vars."""
    qapp = _app()
    project = load_project(EXAMPLE_DIR)
    window = WsRunnerWindow(project, station_path=None)
    try:
        window.show()
        qapp.processEvents()
        tint = next(item.widget for item in window.bound_widgets if item.spec.id == "w_spin_tint")
        img_lim = next(item.widget for item in window.bound_widgets if item.spec.id == "w_spin_img_lim")
        rms_lim = next(item.widget for item in window.bound_widgets if item.spec.id == "w_spin_rms_lim")
        tint.setValue(15000)
        img_lim.setValue(60000)
        rms_lim.setValue(9)
        qapp.processEvents()
        assert window.session.runtime_vars["integration_us"] == 15000
        assert window.session.runtime_vars["img_limit"] == 60000
        assert window.session.runtime_vars["rms_limit"] == 9
    finally:
        window.close()
