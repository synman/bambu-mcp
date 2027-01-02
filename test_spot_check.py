"""Tests for tools/spot_check.py: the state table, the marks, the answers, the alerts and the files.

A fake clock, sleep, capture and printer stand in for the real ones. Nothing waits and no printer is touched.
Run directly (no pytest needed): .venv/bin/python3 test_spot_check.py
"""
from __future__ import annotations

import contextlib
import inspect
import io
import logging
import math
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import notifications
import public_url
from camera import job_monitor, spot_rule
from camera.spot_rule import fit_line, misses
from session_manager import session_manager as SM
from test_spot_rule import GLARE_FIRST, GLARE_LAST, REAL_FIRST, REAL_LAST
from tools import spot_check as sc

PHOTO = "photo_test_20270101-000000_aaaaaa.png"
WIDE = "photo_test_20270101-000000_cccccc.png"
SPOT = [1234.0, 219.0]
ANCHOR = [1385.0, 250.0]
WHAT = "small blob on the wall"
H = 300
NEXT_TAKING = "Call finish_spot_check with this check_id after ready_at to get the frames."
NEXT_MARKING = "Have a fresh reader mark every frame, then call finish_spot_check with the marks before marks_due."
NEXT_WAITING = "Wait until ready_at, then call finish_spot_check with this check_id for the last frames."
SEAMS = ("_now", "_wall", "_sleep", "_capture", "_read_job", "_model_name", "_launch")


