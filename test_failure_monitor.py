"""
test_failure_monitor.py — The failure watch engine in camera/job_monitor.py and camera/failure_view.py.

Sessions, printers, frames, the detector, the clock and the persist folder are fakes or temporary folders.
Nothing reaches a printer, a server or the network, and no test waits for real time.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import random
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

import api_server
import notifications
import public_url
import session_manager as sm_mod
import user_prefs
from camera import bed_area, detector, failure_view, job_monitor, plate_view, protocol
from tools import plate_check
from camera.detector import Box
from camera.job_monitor import _match_run, next_tick

GATED = min(failure_view._ACTIVITY_STAGES)  # a stage where camera work is held back
PRINTING = 255


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def jpeg(level: int, tag: int = 0) -> bytes:
    """A small flat picture at brightness ``level``; ``tag`` changes a pixel so equal levels differ."""
    img = Image.new("RGB", (64, 48), (level, level, level))
    img.putpixel((0, 0), (tag % 256, (tag // 256) % 256, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class FakePrinter:
    def __init__(self, world: World) -> None:
        self.world = world
        self.config = SimpleNamespace(printer_model="H2D")
        self.speed_level = 0
        self._light_state = ""  # "" means the light state is unknown
        self._light = False

    def set_light(self, value) -> None:
        self._light_state = "" if value is None else bool(value)
        self._light = bool(value)

    @property
    def light_state(self) -> bool:
        return self._light

    @light_state.setter
    def light_state(self, value) -> None:
        if self.world.light_raises:
            raise RuntimeError("light refused")
        if self.world.pre_set is not None:
            self.world.pre_set()
        self.world.turned_on.append(self.world.mon._run_id if self.world.mon else None)
        self._light_state = True
        self._light = bool(value)


class World:
    """Every input the engine reads, and every call it makes. Each knob is a plain attribute."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.clock = FakeClock()
        self.state = SimpleNamespace(gcode_state="RUNNING")
        self.job = SimpleNamespace(stage_id=PRINTING, subtask_name="job-1", gcode_file="", current_layer=3,
                                   total_layers=10, print_percentage=30, remaining_minutes=40,
                                   wall_start_time=-1)
        self.printer = FakePrinter(self)
        self.no_state = False
        self.no_printer = False
        self.protocol = "tcp_tls"
        self.configured = True
        self.config_raises: Exception | None = None
        self.picture: bytes | None = jpeg(100, 1)
        self.capture_raises: Exception | None = None
        self.detector_answer: list | Exception = []
        self.port = 8080
        self.prefs: dict = {}
        self.light_raises = False
        self.turned_on: list = []
        self.captures = 0
        self.detect_calls: list = []
        self.mid_detect = None
        self.changed_in_detect = False
        self.bases: list = []
        self.pre_set = None  # a hook run inside the light setter, before the light changes
        self.mid_capture = None  # a hook run inside the frame capture
        self.mid_pref = None  # a hook run inside the preference read
        self.violations: list = []
        self.mon: job_monitor._PrinterMonitor | None = None

    def capture(self, name: str):
        self.captures += 1
        if self.mid_capture is not None:
            hook, self.mid_capture = self.mid_capture, None
            hook(self)
        if self.capture_raises is not None:
            raise self.capture_raises
        return self.picture

    def pref(self, key: str, default=None):
        if self.mid_pref is not None:
            hook, self.mid_pref = self.mid_pref, None
            hook()
        return self.prefs.get(key, default)

    def check_configured(self) -> bool:
        if self.config_raises is not None:
            raise self.config_raises
        return self.configured

    def detect(self, frame: bytes, base: str):
        self.detect_calls.append(frame)
        self.bases.append(base)
        light_known_off = self.printer._light_state != "" and self.printer._light is False
        if self.state.gcode_state != "RUNNING" or light_known_off:
            self.violations.append(self.state.gcode_state)
        if self.mid_detect is not None:
            hook, self.mid_detect = self.mid_detect, None
            hook(self)
        if isinstance(self.detector_answer, Exception):
            raise self.detector_answer
        return list(self.detector_answer)


class Session:
    def __init__(self, world: World) -> None:
        self.w = world

    def get_state(self, name):
        return None if self.w.no_state else self.w.state

    def get_job(self, name):
        return self.w.job

    def get_config(self, name):
        return None

    def get_printer(self, name):
        return None if self.w.no_printer else self.w.printer


@contextlib.contextmanager
def world_env():
    tmp = Path(tempfile.mkdtemp(prefix="failwatch-"))
    world = World(tmp)
    saved = (sm_mod.session_manager, job_monitor._PERSIST_DIR, job_monitor._capture_one_frame,
             detector.configured, detector.detect, protocol.get_protocol, api_server.get_port,
             public_url.base, user_prefs.get_pref)
    sm_mod.session_manager = Session(world)
    job_monitor._PERSIST_DIR = tmp
    job_monitor._capture_one_frame = world.capture
    detector.configured = world.check_configured
    detector.detect = world.detect
    protocol.get_protocol = lambda printer: world.protocol
    api_server.get_port = lambda: world.port
    public_url.base = lambda port: f"http://127.0.0.1:{port}"
    user_prefs.get_pref = world.pref
    try:
        yield world
    finally:
        (sm_mod.session_manager, job_monitor._PERSIST_DIR, job_monitor._capture_one_frame,
         detector.configured, detector.detect, protocol.get_protocol, api_server.get_port,
         public_url.base, user_prefs.get_pref) = saved
        shutil.rmtree(tmp, ignore_errors=True)


def monitor(world: World, name: str = "engine-printer") -> job_monitor._PrinterMonitor:
    """A monitor as the run loop starts it: the health file is written once, before the first tick."""
    mon = job_monitor._PrinterMonitor(name, clock=world.clock)
    world.mon = mon
    with mon._lock:
        mon._write_health_locked()
    return mon


def health(name: str) -> dict:
    return json.loads(job_monitor._persist_path(name).read_text())


def test_next_tick_keeps_the_grid():
    now = 0.0
    for _ in range(30):  # a 4 s capture each tick: 30 ticks take 300 s
        start = now
        now = next_tick(start, start + 4.0)
    assert now == 300.0
    assert next_tick(0.0, 25.0) == 30.0  # a 25 s tick is followed by the tick at 30 s
    assert next_tick(0.0, 30.0) == 40.0  # a tick ending on a deadline goes to the next one
    assert next_tick(0.0, -5.0) == 0.0


def test_stop_saves_the_memory_file():
    with world_env() as w:
        mon = monitor(w)
        mon._watch_tick()  # the run record is written at once
        path = job_monitor._memory_path("engine-printer")
        before = path.read_bytes()
        w.clock.advance(1.0)
        w.picture = jpeg(100, 2)
        mon._watch_tick()  # a judged frame: not due yet
        assert path.read_bytes() == before
        mon.stop()
        assert path.read_bytes() != before, "stop() did not save the memory file"


# ── The tick table ────────────────────────────────────────────────────────────

def _apply(world: World, row: int) -> None:
    if row == 1:
        world.state.gcode_state = "IDLE"
    if row == 2:
        world.state.gcode_state = "PAUSE"
    if row == 3:
        world.job.stage_id = GATED
    if row == 4:
        world.job.subtask_name = ""
        world.job.gcode_file = ""
    if row == 5:
        world.configured = False
    if row == 6:
        world.no_printer = True
    if row == 7:
        world.protocol = "none"
    if row == 8:
        world.printer.set_light(False)
    if row == 9:
        world.capture_raises = RuntimeError("camera down")
    if row == 11:
        world.picture = jpeg(5, 1)
    if row == 12:
        world.port = 0
    if row == 13:
        world.detector_answer = detector.DetectorError("no answer")


# What the first of two matching rows must leave behind, checked on the view after one tick.
_FIRST_WINS = {
    2: lambda v, w: v["reason"] == "paused" and w.captures == 0,
    3: lambda v, w: v["reason"] == "stage" and w.captures == 0,
    4: lambda v, w: v["reason"] == "waiting" and w.captures == 0 and not w.detect_calls,
    5: lambda v, w: v["reason"] == "no_detector" and w.captures == 0,
    6: lambda v, w: v["detail"] == "no printer session" and w.captures == 0,
    7: lambda v, w: v["reason"] == "no_camera" and w.captures == 0,
    8: lambda v, w: v["misses"] == 1 and w.captures == 0,
    9: lambda v, w: v["detail"] == "RuntimeError" and not w.detect_calls,
    11: lambda v, w: v["misses"] == 1 and not w.detect_calls,
    12: lambda v, w: v["detail"] == "the REST server is not running" and not w.detect_calls,
}


def test_each_row_of_the_tick_table():
    for row, check in _FIRST_WINS.items():
        with world_env() as w:
            mon = monitor(w)
            _apply(w, row)
            mon._watch_tick()
            assert check(mon.watch_view(), w), f"row {row}: {mon.watch_view()}"


def test_rows_one_ten_and_thirteen():
    with world_env() as w:
        mon = monitor(w)
        w.state.gcode_state = "IDLE"
        mon._watch_tick()
        assert mon.watch_view()["reason"] == "no_job" and w.captures == 0
    with world_env() as w:
        mon = monitor(w)
        mon._watch_tick()
        assert mon.watch_view()["judged"] == 1 and len(w.detect_calls) == 1
    with world_env() as w:
        mon = monitor(w)
        mon._watch_tick()  # judged: the picture is kept as the one before
        mon._watch_tick()  # the same bytes again
        assert mon.watch_view()["misses"] == 1 and mon.watch_view()["detail"] == "" and len(w.detect_calls) == 1, \
            "a picture equal to the one before it in this job is a same_picture miss, and is not sent"
    with world_env() as w:
        mon = monitor(w)
        _apply(w, 13)
        mon._watch_tick()
        assert mon.watch_view()["detail"] == "no answer" and len(w.detect_calls) == 1


