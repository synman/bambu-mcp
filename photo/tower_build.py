"""photo/tower_build.py: plan a calibration tower, set a project file for it, ramp a flow tower and check the result,
and build the project files of the flow rate and flow speed test tiles.

Every function takes bytes or text and returns bytes or a dict. Nothing here reads or writes a file.
"""

from __future__ import annotations

import collections
import hashlib
import io
import json
import math
import random
import re
import statistics
import zipfile
from collections.abc import Callable

from photo import tile_shapes, tower

STEP_MM = 10                # a temperature tower's steps are this tall
DEFAULT_STEP_C = 5
TOWER_HEIGHT_MM = 30.24     # the max flow tower: 63 layers of 0.48 mm on a 0.6 mm nozzle
LAYER_PER_NOZZLE = tower.LAYER_PER_NOZZLE
WIDTH_PER_NOZZLE = 1.75
NOZZLE_MM = (0.1, 1.2)
STRAIGHT_TOL = 0.35         # mm3/s a layer of a ramped tower may sit off the straight line
CHECK_FROM = 3              # the layers under this one hold the base and the spiral ramp-up
TABLE_EVERY = 10
WALL_MOVE_MM = 1.0          # moves shorter than this are not used to measure the wall
WALL_BAND = (0.2, 0.8)      # the part of the height the wall is measured in
MOSTLY = 0.5                # a speed line on fewer layers than this share is not the wall speed line
ENOUGH = 0.9                # the share of layers that must get a new speed
FILAMENT_MM = 1.75

PROJECT = "Metadata/project_settings.config"

# What takes the nozzle off the part, off.
QUIET = {"enable_wrapping_detection": "0", "enable_prime_tower": "0", "timelapse_type": "0"}
TEMPERATURE_SETTINGS = QUIET | {"brim_type": "outer_only", "brim_width": "5"}
MAX_FLOW_SETTINGS = QUIET | {
    "spiral_mode": "1", "spiral_mode_smooth": "0", "wall_loops": "1", "top_shell_layers": "0",
    "bottom_shell_layers": "1", "sparse_infill_density": "0%", "enable_overhang_speed": "0",
    "brim_type": "outer_only", "brim_width": "4", "brim_object_gap": "0", "retract_when_changing_layer": "0",
    "filament_retract_when_changing_layer": "0", "slow_down_layer_time": "0",
    "filament_max_volumetric_speed": "200", "outer_wall_speed": "20", "initial_layer_speed": "10",
    "wall_generator": "classic", "detect_thin_wall": "0", "precise_outer_wall": "0",
}

TILE_PREFIX = "flowrate_"
TILE_MODEL_NOZZLE_MM = 0.6  # the test model is drawn for this nozzle
TILE_MODEL_HEIGHT_MM = 1.4
TILE_GROW_ABOVE = 1.2       # the tiles are widened only past this scale
TILE_LAYERS_ABOVE_FIRST = 6
# The slicer turns solid lines 90 degrees each layer, from infill_direction 45 on the first one (measured in a sliced
# plate). So the layer count decides the angle of the top lines on the plate.
TILE_LINE_ANGLE = 45 if TILE_LAYERS_ABOVE_FIRST % 2 == 0 else 135
FACE_DEPTH_MM = 20.0        # the face is 20 mm deep; the label tab adds the rest on one long side
TILE_SPEEDS = ("internal_solid_infill_speed", "top_surface_speed")
SPEED_PREFIX = "flowspeed_"
SPEED_COUNT = (2, 12)
SPEED_RANGE = (0.5, 99.9)   # mm3/s: what fits in three digits under a tab
SLOW_SPEEDS = ("outer_wall_speed", "inner_wall_speed", "sparse_infill_speed", "gap_infill_speed", "bridge_speed")
FIRST_SPEEDS = ("initial_layer_speed", "initial_layer_infill_speed")
CAP_ROOM = 1.1              # the filament's own cap goes this far over the fastest tile, so it never slows one down
_LAYOUTS = 500
_MODEL = "3D/3dmodel.model"
_MODEL_SETTINGS = "Metadata/model_settings.config"
# What a new tile project keeps of the old one. The rest belongs to the old object or its pictures.
_KEPT = ("[Content_Types].xml", PROJECT, "Metadata/slice_info.config", "Metadata/filament_sequence.json")
_NS = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
       'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
       'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p"')
_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'
_VERTEX = re.compile(r'<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"')

_WORD = re.compile(r"([XYZEF])(-?\d*\.?\d+)")
_MOVE = re.compile(r"G[0-3] ")
_SPEED_LINE = re.compile(r"G1 F(\d*\.?\d+)\s*(?:;.*)?$")


