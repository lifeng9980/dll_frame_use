"""Schema contract normalization + strict ``bind`` validation (Q3).

Silent binding typos must fail loudly at ``validate_ws_project`` time while every valid
``bind`` shape keeps working:

* ``bind.flow`` / ``bind.flow_id`` and ``bind.param`` / ``bind.param_id`` aliases;
* ``bind.param`` may reference a ``ParamSpec.id`` **or** its display ``name``;
* unknown keys (``paramm``), ambiguous alias pairs and dangling references are errors;
* every shipped example still validates with ``ok=True, errors=[]``.

Also covers ``6.2astra``'s last P2 nit: a summary-only detector profile field
``{"id": "X", "total_bits": 4, "current_int": 3}`` must keep ``current_int == 3`` and
derive its LSB-first bits (``"1100"``) instead of padding zeros over the integer.
"""
from __future__ import annotations

import ast
from dataclasses import asdict
import json
from pathlib import Path
from typing import Any

import pytest

from ir_test_designer.core.project import (
    KNOWN_WIDGET_BIND_KEYS,
    ParamSpec,
    ProjectSpec,
    WidgetSpec,
    canonical_bind_flow,
    canonical_bind_param,
    load_project,
    new_default_project,
    normalize_widget_bind,
    save_project,
    widget_bind_problems,
)
from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.validation import validate_project
from ir_test_runner.direct_hardware import create_runner_registry
from ir_test_runner.project_tools import _group_profile_fields, validate_ws_project

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
EXAMPLES = ROOT / "examples"

PROJECT_MODULE = SRC / "ir_test_designer" / "core" / "project.py"
PROJECT_TOOLS_MODULE = SRC / "ir_test_runner" / "project_tools.py"
ZERO_QT_SOURCES = (PROJECT_MODULE, PROJECT_TOOLS_MODULE)

SHIPPED_EXAMPLES = ("ws1000-full-bench-control", "ws1000-fpa-production", "ws1000-real-bench")

FORBIDDEN_MODULE_ROOTS = {"PySide6", "silx", "shiboken6"}
FORBIDDEN_MODULE_PREFIXES = ("ir_test_designer.gui",)


# --------------------------------------------------------------------------- helpers


