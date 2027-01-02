"""tools/spot_check.py: confirm or drop one spot somebody already pointed at, with two looks at the print.

A check takes a row of frames (the first look), waits five minutes, then takes a second row (the last look).
A fresh reader marks each frame, and camera/spot_rule.py judges the marks. Each check runs on its own thread.
Clocks, sleeps, captures and printer reads go through the module seams below, which tests set.
"""

from __future__ import annotations

import hashlib
import io
import logging
import math
import re
import secrets
import threading
import time
from datetime import datetime, timezone

from PIL import Image, ImageDraw

import notifications
import public_url
from camera import job_monitor
from camera.spot_rule import FULL_WIDTH, LATE_S, WAIT_S, counts, first_look, fit_line, last_look, misses
from photo import source
from session_manager import session_manager

log = logging.getLogger("bambu_mcp." + __name__)

FIRST_FRAMES, FIRST_MIN, FIRST_TRIES, FIRST_GAP_S = 12, 6, 16, 15.0
LAST_FRAMES, LAST_MIN, LAST_TRIES, LAST_GAP_S = 4, 2, 6, 5.0
MARK_FIRST_S = 600.0
WATCH_S = 5.0
FIRST_READY_S = FIRST_GAP_S * (FIRST_FRAMES - 1)
LAST_READY_S = LAST_GAP_S * (LAST_FRAMES - 1)
CROP_PX, CROP_OUT, RING_PX, RING_W = 400, 800, 24, 3
CUT_PX, CUT_OUT, CUT_GAP, CUT_COLS = 200, 240, 8, 4
SLIDING = frozenset({"A1", "A1_MINI"})

TAKING_FIRST, MARKING_FIRST, WAITING = "taking_first", "marking_first", "waiting"
TAKING_LAST, MARKING_LAST, DONE = "taking_last", "marking_last", "done"
COULD_NOT_TELL = "could_not_tell"
MARK_KINDS = ("seen", "clear", "hidden")
NEXT_TAKING = "Call finish_spot_check with this check_id after ready_at to get the frames."
NEXT_MARKING = "Have a fresh reader mark every frame, then call finish_spot_check with the marks before marks_due."
NEXT_WAITING = "Wait until ready_at, then call finish_spot_check with this check_id for the last frames."
NEXT_LINE = {
    TAKING_FIRST: NEXT_TAKING, TAKING_LAST: NEXT_TAKING,
    MARKING_FIRST: NEXT_MARKING, MARKING_LAST: NEXT_MARKING, WAITING: NEXT_WAITING,
}
NO_CHECK = "no check has this id; a server restart loses an open check, so start again with start_spot_check"
ENDED = "this check has already ended"
NOT_MARKING = "this check is not waiting for marks"
# (frames wanted, tries allowed, seconds between tries, frames that make a look usable)
_LOOKS = {
    "first": (FIRST_FRAMES, FIRST_TRIES, FIRST_GAP_S, FIRST_MIN),
    "last": (LAST_FRAMES, LAST_TRIES, LAST_GAP_S, LAST_MIN),
}
_MEANING = {
    "too_few_frames": "too few frames show that place clearly",
    "not_there": "most frames show that place with no spot on it",
    "stays_in_the_picture": "it stays put in the picture while the bed moves, so it is not on the part",
    "unclear_motion": "it did not move with the part in a clear way",
    "nothing_moved": "the bed did not move enough in the picture to test it",
    "too_soon": "the second look came under five minutes after the first",
    "stale": "the last frames were marked too late or not at all",
    "gone": "it is gone, or a later layer covers it",
    "mixed": "some of the last frames show it and some do not",
    "no_anchor": "the fixed point was marked beside the spot in fewer than two of the last frames",
    "another_place": "in the last look it sits at another place on the part",
    "still_there": "it moves with the part and was still there at least five minutes later",
    "no_picture": "the camera gave too few new pictures",
    "no_marks": "the first frames were not marked in time",
    "job_changed": "the job ended or changed, or the printer was lost, during the check",
    "paused": "the print was paused, so the bed stood still",
    "broke_off": "the check broke off inside the server, so start again",
}

_TABLE = threading.Lock()
_current: dict[str, _Check] = {}  # printer name -> its latest check
_by_id: dict[str, _Check] = {}