def plan(kind: str, nozzle_mm: float, start: float, end: float, step: float | None = None) -> dict:
    """The settings and numbers of a temperature tower or a max flow tower."""
    if kind not in ("temperature", "max_flow"):
        raise ValueError('kind is "temperature" or "max_flow"')
    nozzle_mm, start, end = float(nozzle_mm), float(start), float(end)
    if not all(map(math.isfinite, (nozzle_mm, start, end))):
        raise ValueError("nozzle_mm, start and end are numbers")
    if kind == "temperature":
        return _plan_temperature(start, end, DEFAULT_STEP_C if step is None else float(step))
    if not NOZZLE_MM[0] <= nozzle_mm <= NOZZLE_MM[1]:
        raise ValueError(f"nozzle_mm is the nozzle diameter, {NOZZLE_MM[0]:g} to {NOZZLE_MM[1]:g}")
    if end <= start:
        raise ValueError("end must be above start")
    if start <= 0:
        raise ValueError("start must be above 0")
    layer = round(nozzle_mm * LAYER_PER_NOZZLE, 2)
    layers = round(TOWER_HEIGHT_MM / layer)
    height = round(layers * layer, 2)
    settings = {"layer_height": f"{layer:g}", "initial_layer_print_height": f"{layer:g}",
                "outer_wall_line_width": f"{round(nozzle_mm * WIDTH_PER_NOZZLE, 2):g}"} | MAX_FLOW_SETTINGS
    return {
        "kind": kind,
        "settings": settings,
        "layers": layers,
        "height_mm": height,
        "start_mm3s": start,
        "end_mm3s": end,
        "rise_per_mm": round((end - start) / height, 4),
        "notes": ["The slicer prints every layer at one speed: ramp the sliced file to make the flow rise.",
                  "filament_max_volumetric_speed is set very high on purpose: do not save it in a preset."],
    }


def _plan_temperature(start: float, end: float, step: float) -> dict:
    if start == end:
        raise ValueError("start and end must differ")
    if not 0 < step < math.inf:
        raise ValueError("step must be above 0")
    count = abs(end - start) / step
    if abs(count - round(count)) > 1e-6:
        raise ValueError("the range must be a whole number of steps")
    steps = round(count) + 1
    if steps < 2:
        raise ValueError("a tower has two or more steps")
    sign = "+" if end > start else "-"
    # The last layer can end just over the top step, where the height alone would start one more step.
    cap = "min" if end > start else "max"
    return {
        "kind": "temperature",
        "settings": {"nozzle_temperature": f"{start:g}", "nozzle_temperature_initial_layer": f"{start:g}"}
        | TEMPERATURE_SETTINGS,
        "layer_change_gcode": f"M104 S{{{cap}({end:g}, {start:g} {sign} {step:g}*int((layer_z-0.01)/{STEP_MM}))}}",
        "steps": steps,
        "height_mm": steps * STEP_MM,
        "bottom_c": start,
        "top_c": end,
        "order": "warmer up" if end > start else "cooler up",
        "notes": [f"The model needs {steps} steps of {STEP_MM} mm, each numbered with its own temperature."],
    }


def _text(value) -> str:
    """A setting as a project file writes it."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return str(int(value)) if value.is_integer() else repr(value)
    raise ValueError("each setting is one value: a text or a number")


def _open(data: bytes, wrong: str) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError(wrong) from None


def _rewrite(source: zipfile.ZipFile, new: dict[str, bytes]) -> bytes:
    """The zip again, with some entries replaced and every other one as it was."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for info in source.infolist():
            z.writestr(info, new[info.filename] if info.filename in new else source.read(info))
    return out.getvalue()


def apply_settings(project_bytes: bytes, settings: dict, layer_change_gcode: str = "") -> tuple[bytes, dict]:
    """Set values in a project 3MF. A key the project does not have is reported, never added."""
    wrong = f"not a 3MF project (no {PROJECT})"
    if not isinstance(settings, dict):
        raise ValueError("settings is a dict of setting name to value")
    with _open(project_bytes, wrong) as z:
        names = z.namelist()
        if PROJECT not in names:
            raise ValueError(wrong)
        if any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in names):
            raise ValueError("this file is already sliced: give the project file")
        try:
            project = json.loads(z.read(PROJECT).decode("utf-8"))
            if not isinstance(project, dict):
                raise ValueError
        except ValueError:
            raise ValueError(f"not a 3MF project ({PROJECT} is not a settings file)") from None
        changed, unchanged, missing = {}, [], []

        def put(key, new):
            old = project[key]
            if old == new:
                unchanged.append(key)
            else:
                changed[key], project[key] = [old, new], new

        for key, value in settings.items():
            if key not in project:
                missing.append(key)
                continue
            value = _text(value)
            put(key, [value] * len(project[key]) if isinstance(project[key], list) else value)
        line = layer_change_gcode.strip("\n")
        if line:
            key = "layer_change_gcode"
            if key not in project:
                missing.append(key)
            else:
                # the line may join a value the caller's settings already changed
                old = changed[key][0] if key in changed else project[key]
                now = project[key]
                if line not in now.splitlines():
                    now = f"{now.rstrip(chr(10))}\n{line}\n" if now else f"{line}\n"
                if key in unchanged:
                    unchanged.remove(key)
                changed.pop(key, None)
                project[key] = old
                put(key, now)
        data = _rewrite(z, {PROJECT: json.dumps(project, indent=4).encode("utf-8")})
    return data, {"changed": changed, "unchanged": unchanged, "missing": missing}