def _png(index, w=1920, h=H):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (index % 256, (index // 256) % 256, 9)).save(buf, "PNG")
    return buf.getvalue()


def _iso(epoch):
    return datetime.fromtimestamp(math.floor(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp_iso(stamp):
    return datetime.strptime(stamp, "%Y%m%d-%H%M%S").strftime("%Y-%m-%dT%H:%M:%SZ")


def _marks(rows):
    return [dict(n=i + 1, mark=r["mark"], spot=r["spot"], anchor=r["anchor"]) for i, r in enumerate(rows)]


class _World:
    """The printer, the clocks and the camera of one test."""

    def __init__(self):
        self.t = 1_800_000_000.0  # monotonic seconds
        self.wall_offset = 1_700_000_000.0  # epoch seconds = wall_offset + t, until a test moves it
        self.gcode, self.run, self.connected, self.model = "RUNNING", "run-1", True, "A1"
        self.budget = None  # good frames still to give; None is no limit, 0 gives only failed tries
        self.scripted = []  # answers for the next captures, before the budget; an exception is raised
        self.shots = 0
        self.alerts = []
        self.boom = False  # printer reads from a check's own thread raise
        self.on_job = None  # run once, in the next printer read, before the read answers

    def now(self):
        return self.t

    def wall(self):
        return self.wall_offset + self.t

    def sleep(self, seconds):
        self.t += seconds

    def capture(self, name):
        if self.scripted:
            item = self.scripted.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self.budget == 0:
            return None
        if self.budget is not None:
            self.budget -= 1
        self.shots += 1
        return _png(self.shots)

    def job(self, name):
        if self.on_job is not None:
            hook, self.on_job = self.on_job, None
            hook()
        if self.boom and threading.current_thread() is not threading.main_thread():
            raise RuntimeError("the printer read broke")
        return (self.gcode, self.run) if self.connected else None

    def model_name(self, name):
        return self.model

    def alert(self, name, kind, severity, payload):
        self.alerts.append((kind, severity, payload))


@contextlib.contextmanager
def _bench(launch=False, urls=True):
    tmp = Path(tempfile.mkdtemp())
    world = _World()
    (tmp / PHOTO).write_bytes(_png(0))
    saved = {name: getattr(sc, name) for name in SEAMS}
    saved_public = (public_url.GENERATED_DIR, public_url.generated_url, notifications.raise_alert)
    sc._now, sc._wall, sc._sleep, sc._capture = world.now, world.wall, world.sleep, world.capture
    sc._read_job, sc._model_name = world.job, world.model_name
    if not launch:
        sc._launch = lambda check: None
    public_url.GENERATED_DIR = tmp
    public_url.generated_url = (lambda path: f"http://127.0.0.1/api/generated?file={Path(path).name}") if urls \
        else (lambda path: None)
    notifications.raise_alert = world.alert
    with sc._TABLE:
        sc._current.clear()
        sc._by_id.clear()
    try:
        yield world, tmp
    finally:
        for name, value in saved.items():
            setattr(sc, name, value)
        public_url.GENERATED_DIR, public_url.generated_url, notifications.raise_alert = saved_public
        shutil.rmtree(tmp, ignore_errors=True)


def _photo(tmp, width):
    (tmp / WIDE).write_bytes(_png(0, width, H))


def _start(**over):
    args = {"name": "test", "photo": PHOTO, "spot": SPOT, "anchor": ANCHOR, "what": WHAT}
    args.update(over)
    return sc.start_spot_check(**args)


def _check(cid):
    return sc._by_id[cid]


def _drive_to(world, cid, state):
    """Step the check's own looks, moving the clock to each wake, until it is in state or ends.

    Every wake must come within the five seconds the check promises.
    """
    check = _check(cid)
    for _ in range(500):
        if sc._state(check) == state:
            return
        wake = sc._advance(check)
        if wake is None:
            break
        assert wake - world.t <= 5.0 + 1e-9, (sc._state(check), wake - world.t)
        world.t = max(world.t, wake)
    assert sc._state(check) == state, f"the check is in {sc._state(check)}, not {state}"


def _to_waiting(world, cid, first=REAL_FIRST[0:12]):
    _drive_to(world, cid, "marking_first")
    return sc.finish_spot_check(cid, _marks(first))


def _full_look(world, cid, first, last):
    _to_waiting(world, cid, first)
    _drive_to(world, cid, "marking_last")
    return sc.finish_spot_check(cid, _marks(last))


def _to_taking_last(world, cid):
    _to_waiting(world, cid)
    check = _check(cid)
    world.t = check.first[-1].t + 300.0
    sc._advance(check)
    assert sc._state(check) == "taking_last"


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _source_reasons():
    """Every reason the rule and the check can end with, read from their source."""
    rule_src = inspect.getsource(spot_rule.first_look) + inspect.getsource(spot_rule.last_look)
    rule = set(re.findall(r'return\s+"[a-z_]+",\s*"([a-z_]+)"', rule_src))
    module_src = inspect.getsource(sc)
    own = set(re.findall(r'_end(?:_or_look_again)?\(check, [^,]+, "([a-z_]+)"\)', module_src))
    own |= set(re.findall(r'return "([a-z_]+)"', inspect.getsource(sc._job_problem)))
    own |= set(re.findall(r'check\.answer, check\.reason = COULD_NOT_TELL, "([a-z_]+)"', module_src))
    return rule | own


# ---- start ----

def test_start_answers_at_once_and_sends_nothing_to_the_printer():
    with _bench() as (world, _):
        t0 = world.t
        answer = _start()
        assert set(answer) == {"check_id", "ready_at", "crop", "next"}, answer
        assert len(answer["check_id"]) == 12 and set(answer["check_id"]) <= set("0123456789abcdef")
        assert answer["ready_at"] == _iso(world.wall_offset + t0 + 165)
        assert answer["next"] == NEXT_TAKING
        assert answer["crop"].startswith("http://127.0.0.1/api/generated?file=photo_test-spotcrop_")
        assert world.shots == 0


def test_the_crop_is_800_square_and_the_sheet_is_1000_wide_with_four_in_a_row_and_margins():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        check = _check(cid)
        assert Image.open(tmp / check.crop_file).size == (800, 800)
        assert check.sheet is not None
        assert Image.open(tmp / check.sheet_file).size == (1000, 1000)


def test_without_addresses_the_answer_names_the_files():
    with _bench(urls=False) as (world, _):
        answer = _start()
        assert answer["crop"] is None and answer["crop_file"].startswith("photo_test-spotcrop_")
        cid = answer["check_id"]
        _drive_to(world, cid, "marking_first")
        frames = sc.finish_spot_check(cid)["frames"]
        assert len(frames) == 12
        assert all(set(row) == {"n", "url", "width", "height", "file"} and row["url"] is None
                   and row["file"].startswith("photo_test-spot") for row in frames), frames


def test_a_crop_that_cannot_be_made_starts_nothing():
    with _bench() as (world, _):
        real = sc._make_crop
        sc._make_crop = lambda check, picture: (None, None)
        try:
            answer = _start()
        finally:
            sc._make_crop = real
        assert answer == {"error": "the crop could not be made, so no check was started"}, answer
        assert sc._current == {} and sc._by_id == {}


def test_a_start_that_loses_to_an_open_check_removes_the_crop_it_made():
    with _bench() as (world, tmp):
        real = sc._make_crop
        made = []

        def racing(check, picture):
            out = real(check, picture)
            made.append(out[0])
            sc._current["test"] = sc._Check("test", WHAT, "run-1", [1.0, 1.0], [2.0, 1.0], 0.0)
            return out

        sc._make_crop = racing
        try:
            answer = _start()
        finally:
            sc._make_crop = real
        assert answer["error"].startswith("a check is already open on this printer"), answer
        assert made and not (tmp / made[0]).exists()


def test_a_thread_that_cannot_start_takes_the_check_out_and_its_crop():
    with _bench() as (world, tmp):

        def no_thread(check):
            raise RuntimeError("no threads left")

        sc._launch = no_thread
        answer = _start()
        assert answer == {"error": "the check could not be started, so nothing was kept"}, answer
        assert sc._current == {} and sc._by_id == {}
        assert not list(tmp.glob("photo_test-spotcrop_*"))


def test_a_check_runs_on_a_named_daemon_thread():
    seen = []
    real = sc._drive
    sc._drive = lambda check: seen.append((threading.current_thread().name, threading.current_thread().daemon))
    try:
        sc._launch(sc._Check("p", WHAT, "r", [1.0, 1.0], [2.0, 1.0], 0.0))
        deadline = time.monotonic() + 5
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        sc._drive = real
    assert seen and seen[0][0].startswith("spot-check-") and seen[0][1] is True, seen


def test_the_printer_name_in_file_names_has_only_letters_digits_and_underscores():
    with _bench() as (world, _):
        check = _check(_start(name="bed/1 x")["check_id"])
        assert re.fullmatch(r"photo_bed_1_x-spotcrop_\d{8}-\d{6}_[0-9a-f]{6}\.png", check.crop_file), check.crop_file
        assert public_url.generated_file(check.crop_file) is not None, "the REST API does not serve the crop"


def test_the_crop_rings_the_spot_magenta_and_the_anchor_cyan():
    with _bench() as (world, tmp):
        check = _check(_start()["check_id"])
        crop = Image.open(tmp / check.crop_file).convert("RGB")
        mid = ((SPOT[0] + ANCHOR[0]) / 2, (SPOT[1] + ANCHOR[1]) / 2)
        left, top, k = sc._square(Image.new("RGB", (1920, H)), mid, 400, 800)[1:]
        for colour, point in (((255, 0, 255), SPOT), ((0, 255, 255), ANCHOR)):
            pts = [(i % crop.width, i // crop.width) for i, p in enumerate(crop.getdata()) if p == colour]
            assert pts, colour
            cx, cy = sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)
            want = ((point[0] - left) * k, (point[1] - top) * k)
            assert math.hypot(cx - want[0], cy - want[1]) < 10, (colour, cx, cy, want)


def test_a_cut_stays_inside_the_picture():
    img = Image.new("RGB", (1920, 1080))
    cut, left, top, _ = sc._square(img, (5.0, 5.0), 400, 800)
    assert (left, top, cut.size) == (0, 0, (800, 800))
    _, left, top, _ = sc._square(img, (1915.0, 1075.0), 400, 800)
    assert (left, top) == (1520, 680)


def test_read_job_needs_a_watch_and_a_connected_session():
    real_watch, real_connected = job_monitor.get_watch, SM.is_connected
    running = {"gcode_state": "RUNNING", "run_id": "r1"}
    try:
        job_monitor.get_watch = lambda name: running
        SM.is_connected = lambda name: False
        assert sc._read_job("p") is None
        job_monitor.get_watch = lambda name: None
        SM.is_connected = lambda name: True
        assert sc._read_job("p") is None
        job_monitor.get_watch = lambda name: running
        assert sc._read_job("p") == ("RUNNING", "r1")
    finally:
        job_monitor.get_watch, SM.is_connected = real_watch, real_connected


def test_model_name_is_the_config_printer_model_name():
    real = SM.get_config
    try:
        SM.get_config = lambda name: SimpleNamespace(printer_model=SimpleNamespace(name="A1_MINI", value="N1"))
        assert sc._model_name("p") == "A1_MINI"
        SM.get_config = lambda name: None
        assert sc._model_name("p") == ""
    finally:
        SM.get_config = real


def test_a_clock_that_jumps_moves_neither_the_look_nor_the_times_shown():
    with _bench() as (world, _):
        answer = _start()
        cid = answer["check_id"]
        check = _check(cid)
        stamp = re.search(r"spotcrop_(\d{8}-\d{6})_", check.crop_file).group(1)
        assert _stamp_iso(stamp) == _iso(world.wall_offset + check.t0)
        _drive_to(world, cid, "marking_first")
        offset = world.wall_offset
        world.wall_offset -= 3600.0
        view = sc.finish_spot_check(cid)
        assert view["ready_at"] == _iso(offset + check.first[-1].t), view
        sc.finish_spot_check(cid, _marks(REAL_FIRST[0:12]))
        _drive_to(world, cid, "marking_last")
        answer = sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        assert answer["answer"] == "confirmed" and answer["seconds_between"] == 300, answer


def test_full_width_is_the_rules_number():
    assert sc.FULL_WIDTH is spot_rule.FULL_WIDTH


# ---- state table: taking_first ----

def test_taking_first_goes_to_marking_at_twelve_frames_fifteen_seconds_apart():
    with _bench() as (world, _):
        t0 = world.t
        cid = _start()["check_id"]
        _drive_to(world, cid, "marking_first")
        check = _check(cid)
        assert len(check.first) == 12 and check.tries == 12
        assert [f.t - t0 for f in check.first] == [15.0 * i for i in range(12)]
        view = sc.finish_spot_check(cid)
        assert view["state"] == "marking_first" and view["next"] == NEXT_MARKING
        assert view["ready_at"] == _iso(world.wall_offset + check.first[-1].t)
        assert view["marks_due"] == _iso(world.wall_offset + check.first[-1].t + 600)
        assert len(view["frames"]) == 12 and set(view["frames"][0]) == {"n", "url", "width", "height"}


def test_taking_first_shows_no_frames_while_pictures_are_taken():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        view = sc.finish_spot_check(cid)
        assert view["state"] == "taking_first" and "frames" not in view
        assert view["ready_at"] == _iso(world.wall_offset + _check(cid).t0 + 165), view


def test_taking_first_with_six_frames_in_sixteen_tries_goes_to_marking():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        world.budget = 6
        _drive_to(world, cid, "marking_first")
        assert len(_check(cid).first) == 6 and _check(cid).tries == 16


def test_taking_first_with_five_frames_in_sixteen_tries_is_no_picture():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        world.budget = 5
        _drive_to(world, cid, "done")
        answer = sc.finish_spot_check(cid)
        assert _check(cid).tries == 16
        assert answer["answer"] == "could_not_tell" and answer["reason"] == "no_picture"
        assert answer["first"] == {"seen": None, "clear": None, "frames": 5}
        assert answer["state"] == "done" and "next" not in answer and world.alerts == []


def test_a_try_that_overruns_skips_the_grid_points_it_missed():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        check = _check(cid)
        t0 = check.t0
        sc._advance(check)
        assert check.next_try == t0 + 15
        world.t = t0 + 40
        sc._advance(check)
        assert len(check.first) == 2 and check.next_try == t0 + 45


def test_a_capture_that_raises_is_one_failed_try():
    with _bench() as (world, _):
        check = _check(_start()["check_id"])
        world.scripted = [RuntimeError("camera busy")]
        sc._advance(check)
        assert check.first == [] and check.tries == 1 and sc._state(check) == "taking_first"


# ---- state table: marking_first ----

def test_marking_first_with_no_marks_ends_ten_minutes_after_the_newest_frame():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _drive_to(world, cid, "marking_first")
        check = _check(cid)
        newest = check.first[-1].t
        world.t = newest + 599
        assert sc._advance(check) is not None and sc._state(check) == "marking_first"
        world.t = newest + 600
        assert sc._advance(check) is None
        answer = sc.finish_spot_check(cid)
        assert answer["reason"] == "no_marks" and answer["answer"] == "could_not_tell"


def test_a_last_look_under_five_minutes_after_the_first_is_too_soon():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        check = _check(cid)
        for frame in check.last:
            frame.t -= 50.0
        answer = sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        assert answer["reason"] == "too_soon" and answer["answer"] == "could_not_tell", answer


def test_a_first_look_that_ends_the_check_is_done_at_once():
    clear = [{"n": i, "mark": "clear", "spot": None, "anchor": None} for i in range(1, 13)]
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _drive_to(world, cid, "marking_first")
        answer = sc.finish_spot_check(cid, clear)
        assert answer["answer"] == "not_confirmed" and answer["reason"] == "not_there"
        assert sc._state(_check(cid)) == "done" and world.alerts == []


def test_a_first_look_that_says_look_again_goes_to_waiting():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        view = _to_waiting(world, cid)
        assert view["state"] == "waiting" and view["next"] == NEXT_WAITING
        assert view["ready_at"] == _iso(world.wall_offset + _check(cid).first[-1].t + 315)
        assert view["marks_due"] is None and "frames" not in view


def test_late_marks_start_the_last_look_when_judged_and_ready_at_follows():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        check = _check(cid)
        _drive_to(world, cid, "marking_first")
        judged = check.first[-1].t + 400
        world.t = judged
        view = sc.finish_spot_check(cid, _marks(REAL_FIRST[0:12]))
        assert view["state"] == "waiting" and view["ready_at"] == _iso(world.wall_offset + judged + 15), view
        _drive_to(world, cid, "marking_last")
        assert check.last[0].t == judged and check.last[1].t == judged + 5


def test_marks_due_in_the_last_look_is_180_seconds_after_its_newest_frame():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        check = _check(cid)
        view = sc.finish_spot_check(cid)
        assert view["state"] == "marking_last"
        assert view["marks_due"] == _iso(world.wall_offset + check.last[-1].t + 180)


# ---- state table: waiting, taking_last, marking_last ----

def test_waiting_lasts_300_seconds_after_the_newest_first_frame():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        check = _check(cid)
        world.t = check.first[-1].t + 299
        sc._advance(check)
        assert sc._state(check) == "waiting"
        world.t = check.first[-1].t + 300
        sc._advance(check)
        assert sc._state(check) == "taking_last"


def test_taking_last_with_one_frame_is_no_picture():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_taking_last(world, cid)
        world.budget = 1
        _drive_to(world, cid, "done")
        answer = sc.finish_spot_check(cid)
        assert _check(cid).tries == 6
        assert answer["reason"] == "no_picture" and answer["last"]["frames"] == 1


def test_taking_last_takes_four_frames_five_seconds_apart():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_taking_last(world, cid)
        world.budget = 4
        _drive_to(world, cid, "marking_last")
        check = _check(cid)
        assert [f.t - check.last[0].t for f in check.last] == [0.0, 5.0, 10.0, 15.0]
        assert check.last[0].t == check.first[-1].t + 300.0


def test_two_frames_in_six_tries_are_enough_for_the_last_look():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_taking_last(world, cid)
        world.budget = 2
        _drive_to(world, cid, "marking_last")
        assert len(_check(cid).last) == 2 and _check(cid).tries == 6


def test_marking_last_is_stale_180_seconds_after_the_newest_last_frame():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        check = _check(cid)
        newest = check.last[-1].t
        world.t = newest + 179
        assert sc._advance(check) is not None and sc._state(check) == "marking_last"
        world.t = newest + 180
        assert sc._advance(check) is None
        answer = sc.finish_spot_check(cid)
        assert answer["reason"] == "stale" and answer["answer"] == "could_not_tell"


def test_late_is_counted_from_the_newest_last_frame():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        world.t = _check(cid).last[-1].t + 170
        answer = sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        assert answer["reason"] == "still_there", answer


# ---- whole runs with the numbers of test_spot_rule.py ----

def test_real_mark_runs_from_start_to_confirmed_and_raises_one_alert():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        answer = _full_look(world, cid, REAL_FIRST[0:12], REAL_LAST[0:4])
        assert answer["check_id"] == cid and answer["answer"] == "confirmed", answer
        assert answer["reason"] == "still_there" and answer["seconds_between"] == 300
        assert type(answer["seconds_between"]) is int
        assert answer["run_id"] == "run-1" and answer["what"] == WHAT and answer["state"] == "done"
        assert answer["meaning"].startswith("it moves with the part")
        assert answer["first"]["frames"] == 12 and answer["last"] == {"seen": 4, "clear": 0, "frames": 4}, answer
        assert answer["slope"] == 0.84 and answer["worst_miss"] == 4.2
        assert len(world.alerts) == 1
        kind, severity, payload = world.alerts[0]
        assert (kind, severity) == ("spot_confirmed", "high")
        assert payload == {"check_id": cid, "run_id": "run-1", "what": WHAT, "answer": "confirmed",
                           "reason": "still_there", "sheet": answer["sheet"], "seconds_between": 300}
        assert sc.finish_spot_check(cid) == answer


def test_false_spot_runs_to_gone_and_raises_no_alert():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        answer = _full_look(world, cid, GLARE_FIRST[0:12], GLARE_LAST[0:4])
        assert answer["answer"] == "not_confirmed" and answer["reason"] == "gone", answer
        assert world.alerts == []


def test_a_sheet_that_cannot_be_read_is_null_with_a_warning_and_the_answer_stands():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        (tmp / check.first[0].file).unlink()
        handler = _Records()
        logger = logging.getLogger("bambu_mcp.tools.spot_check")
        logger.addHandler(handler)
        try:
            answer = sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        finally:
            logger.removeHandler(handler)
        assert answer["answer"] == "confirmed" and answer["sheet"] is None, answer
        assert any(r.levelno == logging.WARNING for r in handler.records)
        assert not hasattr(check.first[0], "image")


def test_each_cut_is_as_wide_as_the_picture_width_says_and_the_sheet_has_margins():
    with _bench() as (_, tmp):
        (tmp / "frame_cut.png").write_bytes(_png(3, 960, H))
        frame = sc._Frame(1, 0.0, (960, H), "frame_cut.png", None)
        seen = []
        real = sc._square
        sc._square = lambda image, point, side, out: (seen.append(side), real(image, point, side, out))[1]
        try:
            sheet = sc._sheet_image([("1", frame, [100.0, 100.0])], (960, H))
        finally:
            sc._square = real
        assert seen == [100.0] and sheet.size == (256, 256)


def test_the_sheet_labels_the_first_look_1_and_the_last_look_2():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        labels = []
        real = sc._sheet_image
        sc._sheet_image = lambda cuts, size: (labels.append([c[0] for c in cuts]), real(cuts, size))[1]
        try:
            sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        finally:
            sc._sheet_image = real
        assert labels == [["1"] * 12 + ["2"] * 4], labels


def test_a_call_that_loses_removes_the_sheet_it_made():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        removed = []
        real_remove, real_settle = sc._remove_files, sc._settle
        sc._remove_files = lambda names: (removed.extend(names), real_remove(names))[1]
        sc._settle = lambda *args, **kwargs: False
        try:
            sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        finally:
            sc._remove_files, sc._settle = real_remove, real_settle
        sheets = [name for name in removed if name and "spotsheet" in name]
        assert sheets and not any((tmp / name).exists() for name in sheets), removed


def test_an_end_that_loses_removes_the_sheet_it_made():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_waiting(world, cid)
        world.gcode = "PAUSE"
        removed = []
        real_remove, real_settle = sc._remove_files, sc._settle
        sc._remove_files = lambda names: (removed.extend(names), real_remove(names))[1]
        sc._settle = lambda *args, **kwargs: False
        try:
            sc._advance(check)
        finally:
            sc._remove_files, sc._settle = real_remove, real_settle
        sheets = [name for name in removed if name and "spotsheet" in name]
        assert sheets and not any((tmp / name).exists() for name in sheets), removed


def test_marks_after_the_end_answer_with_the_error_and_the_whole_answer():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        world.budget = 0
        _drive_to(world, cid, "done")
        answer = sc.finish_spot_check(cid, [])
        assert answer["error"] == sc.ENDED and answer["result"]["state"] == "done"
        assert answer["result"]["reason"] == "no_picture"


def test_worst_miss_is_over_the_first_look_when_there_is_no_last_look():
    rows = []
    for i in range(12):
        anchor_x = 1000.0 + 12.0 * i
        rows.append({"mark": "seen", "spot": [0.2 * anchor_x + (7.0 if i == 5 else 0.0), 250.0],
                     "anchor": [anchor_x, 250.0]})
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _drive_to(world, cid, "marking_first")
        answer = sc.finish_spot_check(cid, _marks(rows))
        assert answer["state"] == "done" and answer["last"] is None and answer["answer"] == "not_confirmed", answer
        assert answer["worst_miss"] == round(max(misses(rows, fit_line(rows, 1920.0))), 1)
        assert answer["worst_miss"] > 1.0


# ---- the printer is read at every look ----

def test_a_pause_a_new_run_an_ended_job_and_a_lost_session_end_every_open_state():
    reach = {
        "taking_first": lambda w, c: None,
        "marking_first": lambda w, c: _drive_to(w, c, "marking_first"),
        "waiting": lambda w, c: _to_waiting(w, c),
        "taking_last": lambda w, c: _to_taking_last(w, c),
        "marking_last": lambda w, c: (_to_waiting(w, c), _drive_to(w, c, "marking_last")),
    }
    changes = {
        "a pause": (lambda w: setattr(w, "gcode", "PAUSE"), "paused"),
        "a new run id": (lambda w: setattr(w, "run", "run-2"), "job_changed"),
        "an ended job": (lambda w: setattr(w, "gcode", "FINISH"), "job_changed"),
        "a lost session": (lambda w: setattr(w, "connected", False), "job_changed"),
    }
    for state, go in reach.items():
        for label, (change, reason) in changes.items():
            with _bench() as (world, _):
                cid = _start()["check_id"]
                go(world, cid)
                assert sc._state(_check(cid)) == state, (state, label)
                change(world)
                assert sc._advance(_check(cid)) is None, (state, label)
                answer = sc.finish_spot_check(cid)
                assert answer["reason"] == reason and answer["answer"] == "could_not_tell", (state, label, answer)


def test_the_printer_is_read_again_before_marks_are_judged():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _drive_to(world, cid, "marking_first")
        world.gcode = "PAUSE"
        answer = sc.finish_spot_check(cid, _marks(REAL_FIRST[0:12]))
        assert answer["reason"] == "paused" and answer["answer"] == "could_not_tell"


def test_a_printer_read_that_raises_breaks_the_check_off_through_the_real_thread():
    with _bench(launch=True) as (world, _):
        world.boom = True
        cid = _start()["check_id"]
        deadline = time.monotonic() + 20
        answer = sc.finish_spot_check(cid)
        while "answer" not in answer:
            assert time.monotonic() < deadline, answer
            time.sleep(0.01)
            answer = sc.finish_spot_check(cid)
        assert answer["reason"] == "broke_off" and answer["answer"] == "could_not_tell", answer
        assert answer["sheet"] is None and answer["state"] == "done"


# ---- frames: same picture, broken picture, another size ----

def test_the_same_picture_four_times_is_one_frame():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        check = _check(cid)
        world.scripted = [_png(7)] * 4
        for i in range(4):
            world.t = check.t0 + 15.0 * i
            sc._advance(check)
        assert len(check.first) == 1 and check.tries == 4


def test_a_broken_picture_is_a_failed_try():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        check = _check(cid)
        world.scripted = [b"not a picture"]
        sc._advance(check)
        assert check.first == [] and check.tries == 1


def test_a_picture_of_another_size_is_a_failed_try():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        check = _check(cid)
        world.scripted = [_png(7), _png(8, 960, 150)]
        sc._advance(check)
        world.t = check.t0 + 15.0
        sc._advance(check)
        assert len(check.first) == 1 and check.tries == 2


def test_a_kept_frame_holds_its_name_size_and_time_not_the_picture():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _drive_to(world, cid, "marking_first")
        frame = _check(cid).first[0]
        assert not hasattr(frame, "image") and frame.size == (1920, H) and frame.file.startswith("photo_test-spot1_")


# ---- concurrency and lifetime ----

def test_a_caller_that_never_comes_back_ends_the_check_and_the_next_start_works():
    with _bench(launch=True) as (world, _):
        cid = _start()["check_id"]
        deadline = time.monotonic() + 20
        answer = sc.finish_spot_check(cid)
        while "answer" not in answer:
            assert time.monotonic() < deadline, answer
            time.sleep(0.01)
            answer = sc.finish_spot_check(cid)
        assert answer["reason"] == "no_marks"
        sc._launch = lambda check: None
        assert "error" not in _start()


def test_two_finish_calls_at_once_raise_one_alert_and_both_get_the_answer():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        _drive_to(world, cid, "marking_last")
        marks = _marks(REAL_LAST[0:4])
        results = []
        barrier = threading.Barrier(2)

        def call():
            barrier.wait()
            results.append(sc.finish_spot_check(cid, marks))

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        answers = [r.get("result", r) for r in results]
        assert len(answers) == 2 and answers[0]["answer"] == answers[1]["answer"] == "confirmed", results
        assert sum("error" in r for r in results) == 1
        assert len(world.alerts) == 1


def test_a_second_start_while_one_is_open_is_refused_and_changes_nothing():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        again = _start()
        assert again == {"error": f"a check is already open on this printer: check_id {cid}"}
        assert list(sc._current) == ["test"] and list(sc._by_id) == [cid]
        assert sc._state(_check(cid)) == "taking_first"


def test_the_next_start_forgets_the_check_before():
    with _bench() as (world, _):
        cid = _start()["check_id"]
        world.budget = 0
        _drive_to(world, cid, "done")
        assert "error" not in _start()
        assert sc.finish_spot_check(cid) == {"error": sc.NO_CHECK}


def test_each_bad_start_is_refused_and_keeps_nothing():
    cases = [
        ("unknown printer", lambda w: setattr(w, "connected", False), {}),
        ("paused printer", lambda w: setattr(w, "gcode", "PAUSE"), {}),
        ("finished printer", lambda w: setattr(w, "gcode", "FINISH"), {}),
        ("no run id", lambda w: setattr(w, "run", None), {}),
        ("spot outside the picture", None, {"spot": [2000.0, 250.0]}),
        ("spot 5 px from the anchor", None, {"spot": [1390.0, 250.0]}),
        ("spot 1185 px from the anchor", None, {"spot": [200.0, 250.0]}),
        ("spot not a number", None, {"spot": [float("nan"), 250.0]}),
        ("a spot number too large for a float", None, {"spot": [10 ** 400, 250.0]}),
        ("an anchor number too large for a float", None, {"anchor": [1380.0, 10 ** 400]}),
        ("true as a spot number", None, {"spot": [True, 100.0], "anchor": [12.0, 100.0]}),
        ("false as an anchor number", None, {"spot": [12.0, 100.0], "anchor": [False, 100.0]}),
        ("empty what", None, {"what": ""}),
        ("what of 81 characters", None, {"what": "x" * 81}),
        ("what on two lines", None, {"what": "a\nb"}),
        ("what with a carriage return", None, {"what": "a\rb"}),
        ("missing photo", None, {"photo": "photo_nope_20270101-000000_bbbbbb.png"}),
    ]
    for label, change, over in cases:
        with _bench() as (world, _):
            if change:
                change(world)
            answer = _start(**over)
            assert "error" in answer and "check_id" not in answer, (label, answer)
            assert sc._current == {} and sc._by_id == {} and world.alerts == [], label


def test_distance_between_spot_and_anchor_passes_at_its_exact_edges():
    for width, lo, hi in ((1920, 10.0, 200.0), (960, 5.0, 100.0)):
        anchor = [300.0, 150.0] if width == 960 else [1000.0, 150.0]
        for dist, ok in ((lo, True), (lo - 0.1, False), (hi, True), (hi + 0.1, False)):
            with _bench() as (_, tmp):
                _photo(tmp, width)
                answer = _start(photo=WIDE, anchor=anchor, spot=[anchor[0] + dist, anchor[1]])
                assert ("check_id" in answer) == ok, (width, dist, answer)


def test_points_at_the_frame_edges():
    cases = (
        ([1920.0, 150.0], [1900.0, 150.0], False),
        ([1000.0, 300.0], [990.0, 290.0], False),
        ([-1.0, 150.0], [10.0, 150.0], False),
        ([1000.0, -1.0], [1000.0, 10.0], False),
        ([50.0, 0.0], [0.0, 0.0], True),
        ([1919.0, 299.0], [1900.0, 290.0], True),
    )
    for spot, anchor, ok in cases:
        with _bench():
            answer = _start(spot=spot, anchor=anchor)
            assert ("check_id" in answer) == ok, (spot, anchor, answer)


def test_what_of_80_characters_passes():
    with _bench():
        assert "check_id" in _start(what="x" * 80)


def test_a_bad_row_of_the_marks_is_refused_and_changes_nothing():
    good = _marks(REAL_FIRST[0:12])
    cases = [
        ("a row missing", good[:-1], "n=12"),
        ("an extra row", good + [dict(good[0], n=13)], "n=13"),
        ("a repeated row", good[:-1] + [good[0]], "n=1"),
        ("a row of no frame", [dict(good[0], n=0)] + good[1:], "n=0"),
        ("a row that is not an object", good[:-1] + ["a row that is not an object"], "n=None"),
        ("a seen row without a spot", [dict(good[0], spot=None)] + good[1:], "n=1"),
        ("a seen row with a spot number too large", [dict(good[0], spot=[10 ** 400, 1.0])] + good[1:], "n=1"),
        ("a seen row with a true spot number", [dict(good[0], spot=[True, 100.0])] + good[1:], "n=1"),
        ("a hidden row with a spot", good[:6] + [dict(good[6], spot=[1.0, 1.0])] + good[7:], "n=7"),
        ("an unknown mark", [dict(good[0], mark="maybe")] + good[1:], "n=1"),
        ("a spot outside the frame", [dict(good[0], spot=[2000.0, 250.0])] + good[1:], "n=1"),
        ("an anchor outside the frame", [dict(good[0], anchor=[2000.0, 250.0])] + good[1:], "n=1"),
        ("not a list", "all seen", None),
    ]
    for label, bad, text in cases:
        with _bench() as (world, _):
            cid = _start()["check_id"]
            _drive_to(world, cid, "marking_first")
            answer = sc.finish_spot_check(cid, bad)
            assert "error" in answer, label
            assert text is None or text in answer["error"], (label, answer)
            assert sc._state(_check(cid)) == "marking_first" and _check(cid).first_rows is None, label


def test_marks_sent_in_the_wrong_state_are_refused_and_change_nothing():
    marks = _marks(REAL_FIRST[0:12])
    with _bench() as (world, _):
        cid = _start()["check_id"]
        assert sc.finish_spot_check(cid, marks) == {"error": sc.NOT_MARKING}
        assert sc._state(_check(cid)) == "taking_first"
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_waiting(world, cid)
        assert sc.finish_spot_check(cid, marks) == {"error": sc.NOT_MARKING}
        assert sc._state(_check(cid)) == "waiting"
    with _bench() as (world, _):
        cid = _start()["check_id"]
        _to_taking_last(world, cid)
        assert sc.finish_spot_check(cid, marks) == {"error": sc.NOT_MARKING}
        assert sc._state(_check(cid)) == "taking_last"


def test_an_unknown_check_id_says_a_restart_loses_an_open_check():
    with _bench():
        answer = sc.finish_spot_check("0" * 12)
        assert "error" in answer and "restart" in answer["error"] and "start again" in answer["error"]


def test_the_next_start_removes_the_files_of_the_check_before_and_no_other_file():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        world.budget = 5
        _drive_to(world, cid, "done")
        old = [name for name in sc._files_of(_check(cid)) if name]
        assert len(old) == 6 and all((tmp / name).exists() for name in old)
        (tmp / "keep.txt").write_text("not ours")
        world.budget = None
        assert "error" not in _start()
        assert not any((tmp / name).exists() for name in old)
        assert (tmp / "keep.txt").exists() and (tmp / PHOTO).exists()


# ---- alerts ----

def test_nothing_moved_raises_a_low_alert_only_where_the_bed_does_not_slide():
    still = [{"n": i, "mark": "seen", "spot": [1000.0, 250.0], "anchor": [1000.0, 250.0]} for i in range(1, 13)]
    for model, raised in (("A1", False), ("A1_MINI", False), ("P1S", True)):
        with _bench() as (world, _):
            world.model = model
            cid = _start()["check_id"]
            _drive_to(world, cid, "marking_first")
            answer = sc.finish_spot_check(cid, still)
            assert answer["answer"] == "could_not_tell" and answer["reason"] == "nothing_moved"
            if raised:
                assert [(k, s) for k, s, _ in world.alerts] == [("spot_unsettled", "low")]
                assert world.alerts[0][2]["reason"] == "nothing_moved"
            else:
                assert world.alerts == [], model


def test_every_reason_has_one_sentence_and_every_sentence_has_a_reason():
    found = _source_reasons()
    assert set(sc._MEANING) == found, set(sc._MEANING) ^ found
    assert all(isinstance(text, str) and " " in text for text in sc._MEANING.values())
    assert sc._MEANING["gone"] == "it is gone, or a later layer covers it"


def test_good_first_marks_judged_during_a_lost_no_marks_end_keep_the_check_alive():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _drive_to(world, cid, "marking_first")
        world.t = check.first[-1].t + sc.MARK_FIRST_S
        world.on_job = lambda: sc.finish_spot_check(cid, _marks(REAL_FIRST[0:12]))
        wake = sc._advance(check)
        assert wake is not None and sc._state(check) == "waiting"
        _drive_to(world, cid, "marking_last")
        answer = sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        assert answer["answer"] == "confirmed" and answer["reason"] == "still_there"


def test_a_pause_found_after_good_marks_were_judged_ends_the_check_with_paused():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _drive_to(world, cid, "marking_first")

        def judge_then_pause():
            sc.finish_spot_check(cid, _marks(REAL_FIRST[0:12]))
            world.gcode = "PAUSE"

        world.on_job = judge_then_pause
        wake = sc._advance(check)
        assert wake is not None and sc._state(check) == "waiting"
        sc._drive(check)
        status = sc._status(check)
        assert status["state"] == "done" and status["reason"] == "paused" and status["answer"] == "could_not_tell"


def test_good_last_marks_judged_during_a_stale_end_answer_and_leave_no_sheet_file_behind():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_waiting(world, cid, REAL_FIRST[0:12])
        _drive_to(world, cid, "marking_last")
        world.t = check.last[-1].t + sc.LATE_S
        world.on_job = lambda: sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        assert sc._advance(check) is None
        status = sc._status(check)
        assert status["answer"] == "confirmed" and status["reason"] == "still_there"
        left = {p.name for p in tmp.glob("*.png")} - {PHOTO}
        assert left == {n for n in sc._files_of(check) if n}


def test_the_view_in_marking_last_shows_the_last_looks_four_frames_with_their_own_addresses():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_waiting(world, cid, REAL_FIRST[0:12])
        _drive_to(world, cid, "marking_last")
        with check.lock:
            view = sc._view(check)
        assert [f["n"] for f in view["frames"]] == [1, 2, 3, 4]
        assert [f["url"] for f in view["frames"]] == [f.url for f in check.last]
        assert not {f["url"] for f in view["frames"]} & {f.url for f in check.first}


def test_the_ready_time_of_a_last_look_is_its_own_start_plus_its_fifteen_seconds():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_taking_last(world, cid)
        ready, due = sc._times(check)
        assert ready == check.look_start + sc.LAST_READY_S and due is None


def test_a_late_wake_in_waiting_starts_the_last_look_at_that_moment_on_its_own_grid():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_waiting(world, cid, REAL_FIRST[0:12])
        late = check.first[-1].t + sc.WAIT_S + 42.0
        world.t = late
        sc._advance(check)
        assert sc._state(check) == "taking_last" and check.look_start == late
        sc._advance(check)
        assert check.last[0].t == late
        world.t = late + sc.LAST_GAP_S
        sc._advance(check)
        assert check.last[1].t == late + sc.LAST_GAP_S


def test_seconds_between_counts_whole_seconds_down_from_a_gap_that_ends_in_point_six():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        _to_waiting(world, cid, REAL_FIRST[0:12])
        world.t = check.first[-1].t + sc.WAIT_S + 0.6
        _drive_to(world, cid, "marking_last")
        answer = sc.finish_spot_check(cid, _marks(REAL_LAST[0:4]))
        assert answer["seconds_between"] == 300


def test_breaking_off_a_done_check_changes_neither_its_answer_nor_its_reason():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        answer = _full_look(world, cid, REAL_FIRST[0:12], REAL_LAST[0:4])
        sc._break_off(check)
        assert sc._status(check) == answer and check.reason == answer["reason"]


def test_a_start_whose_thread_cannot_start_keeps_the_older_ended_check_and_its_files_until_a_start_works():
    with _bench(urls=False) as (world, tmp):
        old_id = _start()["check_id"]
        old = _check(old_id)
        sc._break_off(old)
        old_files = [n for n in sc._files_of(old) if n]
        assert old_files and all((tmp / n).exists() for n in old_files)

        def refuse(check):
            raise RuntimeError("no thread")

        sc._launch = refuse
        try:
            error = _start()
        finally:
            sc._launch = lambda check: None
        assert error == {"error": "the check could not be started, so nothing was kept"}
        assert sc._current["test"] is old
        assert sc.finish_spot_check(old_id)["check_id"] == old_id
        assert all((tmp / n).exists() for n in old_files)
        new_id = _start()["check_id"]
        assert new_id != old_id and old_id not in sc._by_id
        assert not any((tmp / n).exists() for n in old_files)


def test_a_frame_file_name_carries_the_checks_own_clock_not_a_wall_clock_moved_after_the_start():
    with _bench() as (world, tmp):
        cid = _start()["check_id"]
        check = _check(cid)
        world.wall_offset += 3600.0
        world.t += 10.0
        frame = sc._try(check, 1)
        own = datetime.fromtimestamp(math.floor(check.offset + frame.t), timezone.utc).strftime("%Y%m%d-%H%M%S")
        moved = datetime.fromtimestamp(math.floor(world.wall()), timezone.utc).strftime("%Y%m%d-%H%M%S")
        assert f"_{own}_" in frame.file and own != moved


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {exc!r}")
    raise SystemExit(1 if failed else 0)
