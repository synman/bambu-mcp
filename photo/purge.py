"""photo/purge.py: what each color change of a sliced file throws away, the purge volumes of a project, and the test
strips that show how much a pair of filaments really needs.

Every function takes bytes or text and returns bytes or a dict. Nothing here reads or writes a file.
"""

from __future__ import annotations

import json
import math
import re

from photo import tile_shapes, tower_build

GUESSES = (1.0, 0.8, 0.65, 0.5)     # the multipliers an estimate is given for
TOWER_FLOOR_MM3 = 100               # with a prime tower the slicer never pushes less than this, when it pushes at all
SCALE = (0.1, 3.0)
CELL_MM3 = (1, 2000)                # the slicer's own limit for a value typed by hand
FILAMENT_COUNT = (2, 5)
START_MM3 = (50, 300)
SPAN_MM3 = (100, 1000)
LONGEST_MM = 200.0
STRIP_MM = 10.0                     # a strip is at least this wide
GAP_MM = 5.0
TICK_MM = 10.0                      # a notch in the right edge every this many mm, a deep one at every fifth
TICK_DEPTH = (1.5, 4.0)
TICK_TALL = 1.0
MARGIN_MM3 = 30.0                   # our own choice: no source gives one
BACKTRACK_MM = 6.0                  # a strip laid in another order than start to end cannot be read by distance

STRIP_SETTINGS = {
    "print_sequence": "by object", "enable_prime_tower": "0", "flush_into_infill": "0", "flush_into_support": "0",
    "flush_into_objects": "0", "skirt_loops": "0", "brim_type": "no_brim", "enable_support": "0", "raft_layers": "0",
    "wall_loops": "0", "bottom_shell_layers": "1", "top_shell_layers": "1", "infill_direction": "0",
    "bottom_surface_pattern": "monotonic", "top_surface_pattern": "monotonic", "ironing_type": "no ironing",
    "elefant_foot_compensation": "0", "enable_wrapping_detection": "0", "timelapse_type": "0",
    "reduce_crossing_wall": "0", "spiral_mode": "0",
}

_CONFIG = re.compile(r"^; (\w+) = (.*)$", re.M)
_SWAP = re.compile(r"\s*M620 S(\d+)A?\b")
_PUSHED = re.compile(r"\s*M620\.10 A1\b.*? L(-?\d*\.?\d+)")
_WORD = re.compile(r"([XYE])(-?\d*\.?\d+)")
_WEIGHT = re.compile(r"^; total filament weight \[g\] : ([\d.,\s]+)$", re.M)


def _floats(text) -> list[float]:
    """The numbers of a setting. One that is not set, empty or the slicer's own "nil", is nan. Other text raises ValueError."""
    values = text if isinstance(text, list) else re.split(r"[,;]", str(text))
    return [math.nan if str(value).strip() in ("", "nil") else float(value) for value in values]


def _at(values: list, i: int, default):
    """The value for item i of a setting that may hold one value for all, or nothing usable."""
    value = values[i] if i < len(values) else (values[0] if values else default)
    return default if isinstance(value, float) and math.isnan(value) else value