def _layers(lines: list[str]) -> list[tuple[float, list[int]]]:
    """(height, line numbers) of every layer. A repeated height, as in the file's trailer, stays one layer."""
    out: list[tuple[float, list[int]]] = []
    for n, line in enumerate(lines):
        if line.startswith("; Z_HEIGHT:"):
            z = float(line.split(":")[1])
            if not out or out[-1][0] != z:
                out.append((z, []))
        elif out:
            out[-1][1].append(n)
    return out


def _moves(lines: list[str]) -> list[tuple[float, float] | None]:
    """For every line: (distance, filament) of an extruding move across the bed, else None."""
    out, x, y = [], None, None
    for line in lines:
        found = None
        if _MOVE.match(line):
            words = {k: float(v) for k, v in _WORD.findall(line.split(";")[0])}
            nx, ny = words.get("X", x), words.get("Y", y)
            if None not in (x, y, nx, ny) and words.get("E", 0) > 0 and ("X" in words or "Y" in words):
                found = (math.dist((x, y), (nx, ny)), words["E"])
            x, y = nx, ny
        out.append(found)
    return out


def _wall_speed(text: str, lines: list[str], above: list, moves: list) -> float:
    """The F value of the line that sets the wall speed on the layers above the first."""
    seen: collections.Counter = collections.Counter()
    for _, numbers in above:
        used, speed = set(), None
        for n in numbers:
            found = _SPEED_LINE.match(lines[n])
            if found:
                speed = float(found.group(1))
            elif lines[n].startswith("G1 ") and " F" in lines[n].split(";")[0]:
                speed = None
            elif moves[n] and speed is not None:
                used.add(speed)
        seen.update(used)
    need = len(above) * MOSTLY
    header = re.search(r"^; outer_wall_speed = (\d*\.?\d+)", text, re.M)
    if header:
        speed = float(header.group(1)) * 60
        for value, count in seen.items():
            if abs(value - speed) < 0.5 and count >= need:
                return value
    if seen:
        value, count = seen.most_common(1)[0]
        if count >= need:
            return value
    raise ValueError("found no wall speed line to change: slice with one wall and spiral mode")


def ramp(sliced_bytes: bytes, start: float, end: float, plate: int = 1) -> tuple[bytes, dict]:
    """Give each layer above the first its own wall speed, so flow rises in a straight line with height."""
    start, end = float(start), float(end)
    if not start > 0:
        raise ValueError("start must be above 0")
    if not start < end < math.inf:
        raise ValueError("end must be above start")
    name = f"Metadata/plate_{plate}.gcode"
    with _open(sliced_bytes, f"the file is not a sliced 3MF: it has no {name}") as z:
        if name not in z.namelist():
            raise ValueError(f"the file has no {name}: it is not sliced, or the plate number is wrong")
        text = z.read(name).decode("utf-8")
        lines = text.splitlines(keepends=True)
        bare = [line.rstrip("\r\n") for line in lines]
        layers = _layers(bare)
        if len(layers) < 2:
            raise ValueError("found no wall speed line to change: slice with one wall and spiral mode")
        height, above, moves = layers[-1][0], layers[1:], _moves(bare)
        diameter = re.search(r"^; filament_diameter\s*[:=]\s*(\d*\.?\d+)", text, re.M)
        area = math.pi * (float(diameter.group(1)) if diameter else FILAMENT_MM) ** 2 / 4
        wall = _wall_speed(text, bare, above, moves)
        per_mm = [moves[n][1] * area / moves[n][0] for z_mm, numbers in above
                  if WALL_BAND[0] * height <= z_mm <= WALL_BAND[1] * height
                  for n in numbers if moves[n] and moves[n][0] > WALL_MOVE_MM]
        if not per_mm:
            raise ValueError("found no wall moves to measure in the middle of the tower")
        volume = statistics.median(per_mm)
        done, changed, seconds = 0, 0, 0.0
        for z_mm, numbers in above:
            new = round((start + (end - start) * z_mm / height) / volume * 60)
            feed, hit = None, False
            for n in numbers:
                found = _SPEED_LINE.match(bare[n])
                if found and abs(float(found.group(1)) - wall) < 0.5:
                    lines[n] = f"G1 F{new}" + lines[n][len(bare[n]):]
                    feed, hit, changed = new, True, changed + 1
                    continue
                if bare[n].startswith("G1 "):
                    words = dict(_WORD.findall(bare[n].split(";")[0]))
                    feed = float(words["F"]) if "F" in words else feed
                if moves[n] and feed:
                    seconds += moves[n][0] / feed * 60
            done += hit
        if done < ENOUGH * len(above):
            raise ValueError(f"only {done} of {len(above)} layers have a wall speed line")
        gcode = "".join(lines).encode("utf-8")
        new_entries = {name: gcode}
        if f"{name}.md5" in z.namelist():
            new_entries[f"{name}.md5"] = hashlib.md5(gcode).hexdigest().upper().encode("ascii")
        data = _rewrite(z, new_entries)
    return data, {"layers": len(layers), "speed_lines_changed": changed, "mm3_per_mm": round(volume, 4),
                  "start_mm3s": start, "end_mm3s": end, "wall_minutes": round(seconds / 60, 1)}


