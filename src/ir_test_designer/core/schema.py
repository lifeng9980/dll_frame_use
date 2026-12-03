"""Strict decoding of the versioned project document."""
from __future__ import annotations

from dataclasses import MISSING, fields
from functools import cache
import math
import re
from types import UnionType
from typing import Annotated, Any, Literal, Self, get_args, get_origin, get_type_hints


JsonValue = Annotated[None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"], "json"]
_NAMESPACED_KEY = re.compile(r"[\w-]+(?:[.:][\w-]+)+", re.ASCII)


def _json_value(value: Any, path: str) -> JsonValue:
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_json_value(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _json_value(item, f"{path}.{key}") for key, item in value.items()}
    raise ValueError(f"{path} 必须为 JSON-safe 值")


def _decode(value: Any, annotation: Any, path: str) -> Any:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated:
        return _json_value(value, path)
    if origin is Literal:
        if value in args and any(type(value) is type(option) for option in args):
            return value
        raise ValueError(f"{path} 必须为以下值之一: {args}")
    if origin is UnionType and type(None) in args:
        if value is None:
            return None
        return _decode(value, next(option for option in args if option is not type(None)), path)
    if origin is list and type(value) is list:
        return [_decode(item, args[0], f"{path}[{index}]") for index, item in enumerate(value)]
    if origin is dict and type(value) is dict and all(type(key) is str for key in value):
        return {key: _decode(item, args[1], f"{path}.{key}") for key, item in value.items()}
    if isinstance(annotation, type) and issubclass(annotation, SchemaEntity):
        return annotation.from_dict(value, _path=path)
    if type(value) is annotation:
        return value
    raise ValueError(f"{path} 的数据类型无效")


@cache
def _annotations(cls: type) -> dict[str, Any]:
    return get_type_hints(cls, include_extras=True)


class SchemaEntity:
    """Decode declared dataclass fields and report nested JSON paths."""

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, _path: str | None = None) -> Self:
        path = _path or cls.__name__
        if type(data) is not dict or not all(type(key) is str for key in data):
            raise ValueError(f"{path} 必须为 JSON 对象")
        schema_fields = {
            item.name: item for item in fields(cls) if item.metadata.get("manifest", True)
        }
        unknown = data.keys() - schema_fields.keys()
        if unknown:
            raise ValueError(f"{path} 包含未知字段: {', '.join(sorted(unknown))}")
        annotations = _annotations(cls)
        kwargs = {}
        for name, item in schema_fields.items():
            if name in data:
                kwargs[name] = _decode(data[name], annotations[name], f"{path}.{name}")
            elif item.default is MISSING and item.default_factory is MISSING:
                raise ValueError(f"{path} 缺少字段: {name}")
        extensions = kwargs.get("extensions", {})
        if any(_NAMESPACED_KEY.fullmatch(key) is None for key in extensions):
            raise ValueError(f"{path}.extensions 键必须带命名空间")
        return cls(**kwargs)
