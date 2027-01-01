"""tools/print_tuning.py: read a sliced file for a bad spot or a tower, rank a tower's steps, and build the file of a
tower or of the flow rate test tiles. Read, set and test the purge of color changes."""

from __future__ import annotations

import json
import logging

from camera import plate_view
from photo import purge, source, stops, temp_tower, tower_build

log = logging.getLogger("bambu_mcp." + __name__)


def compare_gcode_stops(gcode_file: str, box: list[float], z_low: float = 0.0, z_high: float = 0.0,
                        plate: int = 1, short_hop_mm: float = stops.SHORT_HOP_MM) -> dict:
    """
    Compare what the nozzle did in one area of a sliced print with the rest of it: stops and filament laid.

    WHEN to use: one spot of a finished print is rough, stringy or lumpy and the rest is fine, and you
    want to know if the tool path explains it. Load the ``print-flaw-tune`` skill first: it says how to
    choose the box and what to change. This tool reads a file. It sends nothing to a printer.

    Args:
        gcode_file: File name of the sliced file that was printed, a ``.gcode`` or a sliced ``.3mf``,
            uploaded to ``/api/upload_file_to_host``.
        box: The area, ``[x_min, y_min, x_max, y_max]`` in bed millimetres as the G-code has them. A
            plate's ``bbox_objects`` from ``get_project_info`` are in the same coordinates.
        z_low: Count only above this height in mm. Default 0.
        z_high: Count only up to this height in mm. Default 0, the top of the print.
        plate: Plate number inside a sliced 3MF. Default 1. Not used for a ``.gcode`` file.
        short_hop_mm: A stop whose travel is under this many mm counts as a short hop. Default 5.

    Returns:
        ``area`` and ``rest``, each ``{"extruded_m", "stops", "stops_per_m", "short_hop_stops",
        "filament_mm_per_mm", "mm_per_s"}``. A stop is one pull back with its wipe and travel. ``stop_ratio``
        is area over rest in stops per metre, null when the rest never stops. ``plastic_ratio`` is area over
        rest in filament per mm. ``points_to`` is "starts and stops", "more plastic" or "not the path". It
        reads what the file asks for, not what the filament did, so treat it as likely until a test print.
        ``{"error": ...}`` for a missing file, a 3MF with no such plate, a bad box, a file with absolute
        extrusion, or a box or height range with no filament in it.
    """
    try:
        if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
            raise ValueError("plate is a whole number from 1")
        text = stops.gcode_text(source.find(gcode_file).read_bytes(), plate)
        result = stops.compare(text, box, z_low, z_high, short_hop_mm)
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("compare_gcode_stops: area_stops=%d stop_ratio=%s plastic_ratio=%s", result["area"]["stops"],
             result["stop_ratio"], result["plastic_ratio"])
    return result


def read_temperature_tower(gcode_file: str, plate: int = 1) -> dict:
    """
    Read a sliced temperature tower and report the nozzle temperature of every step, from the bed up.

    WHEN to use: before printing a temperature tower, to prove the file changes temperature where and how
    you meant, and after it, to know which height is which temperature. Load the ``temperature-tower`` skill
    first. This tool reads a file. It sends nothing to a printer.

    Args:
        gcode_file: File name of the sliced tower, a ``.gcode`` or a sliced ``.3mf``, uploaded to
            ``/api/upload_file_to_host``.
        plate: Plate number inside a sliced 3MF. Default 1. Not used for a ``.gcode`` file.

    Returns:
        ``steps``, bottom first, each ``{"temp_c", "z_from", "z_to", "layers", "height_mm"}``. ``bottom_c``
        and ``top_c`` are the first and last step. ``order`` is "warmer up", "cooler up" or "mixed".
        ``step_c`` is the change per step, null when the steps differ. ``even_heights`` is false when the
        tallest and shortest step differ by more than 0.5 mm. ``clump_check`` is true when the slice
        has the nozzle clump check on (``enable_wrapping_detection``), false when off, null when the file
        does not say: the check parks the nozzle, and soft filament leaves blobs that are not from the
        temperature. ``{"error": ...}`` for a missing file, a 3MF
        with no such plate, a file with no layer heights, or a file that prints at one temperature.
    """
    try:
        if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
            raise ValueError("plate is a whole number from 1")
        result = temp_tower.steps(stops.gcode_text(source.find(gcode_file).read_bytes(), plate))
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("read_temperature_tower: steps=%d order=%s step_c=%s", len(result["steps"]), result["order"],
             result["step_c"])
    return result