def _setting_on(text: str, key: str) -> bool | None:
    found = re.search(rf"^; {key} = (\d)", text, re.M)
    return found.group(1) != "0" if found else None


def check(text: str) -> dict:
    """What a sliced max flow tower really does: its flow by height, and what would take the nozzle off it."""
    rows = tower.gcode_flow(text)
    (first, z0, f0), (last, z1, f1) = rows[CHECK_FROM - 1], rows[-1]
    if f1 <= f0 or z1 <= z0:
        raise ValueError("this is not a flow tower: flow does not rise with height")
    worst = max(abs(flow - (f0 + (f1 - f0) * (z - z0) / (z1 - z0))) for _, z, flow in rows[CHECK_FROM - 1:])
    table = [r for r in rows[:-1] if r[0] % TABLE_EVERY == 0] + [rows[-1]]
    return {
        "layers": last,
        "start_mm3s": round(f0, 2),
        "end_mm3s": round(f1, 2),
        "straight": worst <= STRAIGHT_TOL,
        "worst_off_mm3s": round(worst, 2),
        "rise_per_layer": round((f1 - f0) / (last - first), 3),
        "clump_check": _setting_on(text, "enable_wrapping_detection"),
        "prime_tower": _setting_on(text, "enable_prime_tower"),
        "timelapse": _setting_on(text, "timelapse_type"),
        "table": [{"layer": n, "height_mm": round(z, 2), "mm3s": round(flow, 2)} for n, z, flow in table],
    }


def _test_tiles(model_bytes: bytes) -> list[dict]:
    """Every object of a flow rate test model: its name, label, mesh and vertex positions on the plate."""
    wrong = "the model file has no flowrate objects"
    with _open(model_bytes, "the model file is not a 3MF") as z:
        if _MODEL not in z.namelist():
            raise ValueError(wrong)
        text = z.read(_MODEL).decode("utf-8")
    moves = {}
    for item in re.findall(r"<item\b[^>]*>", text):
        found = dict(re.findall(r'([\w:]+)="([^"]*)"', item))
        if "transform" in found:
            moves[found.get("objectid")] = [float(v) for v in found["transform"].split()]
    objects = [(dict(re.findall(r'([\w:]+)="([^"]*)"', head)), body)
               for head, body in re.findall(r"<object\b([^>]*)>(.*?)</object>", text, re.S)]
    if not any(a.get("name", "").startswith(TILE_PREFIX) for a, _ in objects):
        raise ValueError(wrong)
    tiles = []
    for attrs, body in objects:
        name = attrs.get("name", "")
        found = re.fullmatch(TILE_PREFIX + r"(m?)(\d{1,2})", name)
        if not found:
            raise ValueError(f"the object name '{name}' is not {TILE_PREFIX}<n> or {TILE_PREFIX}m<n>")
        mesh = re.search(r"<mesh>.*?</mesh>", body, re.S)
        points = [tuple(map(float, v)) for v in _VERTEX.findall(mesh.group(0))] if mesh else []
        if not points:
            raise ValueError(f"the object '{name}' has no mesh")
        move = moves.get(attrs.get("id"))
        if move:
            points = [tuple(x * move[i] + y * move[3 + i] + z * move[6 + i] + move[9 + i] for i in range(3))
                      for x, y, z in points]
        percent = -int(found.group(2)) if found.group(1) else int(found.group(2))
        tiles.append({"name": name, "label": str(percent), "rank": (abs(percent), -percent), "percent": percent,
                      "mesh": mesh.group(0), "points": points})
    return tiles


def _box(points) -> tuple[list[float], list[float]]:
    """(centre, size) of some points, one value per axis."""
    axes = list(zip(*points))
    return [(min(a) + max(a)) / 2 for a in axes], [max(a) - min(a) for a in axes]


def _rows(tiles: list[dict], depth: float) -> list[list[str]]:
    """Labels in rows from back to front, each left to right. Tiles under half a tile apart share a row."""
    rows: list[list[dict]] = []
    for tile in sorted(tiles, key=lambda t: -t["y"]):
        if rows and rows[-1][0]["y"] - tile["y"] < depth / 2:
            rows[-1].append(tile)
        else:
            rows.append([tile])
    return [[t["label"] for t in sorted(row, key=lambda t: t["x"])] for row in rows]


def _tile_speeds(project: dict, cap: int) -> dict[str, list[int]]:
    """Each infill speed of the preset, one per extruder variant, held to the cap."""
    out = {}
    for key in TILE_SPEEDS:
        value = project.get(key)
        try:
            out[key] = [math.floor(min(float(v), cap)) for v in (value if isinstance(value, list) else [value])]
        except (TypeError, ValueError):
            raise ValueError(f"not a 3MF project (no usable {key})") from None
        if not out[key]:
            raise ValueError(f"not a 3MF project (no usable {key})")
    return out