# ---- seams: the clock, the printer, the camera and the sleep ----

def _now() -> float:
    return time.monotonic()


def _wall() -> float:
    return time.time()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _capture(name: str) -> bytes | None:
    return job_monitor._capture_one_frame(name)


def _read_job(name: str) -> tuple[str, str | None] | None:
    """(gcode state, run id) read in one go, or None when the printer is unknown or its session is lost."""
    watch = job_monitor.get_watch(name)
    if watch is None or not session_manager.is_connected(name):
        return None
    return str(watch.get("gcode_state") or ""), watch.get("run_id")


def _model_name(name: str) -> str:
    config = session_manager.get_config(name)
    return config.printer_model.name if config is not None and config.printer_model else ""


def _launch(check: _Check) -> None:
    threading.Thread(target=_drive, args=(check,), name=f"spot-check-{check.id}", daemon=True).start()


# ---- the public tools ----

def start_spot_check(name: str, photo: str, spot: list, anchor: list, what: str) -> dict:
    """Confirm or drop ONE spot somebody already pointed at. It never searches.

    A tangle, a loose part or a dragging nozzle does not wait for it: act on those at once.
    The marks come from a fresh reader that gets the frames and the crop and is not told what you think.
    The anchor is one fixed feature of the part close to the spot, the same in both looks.
    It can confirm only where the bed slides in the picture, the A1 and the A1 mini. Elsewhere it can still say
    not_there. It takes about 9 minutes with quick marks. A small mark is a notice until a check says confirmed.

    WHEN to use: a spot is already marked on a photo and you want to know whether it is really on the part.

    Args:
        name: Configured printer name. It must be printing now.
        photo: File name of the picture, as judge_flow_tiles takes it.
        spot: [x, y] of the spot, in the picture's full-size pixels.
        anchor: [x, y] of the fixed feature close to the spot.
        what: What the spot is, 1 to 80 characters on one line.

    Returns:
        check_id, ready_at (UTC), crop (address of a zoomed cut with both points ringed), and next.
        Or error with a plain reason, and nothing is kept. It sends nothing to the printer.
    """
    job = _read_job(name)
    if job is None:
        return {"error": f"no connected printer named {name}"}
    gcode, run_id = job
    if gcode != "RUNNING":
        return {"error": "the bed stands still in a pause or with no job, so this check cannot work"}
    if run_id is None:
        return {"error": "the print has no run id yet, so there is nothing to check; try again in a moment"}
    try:
        picture = source.load(photo)
    except ValueError as exc:
        return {"error": str(exc)}
    problem = _points_problem(spot, anchor, picture.width, picture.height) or _what_problem(what)
    if problem:
        return {"error": problem}
    check = _Check(name, what, run_id, _point(spot, picture.width, picture.height),
                   _point(anchor, picture.width, picture.height), _now())
    check.crop_file, check.crop = _make_crop(check, picture)
    if check.crop_file is None:
        return {"error": "the crop could not be made, so no check was started"}
    with _TABLE:
        open_id = _open_id(name)
        if open_id:
            _remove_files([check.crop_file])
            return {"error": f"a check is already open on this printer: check_id {open_id}"}
        old = _current.get(name)
        _current[name] = check
        _by_id[check.id] = check
    try:
        _launch(check)
    except RuntimeError as exc:
        log.warning("spot check: the thread could not start: %s", type(exc).__name__)
        with _TABLE:
            _by_id.pop(check.id, None)
            if old is None:
                _current.pop(name, None)
            else:
                _current[name] = old
        _remove_files([check.crop_file])
        return {"error": "the check could not be started, so nothing was kept"}
    with _TABLE:
        if old is not None:
            _by_id.pop(old.id, None)
    if old is not None:
        _remove_files(_files_of(old))
    return _started(check)


def finish_spot_check(check_id: str, marks: list | None = None) -> dict:
    """Read a check, or give the marks of the look that waits and judge them.

    Without marks: the state, what, ready_at, marks_due and next, and once frames are in, frames: one row
    {n, url, width, height} each. After the end, the whole answer.
    With marks: one row per frame of the look that waits, {"n": 1, "mark": "seen", "spot": [x, y],
    "anchor": [x, y]}. mark is seen, clear or hidden. spot is needed when seen and null otherwise. anchor may be null.
    A wrong, missing, extra or repeated row answers error and changes nothing.

    The check returns its answer as check_id, answer, reason, what, first and last (each seen, clear, frames),
    seconds_between, slope, worst_miss, sheet, run_id and meaning.
    """
    with _TABLE:
        check = _by_id.get(check_id)
    if check is None:
        return {"error": NO_CHECK}
    if marks is None:
        return _status(check)
    return _judge(check, marks)


