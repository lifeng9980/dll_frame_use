"""Interactive page canvas with 8-handle overlay, 6px snap guides, group_box nesting & undo."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
from typing import Any, Callable

from PySide6.QtCore import QMimeData, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QPainter, QPen, QUndoStack
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QMenu,
    QMessageBox,
    QRubberBand,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import PageSpec, WidgetSpec, new_id
from ir_test_designer.core.validation import find_widget_bindings
from ir_test_designer.core.widgets import WidgetRegistry, create_default_widget_registry
from ir_test_designer.gui.selection_overlay import HandlePos, ResizeHandleOverlay
from ir_test_designer.gui.snap_engine import GuideLine, compute_snap
from ir_test_designer.gui.undo_commands import (
    AddDeleteWidgetsCmd,
    GeometryBatchCmd,
    HostParentChangedCmd,
    ZOrderCmd,
)
from ir_test_designer.gui.widget_factory import create_widget_instance


GRID_SIZE = 8
DRAG_THRESHOLD = 4
MIN_W, MIN_H = 40, 24
WIDGET_MIME = "application/x-ir-widget"

#: 画布默认最小可视区（1024×680 FPA 页面之外仍保留一块可放置区域）。
CANVAS_MIN_SIZE = (960, 640)
#: 控件包围盒之外为拖拽手柄/吸附留出的可滚动余量（px）。
CANVAS_BOUNDS_MARGIN = 32


def _snap(val: int) -> int:
    return max(0, round(val / GRID_SIZE) * GRID_SIZE)


class WidgetPaletteTree(QTreeWidget):
    """Categorized, draggable widget palette driven by WidgetRegistry."""

    widget_activated = Signal(str, str, int, int)

    def __init__(self, registry: WidgetRegistry | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._registry = registry or create_default_widget_registry()
        self.setHeaderHidden(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragOnly)
        self.rebuild()
        self.itemDoubleClicked.connect(self._on_double_click)

    def rebuild(self) -> None:
        self.clear()
        style = QApplication.style()
        for cat, specs in self._registry.list_by_category().items():
            root = QTreeWidgetItem([cat])
            root.setIcon(0, style.standardIcon(QStyle.StandardPixmap.SP_DirIcon))
            for spec in specs:
                w, h = spec.default_size
                child = QTreeWidgetItem([spec.display_name])
                child.setData(0, Qt.ItemDataRole.UserRole, (spec.kind, spec.display_name, w, h))
                child.setIcon(0, style.standardIcon(QStyle.StandardPixmap.SP_FileIcon))
                root.addChild(child)
            self.addTopLevelItem(root)
            root.setExpanded(True)

    def _on_double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data:
            self.widget_activated.emit(*data)

    def startDrag(self, _supported_actions) -> None:
        cur = self.currentItem()
        if cur is None:
            return
        data = cur.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        kind, title, w, h = data
        mime = QMimeData()
        mime.setData(WIDGET_MIME, json.dumps({"kind": kind, "title": title, "w": w, "h": h}).encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


class CanvasWidgetItem(QFrame):
    """Hosted widget wrapper on PageCanvas (selection chrome is rendered by overlay + canvas)."""

    pressed = Signal(str, bool, QPoint)
    moved = Signal(QPoint)
    released = Signal()

    def __init__(self, spec: WidgetSpec, canvas: PageCanvas) -> None:
        super().__init__(canvas)
        self.spec = spec
        self._canvas = canvas
        self._design_mode = True
        self.setGeometry(spec.x, spec.y, spec.w, spec.h)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        self.inner = create_widget_instance(spec, self, design_mode=True)
        self.inner.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.inner)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.show()

    def set_design_mode(self, enabled: bool) -> None:
        was = self._design_mode
        self._design_mode = enabled
        if was != enabled and self.spec.kind in ("plot1d", "plot2d"):
            self.rebuild_inner()
        self.inner.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, enabled)
        self.setCursor(Qt.CursorShape.SizeAllCursor if enabled else Qt.CursorShape.ArrowCursor)

    def rebuild_inner(self) -> None:
        lay = self.layout()
        if lay is not None and self.inner is not None:
            lay.removeWidget(self.inner)
            self.inner.deleteLater()
            self.inner = create_widget_instance(self.spec, self, design_mode=self._design_mode)
            self.inner.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._design_mode)
            lay.addWidget(self.inner)

    def mousePressEvent(self, event) -> None:
        if not self._design_mode or event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        toggle = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        self.pressed.emit(self.spec.id, toggle, event.globalPosition().toPoint())
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._design_mode and (event.buttons() & Qt.MouseButton.LeftButton):
            self.moved.emit(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._design_mode and event.button() == Qt.MouseButton.LeftButton:
            self.released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class PageCanvas(QWidget):
    """Design/preview canvas with 8-handle overlay, snap guides, Esc cancel & group_box nesting."""

    selection_changed = Signal(object)  # primary WidgetSpec | None
    selection_list_changed = Signal(list)  # list[WidgetSpec]
    page_modified = Signal()

    def __init__(self, undo_stack: QUndoStack, parent: QWidget | None = None, *, host: Any = None) -> None:
        super().__init__(parent)
        self._undo = undo_stack
        self._host = host
        self._page: PageSpec | None = None
        self._items: dict[str, CanvasWidgetItem] = {}
        self._overlays: dict[str, ResizeHandleOverlay] = {}
        self._design_mode = True
        self.selected_id: str | None = None
        self.selected_ids: set[str] = set()

        self._state: str = "IDLE"
        self._press_global = QPoint()
        self._drag_primary_id: str = ""
        self._orig_rects: dict[str, QRect] = {}
        self._resize_handle: HandlePos | None = None
        self._guides: tuple[GuideLine, ...] = ()
        self._rubber_band: QRubberBand | None = None
        self._rubber_origin = QPoint()

        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.setAcceptDrops(True)
        self.setMinimumSize(*CANVAS_MIN_SIZE)
        self.setStyleSheet("PageCanvas { background: #e6ecf2; border: 1px solid #cbd5e1; }")
        self._geom_badge = QLabel(self)
        self._geom_badge.setObjectName("canvasGeomBadge")
        self._geom_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._geom_badge.setStyleSheet(
            "QLabel#canvasGeomBadge { background: rgba(30, 58, 138, 232); color: #ffffff;"
            " border-radius: 3px; padding: 1px 6px; font-size: 8pt; font-weight: 600; }"
        )
        self._geom_badge.hide()

    @property
    def page_id(self) -> str:
        return self._page.id if self._page is not None else ""

    def _insert_cb(self) -> Callable[[str, WidgetSpec, int | None], None]:
        return self._host._cmd_insert_widget if self._host is not None else self._local_insert

    def _remove_cb(self) -> Callable[[str, str], None]:
        return self._host._cmd_remove_widget if self._host is not None else self._local_remove

    def _rect_cb(self) -> Callable[[str, str, QRect], None]:
        return self._host._cmd_apply_rect if self._host is not None else self._local_apply_rect

    def _reparent_cb(self) -> Callable[[str, str, str, QRect], None]:
        return self._host._cmd_apply_reparent if self._host is not None else self._local_apply_reparent

    def _order_cb(self) -> Callable[[str, list[str]], None]:
        return self._host._cmd_apply_order if self._host is not None else self._local_apply_order

    def _canvas_rect(self, spec: WidgetSpec) -> QRect:
        if spec.parent_id and spec.parent_id in self._items:
            p = self._items[spec.parent_id].spec
            return QRect(p.x + spec.x, p.y + spec.y, spec.w, spec.h)
        return QRect(spec.x, spec.y, spec.w, spec.h)

    def _to_local_pos(self, parent_id: str, abs_x: int, abs_y: int) -> tuple[int, int]:
        if parent_id and parent_id in self._items:
            p = self._items[parent_id].spec
            return max(0, abs_x - p.x), max(0, abs_y - p.y)
        return max(0, abs_x), max(0, abs_y)

    def set_page(self, page: PageSpec | None) -> None:
        self._page = page
        self.selected_id = None
        self.selected_ids.clear()
        self._guides = ()
        self._state = "IDLE"
        for ov in self._overlays.values():
            ov.deleteLater()
        self._overlays.clear()
        for item in self._items.values():
            item.deleteLater()
        self._items.clear()
        if page is not None:
            for spec in sorted(page.widgets, key=lambda w: 0 if w.kind == "group_box" else 1):
                self._spawn_item(spec)
            for spec in page.widgets:
                if spec.kind != "group_box" and spec.id in self._items:
                    self._items[spec.id].raise_()
        self._update_canvas_bounds()
        self._sync_overlays()
        self.selection_changed.emit(None)
        self.selection_list_changed.emit([])

    # ------------------------------------------------------------------ 画布尺寸
    def _absolute_rect(self, spec: WidgetSpec, _seen: frozenset[str] = frozenset()) -> QRect:
        """Absolute canvas rect of ``spec``, walking nested container parents."""
        if not spec.parent_id or spec.parent_id in _seen or spec.parent_id not in self._items:
            return QRect(spec.x, spec.y, spec.w, spec.h)
        parent = self._items[spec.parent_id]
        pr = self._absolute_rect(parent.spec, _seen | {spec.id})
        return QRect(pr.x() + spec.x, pr.y() + spec.y, spec.w, spec.h)

    def canvas_content_bounds(self) -> tuple[int, int]:
        """Right/bottom extent of every widget on the page (absolute, incl. nesting)."""
        max_right = max_bottom = 0
        if self._page is not None:
            for spec in self._page.widgets:
                rect = self._absolute_rect(spec)
                max_right = max(max_right, rect.x() + rect.width())
                max_bottom = max(max_bottom, rect.y() + rect.height())
        return max_right, max_bottom

    def _update_canvas_bounds(self) -> tuple[int, int]:
        """Grow ``minimumSize`` so every widget stays scrollable inside the ``QScrollArea``.

        Keeps the WS-1000 default ``960×640`` floor, and expands to
        ``max(960, max_right + 32) × max(640, max_bottom + 32)`` so that widgets on a
        full ``1024×680`` FPA page are 100% reachable (no clipped right/bottom edge).
        """
        max_right, max_bottom = self.canvas_content_bounds()
        width = max(CANVAS_MIN_SIZE[0], max_right + CANVAS_BOUNDS_MARGIN)
        height = max(CANVAS_MIN_SIZE[1], max_bottom + CANVAS_BOUNDS_MARGIN)
        if self.minimumWidth() != width or self.minimumHeight() != height:
            self.setMinimumSize(width, height)
        return width, height

    def set_design_mode(self, enabled: bool) -> None:
        self._design_mode = enabled
        for item in self._items.values():
            item.set_design_mode(enabled)
        self._sync_overlays()
        self.update()

    def _spawn_item(self, spec: WidgetSpec) -> CanvasWidgetItem:
        item = CanvasWidgetItem(spec, self)
        item.setGeometry(self._canvas_rect(spec))
        item.set_design_mode(self._design_mode)
        item.pressed.connect(self._on_item_pressed)
        item.moved.connect(self._on_item_moved)
        item.released.connect(self._on_item_released)
        self._items[spec.id] = item
        if spec.kind == "group_box":
            item.lower()
            for ch in self._page.widgets if self._page is not None else ():
                if ch.parent_id == spec.id and ch.id in self._items:
                    self._items[ch.id].raise_()
        else:
            item.raise_()
        return item

    def _sync_overlays(self) -> None:
        if not self._design_mode:
            for ov in self._overlays.values():
                ov.hide()
            self._geom_badge.hide()
            return
        for wid in list(self._overlays.keys()):
            if wid not in self.selected_ids or wid not in self._items:
                self._overlays.pop(wid).deleteLater()
        for wid in self.selected_ids:
            item = self._items.get(wid)
            if item is None:
                continue
            ov = self._overlays.get(wid)
            if ov is None:
                ov = ResizeHandleOverlay(wid, self)
                ov.handle_pressed.connect(self._on_handle_pressed)
                ov.handle_moved.connect(self._on_handle_moved)
                ov.handle_released.connect(self._on_handle_released)
                self._overlays[wid] = ov
            ov.sync_to_rect(item.geometry(), is_primary=(wid == self.selected_id))
        pri_item = self._items.get(self.selected_id) if self.selected_id else None
        if pri_item is not None:
            geom = pri_item.geometry()
            self._geom_badge.setText(f"({geom.x()}, {geom.y()})  {geom.width()}×{geom.height()}")
            self._geom_badge.adjustSize()
            bw, bh = self._geom_badge.width(), self._geom_badge.height()
            bx = max(2, min(geom.x(), max(2, self.width() - bw - 2)))
            by = geom.y() - bh - 3 if geom.y() >= bh + 5 else geom.bottom() + 4
            self._geom_badge.move(bx, by)
            self._geom_badge.show()
            self._geom_badge.raise_()
        else:
            self._geom_badge.hide()
        self.update()

    def select_widget(self, widget_id: str | None) -> None:
        self.select_widgets({widget_id} if widget_id else set(), primary=widget_id)

    def select_widgets(self, widget_ids: set[str], *, primary: str | None = None) -> None:
        self.selected_ids = {wid for wid in widget_ids if wid in self._items}
        if primary and primary in self.selected_ids:
            self.selected_id = primary
        elif self.selected_id not in self.selected_ids:
            self.selected_id = next(iter(self.selected_ids), None)
        self._sync_overlays()
        primary_spec = self._items[self.selected_id].spec if self.selected_id in self._items else None
        sel_specs = [self._items[wid].spec for wid in self.selected_ids if wid in self._items]
        self.selection_changed.emit(primary_spec)
        self.selection_list_changed.emit(sel_specs)

    def _expand_group_children(self, widget_ids: set[str]) -> set[str]:
        ids = set(widget_ids)
        if self._page is not None:
            for wid in list(ids):
                for w in self._page.widgets:
                    if w.parent_id == wid:
                        ids.add(w.id)
        return ids

    def _on_item_pressed(self, widget_id: str, toggle: bool, global_pos: QPoint) -> None:
        if toggle:
            ids = set(self.selected_ids)
            if widget_id in ids:
                ids.discard(widget_id)
            else:
                ids.add(widget_id)
            self.select_widgets(ids, primary=widget_id if widget_id in ids else None)
            return
        if widget_id not in self.selected_ids:
            self.select_widget(widget_id)
        else:
            self.selected_id = widget_id
            self._sync_overlays()
        self._state = "PENDING_DRAG"
        self._drag_primary_id = widget_id
        self._press_global = global_pos
        drag_ids = self._expand_group_children(self.selected_ids)
        self._orig_rects = {wid: self._items[wid].geometry() for wid in drag_ids if wid in self._items}

    def _on_item_moved(self, global_pos: QPoint) -> None:
        if self._state == "PENDING_DRAG":
            if (global_pos - self._press_global).manhattanLength() < DRAG_THRESHOLD:
                return
            self._state = "DRAGGING"
        if self._state != "DRAGGING" or self._drag_primary_id not in self._orig_rects:
            return
        delta = global_pos - self._press_global
        base = self._orig_rects[self._drag_primary_id]
        raw_rect = QRect(max(0, base.x() + delta.x()), max(0, base.y() + delta.y()), base.width(), base.height())
        peers = [it.geometry() for wid, it in self._items.items() if wid not in self._orig_rects]
        alt_down = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.AltModifier)
        snap = compute_snap(raw_rect, peers, grid_step=GRID_SIZE, threshold=6, disable_snap=alt_down)
        final_dx = raw_rect.x() + snap.dx - base.x()
        final_dy = raw_rect.y() + snap.dy - base.y()
        for wid, orig_r in self._orig_rects.items():
            it = self._items.get(wid)
            if it is not None:
                it.move(max(0, orig_r.x() + final_dx), max(0, orig_r.y() + final_dy))
        self._guides = snap.guides
        self._sync_overlays()

    def _on_item_released(self) -> None:
        if self._state == "DRAGGING":
            self._commit_drag_or_resize()
        self._state = "IDLE"
        self._guides = ()
        self.update()

    def _on_handle_pressed(self, widget_id: str, handle: HandlePos, global_pos: QPoint) -> None:
        self._state = "RESIZING"
        self._drag_primary_id = widget_id
        self._resize_handle = handle
        self._press_global = global_pos
        it = self._items.get(widget_id)
        self._orig_rects = {widget_id: it.geometry()} if it is not None else {}

    def _on_handle_moved(self, global_pos: QPoint) -> None:
        if self._state != "RESIZING" or self._resize_handle is None or self._drag_primary_id not in self._orig_rects:
            return
        delta = global_pos - self._press_global
        orig = self._orig_rects[self._drag_primary_id]
        l, t, r, b = orig.left(), orig.top(), orig.right(), orig.bottom()
        hp = self._resize_handle
        if hp in (HandlePos.TOP_LEFT, HandlePos.LEFT, HandlePos.BOTTOM_LEFT):
            l = min(r - MIN_W + 1, max(0, l + delta.x()))
        if hp in (HandlePos.TOP_RIGHT, HandlePos.RIGHT, HandlePos.BOTTOM_RIGHT):
            r = max(l + MIN_W - 1, r + delta.x())
        if hp in (HandlePos.TOP_LEFT, HandlePos.TOP, HandlePos.TOP_RIGHT):
            t = min(b - MIN_H + 1, max(0, t + delta.y()))
        if hp in (HandlePos.BOTTOM_LEFT, HandlePos.BOTTOM, HandlePos.BOTTOM_RIGHT):
            b = max(t + MIN_H - 1, b + delta.y())
        new_rect = QRect(l, t, r - l + 1, b - t + 1)

        alt_down = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.AltModifier)
        peers = [it.geometry() for wid, it in self._items.items() if wid != self._drag_primary_id]
        snap = compute_snap(new_rect, peers, grid_step=GRID_SIZE, threshold=6, disable_snap=alt_down)
        if not alt_down:
            if hp in (HandlePos.TOP_LEFT, HandlePos.LEFT, HandlePos.BOTTOM_LEFT):
                l = min(r - MIN_W + 1, max(0, _snap(l)))
            elif hp in (HandlePos.TOP_RIGHT, HandlePos.RIGHT, HandlePos.BOTTOM_RIGHT):
                r = max(l + MIN_W - 1, l + _snap(r - l + 1) - 1)
            if hp in (HandlePos.TOP_LEFT, HandlePos.TOP, HandlePos.TOP_RIGHT):
                t = min(b - MIN_H + 1, max(0, _snap(t)))
            elif hp in (HandlePos.BOTTOM_LEFT, HandlePos.BOTTOM, HandlePos.BOTTOM_RIGHT):
                b = max(t + MIN_H - 1, t + _snap(b - t + 1) - 1)
            new_rect = QRect(l, t, r - l + 1, b - t + 1)

        self._guides = snap.guides
        it = self._items.get(self._drag_primary_id)
        if it is not None:
            it.setGeometry(new_rect)
            self._sync_overlays()

    def _on_handle_released(self) -> None:
        if self._state == "RESIZING":
            self._commit_drag_or_resize()
        self._state = "IDLE"
        self._resize_handle = None
        self._guides = ()
        self.update()

    def _commit_drag_or_resize(self) -> None:
        if self._page is None:
            return
        # Order parent group_box items before their children so local coords stay consistent
        ordered_ids = sorted(
            self._orig_rects.keys(),
            key=lambda wid: 0 if (wid in self._items and self._items[wid].spec.kind == "group_box") else 1,
        )
        changes: list[tuple[str, QRect, QRect]] = []
        for wid in ordered_ids:
            orig_r = self._orig_rects[wid]
            it = self._items.get(wid)
            if it is not None and it.geometry() != orig_r:
                changes.append((wid, orig_r, it.geometry()))
        if not changes:
            return
        reparent_cmds: list[HostParentChangedCmd] = []
        if self._state == "DRAGGING":
            moving_ids = set(self._orig_rects.keys())
            for wid, orig_r, new_r in changes:
                spec = self._items[wid].spec
                if spec.kind == "group_box" or (spec.parent_id and spec.parent_id in moving_ids):
                    continue
                new_parent = self._find_container_at(new_r.center(), exclude_id=wid)
                if new_parent != spec.parent_id:
                    reparent_cmds.append(
                        HostParentChangedCmd(self.page_id, spec.id, spec.parent_id, new_parent, orig_r, new_r, self._reparent_cb())
                    )
        if reparent_cmds:
            self._undo.beginMacro("移动与变更容器")
            self._undo.push(GeometryBatchCmd(self.page_id, changes, self._rect_cb(), "移动控件"))
            for cmd in reparent_cmds:
                self._undo.push(cmd)
            self._undo.endMacro()
        else:
            label = "缩放控件" if self._state == "RESIZING" else "移动控件"
            self._undo.push(GeometryBatchCmd(self.page_id, changes, self._rect_cb(), label))

    def _find_container_at(self, pt: QPoint, *, exclude_id: str = "") -> str:
        if self._page is None:
            return ""
        for w in reversed(self._page.widgets):
            if w.kind == "group_box" and w.id != exclude_id and w.id in self._items:
                if self._items[w.id].geometry().contains(pt):
                    return w.id
        return ""

    def _cancel_active_operation(self) -> bool:
        if self._state in ("DRAGGING", "RESIZING"):
            for wid, orig_r in self._orig_rects.items():
                it = self._items.get(wid)
                if it is not None:
                    it.setGeometry(orig_r)
            self._state = "IDLE"
            self._resize_handle = None
            self._guides = ()
            self._sync_overlays()
            return True
        if self._state == "RUBBER_BAND" and self._rubber_band is not None:
            self._rubber_band.hide()
            self._state = "IDLE"
            return True
        return False

    def align_selected(self, mode: str) -> bool:
        items = [self._items[wid] for wid in self.selected_ids if wid in self._items]
        if len(items) < 2 or self._page is None:
            return False
        rects = {it.spec.id: it.geometry() for it in items}
        pri = rects.get(self.selected_id or "", items[0].geometry())
        changes: list[tuple[str, QRect, QRect]] = []

        if mode == "left":
            t = pri.left() if self.selected_id in rects else min(r.left() for r in rects.values())
            for wid, r in rects.items():
                changes.append((wid, r, QRect(t, r.y(), r.width(), r.height())))
        elif mode == "right":
            t = pri.right() if self.selected_id in rects else max(r.right() for r in rects.values())
            for wid, r in rects.items():
                changes.append((wid, r, QRect(max(0, t - r.width() + 1), r.y(), r.width(), r.height())))
        elif mode == "top":
            t = pri.top() if self.selected_id in rects else min(r.top() for r in rects.values())
            for wid, r in rects.items():
                changes.append((wid, r, QRect(r.x(), t, r.width(), r.height())))
        elif mode == "bottom":
            t = pri.bottom() if self.selected_id in rects else max(r.bottom() for r in rects.values())
            for wid, r in rects.items():
                changes.append((wid, r, QRect(r.x(), max(0, t - r.height() + 1), r.width(), r.height())))
        elif mode == "center_h":
            cx = pri.center().x()
            for wid, r in rects.items():
                changes.append((wid, r, QRect(max(0, cx - r.width() // 2), r.y(), r.width(), r.height())))
        elif mode == "center_v":
            cy = pri.center().y()
            for wid, r in rects.items():
                changes.append((wid, r, QRect(r.x(), max(0, cy - r.height() // 2), r.width(), r.height())))
        elif mode == "same_width":
            for wid, r in rects.items():
                changes.append((wid, r, QRect(r.x(), r.y(), pri.width(), r.height())))
        elif mode == "same_height":
            for wid, r in rects.items():
                changes.append((wid, r, QRect(r.x(), r.y(), r.width(), pri.height())))
        elif mode == "same_size":
            for wid, r in rects.items():
                changes.append((wid, r, QRect(r.x(), r.y(), pri.width(), pri.height())))
        elif mode == "distribute_h" and len(items) >= 3:
            ordered = sorted(items, key=lambda it: rects[it.spec.id].x())
            x0, x1 = rects[ordered[0].spec.id].x(), rects[ordered[-1].spec.id].x()
            step = (x1 - x0) / (len(ordered) - 1)
            for idx, it in enumerate(ordered):
                r = rects[it.spec.id]
                changes.append((it.spec.id, r, QRect(_snap(round(x0 + idx * step)), r.y(), r.width(), r.height())))
        elif mode == "distribute_v" and len(items) >= 3:
            ordered = sorted(items, key=lambda it: rects[it.spec.id].y())
            y0, y1 = rects[ordered[0].spec.id].y(), rects[ordered[-1].spec.id].y()
            step = (y1 - y0) / (len(ordered) - 1)
            for idx, it in enumerate(ordered):
                r = rects[it.spec.id]
                changes.append((it.spec.id, r, QRect(r.x(), _snap(round(y0 + idx * step)), r.width(), r.height())))
        else:
            return False

        actual = [(wid, o, n) for wid, o, n in changes if o != n]
        if not actual:
            return False
        self._undo.push(GeometryBatchCmd(self.page_id, actual, self._rect_cb(), f"布局对齐 ({mode})"))
        return True

    def add_widget(
        self,
        kind: str,
        title: str,
        w: int = 160,
        h: int = 44,
        *,
        x: int | None = None,
        y: int | None = None,
    ) -> WidgetSpec | None:
        if self._page is None:
            return None
        offset = (len(self._page.widgets) % 6) * 24
        ax = _snap(x) if x is not None else (24 + offset)
        ay = _snap(y) if y is not None else (24 + offset)
        parent_id = self._find_container_at(QPoint(ax + 8, ay + 8)) if kind != "group_box" else ""
        lx, ly = self._to_local_pos(parent_id, ax, ay)
        spec = WidgetSpec(id=new_id("w"), kind=kind, title=title, x=lx, y=ly, w=w, h=h, parent_id=parent_id)
        self._undo.push(
            AddDeleteWidgetsCmd(
                page_id=self.page_id,
                is_add=True,
                entries=[(-1, spec)],
                insert_fn=self._insert_cb(),
                remove_fn=self._remove_cb(),
                text=f"添加控件 {title or kind}",
            )
        )
        return spec

    def dragEnterEvent(self, event) -> None:
        if self._design_mode and event.mimeData().hasFormat(WIDGET_MIME):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if self._design_mode and event.mimeData().hasFormat(WIDGET_MIME):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        if self._design_mode and event.mimeData().hasFormat(WIDGET_MIME):
            payload = json.loads(bytes(event.mimeData().data(WIDGET_MIME)).decode("utf-8"))
            pos = event.position().toPoint()
            self.add_widget(payload["kind"], payload["title"], w=int(payload.get("w", 160)), h=int(payload.get("h", 44)), x=pos.x(), y=pos.y())
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    def delete_selected(self, *, confirm_bound: Callable[[list[WidgetSpec]], bool] | None = None) -> bool:
        if self._page is None or not self.selected_ids:
            return False
        targets = [(idx, w) for idx, w in enumerate(self._page.widgets) if w.id in self.selected_ids]
        if not targets:
            return False
        bound = [w for _idx, w in targets if find_widget_bindings(w)]
        if bound:
            if confirm_bound is not None:
                if not confirm_bound(bound):
                    return False
            else:
                details = "\n".join(b for w in bound for b in find_widget_bindings(w))
                ans = QMessageBox.question(self, "确认删除", f"控件已被绑定，继续删除吗？\n{details}", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if ans != QMessageBox.StandardButton.Yes:
                    return False

        deleting_ids = {w.id for _idx, w in targets}
        unparent_cmds: list[HostParentChangedCmd] = []
        for w in self._page.widgets:
            if w.id not in deleting_ids and w.parent_id in deleting_ids and w.id in self._items:
                abs_r = self._items[w.id].geometry()
                unparent_cmds.append(
                    HostParentChangedCmd(self.page_id, w.id, w.parent_id, "", abs_r, abs_r, self._reparent_cb())
                )

        del_cmd = AddDeleteWidgetsCmd(
            page_id=self.page_id,
            is_add=False,
            entries=targets,
            insert_fn=self._insert_cb(),
            remove_fn=self._remove_cb(),
            text="删除选中控件",
        )
        if unparent_cmds:
            self._undo.beginMacro("删除容器并解绑子控件")
            for c in unparent_cmds:
                self._undo.push(c)
            self._undo.push(del_cmd)
            self._undo.endMacro()
        else:
            self._undo.push(del_cmd)
        return True

    def select_all(self) -> None:
        if self._design_mode:
            self.select_widgets(set(self._items.keys()))

    def nudge_selected(self, dx: int, dy: int) -> bool:
        if not self._design_mode or not self.selected_ids or self._page is None:
            return False
        move_ids = self._expand_group_children(self.selected_ids)
        changes: list[tuple[str, QRect, QRect]] = []
        for wid in move_ids:
            it = self._items.get(wid)
            if it is not None:
                r = it.geometry()
                changes.append((wid, r, QRect(max(0, r.x() + dx), max(0, r.y() + dy), r.width(), r.height())))
        if not changes:
            return False
        self._undo.push(
            GeometryBatchCmd(
                self.page_id,
                sorted(changes, key=lambda c: 0 if (c[0] in self._items and self._items[c[0]].spec.kind == "group_box") else 1),
                self._rect_cb(),
                "微调控件位置",
                source="nudge",
            )
        )
        return True

    def copy_selected(self) -> list[dict[str, Any]]:
        if self._page is None or not self.selected_ids:
            return []
        copied_ids = set(self.selected_ids)
        out: list[dict[str, Any]] = []
        for w in self._page.widgets:
            if w.id not in copied_ids:
                continue
            d = asdict(w)
            if w.parent_id and w.parent_id not in copied_ids and w.id in self._items:
                r = self._items[w.id].geometry()
                d["parent_id"] = ""
                d["x"] = r.x()
                d["y"] = r.y()
            out.append(d)
        return out

    def paste_widgets(self, specs_data: list[dict[str, Any]], *, offset: int = 16) -> list[WidgetSpec]:
        if self._page is None or not specs_data:
            return []
        id_map: dict[str, str] = {}
        raw_copies = [WidgetSpec.from_dict(deepcopy(raw)) for raw in specs_data]
        for spec in raw_copies:
            id_map[spec.id] = new_id("w")

        entries: list[tuple[int, WidgetSpec]] = []
        for spec in raw_copies:
            spec.id = id_map[spec.id]
            if spec.parent_id and spec.parent_id in id_map:
                spec.parent_id = id_map[spec.parent_id]
            else:
                spec.parent_id = ""
                spec.x = max(0, spec.x + offset)
                spec.y = max(0, spec.y + offset)
            entries.append((-1, spec))

        self._undo.push(
            AddDeleteWidgetsCmd(
                page_id=self.page_id,
                is_add=True,
                entries=entries,
                insert_fn=self._insert_cb(),
                remove_fn=self._remove_cb(),
                text="粘贴控件",
            )
        )
        pasted = [s for _i, s in entries]
        self.select_widgets({w.id for w in pasted}, primary=pasted[-1].id if pasted else None)
        return pasted

    def bring_to_front(self) -> None:
        if self._page is None or not self.selected_ids:
            return
        before = [w.id for w in self._page.widgets]
        move_ids = self._expand_group_children(self.selected_ids)
        # Keep group_box before its children so children stay visually above parent
        front = [w.id for w in self._page.widgets if w.id in move_ids and w.kind == "group_box"]
        front += [w.id for w in self._page.widgets if w.id in move_ids and w.kind != "group_box"]
        rest = [w.id for w in self._page.widgets if w.id not in move_ids]
        after = rest + front
        if before != after:
            self._undo.push(ZOrderCmd(self.page_id, before, after, self._order_cb(), "置于顶层"))

    def send_to_back(self) -> None:
        if self._page is None or not self.selected_ids:
            return
        before = [w.id for w in self._page.widgets]
        move_ids = self._expand_group_children(self.selected_ids)
        back = [w.id for w in self._page.widgets if w.id in move_ids and w.kind == "group_box"]
        back += [w.id for w in self._page.widgets if w.id in move_ids and w.kind != "group_box"]
        rest = [w.id for w in self._page.widgets if w.id not in move_ids]
        after = back + rest
        if before != after:
            self._undo.push(ZOrderCmd(self.page_id, before, after, self._order_cb(), "置于底层"))

    def refresh_widget(self, widget_id: str) -> None:
        item = self._items.get(widget_id)
        if item is not None:
            item.setGeometry(self._canvas_rect(item.spec))
            item.rebuild_inner()
            self._update_canvas_bounds()
            self._sync_overlays()
            self.page_modified.emit()

    def _local_insert(self, _page_id: str, spec: WidgetSpec, index: int | None = None) -> None:
        if self._page is None:
            return
        if index is None or index >= len(self._page.widgets):
            self._page.widgets.append(spec)
        else:
            self._page.widgets.insert(index, spec)
        self._spawn_item(spec)
        self.select_widget(spec.id)
        self._update_canvas_bounds()
        self.page_modified.emit()

    def _local_remove(self, _page_id: str, widget_id: str) -> None:
        if self._page is None:
            return
        self._page.widgets = [w for w in self._page.widgets if w.id != widget_id]
        item = self._items.pop(widget_id, None)
        if item is not None:
            item.deleteLater()
        if widget_id in self.selected_ids:
            ids = set(self.selected_ids)
            ids.discard(widget_id)
            self.select_widgets(ids)
        self._update_canvas_bounds()
        self.page_modified.emit()

    def _local_apply_rect(self, _page_id: str, widget_id: str, rect: QRect) -> None:
        item = self._items.get(widget_id)
        if item is None:
            return
        lx, ly = self._to_local_pos(item.spec.parent_id, rect.x(), rect.y())
        item.spec.x, item.spec.y, item.spec.w, item.spec.h = lx, ly, rect.width(), rect.height()
        item.setGeometry(rect)
        self._update_canvas_bounds()
        self._sync_overlays()
        if self.selected_id == widget_id:
            self.selection_changed.emit(item.spec)
        self.page_modified.emit()

    def _local_apply_reparent(self, _page_id: str, widget_id: str, new_parent_id: str, abs_rect: QRect) -> None:
        item = self._items.get(widget_id)
        if item is None:
            return
        item.spec.parent_id = new_parent_id
        self._local_apply_rect(_page_id, widget_id, abs_rect)

    def _local_apply_order(self, _page_id: str, order_ids: list[str]) -> None:
        if self._page is None:
            return
        by_id = {w.id: w for w in self._page.widgets}
        self._page.widgets = [by_id[wid] for wid in order_ids if wid in by_id]
        for w in self._page.widgets:
            if w.id in self._items:
                self._items[w.id].raise_()
        self._sync_overlays()
        self.page_modified.emit()

    def _show_context_menu(self, pos: QPoint) -> None:
        if not self._design_mode:
            return
        menu = QMenu(self)
        has_sel = bool(self.selected_ids)
        multi = len(self.selected_ids) >= 2
        act_del = menu.addAction("删除 (Del)")
        act_del.setEnabled(has_sel)
        act_front = menu.addAction("置于顶层")
        act_front.setEnabled(has_sel)
        act_back = menu.addAction("置于底层")
        act_back.setEnabled(has_sel)
        menu.addSeparator()
        align_menu = menu.addMenu("对齐与大小")
        align_menu.setEnabled(multi)
        for lbl, mode in (("左对齐", "left"), ("水平居中", "center_h"), ("右对齐", "right"), ("顶对齐", "top"), ("垂直居中", "center_v"), ("底对齐", "bottom"), ("等宽", "same_width"), ("等高", "same_height"), ("同大小", "same_size")):
            a = align_menu.addAction(lbl)
            a.triggered.connect(lambda _c=False, m=mode: self.align_selected(m))
        act_del.triggered.connect(self.delete_selected)
        act_front.triggered.connect(self.bring_to_front)
        act_back.triggered.connect(self.send_to_back)
        menu.exec(self.mapToGlobal(pos))

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        max_right, max_bottom = self.canvas_content_bounds()
        artboard_w = 1552 if max_right > 1040 else 1040
        artboard_h = max(700, max_bottom + 20)
        artboard_rect = QRect(0, 0, artboard_w, artboard_h)
        painter.fillRect(self.rect(), QColor("#e6ecf2"))
        painter.fillRect(artboard_rect, QColor("#ffffff"))
        painter.setPen(QPen(QColor("#cbd5e1"), 1))
        painter.drawRect(artboard_rect)

        if not self._design_mode:
            return
        painter.setPen(QPen(QColor("#cbd5e1"), 1))
        step = GRID_SIZE * 2
        grid_w = min(self.width(), artboard_w)
        grid_h = min(self.height(), artboard_h)
        for x in range(step, grid_w, step):
            for y in range(step, grid_h, step):
                painter.drawPoint(x, y)

        # Industrial viewport boundary guides (1024x680 standard + 1536x680 wide workbench)
        guide_pen = QPen(QColor("#94a3b8"), 1, Qt.PenStyle.DashLine)
        painter.setPen(guide_pen)
        painter.drawRect(QRect(0, 0, 1040, 700))
        small_font = painter.font()
        small_font.setPointSize(8)
        painter.setFont(small_font)
        painter.setPen(QColor("#64748b"))
        painter.drawText(16, 696, "WS-1000 标准视口 (1024×680)")
        if max_right > 1040:
            painter.setPen(guide_pen)
            painter.drawRect(QRect(0, 0, 1552, 700))
            painter.setPen(QColor("#64748b"))
            painter.drawText(1048, 696, "双栏扩展视口 (1536×680)")

        # Draw crisp selection borders (overlay is masked to 8 handle rects)
        for wid in self.selected_ids:
            it = self._items.get(wid)
            if it is None:
                continue
            is_pri = wid == self.selected_id
            painter.setPen(QPen(QColor("#2563eb" if is_pri else "#60a5fa"), 1.5 if is_pri else 1.0))
            painter.drawRect(it.geometry().adjusted(-1, -1, 0, 0))
        if self._guides:
            painter.setPen(QPen(QColor("#ef4444"), 1, Qt.PenStyle.DashLine))
            for g in self._guides:
                if g.orientation == "vertical":
                    painter.drawLine(g.pos, g.start, g.pos, g.end)
                else:
                    painter.drawLine(g.start, g.pos, g.end, g.pos)

    def mousePressEvent(self, event) -> None:
        if self._design_mode and event.button() == Qt.MouseButton.LeftButton:
            self._state = "RUBBER_BAND"
            self._rubber_origin = event.position().toPoint()
            if self._rubber_band is None:
                self._rubber_band = QRubberBand(QRubberBand.Shape.Rectangle, self)
            self._rubber_band.setGeometry(QRect(self._rubber_origin, self._rubber_origin))
            self._rubber_band.show()
            if not (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self.select_widget(None)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._state == "RESIZING":
            self._on_handle_moved(event.globalPosition().toPoint())
            return
        if self._state == "RUBBER_BAND" and self._rubber_band is not None and self._rubber_band.isVisible():
            rect = QRect(self._rubber_origin, event.position().toPoint()).normalized()
            self._rubber_band.setGeometry(rect)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._state == "RESIZING":
            self._on_handle_released()
            return
        if self._state == "RUBBER_BAND" and self._rubber_band is not None and self._rubber_band.isVisible():
            rect = self._rubber_band.geometry()
            self._rubber_band.hide()
            self._state = "IDLE"
            if rect.width() > 4 or rect.height() > 4:
                hits = {wid for wid, item in self._items.items() if item.geometry().intersects(rect)}
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    hits |= self.selected_ids
                self.select_widgets(hits)
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if not self._design_mode:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Escape:
            if not self._cancel_active_operation():
                self.select_widget(None)
            return
        step = GRID_SIZE if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1
        key = event.key()
        if key == Qt.Key.Key_Left:
            self.nudge_selected(-step, 0)
            return
        if key == Qt.Key.Key_Right:
            self.nudge_selected(step, 0)
            return
        if key == Qt.Key.Key_Up:
            self.nudge_selected(0, -step)
            return
        if key == Qt.Key.Key_Down:
            self.nudge_selected(0, step)
            return
        super().keyPressEvent(event)