class _Setup:
    """The purge settings of a slice or a project. config maps a name to a text or a list."""

    def __init__(self, config: dict, multiplied: bool):
        self.types = self._list(config.get("filament_type"))
        self.n = n = len(self.types)
        self.colors = self._list(config.get("filament_colour")) or [""] * n
        self.supports = _floats(config.get("filament_is_support", "0"))
        cells = _floats(config.get("flush_volumes_matrix", ""))
        if not n or not cells or len(cells) % (n * n) or any(math.isnan(c) for c in cells):
            raise ValueError("the file has no flush volumes for its filaments")
        self.nozzles = len(cells) // (n * n)
        fast = config.get("prime_volume_mode") == "Fast"
        multiplier = _floats(config.get("flush_multiplier_fast" if fast else "flush_multiplier", "1"))
        self.multiplier = [_at(multiplier, k, 1.0) for k in range(self.nozzles)]
        block = n * n
        # a sliced file holds the cells with the multiplier already in them
        self.raw = [c / self.multiplier[i // block] if multiplied and self.multiplier[i // block] else c
                    for i, c in enumerate(cells)]
        area = [math.pi * _at(_floats(config.get("filament_diameter", "1.75")), i, 1.75) ** 2 / 4 for i in range(n)]
        self.area = area
        self.density = [_at(_floats(config.get("filament_density", "1.24")), i, 1.24) for i in range(n)]
        self.grab = [_at(_floats(config.get("grab_length", "0")), k, 0.0) for k in range(self.nozzles)]
        self.side = [int(_at(_floats(config.get("filament_map", "1")), i, 1.0)) - 1 for i in range(n)]
        if self.nozzles == 1 or not all(0 <= s < self.nozzles for s in self.side):
            self.side = [0] * n
        self.minimum = [[self._minimum(config, i, k) for i in range(n)] for k in range(self.nozzles)]

    @staticmethod
    def _list(value) -> list[str]:
        return [str(v) for v in value] if isinstance(value, list) else [v for v in str(value or "").split(";") if v]

    def _minimum(self, config: dict, filament: int, nozzle: int) -> int | None:
        """What is left between the cutter and the tip: under it, old filament is still in the nozzle. As the slicer counts it."""
        volume = _at(_floats(config.get("nozzle_volume", "")), nozzle, None)
        if not volume:
            return None
        level = _at(_floats(config.get("enable_long_retraction_when_cut", "0")), 0, 0.0)
        pull = _at(_floats(config.get("retraction_distances_when_cut", "0")), nozzle, 0.0)
        length = pull if level and _at(_floats(config.get("long_retractions_when_cut", "0")), nozzle, 0.0) else 0.0
        own = _at(_floats(config.get("filament_long_retractions_when_cut", "")), filament, None)
        if own == 0:
            length = 0.0
        elif own == 1 and level == 2:
            length = int(_at(_floats(config.get("filament_retraction_distances_when_cut", "")), filament, pull))
        return int(volume - self.area[filament] * length)

    def cell(self, nozzle: int, old: int, new: int) -> float:
        return self.raw[nozzle * self.n * self.n + old * self.n + new]

    def pushed(self, nozzle: int, old: int, new: int, cell: float, tower: bool) -> float:
        """What the slicer sends to the waste chute for a cell: less what the change itself already pushes."""
        left = max(0.0, cell - self.grab[nozzle] * self.area[new])
        return max(left, TOWER_FLOOR_MM3) if tower and left else left

    def other_material(self, old: int, new: int) -> bool:
        return self.types[old] != self.types[new] or _at(self.supports, old, 0.0) != _at(self.supports, new, 0.0)


def _config(text: str) -> dict[str, str]:
    return dict(_CONFIG.findall(text))


def pair_name(old: int, new: int) -> str:
    return f"{old + 1}>{new + 1}"


def _pair(name, n: int) -> tuple[int, int]:
    got = re.fullmatch(r"\s*(\d+)\s*>\s*(\d+)\s*", str(name))
    old, new = (int(v) - 1 for v in got.groups()) if got else (-1, -1)
    if not (0 <= old < n and 0 <= new < n) or old == new:
        raise ValueError(f'"{name}" is not a pair: write "1>2" for a change from filament 1 to filament 2 of {n}')
    return old, new


def _swaps(text: str, setup: _Setup):
    """Each swap as (nozzle, old, new, mm pushed, the lines up to the next swap), then the grams in the prime tower."""
    last: dict[int, int] = {}
    swaps, lines = [], []
    current, flushing, tower, tower_mm, feature = None, False, False, 0.0, 0
    for line in text.splitlines():
        if line.startswith("G1 ") or line.startswith("G2 ") or line.startswith("G3 "):
            words = dict(_WORD.findall(line.split(";")[0]))
            push = float(words.get("E", 0))
            if flushing:
                if current is not None and push > 0:
                    current["marked"] += push
            else:
                lines.append((words, push))
                if tower:
                    tower_mm += push
                    feature = current["new"] if current else 0
            continue
        if line.startswith("; FEATURE:"):
            tower = line.endswith("Prime tower")
        elif "FLUSH_START" in line:
            flushing = "VFLUSH" not in line
        elif "FLUSH_END" in line:
            flushing = False
        elif "M620" in line:
            got = _SWAP.match(line)
            if got and int(got[1]) < setup.n:
                new = int(got[1])
                nozzle = setup.side[new]
                old = last.get(nozzle)
                last[nozzle] = new
                lines = []
                current = {"nozzle": nozzle, "old": old, "new": new, "told": None, "marked": 0.0, "moves": lines}
                if old != new:
                    swaps.append(current)
                continue
            got = _PUSHED.match(line)
            if got and current is not None:
                current["told"] = float(got[1])
    density = setup.density[feature] if setup.density else 1.24
    return swaps, tower_mm * setup.area[feature] / 1000 * density


def _pushed_mm(swap: dict) -> float:
    return swap["marked"] if swap["told"] is None else swap["told"]


def read(text: str) -> dict:
    """What every color change of a sliced file costs, and what it would cost at other multipliers."""
    config = _config(text)
    setup = _Setup(config, multiplied=True)
    swaps, tower_g = _swaps(text, setup)
    swaps = [s for s in swaps if s["old"] is not None]
    if not swaps:
        raise ValueError("the file has no color change")
    has_tower = tower_g > 0
    weight = _WEIGHT.search(text)
    total = sum(v for v in _floats(weight[1].strip()) if not math.isnan(v)) if weight else None
    groups: dict[tuple[int, int, int], list[dict]] = {}
    for s in swaps:
        groups.setdefault((s["nozzle"], s["old"], s["new"]), []).append(s)

    def grams(mm3: float, new: int) -> float:
        return mm3 / 1000 * setup.density[new]

    rows, purge_g = [], 0.0
    estimates = dict.fromkeys(GUESSES, 0.0)
    for (nozzle, old, new), some in groups.items():
        mm3 = sum(_pushed_mm(s) for s in some) * setup.area[new]
        own = grams(mm3, new)
        purge_g += own
        raw = setup.cell(nozzle, old, new)
        other = setup.other_material(old, new)
        # what the purge already saves by going into the part's own infill, which another multiplier does not change
        asked = setup.pushed(nozzle, old, new, raw * setup.multiplier[nozzle], has_tower)
        spared = [max(0.0, asked - _pushed_mm(s) * setup.area[new]) if has_tower else 0.0 for s in some]
        for guess in GUESSES:
            cell = raw * (max(guess, 1.0) if other else guess)
            estimates[guess] += grams(sum(setup.pushed(nozzle, old, new, max(0.0, cell - s), has_tower) for s in spared), new)
        cell = raw * setup.multiplier[nozzle]
        minimum = setup.minimum[nozzle][old]
        rows.append({"pair": pair_name(old, new), "colors": [_at(setup.colors, old, ""), _at(setup.colors, new, "")],
                     "swaps": len(some), "set_mm3": round(cell), "auto_mm3": round(raw), "purged_mm3": round(mm3 / len(some)),
                     "purge_g": round(own, 1), "minimum_mm3": minimum, "under_minimum": minimum is not None and cell < minimum,
                     "other_material": other, **({"nozzle": nozzle + 1} if setup.nozzles > 1 else {})})
    rows.sort(key=lambda r: -r["purge_g"])
    used = sorted({s["nozzle"] for s in swaps})
    multiplier = [setup.multiplier[k] for k in used]
    by_object = config.get("print_sequence") == "by object"
    return {
        "swaps": len(swaps), "purge_g": round(purge_g, 1), "print_g": round(total, 1) if total else None,
        "purge_share": round(purge_g / total, 3) if total else None, "tower_g": round(tower_g, 1),
        "multiplier": multiplier[0] if len(set(multiplier)) == 1 else multiplier,
        "prime_tower": has_tower, "by_object": by_object, "pairs": rows,
        "estimates": [{"multiplier": g, "purge_g": round(v, 1),
                       "print_g": round(total - purge_g + v, 1) if total else None} for g, v in estimates.items()],
        "notes": _notes(config, rows, multiplier, has_tower, by_object),
    }


def _notes(config: dict, rows: list[dict], multiplier: list[float], tower: bool, by_object: bool) -> list[str]:
    notes = []
    if all(m == 1 for m in multiplier):
        notes.append("The multiplier is 1, the slicer's default. It purges more than most pairs of one material need.")
    into = [k for k in ("flush_into_infill", "flush_into_objects") if config.get(k) == "1"]
    if into and not tower:
        notes.append(f"{' and '.join(into)} does nothing here: the slicer needs a prime tower for it"
                     + (", and a print by object cannot have one." if by_object else "."))
    if not tower:
        notes.append("There is no prime tower, so what the purge leaves in the nozzle goes into the part.")
    if any(r["other_material"] for r in rows):
        notes.append("Some changes are between materials. Keep their volumes: a clean color does not prove a strong bond.")
    low = [r["pair"] for r in rows if r["under_minimum"]]
    if low:
        notes.append(f"Under the nozzle's own volume, so old filament is still in it: {', '.join(low)}.")
    return notes


def _project(entries: dict[str, bytes]) -> dict:
    try:
        project = json.loads(entries[tower_build.PROJECT].decode("utf-8"))
        project["filament_type"], project["flush_volumes_matrix"]
    except (KeyError, TypeError, ValueError):
        raise ValueError("the project has no filament types or flush volumes") from None
    return project


def set_volumes(project_bytes: bytes, scale: float, pairs: dict | None = None) -> tuple[bytes, dict]:
    """Write a purge volume for every pair into a project, and set its multiplier to 1."""
    scale = float(scale)
    if not SCALE[0] <= scale <= SCALE[1]:
        raise ValueError(f"scale is {SCALE[0]:g} to {SCALE[1]:g}")
    if not isinstance(pairs or {}, dict):
        raise ValueError('pairs is a dict such as {"1>2": 180}')
    with tower_build._open(project_bytes, "not a 3MF project") as z:
        if tower_build.PROJECT not in z.namelist():
            raise ValueError("not a 3MF project")
        if any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in z.namelist()):
            raise ValueError("this file is already sliced: give the project file")
        project = _project({tower_build.PROJECT: z.read(tower_build.PROJECT)})
        setup = _Setup(project, multiplied=False)
        n = setup.n
        given = {}
        for name, value in (pairs or {}).items():
            at = _pair(name, n)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not CELL_MM3[0] <= value <= CELL_MM3[1]:
                raise ValueError(f"the volume of {name} is {CELL_MM3[0]} to {CELL_MM3[1]} mm3")
            given[at] = float(value)
        cells, rows = [], []
        for nozzle in range(setup.nozzles):
            for old in range(n):
                for new in range(n):
                    auto = setup.cell(nozzle, old, new)
                    if old == new:
                        cells.append("0")
                        continue
                    other = setup.other_material(old, new)
                    value = given.get((old, new), auto if other else auto * scale)
                    if other and value < auto:
                        raise ValueError(f"{pair_name(old, new)} changes material: its volume stays at {auto:g} mm3 or more, "
                                         "since a clean color does not prove a strong bond")
                    value = round(value)
                    cells.append(f"{value}")
                    minimum = setup.minimum[nozzle][old]
                    rows.append({"pair": pair_name(old, new), "auto_mm3": round(auto), "set_mm3": value,
                                 "from": "given" if (old, new) in given else "kept" if other else "scaled",
                                 "under_minimum": minimum is not None and value < minimum,
                                 **({"nozzle": nozzle + 1} if setup.nozzles > 1 else {})})
        before = project.get("flush_multiplier", ["1"])
        project["flush_volumes_matrix"] = cells
        for key in ("flush_multiplier", "flush_multiplier_fast"):
            if key in project or key == "flush_multiplier":
                project[key] = ["1"] * setup.nozzles
        data = tower_build._rewrite(z, {tower_build.PROJECT: json.dumps(project, indent=4).encode("utf-8")})
    return data, {"pairs": rows, "multiplier_was": before, "scale": scale}