# ---- argument checks ----

def _point(value, w: float, h: float) -> list[float] | None:
    """[x, y] as floats when value is two finite numbers inside a w by h picture, else None."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value):
        return None
    try:
        x, y = float(value[0]), float(value[1])
    except OverflowError as exc:  # a whole number too large for a float
        log.debug("spot check: a point is not a finite number: %s", type(exc).__name__)
        return None
    if not (math.isfinite(x) and math.isfinite(y) and 0 <= x < w and 0 <= y < h):
        return None
    return [x, y]


def _points_problem(spot, anchor, w: int, h: int) -> str | None:
    s_pt, a_pt = _point(spot, w, h), _point(anchor, w, h)
    if s_pt is None:
        return "spot must be two finite numbers inside the picture"
    if a_pt is None:
        return "anchor must be two finite numbers inside the picture"
    scale = w / FULL_WIDTH
    if not 10 * scale <= math.dist(s_pt, a_pt) <= 200 * scale:
        return "spot and anchor must be 10 to 200 px apart in a picture 1920 px wide"
    return None


def _what_problem(what) -> str | None:
    if not isinstance(what, str) or not 1 <= len(what) <= 80 or "\n" in what or "\r" in what:
        return "what must be 1 to 80 characters on one line"
    return None


def _marks_rows(marks, count: int, size: tuple[int, int]) -> tuple[list | None, str | None]:
    """The marks as rows in frame order, or (None, the plain reason for the first bad row)."""
    if not isinstance(marks, list):
        return None, "marks must be a list with one row per frame of the look"
    by_n: dict[int, dict] = {}
    for row in marks:
        n = row.get("n") if isinstance(row, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count:
            return None, f"row n={n} does not name a frame of this look"
        if n in by_n:
            return None, f"row n={n} is repeated"
        by_n[n] = row
    for n in range(1, count + 1):
        if n not in by_n:
            return None, f"no mark was given for frame n={n}"
    rows = []
    for n in range(1, count + 1):
        row = by_n[n]
        mark = row.get("mark")
        if mark not in MARK_KINDS:
            return None, f"row n={n} has an unknown mark"
        spot = None
        if mark == "seen":
            spot = _point(row.get("spot"), *size)
            if spot is None:
                return None, f"row n={n} needs a spot inside the frame, since its mark is seen"
        elif row.get("spot") is not None:
            return None, f"row n={n} has a spot, but its mark is not seen"
        anchor = None
        if row.get("anchor") is not None:
            anchor = _point(row["anchor"], *size)
            if anchor is None:
                return None, f"row n={n} has an anchor outside the frame"
        rows.append({"mark": mark, "spot": spot, "anchor": anchor})
    return rows, None


def _open_id(name: str) -> str | None:
    """The id of the printer's open check, or None. The caller holds _TABLE."""
    check = _current.get(name)
    return check.id if check is not None and _state(check) != DONE else None


# ---- the check ----

class _Frame:
    def __init__(self, n: int, t: float, size: tuple[int, int], file: str, url: str | None):
        self.n, self.t, self.size, self.file, self.url = n, t, size, file, url


class _Check:
    def __init__(self, name: str, what: str, run_id: str | None, spot: list[float], anchor: list[float], t0: float):
        self.id = secrets.token_hex(6)
        self.name, self.what, self.run_id = name, what, run_id
        self.spot, self.anchor, self.t0 = spot, anchor, t0
        self.offset = _wall() - t0  # epoch seconds = offset + monotonic seconds, read once at the start
        self.lock = threading.Lock()
        self.state = TAKING_FIRST
        self.size: tuple[int, int] | None = None
        self.digests: set[bytes] = set()
        self.first: list[_Frame] = []
        self.last: list[_Frame] | None = None
        self.first_rows: list[dict] | None = None
        self.last_rows: list[dict] | None = None
        self.judged_at: float | None = None
        self.tries = 0
        self.look_start = self.next_try = t0
        self.answer = self.reason = self.sheet = self.sheet_file = None
        self.crop = self.crop_file = None


