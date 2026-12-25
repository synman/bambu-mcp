"""photo/temp_tower.py: the temperature of each step of a sliced temperature tower, and a fixed rule to rank its steps."""

from __future__ import annotations

import re

MARKS = ("stringing", "bridge", "overhang", "walls")  # each rated 0 (clean) to 3 (bad)
WEIGHTS = {"stringing": 3, "bridge": 3, "overhang": 2, "walls": 1}
WOBBLE_MARKS = ("overhang", "walls")  # a tall, soft tower sways, and the sway spoils these two
FLEX_TRUST_MM = 20.0  # on flexible filament the WOBBLE_MARKS of a step that starts this high are not counted
CLOSE_SCORE = 1  # a runner-up this near the pick is too close to call from ratings

_TEMP = re.compile(r"M10[49] S(\d+(?:\.\d+)?)")
_CLUMP = re.compile(r"^; enable_wrapping_detection = (\d)", re.M)


def steps(text: str) -> dict:
    """The nozzle temperature of every layer of sliced G-code, joined into steps from the bed up."""
    layers, z, temp = [], None, None
    for line in text.splitlines():
        if line.startswith("; Z_HEIGHT:"):
            if z is not None and temp:
                layers.append((z, temp))
            z = float(line.split(":")[1])
            continue
        found = _TEMP.match(line)
        if found and float(found.group(1)) > 0:
            temp = float(found.group(1))
    if z is not None and temp:
        layers.append((z, temp))
    if not layers:
        raise ValueError("the file has no Z_HEIGHT lines with a nozzle temperature, so its layers cannot be read")
    out, low = [], 0.0
    for z, temp in layers:
        if out and out[-1]["temp_c"] == temp:
            out[-1]["z_to"], out[-1]["layers"] = z, out[-1]["layers"] + 1
        else:
            out.append({"temp_c": temp, "z_from": low, "z_to": z, "layers": 1})
        low = z
    if len(out) < 2:
        raise ValueError(f"every layer prints at {out[0]['temp_c']:g} C: this is not a temperature tower")
    for step in out:
        step["height_mm"] = round(step["z_to"] - step["z_from"], 2)
    temps = [s["temp_c"] for s in out]
    moves = {round(b - a, 2) for a, b in zip(temps, temps[1:])}
    heights = [s["height_mm"] for s in out]
    clump = _CLUMP.search(text)
    return {
        "steps": out,
        "bottom_c": temps[0],
        "top_c": temps[-1],
        "order": "warmer up" if min(moves) > 0 else "cooler up" if max(moves) < 0 else "mixed",
        "step_c": abs(moves.pop()) if len(moves) == 1 else None,
        "even_heights": max(heights) - min(heights) <= 0.5,
        "clump_check": clump.group(1) == "1" if clump else None,
    }


def rank(ratings, flexible: bool = False) -> dict:
    """Rank rated steps by a fixed weighted sum. Lowest score wins, and the hotter step wins a tie."""
    if not isinstance(ratings, (list, tuple)) or len(ratings) < 2:
        raise ValueError("ratings is a list of two or more steps")
    rows, seen = [], set()
    for row in ratings:
        try:
            temp, z_from = float(row["temp_c"]), float(row["z_from"])
            marks = {m: row[m] for m in MARKS}
        except (KeyError, TypeError, ValueError):
            raise ValueError("each step needs temp_c, z_from, stringing, bridge, overhang and walls") from None
        if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 3 for v in marks.values()):
            raise ValueError("each mark is a whole number from 0 (clean) to 3 (bad)")
        if temp in seen:
            raise ValueError(f"{temp:g} C is rated twice")
        seen.add(temp)
        skipped = [m for m in WOBBLE_MARKS if flexible and z_from >= FLEX_TRUST_MM]
        score = sum(WEIGHTS[m] * v for m, v in marks.items() if m not in skipped)
        rows.append({"temp_c": temp, "z_from": z_from, "score": score, "not_counted": skipped})
    by_height = sorted(rows, key=lambda r: r["z_from"])
    ranked = sorted(rows, key=lambda r: (r["score"], -r["temp_c"]))
    pick, runner = ranked[0], ranked[1]
    return {
        "ranked": ranked,
        "pick_c": pick["temp_c"],
        "runner_up_c": runner["temp_c"],
        "close": runner["score"] - pick["score"] <= CLOSE_SCORE,
        "at_edge": pick["temp_c"] in (by_height[0]["temp_c"], by_height[-1]["temp_c"]),
    }
