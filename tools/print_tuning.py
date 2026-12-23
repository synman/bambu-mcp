"""tools/print_tuning.py: read a sliced file for a bad spot or a temperature tower, and rank a tower's steps."""

from __future__ import annotations

import logging

from photo import source, stops, temp_tower

log = logging.getLogger(__name__)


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