def _state(check: _Check) -> str:
    with check.lock:
        return check.state


def _set_state(check: _Check, state: str) -> None:
    with check.lock:
        check.state = state


def _settle(check: _Check, expected: str, state: str, **fields) -> bool:
    """Store fields and move to state, only if the check is still in expected. False when another call won."""
    with check.lock:
        if check.state != expected:
            return False
        for key, value in fields.items():
            setattr(check, key, value)
        check.state = state
        return True


def _start_last(check: _Check, now: float) -> None:
    with check.lock:
        check.state = TAKING_LAST
        check.last = []
        check.tries = 0
        check.look_start = check.next_try = now


def _last_start_due(check: _Check) -> float:
    """When the last look may start: 300 s after the newest first frame, or when the marks were judged if later."""
    due = check.first[-1].t + WAIT_S
    return due if check.judged_at is None else max(due, check.judged_at)


def _job_problem(check: _Check, job: tuple[str, str | None] | None) -> str | None:
    if job is None:
        return "job_changed"
    gcode, run_id = job
    if run_id != check.run_id:
        return "job_changed"
    if gcode == "PAUSE":
        return "paused"
    return None if gcode == "RUNNING" else "job_changed"


def _look_full(check: _Check, look: str) -> bool:
    need, tries_max, _, _ = _LOOKS[look]
    frames = check.first if look == "first" else check.last
    return len(frames) >= need or check.tries >= tries_max


def _advance(check: _Check) -> float | None:
    """One look at the check: read the printer, then take, mark or wait as the state says.

    Returns the time of the next look, or None once the check is done.
    """
    now = _now()
    state = _state(check)
    if state == DONE:
        return None
    problem = _job_problem(check, _read_job(check.name))
    if problem:
        return _end_or_look_again(check, state, problem)
    if state in (TAKING_FIRST, TAKING_LAST):
        return _take(check, "first" if state == TAKING_FIRST else "last", now)
    if state == MARKING_FIRST:
        deadline = check.first[-1].t + MARK_FIRST_S
        if now >= deadline:
            return _end_or_look_again(check, state, "no_marks")
        return min(now + WATCH_S, deadline)
    if state == WAITING:
        due = _last_start_due(check)
        if now >= due:
            _start_last(check, now)
        return min(now + WATCH_S, due)
    deadline = check.last[-1].t + LATE_S
    if now >= deadline:
        return _end_or_look_again(check, state, "stale")
    return min(now + WATCH_S, deadline)


def _take(check: _Check, look: str, now: float) -> float | None:
    """Take the next try of a look on its grid, or close the look when it is full."""
    _, _, gap, _ = _LOOKS[look]
    frames = check.first if look == "first" else check.last
    if _look_full(check, look):
        return _close_look(check, look)
    if now < check.next_try:
        return min(now + WATCH_S, check.next_try)
    check.tries += 1
    frame = _try(check, len(frames) + 1)
    if frame is not None:
        with check.lock:
            frames.append(frame)
    if _look_full(check, look):
        return _close_look(check, look)
    now = _now()
    check.next_try = check.look_start + gap * (math.floor((now - check.look_start) / gap) + 1)
    return min(now + WATCH_S, check.next_try)


def _close_look(check: _Check, look: str) -> float | None:
    frames = check.first if look == "first" else check.last
    if len(frames) < _LOOKS[look][3]:
        return _end_or_look_again(check, _state(check), "no_picture")
    if look == "first":
        _set_state(check, MARKING_FIRST)
        return min(_now() + WATCH_S, frames[-1].t + MARK_FIRST_S)
    _set_state(check, MARKING_LAST)
    return min(_now() + WATCH_S, frames[-1].t + LATE_S)


