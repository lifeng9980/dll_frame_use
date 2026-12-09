"""Isolated offline contract tester for WS-1000 Python extension scripts (100% zero Qt).

Why this module exists
----------------------
An agent (or an engineer) must be able to prove a candidate ``scripts/*.py`` body behaves
correctly **before** it is written into a project directory, and to re-prove an on-disk
script after a review.  :func:`test_ws_script` does exactly that with the same call contract
the real engine uses (``entry(ctx, inputs, params) -> dict``):

* the candidate source is executed in a **fresh ``python -I -B -X utf8`` subprocess** per
  call, never in this process — so a crash, ``sys.exit``, ``os.chdir`` or an infinite loop
  can never damage the MCP server, the Designer, or a runner;
* the request payload (source + test vectors) travels over **UTF-8 stdin**, so a 60KB+ vector
  set never hits Windows' ~32KB command-line limit (``WinError 206``);
* ``cwd`` is a **fresh temporary directory** per call, so a script that writes ``out.tif`` /
  ``report.html`` can never pollute ``project_dir``; the parent can still assert the produced
  files exist and are non-empty through the vector's ``check_files`` list;
* a wall-clock ``timeout_s`` (default 5 s) kills the child, returning
  ``{"ok": False, "error": "timeout..."}`` instead of hanging the harness.

Security boundary (read this before trusting the name)
------------------------------------------------------
This is a **functional contract test runner for trusted candidate code**, *not* an OS-level
security sandbox.  ``-I`` only isolates the interpreter's import environment (no ``PYTHONPATH``
/ user site).  A script under test still runs with the invoking user's file and network
permissions; it never receives hardware handles, but it is not jailed.  Production lines only
deploy reviewed, signed-off project revisions.

Public API
----------
``test_ws_script(...)``
    Two mutually exclusive targets — candidate source (``script_content`` + ``entry``,
    returns ``source_sha256`` for pre-commit verification) or on-disk project script
    (``project_dir`` + ``script_id``) — plus a list of test vectors.
``validate_script_source(content, entry="run")``
    The reusable pre-flight guard (valid Python, zero Qt imports, top-level ``entry``),
    shared with :func:`ir_test_runner.project_tools.edit_ws_project` so an MCP batch can
    never commit a script that would not even pass the offline tester.
"""
from __future__ import annotations

import ast
from collections.abc import Iterable as _AbcIterable
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable, Mapping

__all__ = ["test_ws_script", "validate_script_source"]

#: Qt / GUI module roots a shipped script must never import (the engine is zero Qt).
BANNED_IMPORT_ROOTS: frozenset[str] = frozenset({"PySide6", "PyQt5", "PyQt6", "silx"})

#: Designer GUI packages a shipped script must never import.
BANNED_IMPORT_PREFIXES: tuple[str, ...] = ("ir_test_designer.gui",)

#: Fixed file the child writes its result into (inside the temp ``cwd``).  A result *file*
#: keeps the protocol intact even when the script under test prints to fd 1 itself.
_RESULT_NAME = ".ws_script_result.json"

_DEFAULT_TIMEOUT_S = 5.0
_DEFAULT_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024