def _printable_box(points: list[tuple[float, ...]]) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) of the box around some plate points."""
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def _tile_area(project: dict, bed: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """The part of the plate every nozzle reaches: the extruder areas intersected, or the bed box when there are none."""
    value = project.get("extruder_printable_area")
    if value is None or value == []:
        return bed
    wrong = "not a 3MF project (extruder_printable_area is not readable)"
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        raise ValueError(wrong)
    try:
        boxes = [_printable_box([tuple(float(v) for v in point.split("x")) for point in entry.split(",")])
                 for entry in value]
    except ValueError:
        raise ValueError(wrong) from None
    area = (max(b[0] for b in boxes), max(b[1] for b in boxes), min(b[2] for b in boxes), min(b[3] for b in boxes))
    if area[0] >= area[2] or area[1] >= area[3]:
        raise ValueError(wrong)
    return area


def _face_box(points: list[tuple[float, float, float]]) -> tuple[float, float, float, float]:
    """A tile's raised face without its label tab, (x0, y0, x1, y1) in the tile's own millimetres."""
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    if y1 - y0 <= FACE_DEPTH_MM:
        return x0, y0, x1, y1
    # the tab is the side whose vertices span the smaller x range
    low = [p[0] for p in points if p[1] - y0 < 0.5]
    high = [p[0] for p in points if y1 - p[1] < 0.5]
    if max(high) - min(high) < max(low) - min(low):
        return x0, y0, x1, y0 + FACE_DEPTH_MM
    if max(low) - min(low) < max(high) - min(high):
        return x0, y1 - FACE_DEPTH_MM, x1, y1
    return x0, y0, x1, y1


def _check_placement(centres, sizes: list[tuple[float, float]],
                     bed: tuple[float, float, float, float]) -> list[tuple[float, float]]:
    """The placed centres, checked: one per tile, every tile on the bed, no two tiles overlapping."""
    if len(centres) != len(sizes):
        raise ValueError(f"the tile placement is not usable: expected {len(sizes)} centres, got {len(centres)}")
    rects = []
    for (x, y), (w, d) in zip(centres, sizes):
        x, y = float(x), float(y)
        if x - w / 2 < bed[0] or x + w / 2 > bed[2] or y - d / 2 < bed[1] or y + d / 2 > bed[3]:
            raise ValueError(f"the tile placement is not usable: a tile at ({x:g}, {y:g}) leaves the printable area")
        rects.append((x, y, w, d))
    for i, (x, y, w, d) in enumerate(rects):
        for ox, oy, ow, od in rects[i + 1:]:
            if abs(x - ox) < (w + ow) / 2 and abs(y - oy) < (d + od) / 2:
                raise ValueError("the tile placement is not usable: two tiles overlap")
    return [(x, y) for x, y, _, _ in rects]


def flow_tiles(project_bytes: bytes, model_bytes: bytes, nozzle_mm: float, max_flow_mm3s: float,
               place: Callable[..., list | None] | None = None) -> tuple[bytes, dict]:
    """A new project with the flow rate test tiles on plate 1, set as the slicer's own flow rate test sets them.

    place, when given, picks each tile's centre: it gets the tile sizes in priority order and returns the centres,
    or None to keep the centred block.
    """
    max_flow_mm3s = float(max_flow_mm3s)
    if not 0 < max_flow_mm3s < math.inf:
        raise ValueError("max_flow_mm3s must be above 0")

    def rates(project, _used, width, layer, tiles):
        cap = math.floor(max_flow_mm3s / (width * layer) + 1e-9)
        if cap < 1:
            raise ValueError("max_flow_mm3s is too low for this nozzle: the speed would be under 1 mm/s")
        speeds = _tile_speeds(project, cap)
        shared = {key: ",".join(map(str, value)) for key, value in speeds.items()}
        flows = [f"{1 + tile['percent'] / 100:.2f}" for tile in tiles]
        return ([shared | {"print_flow_ratio": flow} for flow in flows], [{"flow_ratio": float(flow)} for flow in flows],
                {"top_speed": max(speeds["top_surface_speed"])})

    return _tile_project(project_bytes, nozzle_mm, place, lambda: _test_tiles(model_bytes), rates)


def spread_order(count: int, shuffle: int) -> list[int]:
    """Which place each tile gets, so that speed does not rise with place. Another shuffle gives another order."""
    rng, middle = random.Random(0), (count - 1) / 2
    drawn = dict.fromkeys(tuple(rng.sample(range(count), count)) for _ in range(_LAYOUTS))
    ranked = sorted(drawn, key=lambda order: abs(sum((i - middle) * (at - middle) for i, at in enumerate(order))))
    return list(ranked[shuffle % len(ranked)])


def speed_tiles(project_bytes: bytes, speeds, nozzle_mm: float, flow_ratio: float, shuffle: int = 0,
                place: Callable[..., list | None] | None = None) -> tuple[bytes, dict]:
    """A new project whose tiles differ only in the volumetric speed of their solid and top layers."""
    try:
        values = sorted(round(float(v), 1) for v in speeds)
    except (TypeError, ValueError):
        raise ValueError("speeds is a list of volumetric speeds in mm3/s, such as [8, 10, 12]") from None
    low, high = SPEED_COUNT
    if not low <= len(values) <= high or len(set(values)) != len(values):
        raise ValueError(f"give {low} to {high} different speeds, at least 0.1 mm3/s apart")
    if not SPEED_RANGE[0] <= values[0] <= values[-1] <= SPEED_RANGE[1]:
        raise ValueError(f"each speed is {SPEED_RANGE[0]:g} to {SPEED_RANGE[1]:g} mm3/s")
    flow_ratio = float(flow_ratio)
    if not 0.5 <= flow_ratio <= 1.5:
        raise ValueError("flow_ratio is the ratio to print every tile at, such as 0.98")

    digits = 0 if all(value == int(value) for value in values) else 1

    def tiles():
        made = []
        for value, at in zip(values, spread_order(len(values), int(shuffle))):
            label = f"{value:.{digits}f}"
            mesh, points = tile_shapes.mesh(label, at)
            made.append({"name": SPEED_PREFIX + label, "label": label, "rank": at, "speed": value,
                         "mesh": mesh, "points": points})
        return made

    def rates(project, used, width, layer, made):
        section = layer * (width - layer * (1 - math.pi / 4)) * flow_ratio  # the slicer's own line shape: round at both sides
        lines = {tile["speed"]: round(tile["speed"] / section, 1) for tile in made}
        slow = lines[values[0]]
        variants = len(_tile_speeds(project, slow)["top_surface_speed"])
        shared = {key: ",".join([f"{slow:g}"] * variants) for key in SLOW_SPEEDS} | {"print_flow_ratio": "1"}
        cap = round(values[-1] * CAP_ROOM, 1)
        _set_filament(project, used, "filament_flow_ratio", lambda _: f"{flow_ratio:g}")
        _set_filament(project, used, "filament_max_volumetric_speed", lambda old: f"{max(float(old), cap):g}")
        _set_filament(project, used, "slow_down_layer_time", lambda _: "0")
        for key in FIRST_SPEEDS:
            if isinstance(project.get(key), list):
                project[key] = [f"{min(float(v), slow):g}" for v in project[key]]
        return ([shared | {key: ",".join([f"{lines[t['speed']]:g}"] * variants) for key in TILE_SPEEDS} for t in made],
                [{"mm3s": t["speed"], "speed_mm_s": lines[t["speed"]]} for t in made],
                {"top_speed": lines[values[-1]], "flow_ratio": flow_ratio, "unit": "mm3/s"})

    return _tile_project(project_bytes, nozzle_mm, place, tiles, rates)


def _set_filament(project: dict, used: str, key: str, new: Callable[[str], str]) -> None:
    """Change one setting of the filament in use, for every extruder variant it is listed under."""
    old, owner = project.get(key), project.get("filament_self_index")
    if not isinstance(old, list) or not old:
        raise ValueError(f"not a 3MF project (no usable {key})")
    if not isinstance(owner, list) or len(owner) != len(old):
        owner = [str(i + 1) for i in range(len(old))]
    if used not in owner:
        raise ValueError(f"not a 3MF project ({key} has no value for filament {used})")
    try:
        project[key] = [new(value) if who == used else value for value, who in zip(old, owner)]
    except (TypeError, ValueError):
        raise ValueError(f"not a 3MF project (no usable {key})") from None
    if project[key] != old:
        _mark_different(project, int(used), [key])


def _mark_different(project: dict, at: int, keys: list[str]) -> None:
    """The slicer keeps a value over its preset's only when the project lists it as different. Entry 0 is the print preset."""
    differs = project.get("different_settings_to_system")
    if isinstance(differs, list) and at < len(differs) and keys:
        differs[at] = ";".join(sorted(set(filter(None, differs[at].split(";"))) | set(keys)))


