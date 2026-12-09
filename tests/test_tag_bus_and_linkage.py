"""Zero-Qt ``TagBus`` + declarative widget linkage tests (offscreen GUI at the end)."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from ir_test_designer.core.project import PageSpec, ParamSpec, ProjectSpec, WidgetSpec
from ir_test_runner.tag_bus import TagBus, evaluate_linkage

ROOT = Path(__file__).resolve().parents[1]
TAG_BUS_PATH = ROOT / "src" / "ir_test_runner" / "tag_bus.py"
FORBIDDEN_IMPORT_ROOTS = ("PySide6", "silx", "ir_test_designer.gui")


# ------------------------------------------------------------------ zero-Qt contract


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_tag_bus_source_has_no_qt_or_gui_imports() -> None:
    roots = _import_roots(TAG_BUS_PATH)
    assert not (roots & set(FORBIDDEN_IMPORT_ROOTS)), roots & set(FORBIDDEN_IMPORT_ROOTS)


def test_tag_bus_import_does_not_load_qt_in_subprocess() -> None:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    code = (
        "import sys\n"
        "from ir_test_runner.tag_bus import TagBus, evaluate_linkage\n"
        "bus = TagBus(); bus.set('x', 1)\n"
        "assert bus.get('x') == 1\n"
        "assert evaluate_linkage(True, {'when_true_enable': ['a']}) == {'a': True}\n"
        "qt = sorted(m for m in sys.modules if m.split('.')[0] in ('PySide6', 'silx'))\n"
        "print(','.join(qt))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


# ------------------------------------------------------------------------ TagBus


def test_tag_bus_set_update_get_snapshot_and_clear() -> None:
    bus = TagBus()
    assert bus.get("missing") is None
    assert bus.get("missing", 5) == 5

    bus.set("mean_dn", 12.5)
    bus.update({"gain": 2, "mode": "高增益"})
    assert bus.get("mean_dn") == 12.5
    assert bus.get("gain") == 2
    assert bus.snapshot() == {"mean_dn": 12.5, "gain": 2, "mode": "高增益"}

    snapshot = bus.snapshot()
    snapshot["mean_dn"] = 0
    assert bus.get("mean_dn") == 12.5, "snapshot must be a copy"

    bus.clear()
    assert bus.snapshot() == {}
    assert bus.get("mean_dn") is None


def test_tag_bus_notifies_subscribers_outside_the_lock() -> None:
    bus = TagBus()
    seen: list[tuple[str, object]] = []
    bus.subscribe(lambda name, value: seen.append((name, value)))

    # Re-entrant calls from a callback must not deadlock (RLock released before notify).
    def _mutating_callback(name: str, value: object) -> None:
        seen.append((name, value))
        assert bus.get(name) == value
        bus.set("from_callback", value)

    bus.subscribe(_mutating_callback)
    worker = threading.Thread(target=lambda: bus.set("mean_dn", 7.0), daemon=True)
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive(), "TagBus.set deadlocked inside a subscriber"
    assert ("mean_dn", 7.0) in seen
    assert bus.get("from_callback") == 7.0


def test_tag_bus_unsubscribe_inside_callback_does_not_deadlock() -> None:
    bus = TagBus()
    calls: list[tuple[str, object]] = []

    def _once(name: str, value: object) -> None:
        calls.append((name, value))
        bus.unsubscribe(_once)

    bus.subscribe(_once)
    worker = threading.Thread(target=lambda: bus.set("first", 1), daemon=True)
    worker.start()
    worker.join(2.0)
    assert not worker.is_alive(), "unsubscribing inside a callback deadlocked"

    bus.set("second", 2)
    assert calls == [("first", 1)]


def test_tag_bus_is_thread_safe_under_concurrent_writers_and_readers() -> None:
    bus = TagBus()
    received: list[str] = []
    received_lock = threading.Lock()

    def _record(name: str, _value: object) -> None:
        with received_lock:
            received.append(name)

    bus.subscribe(_record)

    def _writer(index: int) -> None:
        for offset in range(50):
            bus.set(f"t{index}_{offset}", offset)
            bus.snapshot()
            bus.get("t0_0")

    threads = [threading.Thread(target=_writer, args=(i,), daemon=True) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5.0)
        assert not thread.is_alive()

    snapshot = bus.snapshot()
    assert len(snapshot) == 6 * 50
    assert len(received) == 6 * 50


# --------------------------------------------------------------- evaluate_linkage


def test_linkage_boolean_true_and_reversed_false_rules() -> None:
    cfg = {
        "when_true_enable": "w_btn_acq, w_plot",
        "when_true_disable": ["w_spin_cfg"],
    }
    assert evaluate_linkage(True, cfg) == {
        "w_btn_acq": True,
        "w_plot": True,
        "w_spin_cfg": False,
    }
    assert evaluate_linkage(False, cfg) == {
        "w_btn_acq": False,
        "w_plot": False,
        "w_spin_cfg": True,
    }


def test_linkage_explicit_false_rules_override_the_reversed_true_rules() -> None:
    cfg = {
        "when_true_enable": ["w_a"],
        "when_false_enable": ["w_b"],
        "when_false_disable": ["w_c"],
    }
    assert evaluate_linkage(False, cfg) == {"w_b": True, "w_c": False}
    assert evaluate_linkage(True, cfg) == {"w_a": True}


def test_linkage_value_map_for_combo_and_radio() -> None:
    cfg = {
        "value_map": {
            "高增益": {"enable": ["w_gain_hi"], "disable": ["w_gain_lo"]},
            "低增益": {"enable": "w_gain_lo,w_gain_mid"},
        }
    }
    assert evaluate_linkage("高增益", cfg) == {"w_gain_hi": True, "w_gain_lo": False}
    assert evaluate_linkage("低增益", cfg) == {"w_gain_lo": True, "w_gain_mid": True}
    assert evaluate_linkage("未知", cfg) == {}


def test_linkage_ignores_empty_or_invalid_configuration() -> None:
    assert evaluate_linkage(True, {}) == {}
    assert evaluate_linkage(False, None) == {}
    assert evaluate_linkage(True, {"when_true_enable": " , "}) == {}
    assert evaluate_linkage("高增益", {"value_map": "not-a-mapping"}) == {}


# ---------------------------------------------------------------- runner linkage


def _app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _project(name: str, widgets: list[WidgetSpec], params: list[ParamSpec] | None = None) -> ProjectSpec:
    return ProjectSpec(
        project_id=f"proj_{name}",
        name=name,
        pages=[PageSpec(id=f"page_{name}", title=f"{name}页面", widgets=list(widgets))],
        parameters=list(params or []),
    )


def _widget(id_: str, kind: str, title: str, **kwargs) -> WidgetSpec:
    return WidgetSpec(id=id_, kind=kind, title=title, x=20, y=20, w=160, h=44, **kwargs)


def test_runner_checkbox_linkage_enables_and_disables_without_running_a_flow() -> None:
    _app()
    from ir_test_runner.ws_runner_window import WsRunnerWindow

    project = _project(
        "联动工程",
        [
            _widget(
                "w_chk",
                "checkbox",
                "采集开关",
                props={
                    "linkage": {
                        "when_true_enable": ["w_btn_acq"],
                        "when_true_disable": ["w_spin_cfg"],
                    }
                },
            ),
            _widget("w_btn_acq", "button", "开始采集"),
            _widget("w_spin_cfg", "number_input", "配置值"),
        ],
    )
    window = WsRunnerWindow(project, simulation=True)
    window.show()
    _app().processEvents()
    try:
        by_id = {record.spec.id: record for record in window.bound_widgets}
        chk = by_id["w_chk"].widget
        acq = by_id["w_btn_acq"].widget
        spin = by_id["w_spin_cfg"].widget

        # Initial linkage from the default (unchecked) state: reversed true rules.
        assert chk.isChecked() is False
        assert acq.isEnabled() is False
        assert spin.isEnabled() is True

        chk.setChecked(True)
        _app().processEvents()
        assert acq.isEnabled() is True
        assert spin.isEnabled() is False

        chk.setChecked(False)
        _app().processEvents()
        assert acq.isEnabled() is False
        assert spin.isEnabled() is True

        # Pure UI linkage: no flow queue and no running flow were touched.
        assert window.is_running is False
        assert window.presenter.queue_snapshot() == []
    finally:
        window.close()
        _app().processEvents()


def test_runner_project_switch_clears_stale_tag_bus_values() -> None:
    _app()
    from ir_test_runner.ws_runner_window import WsRunnerWindow

    project_a = _project(
        "工程A",
        [_widget("w_label", "label", "标签")],
        params=[ParamSpec(id="prm_mean_dn", name="mean_dn", default=5.0)],
    )
    project_b = _project("工程B", [_widget("w_label_b", "label", "标签B")])
    window = WsRunnerWindow(project_a, simulation=True)
    window.show()
    _app().processEvents()
    try:
        assert window.tag_bus.get("mean_dn") == 5.0
        window.tag_bus.set("mean_dn", 123.0)
        window.tag_bus.set("only_in_a", "stale")

        assert window.set_project(project_b) is True
        _app().processEvents()

        tags = window.tag_bus.snapshot()
        assert "only_in_a" not in tags, "Project A tags leaked into Project B"
        assert "mean_dn" not in tags, "Project A measurement leaked into Project B"
    finally:
        window.close()
        _app().processEvents()


def test_property_view_exposes_linkage_rules_for_boolean_and_choice_widgets() -> None:
    _app()
    from ir_test_designer.core.modules import create_default_registry
    from ir_test_designer.gui.property_view import LINKAGE_GROUP, PropertyTreeView

    view = PropertyTreeView(create_default_registry())
    for kind in ("checkbox", "radio", "combo"):
        widget = WidgetSpec(id=f"w_{kind}", kind=kind, title=kind)
        view.inspect_widget(widget)
        assert LINKAGE_GROUP in view.group_titles()
        assert "linkage.when_true_enable" in view._editors
        assert "linkage.when_true_disable" in view._editors

    widget = WidgetSpec(id="w_chk", kind="checkbox", title="联动源")
    view.inspect_widget(widget)
    editor = view._editors["linkage.when_true_enable"]
    editor.setText("w_btn_acq, w_plot")
    editor.editingFinished.emit()
    assert widget.props["linkage"]["when_true_enable"] == "w_btn_acq, w_plot"
    assert view._editors["linkage.when_true_enable"].text() == "w_btn_acq, w_plot"

    view._editors["linkage.when_true_enable"].setText("")
    view._editors["linkage.when_true_enable"].editingFinished.emit()
    assert "when_true_enable" not in (widget.props.get("linkage") or {})

    # Text inputs have no linkage contract (only checkbox/radio/combo do).
    view.inspect_widget(WidgetSpec(id="w_text", kind="text_input", title="文本"))
    assert LINKAGE_GROUP not in view.group_titles()