def test_the_first_of_each_adjacent_pair_wins():
    pairs = [(2, 3), (3, 4), (4, 5), (5, 6), (6, 7), (7, 8), (8, 9), (11, 12), (12, 13)]
    for first, second in pairs:
        with world_env() as w:
            mon = monitor(w)
            _apply(w, first)
            _apply(w, second)
            mon._watch_tick()
            view = mon.watch_view()
            if first in _FIRST_WINS:
                assert _FIRST_WINS[first](view, w), f"pair {first},{second}: {view}"
            assert not w.detect_calls or first == 13, f"pair {first},{second} reached the detector"


def test_a_box_off_the_bed_does_not_count():
    with mock.patch.object(bed_area, "on_bed", lambda cx, cy, model, size: cx < 50):
        score, boxes = failure_view.marked([Box(0.9, 10, 10, 5, 5), Box(0.4, 80, 10, 5, 5)],
                                           "Bambu Lab H2D", (100, 100))
        assert score == 0.9 and [b["on_bed"] for b in boxes] == [True, False]
        with world_env() as w:
            mon = monitor(w)
            w.detector_answer = [Box(0.9, 10, 10, 5, 5), Box(0.4, 80, 10, 5, 5)]
            mon._watch_tick()
            assert mon.watch_view()["frame_score"] == 0.9
            assert [b["on_bed"] for b in mon.watch_view()["last"]["boxes"]] == [True, False]


def test_a_job_change_a_job_end_and_a_pause_during_detect_keep_nothing():
    for change in ("end", "pause", "new_job"):
        with world_env() as w:
            mon = monitor(w)
            fired = []

            def mutate(world, change=change, fired=fired):
                if fired:
                    return
                fired.append(True)
                world.changed_in_detect = True
                if change == "pause":
                    world.state.gcode_state = "PAUSE"
                    mon.on_update()
                elif change == "end":
                    world.state.gcode_state = "FINISH"
                    mon.on_update()
                else:
                    world.state.gcode_state = "FINISH"
                    mon.on_update()
                    world.state.gcode_state = "RUNNING"
                    world.job.subtask_name = "job-2"
                    mon.on_update()

            w.mid_detect = mutate
            w.detector_answer = [Box(0.9, 10, 10, 5, 5)]
            mon._watch_tick()
            assert fired and len(w.detect_calls) == 1
            assert mon.watch_view()["last"] is None, change
            assert mon.watch_history() == [] and mon.watch_picture() is None, change
            assert mon.watch_view()["judged"] == 0, change


def test_a_tick_that_raises_is_a_miss_only_while_running():
    with world_env() as w:
        mon = monitor(w)
        w.config_raises = RuntimeError("boom")
        mon._watch_tick()
        assert mon.watch_view()["misses"] == 1 and mon.watch_view()["detail"] == "RuntimeError"
    with world_env() as w:
        mon = monitor(w)
        w.config_raises = RuntimeError("boom")
        w.state.gcode_state = "FINISH"
        mon._watch_tick()
        assert mon.watch_view()["misses"] == 0 and mon.watch_view()["reason"] == "no_job"


# ── Light ─────────────────────────────────────────────────────────────────────

def test_the_light_lines():
    with world_env() as w:  # no pref: the light is only reported
        mon = monitor(w)
        w.printer.set_light(False)
        mon._watch_tick()
        assert w.turned_on == [] and mon.watch_view()["misses"] == 1
    with world_env() as w:  # the pref turns it on once per run, and the mark is kept
        w.prefs["engine-printer:watch_light"] = True
        mon = monitor(w)
        w.printer.set_light(False)
        mon._watch_tick()
        mon._watch_tick()
        assert len(w.turned_on) == 1
        restarted = monitor(w)
        w.printer.set_light(False)
        restarted._watch_tick()
        assert len(w.turned_on) == 1, "the light mark did not survive the restart"
    with world_env() as w:  # a pref that is the text "true" is not the setting
        w.prefs["engine-printer:watch_light"] = "true"
        mon = monitor(w)
        w.printer.set_light(False)
        mon._watch_tick()
        assert w.turned_on == []
    with world_env() as w:  # a setter that raises is logged, and the mark still stops a retry
        w.prefs["engine-printer:watch_light"] = True
        w.light_raises = True
        mon = monitor(w)
        w.printer.set_light(False)
        mon._watch_tick()
        assert w.turned_on == [] and mon.watch_view()["misses"] == 1
        w.light_raises = False
        restarted = monitor(w)
        w.printer.set_light(False)
        restarted._watch_tick()
        assert w.turned_on == [], "the light was tried again after its mark"
    with world_env() as w:  # a light that came on settles for LIGHT_SETTLE_S
        mon = monitor(w)
        w.printer.set_light(False)
        mon._watch_tick()
        w.printer.set_light(True)
        mon._watch_tick()
        assert mon.watch_view()["judged"] == 0 and mon.watch_view()["misses"] == 2  # misses run on
        w.clock.advance(job_monitor.LIGHT_SETTLE_S)
        mon._watch_tick()
        assert mon.watch_view()["judged"] == 1
    with world_env() as w:  # an unknown light is not dark: the picture decides
        mon = monitor(w)
        mon._watch_tick()
        assert mon.watch_view()["judged"] == 1


# ── Run id ────────────────────────────────────────────────────────────────────

def test_the_run_id_table():
    saved = {"id": "100-a", "name": "a", "start": 100.0, "minted": False}
    assert _match_run(saved, "a", 100.5)["id"] == "100-a"
    assert _match_run(saved, "a", -1)["id"] == "100-a"
    assert _match_run(saved, "a", 200.0)["id"] == "200-a" and _match_run(saved, "a", 200.0)["minted"] is False
    assert _match_run(saved, "b", 100.0)["id"] == "100-b"
    minted = {"id": "T-a", "name": "a", "start": 500.0, "minted": True}
    assert _match_run(minted, "a", 400.0)["id"] == "T-a"
    assert _match_run(minted, "a", -1)["id"] == "T-a"
    assert _match_run(minted, "a", 600.0)["id"] == "600-a"
    fresh = _match_run(None, "a", -1)
    assert fresh["minted"] is True and fresh["id"].endswith("-a")


def test_the_run_id_survives_a_restart_mid_job():
    with world_env() as w:
        w.job.wall_start_time = 1234
        mon = monitor(w)
        mon._watch_tick()
        assert mon.watch_view()["run_id"] == "1234-job-1"
        restarted = monitor(w)
        restarted._watch_tick()
        assert restarted.watch_view()["run_id"] == "1234-job-1"


def test_a_job_without_a_name_waits_three_ticks_then_is_unnamed():
    with world_env() as w:
        mon = monitor(w)
        w.job.subtask_name = ""
        w.job.gcode_file = ""
        for _ in range(3):
            mon._watch_tick()
        assert w.captures == 0 and mon.watch_history() == [] and mon.watch_view()["run_id"] is None
        mon._watch_tick()
        assert mon.watch_view()["run_id"].endswith("-unnamed")


# ── Stale, history, picture ───────────────────────────────────────────────────

def test_stale_reads_only_in_the_answer():
    with world_env() as w:
        mon = monitor(w)
        w.detector_answer = []
        mon._watch_tick()
        reading = mon._watch.reading
        w.clock.advance(60.0)
        assert mon.watch_view()["state"] == "starting"
        w.clock.advance(0.5)
        view = mon.watch_view()
        assert view["state"] == "not_watching" and view["reason"] == "stale"
        assert mon._watch.reading is reading, "the stale answer was fed to Watch"
        w.state.gcode_state = "PAUSE"
        assert mon.watch_view()["reason"] != "stale", "a paused print is never stale"
    with world_env() as w:
        mon = monitor(w)
        w.configured = False
        mon._watch_tick()
        w.clock.advance(120.0)
        view = mon.watch_view()
        assert view["state"] == "not_watching" and view["reason"] == "no_detector"


def test_history_rows_cap_and_the_job_empties_it():
    with world_env() as w:
        mon = monitor(w)
        w.state.gcode_state = "IDLE"
        mon._watch_tick()
        assert mon.watch_history() == []
        w.state.gcode_state = "PAUSE"
        mon._watch_tick()
        assert len(mon.watch_history()) == 1 and mon.watch_history()[0]["reason"] == "paused"
        w.state.gcode_state = "RUNNING"
        for i in range(370):
            w.clock.advance(10.0)
            w.picture = jpeg(100, 1 + i % 2)
            mon._watch_tick()
        rows = mon.watch_history()
        assert len(rows) == job_monitor.HISTORY_ROWS and rows[-1]["frame_score"] == 0.0
        assert rows[-1]["surest"] == 0.0 and rows[-1]["run_id"].endswith("-job-1")
        w.state.gcode_state = "FINISH"
        mon.on_update()
        w.state.gcode_state = "RUNNING"
        w.job.subtask_name = "job-2"
        mon.on_update()
        assert mon.watch_history() == []


def test_the_picture_is_the_last_judged_frame_with_boxes():
    with world_env() as w:
        mon = monitor(w)
        w.detector_answer = [Box(0.7, 30, 20, 10, 10)]
        mon._watch_tick()
        picture = mon.watch_picture()
        assert picture is not None and Image.open(io.BytesIO(picture)).size == (64, 48)
        assert mon.watch_view()["last"]["boxes"][0]["confidence"] == 0.7


# ── Files ─────────────────────────────────────────────────────────────────────

def test_the_startup_write_replaces_an_old_health_file_whole():
    with world_env() as w:
        name = "engine-printer"
        job_monitor._save_result(name, {"verdict": "warning", "anomaly_score": 0.4, "state": "failing", "reason": ""})
        mon = job_monitor._PrinterMonitor(name, clock=w.clock)
        mon._stop_event.set()
        mon._run()  # writes once, the wait returns at once, the loop is skipped
        data = health(name)
        assert set(data) == set(_NEW_PART), data
        assert data["state"] == "not_watching" and data["reason"] == "waiting"


