"""tools/plate_check.py: is the build plate clear? One lit look, what it could not see, and the gate a print start asks.

The server, not the caller, decides what a look is worth: the light must read on, no job may have run since, and a part
of the plate the camera could not see is named, with the bed height that shows it.
"""

from __future__ import annotations

import logging
import math
import threading
import time

from camera import plate_view
from photo import source
from session_manager import session_manager
from tools.calibration_photos import _light_on

log = logging.getLogger("bambu_mcp." + __name__)

GOOD_FOR_S = 30 * 60        # a look is too old after this
LIGHT_WAIT_S = 12.0         # how long the printer gets to report its light on
CELL_MM = 10.0              # the plate is judged in squares of this size
JOB_MARGIN_MM = 5.0         # the job's outline is judged this much wider on every side
UNKNOWN_Z = (98.0, 123.0, 148.0)    # bed heights that must all show a square when the real one is not known
TRY_Z = range(140, 29, -10)         # bed heights worth suggesting, the smallest move first; never nearer the nozzle
MAX_BED_Z = 400.0
ACTIVE = ("RUNNING", "PREPARE", "PAUSE")


_looks: dict[str, list[dict]] = {}
_lock = threading.Lock()


def _state(printer) -> str:
    return (getattr(printer.printer_state, "gcode_state", None) or "").upper()


def _job(printer) -> tuple:
    """What tells one job from the next: a look made before another job began is worth nothing."""
    info = getattr(printer, "active_job_info", None)
    return tuple(getattr(info, key, None) for key in ("subtask_name", "wall_start_time"))


def _fit(printer):
    """(camera fit, plate width, plate depth) for the printer's model; the fit is None when it was never measured."""
    from tools.files import _BED_DIMENSIONS
    model = getattr(getattr(printer, "config", None), "printer_model", None)
    model = str(getattr(model, "value", model) or "")
    wide, deep = _BED_DIMENSIONS.get(model, (256.0, 256.0))
    return plate_view.view("Bambu Lab " + model.upper().replace("_", " ")), wide, deep


def _facing(printer) -> str:
    """Which way this printer's picture faces, in words, or that nobody has written it down."""
    model = getattr(getattr(printer, "config", None), "printer_model", None)
    model = str(getattr(model, "value", model) or "")
    return plate_view.FACING.get("Bambu Lab " + model.upper().replace("_", " "),
                                 "Do not take the left of the picture for the left of the plate until you have checked.")