def rank_temperature_tower(ratings: list[dict], flexible: bool = False) -> dict:
    """
    Rank the rated steps of a printed temperature tower by a fixed rule and name the temperature to use.

    WHEN to use: after someone has looked at a printed temperature tower and given each step four marks.
    Load the ``temperature-tower`` skill first: it says how to give the marks. The same marks always give
    the same pick. This tool only does arithmetic. It reads no file and sends nothing to a printer.

    Args:
        ratings: One dict per step: ``temp_c`` and ``z_from`` (the step's start height in mm, both from
            ``read_temperature_tower``), and ``stringing``, ``bridge``, ``overhang`` and ``walls``, each a
            whole number from 0 (clean) to 3 (bad).
        flexible: True for a soft filament such as TPU. A tall soft tower sways, so the ``overhang`` and
            ``walls`` marks of a step that starts 20 mm up or higher are not counted. Default False.

    Returns:
        ``ranked``, best first, each ``{"temp_c", "z_from", "score", "not_counted"}``. The score is 3 x
        stringing + 3 x bridge + 2 x overhang + walls, lowest wins, and the hotter step wins a tie.
        ``pick_c`` and ``runner_up_c``. ``close`` is true when the runner-up is within 1 point: print a
        short tower of those steps before trusting the pick. ``at_edge`` is true when the pick is the
        bottom or top step: the best temperature may lie outside the tower. ``{"error": ...}`` for fewer
        than two steps, a missing field, a mark outside 0 to 3, or a temperature rated twice.
    """
    try:
        result = temp_tower.rank(ratings, bool(flexible))
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}
    log.info("rank_temperature_tower: steps=%d pick_c=%s close=%s at_edge=%s", len(result["ranked"]),
             result["pick_c"], result["close"], result["at_edge"])
    return result


def _write_new(name: str, data: bytes) -> str:
    """Write a new file into the uploads folder. An existing one is never overwritten."""
    from api_server import _safe_upload_path
    path = _safe_upload_path(name)
    if path is None:
        raise ValueError(f"'{name}' is not a name this server can write")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "xb") as out:
            out.write(data)
    except FileExistsError:
        raise ValueError(f"{path.name} already exists: remove it or upload under another name") from None
    return path.name


def _stem(name: str) -> str:
    for end in (".gcode.3mf", ".3mf"):
        if name.lower().endswith(end):
            return name[:-len(end)]
    return name


def plan_calibration_tower(kind: str, nozzle_mm: float, start: float, end: float, step: float = 0) -> dict:
    """
    Plan a temperature tower or a max flow tower: the slicer settings it needs and its size.

    WHEN to use: before building a calibration tower. Then ``apply_slice_settings`` writes the settings into
    the project file. For temperature load the ``temperature-tower`` skill first, for max flow the
    ``flow-tile-judge`` skill. This tool only does arithmetic. It reads no file and sends nothing to a printer.

    Args:
        kind: "temperature" or "max_flow".
        nozzle_mm: Nozzle diameter. It sets the layer height and line width of a max flow tower.
        start: Temperature in C of the bottom step, or flow in mm3/s at the bottom.
        end: Temperature of the top step, or flow at the top. A temperature may go down, a flow may not.
        step: Degrees C per step. Default 0, which means 5. Not used for max_flow.

    Returns:
        ``kind``, ``settings`` (setting name to value) and ``notes``. A temperature tower adds
        ``layer_change_gcode`` (the line that sets the temperature by height), ``steps``, ``height_mm``,
        ``bottom_c``, ``top_c`` and ``order``. A max flow tower adds ``layers``, ``height_mm``,
        ``start_mm3s``, ``end_mm3s`` and ``rise_per_mm``. ``{"error": ...}`` for another kind, equal ends,
        a range that is not a whole number of steps, fewer than two steps, or a flow that does not rise
        from above 0.
    """
    try:
        result = tower_build.plan(kind, nozzle_mm, start, end, None if step == 0 else step)
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}
    log.info("plan_calibration_tower: kind=%s height_mm=%s", result["kind"], result["height_mm"])
    return result


