"""Alignment guide line and grid-snap calculation for PageCanvas."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import QRect


@dataclass(frozen=True)
class GuideLine:
    """Single vertical or horizontal alignment guide segment."""

    orientation: Literal["vertical", "horizontal"]
    pos: int
    start: int
    end: int


@dataclass(frozen=True)
class SnapResult:
    """Computed snap delta and visual guide lines."""

    dx: int
    dy: int
    guides: tuple[GuideLine, ...]


def _snap_grid(val: int, step: int) -> int:
    if step <= 1:
        return val
    return round(val / step) * step


def compute_snap(
    moving_rect: QRect,
    peer_rects: list[QRect],
    *,
    grid_step: int = 8,
    threshold: int = 6,
    disable_snap: bool = False,
) -> SnapResult:
    """Compute X/Y snap delta against peer edges/centers (6px) with grid fallback (8px)."""
    if disable_snap:
        return SnapResult(0, 0, ())

    m_x = (moving_rect.left(), moving_rect.center().x(), moving_rect.right())
    m_y = (moving_rect.top(), moving_rect.center().y(), moving_rect.bottom())

    best_dx: int | None = None
    best_x_dist = threshold + 1
    best_x_target = 0
    best_x_peers: list[QRect] = []

    best_dy: int | None = None
    best_y_dist = threshold + 1
    best_y_target = 0
    best_y_peers: list[QRect] = []

    for p in peer_rects:
        p_x = (p.left(), p.center().x(), p.right())
        for mx in m_x:
            for px in p_x:
                d = px - mx
                ad = abs(d)
                if ad <= threshold:
                    if ad < best_x_dist:
                        best_x_dist = ad
                        best_dx = d
                        best_x_target = px
                        best_x_peers = [p]
                    elif ad == best_x_dist and px == best_x_target:
                        best_x_peers.append(p)

        p_y = (p.top(), p.center().y(), p.bottom())
        for my in m_y:
            for py in p_y:
                d = py - my
                ad = abs(d)
                if ad <= threshold:
                    if ad < best_y_dist:
                        best_y_dist = ad
                        best_dy = d
                        best_y_target = py
                        best_y_peers = [p]
                    elif ad == best_y_dist and py == best_y_target:
                        best_y_peers.append(p)

    guides: list[GuideLine] = []
    if best_dx is None:
        snapped_x = _snap_grid(moving_rect.x(), grid_step)
        dx = snapped_x - moving_rect.x()
    else:
        dx = best_dx
        ys = [moving_rect.top(), moving_rect.bottom()] + [v for p in best_x_peers for v in (p.top(), p.bottom())]
        guides.append(GuideLine("vertical", best_x_target, min(ys), max(ys)))

    if best_dy is None:
        snapped_y = _snap_grid(moving_rect.y(), grid_step)
        dy = snapped_y - moving_rect.y()
    else:
        dy = best_dy
        xs = [moving_rect.left(), moving_rect.right()] + [v for p in best_y_peers for v in (p.left(), p.right())]
        guides.append(GuideLine("horizontal", best_y_target, min(xs), max(xs)))

    return SnapResult(dx=dx, dy=dy, guides=tuple(guides))
