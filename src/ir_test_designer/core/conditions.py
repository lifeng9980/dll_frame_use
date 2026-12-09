"""Structured conditions and AST-whitelisted expression evaluator (pure Python, no eval())."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import operator
from typing import Any, Callable, Literal


_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "in": lambda a, b: a in b,
    "contains": lambda a, b: b in a,
}


#: Condition-group logic words accepted by the shipped project documents.
CONDITION_LOGIC_WORDS: tuple[str, ...] = ("and", "or")


def normalize_condition_logic(raw: Any) -> Literal["and", "or"]:
    """Normalize one ``ConditionGroup`` logic word (case-insensitive).

    ``None`` / blank defaults to ``"and"``. Any other word (``"orr"``, ``"xor"`` …) raises
    instead of silently degrading to ``"and"``: a conditional manual gate or gateway
    fallback would otherwise change meaning without any diagnostic.
    """
    if raw is None:
        return "and"
    text = str(raw).strip().lower()
    if not text:
        return "and"
    if text not in CONDITION_LOGIC_WORDS:
        raise ValueError(f"不支持的条件逻辑: {raw}（仅支持 and / or）")
    return "and" if text == "and" else "or"


@dataclass
class ConditionItem:
    left: str
    op: str
    right: Any

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConditionItem:
        return cls(
            left=str(data.get("left") or ""),
            op=str(data.get("op") or "=="),
            right=data.get("right"),
        )


@dataclass
class ConditionGroup:
    logic: Literal["and", "or"] = "and"
    items: list[ConditionItem] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConditionGroup:
        return cls(
            logic=normalize_condition_logic(data.get("logic")),
            items=[ConditionItem.from_dict(x) for x in (data.get("items") or [])],
        )


def _resolve_left(val: Any, env: dict[str, Any]) -> Any:
    if isinstance(val, str) and val.startswith("${") and val.endswith("}"):
        return env.get(val[2:-1].strip())
    if isinstance(val, str) and val in env:
        return env[val]
    return val


def _resolve_right(val: Any, env: dict[str, Any]) -> Any:
    if isinstance(val, str) and val.startswith("${") and val.endswith("}"):
        return env.get(val[2:-1].strip())
    return val


def eval_condition_group(group: ConditionGroup, env: dict[str, Any]) -> bool:
    """Evaluate a structured ConditionGroup without eval()."""
    if not group.items:
        return True
    logic = normalize_condition_logic(group.logic)
    results: list[bool] = []
    for item in group.items:
        fn = _OPS.get(item.op)
        if fn is None:
            raise ValueError(f"不支持的比较运算符: {item.op}")
        lval = _resolve_left(item.left, env)
        rval = _resolve_right(item.right, env)
        results.append(bool(fn(lval, rval)))
    return all(results) if logic == "and" else any(results)


_ALLOWED_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.List,
    ast.Tuple,
)

_CMP_MAP: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


def validate_condition_expr(expr: str) -> str | None:
    """Validate an expression against the AST whitelist; return error message or None."""
    text = expr.strip()
    if not text:
        return "条件表达式不能为空"
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        return f"条件表达式语法错误: {exc.msg}"
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            return f"条件表达式包含不允许的语法: {type(node).__name__}"
    return None


_PRIMITIVE_SCALARS = (type(None), bool, int, float, str, bytes)
_PRIMITIVE_CONTAINERS = (list, tuple, set, frozenset, dict, str, bytes)


def _ensure_safe_value(val: Any) -> Any:
    if isinstance(val, _PRIMITIVE_SCALARS):
        return val
    if isinstance(val, (list, tuple, set, frozenset)):
        for item in val:
            _ensure_safe_value(item)
        return val
    if isinstance(val, dict):
        for k, v in val.items():
            _ensure_safe_value(k)
            _ensure_safe_value(v)
        return val
    raise ValueError(f"条件求值不允许非基础类型对象: {type(val).__name__}")


def _eval_ast(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, env)
    if isinstance(node, ast.Constant):
        return _ensure_safe_value(node.value)
    if isinstance(node, ast.Name):
        if node.id == "True":
            return True
        if node.id == "False":
            return False
        if node.id == "None":
            return None
        return _ensure_safe_value(env.get(node.id))
    if isinstance(node, ast.List):
        return [_eval_ast(e, env) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_ast(e, env) for e in node.elts)
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not val
        if isinstance(node.op, ast.USub):
            return -val
        if isinstance(node.op, ast.UAdd):
            return +val
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_ast(v, env)) for v in node.values)
        return any(bool(_eval_ast(v, env)) for v in node.values)
    if isinstance(node, ast.Compare):
        left = _eval_ast(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_ast(comp, env)
            if isinstance(op, (ast.In, ast.NotIn)) and not isinstance(right, _PRIMITIVE_CONTAINERS):
                raise ValueError(f"不允许在非基础容器上执行成员判断: {type(right).__name__}")
            fn = _CMP_MAP.get(type(op))
            if fn is None or not fn(left, right):
                return False
            left = right
        return True
    raise ValueError(f"不允许的 AST 节点: {type(node).__name__}")


def eval_condition_expr(expr: str, env: dict[str, Any]) -> bool:
    """Safely evaluate a legacy string condition via AST whitelist."""
    err = validate_condition_expr(expr)
    if err is not None:
        raise ValueError(err)
    tree = ast.parse(expr.strip(), mode="eval")
    return bool(_eval_ast(tree, env))