def _try(check: _Check, n: int) -> _Frame | None:
    """One try at a frame: a new picture of the right size, saved as PNG, or None when the try fails."""
    t = _now()
    try:
        raw = _capture(check.name)
    except Exception as exc:  # noqa: BLE001 - a raising capture is one failed try, not a stopped check
        log.warning("spot check: a frame try raised %s", type(exc).__name__)
        return None
    if not raw:
        return None
    digest = hashlib.sha256(raw).digest()
    try:
        image = Image.open(io.BytesIO(raw)).convert("RGB")
    except (OSError, ValueError) as exc:
        log.warning("spot check: a frame could not be read: %s", type(exc).__name__)
        return None
    size = image.size
    if check.size is not None and size != check.size:
        log.warning("spot check: a frame has another size than the first frame")
        return None
    with check.lock:
        if digest in check.digests:
            return None
    file = _new_name(check.name, f"spot{n}", check.offset + t)
    path = public_url.GENERATED_DIR / file
    try:
        image.save(path, "PNG")
    except OSError as exc:
        log.warning("spot check: a frame could not be saved: %s", type(exc).__name__)
        return None
    with check.lock:
        if check.size is None:
            check.size = size
        check.digests.add(digest)
    return _Frame(n, t, size, file, public_url.generated_url(path))


def _end(check: _Check, expected: str, reason: str) -> bool:
    """End the check on its own, with the answer its reason gives. Nothing is judged, so no alert."""
    sheet_file, sheet = _make_sheet(check, check.first_rows, check.last_rows)
    won = _settle(check, expected, DONE, answer=COULD_NOT_TELL, reason=reason, sheet=sheet, sheet_file=sheet_file)
    if not won:
        _remove_files([sheet_file])
    return won


def _end_or_look_again(check: _Check, expected: str, reason: str) -> float | None:
    """End the check; None once it is done, else the time of the next look when another call moved it on first."""
    _end(check, expected, reason)
    return None if _state(check) == DONE else _now()


def _drive(check: _Check) -> None:
    """The check's own thread: look, wait, look again until it is done."""
    try:
        while True:
            wake = _advance(check)
            if wake is None:
                return
            _sleep(max(0.0, wake - _now()))
    except Exception as exc:  # noqa: BLE001 - the check must end, whatever broke inside it
        log.exception("spot check broke off on %s", type(exc).__name__)
        _break_off(check)


def _break_off(check: _Check) -> None:
    """End a check whose own thread broke. No sheet and no picture, so nothing here can fail in turn."""
    with check.lock:
        if check.state != DONE:
            check.state = DONE
            check.answer, check.reason = COULD_NOT_TELL, "broke_off"


# ---- judging marks ----

def _judge(check: _Check, marks) -> dict:
    with check.lock:
        state = check.state
        if state == DONE:
            return {"error": ENDED, "result": _answer(check)}
        if state not in (MARKING_FIRST, MARKING_LAST):
            return {"error": NOT_MARKING}
        frames = check.first if state == MARKING_FIRST else check.last
        rows, problem = _marks_rows(marks, len(frames), check.size)
    if problem:
        return {"error": problem}
    job_problem = _job_problem(check, _read_job(check.name))
    if job_problem:
        return _reply(check, _end(check, state, job_problem))
    now = _now()
    width = check.size[0]
    if state == MARKING_FIRST:
        first_rows, last_rows = rows, check.last_rows
        answer, reason = first_look(rows, width)
    else:
        first_rows, last_rows = check.first_rows, rows
        wait_s = check.last[0].t - check.first[-1].t
        answer, reason = last_look(rows, check.first_rows, width, wait_s, now - check.last[-1].t)
    ends = answer is not None
    fields: dict = {"first_rows": first_rows, "last_rows": last_rows}
    sheet_file = None
    if ends:
        sheet_file, sheet = _make_sheet(check, first_rows, last_rows)
        fields.update(answer=answer, reason=reason, sheet=sheet, sheet_file=sheet_file)
    else:
        fields["judged_at"] = now
    if not _settle(check, state, DONE if ends else WAITING, **fields):
        _remove_files([sheet_file])
        return _reply(check, False)
    if ends:
        _alert_if_due(check)
    return _reply(check, True)


def _alert_if_due(check: _Check) -> None:
    if check.answer == "confirmed":
        kind, severity = "spot_confirmed", "high"
    elif check.reason == "nothing_moved" and _model_name(check.name) not in SLIDING:
        kind, severity = "spot_unsettled", "low"
    else:
        return
    with check.lock:
        full = _answer(check)
    payload = {key: full[key] for key in ("check_id", "run_id", "what", "answer", "reason", "sheet", "seconds_between")}
    notifications.raise_alert(check.name, kind, severity, payload)


