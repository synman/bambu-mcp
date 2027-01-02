"""Answers whether a marked spot in a print photo is real, from a first look and a last look at its marks.

Pure: no clock, file, network or log. Times come in as numbers. Each row is already checked:
{"mark": "seen" | "clear" | "hidden", "spot": [x, y] | None, "anchor": [x, y] | None}.
"""
from __future__ import annotations

from statistics import median

FULL_WIDTH = 1920.0
FIT_PX = 30.0
SPREAD_PX = 100.0
WAIT_S = 300.0
LATE_S = 180.0


def counts(rows: list[dict]) -> tuple[int, int]:
    seen = sum(1 for r in rows if r["mark"] == "seen")
    clear = sum(1 for r in rows if r["mark"] == "clear")
    return seen, clear


def _scale(width: float) -> float:
    return width / FULL_WIDTH


def _both(rows: list[dict]) -> list[dict]:
    """The seen rows that have both points."""
    return [r for r in rows if r["mark"] == "seen" and r["anchor"] is not None and r["spot"] is not None]


def _pairs(rows: list[dict]) -> list[tuple[float, float]]:
    """(anchor x, spot x) of each seen row that has both points."""
    return [(r["anchor"][0], r["spot"][0]) for r in _both(rows)]


def fit_line(rows: list[dict], width: float) -> tuple[float, float] | None:
    spread = SPREAD_PX * _scale(width)
    pairs = _pairs(rows)
    if len(pairs) < 4:
        return None
    xs = sorted(x for x, _ in pairs)
    if xs[-2] - xs[1] < spread:
        return None
    slopes = [
        (b[1] - a[1]) / (b[0] - a[0])
        for i, a in enumerate(pairs)
        for b in pairs[i + 1:]
        if abs(b[0] - a[0]) >= spread
    ]
    slope = median(slopes)
    height = median(y - slope * x for x, y in pairs)
    return slope, height


def misses(rows: list[dict], line: tuple[float, float]) -> list[float]:
    slope, height = line
    return [abs(y - (slope * x + height)) for x, y in _pairs(rows)]


def _drops(rows: list[dict]) -> list[float]:
    """spot y - anchor y of each seen row that has both points, in the order of _pairs."""
    return [r["spot"][1] - r["anchor"][1] for r in _both(rows)]


def _fit_count(rows: list[dict], line: tuple[float, float], width: float,
               drop_ref: float | None = None) -> tuple[int, int]:
    """(pairs, pairs that fit). A pair fits when it misses the line by FIT_PX or less and, when drop_ref
    is given, its spot y - anchor y lies within FIT_PX of drop_ref."""
    limit = FIT_PX * _scale(width)
    dist = misses(rows, line)
    if drop_ref is None:
        return len(dist), sum(1 for d in dist if d <= limit)
    fits = [d <= limit and abs(dy - drop_ref) <= limit for d, dy in zip(dist, _drops(rows))]
    return len(dist), sum(fits)


def first_look(rows: list[dict], width: float) -> tuple[str | None, str]:
    seen, clear = counts(rows)
    usable = seen + clear
    if usable < 6:
        return "could_not_tell", "too_few_frames"
    if 3 * seen < 2 * usable:
        return "not_confirmed", "not_there"
    line = fit_line(rows, width)
    if line is None:
        return "could_not_tell", "nothing_moved"
    slope = line[0]
    if slope < 0.3:
        return "not_confirmed", "stays_in_the_picture"
    n, fit = _fit_count(rows, line, width)
    if slope < 0.5 or slope > 2 or 5 * fit < 4 * n:
        return "could_not_tell", "unclear_motion"
    return None, "look_again"


def last_look(rows: list[dict], first_rows: list[dict], width: float, wait_s: float, late_s: float) -> tuple[str, str]:
    _, reason = first_look(first_rows, width)
    if reason != "look_again":
        raise ValueError(f"first look answered {reason}; a last look needs look_again")
    if wait_s < WAIT_S:
        return "could_not_tell", "too_soon"
    if late_s > LATE_S:
        return "could_not_tell", "stale"
    seen, clear = counts(rows)
    usable = seen + clear
    if usable < 2:
        return "could_not_tell", "too_few_frames"
    if 2 * clear >= usable:
        return "not_confirmed", "gone"
    if clear:
        return "could_not_tell", "mixed"
    n, fit = _fit_count(rows, fit_line(first_rows, width), width, median(_drops(first_rows)))
    if n < 2:
        return "could_not_tell", "no_anchor"
    if fit < min(n, 3):
        return "could_not_tell", "another_place"
    return "confirmed", "still_there"
