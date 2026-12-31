"""camera/plate_view.py: what the chamber camera of each printer model sees of the build plate.

For a plate point it gives the picture pixel where the point lands and how many pixels a millimetre gets there.
One lens fit per printer model, measured from stills of that model. Plate millimetres are the slicer's: x to the
right, y to the back, seen from the front door. The lens is an equidistant fisheye with two radial terms.
"""

from __future__ import annotations

import dataclasses
import functools
import math

import numpy as np

EDGE_MM = 5.0               # a tile keeps this far inside the area it is placed in
GAP_MM = 2.0                # two placed tiles keep this far apart
STEP_MM = 2.0               # the grid the placement searches
FRAME_PX = 10.0             # a plate point this near the picture edge does not count as shown
RESOLVES_PX = 2.0           # with fewer pixels than this per printed line, the picture cannot show the lines at all


def _inside(u: float, v: float, outline) -> bool:
    """True when the pixel lies inside the outline (even-odd rule)."""
    hit = False
    for (u0, v0), (u1, v1) in zip(outline, (*outline[1:], outline[0])):
        if (v0 > v) != (v1 > v) and u < u0 + (v - v0) * (u1 - u0) / (v1 - v0):
            hit = not hit
    return hit


def _rot(rv: tuple[float, float, float]) -> np.ndarray:
    """The rotation matrix of a rotation vector (Rodrigues)."""
    v = np.asarray(rv, float)
    th = float(np.linalg.norm(v))
    if th < 1e-12:
        return np.eye(3)
    k = v / th
    cross = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(th) * cross + (1 - math.cos(th)) * cross @ cross