#: Executed inside the isolated child interpreter.  Must be fully self-contained: ``-I``
#: removes ``PYTHONPATH`` and the user site, and ``cwd`` is an empty temp directory, so the
#: child cannot import anything from this repository.
_RUNNER_CODE = r'''
import json
import math
import os
import sys
import traceback

RESULT_NAME = ".ws_script_result.json"
SCRIPT_NAME = "ws_script_under_test.py"


class _NullCtx:
    """Stand-in for ``RunContext``: ``log``/``progress``/``is_stopped`` are inert."""

    def __init__(self, variables):
        self.vars = dict(variables)
        self.logs = []
        self.stop_requested = False

    def log(self, message):
        self.logs.append(str(message))

    def progress(self, *_args, **_kwargs):
        return None

    def is_stopped(self):
        return bool(self.stop_requested)

    def request_cancel(self):
        self.stop_requested = True

    def set_var(self, name, value):
        self.vars[str(name)] = value

    def get_var(self, name, default=None):
        return self.vars.get(str(name), default)

    def update_vars(self, mapping):
        self.vars.update(dict(mapping))

    def replace_vars(self, mapping):
        self.vars.clear()
        self.vars.update(dict(mapping))

    def snapshot_vars(self):
        return dict(self.vars)

    def system_vars(self):
        return {}

    def user_vars(self):
        return dict(self.vars)


def _jsonable(value, depth=0):
    if depth > 12:
        return repr(value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item, depth + 1) for item in value]
    tolist = getattr(value, "tolist", None)
    if callable(tolist) and not isinstance(value, (bytes, bytearray)):
        try:
            return _jsonable(tolist(), depth + 1)
        except Exception:
            pass
    item_method = getattr(value, "item", None)
    if callable(item_method) and not isinstance(value, (bytes, bytearray)):
        try:
            return _jsonable(item_method(), depth + 1)
        except Exception:
            pass
    return repr(value)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _diff(actual, expected, rtol, atol, path, out):
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            out.append("%s: 期望 dict，实际 %s" % (path, type(actual).__name__))
            return
        for key, item in expected.items():
            if key not in actual:
                out.append("%s.%s: 缺少输出键" % (path, key))
            else:
                _diff(actual[key], item, rtol, atol, "%s.%s" % (path, key), out)
        return
    if isinstance(expected, (list, tuple)):
        if not isinstance(actual, (list, tuple)):
            out.append("%s: 期望序列，实际 %s" % (path, type(actual).__name__))
            return
        if len(actual) != len(expected):
            out.append("%s: 长度不符，期望 %d 实际 %d" % (path, len(expected), len(actual)))
            return
        for index, item in enumerate(expected):
            _diff(actual[index], item, rtol, atol, "%s[%d]" % (path, index), out)
        return
    if isinstance(expected, bool):
        # Strict boolean contract: only a real ``bool`` of the same value may pass, so a
        # script returning the *string* ``"False"`` can never satisfy ``expected: True``.
        if not isinstance(actual, bool) or actual is not expected:
            out.append("%s: 期望 %r 实际 %r（布尔必须严格相等）" % (path, expected, actual))
        return
    if isinstance(actual, bool):
        out.append("%s: 期望 %r 实际 %r（实际值为布尔，与期望类型不符）" % (path, expected, actual))
        return
    if _is_number(expected):
        if not _is_number(actual):
            out.append("%s: 期望数值 %r 实际 %r" % (path, expected, actual))
            return
        if not math.isclose(float(actual), float(expected), rel_tol=rtol, abs_tol=atol):
            out.append(
                "%s: 期望 %r 实际 %r（rtol=%g, atol=%g）" % (path, expected, actual, rtol, atol)
            )
        return
    if actual != expected:
        out.append("%s: 期望 %r 实际 %r" % (path, expected, actual))


def _inside_cwd(relative_path):
    root = os.path.realpath(os.getcwd())
    target = os.path.realpath(os.path.join(root, relative_path))
    if target != root and not target.startswith(root + os.sep):
        return None
    return target


def _check_files(item, check_files):
    if not isinstance(check_files, (list, tuple)):
        check_files = []
    for raw in check_files:
        minimum = 1
        if isinstance(raw, dict):
            relative = str(raw.get("path") or raw.get("name") or "").strip()
            try:
                minimum = max(1, int(raw.get("min_bytes") or 1))
            except (TypeError, ValueError):
                minimum = 1
        else:
            relative = str(raw or "").strip()
        if not relative:
            continue
        info = {"path": relative, "ok": False, "bytes": 0, "error": ""}
        target = _inside_cwd(relative)
        if target is None:
            info["error"] = "产物路径越出临时工作目录"
            item["files"][relative] = info
            continue
        if not os.path.isfile(target):
            info["error"] = "文件不存在"
            item["files"][relative] = info
            continue
        try:
            info["bytes"] = int(os.path.getsize(target))
        except OSError as exc:
            info["error"] = str(exc)
            item["files"][relative] = info
            continue
        if info["bytes"] < minimum:
            info["error"] = "文件为空或过小（%d 字节 < %d）" % (info["bytes"], minimum)
        else:
            info["ok"] = True
        item["files"][relative] = info


def _run_vector(fn, index, vector, root_dir):
    """Run one vector inside its own fresh ``vector_N`` directory (artifacts isolated)."""
    vector_dir = os.path.join(root_dir, "vector_%d" % (index + 1))
    os.makedirs(vector_dir, exist_ok=True)
    previous = os.getcwd()
    os.chdir(vector_dir)
    try:
        return _run_vector_in_cwd(fn, index, vector)
    finally:
        os.chdir(previous)


def _run_vector_in_cwd(fn, index, vector):
    if not isinstance(vector, dict):
        vector = {}
    name = str(vector.get("name") or ("vector_%d" % (index + 1)))
    inputs = vector.get("inputs")
    params = vector.get("params")
    inputs = {} if inputs is None else inputs
    params = {} if params is None else params
    expected = vector.get("expected")
    try:
        rtol = float(vector["rtol"]) if vector.get("rtol") is not None else 1e-9
        atol = float(vector["atol"]) if vector.get("atol") is not None else 0.0
    except (TypeError, ValueError):
        return {
            "name": name,
            "ok": False,
            "diffs": [],
            "error": "rtol/atol 必须是数值",
            "outputs": None,
            "files": {},
        }
    expect_error = bool(vector.get("expect_error"))
    item = {
        "name": name,
        "ok": False,
        "diffs": [],
        "error": "",
        "outputs": None,
        "files": {},
    }
    ctx = _NullCtx(inputs if isinstance(inputs, dict) else {})
    try:
        if not isinstance(inputs, dict) or not isinstance(params, dict):
            raise TypeError("inputs/params 必须是 JSON 对象")
        actual = fn(ctx, dict(inputs), dict(params))
        if not isinstance(actual, dict):
            actual = {"result": actual}
    except BaseException as exc:  # noqa: BLE001 - the whole point is catching anything
        if expect_error:
            item["ok"] = True
            item["error"] = "expected-error: %s: %s" % (type(exc).__name__, exc)
        else:
            item["error"] = "%s: %s" % (type(exc).__name__, exc)
            item["traceback"] = traceback.format_exc()
        _check_files(item, vector.get("check_files"))
        return item

    if expect_error:
        item["error"] = "期望脚本抛出异常，但正常返回"
        _check_files(item, vector.get("check_files"))
        return item

    item["outputs"] = _jsonable(actual)
    if expected is not None:
        _diff(_jsonable(actual), expected, rtol, atol, "$", item["diffs"])
    _check_files(item, vector.get("check_files"))
    item["ok"] = not item["diffs"] and all(info["ok"] for info in item["files"].values())
    return item


def _run():
    root_dir = os.getcwd()
    payload = json.loads(sys.stdin.read() or "{}")
    source = str(payload.get("source") or "")
    entry = str(payload.get("entry") or "run")
    vectors = payload.get("vectors") or []
    result = {"results": [], "error": "", "entry": entry}

    namespace = {
        "__name__": "__ws_script__",
        "__file__": SCRIPT_NAME,
        "__builtins__": __builtins__,
    }
    try:
        exec(compile(source.replace("\ufeff", ""), SCRIPT_NAME, "exec"), namespace)
        fn = namespace.get(entry)
        if not callable(fn):
            raise RuntimeError("脚本缺少可调用入口 %s()" % entry)
    except BaseException as exc:  # noqa: BLE001
        result["error"] = "加载脚本失败: %s: %s" % (type(exc).__name__, exc)
        result["traceback"] = traceback.format_exc()
        return result

    for index, vector in enumerate(vectors):
        result["results"].append(_run_vector(fn, index, vector, root_dir))
    return result


def _main():
    root_dir = os.getcwd()
    try:
        result = _run()
    except BaseException as exc:  # noqa: BLE001
        result = {
            "results": [],
            "error": "%s: %s" % (type(exc).__name__, exc),
            "traceback": traceback.format_exc(),
        }
    os.chdir(root_dir)
    result["cwd"] = root_dir
    with open(os.path.join(root_dir, RESULT_NAME), "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False)
    return result


if __name__ == "__main__":
    _real_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        _main()
    except BaseException:
        traceback.print_exc()
        raise SystemExit(1)
    finally:
        sys.stdout = _real_stdout
        try:
            sys.stdout.flush()
        except Exception:
            pass
'''


