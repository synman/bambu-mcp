"""tools/calibration_photos.py: judge flow calibration prints from a photo, whatever camera took it."""

from __future__ import annotations

import logging

import public_url
from photo import report, source, texture, tiles as tile_scores, tower
from session_manager import session_manager

log = logging.getLogger("bambu_mcp." + __name__)

FILE_OFF = 0.15  # a flow ratio over 1 moves a tower a few percent off the typed range, never this much


def capture_photo(name: str, frames: int = 8) -> dict:
    """
    Average a burst from the printer's camera into one low-noise still, kept on the server for scoring.

    WHEN to use: you want ``judge_flow_tiles`` to score what is on the printer's plate now. The bed must
    be still. It takes 10 to 40 seconds and sends nothing to the printer.

    Sibling disambiguation: ``get_snapshot`` returns one frame at once, for looking. A photo from a phone
    or any other camera needs no capture: POST it to ``/api/upload_file_to_host`` and use its file name.

    Args:
        name: Configured printer name (see ``get_configured_printers``).
        frames: How many frames to average, 1 to 16. Default 8.

    Returns:
        ``{"photo": <name to pass on>, "url": <link to the PNG>, "width", "height", "frames_averaged",
        "frames_taken", "blown_out": <share of the picture that is pure white>, "chamber_light_on":
        true, false, or null when the light state could not be read}``. When the light is off the answer
        also holds ``"warning"``: a photo taken in the dark does not score. Fewer averaged than
        taken means something moved. ``{"error": ...}`` when the printer has no session or no camera,
        the camera fails, or ``frames`` is out of range.
    """
    if isinstance(frames, bool) or not isinstance(frames, int) or not 1 <= frames <= source.MAX_FRAMES:
        return {"error": f"frames is a whole number from 1 to {source.MAX_FRAMES}"}
    result = source.capture(name, frames)
    if "error" in result:
        return result
    result["chamber_light_on"] = light = _light_on(name)
    if light is False:
        result["warning"] = LIGHT_OFF
    return result


LIGHT_OFF = ("The chamber light is off, so this photo was taken in the dark and will not score. Ask the "
             "user for the go-ahead, turn the light on with set_chamber_light, wait 6 seconds and capture again.")


def _light_on(name: str) -> bool | None:
    """Whether the printer's chamber light reads on; None when there is no session or the read fails."""
    try:
        printer = session_manager.get_printer(name)
        if printer is None:
            return None
        # The library holds "" until the printer's first light report: unknown, not off.
        if getattr(printer, "_light_state", None) == "":
            return None
        return bool(printer.light_state)
    except Exception as e:
        log.warning("capture_photo: light state unreadable for %s: %s", name, e)
        return None