@dataclasses.dataclass(frozen=True)
class View:
    """One camera fit: the lens pose, the lens terms and the picture, with the rules for where a tile may go."""

    rv: tuple[float, float, float]      # rotation vector, plate frame to camera frame
    t: tuple[float, float, float]       # translation, mm
    f: float                            # focal length, pixels per radian
    k1: float                           # first radial term
    k2: float                           # second radial term
    cx: float                           # picture centre, pixels
    cy: float
    picture: tuple[int, int]            # picture size, pixels
    gap0: float                         # bed Z the fit was made at, mm from the nozzle plane
    near_mm: float                      # nothing nearer than this to the lens is proven sharp
    margin_px: float                    # a tile's corners keep this far from the picture edge
    avoid: tuple[tuple[float, float, float, float], ...] = ()   # plate rectangles (x0, y0, x1, y1) to keep clear of
    hides: tuple[tuple[tuple[float, float], ...], ...] = ()     # picture outlines of things fixed before the lens
    end_base: float = 98.0              # the stock end g-code leaves the bed at end_base + height / 2

    @functools.cached_property
    def _pose(self) -> tuple[np.ndarray, np.ndarray]:
        return _rot(self.rv), np.asarray(self.t, float)

    def _gap(self, gap: float | None) -> float:
        return self.gap0 if gap is None else gap

    def project(self, x: float, y: float, up: float = 0.0, gap: float | None = None) -> tuple[float, float]:
        """The picture pixel (u, v) of a point up mm above the plate at plate (x, y)."""
        rot, shift = self._pose
        p = rot @ np.array([x, y, up + (self.gap0 - self._gap(gap))], float) + shift
        r = math.hypot(p[0], p[1])
        th = math.atan2(r, p[2])
        rd = self.f * th * (1 + self.k1 * th**2 + self.k2 * th**4)
        s = rd / r if r > 1e-9 else 0.0
        return float(self.cx + s * p[0]), float(self.cy + s * p[1])

    def _jac(self, x: float, y: float, up: float, gap: float | None, e: float = 0.05) -> np.ndarray:
        """The pixel change per plate millimetre, a 2 x 2 matrix by central differences."""
        a = (np.array(self.project(x + e, y, up, gap)) - np.array(self.project(x - e, y, up, gap))) / (2 * e)
        b = (np.array(self.project(x, y + e, up, gap)) - np.array(self.project(x, y - e, up, gap))) / (2 * e)
        return np.c_[a, b]

    def scale(self, x: float, y: float, up: float = 0.0, gap: float | None = None) -> tuple[float, float, float]:
        """(best, worst, angle): pixels per mm along the best and the worst direction, and the plate angle seen best."""
        _, s, vt = np.linalg.svd(self._jac(x, y, up, gap))
        return float(s[0]), float(s[1]), math.degrees(math.atan2(vt[0][1], vt[0][0])) % 180

    def line_px(self, x: float, y: float, line_mm: float, angle_deg: float, up: float = 0.0,
                gap: float | None = None) -> float:
        """Pixels between neighbouring lines that run at angle_deg on the plate and are line_mm apart."""
        a = math.radians(angle_deg)
        across = np.array([-math.sin(a), math.cos(a)])
        return float(np.linalg.norm(self._jac(x, y, up, gap) @ across) * line_mm)

    def distance(self, x: float, y: float, up: float = 0.0, gap: float | None = None) -> float:
        """Millimetres from the lens to a plate point up mm above the plate."""
        rot, shift = self._pose
        return float(np.linalg.norm(rot @ np.array([x, y, up + (self.gap0 - self._gap(gap))], float) + shift))

    def end_gap(self, height_mm: float) -> float:
        """The bed Z where the stock end g-code leaves the bed after a print of height_mm."""
        return self.end_base + height_mm / 2

    def seen(self, points, up: float = 0.0, gap: float | None = None) -> bool:
        """True when every plate point lands inside the picture, clear of its edges, and is far enough from the lens."""
        width, height = self.picture
        for x, y in points:
            u, v = self.project(x, y, up, gap)
            if not (self.margin_px <= u <= width - self.margin_px and self.margin_px <= v <= height - self.margin_px):
                return False
            if self.distance(x, y, up, gap) < self.near_mm:
                return False
        return True

    def shows(self, x: float, y: float, gap: float | None = None) -> bool:
        """True when a plate point lands in the picture and nothing fixed before the lens covers it."""
        u, v = self.project(x, y, 0.0, gap)
        width, height = self.picture
        return (FRAME_PX <= u <= width - FRAME_PX and FRAME_PX <= v <= height - FRAME_PX
                and not any(_inside(u, v, outline) for outline in self.hides))

    def box(self, corners, up: float = 0.0, gap: float | None = None) -> list[list[float]]:
        """The picture pixel [u, v] of each plate corner, in order, to one decimal."""
        return [[round(u, 1), round(v, 1)] for u, v in (self.project(x, y, up, gap) for x, y in corners)]

    def place(self, sizes, area, height_mm: float, line_mm: float, angle_deg: float = 45.0,
              gap: float | None = None) -> list[tuple[float, float]] | None:
        """Centres for rectangles (width, depth) in priority order, where the camera sees their lines best.

        area is (x0, y0, x1, y1), the plate region to use. Returns None when the rectangles do not fit.
        """
        gap = self.end_gap(height_mm) if gap is None else gap
        x0, y0, x1, y1 = area
        grid = [(x0 + i * STEP_MM, y0 + j * STEP_MM)
                for i in range(int((x1 - x0) / STEP_MM + 1e-9) + 1)
                for j in range(int((y1 - y0) / STEP_MM + 1e-9) + 1)]
        scored = sorted(((self.line_px(x, y, line_mm, angle_deg, height_mm, gap), x, y) for x, y in grid),
                        key=lambda c: (-round(c[0], 6), c[1], c[2]))
        placed: list[tuple[float, float, float, float]] = []
        for w, d in sizes:
            spot = next((c for c in scored if self._fits(c[1], c[2], w, d, area, placed, height_mm, gap)), None)
            if spot is None:
                return None
            placed.append((spot[1], spot[2], w, d))
        return [(x, y) for x, y, _, _ in placed]

    def _fits(self, x: float, y: float, w: float, d: float, area, placed, height_mm: float, gap: float) -> bool:
        """True when a rectangle centred at (x, y) sits inside the area, clear of the avoid zones and the placed ones."""
        ax0, ay0, ax1, ay1 = area
        if not (ax0 + EDGE_MM + w / 2 <= x <= ax1 - EDGE_MM - w / 2
                and ay0 + EDGE_MM + d / 2 <= y <= ay1 - EDGE_MM - d / 2):
            return False
        for rx0, ry0, rx1, ry1 in self.avoid:
            if x - w / 2 <= rx1 and x + w / 2 >= rx0 and y - d / 2 <= ry1 and y + d / 2 >= ry0:
                return False
        for ox, oy, ow, od in placed:
            if abs(x - ox) < (w + ow) / 2 + GAP_MM and abs(y - oy) < (d + od) / 2 + GAP_MM:
                return False
        corners = [(x - w / 2, y - d / 2), (x + w / 2, y - d / 2), (x + w / 2, y + d / 2), (x - w / 2, y + d / 2)]
        return self.seen(corners, height_mm, gap)


# The H2D fit: stills of one printer on 2026-12-24. Tile edges came out at 0.5 px, empty plate edges at 1.1 px,
# and plate edges at another bed height at 1.9 px median error.
VIEWS: dict[str, View] = {
    "Bambu Lab H2D": View(
        rv=(1.7741928491216337, -0.7099313005794581, 0.532710566565719),
        t=(29.72910157934128, 117.3618713296293, 65.48946340984726),
        f=1069.3890583927682,
        k1=-0.10330584735156484,
        k2=-0.011465903948865912,
        cx=699.2803381246608,
        cy=560.4621956002013,
        picture=(1680, 1080),
        gap0=99.05,
        near_mm=180.0,
        margin_px=24,
        # A blurred thing close to the lens, outlined on a still of 2026-12-29 and grown by about 14 px.
        hides=(((0, 516), (33, 546), (92, 648), (138, 713), (157, 781), (172, 847), (189, 901), (214, 962), (236, 1025),
                (252, 1080), (0, 1080)),),
        avoid=(),                       # no glare band measured yet
        end_base=98.0,
    ),
}


# Which way the picture faces, for a camera that does not look in from the front door and has no fit. On the A1 the
# bed slides across the picture: pushed to the back of the printer it stands on the right.
FACING = {
    "Bambu Lab A1": "The camera looks across the printer from the side: the left of the picture is the front of the "
                    "bed and the right is the back.",
}


def view(model: str | None) -> View | None:
    """The lens fit for a printer model name, or None when there is none."""
    return VIEWS.get(model) if model else None
