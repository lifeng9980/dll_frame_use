"""Zero-Qt ``InputCommitGuard``: the operator-commit state machine of the runner canvas.

Why a separate module?
----------------------
``WsRunnerWindow`` used to keep four pieces of commit bookkeeping inline: a canvas epoch
(``_ui_generation``), a teardown flag (``_tearing_down_ui``), an "applying a programmatic
snapshot" flag (``_applying_values``) and a per-widget dirty attribute
(``widget._commit_dirty``).  Those rules are pure logic — but they were entangled with Qt
widget lifecycle, so they could only be tested through an offscreen window.

This module owns them as a plain-Python state machine with no Qt, no numpy and no runner
imports (stdlib only):

* **canvas epoch** — :meth:`begin_canvas_rebuild` / :meth:`rollback_canvas_rebuild`.  A
  commit is only valid for the epoch the widget was wired in; a failed project rebuild
  rolls the epoch back so the still-live widgets keep working.
* **teardown nesting** — :meth:`tearing_down_scope` (nesting-safe), plus
  :meth:`enter_teardown` / :meth:`exit_teardown` and :meth:`set_closing` for
  ``closeEvent`` where teardown stays active permanently.
* **programmatic-apply nesting** — :meth:`applying_values_scope` (nesting-safe).  While a
  snapshot is being mirrored into widgets, nothing may become dirty *and* no commit may
  fire: a linkage rule can disable or focus-steal a widget, making Qt emit
  ``editingFinished`` in the middle of the snapshot pass.
* **dirty keys** — :meth:`mark_user_edited` / :meth:`mark_clean` / :meth:`is_dirty` /
  :meth:`clear_dirty`, keyed by ``id(widget)`` (or any caller-supplied hashable key).
  :meth:`consume_commit` is the single decision point and removes the key *before*
  returning ``True``, so Enter plus the focus loss that follows can never double-fire.
  Callers must :meth:`mark_clean` a key when its widget is destroyed, otherwise a reused
  ``id()`` could inherit a stale pending edit.

The guard is intentionally not thread-safe: every method is called from the Qt GUI thread
(widget signals, ``set_project``, ``closeEvent``).  Background threads only emit queued
signals that are handled on that same thread.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Hashable, Iterator

__all__ = ["InputCommitGuard"]


class InputCommitGuard:
    """Track canvas generations, teardown/apply nesting and per-widget dirty state."""

    def __init__(self) -> None:
        self._ui_generation = 0
        self._tearing_down_depth = 0
        self._closing = False
        self._applying_depth = 0
        self._dirty_keys: set[Hashable] = set()

    # ---------------------------------------------------------------- state
    @property
    def ui_generation(self) -> int:
        """Current canvas widget epoch (advanced by :meth:`begin_canvas_rebuild`)."""
        return self._ui_generation

    @property
    def tearing_down(self) -> bool:
        """True while old widgets are torn down, or permanently after :meth:`set_closing`."""
        return self._closing or self._tearing_down_depth > 0

    @property
    def closing(self) -> bool:
        """True once :meth:`set_closing` marked the canvas as permanently shutting down."""
        return self._closing

    @property
    def applying_values(self) -> bool:
        """True while a programmatic snapshot is being mirrored into the canvas."""
        return self._applying_depth > 0

    @property
    def tearing_down_depth(self) -> int:
        """Current nesting depth of :meth:`tearing_down_scope` (0 when idle)."""
        return self._tearing_down_depth

    @property
    def applying_depth(self) -> int:
        """Current nesting depth of :meth:`applying_values_scope` (0 when idle)."""
        return self._applying_depth

    def dirty_keys(self) -> frozenset[Hashable]:
        """Snapshot of the keys currently marked dirty (never mutated by the caller)."""
        return frozenset(self._dirty_keys)

    # ------------------------------------------------------------ lifecycle
    def begin_canvas_rebuild(self) -> int:
        """Advance the canvas epoch and return the previous one (rollback token)."""
        previous = self._ui_generation
        self._ui_generation += 1
        return previous

    def rollback_canvas_rebuild(self, previous_generation: int) -> None:
        """Restore the epoch returned by :meth:`begin_canvas_rebuild` after a failed build.

        The live widgets of the previous canvas captured that epoch when they were wired,
        so restoring it keeps their ``on_commit`` working instead of silently disabling
        every input after a rejected ``set_project()``.
        """
        self._ui_generation = int(previous_generation)

    @contextmanager
    def tearing_down_scope(self) -> Iterator[None]:
        """Mark the canvas as being torn down for the duration of the ``with`` block."""
        self._tearing_down_depth += 1
        try:
            yield
        finally:
            self._tearing_down_depth = max(0, self._tearing_down_depth - 1)

    def enter_teardown(self) -> None:
        """Begin an explicit (non-context-manager) teardown section."""
        self._tearing_down_depth += 1

    def exit_teardown(self) -> None:
        """End an explicit teardown section; never drops below zero."""
        self._tearing_down_depth = max(0, self._tearing_down_depth - 1)

    def set_closing(self) -> None:
        """Mark the canvas as permanently shutting down (``closeEvent`` path)."""
        self._closing = True

    @contextmanager
    def applying_values_scope(self) -> Iterator[None]:
        """Suppress dirty marking while a programmatic snapshot is applied."""
        self._applying_depth += 1
        try:
            yield
        finally:
            self._applying_depth = max(0, self._applying_depth - 1)

    # ---------------------------------------------------------------- dirty
    def mark_user_edited(self, key: Hashable) -> None:
        """Record ``key`` as dirty for a genuine operator edit (never during apply/teardown)."""
        if self.applying_values or self.tearing_down:
            return
        self._dirty_keys.add(key)

    def mark_clean(self, key: Hashable) -> None:
        """Forget any pending edit for ``key`` (snapshot re-render / teardown)."""
        self._dirty_keys.discard(key)

    def is_dirty(self, key: Hashable) -> bool:
        """True when ``key`` has an operator edit that was not committed yet."""
        return key in self._dirty_keys

    def clear_dirty(self) -> None:
        """Drop every pending edit (whole-canvas reset)."""
        self._dirty_keys.clear()

    # --------------------------------------------------------------- commit
    def consume_commit(
        self,
        *,
        generation: int,
        key: Hashable,
        requires_dirty: bool,
        is_visible: bool,
        is_bound: bool,
    ) -> bool:
        """Decide whether one commit signal may dispatch a flow.

        Returns ``False`` when the canvas is tearing down, a programmatic snapshot is being
        applied (linkage can disable/focus-steal a widget and make Qt emit
        ``editingFinished``), the signal belongs to an older canvas epoch, the widget is no
        longer bound to the live canvas, its page is not visible (tab switch / window
        close), or a spin box commit arrives without a pending edit.  On success the
        pending edit is discarded **before** returning ``True``, so the same edit can never
        be committed twice.
        """
        if self.tearing_down or generation != self._ui_generation:
            return False
        if self.applying_values:
            # A programmatic snapshot may disable/focus-steal a widget (``props.linkage``),
            # and Qt then emits ``editingFinished``.  That is never an operator commit.
            return False
        if not is_bound or not is_visible:
            return False
        if requires_dirty and key not in self._dirty_keys:
            return False
        self._dirty_keys.discard(key)
        return True