def test_the_health_file_is_written_at_each_moment_the_table_names():
    with world_env() as w:
        name = "engine-printer"
        mon = monitor(w)
        with mon._lock:
            mon._write_health_locked()
        assert set(health(name)) == set(_NEW_PART), health(name)
        with mock.patch.object(job_monitor, "_save_result", wraps=job_monitor._save_result) as save:
            w.configured = False
            mon._watch_tick()
            assert health(name)["reason"] == "no_detector" and save.call_count == 1
            w.configured = True
            w.clock.advance(10.0)
            mon._watch_tick()  # reason changes back: written
            assert save.call_count == 2
            w.clock.advance(49.0)
            mon._watch_tick()  # 49 s since the last write: not yet due
            assert save.call_count == 2
            w.clock.advance(2.0)
            mon._watch_tick()  # 51 s: due while the print runs
            assert save.call_count == 3
            w.state.gcode_state = "FINISH"
            mon.on_update()
            mon._watch_tick()  # the job's end writes
            assert health(name)["reason"] == "no_job"


def test_the_memory_file_is_written_at_once_at_the_job_end_and_not_for_a_judged_frame_alone():
    with world_env() as w:
        mon = monitor(w)
        mon._watch_tick()  # the run record is made: written at once
        path = job_monitor._memory_path("engine-printer")
        assert path.exists() and json.loads(path.read_text())["run"]["id"] == mon._run_id
        before = path.read_bytes()
        w.clock.advance(1.0)
        w.picture = jpeg(100, 2)
        mon._watch_tick()  # a judged frame alone waits for its due time
        assert path.read_bytes() == before, "a judged frame rewrote the memory file before it was due"
        w.state.gcode_state = "FINISH"
        mon.on_update()
        mon._watch_tick()  # the job's end writes at once
        memory = json.loads(path.read_text())
        assert memory["last"]["job_name"] == "job-1" and memory["camera"]["count"] >= 0
        assert job_monitor._picture_path("engine-printer").exists()
        assert not [p for p in w.tmp.iterdir() if p.name.endswith(".tmp")], "a side file was left behind"


def test_a_reader_never_sees_a_broken_health_file():
    with world_env() as w:
        name = "engine-printer"
        mon = monitor(w)
        done = threading.Event()
        broken, reads = [], []

        def reader() -> None:
            path = job_monitor._persist_path(name)
            while not done.is_set():
                try:
                    json.loads(path.read_text())
                    reads.append(1)
                except FileNotFoundError:
                    continue
                except ValueError:
                    broken.append(1)

        thread = threading.Thread(target=reader)
        thread.start()
        for _ in range(200):
            with mon._lock:
                mon._write_health_locked()
        done.set()
        thread.join(10)
        assert not broken and reads


def test_a_broken_memory_file_of_each_kind_is_none_and_keeps_the_others():
    with world_env() as w:
        path = job_monitor._memory_path("engine-printer")
        path.write_bytes(b"{not json")
        mon = monitor(w)
        assert mon._watch.camera == (0.0, 0) and mon._last is None
    with world_env() as w:
        job_monitor._memory_path("engine-printer").write_text("[1, 2]")
        mon = monitor(w)
        assert mon._watch.camera == (0.0, 0) and mon._run_record is None
    with world_env() as w:
        job_monitor._memory_path("engine-printer").write_text(json.dumps(
            {"camera": "x", "last": {"state": "clear"}, "run": {"id": 5}, "light_run": 7}))
        mon = monitor(w)
        assert mon._watch.camera == (0.0, 0) and mon._last is None and mon._run_record is None
        assert mon._light_run is None
    with world_env() as w:
        run = {"id": "1-a", "name": "a", "start": 1.0, "minted": False}
        job_monitor._memory_path("engine-printer").write_text(json.dumps(
            {"camera": {"mean": 50.0, "count": 400}, "last": "broken", "run": run}))
        mon = monitor(w)
        assert mon._watch.camera == (50.0, 400) and mon._last is None and mon._run_record == run
    good = {"run": "1-a", "lost": True, "failing": False}
    for told in ("x", None, {}, {**good, "run": None}, {**good, "lost": 1}, {**good, "failing": "no"},
                 {"run": "1-a", "lost": True}, good):
        with world_env() as w:
            job_monitor._memory_path("engine-printer").write_text(json.dumps(
                {"camera": {"mean": 50.0, "count": 400}, "told": told}))
            mon = monitor(w)
            assert mon._told == (good if told is good else job_monitor._untold(None)), told
            assert mon._watch.camera == (50.0, 400)


# ── Boxed picture ─────────────────────────────────────────────────────────────

def test_boxed_jpeg_fits_the_limit_keeps_a_small_size_and_draws_both_kinds():
    noise = Image.effect_noise((1920, 1080), 64).convert("RGB")
    buf = io.BytesIO()
    noise.save(buf, format="JPEG")
    out = failure_view.boxed_jpeg(buf.getvalue(), [])
    assert len(out) <= 300 * 1024
    small = Image.new("RGB", (320, 240), (128, 128, 128))
    buf = io.BytesIO()
    small.save(buf, format="JPEG", quality=95)
    assert Image.open(io.BytesIO(failure_view.boxed_jpeg(buf.getvalue(), []))).size == (320, 240)
    flat = Image.new("RGB", (200, 200), (128, 128, 128))
    buf = io.BytesIO()
    flat.save(buf, format="JPEG", quality=95)
    base = buf.getvalue()

    def pixels(data: bytes):
        return list(Image.open(io.BytesIO(data)).convert("L").getdata())

    plain = pixels(failure_view.boxed_jpeg(base, []))
    on = pixels(failure_view.boxed_jpeg(base, [{"confidence": 0.62, "cx": 100, "cy": 100, "w": 80, "h": 80,
                                                "on_bed": True}]))
    off = pixels(failure_view.boxed_jpeg(base, [{"confidence": 0.1, "cx": 100, "cy": 100, "w": 80, "h": 80,
                                                 "on_bed": False}]))
    diff_on = sum(abs(a - b) for a, b in zip(on, plain))
    diff_off = sum(abs(a - b) for a, b in zip(off, plain))
    assert diff_off > 0 and diff_on > diff_off
    try:
        failure_view.boxed_jpeg(base, [], limit=100)
    except ValueError:
        return
    raise AssertionError("a limit that cannot be met did not raise ValueError")


# ── Reads ─────────────────────────────────────────────────────────────────────

def test_the_reads_answer_while_a_detect_hangs():
    with world_env() as w:
        mon = monitor(w)
        answers: dict = {}

        def probe() -> None:
            answers["stall"] = mon.layer_stall_minutes()
            answers["age"] = mon.telemetry_age_s()
            answers["view"] = mon.watch_view()["reason"]

        def hang(world) -> None:
            reader = threading.Thread(target=probe)
            reader.start()
            reader.join(2)
            answers["done"] = not reader.is_alive()

        w.mid_detect = hang
        mon._watch_tick()
        assert answers.get("done") and "stall" in answers and answers["view"] == "waiting"


# ── Fuzz ──────────────────────────────────────────────────────────────────────

_REQUIRED_HITS = {
    ("idle", "no_job"), ("idle", "paused"), ("idle", "stage"), ("row", 4), ("idle", "no_detector"),
    ("missed", "no_picture"), ("idle", "no_camera"), ("missed", "light_off"), ("missed", "same_picture"),
    ("missed", "too_dark"), ("missed", "detector_down"), ("judged", ""),
}


def _arm(mon: job_monitor._PrinterMonitor, hits: set) -> None:
    real = mon._feed

    def feed(generation, kind, arg, **kwargs):
        hits.add((kind, arg if isinstance(arg, str) else ""))
        return real(generation, kind, arg, **kwargs)

    mon._feed = feed


def _fuzz_one(seed: int, hits: set) -> None:
    rng = random.Random(seed)
    name = f"fuzz-{seed}"
    with world_env() as w:
        mon = monitor(w, name)
        _arm(mon, hits)
        job_no = 0
        counter = 0
        for _ in range(120):
            action = rng.choice(["gcode", "job", "stage", "light", "pref", "picture", "detector", "printer",
                                 "protocol", "midjob", "restart", "none"])
            if action == "gcode":
                w.state.gcode_state = rng.choice(["RUNNING", "RUNNING", "PAUSE", "IDLE", "FINISH"])
                mon.on_update()
            elif action == "job":
                job_no += 1
                w.job.subtask_name = rng.choice([f"job-{job_no}", f"job-{job_no}", ""])
                w.job.wall_start_time = rng.choice([-1, 1000 + job_no])
                w.state.gcode_state = "FINISH"
                mon.on_update()
                w.state.gcode_state = "RUNNING"
                mon.on_update()
            elif action == "stage":
                w.job.stage_id = rng.choice([PRINTING, GATED])
            elif action == "light":
                w.printer.set_light(rng.choice([None, True, False]))
                mon.on_update()
            elif action == "pref":
                w.prefs[f"{name}:watch_light"] = rng.choice([True, "true", None])
            elif action == "picture":
                counter += 1
                w.light_raises = rng.random() < 0.1
                w.capture_raises = RuntimeError("down") if rng.random() < 0.08 else None
                w.picture = rng.choice([jpeg(40 + counter % 150, counter), jpeg(5, counter), None,
                                        b"not a jpeg", w.picture])
            elif action == "detector":
                w.configured = rng.random() < 0.85
                w.detector_answer = rng.choice([
                    [], [Box(0.6, 20, 20, 10, 10)], [Box(0.9, 30, 30, 8, 8), Box(0.3, 5, 5, 4, 4)],
                    detector.DetectorError("detector said no")])
                w.port = 0 if rng.random() < 0.1 else 8080
            elif action == "printer":
                w.no_printer = rng.random() < 0.08
            elif action == "protocol":
                w.protocol = "none" if rng.random() < 0.08 else "tcp_tls"
            elif action == "midjob":
                change = rng.choice(["none", "pause", "end", "new_job"])

                def mutate(world, change=change):
                    if change == "none":
                        return
                    world.changed_in_detect = True
                    if change == "pause":
                        world.state.gcode_state = "PAUSE"
                        mon.on_update()
                    elif change == "end":
                        world.state.gcode_state = "FINISH"
                        mon.on_update()
                    else:
                        world.state.gcode_state = "FINISH"
                        mon.on_update()
                        world.state.gcode_state = "RUNNING"
                        world.job.subtask_name = f"job-{job_no + 1}"
                        mon.on_update()
                w.mid_detect = mutate if change != "none" else None
            elif action == "restart":
                mon = monitor(w, name)
                _arm(mon, hits)
            w.clock.advance(rng.choice([1.0, 10.0, 30.0, 60.0]))

            before_last = mon._last
            detects = len(w.detect_calls)
            w.changed_in_detect = False
            running = w.state.gcode_state == "RUNNING"
            mon._watch_tick()
            if mon._run_id is None and 1 <= mon._name_waits <= job_monitor.NAME_WAIT_TICKS:
                hits.add(("row", 4))
            if len(w.detect_calls) > detects and w.changed_in_detect:
                assert mon._last is before_last, f"seed {seed}: a frame of a changed job was kept"
            elif mon._last is not before_last and running:
                assert mon._last["job_name"] == w.job.subtask_name, f"seed {seed}: {mon._last['job_name']}"
            with mon._lock:
                assert mon._watch.reading.state in ("not_watching", "starting", "clear", "suspect", "failing")
            on_disk = health(name)
            reading = mon._watch.reading
            assert (on_disk["state"], on_disk["reason"]) == (reading.state, reading.reason), \
                f"seed {seed}: health file {on_disk} against reading {reading}"
        assert not w.violations, f"seed {seed}: detector asked for a picture with no RUNNING print or a dark light"
        ids = w.turned_on
        assert len(ids) == len(set(ids)), f"seed {seed}: light turned on twice for one run: {ids}"


