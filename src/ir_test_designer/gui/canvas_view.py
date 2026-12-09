"""WS-1000 1:1 canvas view: multi-select, undo/redo, clipboard & 11 alignment ops.

``canvas.py`` owns the low-level drag/resize/snap chrome; this module layers the
authentic ``QFormListWidget`` editing surface on top of it (blueprint
``tmp/ws1000-ui-blueprint.md`` §2.3–2.5):

* multi-selection (``Ctrl+click`` toggle, ordered anchor-first ID list);
* undo/redo facade over the shared ``QUndoStack`` (add / delete / move / resize /
  paste / align are all pushed by the inherited commands);
* the 11 ``FormManager.Same.*`` operations — 6 edge/centre alignments,
  ``纵向等间隔对齐`` / ``横向等间隔对齐`` (equal gaps), and the 3 same-size ops;
* clipboard & keyboard actions ``Ctrl+C`` / ``Ctrl+X`` / ``Ctrl+V`` / ``Del`` /
  ``Ctrl+A`` / ``Ctrl+Arrow`` (1px nudge, ``Shift`` -> ``GRID_SIZE``), all undoable;
* the WS-1000 §2.5 in-place text editor — a ``QLineEdit`` (``border-width:0;
  border-style:outset``, hidden by default) opened by double-clicking a text-bearing
  widget (``button`` / ``label`` / ``group_box`` / ``checkbox`` / ``radio`` / ``kpi``)
  and committed through ``QPropertyChangedUndoCommand``;
* right-click menu ``复制 / 剪切 / 粘贴 / 删除 / 全选``.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QLineEdit, QMenu, QWidget

from ir_test_designer.core.project import WidgetSpec
from ir_test_designer.gui.canvas import GRID_SIZE, CanvasWidgetItem, PageCanvas as _BasePageCanvas
from ir_test_designer.gui.undo_commands import GeometryBatchCmd, PropertyChangedCmd


#: ``FormManager.Same.*`` slot name -> legacy canvas alignment mode.
ALIGN_OP_MODES: dict[str, str] = {
    "align_left": "left",
    "align_v_center": "center_v",
    "align_right": "right",
    "align_top": "top",
    "align_h_center": "center_h",
    "align_bottom": "bottom",
    "distribute_v_spaced": "distribute_v",
    "distribute_h_spaced": "distribute_h",
    "same_width": "same_width",
    "same_height": "same_height",
    "same_geometry": "same_size",
}

#: Alignments that need 3+ widgets (equal spacing between the two extremes).
SPACING_MODES: tuple[str, ...] = ("distribute_v", "distribute_h")

#: Widget kinds whose display text can be edited in place (§2.5 ``QLineEdit`` 编辑器).
INLINE_EDITABLE_KINDS: frozenset[str] = frozenset(
    {"button", "label", "group_box", "checkbox", "radio", "kpi"}
)

#: WS-1000 §2.5 inline editor sheet (exactly the original binary string).
INLINE_EDITOR_QSS = "QLineEdit{border-width:0;border-style:outset}"

#: ``Ctrl+Arrow`` nudge deltas in ``FormManager.Move.*`` order (§2.3).
NUDGE_SHORTCUTS: tuple[tuple[str, int, int], ...] = (
    ("Ctrl+Left", -1, 0),
    ("Ctrl+Right", 1, 0),
    ("Ctrl+Up", 0, -1),
    ("Ctrl+Down", 0, 1),
)


class PageCanvasView(_BasePageCanvas):
    """WS-1000 editing canvas: multi-select, undo/redo, clipboard, alignment."""

    def __init__(self, undo_stack, parent: QWidget | None = None, *, host: Any = None) -> None:
        super().__init__(undo_stack, parent, host=host)
        self._clipboard: list[dict[str, Any]] = []
        self._selection_order: list[str] = []
        self._shortcut_actions: list[QAction] = []
        #: WS-1000 ``QDesignerFormHost`` 就地文本编辑器：默认隐藏，双击文本控件弹出。
        self.inline_editor = QLineEdit(self)
        self.inline_editor.setObjectName("inlineEditor")
        self.inline_editor.setStyleSheet(INLINE_EDITOR_QSS)
        self.inline_editor.setFrame(False)
        self.inline_editor.hide()
        self.inline_editor.returnPressed.connect(self.commit_inline_edit)
        self.inline_editor.editingFinished.connect(self.commit_inline_edit)
        self._inline_target: str = ""
        self._install_shortcuts()

    # ------------------------------------------------------------------ 选择
    def select_widgets(self, widget_ids: set[str], *, primary: str | None = None) -> None:
        super().select_widgets(widget_ids, primary=primary)
        self._sync_selection_order()

    def selected_widget_ids(self) -> list[str]:
        """Selected widget IDs in selection order, primary/anchor widget first."""
        self._sync_selection_order()
        return list(self._selection_order)

    def _sync_selection_order(self) -> None:
        ordered = [wid for wid in self._selection_order if wid in self.selected_ids]
        ordered += [wid for wid in self.selected_ids if wid not in ordered]
        if self.selected_id in ordered:
            ordered.remove(self.selected_id)
            ordered.insert(0, self.selected_id)
        self._selection_order = ordered

    # ------------------------------------------------------------------ 撤销/重做
    @property
    def undo_stack(self):
        return self._undo

    def undo(self) -> bool:
        if not self.can_undo():
            return False
        self._undo.undo()
        return True

    def redo(self) -> bool:
        if not self.can_redo():
            return False
        self._undo.redo()
        return True

    def can_undo(self) -> bool:
        return self._undo.canUndo()

    def can_redo(self) -> bool:
        return self._undo.canRedo()

    # ------------------------------------------------------------------ 对齐/大小 (11)
    def align_selected(self, mode: str) -> bool:
        # ``同间隔`` distributes the *gaps* equally (authentic WS-1000 behaviour)
        # while the 6 edge/centre and 3 size ops keep the shared implementation.
        if mode == "distribute_v":
            return self._distribute_evenly(vertical=True)
        if mode == "distribute_h":
            return self._distribute_evenly(vertical=False)
        return super().align_selected(mode)

    def align_left(self) -> bool:
        return self.align_selected("left")

    def align_v_center(self) -> bool:
        return self.align_selected("center_v")

    def align_right(self) -> bool:
        return self.align_selected("right")

    def align_top(self) -> bool:
        return self.align_selected("top")

    def align_h_center(self) -> bool:
        return self.align_selected("center_h")

    def align_bottom(self) -> bool:
        return self.align_selected("bottom")

    def distribute_v_spaced(self) -> bool:
        return self.align_selected("distribute_v")

    def distribute_h_spaced(self) -> bool:
        return self.align_selected("distribute_h")

    def same_width(self) -> bool:
        return self.align_selected("same_width")

    def same_height(self) -> bool:
        return self.align_selected("same_height")

    def same_geometry(self) -> bool:
        return self.align_selected("same_size")

    def _distribute_evenly(self, *, vertical: bool) -> bool:
        if self._page is None:
            return False
        items = [self._items[wid] for wid in self.selected_ids if wid in self._items]
        if len(items) < 3:
            return False
        rects = {it.spec.id: QRect(it.geometry()) for it in items}
        ordered = sorted(items, key=lambda it: rects[it.spec.id].top() if vertical else rects[it.spec.id].left())
        first, last = ordered[0], ordered[-1]
        r0 = rects[first.spec.id]
        rl = rects[last.spec.id]
        middles = [rects[it.spec.id] for it in ordered[1:-1]]
        if vertical:
            span = rl.top() - (r0.top() + r0.height())
            gap = (span - sum(r.height() for r in middles)) / (len(ordered) - 1)
            cursor = r0.top() + r0.height() + gap
        else:
            span = rl.left() - (r0.left() + r0.width())
            gap = (span - sum(r.width() for r in middles)) / (len(ordered) - 1)
            cursor = r0.left() + r0.width() + gap
        changes: list[tuple[str, QRect, QRect]] = []
        for it in ordered[1:-1]:
            r = rects[it.spec.id]
            pos = max(0, int(round(cursor)))
            new_rect = QRect(r.x(), pos, r.width(), r.height()) if vertical else QRect(pos, r.y(), r.width(), r.height())
            changes.append((it.spec.id, r, new_rect))
            cursor += (r.height() if vertical else r.width()) + gap
        actual = [(wid, old, new) for wid, old, new in changes if old != new]
        if not actual:
            return False
        self._undo.push(GeometryBatchCmd(self.page_id, actual, self._rect_cb(), "等间隔对齐"))
        return True

    # ------------------------------------------------------------------ 剪贴板
    def copy_selected(self) -> list[dict[str, Any]]:
        """Copy the selection and remember it for :meth:`paste_clipboard`."""
        data = super().copy_selected()
        if data:
            self._clipboard = deepcopy(data)
        return data

    def cut_selected(self) -> list[dict[str, Any]]:
        if not self._design_mode:
            return []
        data = self.copy_selected()
        if data:
            self.delete_selected()
        return data

    def paste_clipboard(self, *, offset: int = 16) -> list[WidgetSpec]:
        """Paste the remembered clipboard at ``+offset`` (default 16px)."""
        if not self._design_mode or not self._clipboard:
            return []
        return super().paste_widgets(deepcopy(self._clipboard), offset=offset)

    def clipboard_data(self) -> list[dict[str, Any]]:
        return deepcopy(self._clipboard)

    def _spawn_item(self, spec: WidgetSpec) -> CanvasWidgetItem:
        """Hook every hosted widget so double-click starts the inline text editor."""
        item = super()._spawn_item(spec)
        item.installEventFilter(self)
        return item

    def set_page(self, page) -> None:
        self._cancel_inline_edit()
        super().set_page(page)

    design_mode_changed = Signal(bool)

    # ------------------------------------------------------------------ 设计/预览模式
    @property
    def design_mode(self) -> bool:
        """``True`` when the canvas accepts edits; ``False`` = read-only preview/publish."""
        return self._design_mode

    def set_design_mode(self, enabled: bool) -> None:
        """Toggle design mode: leaving it cancels in-place edits and locks edit shortcuts."""
        if not enabled:
            self._cancel_inline_edit()
        super().set_design_mode(enabled)
        # 预览模式下全部画布快捷键（剪贴板/删除/微调）停用，避免误改已发布界面。
        for act in self._shortcut_actions:
            act.setEnabled(enabled)
        self.design_mode_changed.emit(bool(enabled))

    def delete_selected(self, *, confirm_bound=None) -> bool:
        if not self._design_mode:
            return False
        return super().delete_selected(confirm_bound=confirm_bound)

    def nudge_selected(self, dx: int, dy: int) -> bool:
        if not self._design_mode:
            return False
        return super().nudge_selected(dx, dy)

    # ------------------------------------------------------------------ 就地文本编辑
    def _props_cb(self):
        return self._host._cmd_apply_props if self._host is not None else self._local_apply_props

    def _local_apply_props(self, _page_id: str, updates: list[tuple[str, dict[str, Any]]]) -> None:
        if self._page is None:
            return
        by_id = {w.id: w for w in self._page.widgets}
        for wid, snapshot in updates:
            spec = by_id.get(wid)
            if spec is None:
                continue
            for key, value in snapshot.items():
                setattr(spec, key, deepcopy(value))
            self.refresh_widget(wid)
        self.page_modified.emit()

    def _spec_by_id(self, widget_id: str) -> WidgetSpec | None:
        if self._page is None:
            return None
        return next((w for w in self._page.widgets if w.id == widget_id), None)

    def supports_inline_edit(self, widget_id: str) -> bool:
        """Return ``True`` when ``widget_id`` carries editable text (§2.5)."""
        spec = self._spec_by_id(widget_id)
        return spec is not None and spec.kind in INLINE_EDITABLE_KINDS

    def begin_inline_edit(self, widget_id: str) -> bool:
        """Show the WS-1000 in-place ``QLineEdit`` over ``widget_id``'s text area."""
        if not self._design_mode or not self.supports_inline_edit(widget_id):
            return False
        if self._inline_target and self._inline_target != widget_id:
            # 切到另一个控件前先把上一笔就地编辑入栈，避免丢失。
            self.commit_inline_edit()
        item = self._items.get(widget_id)
        spec = self._spec_by_id(widget_id)
        if item is None or spec is None:
            return False
        self.select_widget(widget_id)
        rect = item.geometry()
        # CanvasWidgetItem 内边距为 2px：编辑器覆盖在控件文本区上（§2.5）。
        editor_rect = QRect(rect.x() + 3, rect.y() + 3, max(16, rect.width() - 6), max(16, rect.height() - 6))
        self.inline_editor.setGeometry(editor_rect)
        self.inline_editor.setText(spec.title or "")
        self.inline_editor.selectAll()
        self.inline_editor.show()
        self.inline_editor.raise_()
        self.inline_editor.setFocus(Qt.FocusReason.MouseFocusReason)
        self._inline_target = widget_id
        # 就地编辑期间关闭画布剪贴板快捷键（Ctrl+C/X/V/A/Del），否则会把按键从
        # QLineEdit 抢走；关闭的 QAction 不占用按键，行编辑器可正常复制/粘贴文本。
        self._set_shortcuts_enabled(False)
        return True

    def commit_inline_edit(self) -> bool:
        """Commit the in-place text through ``QPropertyChangedUndoCommand`` (§2.5)."""
        target = self._inline_target
        if not target:
            self._hide_inline_editor()
            return False
        self._inline_target = ""
        spec = self._spec_by_id(target)
        text = self.inline_editor.text().strip()
        self._hide_inline_editor()
        if spec is None or not text or text == (spec.title or ""):
            return False
        before = {"title": spec.title or ""}
        after = {"title": text}
        self._undo.push(
            PropertyChangedCmd(
                self.page_id,
                [(target, before, after)],
                self._props_cb(),
                prop_key="title",
                text="修改控件文本",
            )
        )
        return True

    def _cancel_inline_edit(self) -> None:
        self._inline_target = ""
        self._hide_inline_editor()

    def _hide_inline_editor(self) -> None:
        if self.inline_editor is None:
            return
        self.inline_editor.blockSignals(True)
        self.inline_editor.clear()
        self.inline_editor.blockSignals(False)
        self.inline_editor.hide()
        self._set_shortcuts_enabled(True)

    def _set_shortcuts_enabled(self, enabled: bool) -> None:
        """Toggle the canvas subtree shortcuts (kept quiet while typing in place)."""
        enabled = enabled and self._design_mode
        for act in self._shortcut_actions:
            if act.shortcutContext() == Qt.ShortcutContext.WidgetWithChildrenShortcut:
                act.setEnabled(enabled)

    @property
    def inline_target(self) -> str:
        """ID of the widget currently edited in place (``""`` when inactive)."""
        return self._inline_target

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.MouseButtonDblClick and isinstance(obj, CanvasWidgetItem):
            if self._design_mode and self.begin_inline_edit(obj.spec.id):
                return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------------ 键盘/右键
    def _install_shortcuts(self) -> None:
        bindings: tuple[tuple[Any, Any], ...] = (
            (QKeySequence.StandardKey.Copy, self.copy_selected),
            (QKeySequence.StandardKey.Cut, self.cut_selected),
            (QKeySequence.StandardKey.Paste, self.paste_clipboard),
            (QKeySequence.StandardKey.SelectAll, self.select_all),
            (QKeySequence(Qt.Key.Key_Delete), self.delete_selected),
        )
        for sequence, slot in bindings:
            act = QAction(self)
            act.setShortcut(QKeySequence(sequence))
            # Only steals the key while the canvas subtree owns focus, so line
            # edits in the inspector keep their own Ctrl+A/Ctrl+V handling.
            act.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            act.triggered.connect(lambda _checked=False, s=slot: s())
            self.addAction(act)
            self._shortcut_actions.append(act)

        # §2.3 ``FormManager.Move.*``: Ctrl+Arrow 微调 1px（带撤销），仅画布自身持焦时生效，
        # 避免抢走行编辑器的 Ctrl+Left/Right 光标按词移动。
        for sequence, dx, dy in NUDGE_SHORTCUTS:
            act = QAction(self)
            act.setShortcut(QKeySequence(sequence))
            act.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            act.triggered.connect(lambda _checked=False, x=dx, y=dy: self.nudge_selected(x, y))
            self.addAction(act)
            self._shortcut_actions.append(act)

    def _build_context_menu(self, _pos: QPoint) -> QMenu:
        """Build the ``QFormListWidget`` right-click menu (复制/剪切/粘贴/删除/全选)."""
        menu = QMenu(self)
        has_sel = bool(self.selected_ids)
        multi = len(self.selected_ids) >= 2
        spacing = len(self.selected_ids) >= 3

        act_copy = menu.addAction("复制 (Ctrl+C)")
        act_copy.setEnabled(has_sel)
        act_cut = menu.addAction("剪切 (Ctrl+X)")
        act_cut.setEnabled(has_sel)
        act_paste = menu.addAction("粘贴 (Ctrl+V)")
        act_paste.setEnabled(bool(self._clipboard))
        act_del = menu.addAction("删除 (Del)")
        act_del.setEnabled(has_sel)
        act_all = menu.addAction("全选 (Ctrl+A)")
        act_all.setEnabled(bool(self._items))

        act_copy.triggered.connect(lambda _c=False: self.copy_selected())
        act_cut.triggered.connect(lambda _c=False: self.cut_selected())
        act_paste.triggered.connect(lambda _c=False: self.paste_clipboard())
        act_del.triggered.connect(lambda _c=False: self.delete_selected())
        act_all.triggered.connect(lambda _c=False: self.select_all())

        menu.addSeparator()
        act_front = menu.addAction("置于顶层")
        act_front.setEnabled(has_sel)
        act_back = menu.addAction("置于底层")
        act_back.setEnabled(has_sel)
        act_front.triggered.connect(self.bring_to_front)
        act_back.triggered.connect(self.send_to_back)

        menu.addSeparator()
        align_menu = menu.addMenu("对齐与大小")
        for label, op in (
            ("左对齐", self.align_left),
            ("垂直居中", self.align_v_center),
            ("右对齐", self.align_right),
            ("上对齐", self.align_top),
            ("水平居中", self.align_h_center),
            ("下对齐", self.align_bottom),
            ("纵向等间隔对齐", self.distribute_v_spaced),
            ("横向等间隔对齐", self.distribute_h_spaced),
            ("相同宽度", self.same_width),
            ("相同高度", self.same_height),
            ("相同大小", self.same_geometry),
        ):
            need = spacing if op in (self.distribute_v_spaced, self.distribute_h_spaced) else multi
            action = align_menu.addAction(label)
            action.setEnabled(need)
            action.triggered.connect(lambda _c=False, fn=op: fn())
        return menu

    def _show_context_menu(self, pos: QPoint) -> None:
        if not self._design_mode:
            return
        self._build_context_menu(pos).exec(self.mapToGlobal(pos))

    def keyPressEvent(self, event) -> None:
        if not self._design_mode:
            super().keyPressEvent(event)
            return
        if self._inline_target and event.key() == Qt.Key.Key_Escape:
            self._cancel_inline_edit()
            return
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        key = event.key()
        if ctrl:
            # Shortcut actions cover real key presses; this keeps synthetic
            # events (tests / embedded hosts) working as well.
            if key == Qt.Key.Key_C:
                self.copy_selected()
                return
            if key == Qt.Key.Key_X:
                self.cut_selected()
                return
            if key == Qt.Key.Key_V:
                self.paste_clipboard()
                return
            if key == Qt.Key.Key_A:
                self.select_all()
                return
            step = GRID_SIZE if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1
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
        if key == Qt.Key.Key_Delete:
            self.delete_selected()
            return
        super().keyPressEvent(event)


#: Compatibility alias: ``main_window`` (and older call sites) import ``PageCanvas``.
PageCanvas = PageCanvasView
