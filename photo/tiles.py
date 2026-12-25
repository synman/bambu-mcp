"""Judge flow calibration tiles from one photo. A fingertip outranks every number here."""

from __future__ import annotations

import copy
import statistics

from photo import standard as std

CLOSED_WITHIN = 2.5  # a narrow photo cannot rank tiles whose roughness is within this factor of the lowest
CLOSED_UNDER = 0.006  # nor any tile smoother than this: a chamber camera reads closed tiles at 0.001 to 0.0057
# the two warnings that speak for one photo's own verdict: consensus() says them again only when every burst agrees
NO_TILE_CLOSED = "no tile is closed"
HIGHEST_FLOW = "is the highest flow in this photo"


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


def analyse(img, tiles, nozzle_mm, line_mm=0.0, strict=1.0):
    """Grade the photo, then score what it can show. Returns (result, measures, quads).

    line_mm is the real width of one printed top line (0 for the nozzle's usual one). strict widens the
    narrow rule's closed band by that factor, so a noisy light can only name a tile that stands further out.
    """
    if not 0.1 <= nozzle_mm <= 1.2:
        raise ValueError("nozzle_mm is the nozzle diameter in mm, such as 0.4")
    if line_mm != 0 and not 0.1 <= line_mm <= 2.0:
        raise ValueError("line_mm is the width of one printed top line in mm, 0.1 to 2, or 0 for the nozzle's usual one")
    if strict < 1.0:
        raise ValueError("strict is 1 or more")
    line = line_mm or nozzle_mm * std.LINE_PER_NOZZLE
    tiles = labels_ok(tiles)
    quads = {k: std.corners(k, b, img.size) for k, b in tiles.items()}
    seen = {k: std.measure(img, q, line) for k, q in quads.items()}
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
            return m["rough"] <= max(CLOSED_WITHIN * strict * best["rough"], CLOSED_UNDER * strict)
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
        result["warnings"].append(f"{NO_TILE_CLOSED}: even {low} has {best['dark'] * 100:.0f}% of its face in open seams, so the "
                                  f"right flow is outside this range. {where}")
    if len(tied) == len(usable):
        result["warnings"].append("this photo cannot tell these tiles apart: only a fingertip can pick")
    if faults:
        result["warnings"].append(f"tile {', '.join(faults)} could not be scored, so this photo did not test {'it' if len(faults) == 1 else 'them'}")
    if result["leads"] is not None and float(low) == max(float(k) for k in usable):
        result["warnings"].append(f"{low} {HIGHEST_FLOW}, so a higher one was not tested")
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


def consensus(results):
    """One result from several bursts of the same view: only what holds in every one of them stands."""
    if not results:
        raise ValueError("no result to combine")
    n = len(results)
    stamp = {"photos": n, "flipped": []}
    if n == 1:
        return copy.deepcopy(results[0]) | {"repeats": stamp}
    refused = [r for r in results if r["grade"] == "refused"]
    if refused:
        return copy.deepcopy(refused[0]) | {"repeats": stamp}
    mixed = len({r["grade"] for r in results}) > 1
    out = copy.deepcopy(next(r for r in results if r["grade"] == "narrow") if mixed else results[0])
    scored = [k for k in out["tiles"] if all("score" in r["tiles"].get(k, {}) for r in results)]
    for k in scored if not mixed else ():  # a full and a narrow burst score by different measures
        scores = [r["tiles"][k]["score"] for r in results]
        out["tiles"][k].update(score=round(statistics.median(scores), 4),
                               noise=round(max(r["tiles"][k]["noise"] for r in results), 4),
                               spread=round(max(scores) - min(scores), 4))
    left_out = {}
    for r in results:
        for k, why in r["left_out"].items():
            left_out.setdefault(k, why)
    in_all = [k for k in results[0]["more_open"] if all(k in r["more_open"] for r in results)]
    union = {k for r in results for k in r["more_open"]}
    flipped = sorted(union - set(in_all), key=float)
    leads = results[0]["leads"]
    none_closed = all(r["none_closed"] for r in results)
    warnings = []
    for r in results:
        for w in r["warnings"]:  # a burst's own verdict is said again below, and only when it holds for them all
            if w not in warnings and not w.startswith(NO_TILE_CLOSED) and HIGHEST_FLOW not in w:
                warnings.append(w)
    if mixed:
        warnings.append("the bursts did not grade alike, so the grade and the scores are the weakest one's")
    cannot = "this photo cannot tell these tiles apart: only a fingertip can pick"
    if not in_all and cannot not in warnings:
        warnings.append(cannot)
    if flipped:
        warnings.append(f"tile {', '.join(flipped)} read open in some bursts and closed in others, "
                        f"so the photo does not call {'it' if len(flipped) == 1 else 'them'} open")
    plural = "" if len(flipped) == 1 else "s"
    out.update(left_out=left_out, more_open=in_all, cannot_separate=[k for k in scored if k not in in_all],
               leads=leads if leads is not None and all(r["leads"] == leads for r in results) else None,
               none_closed=none_closed, warnings=warnings, repeats={"photos": n, "flipped": flipped})
    if out["leads"] is not None:
        warnings.extend(w for w in results[0]["warnings"] if HIGHEST_FLOW in w)
    if none_closed:
        trends = [r["trend"] for r in results]
        one_way = len({r["test_next"] for r in results}) == 1
        out.update(test_next=results[0]["test_next"] if one_way else None,
                   trend=round(statistics.median(trends), 2) if None not in trends else None)
        warnings.extend([w for w in results[0]["warnings"] if w.startswith(NO_TILE_CLOSED)] if one_way else
                        [f"{NO_TILE_CLOSED} in any burst, so the right flow is outside this range, and the bursts do not "
                         "agree on which way to test"])
    else:
        out.update(trend=None, test_next=None)
    out["checks"] = out["checks"] + [{"check": "repeats", "ok": not flipped and not mixed,
                                      "detail": f"{n} bursts, {len(flipped)} tile{plural} changed between them"
                                                + (", not graded alike" if mixed else "")}]
    return out


def new_ratio(old, pick):
    """Studio's rule: the digit is a percent change on the ratio the test was printed with."""
    if not 0.5 <= old <= 1.5:
        raise ValueError("old_ratio is the flow ratio in the filament preset, such as 0.98")
    return round(old * (100 + float(pick)) / 100, 3)