def open_project(project_bytes: bytes) -> tuple[dict[str, bytes], str, str]:
    """An unsliced project: the entries a rebuilt one keeps, its model text and its model settings text."""
    wrong = "not a 3MF project"
    with _open(project_bytes, wrong) as z:
        names = z.namelist()
        if not {PROJECT, _MODEL, _MODEL_SETTINGS} <= set(names):
            raise ValueError(wrong)
        if any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in names):
            raise ValueError("this file is already sliced: give the project file")
        entries = {n: z.read(n) for n in _KEPT if n in names}
        old_model = z.read(_MODEL).decode("utf-8")
        old_settings = z.read(_MODEL_SETTINGS).decode("utf-8")
    return entries, old_model, old_settings


def new_parts() -> dict[str, list[str]]:
    return {"resources": [], "items": [], "configs": [], "instances": [], "rels": []}


def add_object(entries: dict, parts: dict, name: str, mesh: str, scale, at, settings: dict) -> None:
    """Add one object: its mesh file to entries, and its lines of the joined files to parts."""
    i = len(parts["items"])
    mesh_id, object_id = 2 * i + 1, 2 * i + 2
    path = f"3D/Objects/object_{mesh_id}.model"
    entries[path] = (
        f'{_HEAD}<model unit="millimeter" xml:lang="en-US" {_NS}>\n'
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n'
        f'  <object id="{mesh_id}" p:UUID="{mesh_id << 16:08x}-81cb-4c03-9d28-80fed5dfa1dc" type="model">\n'
        f'   {mesh}\n  </object>\n </resources>\n <build/>\n</model>\n').encode("utf-8")
    parts["resources"].append(
        f'  <object id="{object_id}" p:UUID="{object_id:08x}-61cb-4c03-9d28-80fed5dfa1dc" type="model">\n'
        f'   <components>\n    <component p:path="/{path}" objectid="{mesh_id}" '
        f'p:UUID="{mesh_id << 16:08x}-b206-40ff-9872-83e8017abed1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
        '   </components>\n  </object>\n')
    parts["items"].append(
        f'  <item objectid="{object_id}" p:UUID="{object_id:08x}-b1ec-4553-aec9-835e5b724bb4" '
        f'transform="{scale[0]:.6g} 0 0 0 {scale[1]:.6g} 0 0 0 {scale[2]:.6g} '
        f'{at[0]:.6f} {at[1]:.6f} {at[2]:.6f}" printable="1"/>\n')
    parts["rels"].append(f' <Relationship Target="/{path}" Id="rel-{i + 1}" Type="{_REL_TYPE}"/>\n')
    faces = mesh.count("<triangle ")
    parts["configs"].append(
        f'  <object id="{object_id}">\n'
        + "".join(f'    <metadata key="{k}" value="{v}"/>\n' for k, v in settings.items())
        + f'    <metadata face_count="{faces}"/>\n    <part id="{mesh_id}" subtype="normal_part">\n'
        f'      <metadata key="name" value="{name}"/>\n'
        '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
        f'      <mesh_stat face_count="{faces}" edges_fixed="0" degenerate_facets="0" facets_removed="0" '
        'facets_reversed="0" backwards_edges="0"/>\n    </part>\n  </object>\n')
    parts["instances"].append(
        f'    <model_instance>\n      <metadata key="object_id" value="{object_id}"/>\n'
        '      <metadata key="instance_id" value="0"/>\n'
        f'      <metadata key="identify_id" value="{101 + i}"/>\n    </model_instance>\n')


