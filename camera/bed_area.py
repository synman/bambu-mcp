"""camera/bed_area.py: which failure-detector boxes lie on or above the build plate.

The area is the plate and the space above it up to the nozzle, over every bed height, in the lens fit's own picture
pixels. A box is left out only when it is clear of that area by more than MARGIN_PX; every doubt keeps the box.
"""

from __future__ import annotations

import functools
import math
import numbers

from camera import plate_view

# the lens fit misses the plate's edge by up to 54 px at one corner, so the area grows by more than that
MARGIN_PX = 60.0
# width, depth and travel height in mm
PLATES: dict[str, tuple[float, float, float]] = {"Bambu Lab H2D": (350.0, 320.0, 325.0)}
SIDE_STEP_MM = 10.0     # the lens bends straight lines, so each side of the plate is walked in steps this short
HEIGHT_STEP_MM = 25.0   # the bed heights sampled between the plate and the travel height


def _finite(n) -> bool:
    return isinstance(n, numbers.Real) and math.isfinite(n)


def _turn(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    """Positive when o, a, b turn counter-clockwise."""
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The counter-clockwise convex hull, by Andrew's monotone chain."""
    pts = sorted(set(points))

    def chain(seq) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for p in seq:
            while len(out) >= 2 and _turn(out[-2], out[-1], p) <= 0:
                out.pop()
            out.append(p)
        return out

    return chain(pts)[:-1] + chain(reversed(pts))[:-1]


def _segment_distance(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _edge_pixels(view: plate_view.View, width: float, depth: float, height: float) -> list[tuple[float, float]]:
    """The picture pixels of the plate's edge, with the bed at this height.

    The space above the plate at this height projects onto these same pixels (up minus gap is zero there), so it adds
    no point of its own.
    """
    corners = ((0.0, 0.0), (width, 0.0), (width, depth), (0.0, depth))
    pts = []
    for (ax, ay), (bx, by) in zip(corners, (*corners[1:], corners[0])):
        steps = max(1, math.ceil(math.hypot(bx - ax, by - ay) / SIDE_STEP_MM))
        for i in range(steps):
            x = ax + (bx - ax) * i / steps
            y = ay + (by - ay) * i / steps
            pts.append(view.project(x, y, 0.0, height))
    return pts


@functools.lru_cache(maxsize=16)
def _outline(model: str) -> tuple[tuple[float, float], ...]:
    """The hull of the plate edge over every sampled bed height, from the plate up to the travel height."""
    view = plate_view.view(model)
    width, depth, travel = PLATES[model]
    heights = [float(h) for h in range(0, int(travel), int(HEIGHT_STEP_MM))] + [travel]
    pts = [p for h in heights for p in _edge_pixels(view, width, depth, h)]
    return tuple(_convex_hull(pts))


def area(model: str | None) -> list[tuple[float, float]] | None:
    """The outline of the plate and the space above it, in the picture pixels of the model's lens fit."""
    if model not in PLATES or plate_view.view(model) is None:
        return None
    return list(_outline(model))


def on_bed(cx: float, cy: float, model: str | None, frame: tuple[int, int]) -> bool:
    """True when a box centred at (cx, cy) in a frame of the given size is on or above the plate, or in doubt."""
    outline = area(model)
    if outline is None:
        return True
    if not (_finite(cx) and _finite(cy)) or not isinstance(frame, (tuple, list)) or len(frame) != 2:
        return True
    fw, fh = frame
    if not all(_finite(n) and n > 0 for n in (fw, fh)):
        return True
    width, height = plate_view.view(model).picture
    if abs((fw / fh) / (width / height) - 1.0) > 0.01:
        return True
    u, v = cx * width / fw, cy * height / fh
    edges = [(outline[i], outline[(i + 1) % len(outline)]) for i in range(len(outline))]
    if all(_turn(a, b, (u, v)) >= 0 for a, b in edges):
        return True
    return min(_segment_distance((u, v), a, b) for a, b in edges) <= MARGIN_PX
