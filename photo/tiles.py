"""Judge flow calibration tiles from one photo. A fingertip outranks every number here."""

from __future__ import annotations

from photo import standard as std

CLOSED_WITHIN = 2.5  # a narrow photo cannot rank tiles whose roughness is within this factor of the lowest
CLOSED_UNDER = 0.006  # nor any tile smoother than this: a chamber camera reads closed tiles at 0.001 to 0.0057


def labels_ok(tiles):
    if not isinstance(tiles, dict) or len(tiles) < 2:
        raise ValueError("give two or more tiles from the same photo, as {label: box}")
    try:
        values = [float(k) for k in tiles]
    except (TypeError, ValueError):
        raise ValueError("each label is the digit on the tile's tab, such as \"-5\", \"0\" or \"10\"") from None
    if len(set(values)) != len(values):
        raise ValueError("two tiles carry the same label")
    if not all(-50 <= v <= 50 for v in values):
        raise ValueError("a label is a flow change in percent, from -50 to 50")
    return dict(sorted(tiles.items(), key=lambda kv: float(kv[0])))


def analyse(img, tiles, nozzle_mm):
    """Grade the photo, then score what it can show. Returns (result, measures, quads)."""
    if not 0.1 <= nozzle_mm <= 1.2:
        raise ValueError("nozzle_mm is the nozzle diameter in mm, such as 0.4")
    tiles = labels_ok(tiles)
    quads = {k: std.corners(k, b, img.size) for k, b in tiles.items()}
    seen = {k: std.measure(img, q, nozzle_mm * std.LINE_PER_NOZZLE) for k, q in quads.items()}
    level, checks = std.grade(seen)
    faults = {k: f for k, m in seen.items() if (f := std.tile_fault(m))}
    result = {"grade": level, "checks": checks, "left_out": faults, "measure": None,
              "tiles": {k: {"brightness": round(m["median"], 3), "clipped": round(m["clipped"], 3),
                            "line_px": round(m["line_px"], 1)} for k, m in seen.items()},
              "leads": None, "none_closed": False, "trend": None, "test_next": None, "cannot_separate": [], "more_open": [], "warnings": []}
    if level == "refused":
        return result, seen, quads
    usable = {k: m for k, m in seen.items() if k not in faults}
    by = "dark" if level == "full" else "rough"
    low = min(usable, key=lambda k: usable[k][by])
    best = usable[low]

    def close(m):
        if level == "narrow":
            return m["rough"] <= max(CLOSED_WITHIN * best["rough"], CLOSED_UNDER)
        return m["dark"] - best["dark"] <= max(m["noise"]["dark"], best["noise"]["dark"])

    tied = [k for k, m in usable.items() if close(m)]
    result.update(measure={"dark": "dark share", "rough": "roughness"}[by], cannot_separate=tied,
                  more_open=[k for k in usable if k not in tied], leads=low if level == "full" and len(tied) == 1 else None)
    for k, m in usable.items():
        result["tiles"][k].update(score=round(m[by], 4), noise=round(m["noise"][by], 4))
    if level == "full" and best["dark"] > std.CLOSED_DARK:
        # Ranking open tiles against each other names the least open one, which is not a closed one.
        rho, way = trend(usable, by)
        result.update(none_closed=True, leads=None, trend=rho, test_next=way)
        where = (f"The tiles close as flow goes {'up' if way == 'higher' else 'down'} (rank correlation {rho:+.2f}), so test {way} than "
                 f"{max(usable, key=float) if way == 'higher' else min(usable, key=float)}" if way else
                 "This photo does not show which way: have the most and least filled tile found by eye, and test past the more filled end")
        result["warnings"].append(f"no tile is closed: even {low} has {best['dark'] * 100:.0f}% of its face in open seams, so the "
                                  f"right flow is outside this range. {where}")
    if len(tied) == len(usable):
        result["warnings"].append("this photo cannot tell these tiles apart: only a fingertip can pick")
    if faults:
        result["warnings"].append(f"tile {', '.join(faults)} could not be scored, so this photo did not test {'it' if len(faults) == 1 else 'them'}")
    if result["leads"] is not None and float(low) == max(float(k) for k in usable):
        result["warnings"].append(f"{low} is the highest flow in this photo, so a higher one was not tested")
    result["warnings"].append("too much flow can look just as closed: only a fingertip finds the ridges")
    return result, seen, quads


def trend(usable, by):
    """(rank correlation of score with flow, 'higher', 'lower' or None). 'higher' means the tiles close as flow rises."""
    keys = sorted(usable, key=float)
    if len(keys) < std.TREND_TILES:
        return None, None
    order = sorted(keys, key=lambda k: usable[k][by])
    n = len(keys)
    rho = 1 - 6 * sum((i - order.index(k)) ** 2 for i, k in enumerate(keys)) / (n * (n * n - 1))
    return round(rho, 2), "higher" if rho <= -std.TREND else "lower" if rho >= std.TREND else None


def new_ratio(old, pick):
    """Studio's rule: the digit is a percent change on the ratio the test was printed with."""
    if not 0.5 <= old <= 1.5:
        raise ValueError("old_ratio is the flow ratio in the filament preset, such as 0.98")
    return round(old * (100 + float(pick)) / 100, 3)