def _imported_modules(path: Path) -> set[str]:
    """Absolute module names imported at **module level** by ``path`` (AST, no execution).

    Function-local (lazy) imports are deliberately ignored: ``project_tools`` renders
    previews through an optional, in-function GUI toolkit import while staying importable
    with zero GUI modules loaded (guarded by its own subprocess test).
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()

    def visit(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module and not node.level:
                    modules.add(node.module)
                    modules.update(f"{node.module}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.If):
                # ``if TYPE_CHECKING:``-style module-level blocks.
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                # ``try: import numpy`` / ``except ImportError:`` guards.
                visit(node.body)
                for handler in node.handlers:
                    visit(handler.body)
                visit(node.orelse)
                visit(node.finalbody)

    visit(tree.body)
    return modules


def _string_constants(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _bind_project(
    tmp_path: Path,
    widgets: list[WidgetSpec],
    *,
    parameters: list[ParamSpec] | None = None,
) -> Path:
    """Save a minimal valid project whose page carries the widgets under test."""
    project = new_default_project("绑定契约测试工程")
    project.pages[0].widgets = list(widgets)
    if parameters is not None:
        project.parameters = list(parameters)
    root = tmp_path / "bind_project"
    save_project(project, root)
    return root


def _widget(widget_id: str, bind: dict[str, Any], *, x: int = 20) -> WidgetSpec:
    return WidgetSpec(id=widget_id, kind="kpi", title=widget_id, x=x, y=20, w=120, h=40, bind=bind)


def _errors(result: dict[str, Any]) -> list[str]:
    return [str(message) for message in result["errors"]]


# ------------------------------------------------------------------- zero Qt guard


@pytest.mark.parametrize("path", ZERO_QT_SOURCES, ids=lambda p: p.name)
def test_contract_sources_are_zero_qt(path: Path) -> None:
    """AST guard: no Qt/GUI module is imported at *module import* time."""
    assert path.is_file(), path
    for module in _imported_modules(path):
        root = module.split(".")[0]
        assert root not in FORBIDDEN_MODULE_ROOTS, f"{path.name} 引入了 Qt 模块: {module}"
        assert not module.startswith(FORBIDDEN_MODULE_PREFIXES), (
            f"{path.name} 引入了界面层: {module}"
        )


def test_core_project_source_has_no_qt_strings() -> None:
    """The pure show-model source never even names a GUI toolkit (no lazy-bypass carrot)."""
    for literal in _string_constants(PROJECT_MODULE):
        assert not literal.startswith(tuple(FORBIDDEN_MODULE_ROOTS)), (
            f"{PROJECT_MODULE.name} 内出现 Qt 字符串: {literal!r}"
        )


def test_importing_contract_modules_loads_no_qt() -> None:
    """Stronger guard for ``project_tools``: its lazy preview import stays lazy."""
    import os
    import subprocess
    import sys

    code = (
        "import sys\n"
        "import ir_test_designer.core.project as project\n"
        "import ir_test_runner.project_tools as project_tools\n"
        "banned = sorted("
        "name for name in ('PySide6', 'silx', 'shiboken6', 'ir_test_designer.gui')"
        " if name in sys.modules)\n"
        "print(project.SCHEMA_VERSION, banned)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), env.get("PYTHONPATH", "")]).strip(os.pathsep)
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
    assert result.stdout.strip() == "1 []", result.stdout


# ------------------------------------------------------- known keys / canonicalizers


def test_known_bind_keys_cover_every_shipped_bind_key() -> None:
    """Audited contract: every ``bind`` key used by the shipped examples is known."""
    used: set[str] = set()
    for name in SHIPPED_EXAMPLES:
        document = json.loads((EXAMPLES / name / "project.json").read_text(encoding="utf-8"))
        stack = [document]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                bind = node.get("bind")
                if isinstance(bind, dict):
                    used.update(str(key) for key in bind)
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    assert used, "示例工程里没有任何 bind 键，审计失效"
    assert used <= KNOWN_WIDGET_BIND_KEYS, sorted(used - KNOWN_WIDGET_BIND_KEYS)
    # The aliases the task calls out explicitly are all part of the contract.
    for key in ("flow", "flow_id", "param", "param_id", "source", "command"):
        assert key in KNOWN_WIDGET_BIND_KEYS, key
    # A typo-shaped key is never part of it.
    for key in ("paramm", "flow_idd", "paramID", "Source"):
        assert key not in KNOWN_WIDGET_BIND_KEYS, key


def test_canonical_helpers_follow_runtime_precedence() -> None:
    # The runner resolves ``param_id`` before ``param`` and ``flow`` before ``flow_id``.
    assert canonical_bind_param({"param_id": "prm_a"}) == "prm_a"
    assert canonical_bind_param({"param": "integration_us"}) == "integration_us"
    assert canonical_bind_param({"param_id": "prm_a", "param": "b"}) == "prm_a"
    assert canonical_bind_param({"param": "  "}) == ""
    assert canonical_bind_param(None) == ""

    assert canonical_bind_flow({"flow_id": "flow_main"}) == "flow_main"
    assert canonical_bind_flow({"flow": "flow_x"}) == "flow_x"
    assert canonical_bind_flow({"flow": "flow_x", "flow_id": "flow_y"}) == "flow_x"
    assert canonical_bind_flow({}) == ""


def test_normalize_widget_bind_collapses_aliases_without_hiding_typos() -> None:
    normalized = normalize_widget_bind(
        {
            "flow_id": " flow_main ",
            "param": "integration_us",
            "source": " mean_dn ",
            "paramm": "typo",
            "args": {},
            "blank": "   ",
        }
    )
    assert normalized == {
        "source": "mean_dn",
        "paramm": "typo",
        "args": {},
        "flow": "flow_main",
        "param": "integration_us",
    }
    # Pure helper: it never mutates its input.
    source = {"param_id": "prm_tint"}
    normalize_widget_bind(source)
    assert source == {"param_id": "prm_tint"}


def test_widget_spec_round_trip_keeps_bind_keys_verbatim() -> None:
    """No normalization on load/save: stored keys (and the revision digest) stay verbatim."""
    raw = {
        "id": "w_keep",
        "kind": "number_input",
        "title": "积分时间",
        "bind": {"param_id": "prm_tint", "flow": "flow_main", "source": "mean_dn"},
    }
    widget = WidgetSpec.from_dict(raw)
    assert widget.bind == raw["bind"]
    assert asdict(widget)["bind"] == raw["bind"]


# ------------------------------------------------------- alias validation (ok / error)


def test_valid_bind_aliases_pass_validation(tmp_path: Path) -> None:
    project = new_default_project("别名工程")
    param_id = project.parameters[0].id
    param_name = project.parameters[0].name
    flow_id = project.flows[0].id
    widgets = [
        _widget("w_param_by_name", {"param": param_name}, x=20),
        _widget("w_param_by_id", {"param": param_id}, x=180),
        _widget("w_param_id_legacy", {"param_id": param_id}, x=340),
        _widget("w_flow_alias", {"flow": flow_id}, x=500),
        _widget("w_flow_id_legacy", {"flow_id": flow_id}, x=660),
        _widget("w_source", {"source": "mean_dn"}, x=820),
    ]
    root = _bind_project(tmp_path, widgets)

    result = validate_ws_project(root)

    assert result["ok"] is True, result["errors"]
    assert result["errors"] == []


def test_unknown_bind_key_fails_validation(tmp_path: Path) -> None:
    root = _bind_project(
        tmp_path,
        [_widget("w_typo", {"paramm": "integration_us"})],
    )

    result = validate_ws_project(root)

    assert result["ok"] is False
    errors = _errors(result)
    assert any("w_typo" in message and "未知绑定键" in message and "paramm" in message
               for message in errors), errors


def test_dangling_bind_param_fails_validation(tmp_path: Path) -> None:
    for index, bind in enumerate(({"param": "nonexistent_var"}, {"param_id": "prm_missing"})):
        root = _bind_project(tmp_path / str(index), [_widget("w_bad_param", bind)])
        result = validate_ws_project(root)
        assert result["ok"] is False, bind
        errors = _errors(result)
        assert any("w_bad_param" in message and "不存在的工程参数" in message for message in errors), (
            bind,
            errors,
        )


def test_dangling_bind_flow_fails_validation(tmp_path: Path) -> None:
    for index, bind in enumerate(({"flow": "nonexistent_flow"}, {"flow_id": "flow_missing"})):
        root = _bind_project(tmp_path / str(index), [_widget("w_bad_flow", bind)])
        result = validate_ws_project(root)
        assert result["ok"] is False, bind
        errors = _errors(result)
        assert any("w_bad_flow" in message and "不存在的流程" in message for message in errors), (
            bind,
            errors,
        )


def test_ambiguous_alias_pair_fails_validation(tmp_path: Path) -> None:
    """Two *different* existing parameters/flow targets in one widget are a conflict."""
    root = _bind_project(
        tmp_path,
        [
            _widget(
                "w_conflict",
                {"flow": "flow_main", "flow_id": "flow_other", "param": "a", "param_id": "b"},
            )
        ],
        parameters=[
            ParamSpec(id="prm_a", name="a", type="float", default=1.0),
            ParamSpec(id="prm_b", name="b", type="float", default=2.0),
        ],
    )

    result = validate_ws_project(root)

    assert result["ok"] is False
    errors = _errors(result)
    assert any("w_conflict" in message and "指向不同流程" in message for message in errors), errors
    assert any("w_conflict" in message and "指向不同参数" in message for message in errors), errors


def test_same_parameter_alias_pair_is_not_a_conflict(tmp_path: Path) -> None:
    """P2-1: ``param`` + ``param_id`` resolving to one parameter must pass everything."""
    parameters = [ParamSpec(id="prm", name="gain", type="float", default=1.0)]
    root = _bind_project(
        tmp_path,
        [_widget("w_same", {"param": "gain", "param_id": "prm"})],
        parameters=parameters,
    )

    project = load_project(root)
    assert widget_bind_problems(project) == []
    bind_issues = [
        issue
        for issue in validate_project(project, create_runner_registry())
        if issue.location_id == "w_same"
    ]
    assert bind_issues == []

    result = validate_ws_project(root)
    assert result["ok"] is True, result["errors"]
    assert result["errors"] == []
    assert result["warnings"] == []


def test_unresolved_alias_pair_reports_the_dangling_side(tmp_path: Path) -> None:
    parameters = [ParamSpec(id="prm_gain", name="gain", type="float", default=1.0)]
    root = _bind_project(
        tmp_path,
        [_widget("w_mixed", {"param": "ghost", "param_id": "prm_gain"})],
        parameters=parameters,
    )

    result = validate_ws_project(root)

    assert result["ok"] is False
    errors = _errors(result)
    assert any("w_mixed" in message and "不存在的工程参数: ghost" in message for message in errors), (
        errors
    )
    # The resolvable side must not be reported as dangling too.
    assert not any("不存在的工程参数: prm_gain" in message for message in errors), errors


def test_core_validator_rejects_bind_contract_violations() -> None:
    """P2-1: the Designer's core ``validate_project`` owns the same strict contract."""
    project = new_default_project("核心校验工程")
    flow_id = project.flows[0].id
    project.parameters = [
        ParamSpec(id="prm_gain", name="gain", type="float", default=1.0),
        ParamSpec(id="prm_offset", name="offset", type="float", default=0.0),
    ]
    project.pages[0].widgets = [
        WidgetSpec(id="w_typo", kind="kpi", title="typo", bind={"paramm": "gain"}),
        WidgetSpec(id="w_bad_param", kind="kpi", title="dp", bind={"param": "ghost"}),
        WidgetSpec(id="w_bad_flow", kind="kpi", title="df", bind={"flow": "ghost_flow"}),
        WidgetSpec(
            id="w_flow_conflict",
            kind="kpi",
            title="cf",
            bind={"flow": flow_id, "flow_id": "flow_other"},
        ),
        WidgetSpec(
            id="w_param_conflict",
            kind="kpi",
            title="pc",
            bind={"param": "gain", "param_id": "prm_offset"},
        ),
        WidgetSpec(id="w_ok", kind="kpi", title="ok", bind={"param": "gain", "param_id": "prm_gain"}),
    ]

    issues = validate_project(project, create_runner_registry())
    bind_issues = [issue for issue in issues if issue.location_kind == "widget"]
    by_widget: dict[str, list[str]] = {}
    for issue in bind_issues:
        by_widget.setdefault(issue.location_id, []).append(issue.message)

    assert all(issue.severity == "error" for issue in bind_issues)
    assert any("未知绑定键: paramm" in message for message in by_widget["w_typo"])
    assert any("不存在的工程参数: ghost" in message for message in by_widget["w_bad_param"])
    assert any("不存在的流程: ghost_flow" in message for message in by_widget["w_bad_flow"])
    assert any("指向不同流程" in message for message in by_widget["w_flow_conflict"])
    assert any("指向不同参数" in message for message in by_widget["w_param_conflict"])
    # Same-parameter aliases are valid and must stay silent.
    assert "w_ok" not in by_widget
    # The issue still points at the owning page (Designer double-click navigation).
    assert all(issue.parent_id == project.pages[0].id for issue in bind_issues)


