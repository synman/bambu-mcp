"""photo/stops.py: how often the nozzle stops in one area of a sliced print, against the rest of it."""

from __future__ import annotations

import io
import re
import zipfile

SHORT_HOP_MM = 5.0  # a stop whose travel is shorter than this is one a longer minimum travel can remove
MANY_STOPS = 2.0  # the area stops this many times as often as the rest: starts and stops are the likely cause
MORE_PLASTIC = 1.05  # the area gets this many times the filament per millimetre: the slicer lays more there

_WORD = re.compile(r"([XYZEF])(-?\d*\.?\d+)")
_MOVE = re.compile(r"G[0-3] ")


def gcode_text(data: bytes, plate: int = 1) -> str:
    """The G-code in an uploaded file: the file itself, or one plate of a sliced 3MF."""
    if data[:2] != b"PK":
        return data.decode("utf-8", errors="replace")
    name = f"Metadata/plate_{plate}.gcode"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if name not in z.namelist():
                raise ValueError(f"the 3MF has no {name}: it is not sliced, or the plate number is wrong")
            return z.read(name).decode("utf-8", errors="replace")
    except zipfile.BadZipFile:
        raise ValueError("the file is neither G-code nor a 3MF this server can open") from None


def compare(text: str, box, z_low: float = 0.0, z_high: float = 0.0, short_hop_mm: float = SHORT_HOP_MM) -> dict:
    """Stops and filament per millimetre inside ``box`` and outside it, between two heights.

    A stop is one pull back with its wipe and travel, up to the push that ends it.
    """
    try:
        x0, y0, x1, y1 = (float(v) for v in box)
    except (TypeError, ValueError):
        raise ValueError("box is four numbers in bed millimetres: [x_min, y_min, x_max, y_max]") from None
    if not (x0 < x1 and y0 < y1):
        raise ValueError("box is four numbers in bed millimetres: [x_min, y_min, x_max, y_max]")
    if short_hop_mm <= 0 or z_low < 0 or (z_high and z_high <= z_low):
        raise ValueError("short_hop_mm is over 0, and z_high is over z_low or 0 for the top of the print")
    top = z_high or float("inf")
    sums = {k: {"mm": 0.0, "e": 0.0, "sec": 0.0, "hops": []} for k in ("area", "rest")}
    x = y = z = feed = 0.0
    stop, relative = None, False
    for line in text.splitlines():
        if line.startswith("M83"):
            relative = True
        elif line.startswith("; Z_HEIGHT:"):
            z = float(line.split(":")[1])
        if not _MOVE.match(line):
            continue
        words = {k: float(v) for k, v in _WORD.findall(line.split(";")[0])}
        nx, ny, e = words.get("X", x), words.get("Y", y), words.get("E", 0.0)
        feed = words.get("F", feed)
        dist = ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
        if z_low < z <= top:
            part = sums["area" if x0 <= x <= x1 and y0 <= y <= y1 else "rest"]
            if e < 0:
                stop = stop or [part, 0.0]
            elif e > 0:
                if stop:
                    stop[0]["hops"].append(stop[1])
                    stop = None
                if dist:
                    part["mm"] += dist
                    part["e"] += e
                    part["sec"] += dist / (feed / 60) if feed else 0.0
            elif dist and stop:
                stop[1] += dist
        else:
            stop = None
        x, y = nx, ny
    if not relative:
        raise ValueError("the file has no M83 line, so its extrusion is not relative and stops cannot be read")
    out = {}
    for key, part in sums.items():
        if not part["mm"]:
            where = "inside the box" if key == "area" else "outside the box"
            raise ValueError(f"no filament is laid {where} between those heights: check box, z_low and z_high")
        hops = part["hops"]
        out[key] = {
            "extruded_m": round(part["mm"] / 1000, 2),
            "stops": len(hops),
            "stops_per_m": round(len(hops) / part["mm"] * 1000, 1),
            "short_hop_stops": sum(h < short_hop_mm for h in hops),
            "filament_mm_per_mm": round(part["e"] / part["mm"], 4),
            "mm_per_s": round(part["mm"] / part["sec"], 1) if part["sec"] else None,
        }
    area, rest = out["area"], out["rest"]
    out["stop_ratio"] = round(area["stops_per_m"] / rest["stops_per_m"], 1) if rest["stops_per_m"] else None
    out["plastic_ratio"] = round(area["filament_mm_per_mm"] / rest["filament_mm_per_mm"], 3)
    out["points_to"] = points_to(out["stop_ratio"], out["plastic_ratio"], area["stops"])
    return out


def points_to(stop_ratio, plastic_ratio: float, area_stops: int) -> str:
    """What the two ratios point to. It reads the file, not the part, so it is never proof."""
    if plastic_ratio >= MORE_PLASTIC:
        return "more plastic"
    if area_stops and (stop_ratio is None or stop_ratio >= MANY_STOPS):
        return "starts and stops"
    return "not the path"