def test_fuzz_of_the_monitor():
    hits: set = set()
    for seed in range(60):
        _fuzz_one(seed, hits)
    missing = _REQUIRED_HITS - hits
    assert not missing, f"input rows never hit: {sorted(missing, key=str)}"


# ── Rework round 1: one test per rule that no test proved ─────────────────────

def fresh(n: int) -> bytes:
    """A picture that differs from the one before it: its brightness moves, so the bytes do too."""
    return jpeg(40 + 4 * n, n)


_NEW_PART = ("state", "reason", "lift", "frame_score", "run_id", "timestamp", "layer_stall_minutes", "telemetry_age_s")


def _kind(spy, prefix: str, suffix: str) -> list:
    return [c for c in spy.call_args_list if c.args[0].name.startswith(prefix) and c.args[0].name.endswith(suffix)]


def _memories(spy) -> int:
    return len(_kind(spy, "failure_watch_", ".json"))


def _healths(spy) -> int:
    return len(_kind(spy, "job_health_", ".json"))


@contextlib.contextmanager
def _write_spy():
    with mock.patch.object(job_monitor, "_write_atomic", wraps=job_monitor._write_atomic) as spy:
        yield spy


def _trace(mon) -> list:
    rows: list = []
    real = mon._feed

    def feed(generation, kind, arg, **kwargs):
        rows.append((kind, arg))
        return real(generation, kind, arg, **kwargs)

    mon._feed = feed
    return rows


def _memory_light_run():
    path = job_monitor._memory_path("engine-printer")
    return json.loads(path.read_text()).get("light_run") if path.exists() else None


# Files

def test_a_failed_write_leaves_no_side_file():
    with world_env() as w:
        with mock.patch.object(job_monitor.os, "replace", side_effect=OSError("disk full")):
            job_monitor._write_atomic(w.tmp / "x.json", b"{}")
        assert list(w.tmp.iterdir()) == []


def test_the_memory_file_holds_to_its_interval_and_the_clock_restarts_at_each_write():
    with world_env() as w, _write_spy() as spy:
        mon = monitor(w)
        mon._watch_tick()  # the run record: written at once
        assert _memories(spy) == 1
        for advance, picture, count in ((59.0, 2, 1), (1.0, 3, 2), (40.0, 4, 2), (20.0, 5, 3)):
            w.clock.advance(advance)
            w.picture = fresh(picture)
            mon._watch_tick()
            assert _memories(spy) == count, (advance, picture)


def test_nothing_changed_means_no_memory_write():
    with world_env() as w, _write_spy() as spy:
        w.state.gcode_state = "IDLE"
        mon = monitor(w)
        mon._watch_tick()
        w.clock.advance(600.0)
        mon._flush()
        assert _memories(spy) == 0


def test_the_picture_is_not_rewritten_without_a_newer_judged_frame():
    with world_env() as w, _write_spy() as spy:
        mon = monitor(w)
        mon._watch_tick()
        w.clock.advance(60.0)
        w.picture = fresh(2)
        mon._watch_tick()  # the memory file is due: the newest picture goes with it
        pictures = len(_kind(spy, "failure_watch_", ".jpg"))
        assert pictures == 1
        mon._mark(force=True)
        mon._flush()  # the memory file only
        assert len(_kind(spy, "failure_watch_", ".jpg")) == pictures


def test_the_step_to_failing_and_the_end_of_a_job_write_the_memory_file_at_once():
    with world_env() as w, _write_spy() as spy, mock.patch.object(bed_area, "on_bed", lambda *a: True):
        mon = monitor(w)
        mon._watch_tick()  # the run record
        base = _memories(spy)
        for i in range(2, 31):  # 29 clear frames, 1 s apart: nothing due yet
            w.clock.advance(1.0)
            w.picture = fresh(i)
            mon._watch_tick()
        assert _memories(spy) == base, "a memory write came before the step"
        w.clock.advance(1.0)
        w.picture = fresh(31)
        w.detector_answer = [Box(10.0, 30, 20, 10, 10)]
        mon._watch_tick()
        assert mon._watch.reading.state == "failing" and _memories(spy) == base + 1
        w.detector_answer = []
        w.clock.advance(1.0)
        w.state.gcode_state = "FINISH"
        mon.on_update()
        mon._watch_tick()
        assert _memories(spy) == base + 2, "the job's end did not write the memory file at once"


def test_the_health_file_follows_the_state_and_is_not_scheduled_while_no_print_runs():
    with world_env() as w, _write_spy() as spy:
        name = "engine-printer"
        mon = monitor(w)  # writes the health file once
        base = _healths(spy)
        w.configured = False
        mon._watch_tick()
        assert health(name)["reason"] == "no_detector" and _healths(spy) == base + 1
        mon._watch_tick()  # no change: not rewritten
        assert _healths(spy) == base + 1
        w.state.gcode_state = "IDLE"
        mon._watch_tick()  # the state changes: written
        assert health(name)["reason"] == "no_job" and _healths(spy) == base + 2
        w.clock.advance(200.0)
        mon._watch_tick()  # no print active: no schedule
        assert _healths(spy) == base + 2


def test_the_saved_picture_is_given_back_after_a_restart():
    with world_env() as w:
        mon = monitor(w)
        w.detector_answer = [Box(0.7, 30, 20, 10, 10)]
        mon._watch_tick()
        w.state.gcode_state = "FINISH"
        mon.on_update()
        mon._watch_tick()  # the job's end writes the memory file and the picture
        assert monitor(w).watch_picture() == job_monitor._picture_path("engine-printer").read_bytes()


# Run id, name, model

def test_a_start_a_whole_second_apart_is_the_same_run():
    assert _match_run({"id": "100-a", "name": "a", "start": 100.0, "minted": False}, "a", 99.6)["id"] == "100-a"


def test_a_name_falls_back_to_the_gcode_file():
    job = SimpleNamespace(subtask_name="", gcode_file="plate.3mf", wall_start_time=-1)
    assert job_monitor._job_name(job) == "plate.3mf"
    with world_env() as w:
        mon = monitor(w)
        w.job.subtask_name, w.job.gcode_file = "", "plate.3mf"
        mon._watch_tick()
        assert mon.watch_view()["run_id"].endswith("-plate.3mf")


def test_a_settle_in_a_moved_on_tick_settles_nothing():
    with world_env() as w:
        mon = monitor(w)
        gen = mon._job_generation
        with mon._lock:
            mon._job_generation += 1
        assert mon._settle_run(gen, w.job) is False and mon._run_id is None and mon._run_record is None


def test_a_model_name_with_an_underscore_is_built_as_the_bed_lookup_builds_it():
    with world_env() as w:
        w.printer.config.printer_model = SimpleNamespace(value="A1_MINI")
        seen: list = []
        with mock.patch.object(plate_view, "view", lambda name: seen.append(name)):
            plate_check._fit(w.printer)
        assert seen and seen[-1] == job_monitor._model_name(w.printer) == "Bambu Lab A1 MINI"


# Picture kept, detector address, model, detail

def test_a_kept_picture_makes_the_next_same_picture_check():
    for case in ("too_dark", "port", "error"):
        with world_env() as w:
            mon = monitor(w)
            rows = _trace(mon)
            w.picture = jpeg(5, 9) if case == "too_dark" else jpeg(100, 9)
            if case == "port":
                w.port = 0
            if case == "error":
                w.detector_answer = detector.DetectorError("no")
            mon._watch_tick()
            w.port, w.detector_answer = 8080, []
            mon._watch_tick()
            assert rows[-1] == ("missed", "same_picture"), (case, rows)
            assert len(w.detect_calls) == (1 if case == "error" else 0), case


def test_detect_gets_the_address_of_the_real_port_and_boxes_carry_this_printers_model():
    seen: list = []

    def on_bed(cx, cy, model, size):
        seen.append(model)
        return False

    with world_env() as w, mock.patch.object(bed_area, "on_bed", on_bed):
        w.printer.config.printer_model = SimpleNamespace(value="A1_MINI")
        w.port = 8123
        mon = monitor(w)
        w.detector_answer = [Box(0.9, 10, 10, 5, 5)]
        mon._watch_tick()
        assert w.bases == ["http://127.0.0.1:8123"]
        assert set(seen) == {"Bambu Lab A1 MINI"}
        assert mon.watch_view()["frame_score"] == 0.0, "an off-bed box added to the score"