# --------------------------------------------------------------------------- pre-flight
def _banned_import(module_name: str) -> str:
    """Return the offending module name when it belongs to the banned Qt/GUI set."""
    text = str(module_name or "").strip()
    if not text:
        return ""
    if text.split(".", 1)[0] in BANNED_IMPORT_ROOTS:
        return text
    for prefix in BANNED_IMPORT_PREFIXES:
        if text == prefix or text.startswith(prefix + "."):
            return text
    return ""


def _qt_import_violation(tree: ast.AST) -> str:
    """First banned import found in ``tree`` (``""`` when the module is zero Qt)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                banned = _banned_import(alias.name)
                if banned:
                    return banned
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue  # relative import: resolved inside the isolated namespace only
            module = node.module or ""
            banned = _banned_import(module)
            if banned:
                return banned
            for alias in node.names:
                banned = _banned_import(f"{module}.{alias.name}" if module else alias.name)
                if banned:
                    return banned
    return ""


def _has_top_level_entry(tree: ast.Module, entry: str) -> bool:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == entry:
            return True
    return False


def validate_script_source(content: str, entry: str = "run") -> None:
    """Pre-flight guard for a candidate script body (no execution, no disk access).

    Raises :class:`ValueError` when the source is empty, is not valid Python, imports Qt
    (``PySide6`` / ``PyQt5`` / ``PyQt6`` / ``silx`` / ``ir_test_designer.gui`` — the engine and
    the runner are zero Qt), or lacks a **top-level** ``def <entry>(...)``.  Reused by
    ``edit_ws_project.upsert_script`` so an MCP batch can never commit a script that would
    fail the very first offline contract test.
    """
    text = content if isinstance(content, str) else ""
    if not text.strip():
        raise ValueError("脚本内容为空")
    entry_name = str(entry or "run").strip() or "run"
    if not entry_name.isidentifier():
        raise ValueError(f"脚本入口名不是合法标识符: {entry_name!r}")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise ValueError(
            f"脚本存在语法错误: 第 {exc.lineno} 行第 {exc.offset} 列: {exc.msg}"
        ) from exc
    banned = _qt_import_violation(tree)
    if banned:
        raise ValueError(
            f"脚本不得导入 Qt/GUI 模块: {banned}（核心引擎与运行器必须保持零 Qt）"
        )
    if not _has_top_level_entry(tree, entry_name):
        raise ValueError(f"脚本缺少顶层入口函数: def {entry_name}(...)")


# --------------------------------------------------------------------------- helpers
def _json_default(value: Any) -> Any:
    """JSON fallback for numpy scalars/arrays and sets (vectors may come from Python)."""
    if isinstance(value, (bytes, bytearray)):
        raise TypeError("测试向量不能包含二进制数据，请改用可 JSON 序列化的值")
    for attribute in ("tolist", "item"):
        method = getattr(value, attribute, None)
        if callable(method):
            try:
                return method()
            except Exception:  # noqa: BLE001 - fall through to the next representation
                continue
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    return repr(value)


def _normalize_vectors(test_vectors: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if test_vectors is None:
        return []
    if isinstance(test_vectors, (str, bytes)) or not isinstance(test_vectors, _AbcIterable):
        raise ValueError("test_vectors 必须是测试向量对象的数组")
    vectors: list[dict[str, Any]] = []
    for index, raw in enumerate(test_vectors):
        if not isinstance(raw, Mapping):
            raise ValueError(f"test_vectors[{index}] 必须是对象")
        vector = {str(key): value for key, value in raw.items()}
        name = str(vector.get("name") or "").strip()
        vector["name"] = name or f"vector_{index + 1}"
        for key in ("inputs", "params"):
            value = vector.get(key)
            if value is None:
                vector[key] = {}
            elif not isinstance(value, Mapping):
                raise ValueError(f"test_vectors[{index}].{key} 必须是对象")
            else:
                vector[key] = dict(value)
        for key in ("rtol", "atol"):
            if vector.get(key) is None:
                continue
            try:
                vector[key] = float(vector[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"test_vectors[{index}].{key} 必须是数值") from exc
            if vector[key] < 0:
                raise ValueError(f"test_vectors[{index}].{key} 不得为负")
        check_files = vector.get("check_files")
        if check_files is not None and not isinstance(check_files, (list, tuple)):
            raise ValueError(f"test_vectors[{index}].check_files 必须是数组")
        vectors.append(vector)
    return vectors


def _resolve_target(
    *,
    script_content: str | None,
    project_dir: Path | str | None,
    script_id: str | None,
    entry: str | None,
) -> tuple[str, str, str]:
    """Return ``(source, entry, mode)`` for exactly one of the two accepted targets."""
    has_content = script_content is not None and str(script_content).strip() != ""
    project_text = "" if project_dir is None else str(project_dir).strip()
    sid = str(script_id or "").strip()
    has_project = bool(project_text)
    if has_content and (has_project or sid):
        raise ValueError(
            "script_content 与 (project_dir, script_id) 二选一，不能同时提供"
        )
    if has_content:
        return str(script_content), str(entry or "run").strip() or "run", "candidate"
    if has_project and sid:
        from ir_test_designer.core.project import load_project  # noqa: PLC0415 - lazy

        project = load_project(Path(project_text))
        script = next((item for item in project.scripts if item.id == sid), None)
        if script is None:
            raise ValueError(f"工程中不存在脚本: {sid}")
        override = str(entry or "").strip()
        # The manifest is the truth for an on-disk script; only a non-default explicit
        # ``entry`` overrides it (so ``entry="run"`` cannot silently mask ``entry="calc"``).
        resolved = override if override and override != "run" else (script.entry or "run")
        return script.content, resolved, "project"
    raise ValueError("必须提供 script_content 或 (project_dir + script_id) 之一")


def _tail(text: str | None, limit: int = 2000) -> str:
    value = (text or "").strip()
    return value[-limit:] if len(value) > limit else value


# --------------------------------------------------------------------------- public API
def test_ws_script(
    *,
    script_content: str | None = None,
    entry: str = "run",
    project_dir: Path | str | None = None,
    script_id: str | None = None,
    test_vectors: Iterable[Mapping[str, Any]] | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
    max_payload_bytes: int = _DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Run one Python extension script against offline test vectors in an isolated child.

    Target (exactly one):

    * **candidate source** — ``script_content`` (+ ``entry``).  Nothing is written to disk, so
      an agent can prove a script *before* committing it; ``source_sha256`` is returned so the
      caller can verify the bytes it later upserts are the bytes that passed.
    * **on-disk project script** — ``project_dir`` + ``script_id`` (``entry`` falls back to the
      manifest's ``script.entry``).

    ``test_vectors`` item schema::

        {"name": "v1", "inputs": {...}, "params": {...},
         "expected": {...}, "rtol": 1e-9, "atol": 0.0,
         "expect_error": false, "check_files": ["out.tif", {"path": "r.html", "min_bytes": 128}]}

    ``check_files`` verifies the artifact was produced **inside the temporary cwd** and is
    non-empty, which is how a TIFF/HTML export script is contract-tested without ever writing
    into ``project_dir``.

    Returns ``{"ok", "source_sha256", "entry", "mode", "passed", "failed", "results",
    "duration_s", "stdout_tail", "stderr_tail"}``; a killed child returns
    ``{"ok": False, "error": "timeout...", "timeout": True, ...}``.

    Raises :class:`ValueError` for a malformed/ambiguous target, a source that fails the
    pre-flight guard, or a payload larger than ``max_payload_bytes``.
    """
    vectors = _normalize_vectors(test_vectors)
    source, resolved_entry, mode = _resolve_target(
        script_content=script_content,
        project_dir=project_dir,
        script_id=script_id,
        entry=entry,
    )
    validate_script_source(source, resolved_entry)

    try:
        timeout = float(timeout_s)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"timeout_s 必须是数值: {timeout_s!r}") from exc
    if timeout <= 0:
        raise ValueError(f"timeout_s 必须为正数: {timeout_s!r}")
    try:
        payload_limit = int(max_payload_bytes)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_payload_bytes 必须是整数: {max_payload_bytes!r}") from exc

    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    payload = json.dumps(
        {"source": source, "entry": resolved_entry, "vectors": vectors},
        ensure_ascii=False,
        default=_json_default,
    )
    encoded = payload.encode("utf-8")
    if payload_limit > 0 and len(encoded) > payload_limit:
        raise ValueError(
            f"测试载荷 {len(encoded)} 字节超过上限 {payload_limit} 字节"
            "（可显式提高 max_payload_bytes）"
        )

    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)  # ``-I`` ignores it anyway; keep the child deterministic
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", "-c", _RUNNER_CODE]

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ws-script-test-") as temp_dir:
        try:
            proc = subprocess.run(
                cmd,
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=temp_dir,
                env=env,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"timeout: 脚本执行超过 {timeout:g} 秒，子进程已被强制终止",
                "timeout": True,
                "source_sha256": digest,
                "entry": resolved_entry,
                "mode": mode,
                "passed": 0,
                "failed": 0,
                "results": [],
                "duration_s": round(time.monotonic() - started, 4),
            }

        result_path = Path(temp_dir) / _RESULT_NAME
        raw_result = ""
        if result_path.is_file():
            raw_result = result_path.read_text(encoding="utf-8", errors="replace")

    duration = round(time.monotonic() - started, 4)
    stderr_tail = _tail(proc.stderr)
    stdout_tail = _tail(proc.stdout)
    if not raw_result:
        return {
            "ok": False,
            "error": (
                "脚本子进程未返回结果"
                f"（退出码 {proc.returncode}）: {stderr_tail or stdout_tail or '无输出'}"
            ),
            "source_sha256": digest,
            "entry": resolved_entry,
            "mode": mode,
            "passed": 0,
            "failed": 0,
            "results": [],
            "duration_s": duration,
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
        }
    try:
        data = json.loads(raw_result)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": f"脚本子进程返回的结果不是合法 JSON: {exc}",
            "source_sha256": digest,
            "entry": resolved_entry,
            "mode": mode,
            "passed": 0,
            "failed": 0,
            "results": [],
            "duration_s": duration,
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
        }

    results = [item for item in (data.get("results") or []) if isinstance(item, dict)]
    passed = sum(1 for item in results if item.get("ok"))
    failed = len(results) - passed
    error = str(data.get("error") or "")
    response: dict[str, Any] = {
        "ok": not error and failed == 0,
        "source_sha256": digest,
        "entry": resolved_entry,
        "mode": mode,
        "passed": passed,
        "failed": failed,
        "results": results,
        "duration_s": duration,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }
    if error:
        response["error"] = error
        if data.get("traceback"):
            response["traceback"] = str(data["traceback"])[-4000:]
    return response
