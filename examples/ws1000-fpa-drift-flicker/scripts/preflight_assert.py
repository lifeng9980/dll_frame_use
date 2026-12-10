"""预检硬门槛脚本（自包含 · 零 Qt）。

``drift.preflight`` 是只读报告节点：它会如实返回 ``preflight_ok=False`` 与问题列表，但
本身不抛错。Runner 的“导入配方并预检”按钮不能把失败的预检显示成“完成/绿色”，所以本脚本
把预检结果变成**硬门槛**：未通过时写 ``drift_state=failed`` 并抛错，让流程以 ``FAILED``
收尾，状态栏保持红色。

契约::

    def run(ctx, inputs, params) -> dict

参数：
    ok       ``drift_preflight_ok``（必须为 True）
    issues   ``drift_preflight_issues``（失败原因列表）
    warnings ``drift_preflight_warnings``（仅提示，不阻断）

返回（通过时）：
    ``preflight_guard_ok`` = True
"""
from __future__ import annotations

from typing import Any, Iterable


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    token = str(value or "").strip().lower()
    return token in ("true", "yes", "on", "1", "是", "通过", "ok")


def _items(value: Any) -> list[str]:
    if value is None or isinstance(value, str):
        return [value] if value else []
    if isinstance(value, Iterable):
        return [str(item) for item in value if str(item).strip()]
    return [str(value)]


def run(ctx, inputs, params) -> dict:  # noqa: ANN001 - Runner 脚本契约
    del inputs
    if _as_bool(params.get("ok")):
        return {"preflight_guard_ok": True}
    issues = _items(params.get("issues"))
    warnings = _items(params.get("warnings"))
    message = "预检未通过" + (("：" + "；".join(issues)) if issues else "")
    if warnings:
        message += "（提示：" + "；".join(warnings) + "）"
    try:
        ctx.set_var("drift_state", "failed")
        ctx.set_var("drift_message", message)
    except Exception:  # pragma: no cover - ctx is duck-typed
        pass
    raise RuntimeError(message)