def test_detail_is_empty_after_the_next_input_that_is_not_a_miss():
    for next_input in ("judged", "paused"):
        with world_env() as w:
            mon = monitor(w)
            w.no_printer = True
            mon._watch_tick()
            assert mon.watch_view()["detail"] == "no printer session"
            w.no_printer = False
            if next_input == "paused":
                w.state.gcode_state = "PAUSE"
            mon._watch_tick()
            assert mon.watch_view()["detail"] == "", next_input


# Light

def test_the_light_history_ignores_an_unknown_reading():
    with world_env() as w:
        mon = monitor(w)
        with mon._lock:
            mon._note_light_locked(False, 1.0)
            mon._note_light_locked(None, 2.0)
            mon._note_light_locked(True, 3.0)
        assert mon._light_on_at == 3.0, "an unknown reading reset the light's history"
    with world_env() as w:
        mon = monitor(w)
        with mon._lock:
            mon._note_light_locked(True, 5.0)
        assert mon._light_on_at is None, "unknown to on started a settle time"


def test_off_to_on_starts_the_settle_time_when_on_update_sees_it():
    with world_env() as w:
        mon = monitor(w)
        w.printer.set_light(False)
        mon.on_update()
        w.clock.advance(5.0)
        w.printer.set_light(True)
        mon.on_update()
        assert mon._light_on_at == w.clock()


def test_the_mark_is_on_disk_before_the_light_is_set():
    with world_env() as w:
        w.prefs["engine-printer:watch_light"] = True
        mon = monitor(w)
        seen: list = []
        w.pre_set = lambda: seen.append(_memory_light_run())
        w.printer.set_light(False)
        mon._watch_tick()
        assert seen == [mon._run_id]


def test_the_light_turned_on_is_announced():
    mgr = notifications.notifications
    with world_env() as w:
        w.prefs[f"{ENGINE}:watch_light"] = True
        mon = monitor(w)
        w.printer.set_light(False)
        mgr.clear(ENGINE)
        mon._watch_tick()
        (got,) = [a for a in mgr.get_pending(ENGINE) if a["type"] == "light_turned_on"]
    assert got["severity"] == "low", got
    assert got["payload"]["job_name"] == "job-1" and got["payload"]["run_id"] != "unsettled", got


def test_every_alert_is_announced_once_after_the_lock_is_let_go():
    seen: list = []
    real = notifications.raise_alert

    def spy(name, kind, severity, payload):
        seen.append((kind, w.mon._lock.locked()))
        return real(name, kind, severity, payload)

    with world_env() as w, mock.patch.object(notifications, "raise_alert", spy):
        mon = monitor(w)
        w.no_printer = True
        for _ in range(4):
            mon._watch_tick()
        assert [kind for kind, _ in seen].count("watch_lost") == 1, seen
        assert all(not locked for _, locked in seen), seen


def test_a_new_job_resets_each_field_and_writes_the_health_file_at_once():
    with world_env() as w, _write_spy() as spy:
        mon = monitor(w)
        w.clock.advance(5.0)
        mon._watch_tick()  # judged: run id, frame score, judged time, previous picture
        w.no_printer = True
        mon._watch_tick()  # missed: detail
        w.no_printer = False
        mon._name_waits = 2
        w.state.gcode_state = "FINISH"
        mon.on_update()
        w.clock.advance(5.0)
        w.job.subtask_name = "job-2"
        base = _healths(spy)
        w.state.gcode_state = "RUNNING"
        mon.on_update()
        assert _healths(spy) == base + 1, "the health file was not written at once"
        assert health("engine-printer")["reason"] == "waiting"
        assert mon._watch.reading.judged == 0 and mon._watch.reading.misses == 0
        assert mon._run_id is None
        assert mon._name_waits == 0
        assert mon._frame_score is None
        assert mon._judged_at is None
        assert mon._detail == ""
        assert mon._prev_jpeg is None
        assert mon._job_started == w.clock()
        assert mon.watch_history() == []


def test_an_older_boxed_picture_is_not_given_back_after_a_newer_judged_frame():
    with world_env() as w:
        mon = monitor(w)
        w.detector_answer = [Box(0.7, 30, 20, 10, 10)]
        mon._watch_tick()
        first = mon.watch_picture()
        w.picture = fresh(2)
        w.detector_answer = [Box(0.4, 10, 10, 8, 8)]
        mon._watch_tick()
        boxes = mon.watch_view()["last"]["boxes"]
        assert mon.watch_picture() == failure_view.boxed_jpeg(w.picture, boxes)
        assert mon.watch_picture() != first


# The age: each of its four times wins in one case

def test_the_age_counts_from_the_judged_frame_when_that_is_latest():
    with world_env() as w:
        mon = monitor(w)
        w.clock.advance(50.0)
        mon._watch_tick()  # judged at 1050
        w.clock.advance(50.0)
        assert mon.watch_view()["reason"] != "stale"
        w.clock.advance(11.0)
        assert mon.watch_view()["reason"] == "stale"


def test_the_age_counts_from_the_job_start_when_that_is_latest():
    with world_env() as w:
        mon = monitor(w)
        w.clock.advance(50.0)
        w.state.gcode_state = "FINISH"
        mon.on_update()
        w.job.subtask_name = "job-2"
        w.state.gcode_state = "RUNNING"
        mon.on_update()  # job start at 1050, waiting
        w.clock.advance(50.0)
        assert mon.watch_view()["reason"] != "stale"
        w.clock.advance(11.0)
        assert mon.watch_view()["reason"] == "stale"


def test_the_age_counts_from_the_last_idle_input_when_that_is_latest():
    with world_env() as w:
        mon = monitor(w)
        mon._watch_tick()  # judged at 1000
        w.clock.advance(50.0)
        w.job.stage_id = GATED
        mon._watch_tick()  # idle input at 1050
        w.job.stage_id = PRINTING
        w.no_printer = True
        mon._watch_tick()  # a miss leaves the reading at waiting
        w.no_printer = False
        w.clock.advance(50.0)
        assert mon.watch_view()["reason"] == "waiting"
        w.clock.advance(11.0)
        assert mon.watch_view()["reason"] == "stale"


def test_the_age_counts_from_the_monitor_start_when_nothing_later_is_known():
    with world_env() as w:
        mon = monitor(w)
        w.no_printer = True
        mon._watch_tick()  # waiting, no judged frame, no job start
        w.clock.advance(59.0)
        assert mon.watch_view()["reason"] != "stale"
        w.clock.advance(2.0)
        assert mon.watch_view()["reason"] == "stale"


# Surest, past, stop

def test_surest_leaves_out_boxes_off_the_bed():
    with world_env() as w, mock.patch.object(bed_area, "on_bed", lambda cx, cy, m, s: cx < 50):
        mon = monitor(w)
        w.detector_answer = [Box(0.95, 80, 10, 5, 5), Box(0.3, 10, 10, 5, 5)]
        mon._watch_tick()
        row = mon.watch_history()[-1]
        assert row["surest"] == 0.3 and row["frame_score"] == 0.3


def test_past_is_true_without_an_active_print_and_for_another_run_each_alone():
    for gcode, run, expected in (("IDLE", None, True), ("RUNNING", None, False),
                                 ("RUNNING", "other", True), ("PAUSE", None, False)):
        with world_env() as w:
            mon = monitor(w)
            w.detector_answer = []
            mon._watch_tick()
            w.state.gcode_state = gcode
            if run is not None:
                mon._run_id = run
            assert mon.watch_view()["last"]["past"] is expected, (gcode, run)