def test_widget_bind_problems_reports_contract_violations_directly(tmp_path: Path) -> None:
    project = ProjectSpec(
        project_id="proj_contract",
        name="契约直测",
        pages=[
            (
                new_default_project("tmp").pages[0].__class__(
                    id="page_x",
                    title="页",
                    widgets=[
                        WidgetSpec(id="w_ok", kind="kpi", title="OK", bind={"source": "mean_dn"}),
                        WidgetSpec(id="w_typo", kind="kpi", title="Typo", bind={"paramm": "x"}),
                        WidgetSpec(
                            id="w_dangling", kind="kpi", title="Dangling", bind={"param": "ghost"}
                        ),
                    ],
                )
            )
        ],
        flows=new_default_project("tmp").flows,
        parameters=new_default_project("tmp").parameters,
    )
    problems = widget_bind_problems(project)
    ids = {widget_id for widget_id, _message in problems}
    assert ids == {"w_typo", "w_dangling"}
    assert any("未知绑定键: paramm" in message for _wid, message in problems)
    assert any("不存在的工程参数: ghost" in message for _wid, message in problems)


# ------------------------------------------------------------ shipped examples stay green


@pytest.mark.parametrize("name", SHIPPED_EXAMPLES)
def test_shipped_examples_validate_with_the_strict_contract(name: str) -> None:
    result = validate_ws_project(EXAMPLES / name)

    assert result["ok"] is True, result["errors"]
    assert result["errors"] == []
    assert result["warnings"] == []