def join_objects(entries: dict, parts: dict, old_model: str, old_settings: str) -> None:
    """Write the files that tie the added objects together, on the old project's one plate."""
    # the slicer reads the project's settings only from a file that names it as the application
    application = re.search(r'<metadata name="Application">[^<]*</metadata>', old_model)
    entries[_MODEL] = (
        f'{_HEAD}<model unit="millimeter" xml:lang="en-US" {_NS}>\n'
        + (f" {application.group(0)}\n" if application else "")
        + ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n' + "".join(parts["resources"])
        + ' </resources>\n <build p:UUID="2c7c17d8-22b5-4d84-8835-1976022ea369">\n' + "".join(parts["items"])
        + " </build>\n</model>\n").encode("utf-8")
    plate = re.search(r"  <plate>.*?</plate>\n", old_settings, re.S)
    plate = plate.group(0) if plate else '  <plate>\n    <metadata key="plater_id" value="1"/>\n  </plate>\n'
    plate = re.sub(r'\s*<metadata key="(?:thumbnail[a-z_]*|top_file|pick_file)"[^>]*/>', "", plate)
    plate = re.sub(r" *<model_instance>.*?</model_instance>\n", "", plate, flags=re.S)
    plate = plate.replace("  </plate>", "".join(parts["instances"]) + "  </plate>")
    entries[_MODEL_SETTINGS] = (f"{_HEAD}<config>\n" + "".join(parts["configs"]) + plate + "</config>\n").encode("utf-8")
    relationships = f'{_HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
    entries["3D/_rels/3dmodel.model.rels"] = (relationships + "".join(parts["rels"]) + "</Relationships>\n").encode("utf-8")
    entries["_rels/.rels"] = (
        f'{relationships} <Relationship Target="/{_MODEL}" Id="rel-1" Type="{_REL_TYPE}"/>\n'
        "</Relationships>\n").encode("utf-8")