def every_pair(filaments: list[int]) -> list[int]:
    """An order of the filaments in which each one follows each other one exactly once."""
    left = {a: [b for b in reversed(filaments) if b != a] for a in filaments}
    path, out = [filaments[0]], []
    while path:
        if left[path[-1]]:
            path.append(left[path[-1]].pop())
        else:
            out.append(path.pop())
    return out[::-1]


def _strip(width: float, length: float, height: float) -> tuple[str, list]:
    """A flat strip with a ruler of notches in its right edge, measured from both ends at once: the length is whole ticks."""
    ticks = [(k * TICK_MM, TICK_DEPTH[k % 5 == 0]) for k in range(1, round(length / TICK_MM))]
    ys = sorted({0.0, length, *(round(y + s * TICK_TALL / 2, 3) for y, _ in ticks for s in (-1, 1))})
    xs = [0.0, *(width - d for d in sorted(TICK_DEPTH, reverse=True)), width]

    def filled(x, y, _z):
        return not any(abs(y - at) < TICK_TALL / 2 and x > width - deep for at, deep in ticks)

    return tile_shapes.grid_mesh(xs, ys, [0.0, height], filled)


def build_strips(project_bytes: bytes, filaments, start_mm3: float = 100, span_mm3: float = 400) -> tuple[bytes, dict]:
    """A project that lays one strip right after each change, for every ordered pair of the filaments."""
    start_mm3, span_mm3 = float(start_mm3), float(span_mm3)
    for name, value, (low, high) in (("start_mm3", start_mm3, START_MM3), ("span_mm3", span_mm3, SPAN_MM3)):
        if not low <= value <= high:
            raise ValueError(f"{name} is {low} to {high}")
    entries, old_model, old_settings = tower_build.open_project(project_bytes)
    project = _project(entries)
    setup = _Setup(project, multiplied=False)
    if (not isinstance(filaments, (list, tuple)) or any(isinstance(f, bool) or not isinstance(f, int) for f in filaments)
            or len(set(filaments)) != len(filaments) or not FILAMENT_COUNT[0] <= len(filaments) <= FILAMENT_COUNT[1]
            or not all(1 <= f <= setup.n for f in filaments)):
        raise ValueError(f"filaments is {FILAMENT_COUNT[0]} to {FILAMENT_COUNT[1]} different filament numbers of the project, "
                         f"1 to {setup.n}")
    if len({setup.side[f - 1] for f in filaments}) > 1:
        raise ValueError("these filaments are set to different nozzles, so a change between them purges nothing: "
                         "test the filaments of one nozzle at a time")
    try:
        bed = [tuple(float(v) for v in point.split("x")) for point in project["printable_area"]]
        nozzle = float(project["nozzle_diameter"][0])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise ValueError("the project lacks the bed size or the nozzle size") from None
    x0, y0, x1, y1 = tower_build._tile_area(project, tower_build._printable_box(bed))
    order = every_pair(list(filaments))
    height = round(nozzle / 2, 3)
    longest = min(LONGEST_MM, math.floor((y1 - y0 - 20) / TICK_MM) * TICK_MM)
    width = max(STRIP_MM, math.ceil(span_mm3 / height / longest))
    length = math.ceil(span_mm3 / height / width / TICK_MM) * TICK_MM
    across = len(order) * (width + GAP_MM) - GAP_MM
    if across > x1 - x0 - 10:
        raise ValueError(f"{len(order)} strips of {width:g} mm need {across:g} mm and the bed has {x1 - x0 - 10:g} mm: "
                         "test fewer filaments, or a smaller span_mm3")
    parts = tower_build.new_parts()
    mesh, points = _strip(width, length, height)
    left, mid_y = (x0 + x1 - across) / 2, (y0 + y1) / 2
    layout = []
    for i, filament in enumerate(order):
        name = "start" if i == 0 else f"purge_{order[i - 1]}_to_{filament}"
        x = left + i * (width + GAP_MM)
        tower_build.add_object(entries, parts, name, mesh, (1, 1, 1), (x, mid_y - length / 2, 0),
                               {"name": name, "extruder": str(filament)})
        layout.append("start" if i == 0 else pair_name(order[i - 1] - 1, filament - 1))
    tower_build.join_objects(entries, parts, old_model, old_settings)
    changes = STRIP_SETTINGS | {"layer_height": f"{height:g}", "initial_layer_print_height": f"{height:g}"}
    changed = [k for k, v in changes.items() if project.get(k) != v]
    project.update(changes)
    tower_build._mark_different(project, 0, changed)
    n = setup.n
    project["flush_volumes_matrix"] = ["0" if old == new else f"{start_mm3:g}"
                                       for _ in range(setup.nozzles) for old in range(n) for new in range(n)]
    for key in ("flush_multiplier", "flush_multiplier_fast"):
        if key in project or key == "flush_multiplier":
            project[key] = ["1"] * setup.nozzles
    entries[tower_build.PROJECT] = json.dumps(project, indent=4).encode("utf-8")
    return tower_build.packed(entries), {
        "strips": layout, "swaps": len(order) - 1, "length_mm": length, "width_mm": width, "height_mm": height,
        "mm3_per_mm": round(width * height, 3), "start_mm3": start_mm3,
        "span_mm3": round(length * width * height), "printer_model": project.get("printer_model") or "",
    }


