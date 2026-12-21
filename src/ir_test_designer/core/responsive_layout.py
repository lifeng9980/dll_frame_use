"""Pure-Python responsive page geometry projection (zero Qt dependency).

Scales absolute designer widget coordinates monotonically when a Runner or Preview
viewport expands past its logical page blueprint, while keeping 1:1 blueprint coordinates
at default WS-1000 window dimensions.
"""
from __future__ import annotations

from collections.abc import Sequence

from ir_test_designer.core.project import WidgetSpec

__all__ = [
    "FLEX_WIDGET_KINDS",
    "HORIZONTAL_SNAP_PX",
    "VERTICAL_SNAP_PX",
    "compute_page_base_size",
    "compute_responsive_geometries",
]

FLEX_WIDGET_KINDS: frozenset[str] = frozenset(
    {"plot2d", "plot1d", "histogram", "table", "log"}
)
HORIZONTAL_SNAP_PX = 24
VERTICAL_SNAP_PX = 16
NON_FLEX_WEIGHT_FACTOR = 0.12
GROUP_HEADER_MAX_PX = 22


def _abs_origin(
    spec: WidgetSpec,
    by_id: dict[str, WidgetSpec],
    seen: frozenset[str] = frozenset(),
) -> tuple[int, int]:
    pid = spec.parent_id
    if not pid or pid in seen or pid not in by_id:
        return int(spec.x), int(spec.y)
    parent = by_id[pid]
    if parent.kind != "group_box":
        return int(spec.x), int(spec.y)
    px, py = _abs_origin(parent, by_id, seen | {spec.id})
    return px + int(spec.x), py + int(spec.y)


def compute_page_base_size(
    widgets: Sequence[WidgetSpec],
    *,
    min_width: int = 960,
    min_height: int = 600,
    pad_x: int = 12,
    pad_y: int = 12,
) -> tuple[int, int]:
    """Compute logical ``(base_width, base_height)`` across top-level and nested widgets."""
    by_id = {w.id: w for w in widgets}
    max_right = 0
    max_bottom = 0
    for w in widgets:
        ax, ay = _abs_origin(w, by_id)
        max_right = max(max_right, ax + int(w.w))
        max_bottom = max(max_bottom, ay + int(w.h))
    return max(min_width, max_right + pad_x), max(min_height, max_bottom + pad_y)


def compute_responsive_geometries(
    widgets: Sequence[WidgetSpec],
    *,
    base_width: int,
    base_height: int,
    target_width: int,
    target_height: int,
) -> dict[str, tuple[int, int, int, int]]:
    """Map ``widget.id -> (x, y, w, h)`` monotonically for ``(target_width, target_height)``.

    * Within ``base_width + HORIZONTAL_SNAP_PX`` and ``base_height + VERTICAL_SNAP_PX``,
      every widget stays at its exact ``(spec.x, spec.y, spec.w, spec.h)`` blueprint rect.
    * Beyond the snap band, horizontal coordinates stretch proportionally and vertical extra
      height is distributed piecewise-monotonically across intervals, favoring data-display
      widgets (``plot2d``, ``plot1d``, ``histogram``, ``table``, ``log``) while keeping
      controls compact and overlap-free.
    """
    bw = max(1, int(base_width))
    bh = max(1, int(base_height))
    tw = max(bw, int(target_width))
    th = max(bh, int(target_height))

    containers = {w.id: w for w in widgets if w.kind == "group_box"}
    top_widgets: list[WidgetSpec] = []
    children_by_parent: dict[str, list[WidgetSpec]] = {}
    for w in widgets:
        if w.parent_id and w.parent_id in containers:
            children_by_parent.setdefault(w.parent_id, []).append(w)
        else:
            top_widgets.append(w)

    sx = 1.0 if (tw - bw) <= HORIZONTAL_SNAP_PX else (tw / bw)
    stretch_y = (th - bh) > VERTICAL_SNAP_PX

    knot_map: dict[int, float] = {}
    if stretch_y and top_widgets:
        flex_parents = {
            pid
            for pid, kids in children_by_parent.items()
            if any(k.kind in FLEX_WIDGET_KINDS for k in kids)
        }
        flex_top = [
            w
            for w in top_widgets
            if w.kind in FLEX_WIDGET_KINDS
            or w.id in flex_parents
            or (w.kind == "group_box" and w.h >= 220)
        ]
        knot_set = {0, bh}
        for w in top_widgets:
            y0 = max(0, min(bh, int(w.y)))
            y1 = max(0, min(bh, int(w.y + w.h)))
            knot_set.add(y0)
            knot_set.add(y1)
        knots = sorted(knot_set)
        intervals = [(knots[i], knots[i + 1]) for i in range(len(knots) - 1)]

        has_flex_interval = False
        weights: list[float] = []
        for y0, y1 in intervals:
            dy = float(y1 - y0)
            if any(fw.y <= y0 and (fw.y + fw.h) >= y1 for fw in flex_top):
                weights.append(dy)
                has_flex_interval = True
            else:
                weights.append(NON_FLEX_WEIGHT_FACTOR * dy)

        if not has_flex_interval:
            max_bottom = max((min(bh, int(w.y + w.h)) for w in top_widgets), default=bh)
            weights = [
                float(y1 - y0) if y1 <= max_bottom else 0.15 * float(y1 - y0)
                for y0, y1 in intervals
            ]

        total_weight = sum(weights) or 1.0
        extra_h = float(th - bh)
        acc = 0.0
        knot_map[knots[0]] = 0.0
        for (y0, y1), wt in zip(intervals, weights):
            acc += float(y1 - y0) + extra_h * (wt / total_weight)
            knot_map[y1] = acc

    result: dict[str, tuple[int, int, int, int]] = {}
    for w in top_widgets:
        if sx == 1.0:
            nx, nw = int(w.x), int(w.w)
        else:
            nx = round(w.x * sx)
            nw = max(1, round((w.x + w.w) * sx) - nx)

        if not stretch_y or not knot_map:
            ny, nh = int(w.y), int(w.h)
        else:
            ky0 = max(0, min(bh, int(w.y)))
            ky1 = max(0, min(bh, int(w.y + w.h)))
            ny = round(knot_map[ky0])
            nh = max(1, round(knot_map[ky1]) - ny)
        result[w.id] = (nx, ny, nw, nh)

    for pid, kids in children_by_parent.items():
        parent_spec = containers[pid]
        pw0 = max(1, int(parent_spec.w))
        ph0 = max(1, int(parent_spec.h))
        _, _, pw1, ph1 = result.get(pid, (parent_spec.x, parent_spec.y, pw0, ph0))
        if pw1 == pw0 and ph1 == ph0:
            for child in kids:
                result[child.id] = (int(child.x), int(child.y), int(child.w), int(child.h))
            continue
        csx = pw1 / pw0
        header_h = min(GROUP_HEADER_MAX_PX, ph0 // 2)
        denom_h = max(1, ph0 - header_h)
        avail_h = max(1, ph1 - header_h)

        def _map_local_y(ly: int) -> float:
            if ly <= header_h:
                return float(ly)
            return float(header_h) + (float(ly - header_h) * avail_h / denom_h)

        for child in kids:
            cnx = round(child.x * csx)
            cnw = max(1, round((child.x + child.w) * csx) - cnx)
            cny = round(_map_local_y(int(child.y)))
            cnh = max(1, round(_map_local_y(int(child.y + child.h))) - cny)
            result[child.id] = (cnx, cny, cnw, cnh)

    return result
