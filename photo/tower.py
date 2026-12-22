"""Turn a max volumetric speed tower into a speed limit. The wall breaks where the hotend runs out."""

from __future__ import annotations

import math
import re
import statistics

LAYER_PER_NOZZLE = 0.8  # Studio slices this tower at 0.8 nozzle layer height and 1.75 nozzle line width
MARGIN = 10.0           # percent under the lowest break, Bambu's own margin
MAX_LAYERS = 2000       # a real tower has under 200
MARK_MM = 2.0           # the test model carries a small mark every 2 mm up one long wall
MARKS_OFF = 1.5         # layers: over this the base or rim row was read wrong
TRUST = ("high", "medium", "low")

_WORD = re.compile(r"([XYZEF])(-?\d*\.?\d+)")


def gcode_flow(text):
    """[(layer, height, mm3/s)] from the sliced file's own moves."""
    found = re.search(r"^; filament_diameter = ([\d.]+)", text, re.M)
    area = math.pi * (float(found.group(1)) if found else 1.75) ** 2 / 4
    feed, pos, z, layer, rows, acc = None, None, None, 0, [], []

    def close():
        if acc and layer:
            rows.append((layer, z, statistics.median(acc)))

    for line in text.splitlines():
        if line.startswith("; Z_HEIGHT:"):
            height = float(line.split(":")[1])
            if layer and height == z:  # the file repeats the last height in its trailer
                continue
            close()
            acc, layer, z = [], layer + 1, height
            continue
        if not line.startswith("G1 "):
            continue
        words = {k: float(v) for k, v in _WORD.findall(line.split(";")[0])}
        if "F" in words:
            feed = words["F"] / 60
        new = (words.get("X", pos[0] if pos else None), words.get("Y", pos[1] if pos else None))
        if pos and feed and None not in new and words.get("E", 0) > 0 and ("X" in words or "Y" in words):
            dist = math.dist(pos, new)
            if dist > 0.2:
                acc.append(words["E"] / dist * area * feed)
        if None not in new:
            pos = new
    close()
    if len(rows) < 4:
        raise ValueError("found no layers with extruding moves in that G-code")
    return rows


def nominal_flow(start, end, step, nozzle_mm):
    """The same table from the numbers typed in Studio's dialog."""
    if not (0 < start < end < math.inf and step > 0 and 0.1 <= nozzle_mm <= 1.2):
        raise ValueError("give start below end, a step over 0 and the nozzle diameter")
    layer_mm = nozzle_mm * LAYER_PER_NOZZLE
    layers = int((end - start + 1) / step / layer_mm)
    if layers > MAX_LAYERS:
        raise ValueError(f"that range and step make a tower over {MAX_LAYERS} layers")
    if layers < 4:
        raise ValueError("that range and step make a tower under 4 layers")
    return [(n, round(n * layer_mm, 3), start + n * layer_mm * step) for n in range(1, layers + 1)]


def tested(table):
    """Lowest and highest flow on the wall, without the base and the ramp layers at each end."""
    wall = [r[2] for r in table[2:-1]] or [r[2] for r in table]
    return min(wall), max(wall)


def mark_check(read, table):
    """How far the model's own marks sit from where the layer count puts them, in layers. None if not given."""
    seen = read.get("marks_y") or []
    if not seen or "base_y" not in read or "rim_y" not in read:
        return None
    top, layer_mm = table[-1][1], table[2][1] - table[1][1]
    off = []
    for y in seen:
        z = (y - read["base_y"]) / (read["rim_y"] - read["base_y"]) * top
        off.append(abs(z - max(1, round(z / MARK_MM)) * MARK_MM) / layer_mm)
    return {"marks": len(off), "worst_layers": round(max(off), 1), "ok": max(off) <= MARKS_OFF}


def decide(table, breaks, margin=MARGIN):
    """The limit from the lowest trusted break. A low-confidence read is shown and does not set it."""
    rows = {r[0]: r for r in table}
    faces = []
    for b in breaks:
        if not isinstance(b, dict) or not isinstance(b.get("layer"), int) or isinstance(b.get("layer"), bool):
            raise ValueError('each break is {"layer": <whole number from the base>, "face": "...", "confidence": "high"}')
        trust = b.get("confidence", "medium")
        if trust not in TRUST:
            raise ValueError(f"confidence is one of {', '.join(TRUST)}")
        if b["layer"] not in rows:
            raise ValueError(f"layer {b['layer']} is outside the tower's {table[0][0]} to {table[-1][0]}")
        _, z, flow = rows[b["layer"]]
        faces.append({"face": str(b.get("face", "")), "layer": b["layer"], "height_mm": round(z, 2),
                      "flow": round(flow, 1), "confidence": trust})
    lo, hi = tested(table)
    out = {"range_tested": [round(lo, 1), round(hi, 1)], "layers": table[-1][0], "breaks": faces,
           "limit": None, "provisional": False}
    if not faces:
        return out
    used = [f for f in faces if f["confidence"] != "low"]
    out["provisional"] = not used
    out["limit"] = math.floor(min(f["flow"] for f in used or faces) * (100 - margin) / 100)
    return out