def test_example_binds_resolve_to_real_targets() -> None:
    """Every shipped ``bind`` target exists (no example needs the alias fallback removed)."""
    for name in SHIPPED_EXAMPLES:
        project = load_project(EXAMPLES / name)
        assert widget_bind_problems(project) == [], name


def test_inspect_reports_normalized_bind_contract(tmp_path: Path) -> None:
    from ir_test_runner.project_tools import inspect_ws_project

    root = _bind_project(
        tmp_path,
        [_widget("w_inspect", {"param": "integration_us", "paramm": "typo"})],
    )

    report = inspect_ws_project(root)
    widget = next(
        widget
        for page in report["pages"]
        for widget in page["widgets"]
        if widget["id"] == "w_inspect"
    )

    assert widget["bind"] == {"param": "integration_us", "paramm": "typo"}
    assert widget["bind_param"] == "integration_us"
    assert widget["bind_flow"] == ""
    assert widget["bind_normalized"]["param"] == "integration_us"
    assert widget["bind_unknown_keys"] == ["paramm"]


# --------------------------------------- 6.2astra P2 nit: summary-only explicit integer


def test_fallback_summary_keeps_explicit_int_and_derives_lsb_first_bits() -> None:
    fields = _group_profile_fields([{"id": "X", "total_bits": 4, "current_int": 3}])

    assert len(fields) == 1
    field = fields[0]
    assert field["id"] == "X"
    assert field["total_bits"] == 4
    assert field["current_int"] == 3, "summary-only current_int must never be zeroed"
    assert field["current_bits"] == "1100"


