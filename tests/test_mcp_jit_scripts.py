"""JIT MCP script delivery: incremental atomic save, script/flow edits, offline contract tests.

Covers the Track-1 contract:

* ``ir_test_runner.script_tester`` / ``core/project.py`` stay **zero Qt** (AST guard);
* one atomic ``apply_ws_project_edits`` batch can create a script + flow + button while
  untouched sibling scripts keep their exact bytes (CRLF included);
* every rejection path (path escape, case collision, syntax error, Qt import, missing entry,
  untracked orphan, bad bind key, stale revision) leaves the disk byte-identical;
* rollback fault injection: a failed ``os.replace`` restores backups, and a failed restore
  keeps the backup file on disk instead of deleting the only copy of the previous bytes;
* ``test_ws_script`` candidate/on-disk modes, mismatch diffs, timeout kill, Qt rejection,
  large stdin payloads and ``check_files`` artifact verification in a temp cwd.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ProjectSpec,
    ScriptSpec,
    WidgetSpec,
    load_project,
    project_revision,
    resolve_project_script_path,
    save_project,
)
from ir_test_runner import project_tools, ws_mcp_server
from ir_test_runner.engine import RunnerEngine, RunnerState
from ir_test_runner.project_tools import (
    edit_ws_project,
    validate_script_source,
    validate_ws_project,
)
from ir_test_runner.script_tester import test_ws_script as run_ws_script_test
from ir_test_runner.snapshot import load_snapshot

ROOT = Path(__file__).resolve().parents[1]

#: Sibling script bytes that must survive every incremental save untouched (CRLF on purpose).
SIBLING_SOURCE = (
    '"""Sibling script: never rewritten by an incremental MCP save."""\r\n'
    "\r\n"
    "def run(ctx, inputs, params):\r\n"
    '    return {"sibling": True}\r\n'
)

RUN_STUB = "def run(ctx, inputs, params):\n    return {}\n"
EDIT_SOURCE = "def run(ctx, inputs, params):\n    return {\"doubled\": inputs.get('value', 0) * 2}\n"
WRITER_SOURCE = (
    "def run(ctx, inputs, params):\n"
    '    with open("artifact.bin", "wb") as handle:\n'
    '        handle.write(b"X" * 2048)\n'
    '    return {"written": True}\n'
)
CMAKE_SOURCE = 'def run(ctx, inputs, params):\n    return {"cmax": 1234.5}\n'


# --------------------------------------------------------------------------- helpers
def _base_project() -> ProjectSpec:
    return ProjectSpec(
        project_id="proj_jit_scripts",
        name="JIT 脚本交付工程",
        pages=[
            PageSpec(
                id="page_main",
                title="主页面",
                widgets=[
                    WidgetSpec(
                        id="w_btn_existing",
                        kind="button",
                        title="既有按钮",
                        x=20,
                        y=20,
                        w=160,
                        h=40,
                        bind={"flow": "flow_main"},
                    )
                ],
            )
        ],
        flows=[
            FlowSpec(
                id="flow_main",
                name="主流程",
                nodes=[FlowNodeSpec(id="n_init", module_id="detector.init", name="初始化")],
            )
        ],
        scripts=[
            ScriptSpec(
                id="scr_keep",
                name="保持脚本",
                path="scripts/keep.py",
                entry="run",
                content=RUN_STUB,
            ),
            ScriptSpec(
                id="scr_edit",
                name="待改脚本",
                path="scripts/edit.py",
                entry="run",
                content=EDIT_SOURCE,
            ),
            ScriptSpec(
                id="scr_writer",
                name="产物脚本",
                path="scripts/writer.py",
                entry="run",
                content=WRITER_SOURCE,
            ),
        ],
        resources=[],
    )


def _project_dir(tmp_path: Path) -> Path:
    """Saved project with an untouched sibling script whose bytes are exact CRLF."""
    root = tmp_path / "proj"
    save_project(_base_project(), root)
    (root / "scripts" / "keep.py").write_bytes(SIBLING_SOURCE.encode("utf-8"))
    return root


def _fingerprint(root: Path) -> dict[str, bytes]:
    """Every file under ``root`` with its exact bytes (temp/backup leftovers included)."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _upsert(script_id: str, path: str, content: str, **extra) -> dict:
    op = {
        "op": "upsert_script",
        "script": {"id": script_id, "name": script_id, "path": path, "entry": "run"},
        "content": content,
    }
    op.update(extra)
    return op


