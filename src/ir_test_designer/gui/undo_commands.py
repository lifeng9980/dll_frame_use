"""Unified QUndoCommand classes (CMD_ID 1001-1006) keyed by (page_id, widget_id)."""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable

from PySide6.QtCore import QRect
from PySide6.QtGui import QUndoCommand

from ir_test_designer.core.project import WidgetSpec


class AddDeleteWidgetsCmd(QUndoCommand):
    """CMD_ID 1001: Add, delete, or paste one or more widgets on a page_id."""

    CMD_ID = 1001

    def __init__(
        self,
        *,
        page_id: str,
        is_add: bool,
        entries: list[tuple[int, WidgetSpec]],
        insert_fn: Callable[[str, WidgetSpec, int | None], None],
        remove_fn: Callable[[str, str], None],
        text: str = "",
    ) -> None:
        super().__init__(text or ("添加控件" if is_add else "删除控件"))
        self._page_id = page_id
        self._is_add = is_add
        self._entries = [(idx, deepcopy(spec)) for idx, spec in entries]
        self._insert = insert_fn
        self._remove = remove_fn

    def id(self) -> int:
        return self.CMD_ID

    def redo(self) -> None:
        if self._is_add:
            for idx, spec in self._entries:
                self._insert(self._page_id, deepcopy(spec), idx if idx >= 0 else None)
        else:
            for _idx, spec in reversed(self._entries):
                self._remove(self._page_id, spec.id)

    def undo(self) -> None:
        if self._is_add:
            for _idx, spec in reversed(self._entries):
                self._remove(self._page_id, spec.id)
        else:
            for idx, spec in self._entries:
                self._insert(self._page_id, deepcopy(spec), idx)


class GeometryBatchCmd(QUndoCommand):
    """CMD_ID 1002: Move, resize, align, or nudge widgets on a page_id."""

    CMD_ID = 1002

    def __init__(
        self,
        page_id: str,
        changes: list[tuple[str, QRect, QRect]],
        apply_rect_fn: Callable[[str, str, QRect], None],
        text: str = "调整控件几何",
        *,
        source: str = "drag",
    ) -> None:
        super().__init__(text)
        self._page_id = page_id
        self._changes = [(wid, QRect(o), QRect(n)) for wid, o, n in changes]
        self._apply = apply_rect_fn
        self._source = source
        self._widget_ids = tuple(sorted(wid for wid, _o, _n in self._changes))

    def id(self) -> int:
        return self.CMD_ID

    def mergeWith(self, other: QUndoCommand) -> bool:
        if not isinstance(other, GeometryBatchCmd):
            return False
        if (
            self._page_id != other._page_id
            or self._source != "nudge"
            or other._source != "nudge"
            or self._widget_ids != other._widget_ids
        ):
            return False
        other_map = {wid: n for wid, _o, n in other._changes}
        self._changes = [(wid, o, other_map[wid]) for wid, o, _n in self._changes]
        return True

    def redo(self) -> None:
        for wid, _o, n in self._changes:
            self._apply(self._page_id, wid, n)

    def undo(self) -> None:
        for wid, o, _n in self._changes:
            self._apply(self._page_id, wid, o)


class PropertyChangedCmd(QUndoCommand):
    """CMD_ID 1003: Single or multi-widget property edit resolved by (page_id, widget_id)."""

    CMD_ID = 1003

    def __init__(
        self,
        page_id: str,
        changes: list[tuple[str, dict[str, Any], dict[str, Any]]],
        apply_props_fn: Callable[[str, list[tuple[str, dict[str, Any]]]], None],
        prop_key: str = "",
        text: str = "修改控件属性",
    ) -> None:
        super().__init__(text)
        self._page_id = page_id
        self._changes = [(wid, deepcopy(b), deepcopy(a)) for wid, b, a in changes]
        self._apply = apply_props_fn
        self._prop_key = prop_key
        self._widget_ids = tuple(sorted(wid for wid, _b, _a in self._changes))

    def id(self) -> int:
        return self.CMD_ID

    def mergeWith(self, other: QUndoCommand) -> bool:
        if not isinstance(other, PropertyChangedCmd):
            return False
        if (
            self._page_id != other._page_id
            or not self._prop_key
            or other._prop_key != self._prop_key
            or self._widget_ids != other._widget_ids
        ):
            return False
        other_map = {wid: a for wid, _b, a in other._changes}
        self._changes = [(wid, b, deepcopy(other_map[wid])) for wid, b, _a in self._changes]
        return True

    def redo(self) -> None:
        self._apply(self._page_id, [(wid, deepcopy(a)) for wid, _b, a in self._changes])

    def undo(self) -> None:
        self._apply(self._page_id, [(wid, deepcopy(b)) for wid, b, _a in self._changes])


class HostParentChangedCmd(QUndoCommand):
    """CMD_ID 1004: Reparent a widget into or out of a group_box container."""

    CMD_ID = 1004

    def __init__(
        self,
        page_id: str,
        widget_id: str,
        old_parent_id: str,
        new_parent_id: str,
        old_rect: QRect,
        new_rect: QRect,
        apply_fn: Callable[[str, str, str, QRect], None],
    ) -> None:
        super().__init__(f"变更容器归属 {widget_id}")
        self._page_id = page_id
        self._widget_id = widget_id
        self._old_parent = old_parent_id
        self._new_parent = new_parent_id
        self._old_rect = QRect(old_rect)
        self._new_rect = QRect(new_rect)
        self._apply = apply_fn

    def id(self) -> int:
        return self.CMD_ID

    def redo(self) -> None:
        self._apply(self._page_id, self._widget_id, self._new_parent, self._new_rect)

    def undo(self) -> None:
        self._apply(self._page_id, self._widget_id, self._old_parent, self._old_rect)


class PageMutationCmd(QUndoCommand):
    """CMD_ID 1005: Add, delete, or rename a page."""

    CMD_ID = 1005

    def __init__(self, redo_fn: Callable[[], None], undo_fn: Callable[[], None], text: str) -> None:
        super().__init__(text)
        self._redo = redo_fn
        self._undo = undo_fn

    def id(self) -> int:
        return self.CMD_ID

    def redo(self) -> None:
        self._redo()

    def undo(self) -> None:
        self._undo()


class ZOrderCmd(QUndoCommand):
    """CMD_ID 1006: Bring-to-front or send-to-back widget z-order change."""

    CMD_ID = 1006

    def __init__(
        self,
        page_id: str,
        before_ids: list[str],
        after_ids: list[str],
        apply_order_fn: Callable[[str, list[str]], None],
        text: str = "调整控件层级",
    ) -> None:
        super().__init__(text)
        self._page_id = page_id
        self._before = list(before_ids)
        self._after = list(after_ids)
        self._apply = apply_order_fn

    def id(self) -> int:
        return self.CMD_ID

    def redo(self) -> None:
        self._apply(self._page_id, self._after)

    def undo(self) -> None:
        self._apply(self._page_id, self._before)