def _reply(check: _Check, won: bool) -> dict:
    with check.lock:
        if check.state != DONE:
            return _view(check)
        answer = _answer(check)
    return answer if won else {"error": ENDED, "result": answer}


# ---- answers ----

def _status(check: _Check) -> dict:
    with check.lock:
        return _answer(check) if check.state == DONE else _view(check)


def _times(check: _Check) -> tuple[float | None, float | None]:
    """(ready_at, marks_due) for the state, as monotonic seconds."""
    state = check.state
    if state == TAKING_FIRST:
        return check.t0 + FIRST_READY_S, None
    if state == MARKING_FIRST:
        return check.first[-1].t, check.first[-1].t + MARK_FIRST_S
    if state == WAITING:
        return _last_start_due(check) + LAST_READY_S, None
    if state == TAKING_LAST:
        return check.look_start + LAST_READY_S, None
    if state == MARKING_LAST:
        return check.last[-1].t, check.last[-1].t + LATE_S
    return None, None


def _view(check: _Check) -> dict:
    """The answer while the check is open. The caller holds check.lock."""
    ready, due = _times(check)
    view = {
        "check_id": check.id, "state": check.state, "what": check.what,
        "ready_at": _iso(check, ready), "marks_due": _iso(check, due), "next": NEXT_LINE[check.state],
    }
    if check.state in (MARKING_FIRST, MARKING_LAST):
        frames = check.last if check.state == MARKING_LAST else check.first
        view["frames"] = [_frame_row(frame) for frame in frames]
    return view


def _answer(check: _Check) -> dict:
    """The whole answer of a check. The caller holds check.lock."""
    first_rows, last_rows = check.first_rows, check.last_rows
    line = fit_line(first_rows, check.size[0]) if first_rows and check.size else None
    worst = None
    if line is not None:
        rows = (last_rows or []) if check.last is not None else (first_rows or [])
        dist = misses(rows, line) if rows else []
        worst = round(max(dist), 1) if dist else None
    out = {
        "check_id": check.id, "state": DONE, "answer": check.answer, "reason": check.reason, "what": check.what,
        "first": _look_view(check.first, first_rows), "last": _look_view(check.last, last_rows),
        "seconds_between": int(math.floor(check.last[0].t - check.first[-1].t)) if check.last else None,
        "slope": None if line is None else round(line[0], 3),
        "worst_miss": worst, "sheet": check.sheet, "run_id": check.run_id,
        "meaning": _MEANING.get(check.reason),
    }
    if check.sheet is None and check.sheet_file is not None:
        out["sheet_file"] = check.sheet_file
    return out


def _look_view(frames: list[_Frame] | None, rows: list[dict] | None) -> dict | None:
    if frames is None:
        return None
    seen, clear = counts(rows) if rows is not None else (None, None)
    return {"seen": seen, "clear": clear, "frames": len(frames)}


def _frame_row(frame: _Frame) -> dict:
    row = {"n": frame.n, "url": frame.url, "width": frame.size[0], "height": frame.size[1]}
    if frame.url is None:
        row["file"] = frame.file
    return row


def _started(check: _Check) -> dict:
    out = {"check_id": check.id, "ready_at": _iso(check, check.t0 + FIRST_READY_S), "crop": check.crop,
           "next": NEXT_TAKING}
    if check.crop is None:
        out["crop_file"] = check.crop_file
    return out


# ---- pictures and files ----