# --------------------------------------------------------------------------- zero Qt
@pytest.mark.parametrize(
    "relative_path",
    ["src/ir_test_runner/script_tester.py", "src/ir_test_designer/core/project.py"],
)
def test_core_and_tester_are_zero_qt_by_ast(relative_path: str) -> None:
    tree = ast.parse((ROOT / relative_path).read_text(encoding="utf-8"))
    banned: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [module] + [f"{module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            if name.split(".", 1)[0] in {"PySide6", "PyQt5", "PyQt6", "silx"}:
                banned.append(name)
            elif name == "ir_test_designer.gui" or name.startswith("ir_test_designer.gui."):
                banned.append(name)
    assert banned == [], f"{relative_path} 不得导入 Qt/GUI: {banned}"


def test_script_tester_is_reexported_without_pulling_qt() -> None:
    assert project_tools.test_ws_script is run_ws_script_test
    code = (
        "import sys, ir_test_runner.script_tester, ir_test_runner.project_tools; "
        "bad = [m for m in sys.modules "
        "if m.startswith(('PySide6', 'silx', 'ir_test_designer.gui'))]; "
        "assert not bad, bad"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------- one atomic script + flow + button
def test_single_atomic_batch_upserts_script_flow_and_widget(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    keep_before = (root / "scripts" / "keep.py").read_bytes()
    edit_before = (root / "scripts" / "edit.py").read_bytes()
    rev0 = project_revision(root)

    changed_source = 'def run(ctx, inputs, params):\n    return {"doubled": 42}\n'
    result = edit_ws_project(
        root,
        [
            _upsert("scr_cmax", "scripts/cmax.py", CMAKE_SOURCE),
            {
                "op": "add_flow",
                "flow": {
                    "id": "flow_cmax",
                    "name": "Cmax 流程",
                    "nodes": [
                        {
                            "id": "n_cmax",
                            "module_id": "script.python",
                            "name": "Cmax 计算",
                            "params": {"script_id": "scr_cmax"},
                        }
                    ],
                },
            },
            {
                "op": "add_widget",
                "page_id": "page_main",
                "widget": {
                    "id": "w_btn_cmax",
                    "kind": "button",
                    "title": "计算 Cmax",
                    "x": 20,
                    "y": 90,
                    "w": 160,
                    "h": 40,
                    "bind": {"flow": "flow_cmax"},
                },
            },
            _upsert("scr_edit", "scripts/edit.py", changed_source),
        ],
        expected_revision=rev0,
    )

    assert result["saved"] is True, result
    assert result["conflict"] is False
    assert result["previous_revision"] == rev0
    assert result["revision"] and result["revision"] != rev0
    assert result["validation"]["ok"] is True, result["validation"]
    assert result["validation"]["errors"] == []
    assert sorted(result["scripts_written"]) == ["scr_cmax", "scr_edit"]
    # The returned revision describes the bytes actually on disk.
    assert project_revision(root) == result["revision"]

    # Untouched sibling keeps its exact bytes, CRLF included; the touched script changed.
    assert (root / "scripts" / "keep.py").read_bytes() == keep_before
    assert b"\r\n" in keep_before
    assert (root / "scripts" / "edit.py").read_bytes() != edit_before
    assert (root / "scripts" / "cmax.py").read_text(encoding="utf-8") == CMAKE_SOURCE
    assert not list(root.glob(".*"))  # no .tmp/.bak leftovers

    loaded = load_project(root)
    assert {script.id for script in loaded.scripts} == {"scr_keep", "scr_edit", "scr_cmax",
                                                        "scr_writer"}
    assert next(s for s in loaded.scripts if s.id == "scr_edit").content == changed_source
    assert {flow.id for flow in loaded.flows} == {"flow_main", "flow_cmax"}
    widget = next(
        widget for page in loaded.pages for widget in page.widgets if widget.id == "w_btn_cmax"
    )
    assert widget.bind == {"flow": "flow_cmax"}

    validation = validate_ws_project(root)
    assert validation["ok"] is True, validation
    assert validation["errors"] == []


def test_update_flow_and_delete_script_file_are_atomic(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    keep_before = (root / "scripts" / "keep.py").read_bytes()
    rev0 = project_revision(root)

    result = edit_ws_project(
        root,
        [
            {
                "op": "update_flow",
                "flow_id": "flow_main",
                "patch": {
                    "name": "主流程（改名）",
                    "nodes": [
                        {"id": "n_init", "module_id": "detector.init", "name": "初始化"},
                        {"id": "n_noise", "module_id": "analysis.noise3d", "name": "噪声评价"},
                    ],
                },
            },
            {"op": "delete_script", "script_id": "scr_writer", "delete_file": True},
        ],
        expected_revision=rev0,
    )

    assert result["saved"] is True, result
    assert result["script_files_deleted"] == ["scripts/writer.py"]
    assert not (root / "scripts" / "writer.py").exists()
    assert (root / "scripts" / "keep.py").read_bytes() == keep_before
    loaded = load_project(root)
    assert next(flow for flow in loaded.flows if flow.id == "flow_main").name == "主流程（改名）"
    assert {script.id for script in loaded.scripts} == {"scr_keep", "scr_edit"}
    assert validate_ws_project(root)["ok"] is True


def test_delete_script_refuses_scripts_referenced_by_the_candidate_flows(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    before = _fingerprint(root)

    with pytest.raises(ValueError, match="仍被流程引用"):
        edit_ws_project(
            root,
            [
                {
                    "op": "add_flow",
                    "flow": {
                        "id": "flow_uses_edit",
                        "name": "引用脚本流程",
                        "nodes": [
                            {
                                "id": "n_edit",
                                "module_id": "script.python",
                                "name": "调用脚本",
                                "params": {"script_id": "scr_edit"},
                            }
                        ],
                    },
                },
                {"op": "delete_script", "script_id": "scr_edit", "delete_file": True},
            ],
        )

    assert _fingerprint(root) == before


# --------------------------------------------------- rejections leave the disk untouched
def _case_escape(root: Path) -> list[dict]:
    return [_upsert("scr_evil", "../evil.py", RUN_STUB)]


def _case_case_collision(root: Path) -> list[dict]:
    return [
        _upsert("scr_upper", "scripts/A.py", RUN_STUB),
        _upsert("scr_lower", "scripts/a.py", RUN_STUB),
    ]


def _case_syntax_error(root: Path) -> list[dict]:
    return [_upsert("scr_bad_syntax", "scripts/bad_syntax.py", "def run(:\n")]


def _case_qt_import(root: Path) -> list[dict]:
    source = "import PySide6\n\n\ndef run(ctx, inputs, params):\n    return {}\n"
    return [_upsert("scr_qt", "scripts/qt.py", source)]


def _case_missing_entry(root: Path) -> list[dict]:
    source = "def other_name(ctx, inputs, params):\n    return {}\n"
    return [_upsert("scr_no_entry", "scripts/no_entry.py", source)]


def _case_untracked_orphan(root: Path) -> list[dict]:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "orphan.py").write_text(RUN_STUB, encoding="utf-8")
    return [_upsert("scr_orphan", "scripts/orphan.py", RUN_STUB)]


@pytest.mark.parametrize(
    ("builder", "match"),
    [
        (_case_escape, "脚本路径"),
        (_case_case_collision, "大小写不敏感冲突|重复的脚本路径"),
        (_case_syntax_error, "语法"),
        (_case_qt_import, "Qt"),
        (_case_missing_entry, "入口"),
        (_case_untracked_orphan, "无主文件"),
    ],
    ids=[
        "path_escape",
        "case_collision",
        "syntax_error",
        "qt_import",
        "missing_entry",
        "untracked_orphan",
    ],
)
def test_rejected_batches_leave_disk_untouched(tmp_path: Path, builder, match: str) -> None:
    root = _project_dir(tmp_path)
    operations = builder(root)  # a case may plant an on-disk orphan before we fingerprint
    before = _fingerprint(root)
    revision_before = project_revision(root)

    with pytest.raises(ValueError, match=match):
        edit_ws_project(root, operations)

    assert _fingerprint(root) == before, "拒绝的批次不得写入任何文件"
    assert project_revision(root) == revision_before


def test_untracked_orphan_can_be_overwritten_when_explicitly_allowed(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    (root / "scripts" / "orphan.py").write_text("def run(ctx, inputs, params):\n    return {}\n", encoding="utf-8")
    replacement = 'def run(ctx, inputs, params):\n    return {"adopted": True}\n'

    result = edit_ws_project(
        root,
        [
            _upsert(
                "scr_orphan",
                "scripts/orphan.py",
                replacement,
                allow_overwrite_untracked=True,
            )
        ],
    )

    assert result["saved"] is True, result
    assert (root / "scripts" / "orphan.py").read_text(encoding="utf-8") == replacement
    assert next(s for s in load_project(root).scripts if s.id == "scr_orphan").path == "scripts/orphan.py"


def test_bad_bind_key_in_same_batch_is_rejected_and_disk_untouched(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    before = _fingerprint(root)

    result = edit_ws_project(
        root,
        [
            _upsert("scr_cmax", "scripts/cmax.py", CMAKE_SOURCE),
            {
                "op": "add_widget",
                "page_id": "page_main",
                "widget": {
                    "id": "w_bad_bind",
                    "kind": "kpi",
                    "title": "坏绑定",
                    "x": 220,
                    "y": 20,
                    "w": 160,
                    "h": 60,
                    "bind": {"paramm": "typo"},
                },
            },
        ],
    )

    assert result["saved"] is False
    assert result["conflict"] is False
    assert result["validation"]["ok"] is False
    assert any("paramm" in message for message in result["validation"]["errors"])
    assert _fingerprint(root) == before


def test_stale_expected_revision_conflicts_without_touching_disk(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    rev0 = project_revision(root)

    first = edit_ws_project(
        root,
        [{"op": "update_widget", "widget_id": "w_btn_existing", "patch": {"title": "第一次"}}],
        expected_revision=rev0,
    )
    assert first["saved"] is True, first
    snapshot = _fingerprint(root)

    stale = edit_ws_project(
        root,
        [{"op": "update_widget", "widget_id": "w_btn_existing", "patch": {"title": "过期修订"}}],
        expected_revision=rev0,
    )

    assert stale["saved"] is False
    assert stale["conflict"] is True
    assert stale["current_revision"] == first["revision"]
    assert _fingerprint(root) == snapshot


def test_save_project_rejects_escaping_non_py_and_colliding_paths(tmp_path: Path) -> None:
    escaping = _base_project()
    escaping.scripts.append(
        ScriptSpec(id="scr_escape", name="越界", path="../escape.py", content=RUN_STUB)
    )
    with pytest.raises(ValueError, match="脚本路径"):
        save_project(escaping, tmp_path / "escape")
    assert not (tmp_path / "escape" / "project.json").exists()

    non_py = _base_project()
    non_py.scripts.append(
        ScriptSpec(id="scr_txt", name="非 py", path="scripts/notes.txt", content=RUN_STUB)
    )
    with pytest.raises(ValueError, match=r"\.py"):
        save_project(non_py, tmp_path / "non_py")
    assert not (tmp_path / "non_py" / "project.json").exists()

    colliding = _base_project()
    colliding.scripts.append(
        ScriptSpec(id="scr_upper", name="A", path="scripts/A.py", content=RUN_STUB)
    )
    colliding.scripts.append(
        ScriptSpec(id="scr_lower", name="a", path="scripts/a.py", content=RUN_STUB)
    )
    with pytest.raises(ValueError, match="重复的脚本路径"):
        save_project(colliding, tmp_path / "collide")
    assert not (tmp_path / "collide" / "project.json").exists()

    with pytest.raises(ValueError, match="未在工程中声明"):
        save_project(
            _base_project(),
            tmp_path / "unknown_id",
            only_script_ids=["scr_does_not_exist"],
        )


def test_save_project_default_and_write_scripts_false_stay_backward_compatible(
    tmp_path: Path,
) -> None:
    full = tmp_path / "full"
    manifest = save_project(_base_project(), full)
    assert manifest == full / "project.json"
    assert (full / "scripts" / "keep.py").is_file()
    assert (full / "scripts" / "edit.py").is_file()

    manifest_only = tmp_path / "manifest_only"
    save_project(_base_project(), manifest_only, write_scripts=False)
    assert (manifest_only / "project.json").is_file()
    assert not (manifest_only / "scripts").exists()


# --------------------------------------------------- rollback fault injection
def test_failed_replace_restores_every_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project_dir(tmp_path)
    manifest_before = (root / "project.json").read_bytes()
    keep_before = (root / "scripts" / "keep.py").read_bytes()
    edit_before = (root / "scripts" / "edit.py").read_bytes()
    real_replace = os.replace

    def flaky_replace(src, dst):
        src_name = Path(str(src)).name
        dst_name = Path(str(dst)).name
        if dst_name == "project.json" and src_name.endswith(".tmp"):
            raise OSError("injected replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr("ir_test_designer.core.project.os.replace", flaky_replace)
    with pytest.raises(OSError, match="injected replace failure"):
        edit_ws_project(
            root,
            [
                _upsert("scr_cmax", "scripts/cmax.py", CMAKE_SOURCE),
                _upsert("scr_edit", "scripts/edit.py", 'def run(ctx, inputs, params):\n    return {"two": 2}\n'),
            ],
        )
    monkeypatch.undo()

    # project.json + the already-replaced script were rolled back from their backups.
    assert (root / "project.json").read_bytes() == manifest_before
    assert (root / "scripts" / "edit.py").read_bytes() == edit_before
    assert (root / "scripts" / "keep.py").read_bytes() == keep_before
    assert not (root / "scripts" / "cmax.py").exists()
    assert not list(root.glob(".*")), "回滚成功后不得残留 .tmp/.bak"


def test_failed_restore_keeps_the_backup_file_and_reports_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project_dir(tmp_path)
    manifest_before = (root / "project.json").read_bytes()
    real_replace = os.replace

    def flaky_replace(src, dst):
        src_name = Path(str(src)).name
        dst_name = Path(str(dst)).name
        if dst_name == "project.json" and (
            src_name.endswith(".tmp") or src_name.endswith(".bak")
        ):
            raise OSError("injected replace+restore failure")
        return real_replace(src, dst)

    monkeypatch.setattr("ir_test_designer.core.project.os.replace", flaky_replace)
    with pytest.raises(RuntimeError) as excinfo:
        edit_ws_project(
            root,
            [{"op": "update_widget", "widget_id": "w_btn_existing", "patch": {"title": "提交"}}],
        )
    monkeypatch.undo()

    message = str(excinfo.value)
    assert "已保留备份文件" in message
    backups = list(root.glob(".*project.json*.bak"))
    assert len(backups) == 1, "回滚再次失败时必须保留唯一的备份文件"
    assert str(backups[0]) in message, "异常信息必须包含被保留的备份路径"
    assert backups[0].read_bytes() == manifest_before


# --------------------------------------------------- offline contract tester
def test_test_ws_script_candidate_mode_returns_source_sha256() -> None:
    source = 'def run(ctx, inputs, params):\n    return {"sum": inputs["a"] + inputs["b"]}\n'

    result = run_ws_script_test(
        script_content=source,
        test_vectors=[{"name": "sum", "inputs": {"a": 2, "b": 3}, "expected": {"sum": 5}}],
    )

    assert result["ok"] is True, result
    assert result["mode"] == "candidate"
    assert result["entry"] == "run"
    assert result["source_sha256"] == hashlib.sha256(source.encode("utf-8")).hexdigest()
    assert result["passed"] == 1 and result["failed"] == 0
    assert result["results"][0]["name"] == "sum"


def test_test_ws_script_on_disk_project_mode(tmp_path: Path) -> None:
    root = _project_dir(tmp_path)
    before = _fingerprint(root)

    result = run_ws_script_test(
        project_dir=root,
        script_id="scr_edit",
        test_vectors=[{"inputs": {"value": 21}, "expected": {"doubled": 42}}],
    )

    assert result["ok"] is True, result
    assert result["mode"] == "project"
    assert result["entry"] == "run"
    assert result["source_sha256"] == hashlib.sha256(
        (root / "scripts" / "edit.py").read_bytes().replace(b"\r\n", b"\n")
    ).hexdigest()
    assert _fingerprint(root) == before, "离线验通绝不得修改工程目录"


def test_test_ws_script_survives_script_stdout_noise() -> None:
    """A script printing to stdout must not corrupt the child result protocol."""
    source = (
        "import sys\n"
        "\n"
        "\n"
        "def run(ctx, inputs, params):\n"
        "    print('noisy line')\n"
        "    sys.stdout.write('more noise')\n"
        "    ctx.log('log line')\n"
        '    return {"ok": True}\n'
    )

    result = run_ws_script_test(
        script_content=source, test_vectors=[{"expected": {"ok": True}}]
    )

    assert result["ok"] is True, result
    assert "noisy line" in result["stderr_tail"]


def test_test_ws_script_reports_mismatch_diff() -> None:
    source = 'def run(ctx, inputs, params):\n    return {"sum": inputs["a"] + inputs["b"]}\n'

    result = run_ws_script_test(
        script_content=source,
        test_vectors=[{"name": "wrong", "inputs": {"a": 1, "b": 1}, "expected": {"sum": 3}}],
    )

    assert result["ok"] is False
    assert result["passed"] == 0 and result["failed"] == 1
    diffs = result["results"][0]["diffs"]
    assert diffs and "sum" in diffs[0]


def test_test_ws_script_expect_error_vector() -> None:
    source = 'def run(ctx, inputs, params):\n    raise RuntimeError("boom")\n'

    failing = run_ws_script_test(script_content=source, test_vectors=[{"expect_error": True}])
    assert failing["ok"] is True, failing

    not_raising = run_ws_script_test(
        script_content="def run(ctx, inputs, params):\n    return {}\n",
        test_vectors=[{"expect_error": True}],
    )
    assert not_raising["ok"] is False
    assert not_raising["results"][0]["diffs"] == []


def test_test_ws_script_kills_infinite_loop_on_timeout() -> None:
    source = "def run(ctx, inputs, params):\n    while True:\n        pass\n"

    started = time.monotonic()
    result = run_ws_script_test(
        script_content=source,
        test_vectors=[{"inputs": {}, "expected": {}}],
        timeout_s=0.5,
    )
    elapsed = time.monotonic() - started

    assert result["ok"] is False
    assert result["timeout"] is True
    assert "timeout" in result["error"]
    assert elapsed < 30, f"超时强杀耗时过长: {elapsed:.1f}s"


@pytest.mark.parametrize(
    "source",
    [
        "import PySide6\n\n\ndef run(ctx, inputs, params):\n    return {}\n",
        "from PySide6.QtWidgets import QApplication\n\n\ndef run(ctx, inputs, params):\n    return {}\n",
        "import silx\n\n\ndef run(ctx, inputs, params):\n    return {}\n",
        "import PyQt5.QtCore\n\n\ndef run(ctx, inputs, params):\n    return {}\n",
        "import ir_test_designer.gui.main_window\n\n\ndef run(ctx, inputs, params):\n    return {}\n",
        "from ir_test_designer import gui\n\n\ndef run(ctx, inputs, params):\n    return {}\n",
    ],
)
def test_qt_imports_are_rejected_before_execution(source: str) -> None:
    with pytest.raises(ValueError, match="Qt"):
        validate_script_source(source, "run")
    with pytest.raises(ValueError, match="Qt"):
        run_ws_script_test(script_content=source, test_vectors=[])


def test_script_target_must_be_unambiguous() -> None:
    source = "def run(ctx, inputs, params):\n    return {}\n"
    with pytest.raises(ValueError, match="二选一"):
        run_ws_script_test(script_content=source, project_dir=".", script_id="scr_x")
    with pytest.raises(ValueError, match="必须提供"):
        run_ws_script_test(test_vectors=[])
    with pytest.raises(ValueError, match="上限"):
        run_ws_script_test(
            script_content=source,
            test_vectors=[{"inputs": {"blob": "x" * 4096}}],
            max_payload_bytes=64,
        )


def test_test_ws_script_streams_large_payload_over_stdin() -> None:
    """A >65 KB vector must travel over stdin (no Windows ``WinError 206``)."""
    blob = "x" * 70000
    payload = json.dumps({"blob": blob})
    assert len(payload) > 65000

    result = run_ws_script_test(
        script_content='def run(ctx, inputs, params):\n    return {"n": len(inputs["blob"])}\n',
        test_vectors=[{"inputs": {"blob": blob}, "expected": {"n": 70000}}],
    )

    assert result["ok"] is True, result
    assert result["results"][0]["outputs"] == {"n": 70000}


def test_check_files_verifies_temp_dir_artifacts_without_polluting_project(
    tmp_path: Path,
) -> None:
    root = _project_dir(tmp_path)
    before = _fingerprint(root)

    result = run_ws_script_test(
        project_dir=root,
        script_id="scr_writer",
        test_vectors=[
            {
                "expected": {"written": True},
                "check_files": ["artifact.bin", {"path": "reports/summary.html", "min_bytes": 16}],
            }
        ],
    )

    files = result["results"][0]["files"]
    assert files["artifact.bin"]["ok"] is True
    assert files["artifact.bin"]["bytes"] == 2048
    assert files["reports/summary.html"]["ok"] is False
    assert "不存在" in files["reports/summary.html"]["error"]
    assert result["ok"] is False
    assert not (root / "artifact.bin").exists()
    assert not (root / "reports").exists()
    assert _fingerprint(root) == before


def test_ws_mcp_server_test_ws_script_wrapper(tmp_path: Path) -> None:
    source = 'def run(ctx, inputs, params):\n    return {"sum": inputs["a"] + inputs["b"]}\n'
    vectors = json.dumps([{"inputs": {"a": 1, "b": 2}, "expected": {"sum": 3}}])

    result = ws_mcp_server.test_ws_script(vectors, script_content=source)
    assert result["ok"] is True, result
    assert result["passed"] == 1

    broken = ws_mcp_server.test_ws_script("{not json", script_content=source)
    assert broken["ok"] is False
    assert "JSON" in broken["error"]

    not_a_list = ws_mcp_server.test_ws_script('{"a": 1}', script_content=source)
    assert not_a_list["ok"] is False

    rejected = ws_mcp_server.test_ws_script(
        "[]", script_content="import PySide6\n\n\ndef run(ctx, inputs, params):\n    return {}\n"
    )
    assert rejected["ok"] is False
    assert "Qt" in rejected["error"]

    on_disk = ws_mcp_server.test_ws_script(
        json.dumps([{"inputs": {"value": 5}, "expected": {"doubled": 10}}]),
        project_dir=str(_project_dir(tmp_path)),
        script_id="scr_edit",
    )
    assert on_disk["ok"] is True, on_disk


# --------------------------------------------------- P1-1: byte-exact CRLF script writes
CRLF_CONTINUATION_SOURCE = (
    '"""CRLF script whose line continuation must survive the save verbatim."""\r\n'
    "\r\n"
    "\r\n"
    "def run(ctx, inputs, params):\r\n"
    "    total = 1 + \\\r\n"
    "        2\r\n"
    '    return {"total": total}\r\n'
)


def test_crlf_line_continuation_script_round_trips_byte_exact(tmp_path: Path) -> None:
    """P1-1: ``write_text`` turned CRLF into ``\\r\\r\\n`` and broke line continuations."""
    source = CRLF_CONTINUATION_SOURCE
    assert "1 + \\\r\n" in source
    expected_sha = hashlib.sha256(source.encode("utf-8")).hexdigest()

    # 1) The candidate passes the offline contract test (proves the source itself is valid).
    candidate = run_ws_script_test(
        script_content=source, test_vectors=[{"expected": {"total": 3}}]
    )
    assert candidate["ok"] is True, candidate
    assert candidate["source_sha256"] == expected_sha

    # 2) Committing those exact bytes must not reformat them.
    root = _project_dir(tmp_path)
    result = edit_ws_project(root, [_upsert("scr_crlf", "scripts/crlf.py", source)])
    assert result["saved"] is True, result

    on_disk = (root / "scripts" / "crlf.py").read_bytes()
    assert b"\r\r\n" not in on_disk, "CRLF 脚本被写成 \\r\\r\\n"
    assert on_disk == source.encode("utf-8"), "脚本字节必须与验证过的候选源码完全一致"
    assert hashlib.sha256(on_disk).hexdigest() == candidate["source_sha256"]

    # 3) The headless engine executes the committed CRLF script cleanly.
    flow_result = edit_ws_project(
        root,
        [
            {
                "op": "add_flow",
                "flow": {
                    "id": "flow_crlf",
                    "name": "CRLF 流程",
                    "nodes": [
                        {
                            "id": "n_crlf",
                            "module_id": "script.python",
                            "name": "CRLF 脚本",
                            "params": {"script_id": "scr_crlf"},
                        }
                    ],
                },
            }
        ],
        expected_revision=result["revision"],
    )
    assert flow_result["saved"] is True, flow_result

    snapshot = load_snapshot(root)
    assert snapshot.verify_digests() is True
    assert snapshot.script_digests["scripts/crlf.py"] == expected_sha

    report = RunnerEngine().run(snapshot, flow_id="flow_crlf")
    assert report.state == RunnerState.COMPLETED, report.error
    assert report.vars["total"] == 3


# --------------------------------------------------- P1-2: scripts/ junction escape
def _make_dir_link(link: Path, target: Path) -> bool:
    """Create a directory symlink or Windows junction (best effort)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError, AttributeError):
        pass
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0 and link.is_dir()
    return False


def test_scripts_directory_link_outside_project_is_rejected(tmp_path: Path) -> None:
    """P1-2: ``scripts/`` itself must stay inside the project (junction/symlink escape)."""
    outside = tmp_path / "outside_scripts"
    outside.mkdir()
    root = tmp_path / "proj_linked"
    root.mkdir()
    if not _make_dir_link(root / "scripts", outside):
        pytest.skip("本机无法创建目录联接/符号链接，无法构造逃逸场景")

    with pytest.raises(ValueError, match="scripts|工程"):
        resolve_project_script_path(root, "scripts/evil.py")

    with pytest.raises(ValueError, match="scripts|工程"):
        save_project(_base_project(), root)
    assert list(outside.iterdir()) == [], "工程外目录不得被写入任何脚本"
    assert not (root / "project.json").exists()


def test_scripts_directory_resolve_escape_is_rejected(tmp_path: Path, monkeypatch) -> None:
    """P1-2 (deterministic): a ``scripts/`` resolving outside ``project_root`` is refused."""
    root = tmp_path / "proj"
    (root / "scripts").mkdir(parents=True)
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    scripts_inside = (root / "scripts").resolve()
    real_resolve = Path.resolve

    def fake_resolve(self, *args, **kwargs):
        resolved = real_resolve(self, *args, **kwargs)
        if os.path.normcase(str(resolved)) == os.path.normcase(str(scripts_inside)):
            return outside
        return resolved

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ValueError, match="scripts"):
        resolve_project_script_path(root, "scripts/evil.py")
    with pytest.raises(ValueError, match="scripts"):
        resolve_project_script_path(root, "scripts/nested/deep.py")


# --------------------------------------------------- P1-3: readers wait for the commit
def test_load_snapshot_blocks_until_commit_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3: a lockless reader could see the new script with the old manifest."""
    root = _project_dir(tmp_path)
    real_replace = os.replace
    paused = threading.Event()
    release = threading.Event()

    def pausing_replace(src, dst):
        if Path(str(dst)).name == "project.json" and Path(str(src)).name.endswith(".tmp"):
            paused.set()
            if not release.wait(20):
                raise AssertionError("提交线程等待释放超时")
        return real_replace(src, dst)

    monkeypatch.setattr("ir_test_designer.core.project.os.replace", pausing_replace)

    new_source = 'def run(ctx, inputs, params):\n    return {"consistent": True}\n'
    commit_result: dict = {}
    reader_result: dict = {}

    def commit() -> None:
        commit_result["value"] = edit_ws_project(
            root, [_upsert("scr_new", "scripts/new.py", new_source)]
        )

    def read() -> None:
        reader_result["value"] = load_snapshot(root)

    committer = threading.Thread(target=commit, daemon=True)
    committer.start()
    reader = threading.Thread(target=read, daemon=True)
    try:
        assert paused.wait(20), "未能暂停到提交中点"
        # Mid-commit: the new script is on disk, the manifest is still the old one.
        assert (root / "scripts" / "new.py").is_file()
        manifest_path = root / "project.json"
        pending_manifest = (
            manifest_path.read_text(encoding="utf-8") if manifest_path.exists() else ""
        )
        assert "scr_new" not in pending_manifest

        reader.start()
        reader.join(0.5)
        assert reader.is_alive(), "load_snapshot 未在提交期间阻塞"
    finally:
        release.set()
        committer.join(30)

    assert commit_result["value"]["saved"] is True, commit_result
    reader.join(30)
    assert not reader.is_alive()

    snapshot = reader_result["value"]
    assert snapshot.verify_digests() is True
    assert "scripts/new.py" in snapshot.script_contents
    assert snapshot.script_contents["scripts/new.py"] == new_source
    assert "scr_new" in {script.id for script in snapshot.project.scripts}
    assert snapshot.manifest_sha256 == hashlib.sha256(
        (root / "project.json").read_bytes()
    ).hexdigest()


# --------------------------------------------------- P2-1: transactional delete_file
def test_delete_file_is_restored_when_the_commit_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-1: deleting a script file must roll back together with the manifest."""
    root = _project_dir(tmp_path)
    manifest_before = (root / "project.json").read_bytes()
    writer_before = (root / "scripts" / "writer.py").read_bytes()
    real_replace = os.replace

    def flaky_replace(src, dst):
        if Path(str(dst)).name == "project.json" and Path(str(src)).name.endswith(".tmp"):
            raise OSError("injected manifest failure")
        return real_replace(src, dst)

    monkeypatch.setattr("ir_test_designer.core.project.os.replace", flaky_replace)
    with pytest.raises(OSError, match="injected manifest failure"):
        edit_ws_project(
            root, [{"op": "delete_script", "script_id": "scr_writer", "delete_file": True}]
        )
    monkeypatch.undo()

    assert (root / "project.json").read_bytes() == manifest_before
    assert (root / "scripts" / "writer.py").read_bytes() == writer_before
    assert not list(root.glob(".*")), "回滚后不得残留 .bak/.tmp"


def test_delete_file_permission_error_leaves_manifest_and_file_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-1: a failing delete-rename aborts before any manifest change."""
    root = _project_dir(tmp_path)
    manifest_before = (root / "project.json").read_bytes()
    writer_before = (root / "scripts" / "writer.py").read_bytes()
    real_replace = os.replace

    def flaky_replace(src, dst):
        if Path(str(src)).name == "writer.py" and Path(str(dst)).name.endswith(".bak"):
            raise PermissionError("injected delete permission error")
        return real_replace(src, dst)

    monkeypatch.setattr("ir_test_designer.core.project.os.replace", flaky_replace)
    with pytest.raises(PermissionError, match="injected"):
        edit_ws_project(
            root, [{"op": "delete_script", "script_id": "scr_writer", "delete_file": True}]
        )
    monkeypatch.undo()

    assert (root / "project.json").read_bytes() == manifest_before
    assert (root / "scripts" / "writer.py").read_bytes() == writer_before
    assert not list(root.glob(".*"))


# --------------------------------------------------- P2-2: strict bools + vector isolation
def test_boolean_expected_values_require_a_real_bool() -> None:
    """P2-2: the string ``"False"`` must never satisfy ``expected: True``."""
    string_source = 'def run(ctx, inputs, params):\n    return {"flag": "False"}\n'
    result = run_ws_script_test(
        script_content=string_source, test_vectors=[{"expected": {"flag": True}}]
    )
    assert result["ok"] is False
    assert result["results"][0]["diffs"], "字符串 'False' 不得匹配布尔 True"

    int_source = 'def run(ctx, inputs, params):\n    return {"flag": 1}\n'
    numeric = run_ws_script_test(
        script_content=int_source, test_vectors=[{"expected": {"flag": True}}]
    )
    assert numeric["ok"] is False

    bool_source = 'def run(ctx, inputs, params):\n    return {"flag": True}\n'
    strict_ok = run_ws_script_test(
        script_content=bool_source, test_vectors=[{"expected": {"flag": True}}]
    )
    assert strict_ok["ok"] is True, strict_ok


def test_each_vector_runs_in_its_own_temp_directory() -> None:
    """P2-2: vector 1's artifact must never satisfy vector 2's ``check_files``."""
    source = (
        "def run(ctx, inputs, params):\n"
        '    if params.get("write"):\n'
        '        with open("out.txt", "w", encoding="utf-8") as handle:\n'
        '            handle.write("from vector 1")\n'
        '    return {"written": bool(params.get("write"))}\n'
    )

    result = run_ws_script_test(
        script_content=source,
        test_vectors=[
            {"name": "writes", "params": {"write": True}, "check_files": ["out.txt"]},
            {"name": "must_not_see_it", "params": {"write": False}, "check_files": ["out.txt"]},
        ],
    )

    first, second = result["results"]
    assert first["files"]["out.txt"]["ok"] is True
    assert second["files"]["out.txt"]["ok"] is False
    assert "不存在" in second["files"]["out.txt"]["error"]
    assert result["ok"] is False