def apply_slice_settings(project_file: str, settings: dict, layer_change_gcode: str = "") -> dict:
    """
    Write slicer settings into a copy of a project 3MF, so it can be sliced with no slicer window.

    WHEN to use: after ``plan_calibration_tower``, on a project that already holds the tower model with the
    printer, nozzle and filament preset. It changes a project file, not a sliced one. It makes a new file on
    this server and sends nothing to a printer.

    Args:
        project_file: File name of an unsliced ``.3mf`` project, uploaded to ``/api/upload_file_to_host``.
        settings: Setting name to one value. Where the project holds one value per extruder or filament,
            all of them get it.
        layer_change_gcode: A line to add to the project's layer change G-code, once. Default "", none.

    Returns:
        ``file``, the new ``<name>.planned.3mf``. ``changed`` maps each key to ``[old, new]``, ``unchanged``
        lists keys that already had the value, and ``missing`` keys the project does not have, which are
        not added: check that list. ``{"error": ...}`` for a missing file, a file that is not a project, a
        sliced file, a value that is not a text or number, or a ``.planned.3mf`` that already exists.
    """
    try:
        path = source.find(project_file)
        data, result = tower_build.apply_settings(path.read_bytes(), settings, layer_change_gcode)
        name = _write_new(f"{_stem(path.name)}.planned.3mf", data)
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("apply_slice_settings: changed=%d missing=%d", len(result["changed"]), len(result["missing"]))
    return {"file": name, **result}


def ramp_flow_tower(gcode_file: str, start: float, end: float, plate: int = 1) -> dict:
    """
    Turn a sliced one-wall vase into a max flow tower: each layer's wall speed is set so flow rises with height.

    WHEN to use: after slicing the planned max flow project. Then check the new file with ``read_flow_tower``.
    Load the ``flow-tile-judge`` skill first. It makes a new file on this server and sends nothing to a printer.

    Args:
        gcode_file: File name of the sliced ``.3mf``, uploaded to ``/api/upload_file_to_host``. It is sliced
            with one wall and spiral mode, every layer at one wall speed.
        start: Flow in mm3/s at height 0.
        end: Flow in mm3/s at the top.
        plate: Plate number inside the 3MF. Default 1.

    Returns:
        ``file``, the new ``<name>.ramped.gcode.3mf``, with ``layers``, ``speed_lines_changed``,
        ``mm3_per_mm`` (measured from the wall), ``start_mm3s``, ``end_mm3s`` and ``wall_minutes`` (above
        the first layer). The first layer is not changed. The slicer's time estimate is not updated.
        ``{"error": ...}`` for a missing file, no such plate, an end not above start, a file with no wall
        speed line (not a spiral vase, or already ramped), or a ``.ramped.gcode.3mf`` that already exists.
    """
    try:
        if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
            raise ValueError("plate is a whole number from 1")
        path = source.find(gcode_file)
        data, info = tower_build.ramp(path.read_bytes(), start, end, plate)
        name = _write_new(f"{_stem(path.name)}.ramped.gcode.3mf", data)
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("ramp_flow_tower: layers=%d speed_lines=%d", info["layers"], info["speed_lines_changed"])
    return {"file": name, **info}