def _cells(box, wide: float, deep: float) -> set[tuple[int, int]]:
    """The plate squares a rectangle (x0, y0, x1, y1) touches."""
    x0, y0, x1, y1 = max(box[0], 0), max(box[1], 0), min(box[2], wide), min(box[3], deep)
    return {(i, j) for i in range(int(x0 // CELL_MM), math.ceil(x1 / CELL_MM))
            for j in range(int(y0 // CELL_MM), math.ceil(y1 / CELL_MM))}


def _in_view(fit, cells, heights) -> set[tuple[int, int]]:
    """The squares whose middle the camera sees at every one of the bed heights."""
    return {(i, j) for i, j in cells
            if all(fit.shows((i + 0.5) * CELL_MM, (j + 0.5) * CELL_MM, z) for z in heights)}


def _where(cells, wide: float, deep: float) -> str:
    """Plate squares in words a person can follow, seen from the front of the printer."""
    names: dict[str, int] = {}
    for i, j in sorted(cells):
        x, y = (i + 0.5) * CELL_MM / wide, (j + 0.5) * CELL_MM / deep
        name = f"{'front' if y < 1 / 3 else 'back' if y > 2 / 3 else 'middle'} " \
               f"{'left' if x < 1 / 3 else 'right' if x > 2 / 3 else 'centre'}"
        names[name] = names.get(name, 0) + 1
    return ", ".join(sorted(names, key=lambda n: (-names[n], n)))


def _height_for(fit, cells) -> int | None:
    """The bed height, by the smallest move, at which the camera sees all these squares; None when no height does."""
    return next((z for z in TRY_Z if _in_view(fit, cells, (z,)) == cells), None)


def _next_look(fit, cells, wide: float, deep: float) -> str:
    z = _height_for(fit, cells)
    if z is None:
        z = max(TRY_Z, key=lambda h: (len(_in_view(fit, cells, (h,))), h))
        if not _in_view(fit, cells, (z,)):
            return ("No bed height from here shows it. Tell the user which part that is, and take their own word for it "
                    "with plate_clear=\"user\".")
    return (f"Ask the user for one bed move, to Z {z}, then call check_plate with bed_z={z}. A part you cannot see yet "
            "can be standing there, so look at the picture for anything tall first.")


def check_plate(name: str, bed_z: float = 0.0, user_permission: bool = False) -> dict:
    """
    Take one lit picture of the build plate and say which parts of the plate it cannot show.

    WHEN to use: before every print, before you ask the user for the go-ahead. ``print_file`` refuses without it.
    Then look at the picture yourself, or have a helper that can see images do it. Do not ask the user to look.

    WRITE GUARD: turns the chamber light on when it reads off. With ``user_permission`` False and the light off the
    tool changes nothing and returns the refusal. With the light on it needs no permission.

    Sibling disambiguation: ``get_snapshot`` returns a frame with no check of the light or of what is hidden, and
    does not count for ``print_file``. ``capture_photo`` averages pictures for scoring calibration tiles.

    Args:
        name: Configured printer name (see ``get_configured_printers``).
        bed_z: Bed height in mm below the nozzle, when you moved the bed there yourself. Default 0, not known: then
            only what shows over the whole range a finished print leaves the bed in counts as seen.
        user_permission: Must be True to turn the light on. Default False.

    Returns:
        ``photo``, ``url``, ``width``, ``height``, ``light_turned_on``, ``seen_percent`` and ``not_seen`` (the part of
        the plate no look since the last job could show, in words, empty when all was seen; both null for a model
        whose camera was never measured) and ``next`` (what to do). It does not say the plate is clear: only a look at
        the picture can. ``{"error": str}`` when the printer is not connected, is printing or paused, the light is off
        without permission or does not come on, ``bed_z`` is out of range, or the camera fails.
    """
    log.debug("check_plate: called for name=%s bed_z=%s user_permission=%s", name, bed_z, user_permission)
    if isinstance(bed_z, bool) or not isinstance(bed_z, (int, float)) or not 0 <= bed_z <= MAX_BED_Z:
        return {"error": f"bed_z is a height in mm from 0 to {MAX_BED_Z:g}"}
    printer = session_manager.get_printer(name)
    if printer is None:
        return {"error": f"Printer '{name}' not connected"}
    state = _state(printer)
    if state in ACTIVE:
        return {"error": f"'{name}' is {state}, so its plate is in use. Check it when the job has ended."}
    turned_on = False
    if _light_on(name) is not True:
        if not user_permission:
            return {"error": "The chamber light does not read on, and a dark picture proves nothing. Call again with "
                             "user_permission=True to turn the light on first."}
        try:
            printer.light_state = True
        except Exception as exc:
            log.error("check_plate: light failed for %s: %s", name, type(exc).__name__)
            return {"error": "the light command failed, so the plate was not checked"}
        turned_on = True
        stop = time.monotonic() + LIGHT_WAIT_S
        while _light_on(name) is not True:
            if time.monotonic() > stop:
                return {"error": "The light was asked to turn on but the printer has not reported it on, so the plate "
                                 "was not checked. Try again, or check the connection."}
            time.sleep(0.5)
        time.sleep(source.SETTLE_S)
    job = _job(printer)
    shot = source.capture(name, 1, 1, {"light_on": True})
    if "error" in shot:
        return shot
    if _light_on(name) is not True or _state(printer) in ACTIVE or _job(printer) != job:
        return {"error": "The light went off or a job began while the picture was taken, so it does not count."}
    fit, wide, deep = _fit(printer)
    every = _cells((0, 0, wide, deep), wide, deep)
    if fit and [shot["width"], shot["height"]] != list(fit.picture):
        fit = None      # another camera or another picture size: the fit says nothing about it
    seen = _in_view(fit, every, (bed_z,) if bed_z else UNKNOWN_Z) if fit else None
    with _lock:
        _looks.setdefault(name, []).append({"at": time.monotonic(), "job": job, "seen": seen})
        looks = _good_looks(name, job)
    out = {"photo": shot["photo"], "url": shot.get("url"), "width": shot["width"], "height": shot["height"],
           "light_turned_on": turned_on, "seen_percent": None, "not_seen": None,
           "next": "Look at the picture for a part, a brim, strings or a tool. This camera was never measured, so say "
                   "yourself which part of the plate the picture does not show. " + _facing(printer)}
    if fit:
        missing = every - set().union(*(k["seen"] for k in looks if k["seen"]))
        out |= {"seen_percent": round(100 * (1 - len(missing) / len(every))), "not_seen": _where(missing, wide, deep),
                "next": "Look at the picture for a part, a brim, strings or a tool."}
        if missing:
            out["next"] += " Name the part of the plate not seen. If your job prints there: " + _next_look(fit, missing, wide, deep)
    log.info("check_plate: %s looked at, seen_percent=%s", name, out["seen_percent"])
    return out


def _good_looks(name: str, job: tuple) -> list[dict]:
    """The looks that still count: no job since, and not too old. Drops the rest. Call with the lock held."""
    now = time.monotonic()
    _looks[name] = [k for k in _looks.get(name, []) if k["job"] == job and now - k["at"] <= GOOD_FOR_S]
    return _looks[name]


def _forget(name: str) -> None:
    """A print was sent, so no earlier look counts any more."""
    with _lock:
        _looks.pop(name, None)


def _refusal(printer, name: str, plate_clear: str, job_box=None) -> str:
    """Why a print may not start yet, or "" when the plate was checked. job_box is a function that returns the job's outline."""
    if plate_clear == "user":
        log.info("plate check: %s goes on the user's own word", name)
        return ""
    if plate_clear != "camera":
        return ("Nobody has said the plate is clear. Call check_plate, look at the picture, then pass plate_clear=\"camera\". "
                "Pass plate_clear=\"user\" only when the user told you in their own words that the plate is clear.")
    with _lock:
        looks = list(_good_looks(name, _job(printer)))
    if not looks:
        return (f"No plate check counts for '{name}': none was made since its last job, or it is over "
                f"{GOOD_FOR_S // 60} minutes old. Call check_plate and look at the picture first.")
    fit, wide, deep = _fit(printer)
    if fit is None or any(k["seen"] is None for k in looks):
        return ""
    box = job_box() if job_box else None
    if box:
        x0, y0, x1, y1 = box
        box = (x0 - JOB_MARGIN_MM, y0 - JOB_MARGIN_MM, x1 + JOB_MARGIN_MM, y1 + JOB_MARGIN_MM)
    missing = _cells(box or (0, 0, wide, deep), wide, deep) - set().union(*(k["seen"] for k in looks))
    if not missing:
        return ""
    return (f"The camera has not seen all of the plate {'under this job' if box else '(the size of this job could not be read)'}: "
            f"{_where(missing, wide, deep)}. {_next_look(fit, missing, wide, deep)}")


def _job_box(printer, name: str, file_path: str, plate_num: int):
    """The outline (x0, y0, x1, y1) of what a plate prints, from its project file; None when it cannot be read."""
    try:
        from bpm.bambuproject import get_project_info
        info = get_project_info(file_path, printer, plate_num=plate_num)
        box = [float(v) for v in info.metadata["map"]["bbox_all"]]
        return box if len(box) == 4 and box[0] < box[2] and box[1] < box[3] else None
    except Exception as exc:
        log.warning("plate check: no outline for the job on %s: %s", name, type(exc).__name__)
        return None