def packed(entries: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return out.getvalue()


def _tile_project(project_bytes: bytes, nozzle_mm: float, place, make: Callable[[], list[dict]],
                  rates: Callable) -> tuple[bytes, dict]:
    """The project of a plate of test tiles. rates gives each tile's own settings, its report entries and the plate's."""
    nozzle_mm = float(nozzle_mm)
    if not NOZZLE_MM[0] <= nozzle_mm <= NOZZLE_MM[1]:
        raise ValueError(f"nozzle_mm is the nozzle diameter, {NOZZLE_MM[0]:g} to {NOZZLE_MM[1]:g}")
    entries, old_model, old_settings = open_project(project_bytes)
    try:
        project = json.loads(entries[PROJECT].decode("utf-8"))
        bed = [tuple(float(v) for v in point.split("x")) for point in project["printable_area"]]
        (bed_x, bed_y), _ = _box(bed)
        first_set = float(project["initial_layer_print_height"])
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError(f"not a 3MF project ({PROJECT} lacks the bed size or the first layer)") from None
    bed_box = _printable_box(bed)
    area = _tile_area(project, bed_box)
    base = re.findall(r"<object id=.*?</object>", old_settings, re.S)
    if len(base) != 1:
        raise ValueError("the project must hold one object")
    part = re.search(r'<part [^>]*subtype="normal_part".*?</part>', base[0], re.S)
    extruder = r'<metadata key="extruder" value="(\d+)"'
    used = (part and re.search(extruder, part.group(0))) or re.search(extruder, base[0])
    used = used.group(1) if used else "1"
    tiles = make()

    layer = round(nozzle_mm / 2, 3)
    first = max(first_set, layer)
    height = first + TILE_LAYERS_ABOVE_FIRST * layer
    height_mm = round(height, 3)
    z_scale = height / TILE_MODEL_HEIGHT_MM
    xy_scale = nozzle_mm / TILE_MODEL_NOZZLE_MM
    if xy_scale <= TILE_GROW_ABOVE:
        xy_scale = 1.0
    width = round(nozzle_mm * 1.2, 3)
    before = json.loads(json.dumps(project))
    own, entry, facts = rates(project, used, width, layer, tiles)
    variants = len(_tile_speeds(project, 1)["top_surface_speed"])
    common = {
        "wall_loops": "3", "top_one_wall_type": "topmost", "sparse_infill_density": "35%",
        "top_area_threshold": "100%", "bottom_shell_layers": "1", "top_shell_layers": "5", "detect_thin_wall": "1",
        "filter_out_gap_fill": "0", "sparse_infill_pattern": "zig-zag", "top_surface_line_width": f"{width:g}",
        "internal_solid_infill_line_width": f"{width:g}", "top_surface_pattern": "monotonic",
        "infill_direction": "45", "ironing_type": "no ironing",
    }
    common["top_solid_infill_flow_ratio"] = ",".join(["1"] * variants)

    (mid_x, mid_y, _), _ = _box([p for t in tiles for p in t["points"]])
    boxes = [_box(tile["points"]) for tile in tiles]
    spots = None
    if place is not None:
        by_priority = sorted(range(len(tiles)), key=lambda i: tiles[i]["rank"])
        ranked = [(boxes[i][1][0] * xy_scale, boxes[i][1][1] * xy_scale) for i in by_priority]
        found = place(ranked, area, height_mm, width, float(TILE_LINE_ANGLE))
        if found is not None:
            checked = _check_placement(found, ranked, bed_box)
            spots = {i: checked[k] for k, i in enumerate(by_priority)}
    parts, report, depths = new_parts(), [], []
    for i, tile in enumerate(tiles):
        (cx, cy, cz), size = boxes[i]
        moved = iter(tile["points"])
        mesh = _VERTEX.sub(lambda _: '<vertex x="%.6f" y="%.6f" z="%.6f"' % tuple(
            v - c for v, c in zip(next(moved), (cx, cy, cz))), tile["mesh"])
        if spots is not None:
            x, y = spots[i]
        else:
            x, y = bed_x + (cx - mid_x) * xy_scale, bed_y + (cy - mid_y) * xy_scale
        fx0, fy0, fx1, fy1 = _face_box(tile["points"])
        face = [[round(x + (px - cx) * xy_scale, 3), round(y + (py - cy) * xy_scale, 3)]
                for px, py in ((fx0, fy0), (fx1, fy0), (fx1, fy1), (fx0, fy1))]
        add_object(entries, parts, tile["name"], mesh, (xy_scale, xy_scale, z_scale), (x, y, size[2] / 2 * z_scale),
                   {"name": tile["name"], "extruder": used} | common | own[i])
        report.append({"label": tile["label"], **entry[i], "x": round(x, 3), "y": round(y, 3),
                       "size": [round(size[0] * xy_scale, 3), round(size[1] * xy_scale, 3)], "face": face})
        depths.append(size[1] * xy_scale)

    join_objects(entries, parts, old_model, old_settings)

    changes = {"layer_height": f"{layer:g}", "initial_layer_print_height": f"{first:g}",
               "reduce_crossing_wall": "1"} | QUIET
    project.update(changes)
    _mark_different(project, 0, [k for k in (*changes, *FIRST_SPEEDS) if project.get(k) != before.get(k)])
    entries[PROJECT] = json.dumps(project, indent=4).encode("utf-8")

    return packed(entries), {
        "tiles": report, "layer_height": layer, "first_layer": first, "z_scale": round(z_scale, 4),
        "xy_scale": round(xy_scale, 4), **facts,
        "layout": _rows(report, min(depths)),
        "line_mm": width, "line_angle": TILE_LINE_ANGLE, "height": height_mm,
        "printer_model": project.get("printer_model") or "", "area": list(area), "placed": spots is not None,
    }