def read_flow_tower(gcode_file: str, plate: int = 1) -> dict:
    """
    Read a sliced max flow tower and report the flow it really asks for, by height.

    WHEN to use: on the ramped file before it is printed, to prove the flow rises in a straight line over the
    range you meant and nothing takes the nozzle off the part. To turn a printed tower's break into a limit
    use ``judge_flow_tower``. This tool reads a file. It sends nothing to a printer.

    Args:
        gcode_file: File name of the sliced tower, a ``.gcode`` or a sliced ``.3mf``, uploaded to
            ``/api/upload_file_to_host``.
        plate: Plate number inside a sliced 3MF. Default 1. Not used for a ``.gcode`` file.

    Returns:
        ``layers``, ``start_mm3s`` (at layer 3, over the base), ``end_mm3s``, ``straight``,
        ``worst_off_mm3s``, ``rise_per_layer``, and ``table`` (``layer``, ``height_mm``, ``mm3s`` for every
        10th layer and the last). ``clump_check``, ``prime_tower`` and ``timelapse`` are true when the slice
        has them on, false when off, null when the file does not say. ``{"error": ...}`` for a missing file,
        no such plate, no extruding layers, or a flow that does not rise with height.
    """
    try:
        if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
            raise ValueError("plate is a whole number from 1")
        result = tower_build.check(stops.gcode_text(source.find(gcode_file).read_bytes(), plate))
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("read_flow_tower: layers=%d straight=%s", result["layers"], result["straight"])
    return result


def build_flow_rate_tiles(project_file: str, model_file: str, nozzle_mm: float, max_flow_mm3s: float,
                          place: str = "camera") -> dict:
    """
    Build the project file of the flow rate test tiles, so it can be sliced with no slicer window.

    WHEN to use: to run a coarse or fine flow rate calibration without opening the slicer. Load the
    ``flow-tile-judge`` skill first. It makes new files on this server and sends nothing to a printer.

    Args:
        project_file: File name of an unsliced ``.3mf`` project with one object and the right printer, nozzle
            and filament preset, uploaded to ``/api/upload_file_to_host``. Its object is replaced.
        model_file: File name of the slicer's own test model, uploaded the same way. It is in the slicer's
            resources folder: ``calib/filament_flow/flowrate-test-pass1.3mf`` for coarse,
            ``flowrate-test-pass2.3mf`` for fine.
        nozzle_mm: Nozzle diameter of the project's preset, 0.1 to 1.2. It sets layer height and tile size.
        max_flow_mm3s: The filament's max volumetric speed. It caps the top and solid infill speed.
        place: "camera" (default) puts the tiles where the printer's own camera sees their lines best, when this
            server has a lens fit for the printer model, else the slicer's centred block. "grid" always keeps
            the centred block.

    Returns:
        ``file`` (the new ``<name>.flow_tiles.3mf``) and ``plan`` (the new ``<name>.flow_tiles.json``: pass it to
        ``judge_flow_tiles`` as ``tiles``). ``tiles`` lists each ``label``, ``flow_ratio``, ``x``, ``y``, ``size``
        and ``face``; ``layout`` is rows of labels from back to front, each left to right. Also ``placed``, ``camera`` (null with no lens fit:
        ``bed_z``, ``boxes`` and ``line_px`` per label in photo pixels, ``min_line_px``, ``resolved``, ``out_of_view``), and the
        layer, scale and line values, ``printer_model`` and ``area``. ``{"error": ...}`` for a bad or missing
        file, a nozzle or max flow out of range, a ``place`` other than "camera" or "grid", or a ``.flow_tiles``
        file that already exists.
    """
    if place not in ("camera", "grid"):
        return {"error": 'place is "camera" or "grid"'}
    try:
        model = source.find(model_file).read_bytes()
        built = _build_tiles(project_file, "flow_tiles", nozzle_mm, place,
                             lambda project, spot: tower_build.flow_tiles(project, model, nozzle_mm, max_flow_mm3s, spot))
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("build_flow_rate_tiles: tiles=%d top_speed=%d", len(built["tiles"]), built["top_speed"])
    return built