def _laid(moves: list[tuple[dict, float]], area: float) -> list[tuple[float, float]]:
    """(distance from the strip's start in mm, mm3) of every line of a strip, in the order it was laid."""
    y, at = None, []
    for words, push in moves:
        before, y = y, float(words["Y"]) if "Y" in words else y
        if push > 0 and ("X" in words or "Y" in words) and y is not None:
            at.append(((y if before is None else (before + y) / 2), push * area))
    if not at:
        raise ValueError("a change is not followed by a strip: this is not a sliced strip project")
    start, sign = at[0][0], 1 if at[-1][0] > at[0][0] else -1
    out, far = [], 0.0
    for where, mm3 in at:
        d = (where - start) * sign
        if d < far - BACKTRACK_MM:
            raise ValueError("a strip is not laid from one end to the other, so its marks cannot be read as volume")
        far = max(far, d)
        out.append((d, mm3))
    return out


def judge(text: str, clean_mm: dict, margin_mm3: float = MARGIN_MM3) -> dict:
    """The purge volume each pair needs, from how far along its strip the color came clean."""
    margin_mm3 = float(margin_mm3)
    if not 0 <= margin_mm3 <= 300:
        raise ValueError("margin_mm3 is 0 to 300")
    if not isinstance(clean_mm, dict) or not clean_mm:
        raise ValueError('clean_mm is a dict such as {"1>2": 85}, in mm from the strip\'s dirty end, null when it never came clean')
    setup = _Setup(_config(text), multiplied=True)
    swaps, _ = _swaps(text, setup)
    strips = {}
    for s in swaps:
        if s["old"] is not None:
            strips.setdefault((s["old"], s["new"]), s)
    if not strips:
        raise ValueError("the file has no color change")
    rows, pairs = [], {}
    for name, mm in clean_mm.items():
        old, new = _pair(name, setup.n)
        if (old, new) not in strips:
            raise ValueError(f"the file has no strip for {name}")
        s = strips[old, new]
        laid = _laid(s["moves"], setup.area[new])
        end = max(d for d, _ in laid)
        set_mm3 = setup.cell(s["nozzle"], old, new) * setup.multiplier[s["nozzle"]]
        row = {"pair": pair_name(old, new), "clean_mm": mm, "start_mm3": round(set_mm3)}
        if mm is None:
            rows.append(row | {"read_mm3": None, "needs_mm3": None})
            continue
        if isinstance(mm, bool) or not isinstance(mm, (int, float)) or not 0 <= mm <= end + 1:
            raise ValueError(f"clean_mm of {name} is 0 to {end:.0f}, or null")
        read_mm3 = sum(mm3 for d, mm3 in laid if d <= mm) if mm else 0.0
        needs = math.ceil(set_mm3 + read_mm3 + margin_mm3)
        rows.append(row | {"read_mm3": round(read_mm3), "needs_mm3": needs, "other_material": setup.other_material(old, new)})
        if not setup.other_material(old, new):
            pairs[pair_name(old, new)] = needs
    missing = [pair_name(*p) for p in strips if pair_name(*p) not in {r["pair"] for r in rows}]
    return {"strips": rows, "pairs": pairs, "not_clean": [r["pair"] for r in rows if r["needs_mm3"] is None],
            "not_read": missing, "margin_mm3": margin_mm3}
