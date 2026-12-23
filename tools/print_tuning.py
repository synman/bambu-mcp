"""tools/print_tuning.py: read a sliced file to find why one spot of a finished print came out worse."""

from __future__ import annotations

import logging

from photo import source, stops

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