def build_flow_speed_tiles(project_file: str, speeds: list[float], nozzle_mm: float, flow_ratio: float, shuffle: int = 0,
                           place: str = "camera") -> dict:
    """
    Build the project file of a speed plate: flat tiles that differ only in the volumetric speed of their top skin.

    WHEN to use: a max flow tower gave a rough limit and you want the fastest speed that still prints a
    smooth top. Load the ``flow-tile-judge`` skill first. It makes new files on this server and sends
    nothing to a printer.

    Args:
        project_file: File name of an unsliced ``.3mf`` project with one object and the right printer, nozzle
            and filament preset, uploaded to ``/api/upload_file_to_host``. Its object is replaced.
        speeds: 2 to 12 volumetric speeds in mm3/s, 0.5 to 99.9, such as ``[3.0, 3.1, 3.2]``. Each tile has its
            own speed cut under its tab. Walls and the first layer print at the slowest one.
        nozzle_mm: Nozzle diameter of the project's preset, 0.1 to 1.2.
        flow_ratio: Flow ratio to print every tile at, such as 0.98. It replaces the filament's own in this file.
        shuffle: Another whole number puts the speeds in other places. Print a second plate with another
            shuffle to tell a rough speed from a bad place.
        place: "camera" (default) puts the tiles where the printer's own camera sees their lines best, when this
            server has a lens fit for the printer model. "grid" keeps a centred block.

    Returns:
        ``file`` (the new ``<name>.speed_tiles.3mf``) and ``plan`` (the new ``<name>.speed_tiles.json``: pass it to
        ``rank_flow_tiles``), both with ``_<shuffle>`` in the name when it is not 0. ``tiles`` lists each ``label``,
        ``mm3s``, ``speed_mm_s``, ``x``, ``y``, ``size`` and ``face``. The rest is as in ``build_flow_rate_tiles``, plus
        ``flow_ratio`` and ``unit``. The filament's cap is raised over the fastest tile and its layer time
        slowdown is off, in this file only. ``{"error": ...}`` for a bad file, speed, ratio, nozzle or
        ``place``, or a file that already exists.
    """
    if place not in ("camera", "grid"):
        return {"error": 'place is "camera" or "grid"'}
    try:
        kind = "speed_tiles" + (f"_{int(shuffle)}" if int(shuffle) else "")
        built = _build_tiles(project_file, kind, nozzle_mm, place,
                             lambda project, spot: tower_build.speed_tiles(project, speeds, nozzle_mm, flow_ratio, shuffle, spot))
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        return {"error": str(exc)}
    log.info("build_flow_speed_tiles: tiles=%d top_speed=%g", len(built["tiles"]), built["top_speed"])
    return built


def _build_tiles(project_file: str, kind: str, nozzle_mm: float, place: str, make) -> dict:
    """Write the project and its tile plan as new files. make(project bytes, placement or None) builds the project."""
    path = source.find(project_file)
    project = path.read_bytes()
    data, info = make(project, None)
    view = plate_view.view(info["printer_model"])
    if place == "camera" and view is not None:
        data, info = make(project, view.place)
    camera = _camera_view(view, info) if view is not None else None
    name = _write_new(f"{_stem(path.name)}.{kind}.3mf", data)
    plan = {"file": name, "nozzle_mm": float(nozzle_mm), "line_mm": info["line_mm"], "xy_scale": info["xy_scale"],
            "height": info["height"], "printer_model": info["printer_model"], "placed": info["placed"],
            "tiles": info["tiles"], "camera": camera} | {k: info[k] for k in ("unit", "flow_ratio") if k in info}
    try:
        plan_name = _write_new(f"{_stem(path.name)}.{kind}.json", json.dumps(plan, indent=1).encode("utf-8"))
    except (ValueError, OSError):
        source.find(name).unlink()
        raise
    return {"file": name, "plan": plan_name, "camera": camera, **info}