def judge_flow_tiles(photo: str, tiles: dict, nozzle_mm: float = 0.4, touch_pick: str = "",
                     old_ratio: float = 0.0, filament: str = "") -> dict:
    """
    Grade a photo of flow calibration tiles, score the tiles it can score, and build a report page.

    WHEN to use: a flow rate (extrusion multiplier) calibration print is done and you have a photo of it.
    Load the ``flow-tile-judge`` skill first: it says how to take the photo and read the labels.

    The photo is graded before it is scored. ``full`` can name the most closed tile. ``narrow`` only
    splits clearly open tiles from the rest. ``refused`` proves nothing, so take another photo.

    Args:
        photo: File name of a ``capture_photo`` picture or of an upload to ``/api/upload_file_to_host``.
        tiles: ``{label: box}`` for every tile. The label is the signed digit on its tab, such as "-5".
            The box covers the whole raised face, 40 x 20 mm, without the tab, in full-size pixels of the upright
            photo: ``[left, top, right, bottom]``, or four ``[x, y]`` corners when the tile is tilted.
        nozzle_mm: Nozzle diameter the tiles were printed with. Default 0.4. A wrong one shifts the grade.
        touch_pick: Label the user's fingertip found smoothest. It outranks the photo. Empty if not known.
        old_ratio: Flow ratio the tiles were printed with. 0 when not known.
        filament: Text shown on the report page.

    Returns:
        ``grade``, ``checks`` (what was measured and whether it is good enough), ``left_out`` (label to
        reason), ``measure`` ("dark share" or "roughness"), ``tiles`` (numbers per label, lower score is
        more closed), ``leads`` (only on a full grade, and only when no other tile ties with it and that tile is closed), ``none_closed`` (true when even the best tile shows open seams: the right flow is outside the range, so there is no pick), ``test_next`` ("higher" or "lower" when ``none_closed`` and the scores rise or fall steadily with flow, else null: then the photo does not show which way) and ``trend`` (that rank correlation), ``cannot_separate`` (report this set, not one
        tile), ``more_open``, ``warnings``, ``pick`` and ``new_ratio`` (null until a pick and
        ``old_ratio`` exist), ``provisional`` (true until a fingertip picked), ``report_url``.
        ``{"error": ...}`` for a missing or unreadable photo, or a bad label, box, nozzle or ratio.
    """
    try:
        img = source.load(photo)
        result, seen, quads = tile_scores.analyse(img, tiles, nozzle_mm)
        touch = None
        if str(touch_pick).strip():
            touch = next((k for k in quads if _same(k, touch_pick)), None)
            if touch is None:
                return {"error": f"touch_pick '{touch_pick}' is not one of the tiles: {', '.join(quads)}"}
        pick = touch if touch is not None else result["leads"]
        ratio = tile_scores.new_ratio(old_ratio, pick) if old_ratio and pick is not None else None
    except ValueError as exc:
        return {"error": str(exc)}
    facts = []
    if pick is not None:
        facts.append(("New flow ratio", f"{ratio:.3f}" if ratio else f"old \u00d7 {(100 + float(pick)) / 100:g}"))
    if filament:
        facts.append(("Filament", filament))
    path = report.save("tiles", report.tiles_page(img, result, seen, quads, touch, facts))
    log.info("judge_flow_tiles: grade=%s tiles=%d", result["grade"], len(quads))
    return result | {"pick": pick, "provisional": touch is None, "new_ratio": ratio, "report_url": public_url.generated_url(path),
                     "report_path": str(path)}


def compare_flow_tile_photos(photos: list[dict], filament: str = "") -> dict:
    """
    Measure the print lines on flow tiles in two or more photos, and call each tile flat, over or under.

    WHEN to use: ``judge_flow_tiles`` graded the photo ``narrow`` or tied its tiles, which is normal on light
    filament. Load the ``flow-tile-judge`` skill first: these photos are taken in a different way.

    A tile gets a call only when it is usable in two photos and both agree. Never turn ``no call`` into a pick.

    Args:
        photos: 2 to 6 photos of the same tiles: ``[{"photo": <file name>, "tiles": {label: corners}}, ...]``. Names,
            labels and boxes are as in ``judge_flow_tiles``. Give four corners, since the photos are tilted.
        filament: Text shown on the report page.

    Returns:
        ``calls`` (per label: ``call`` is "flat", "ridges, over", "grooves, under", "rough, way unclear" or "no
        call", with ``why``, ``times_flattest`` per photo and mean ``skew``), ``flat`` (labels), ``warnings``,
        ``photos`` (per photo and tile: ``lines``, ``rest``, ``total``, ``skew``, ``pitch_mm``, ``px_mm``, ``clipped`` and
        ``fault``, empty when usable), ``report_url``, and ``sheet_url``, one picture to send.
        ``{"error": ...}`` for a missing or unreadable photo, or a bad label or box.
    """
    try:
        if not isinstance(photos, list) or not 2 <= len(photos) <= 6:
            raise ValueError("give 2 to 6 photos of the same tiles")
        if not all(isinstance(p, dict) and p.get("photo") and "tiles" in p for p in photos):
            raise ValueError('each photo is {"photo": file name, "tiles": {label: corners}}')
        names = [str(p["photo"]) for p in photos]
        if len(set(names)) != len(names):
            raise ValueError("the same photo is listed twice: a second photo is what makes the call")
        imgs = [source.load(n) for n in names]
        result, shots, quads = texture.analyse([(img, p["tiles"]) for img, p in zip(imgs, photos)])
    except ValueError as exc:
        return {"error": str(exc)}
    facts = [("Filament", filament)] if filament else []
    path = report.save("texture", report.texture_page(names, imgs, result, shots, quads, facts))
    sheet = report.texture_sheet(names, result, shots)
    log.info("compare_flow_tile_photos: photos=%d flat=%d", len(photos), len(result["flat"]))
    numbers = [{"photo": n, "tiles": {k: {a: v if isinstance(v, str) else round(v, 3) for a, v in m.items() if a not in ("flat", "share", "median")}
                                      for k, m in s.items()}} for n, s in zip(names, shots)]
    return result | {"photos": numbers, "report_url": public_url.generated_url(path), "report_path": str(path),
                     "sheet_url": public_url.generated_url(sheet), "sheet_path": str(sheet)}