class _WarningLog(logging.Handler):
    """Keeps the text of each warning the monitor logs."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.texts: list = []

    def emit(self, record: logging.LogRecord) -> None:
        self.texts.append(record.getMessage())


def test_a_tick_that_raises_is_logged_by_its_type_alone_and_the_loop_runs_on():
    warnings = _WarningLog()
    logger = logging.getLogger("bambu_mcp.camera.job_monitor")
    ticks, loop_waits = [], []

    def tick(self) -> None:
        ticks.append(1)
        if len(ticks) == 1:
            raise ValueError("a detail that must not reach the log")

    def pause(self, seconds: float) -> None:
        if seconds == 5.0:  # the start-up wait
            return
        loop_waits.append(seconds)
        if len(loop_waits) == 2:
            self._stop_event.set()

    logger.addHandler(warnings)
    try:
        with world_env() as w, mock.patch.object(job_monitor._PrinterMonitor, "_watch_tick", tick), \
                mock.patch.object(job_monitor._PrinterMonitor, "_pause", pause):
            job_monitor._PrinterMonitor("engine-printer", clock=w.clock)._run()
    finally:
        logger.removeHandler(warnings)
    assert len(ticks) == 2, f"the loop stopped after a tick that raised: {len(ticks)} tick(s)"
    assert warnings.texts == ["job_monitor[engine-printer]: tick error: ValueError"], warnings.texts


def test_a_restart_mid_print_keeps_the_judged_picture_because_the_first_update_is_no_job_start():
    with world_env() as w:
        mon = job_monitor._PrinterMonitor("engine-printer", clock=w.clock)

        def pause(self, seconds: float) -> None:
            if seconds != 5.0:  # the loop's wait: one tick judges the picture, then the loop ends
                self._stop_event.set()

        with mock.patch.object(job_monitor._PrinterMonitor, "_pause", pause):
            mon._run()  # the real loop, started while the print is RUNNING
        assert mon.watch_view()["judged"] == 1, mon.watch_view()
        mon.on_update()  # the printer's next update, still RUNNING
        assert mon.watch_view()["judged"] == 1 and len(mon.watch_history()) == 1, mon.watch_view()


def test_stop_ends_a_monitor_that_waits_for_its_next_tick_within_a_second():
    real_pause = job_monitor._PrinterMonitor._pause
    entered = threading.Event()

    def pause(self, seconds):
        if seconds != 5.0:  # the loop's wait; the start-up wait is skipped
            real_pause(self, seconds)

    with world_env() as w, mock.patch.object(job_monitor._PrinterMonitor, "_pause", pause), \
            mock.patch.object(job_monitor._PrinterMonitor, "_watch_tick", lambda self: entered.set()):
        mon = job_monitor._PrinterMonitor("engine-printer", clock=w.clock)
        mon.start()
        assert entered.wait(2)
        begun = time.monotonic()
        mon.stop()
        assert time.monotonic() - begun < 1.0 and not mon._thread.is_alive()


# Boxed picture

def _encode(img, quality: int = 95) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _decode(data: bytes, mode: str = "RGB"):
    return Image.open(io.BytesIO(data)).convert(mode)


def test_the_boxed_picture_is_never_wider_than_its_source():
    src = _encode(Image.effect_noise((200, 150), 64).convert("RGB"))
    for limit in (300 * 1024, 2000, 400):
        try:
            out = failure_view.boxed_jpeg(src, [], limit=limit)
        except ValueError:
            continue
        assert _decode(out).size == (200, 150), limit


def _ladder(img) -> list:
    out = []
    for width in [img.width] + [w for w in (1280, 960, 640) if w < img.width]:
        shrunk = img if width == img.width else img.resize(
            (width, round(img.height * width / img.width)), Image.Resampling.LANCZOS)
        out.extend(_encode(shrunk, q) for q in (85, 70, 55, 40))
    return out


def test_a_lower_quality_is_used_before_a_smaller_width():
    src = None
    for amplitude in (8, 16, 32, 64, 128):
        img = Image.effect_noise((960, 540), amplitude).convert("RGB")
        candidate = _encode(img)
        if len(_ladder(_decode(candidate))[3]) <= len(_ladder(_decode(candidate))[4]):
            src = candidate  # full width at the lowest quality fits where 1280 at the top quality does
            break
    src = src or _encode(Image.effect_noise((960, 540), 128).convert("RGB"))
    ladder = _ladder(_decode(src))
    for limit in sorted({len(d) for d in ladder})[::4]:
        expected = next(d for d in ladder if len(d) <= limit)
        assert failure_view.boxed_jpeg(src, [], limit=limit) == expected, limit


def test_each_box_has_its_outline_and_its_label():
    base = _encode(Image.new("RGB", (400, 300), (128, 128, 128)))
    plain = _decode(failure_view.boxed_jpeg(base, []), "L")
    for on_bed in (True, False):
        # The top edge is at y 118 and the label starts at y 104: they lie in different 16 px blocks.
        box = {"confidence": 0.62, "cx": 200, "cy": 158, "w": 100, "h": 80, "on_bed": on_bed}
        drawn = _decode(failure_view.boxed_jpeg(base, [box]), "L")

        def diff(region) -> int:
            return sum(abs(a - b) for a, b in zip(drawn.crop(region).getdata(), plain.crop(region).getdata()))

        assert diff((146, 130, 156, 160)) > 0, ("outline", on_bed)  # the left edge, in rows with no label
        assert diff((150, 97, 215, 111)) > 0, ("label", on_bed)     # the label's own block
        assert diff((0, 0, 60, 60)) == 0, ("untouched corner", on_bed)


def test_the_width_filter_never_resizes_wider_than_the_source():
    src = _encode(Image.effect_noise((200, 150), 64).convert("RGB"))
    widths: list = []
    real = Image.Image.resize

    def spy(self, size, *args, **kwargs):
        widths.append(size[0])
        return real(self, size, *args, **kwargs)

    raised = False
    with mock.patch.object(Image.Image, "resize", spy):
        try:
            failure_view.boxed_jpeg(src, [], limit=100)  # a limit that cannot be met
        except ValueError:
            raised = True
    assert raised and all(width <= 200 for width in widths), widths


# Guards: a step acts only for the job it began in

MOVES = ("end", "pause", "new_job")


def _move_on(w, mon, kind: str) -> None:
    """The job moves on: it ends, pauses, or is replaced by a new job that is RUNNING again with its run id
    settled, so that only the job generation tells the step apart."""
    if kind == "end":
        w.state.gcode_state = "FINISH"
    elif kind == "pause":
        w.state.gcode_state = "PAUSE"
    else:
        w.state.gcode_state = "FINISH"
        mon.on_update()
        w.job.subtask_name = "job-2"
        w.state.gcode_state = "RUNNING"
        mon.on_update()
        mon._settle_run(mon._job_generation, w.job)


def test_a_step_acts_only_for_the_job_it_began_in_between_the_light_step_and_the_capture():
    for kind in MOVES:
        with world_env() as w:
            mon = monitor(w)
            real_light = mon._light_blocks
            fired: list = []

            def light_blocks(printer, generation, kind=kind):
                stop = real_light(printer, generation)
                if not stop and not fired:
                    fired.append(kind)
                    _move_on(w, mon, kind)
                return stop

            mon._light_blocks = light_blocks
            mon._watch_tick()
            assert fired and w.captures == 0 and w.detect_calls == [], kind


def test_a_step_acts_only_for_the_job_it_began_in_inside_the_capture():
    for kind in MOVES:
        with world_env() as w:
            mon = monitor(w)
            w.mid_capture = lambda world, kind=kind: _move_on(world, mon, kind)
            mon._watch_tick()
            assert w.captures == 1 and w.detect_calls == [], kind


def test_a_step_acts_only_for_the_job_it_began_in_between_the_preference_and_the_light_mark():
    for kind in MOVES:
        with world_env() as w:
            w.prefs["engine-printer:watch_light"] = True
            mon = monitor(w)
            w.printer.set_light(False)
            w.mid_pref = lambda kind=kind: _move_on(w, mon, kind)
            mon._watch_tick()
            assert w.turned_on == [] and _memory_light_run() is None, kind


def test_a_step_acts_only_for_the_job_it_began_in_after_the_light_mark_is_on_disk():
    for kind in MOVES:
        with world_env() as w:
            w.prefs["engine-printer:watch_light"] = True
            mon = monitor(w)
            w.printer.set_light(False)
            real_flush = mon._flush
            fired: list = []

            def flush(only_forced=False, kind=kind):
                real_flush(only_forced=only_forced)
                if not fired and mon._light_run is not None and mon._light_run == mon._run_id:
                    fired.append(kind)
                    _move_on(w, mon, kind)

            mon._flush = flush
            mon._watch_tick()
            assert fired and w.turned_on == [], kind


# Rules that must stand once

def test_a_picture_judged_before_broken_bytes_is_judged_again_after_them():
    with world_env() as w:
        mon = monitor(w)
        rows = _trace(mon)
        w.picture = fresh(1)
        mon._watch_tick()  # A, judged
        w.picture = b"not a jpeg"
        mon._watch_tick()  # no_picture: the bytes do not decode
        assert rows[-1] == ("missed", "no_picture"), rows
        w.picture = fresh(1)
        mon._watch_tick()  # A again: the picture before it is the broken one, so it is judged
        assert rows[-1][0] == "judged", rows


def test_each_rule_stands_once_a_tick_reads_the_health_rule_once():
    with world_env() as w:
        mon = monitor(w)
        calls: list = []
        real = mon._health_maybe_locked

        def spy(gcode):
            calls.append(gcode)
            return real(gcode)

        mon._health_maybe_locked = spy
        mon._watch_tick()  # a judged frame
        assert len(calls) == 1, calls
        w.no_printer = True
        mon._watch_tick()  # a miss
        assert len(calls) == 2, calls


# ── The failure watch's alerts: queue, lock, stale reader ───────────────────

ENGINE = "engine-printer"
KINDS = {"failure_suspected": "high", "watch_lost": "high", "failure_cleared": "medium",
         "watch_restored": "medium", "watch_off": "low", "light_turned_on": "low"}
PAYLOAD_KEYS = {"run_id", "state", "reason", "stage", "detail", "lift", "print_lift", "frame_score",
                "job_name", "layer", "total_layers", "progress_pct"}


def _telemetry(gcode: str = "RUNNING") -> SimpleNamespace:
    """A telemetry state as notifications reads it: a print status frame has populated it."""
    return SimpleNamespace(gcode_state=gcode, wifi_signal_strength="-43dBm", hms_errors=[])


@contextlib.contextmanager
def _registered(mon: job_monitor._PrinterMonitor, name: str):
    """The monitor as the app registers it, so that take_stale finds it by name."""
    job_monitor._monitors[name] = mon
    try:
        yield mon
    finally:
        job_monitor._monitors.pop(name, None)


def _payload(w, mon) -> dict:
    with mon._lock:
        return mon._alert_payload_locked(mon._watch.reading, w.job)


def _start_job(w, mon, gcode: str = "RUNNING") -> None:
    w.state = _telemetry(gcode)
    w.printer.set_light(True)
    mon.on_update()


def _watch_lost(name: str) -> list:
    return [a for a in notifications.notifications.get_pending(name, clear=False) if a["type"] == "watch_lost"]


def test_each_job_watch_kind_reaches_the_queue_the_push_and_the_tap_with_its_severity_and_payload():
    mgr = notifications.notifications
    pushed, tapped = [], []
    mgr.clear(ENGINE)
    mgr.wire_push(pushed.append)
    mgr.wire_tap(tapped.append)
    try:
        with world_env() as w:
            mon = monitor(w)
            mon._announce(list(KINDS), _payload(w, mon))
            queued = mgr.get_pending(ENGINE)
    finally:
        mgr.wire_push(None)
        mgr.wire_tap(None)
    assert [a["type"] for a in queued] == list(KINDS), queued
    assert {a["type"]: a["severity"] for a in queued} == KINDS, queued
    assert all(set(a["payload"]) == PAYLOAD_KEYS for a in queued), queued
    assert pushed == [ENGINE] * len(KINDS), pushed
    assert [a["type"] for a in tapped] == list(KINDS), tapped


def test_two_alerts_of_one_tick_keep_their_order():
    mgr = notifications.notifications
    mgr.clear(ENGINE)
    with world_env() as w:
        mon = monitor(w)
        mon._announce(["failure_cleared", "failure_suspected"], _payload(w, mon))
        types = [a["type"] for a in mgr.get_pending(ENGINE)]
    assert types == ["failure_cleared", "failure_suspected"], types


def test_a_run_id_is_never_empty_in_an_alert_payload():
    with world_env() as w:
        mon = monitor(w)
        assert _payload(w, mon)["run_id"] == "unsettled"
        mon._run_id = ""
        assert _payload(w, mon)["run_id"] == "unsettled"
        mon._run_id = "run-7"
        assert _payload(w, mon)["run_id"] == "run-7"


def test_a_raise_alert_that_fails_stops_neither_the_tick_nor_the_files():
    with world_env() as w, \
            mock.patch.object(notifications, "raise_alert", side_effect=RuntimeError("queue down")) as raiser:
        mon = monitor(w, ENGINE)
        w.configured = False
        mon._watch_tick()
        assert [c.args[1] for c in raiser.call_args_list] == ["watch_off"], raiser.call_args_list
        assert mon._watch.reading.reason == "no_detector", mon._watch.reading
        assert health(ENGINE)["reason"] == "no_detector", health(ENGINE)


def test_ticks_that_raise_alerts_and_telemetry_updates_do_not_deadlock():
    name = "deadlock-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        _start_job(w, mon)
        mgr.clear(name)
        errors: list = []

        def ticks() -> None:
            try:
                for i in range(500):
                    with mon._lock:
                        generation = mon._job_generation
                    mon._feed(generation, "judged", 3.0 if (i // 10) % 2 == 0 else 0.0, boxes=[], size=(1, 1))
            except Exception as exc:
                errors.append(exc)

        def telemetry() -> None:
            try:
                for _ in range(500):
                    mgr.check_and_emit(name)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=ticks, daemon=True), threading.Thread(target=telemetry, daemon=True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert not any(t.is_alive() for t in threads), "a tick and a telemetry update deadlocked"
        assert not errors, errors
        assert any(a["type"] == "failure_suspected" for a in mgr.get_pending(name)), "the ticks raised no alert"


def test_telemetry_during_a_hung_detect_queues_one_stale_watch_lost_and_no_second():
    name = "stale-hang-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)

            def telemetry_mid_detect(world) -> None:
                world.clock.advance(61.0)
                mgr.check_and_emit(name)

            w.mid_detect = telemetry_mid_detect
            tick = threading.Thread(target=mon._watch_tick, daemon=True)
            tick.start()
            tick.join(10)
            assert not tick.is_alive(), "the tick hung"
            lost = _watch_lost(name)
            assert len(lost) == 1 and lost[0]["severity"] == "high" and lost[0]["payload"]["reason"] == "stale", lost
            mgr.check_and_emit(name)
            assert len(_watch_lost(name)) == 1, _watch_lost(name)


def test_the_stale_rule_is_more_than_60_seconds_and_not_exactly_60():
    name = "stale-edge-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)
            w.clock.advance(60.0)
            mgr.check_and_emit(name)
            assert _watch_lost(name) == [], "stale at exactly 60 s"
            w.clock.advance(0.5)
            mgr.check_and_emit(name)
            assert len(_watch_lost(name)) == 1, _watch_lost(name)


def test_a_job_that_only_now_started_is_not_stale_though_the_monitor_is_old():
    name = "stale-young-job-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        w.clock.advance(5000.0)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)
            w.clock.advance(59.0)
            mgr.check_and_emit(name)
            assert _watch_lost(name) == [], "stale in the first 60 s of a job"
            w.clock.advance(2.0)
            mgr.check_and_emit(name)
            assert len(_watch_lost(name)) == 1, _watch_lost(name)


def test_a_paused_print_is_never_taken_stale():
    name = "stale-pause-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)
            w.state = _telemetry("PAUSE")
            w.clock.advance(61.0)
            mgr.check_and_emit(name)
            assert _watch_lost(name) == [], "a paused print went stale"


def test_a_watch_that_hangs_after_a_rest_goes_stale_a_minute_into_the_print():
    mgr = notifications.notifications
    for rest, row in (("no_job", 1), ("paused", 2), ("stage", 3)):
        name = f"stale-rest-{rest}"
        with world_env() as w:
            mon = monitor(w, name)
            with _registered(mon, name):
                _start_job(w, mon)
                _apply(w, row)
                mon._watch_tick()
                assert mon._watch.reading.reason == rest, mon._watch.reading
                w.state, w.job.stage_id = _telemetry(), PRINTING  # it prints on, and no tick comes any more
                mgr.check_and_emit(name)
                mgr.clear(name)
                w.clock.advance(60.0)
                mgr.check_and_emit(name)
                assert _watch_lost(name) == [] and mon.watch_view()["reason"] == rest, (rest, "stale at exactly 60 s")
                w.clock.advance(0.5)
                assert mon.watch_view()["reason"] == "stale", rest
                mgr.check_and_emit(name)
                mgr.check_and_emit(name)
                assert [a["payload"]["reason"] for a in _watch_lost(name)] == ["stale"], rest


def test_a_long_rest_that_each_tick_renews_is_never_stale():
    name = "stale-long-stage"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            w.job.stage_id = GATED
            mgr.clear(name)
            for _ in range(60):
                mon._watch_tick()
                w.clock.advance(job_monitor.WATCH_PERIOD_S)
                mgr.check_and_emit(name)
                assert mon.watch_view()["reason"] == "stage" and _watch_lost(name) == []


def test_a_watch_that_is_off_is_never_taken_stale():
    mgr = notifications.notifications
    for off, row in (("no_detector", 5), ("no_camera", 7)):
        name = f"stale-{off}"
        with world_env() as w:
            mon = monitor(w, name)
            with _registered(mon, name):
                _start_job(w, mon)
                _apply(w, row)
                mon._watch_tick()
                mgr.check_and_emit(name)
                w.clock.advance(61.0)
                mgr.check_and_emit(name)
                assert mon.watch_view()["reason"] == off and _watch_lost(name) == [], off


def test_a_watch_that_judges_frames_goes_stale_after_a_silent_minute():
    name = "stale-judged-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)
            with mon._lock:
                generation = mon._job_generation
            mon._feed(generation, "judged", 0.1, boxes=[], size=(1, 1))
            assert mon._watch.reading.state == "starting" and mon._watch.reading.reason == "", mon._watch.reading
            w.clock.advance(61.0)
            mgr.check_and_emit(name)
            (lost,) = _watch_lost(name)
            assert lost["payload"]["reason"] == "stale", lost


def test_a_watch_lost_for_another_reason_is_not_taken_stale():
    name = "stale-missed-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.check_and_emit(name)
            with mon._lock:
                generation = mon._job_generation
            for _ in range(3):
                mon._feed(generation, "missed", "no_picture")
            assert mon._watch.reading.reason == "no_picture", mon._watch.reading
            mgr.clear(name)
            w.clock.advance(61.0)
            mgr.check_and_emit(name)
            assert _watch_lost(name) == [], "a watch lost for no_picture was taken stale"


def test_a_stale_watch_is_written_to_history_and_the_health_file():
    name = "stale-files-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.check_and_emit(name)
            w.clock.advance(61.0)
            mgr.check_and_emit(name)
        assert mon.watch_history()[-1]["reason"] == "stale", mon.watch_history()
        assert mon.watch_history()[-1]["state"] == "not_watching", mon.watch_history()
        assert health(name)["reason"] == "stale", health(name)


def test_the_stale_alert_is_queued_by_telemetry_and_never_raised():
    name = "stale-queue-printer"
    mgr = notifications.notifications
    with world_env() as w, mock.patch.object(notifications, "raise_alert") as raiser:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.check_and_emit(name)
            w.clock.advance(61.0)
            mgr.check_and_emit(name)
        assert raiser.call_count == 0, raiser.call_args_list
        assert [a["payload"]["reason"] for a in _watch_lost(name)] == ["stale"]


def test_a_job_start_is_not_taken_stale_on_the_previous_jobs_watch():
    """The monitor starts the new job after telemetry is read, so the old job's watch is still there at the
    first RUNNING frame. Its old judged frame is over a minute old: only the active-before gate keeps it."""
    name = "stale-restart-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)
            with mon._lock:
                generation = mon._job_generation
            mon._feed(generation, "judged", 0.1, boxes=[], size=(1, 1))
            w.clock.advance(100.0)
            for gcode in ("FINISH", "PREPARE", "RUNNING"):
                w.state = _telemetry(gcode)
                mgr.check_and_emit(name)
            assert _watch_lost(name) == [], "the new job was taken stale on the previous job's watch"


def test_the_light_alert_names_the_job_decided_under_the_lock_when_a_new_job_starts_before_the_light_is_set():
    mgr = notifications.notifications
    name = "light-job-printer"
    with world_env() as w:
        w.prefs[f"{name}:watch_light"] = True
        mon = monitor(w, name)
        w.printer.set_light(False)
        mon._settle_run(mon._job_generation, w.job)
        mgr.clear(name)

        def new_job_starts() -> None:
            w.job.subtask_name = "job-2"  # the printer reports the next job while the light is being set

        w.pre_set = new_job_starts
        with mon._lock:
            generation = mon._job_generation
        mon._maybe_light_on(w.printer, generation)
        got = [a for a in mgr.get_pending(name) if a["type"] == "light_turned_on"]
    assert len(got) == 1 and got[0]["payload"]["job_name"] == "job-1", got


def test_the_light_decision_reads_the_session_with_the_lock_held():
    name = "light-lock-printer"
    real = job_monitor._read_session
    with world_env() as w:
        w.prefs[f"{name}:watch_light"] = True
        mon = monitor(w, name)
        w.printer.set_light(False)
        mon._settle_run(mon._job_generation, w.job)
        seen: list = []

        def recorder(printer_name):
            seen.append(mon._lock.locked())
            return real(printer_name)

        with mock.patch.object(job_monitor, "_read_session", side_effect=recorder):
            with mon._lock:
                generation = mon._job_generation
            mon._maybe_light_on(w.printer, generation)
    assert seen and seen[0] is True, seen


def test_a_failure_suspected_payload_carries_the_values_of_its_own_tick():
    name = "payload-suspect-printer"
    mgr = notifications.notifications
    with world_env() as w:
        w.job.current_layer, w.job.total_layers, w.job.print_percentage = 7, 12, 41
        mon = monitor(w, name)
        w.printer.set_light(True)
        mgr.clear(name)
        w.detector_answer = []
        for k in range(30):
            w.picture = jpeg(60 + k)
            mon._watch_tick()
        w.detector_answer = [Box(0.9, 10, 10, 5, 5)]
        for k in range(30, 40):
            w.picture = jpeg(60 + k)
            mon._watch_tick()
            if any(a["type"] == "failure_suspected" for a in mgr.get_pending(name, clear=False)):
                break
        (alert,) = [a for a in mgr.get_pending(name, clear=False) if a["type"] == "failure_suspected"]
        view = mon.watch_view()
    p = alert["payload"]
    assert view["lift"] is not None and view["print_lift"] is not None and view["lift"] != view["print_lift"], view
    assert p == {
        "run_id": mon._run_id, "state": "failing", "reason": "", "stage": "", "detail": "",
        "lift": view["lift"], "print_lift": view["print_lift"], "frame_score": 0.9,
        "job_name": "job-1", "layer": 7, "total_layers": 12, "progress_pct": 41,
    }, p
    assert p["run_id"] != "unsettled"


def test_a_watch_lost_payload_carries_the_detail_of_its_own_tick():
    name = "payload-lost-printer"
    mgr = notifications.notifications
    with world_env() as w:
        w.job.current_layer, w.job.total_layers, w.job.print_percentage = 9, 14, 63
        mon = monitor(w, name)
        w.printer.set_light(True)
        mgr.clear(name)
        w.detector_answer = [Box(0.6, 10, 10, 5, 5)]
        for k in range(2):
            w.picture = jpeg(60 + k)
            mon._watch_tick()
        w.detector_answer = detector.DetectorError("rest down for test")
        for k in range(2, 5):
            w.picture = jpeg(60 + k)
            mon._watch_tick()
        (alert,) = [a for a in mgr.get_pending(name, clear=False) if a["type"] == "watch_lost"]
        view = mon.watch_view()
    p = alert["payload"]
    assert p == {
        "run_id": mon._run_id, "state": "not_watching", "reason": "detector_down", "stage": "",
        "detail": "rest down for test", "lift": view["lift"], "print_lift": view["print_lift"],
        "frame_score": 0.6, "job_name": "job-1", "layer": 9, "total_layers": 14, "progress_pct": 63,
    }, p
    assert p["lift"] is not None and p["print_lift"] is not None and p["lift"] != p["print_lift"], p


def test_a_stale_watch_carries_no_detail_left_by_an_earlier_miss():
    name = "stale-detail-printer"
    mgr = notifications.notifications
    with world_env() as w:
        mon = monitor(w, name)
        with _registered(mon, name):
            _start_job(w, mon)
            mgr.clear(name)
            mgr.check_and_emit(name)
            with mon._lock:
                generation = mon._job_generation
            mon._feed(generation, "missed", "detector_down", detail="rest down for test")
            assert mon._watch.reading.reason == "waiting", mon._watch.reading
            mgr.clear(name)
            w.clock.advance(61.0)
            mgr.check_and_emit(name)
            (lost,) = _watch_lost(name)
    assert lost["payload"]["reason"] == "stale" and lost["payload"]["detail"] == "", lost


class _HookedLock:
    """A monitor lock that runs one hook before it is taken and one after it is let go, so a test can start a
    new job in exactly the gap between a read and the lock."""

    def __init__(self, inner, before, after) -> None:
        self.inner, self.before, self.after = inner, before, after
        self.hooks_run = 0  # each hook runs once, at the first lock use

    def __enter__(self):
        if self.hooks_run == 0:
            self.before()
        self.inner.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.inner.release()
        if self.hooks_run == 0:
            self.hooks_run = 1
            self.after()

    def locked(self) -> bool:
        return self.inner.locked()


def test_a_feed_alert_names_the_job_its_locked_read_saw_not_one_read_before_the_lock_or_after_it():
    mgr = notifications.notifications
    name = "feed-job-printer"
    with world_env() as w:
        mon = monitor(w, name)
        mgr.clear(name)
        job_2 = SimpleNamespace(**{**vars(w.job), "subtask_name": "job-2"})
        job_3 = SimpleNamespace(**{**vars(w.job), "subtask_name": "job-3"})
        real_lock = mon._lock

        def start_job_2() -> None:   # between a read made before the lock and the lock itself
            w.job = job_2

        def start_job_3() -> None:   # after the lock is let go, before any read made after it
            w.job = job_3

        with real_lock:
            generation = mon._job_generation
        mon._lock = _HookedLock(real_lock, start_job_2, start_job_3)
        try:
            mon._feed(generation, "idle", "no_detector")
        finally:
            mon._lock = real_lock
        (alert,) = [a for a in mgr.get_pending(name) if a["type"] == "watch_off"]
    assert alert["payload"]["job_name"] == "job-2", alert["payload"]


# ── A server that starts again in the middle of a print ───────────────────────

@contextlib.contextmanager
def _told_env():
    """A world whose announced alerts are kept, in order, in the list given beside it."""
    kinds: list = []
    with world_env() as w, mock.patch.object(notifications, "raise_alert", lambda n, kind, s, p: kinds.append(kind)), \
            mock.patch.object(bed_area, "on_bed", lambda *a: True):
        w.job.wall_start_time = 1234
        yield w, kinds


def _frames(w, mon, count: int) -> None:
    """Good ticks, 1 s apart, each with a picture of its own: nothing but a forced write reaches the disk."""
    for _ in range(count):
        w.clock.advance(1.0)
        w.frame_no = getattr(w, "frame_no", 0) + 1
        w.picture = jpeg(40 + w.frame_no % 150, w.frame_no)
        mon._watch_tick()


def _lose(w, mon) -> None:
    w.no_printer = True
    for _ in range(3):
        mon._watch_tick()
    w.no_printer = False


def _told_on_disk() -> dict:
    return json.loads(job_monitor._memory_path("engine-printer").read_text())["told"]


def test_a_loss_told_before_a_restart_is_taken_back_once_after_it():
    with _told_env() as (w, kinds):
        mon = monitor(w)
        _lose(w, mon)
        assert kinds == ["watch_lost"] and _told_on_disk() == {"run": "1234-job-1", "lost": True, "failing": False}
        mon = monitor(w)
        _frames(w, mon, 5)
        assert kinds == ["watch_lost"]
        _frames(w, mon, 1)
        assert kinds == ["watch_lost", "watch_restored"] and _told_on_disk()["lost"] is False
        _frames(w, monitor(w), 10)  # a second restart has nothing left to take back
        assert kinds == ["watch_lost", "watch_restored"]


def test_a_failure_told_before_a_restart_is_taken_back_once_after_it():
    with _told_env() as (w, kinds):
        mon = monitor(w)
        w.detector_answer = [Box(1.5, 30, 20, 10, 10)]
        _frames(w, mon, 30)
        assert kinds == ["failure_suspected"] and _told_on_disk() == {"run": "1234-job-1", "lost": False, "failing": True}
        w.detector_answer = []
        mon = monitor(w)
        _frames(w, mon, 34)
        assert kinds == ["failure_suspected"] and mon._watch.reading.state == "clear"
        _frames(w, mon, 1)
        assert kinds == ["failure_suspected", "failure_cleared"] and _told_on_disk()["failing"] is False
        _frames(w, monitor(w), 50)
        assert kinds == ["failure_suspected", "failure_cleared"]


def test_another_job_after_a_restart_takes_nothing_back():
    with _told_env() as (w, kinds):
        mon = monitor(w)
        _lose(w, mon)
        w.job.subtask_name, w.job.wall_start_time = "job-2", 5678
        mon = monitor(w)
        _frames(w, mon, 50)
        assert kinds == ["watch_lost"] and _told_on_disk() == {"run": "5678-job-2", "lost": False, "failing": False}


def test_the_same_job_seen_as_started_again_in_one_server_takes_back_what_was_told():
    with _told_env() as (w, kinds):
        mon = monitor(w)
        _lose(w, mon)
        for state in ("FINISH", "RUNNING"):
            w.state.gcode_state = state
            mon.on_update()
        assert mon._run_id is None
        _frames(w, mon, 20)
        assert mon._run_id == "1234-job-1" and kinds == ["watch_lost", "watch_restored"]


def test_a_loss_told_before_the_run_has_its_id_is_kept_under_it():
    with _told_env() as (w, kinds):
        mon = monitor(w)
        w.job.subtask_name = ""
        mon._watch_tick()
        w.clock.advance(61.0)
        assert [kind for kind, _, _ in mon.take_stale()] == ["watch_lost"]
        assert mon._run_id is None and mon._told == job_monitor._untold(None)
        w.job.subtask_name = "job-1"
        _frames(w, mon, 1)
        assert _told_on_disk() == {"run": "1234-job-1", "lost": True, "failing": False}
        _frames(w, mon, 5)
        assert kinds == ["watch_restored"] and _told_on_disk()["lost"] is False


def test_a_stale_watch_is_on_disk_at_once_since_its_ticks_may_be_stuck():
    with _told_env() as (w, _):
        mon = monitor(w)
        _frames(w, mon, 1)
        assert _told_on_disk()["lost"] is False
        w.clock.advance(61.0)
        assert mon.take_stale()
        assert _told_on_disk() == {"run": "1234-job-1", "lost": True, "failing": False}


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