def _camera_view(view, info: dict) -> dict:
    """Each tile's box in the printer camera's photo pixels, its line width there, and the tiles the camera misses."""
    gap = view.end_gap(info["height"])
    boxes, line_px, out_of_view = {}, {}, []
    for tile in info["tiles"]:
        label = tile["label"]
        boxes[label] = view.box(tile["face"], info["height"], gap)
        mid_x, mid_y = (sum(point[axis] for point in tile["face"]) / len(tile["face"]) for axis in (0, 1))
        line_px[label] = round(view.line_px(mid_x, mid_y, info["line_mm"], info["line_angle"], info["height"], gap), 2)
        if not view.seen(tile["face"], info["height"], gap):
            out_of_view.append(label)
    worst = min(line_px.values())
    return {"bed_z": round(gap, 2), "picture": list(view.picture), "boxes": boxes, "line_px": line_px, "min_line_px": worst,
            "resolved": worst >= plate_view.RESOLVES_PX, "out_of_view": out_of_view}


def read_purge(gcode_file: str, plate: int = 1) -> dict:
    """
    Read what the color changes of a sliced file throw away, pair by pair, and what other multipliers would save.

    WHEN to use: before you ask for the go-ahead on any print with two or more filaments, and before you change
    a purge setting. Load the ``purge-tune`` skill first. This tool reads a file. It sends nothing to a printer.

    Args:
        gcode_file: File name of the sliced file, a ``.gcode`` or a sliced ``.3mf``, uploaded to
            ``/api/upload_file_to_host``.
        plate: Plate number inside a sliced 3MF. Default 1. Not used for a ``.gcode`` file.

    Returns:
        ``swaps``, ``purge_g``, ``print_g`` (the whole print, purge included), ``purge_share``, ``tower_g``,
        ``multiplier``, ``prime_tower`` (true only when one is really printed), ``by_object``, ``estimates`` (purge
        and print grams at 1, 0.8, 0.65 and 0.5 of the slicer's own volumes) and ``notes``. ``pairs``, most grams
        first, each ``{"pair": "1>2", "colors", "swaps", "set_mm3", "auto_mm3", "purged_mm3", "purge_g", "minimum_mm3",
        "under_minimum", "other_material"}``. ``purged_mm3`` is what goes to waste per change: less than
        ``set_mm3``, since the change itself pushes some. It counts plastic. It cannot tell if a color will bleed.
        ``{"error": ...}`` for a missing file, no such plate, no color change, or no purge volumes.
    """
    try:
        if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
            raise ValueError("plate is a whole number from 1")
        result = purge.read(stops.gcode_text(source.find(gcode_file).read_bytes(), plate))
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("read_purge: swaps=%d purge_g=%s multiplier=%s", result["swaps"], result["purge_g"], result["multiplier"])
    return result


def set_purge_volumes(project_file: str, scale: float, pairs: dict | None = None) -> dict:
    """
    Write a purge volume for every pair of filaments into a copy of a project, and set its multiplier to 1.

    WHEN to use: after ``read_purge`` showed waste worth cutting, or ``judge_purge_strips`` gave measured volumes.
    Load the ``purge-tune`` skill first. It makes a new file on this server and sends nothing to a printer.

    Args:
        project_file: File name of an unsliced ``.3mf`` project, uploaded to ``/api/upload_file_to_host``.
        scale: 0.1 to 3. Every pair you do not name gets the project's own volume times this. A pair of two
            materials keeps its full volume.
        pairs: Volumes in mm3 for single pairs, such as ``{"3>2": 420}`` for a change from filament 3 to 2. They
            are written as given. Default none.

    Returns:
        ``file``, the new ``<name>.purge.3mf``, ``scale``, ``multiplier_was`` and ``pairs``, each ``{"pair", "auto_mm3",
        "set_mm3", "from", "under_minimum"}``, where ``from`` is "given", "scaled" or "kept". Slice it, then run
        ``read_purge`` on the slice. The slicer's window can recount these volumes when a color changes.
        ``{"error": ...}`` for a missing or sliced file, a bad scale or pair, a pair of two materials set lower than
        the project's volume, or a ``.purge.3mf`` that already exists.
    """
    try:
        path = source.find(project_file)
        data, result = purge.set_volumes(path.read_bytes(), scale, pairs)
        name = _write_new(f"{_stem(path.name)}.purge.3mf", data)
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("set_purge_volumes: pairs=%d scale=%s", len(result["pairs"]), result["scale"])
    return {"file": name, **result}


