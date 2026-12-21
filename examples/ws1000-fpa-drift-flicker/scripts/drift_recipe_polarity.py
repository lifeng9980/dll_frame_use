"""配方极性只读提取脚本（自包含 · 零 Qt · 零第三方依赖）。

长测配方里的 ``polarity`` / ``polarity_locked`` 不是 ``DriftPlan`` 的算法字段，但它决定了
整轮采集的唯一像素极性口径。本脚本只读配方文件并把两值发布给 Runner：

* ``recipe_polarity``：``"normal"``（原始）或 ``"inverted"``（``65535-x``）；
* ``recipe_polarity_locked``：``True`` 时 Runner 标题栏的“像素反转”开关被锁定，运行内外
  都不允许手动切换；只有重新导入配方才可能变更。

契约::

    def run(ctx, inputs, params) -> dict

参数：
    recipe_path   配方 JSON/JSONC 路径；相对路径按工程目录解析
    default_polarity      缺省 ``normal``
    default_locked        缺省 ``True``（配方未写时按锁定处理，避免误翻转）

返回：
    ``recipe_id``、``recipe_polarity``、``recipe_polarity_locked``、``polarity_source``

边界：文件缺失、根节点不是对象、``polarity`` 不是可识别值时**报错**（不猜一个极性）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

_JSONC_RE = re.compile(
    r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/',
    re.MULTILINE,
)

_INVERTED = {"inverted", "invert", "reverse", "reversed", "反转", "反相", "1", "true", "yes", "on"}
_NORMAL = {"normal", "raw", "original", "正相", "正常", "不反转", "0", "false", "no", "off"}


def _project_dir() -> Path:
    """工程目录：``<project>/scripts/<this>.py`` 的上两级；无真实文件时用 cwd。"""
    try:
        here = Path(__file__).resolve()
    except NameError:  # pragma: no cover - exec() 无 __file__
        return Path.cwd()
    if here.parent.name == "scripts":
        return here.parent.parent
    return Path.cwd()


def _strip_jsonc(text: str) -> str:
    """移除行内与整行 ``//``、``/* */`` 注释及尾随逗号，保留字符串字面量。"""
    stripped = _JSONC_RE.sub(lambda m: m.group(1) or "", text)
    return re.sub(r",(\s*[}\]])", r"\1", stripped)


def _load_recipe(path: Path) -> Mapping[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise FileNotFoundError(f"读取配方失败 {path}: {exc}") from exc
    try:
        data = json.loads(_strip_jsonc(text))
    except json.JSONDecodeError as exc:
        raise ValueError(f"配方不是合法 JSON/JSONC {path}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ValueError(f"配方根节点必须是对象: {path}")
    return data


def _as_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _decode_polarity(value: Any, default: str) -> str:
    if value is None or str(value).strip() == "":
        return default
    token = str(value).strip().lower()
    if token in _INVERTED:
        return "inverted"
    if token in _NORMAL:
        return "normal"
    raise ValueError(f"配方 polarity 无法识别: {value!r}（只接受 normal / inverted）")


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    token = str(value).strip().lower()
    if token in ("true", "yes", "on", "1", "是", "开"):
        return True
    if token in ("false", "no", "off", "0", "否", "关"):
        return False
    raise ValueError(f"配方 polarity_locked 不是布尔值: {value!r}")


def run(ctx, inputs, params) -> dict:  # noqa: ANN001 - Runner 脚本契约
    del inputs  # 只读配方，不消费上游数据
    default_polarity = _decode_polarity(params.get("default_polarity"), "normal")
    default_locked = _as_bool(params.get("default_locked"), True)

    raw_path = _as_text(params.get("recipe_path")).strip()
    if not raw_path:
        raise ValueError("recipe_path 不能为空：请先填写配方文件路径")
    path = Path(raw_path)
    if not path.is_absolute():
        path = _project_dir() / path
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"未找到配方文件: {path}")

    recipe = _load_recipe(path)
    polarity = _decode_polarity(recipe.get("polarity"), default_polarity)
    locked = _as_bool(recipe.get("polarity_locked"), default_locked)
    recipe_id = _as_text(recipe.get("recipe_id") or recipe.get("plan_id") or path.stem)
    return {
        "recipe_id": recipe_id,
        "recipe_polarity": polarity,
        "recipe_polarity_locked": locked,
        "polarity_source": str(path),
    }