def _iso(check: _Check, t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(math.floor(check.offset + t), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", str(name))


def _new_name(printer: str, kind: str, epoch: float) -> str:
    stamp = datetime.fromtimestamp(math.floor(epoch), timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"photo_{_safe(printer)}-{kind}_{stamp}_{secrets.token_hex(3)}.png"


def _save(printer: str, kind: str, image: Image.Image, epoch: float) -> tuple[str | None, str | None]:
    """Save a PNG in the generated folder: (file name, address), with None for what failed."""
    file = _new_name(printer, kind, epoch)
    path = public_url.GENERATED_DIR / file
    try:
        image.save(path, "PNG")
    except OSError as exc:
        log.warning("spot check: a %s picture could not be saved: %s", kind, type(exc).__name__)
        return None, None
    return file, public_url.generated_url(path)


def _square(image: Image.Image, centre, side_px: float, out_px: int):
    """A square cut of the picture round centre, kept inside it, enlarged. Returns (cut, left, top, scale)."""
    w, h = image.size
    side = max(1, min(round(side_px), w, h))
    left = min(max(0, round(centre[0] - side / 2)), w - side)
    top = min(max(0, round(centre[1] - side / 2)), h - side)
    cut = image.crop((left, top, left + side, top + side)).resize((out_px, out_px), Image.Resampling.LANCZOS)
    return cut, left, top, out_px / side


def _ring(draw: ImageDraw.ImageDraw, point, frame_box, radius: int, width: int, colour) -> None:
    left, top, scale = frame_box
    x, y = (point[0] - left) * scale, (point[1] - top) * scale
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=colour, width=width)


def _make_crop(check: _Check, picture: Image.Image) -> tuple[str | None, str | None]:
    scale = picture.width / FULL_WIDTH
    centre = ((check.spot[0] + check.anchor[0]) / 2, (check.spot[1] + check.anchor[1]) / 2)
    cut, left, top, k = _square(picture, centre, CROP_PX * scale, CROP_OUT)
    draw = ImageDraw.Draw(cut)
    radius, width = max(1, round(RING_PX * scale)), max(1, round(RING_W * scale))
    _ring(draw, check.spot, (left, top, k), radius, width, (255, 0, 255))
    _ring(draw, check.anchor, (left, top, k), radius, width, (0, 255, 255))
    return _save(check.name, "spotcrop", cut, check.offset + _now())


def _cuts(label: str, frames: list[_Frame], rows: list[dict] | None) -> list[tuple[str, _Frame, list[float]]]:
    out = []
    for frame, row in zip(frames, rows or []):
        point = row["spot"] or row["anchor"]
        if point is not None:
            out.append((label, frame, point))
    return out


def _sheet_image(cuts, size: tuple[int, int]) -> Image.Image:
    """The sheet: each cut is read from its saved file. A missing or broken file raises OSError or ValueError."""
    scale = size[0] / FULL_WIDTH
    cols = min(CUT_COLS, len(cuts))
    rows = -(-len(cuts) // CUT_COLS)
    step = CUT_OUT + CUT_GAP
    sheet = Image.new("RGB", (cols * CUT_OUT + (cols + 1) * CUT_GAP, rows * CUT_OUT + (rows + 1) * CUT_GAP),
                      (0, 0, 0))
    draw = ImageDraw.Draw(sheet)
    for i, (label, frame, point) in enumerate(cuts):
        x, y = CUT_GAP + (i % CUT_COLS) * step, CUT_GAP + (i // CUT_COLS) * step
        with Image.open(public_url.GENERATED_DIR / frame.file) as source_image:
            cut = _square(source_image.convert("RGB"), point, CUT_PX * scale, CUT_OUT)[0]
        sheet.paste(cut, (x, y))
        text = f"{label}-{frame.n}"
        draw.rectangle((x, y, x + 7 * len(text) + 4, y + 14), fill=(0, 0, 0))
        draw.text((x + 2, y + 1), text, fill=(255, 255, 255))
    return sheet


def _make_sheet(check: _Check, first_rows: list[dict] | None, last_rows: list[dict] | None):
    """The sheet of every frame with a point, or (None, None) when there is none or it fails."""
    cuts = _cuts("1", check.first, first_rows) + _cuts("2", check.last or [], last_rows)
    if not cuts or check.size is None:
        return None, None
    try:
        sheet = _sheet_image(cuts, check.size)
    except (OSError, ValueError) as exc:
        log.warning("spot check: the sheet could not be made: %s", type(exc).__name__)
        return None, None
    return _save(check.name, "spotsheet", sheet, check.offset + _now())


def _files_of(check: _Check) -> list[str | None]:
    return [frame.file for frame in check.first + (check.last or [])] + [check.crop_file, check.sheet_file]


def _remove_files(names) -> None:
    """Remove the named files from the generated folder. Only the names given are touched."""
    for name in names:
        if not name:
            continue
        try:
            (public_url.GENERATED_DIR / name).unlink(missing_ok=True)
        except OSError as exc:
            log.warning("spot check: a picture could not be removed: %s", type(exc).__name__)
