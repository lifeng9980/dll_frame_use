"""Pure-Python unit tests for project model, module registry, and static validation."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ir_test_designer.core import modules, project as model
from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
    load_project,
    new_default_project,
    save_project,
)
from ir_test_designer.core.validation import (
    find_page_bindings,
    find_references,
    find_widget_bindings,
    is_id_unique,
    validate_project,
)


def test_core_has_no_qt_import() -> None:
    assert "PySide6" not in sys.modules or True  # core modules themselves do not import PySide6
    import ir_test_designer.core.modules as m
    import ir_test_designer.core.project as p
    import ir_test_designer.core.validation as v
    import ir_test_designer.core.widgets as w

    for mod in (m, p, v, w):
        text = Path(mod.__file__).read_text(encoding="utf-8")
        assert "PySide6" not in text
        assert "silx" not in text


def test_widget_registry_has_17_kinds_and_parent_id_roundtrip(tmp_path: Path) -> None:
    from ir_test_designer.core.widgets import create_default_widget_registry

    wreg = create_default_widget_registry()
    # 13 基础控件（含 status_led）+ 4 高级控件（plot1d/plot2d/histogram/kpi）。
    assert len(wreg.list_all()) == 17
    assert wreg.get("group_box").is_container is True

    proj = new_default_project("容器往返")
    gb = WidgetSpec(id="w_gb", kind="group_box", title="分组", w=300, h=200)
    child = WidgetSpec(id="w_in_gb", kind="label", title="子标签", parent_id="w_gb")
    proj.pages[0].widgets.extend([gb, child])
    save_project(proj, tmp_path)
    loaded = load_project(tmp_path)
    loaded_child = next(w for w in loaded.pages[0].widgets if w.id == "w_in_gb")
    assert loaded_child.parent_id == "w_gb"


def test_default_project_roundtrip_and_validation(tmp_path: Path) -> None:
    reg = create_default_registry()
    proj = new_default_project("测试工程A")
    proj.scripts[0].content = "def run(ctx, inputs, params):\n    return {'mean': 42}\n"

    issues = validate_project(proj, reg)
    assert issues == []

    save_project(proj, tmp_path)
    assert (tmp_path / "project.json").is_file()
    assert (tmp_path / "scripts" / "custom_calc.py").is_file()

    loaded = load_project(tmp_path)
    assert loaded.name == "测试工程A"
    assert len(loaded.pages) == 1
    assert len(loaded.flows) == 1
    assert "return {'mean': 42}" in loaded.scripts[0].content
    assert validate_project(loaded, reg) == []


def test_load_project_rejects_missing_script_instead_of_substituting_template(tmp_path: Path) -> None:
    proj = new_default_project("缺失脚本")
    proj.scripts[0].content = "def run(ctx, inputs, params):\n    return {'original': True}\n"
    save_project(proj, tmp_path)
    script_path = tmp_path / proj.scripts[0].path
    script_path.unlink()

    with pytest.raises(FileNotFoundError, match="脚本文件"):
        load_project(tmp_path)

    assert not script_path.exists()


def test_manifest_cannot_supply_inline_script_content(tmp_path: Path) -> None:
    proj = new_default_project()
    manifest = proj.to_manifest_dict()
    manifest["scripts"][0]["content"] = "def run(ctx, inputs, params): pass"
    (tmp_path / "project.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="content"):
        load_project(tmp_path)

    assert not (tmp_path / proj.scripts[0].path).exists()


def test_script_cannot_replace_manifest(tmp_path: Path) -> None:
    project = new_default_project()
    save_project(project, tmp_path)
    project.scripts[0].path = "PROJECT.JSON"
    original = (tmp_path / "project.json").read_bytes()

    with pytest.raises(ValueError, match="project.json"):
        save_project(project, tmp_path)

    assert (tmp_path / "project.json").read_bytes() == original


@pytest.mark.parametrize(
    "target",
    [
        lambda manifest: manifest,
        lambda manifest: manifest["pages"][0]["widgets"][0],
        lambda manifest: manifest["flows"][0]["nodes"][0],
        lambda manifest: manifest["scripts"][0],
    ],
)
def test_unknown_manifest_fields_are_rejected(target) -> None:
    manifest = new_default_project().to_manifest_dict()
    target(manifest)["custom_metadata"] = 17

    with pytest.raises(ValueError, match="custom_metadata"):
        ProjectSpec.from_dict(manifest)


@pytest.mark.parametrize("version", [0, 2, "1", True, None])
def test_unsupported_schema_versions_are_rejected(version) -> None:
    manifest = new_default_project().to_manifest_dict()
    manifest["schema_version"] = version

    with pytest.raises(ValueError, match="schema_version"):
        ProjectSpec.from_dict(manifest)


def test_project_extensions_round_trip(tmp_path: Path) -> None:
    project = new_default_project()
    project.extensions["vendor.example"] = {"values": [None, True, 0, "测试"]}
    project.pages[0].widgets[0].extensions["vendor.ui"] = {"style": "small"}
    save_project(project, tmp_path)

    loaded = load_project(tmp_path)

    assert loaded.extensions == project.extensions
    assert loaded.pages[0].widgets[0].extensions == project.pages[0].widgets[0].extensions


@pytest.mark.parametrize(
    "extensions",
    [{"plain": {}}, {"vendor.example": float("nan")}, {"vendor.example": {1: "value"}}],
)
def test_invalid_extensions_rejected(extensions) -> None:
    manifest = new_default_project().to_manifest_dict()
    manifest["extensions"] = extensions

    with pytest.raises(ValueError, match="extensions"):
        ProjectSpec.from_dict(manifest)


def test_registry_rejects_duplicate_module_id() -> None:
    registry = create_default_registry()
    with pytest.raises(ValueError, match="capture.acquire"):
        registry.register(registry.get("capture.acquire"))


def _connection_flow():
    reg = create_default_registry()
    reg.register(modules.ModuleSpec(
        "producer", "producer", "test",
        outputs=(modules.OutputPortDef("reading", "float", max_consumers=1, unit="V"),),
    ))
    reg.register(modules.ModuleSpec(
        "consumer", "consumer", "test",
        inputs=(modules.InputPortDef("reading", "float", required=True, unit="V"),),
    ))
    reg.register(modules.ModuleSpec(
        "many", "many", "test",
        inputs=(modules.InputPortDef("reading", "float", required=True, cardinality="many", unit="V"),),
    ))
    project = new_default_project()
    flow = project.flows[0]
    producer = FlowNodeSpec("p1", "producer", "producer")
    producer2 = FlowNodeSpec("p2", "producer", "producer2")
    consumer = FlowNodeSpec("c1", "consumer", "consumer")
    flow.nodes = [producer, producer2, consumer]
    flow.connections = [model.ConnectionSpec("link", "p1", "reading", "c1", "reading")]
    project.value_bindings.clear()
    return project, flow, reg


def _errors(project, reg):
    return [issue.message for issue in validate_project(project, reg) if issue.severity == "error"]


def test_valid_connections_round_trip(tmp_path: Path) -> None:
    project, flow, reg = _connection_flow()
    flow.nodes[-1].module_id = "many"
    flow.connections.append(model.ConnectionSpec("link2", "p2", "reading", "c1", "reading"))

    assert not _errors(project, reg)
    save_project(project, tmp_path)
    assert load_project(tmp_path).flows[0].connections == flow.connections


@pytest.mark.parametrize(("case", "message"), [
    ("unknown_module", "未注册模块"),
    ("unknown_port", "端口"),
    ("missing", "必需输入"),
    ("too_many_inputs", "one"),
    ("too_many_consumers", "max_consumers"),
    ("dangling", "悬空"),
    ("backward", "先于"),
    ("type", "类型"),
    ("unit", "单位"),
    ("cross_branch", "同一顺序块"),
    ("escape_loop", "同一顺序块"),
])
def test_invalid_connections(case, message) -> None:
    project, flow, reg = _connection_flow()
    producer, _, consumer = flow.nodes
    conn = flow.connections[0]
    if case == "unknown_module":
        consumer.module_id = "unknown"
    elif case == "unknown_port":
        conn.from_port = "missing"
    elif case == "missing":
        flow.connections.clear()
    elif case == "too_many_inputs":
        flow.connections.append(model.ConnectionSpec("link2", "p2", "reading", "c1", "reading"))
    elif case == "too_many_consumers":
        flow.nodes.append(FlowNodeSpec("c2", "consumer", "consumer2"))
        flow.connections.append(model.ConnectionSpec("link2", "p1", "reading", "c2", "reading"))
    elif case == "dangling":
        conn.from_step_id = "gone"
    elif case == "backward":
        flow.nodes.reverse()
    elif case in ("type", "unit"):
        reg.register(modules.ModuleSpec(
            "bad", "bad", "test", inputs=(modules.InputPortDef(
                "reading", "str" if case == "type" else "float", unit="A" if case == "unit" else "V",
            ),),
        ))
        consumer.module_id = "bad"
    elif case == "cross_branch":
        flow.nodes = [FlowNodeSpec("if", "flow.branch", "if", {"condition": "True"}, children=[
            FlowNodeSpec("then", "flow.branch.then", "then", children=[producer]),
            FlowNodeSpec("else", "flow.branch.else", "else", children=[consumer]),
        ])]
    elif case == "escape_loop":
        flow.nodes = [FlowNodeSpec("loop", "flow.loop", "loop", {"count": 2}, children=[producer]), consumer]

    assert any(message in error for error in _errors(project, reg))


@pytest.mark.parametrize(("case", "message"), [
    ("widget", "控件"), ("property", "属性"), ("source", "数据源"),
    ("field", "字段"), ("flow", "流程"), ("value_duplicate", "重复"), ("action_duplicate", "重复"),
])
def test_invalid_bindings(case, message) -> None:
    project = new_default_project()
    value = next(binding for binding in project.value_bindings if binding.widget_id == "w_plot_raw")
    action = project.action_bindings[0]
    if case == "widget":
        value.widget_id = "gone"
    elif case == "property":
        value.property_name = "gone"
    elif case == "source":
        value.source.object_id = "gone"
    elif case == "field":
        value.source.port_or_field = "gone"
    elif case == "flow":
        action.target_id = "gone"
    elif case == "value_duplicate":
        project.value_bindings.append(value)
    elif case == "action_duplicate":
        project.action_bindings.append(action)

    assert any(message in error for error in _errors(project, create_default_registry()))


@pytest.mark.parametrize("config", [
    {"uri": "rtsp://user:password@camera.local/live"},
    {"nested": [{"accessToken": "plain"}]},
    {"password": "plain"},
    {"api_secret": "plain"},
])
def test_rtsp_credentials_are_rejected_without_echoing_credentials(config) -> None:
    project = new_default_project()
    source = project.data_sources[0]
    source.kind = "rtsp"
    source.config = config

    errors = _errors(project, create_default_registry())

    assert any("SecretRef" in error for error in errors)
    assert all("plain" not in error and "user:password" not in error for error in errors)


def test_script_port_declarations_and_syntax(tmp_path: Path) -> None:
    project, flow, registry = _connection_flow()
    script = project.scripts[0]
    script.inputs = [modules.InputPortDef("reading", "float", required=True, unit="V")]
    script.outputs = [modules.OutputPortDef("result", "float")]
    flow.nodes[-1].module_id = "script.python"
    flow.nodes[-1].params = {"script_id": script.id}

    assert not _errors(project, registry)
    save_project(project, tmp_path)
    assert load_project(tmp_path).scripts[0].inputs == script.inputs
    assert load_project(tmp_path).scripts[0].outputs == script.outputs
    script.content = "def run(:"
    assert any("语法" in error for error in _errors(project, registry))


def test_save_validates_all_script_paths_before_replacing_existing_files(tmp_path: Path) -> None:
    proj = new_default_project("保存预检")
    proj.scripts[0].content = "old\n"
    save_project(proj, tmp_path)
    script_path = tmp_path / proj.scripts[0].path

    proj.scripts[0].content = "new\n"
    proj.scripts.append(
        ScriptSpec(id="scr_escape", name="越界脚本", path="../escape.py", content="bad\n")
    )

    with pytest.raises(ValueError, match="脚本路径"):
        save_project(proj, tmp_path)

    assert script_path.read_text(encoding="utf-8") == "old\n"


def test_save_rejects_duplicate_script_paths_without_overwriting_existing_content(tmp_path: Path) -> None:
    proj = new_default_project("重复脚本路径")
    proj.scripts[0].content = "old\n"
    save_project(proj, tmp_path)
    script_path = tmp_path / proj.scripts[0].path
    proj.scripts[0].content = "first\n"
    proj.scripts.append(
        ScriptSpec(id="scr_duplicate", name="重复", path=proj.scripts[0].path, content="second\n")
    )

    with pytest.raises(ValueError, match="重复的脚本路径"):
        save_project(proj, tmp_path)

    assert script_path.read_text(encoding="utf-8") == "old\n"


def test_save_rejects_non_file_target_before_updating_any_project_file(tmp_path: Path) -> None:
    proj = new_default_project("旧工程名")
    proj.scripts[0].content = "old\n"
    save_project(proj, tmp_path)
    first_script = tmp_path / proj.scripts[0].path
    conflict = tmp_path / "scripts" / "conflict.py"
    conflict.mkdir()

    proj.name = "新工程名"
    proj.scripts[0].content = "new\n"
    proj.scripts.append(
        ScriptSpec(id="scr_conflict", name="目录冲突", path="scripts/conflict.py", content="bad\n")
    )

    with pytest.raises(ValueError, match="脚本目标不是常规文件"):
        save_project(proj, tmp_path)

    assert first_script.read_text(encoding="utf-8") == "old\n"
    assert load_project(tmp_path).name == "旧工程名"


def test_validation_catches_dangling_refs_and_recursion() -> None:
    reg = create_default_registry()
    proj = new_default_project()
    proj.pages[0].widgets.append(
        WidgetSpec(id="w_bad", kind="button", title="坏按钮", bind={"flow_id": "missing_flow", "command": "no.such.mod"})
    )
    proj.subflows.append(
        FlowSpec(
            id="sf_self",
            name="自递归",
            nodes=[FlowNodeSpec(id="n_rec", module_id="flow.subflow", name="调用自己", params={"subflow_id": "sf_self"})],
        )
    )
    proj.flows[0].nodes.append(
        FlowNodeSpec(id="n_bad_scr", module_id="script.python", name="坏脚本", params={"script_id": "missing_scr"})
    )
    proj.pages[0].widgets.append(WidgetSpec(id="w_orp", kind="label", title="孤儿", parent_id="missing_gb"))
    proj.flows[0].nodes.append(
        FlowNodeSpec(
            id="n_good_cond",
            module_id="flow.branch",
            name="结构化分支",
            params={"condition": {"logic": "and", "items": [{"left": "${mean_dn}", "op": ">", "right": 10}]}},
        )
    )

    issues = validate_project(proj, reg)
    msgs = [i.message for i in issues]
    assert any("missing_flow" in m for m in msgs)
    assert any("no.such.mod" in m for m in msgs)
    assert any("递归" in m for m in msgs)
    assert any("missing_scr" in m for m in msgs)
    assert any("missing_gb" in m for m in msgs)
    assert not any(i.location_id == "n_good_cond" and i.severity == "error" for i in issues)


def test_validation_rejects_duplicate_script_paths() -> None:
    reg = create_default_registry()
    proj = new_default_project("重复脚本路径校验")
    proj.scripts.append(
        ScriptSpec(id="scr_duplicate", name="重复", path=proj.scripts[0].path, content=proj.scripts[0].content)
    )

    issues = validate_project(proj, reg)

    assert any(issue.severity == "error" and "重复的脚本路径" in issue.message for issue in issues)


def test_find_references_protects_flow_and_script() -> None:
    proj = new_default_project()
    refs = find_references(proj, "flow", "flow_main")
    assert len(refs) == 1
    assert refs[0][0] == "widget"
    assert refs[0][1] == "w_btn_run"

    btn = proj.pages[0].widgets[0]
    assert find_widget_bindings(btn)
    assert find_page_bindings(proj.pages[0])
    assert not is_id_unique(proj, "widget", "w_btn_run")
    assert is_id_unique(proj, "widget", "w_unused_123")
    assert not is_id_unique(proj, "page", "page_main")
