"""Zero-Qt reactive tag bus and declarative widget-linkage evaluation.

This module re-frames the WS-1000 ``ShareParam`` / ``RefreshTag`` / ``LinkageExecuteImpl``
behaviour in plain Python:

* :class:`TagBus` is a thread-safe ``name -> value`` store that is decoupled from the
  single-flow :class:`ir_test_runner.context.RunContext`. Runtime values can be published
  once and observed by any number of subscribers (GUI linkage, MCP frontends, headless
  monitors) without sharing mutable flow state.
* :func:`evaluate_linkage` turns a ``props.linkage`` mapping (as edited by
  ``LinkageEditorDlg``-style UI) into ``{target_widget_id: enabled}`` updates, so a source
  checkbox / radio / combo can enable or disable other canvas widgets without launching a
  flow.

The module must stay importable without Qt: no ``PySide6``, no ``silx`` and no
``ir_test_designer.gui`` imports are allowed (enforced by ``tests/test_tag_bus_and_linkage``).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import threading
from typing import Any

__all__ = ["TagBus", "evaluate_linkage"]

Subscriber = Callable[[str, Any], None]

#: Rule keys understood by :func:`evaluate_linkage`.
LINKAGE_TRUE_ENABLE = "when_true_enable"
LINKAGE_TRUE_DISABLE = "when_true_disable"
LINKAGE_FALSE_ENABLE = "when_false_enable"
LINKAGE_FALSE_DISABLE = "when_false_disable"
LINKAGE_VALUE_MAP = "value_map"


def _target_ids(value: Any) -> list[str]:
    """Normalise a rule value into unique, non-empty widget ids.

    Accepts a list/tuple/set of ids or a comma-separated string (ASCII and full-width
    commas), matching what the property inspector stores.
    """
    if value is None:
        return []
    if isinstance(value, str):
        raw: list[Any] = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raw = [value]
    targets: list[str] = []
    for item in raw:
        token = str(item).strip()
        if token and token not in targets:
            targets.append(token)
    return targets


def _apply_rule(result: dict[str, bool], value: Any, *, enabled: bool) -> None:
    for target in _target_ids(value):
        result[target] = enabled


def _value_map_entry(value_map: Mapping[Any, Any], source_value: Any) -> Mapping[Any, Any] | None:
    """Look up the ``value_map`` entry for a combo/radio source value."""
    if isinstance(source_value, bool):
        return None  # boolean sources use the when_* enable/disable rules only
    key = source_value if isinstance(source_value, (str, int, float)) else str(source_value)
    try:
        entry = value_map.get(key)  # type: ignore[arg-type]
    except TypeError:  # pragma: no cover - unhashable source is not a combo value
        entry = None
    if entry is None:
        entry = value_map.get(str(source_value))
    return entry if isinstance(entry, Mapping) else None


def evaluate_linkage(
    source_value: Any,
    linkage_cfg: Mapping[str, Any] | None,
) -> dict[str, bool]:
    """Evaluate one ``props.linkage`` mapping for ``source_value``.

    Boolean sources use ``when_true_enable`` / ``when_true_disable``; when the value turns
    false those rules reverse, unless an explicit ``when_false_enable`` /
    ``when_false_disable`` rule is configured (then the explicit false rules define the
    false state). ``value_map`` adds per-value enable/disable lists for ``combo`` / ``radio``
    sources, e.g. ``{"高增益": {"enable": ["w_a"], "disable": ["w_b"]}}``.

    Returns ``{target_widget_id: enabled_bool}``; an empty mapping means "no change".
    """
    cfg: Mapping[str, Any] = linkage_cfg if isinstance(linkage_cfg, Mapping) else {}
    result: dict[str, bool] = {}
    truthy = bool(source_value)
    has_explicit_false = LINKAGE_FALSE_ENABLE in cfg or LINKAGE_FALSE_DISABLE in cfg

    if truthy:
        _apply_rule(result, cfg.get(LINKAGE_TRUE_ENABLE), enabled=True)
        _apply_rule(result, cfg.get(LINKAGE_TRUE_DISABLE), enabled=False)
    elif has_explicit_false:
        _apply_rule(result, cfg.get(LINKAGE_FALSE_ENABLE), enabled=True)
        _apply_rule(result, cfg.get(LINKAGE_FALSE_DISABLE), enabled=False)
    else:
        # Reverse the true-state rules for the false state.
        _apply_rule(result, cfg.get(LINKAGE_TRUE_ENABLE), enabled=False)
        _apply_rule(result, cfg.get(LINKAGE_TRUE_DISABLE), enabled=True)

    value_map = cfg.get(LINKAGE_VALUE_MAP)
    if isinstance(value_map, Mapping):
        entry = _value_map_entry(value_map, source_value)
        if entry is not None:
            # The value-specific rules win over the boolean rules for the same target.
            _apply_rule(result, entry.get("enable"), enabled=True)
            _apply_rule(result, entry.get("disable"), enabled=False)
    return result


class TagBus:
    """Thread-safe reactive ``name -> value`` store with outside-the-lock notifications.

    ``set``/``update`` notify subscribers *after* releasing the internal ``RLock``, so a
    callback may call :meth:`get`, :meth:`set`, :meth:`clear` or :meth:`unsubscribe` itself
    without deadlocking or corrupting the subscriber list. Subscriber exceptions are
    swallowed so one broken observer can never break the runner.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._values: dict[str, Any] = {}
        self._subscribers: list[Subscriber] = []

    # -- values -------------------------------------------------------------
    def set(self, name: str, value: Any) -> None:
        """Store ``name`` and notify every subscriber outside the lock."""
        key = str(name)
        with self._lock:
            self._values[key] = value
            subscribers = tuple(self._subscribers)
        self._notify(subscribers, key, value)

    def update(self, values: Mapping[str, Any]) -> None:
        """Store every item of ``values`` then notify subscribers outside the lock."""
        if not isinstance(values, Mapping):
            return
        published: list[tuple[str, Any]] = []
        with self._lock:
            for name, value in values.items():
                key = str(name)
                self._values[key] = value
                published.append((key, value))
            subscribers = tuple(self._subscribers)
        for key, value in published:
            self._notify(subscribers, key, value)

    def get(self, name: str, default: Any = None) -> Any:
        with self._lock:
            return self._values.get(str(name), default)

    def snapshot(self) -> dict[str, Any]:
        """Return a shallow copy of every tag (safe to mutate)."""
        with self._lock:
            return dict(self._values)

    # -- subscribers --------------------------------------------------------
    def subscribe(self, callback: Subscriber) -> None:
        """Register ``callback(name, value)`` for future :meth:`set`/:meth:`update`s."""
        if not callable(callback):
            raise TypeError("TagBus.subscribe 需要可调用对象")
        with self._lock:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Subscriber) -> None:
        """Remove every registration of ``callback`` (no-op when absent)."""
        with self._lock:
            self._subscribers = [
                subscriber for subscriber in self._subscribers if subscriber is not callback
            ]

    def clear(self) -> None:
        """Drop every value (subscribers stay registered and are not notified)."""
        with self._lock:
            self._values.clear()

    # -- internals ----------------------------------------------------------
    @staticmethod
    def _notify(subscribers: tuple[Subscriber, ...], name: str, value: Any) -> None:
        for callback in subscribers:
            try:
                callback(name, value)
            except Exception:  # a broken observer must never break the publisher
                continue