def judge_flow_tower(breaks: list[dict], start: float = 0.0, end: float = 0.0, step: float = 0.0, nozzle_mm: float = 0.4,
                     gcode_file: str = "", photo: str = "", photo_rows: dict | None = None,
                     margin: float = tower.MARGIN, filament: str = "") -> dict:
    """
    Turn the layers where a max volumetric speed tower breaks into a speed limit, with a report page.

    WHEN to use: a max volumetric speed (max flow) test tower is printed and someone counted the layer
    where the wall first breaks. Load the ``flow-tile-judge`` skill first: it says how to read the break.
    This tool does the sums. It does not look for the break in the photo.

    Args:
        breaks: One entry per wall face: ``{"layer": 49, "face": "middle", "confidence": "high"}``. Layer 1
            is the base. Confidence is high, medium or low, and a low one never sets the limit when a
            better one exists. An empty list means the tower is clean.
        start: Start value typed in the slicer's dialog. With ``gcode_file``, start, end and step only
            check that the file is the right one.
        end: End value typed there.
        step: Step typed there.
        nozzle_mm: Nozzle diameter. Default 0.4.
        gcode_file: File name of the tower's sliced G-code, uploaded to ``/api/upload_file_to_host``. Better
            than the typed values: the real flow can run some percent above them.
        photo: File name of a tower photo to show on the page. Optional.
        photo_rows: Pixel rows in that photo, to draw and check the layer count: ``{"base_y": 1785,
            "rim_y": 1030, "marks_y": [1732, 1680]}``. ``marks_y`` holds rows of the model's own 2 mm marks.
        margin: Percent taken off the lowest break. Default 10.
        filament: Text shown on the report page.

    Returns:
        ``limit`` in whole mm3/s, null for a clean tower: its limit is above the range, so test higher.
        ``range_tested``, ``layers``, ``breaks`` with height and flow, ``provisional`` (every read was
        low confidence), ``mark_check`` (null without marks; ``ok`` false means fix the rows first),
        ``flow_source``, ``warnings``, ``report_url``. ``{"error": ...}`` for a bad layer, range, file or margin.
    """
    try:
        if not 0 <= margin < 100:
            raise ValueError("margin is a percent from 0 to under 100")
        if gcode_file:
            table = tower.gcode_flow(source.find(gcode_file).read_text(encoding="utf-8", errors="replace"))
            how = "measured from the sliced file's own moves"
        else:
            table = tower.nominal_flow(start, end, step, nozzle_mm)
            how = "from the typed start and step; the real flow can run some percent higher"
        result = tower.decide(table, breaks, margin) | {"warnings": []}
        if gcode_file and start and end and step:
            real, typed = tower.tested(table), tower.tested(tower.nominal_flow(start, end, step, nozzle_mm))
            if any(abs(a / b - 1) > FILE_OFF for a, b in zip(real, typed)):
                result["warnings"].append(f"The file runs {real[0]:.0f} to {real[1]:.0f} mm\u00b3/s, and the typed values give {typed[0]:.0f} to {typed[1]:.0f}. "
                                          "Check that this is the file that was printed.")
        rows = photo_rows or {}
        if ("base_y" in rows) != ("rim_y" in rows) or ("base_y" in rows and rows["base_y"] == rows["rim_y"]):
            raise ValueError("photo_rows needs base_y and rim_y, two different rows")
        check = tower.mark_check(rows, table)
        img = source.load(photo) if photo else None
        facts = [("Filament", filament)] if filament else []
        path = report.save("tower", report.tower_page(result, table, margin, how, img, rows, check, facts))
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}
    return result | {"mark_check": check, "flow_source": how, "report_url": public_url.generated_url(path), "report_path": str(path)}


def _same(label, pick) -> bool:
    try:
        return float(label) == float(str(pick).strip())
    except ValueError as exc:
        log.debug("label or pick is not a number: %s", type(exc).__name__)
        return False