def build_purge_strips(project_file: str, filaments: list[int], start_mm3: float = 100, span_mm3: float = 400) -> dict:
    """
    Build a test plate that shows how much purge each pair of filaments needs: one flat strip right after every change.

    WHEN to use: the waste is worth a test print, or a guess at the multiplier let color bleed. Load the
    ``purge-tune`` skill first. It makes a new file on this server and sends nothing to a printer.

    Args:
        project_file: File name of an unsliced ``.3mf`` project with the right printer, nozzle and filaments,
            uploaded to ``/api/upload_file_to_host``. Its objects are replaced.
        filaments: 2 to 5 filament numbers of the project, such as ``[1, 2, 3]``, all on one nozzle.
        start_mm3: Purged before each strip, 50 to 300. Default 100.
        span_mm3: Laid in each strip, 100 to 1000. Default 400, so a strip shows volumes from 100 to 500.

    Returns:
        ``file``, the new ``<name>.purge_strips.3mf``. ``strips`` lists them left to right, seen from the front of the
        printer: "start" holds no test, then one per ordered pair. Each is laid from the front to the back, so its
        dirty end is at the front. A notch is every 10 mm, a deep one every 50 mm. Also ``swaps``, ``length_mm``,
        ``width_mm``, ``height_mm``, ``mm3_per_mm``, ``start_mm3``, ``span_mm3``, ``printer_model``. ``{"error": ...}`` for a bad or sliced file, filaments on two nozzles,
        strips that do not fit the bed, or a ``.purge_strips.3mf`` that already exists.
    """
    try:
        path = source.find(project_file)
        data, result = purge.build_strips(path.read_bytes(), filaments, start_mm3, span_mm3)
        name = _write_new(f"{_stem(path.name)}.purge_strips.3mf", data)
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("build_purge_strips: swaps=%d length_mm=%s", result["swaps"], result["length_mm"])
    return {"file": name, **result}


def judge_purge_strips(gcode_file: str, clean_mm: dict, margin_mm3: float = purge.MARGIN_MM3, plate: int = 1) -> dict:
    """
    Turn the place where each printed purge strip came clean into the purge volume that pair needs.

    WHEN to use: the plate from ``build_purge_strips`` is printed and someone read each strip. Load the
    ``purge-tune`` skill first: it says how to read one. This tool reads a file. It sends nothing to a printer.

    Args:
        gcode_file: File name of the sliced strips that were printed, uploaded to ``/api/upload_file_to_host``.
        clean_mm: For each pair, the mm from the dirty end to where the color stops changing, such as
            ``{"1>2": 85, "2>1": 30}``. null when it never came clean.
        margin_mm3: Added to each volume. Default 30, this server's own choice: no source gives one.
        plate: Plate number inside a sliced 3MF. Default 1.

    Returns:
        ``pairs``, ready for ``set_purge_volumes``. ``strips``, each ``{"pair", "clean_mm", "start_mm3", "read_mm3",
        "needs_mm3", "other_material"}``: needs is start plus read plus margin, and read is summed from the sliced
        file. ``not_clean`` lists pairs to keep at the slicer's volume or test with a higher start, ``not_read`` the strips
        you gave no value for. A pair of two materials is left out of ``pairs``. ``{"error": ...}`` for a missing file, a file that is no
        strip plate, a pair with no strip, or a distance past the strip's end.
    """
    try:
        if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
            raise ValueError("plate is a whole number from 1")
        result = purge.judge(stops.gcode_text(source.find(gcode_file).read_bytes(), plate), clean_mm, margin_mm3)
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}
    log.info("judge_purge_strips: read=%d not_clean=%d", len(result["strips"]), len(result["not_clean"]))
    return result