def test_fallback_summary_prefers_bit_evidence_over_the_integer() -> None:
    # Explicit bit strings / raw segments stay authoritative.
    by_bits = _group_profile_fields([{"id": "Y", "total_bits": 4, "current_bits": "1100"}])
    by_segments = _group_profile_fields(
        [{"id": "Z", "start_bit": 0, "bit_length": 4, "value": "1100"}]
    )
    for field in (by_bits[0], by_segments[0]):
        assert field["current_bits"] == "1100"
        assert field["current_int"] == 3


def test_fallback_summary_multiple_summary_only_fields(tmp_path: Path) -> None:
    fields = _group_profile_fields(
        [
            {"id": "A", "total_bits": 8, "current_int": 0x5A},
            {"id": "B", "total_bits": 3, "current_int": 5},
        ]
    )
    by_id = {field["id"]: field for field in fields}
    assert by_id["A"]["current_int"] == 0x5A
    assert by_id["A"]["current_bits"] == "01011010"
    assert by_id["B"]["current_int"] == 5
    assert by_id["B"]["current_bits"] == "101"


def test_profile_inspect_cli_keeps_summary_only_int(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End-to-end: the fallback JSONC parser keeps a summary-only ``current_int``."""
    from ir_test_runner import project_tools

    # Exercise the self-contained parser (documented fallback when the model is absent).
    monkeypatch.setattr(project_tools, "_detector_profile_model", lambda: None)
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "detector": {"id": "MINI", "name": "MINI"},
                "config_data": {
                    "command": "0x52",
                    "byte_length": "0x01",
                    "fields": [
                        {"id": "MODE", "name": "模式", "total_bits": 4, "current_int": 3}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    report = project_tools.inspect_detector_profile(profile_path)

    field = next(field for field in report["fields"] if field["id"] == "MODE")
    assert field["current_int"] == 3
    assert field["current_bits"] == "1100"


def test_fallback_summary_rejects_out_of_range_explicit_int(tmp_path: Path) -> None:
    """P2-2: ``current_int`` must fit the declared width instead of yielding contradictions."""
    for value, total_bits in ((16, 4), (-1, 4), (256, 8)):
        with pytest.raises(ValueError) as error:
            _group_profile_fields([{"id": "X", "total_bits": total_bits, "current_int": value}])
        assert f"current_int={value}" in str(error.value)
        assert f"超出 {total_bits} 位无符号范围" in str(error.value)
    # The inclusive upper bound of the width is still valid.
    field = _group_profile_fields([{"id": "X", "total_bits": 4, "current_int": 15}])[0]
    assert field["current_int"] == 15
    assert field["current_bits"] == "1111"


def test_mcp_profile_tool_reports_out_of_range_explicit_int(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P2-2 end-to-end: the MCP wrapper turns the range error into ``ok=False``."""
    from ir_test_runner import project_tools, ws_mcp_server

    monkeypatch.setattr(project_tools, "_detector_profile_model", lambda: None)
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "detector": {"id": "MINI", "name": "MINI"},
                "config_data": {
                    "command": "0x52",
                    "byte_length": "0x01",
                    "fields": [
                        {"id": "MODE", "name": "模式", "total_bits": 4, "current_int": 16}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        project_tools.inspect_detector_profile(profile_path)

    report = ws_mcp_server.inspect_detector_profile(str(profile_path))
    assert report["ok"] is False
    assert "current_int=16" in report["error"]
    assert "超出 4 位无符号范围" in report["error"]
