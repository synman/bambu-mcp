"""
camera/job_monitor.py — Background per-printer failure watch.

Responsibilities:
  1. Detect job start: when gcode_state transitions into RUNNING/PAUSE from any
     state a job can start from (see _IDLE_STATES), or on MCP startup when a job is
     already active, the per-job watch state starts over. A change between RUNNING
     and PAUSE inside a job is not a job start.
  2. One picture each 10 seconds while a job runs, judged by the detector
     (camera/detector.py) and kept by the failure watch (camera/failure_watch.py),
     and published by get_watch, get_watch_history and get_watch_picture.

This module is completely independent of the MJPEG stream — it runs even when
no browser has the stream page open.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("bambu_mcp." + __name__)

import notifications
from camera import failure_view, failure_watch

_PERSIST_DIR = Path.home() / ".bambu-mcp"


# Keys a judged reading (the failure watch's "last") must carry.
_LAST_KEYS = ("state", "lift", "print_lift", "frame_score", "boxes", "frame_width", "frame_height",
              "judged_at", "job_name", "run_id")


def _persist_path(printer_name: str) -> Path:
    return _PERSIST_DIR / f"job_health_{printer_name.replace(' ', '_')}.json"


def _memory_path(printer_name: str) -> Path:
    return _PERSIST_DIR / f"failure_watch_{printer_name.replace(' ', '_')}.json"


def _picture_path(printer_name: str) -> Path:
    return _PERSIST_DIR / f"failure_watch_{printer_name.replace(' ', '_')}.jpg"


def _write_atomic(path: Path, data: bytes) -> None:
    """Write a whole file: a side file in the same folder, then os.replace. A failure is logged."""
    tmp = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("job_monitor: could not write %s: %s", path.name, type(e).__name__)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup:
            log.debug("job_monitor: could not remove %s: %s", tmp.name, type(cleanup).__name__)


def _save_result(printer_name: str, part: dict) -> None:
    """The one writer of the health file: the failure watch's part of it."""
    try:
        _write_atomic(_persist_path(printer_name), json.dumps(part).encode())
    except Exception as e:
        log.debug("job_monitor: failed to persist the health file for %s: %s", printer_name, type(e).__name__)


def _read_picture(printer_name: str) -> Optional[bytes]:
    path = _picture_path(printer_name)
    try:
        return path.read_bytes() if path.exists() else None
    except OSError as e:
        log.warning("job_monitor: could not read %s: %s", path.name, type(e).__name__)
        return None


def _has_keys(value: object, keys) -> bool:
    return isinstance(value, dict) and all(k in value for k in keys)


def _valid_run(value: object) -> bool:
    return (_has_keys(value, ("id", "name", "start", "minted")) and isinstance(value["id"], str)
            and isinstance(value["name"], str) and isinstance(value["minted"], bool)
            and isinstance(value["start"], (int, float)) and not isinstance(value["start"], bool))


def _read_memory(printer_name: str) -> dict:
    """The failure watch's memory file. Each part is checked on its own: a part of the wrong shape is none."""
    path = _memory_path(printer_name)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        log.warning("job_monitor: memory file for %s is unreadable: %s", printer_name, type(e).__name__)
        return {}
    if not isinstance(data, dict):
        log.warning("job_monitor: memory file for %s is not a JSON object", printer_name)
        return {}
    camera, last, run, light_run = data.get("camera"), data.get("last"), data.get("run"), data.get("light_run")
    told = data.get("told")
    return {
        "camera": (camera["mean"], camera["count"]) if _has_keys(camera, ("mean", "count")) else None,
        "last": last if _has_keys(last, _LAST_KEYS) and isinstance(last["boxes"], list) else None,
        "run": run if _valid_run(run) else None,
        "light_run": light_run if isinstance(light_run, str) else None,
        "told": told if _valid_told(told) else None,
    }


def _untold(run: Optional[str]) -> dict:
    return {"run": run, "lost": False, "failing": False}


def _valid_told(told) -> bool:
    return (_has_keys(told, ("run", "lost", "failing")) and isinstance(told["run"], str)
            and isinstance(told["lost"], bool) and isinstance(told["failing"], bool))


def _read_session(printer_name: str) -> tuple[str, object]:
    """The session's gcode_state ("" when there is no session state) and its job record."""
    from session_manager import session_manager
    state = session_manager.get_state(printer_name)
    return (state.gcode_state or "") if state is not None else "", session_manager.get_job(printer_name)


def _job_name(job) -> str:
    if job is None:
        return ""
    return str(getattr(job, "subtask_name", "") or getattr(job, "gcode_file", "") or "")


def _job_start(job) -> float:
    """The job's wall start time, or -1.0 when unknown."""
    start = getattr(job, "wall_start_time", None)
    if isinstance(start, (int, float)) and not isinstance(start, bool) and start > 0:
        return float(start)
    return -1.0


def _match_run(saved: Optional[dict], name: str, start: float) -> dict:
    """The run record of a job: the saved one when it is the same job, else a new one (the run id table)."""
    if saved is not None and saved["name"] == name:
        if start < 0:
            return saved
        if not saved["minted"] and abs(start - saved["start"]) <= _SAME_START_S:
            return saved
        if saved["minted"] and start <= saved["start"] + _SAME_START_S:
            return saved
    if start >= 0:
        return {"id": f"{int(start)}-{name}", "name": name, "start": start, "minted": False}
    now = time.time()
    return {"id": f"{int(now)}-{name}", "name": name, "start": now, "minted": True}


def _light_now(printer) -> Optional[bool]:
    """The chamber light as the printer last reported it; None while unknown."""
    if printer is None or getattr(printer, "_light_state", "") == "":
        return None
    return bool(printer.light_state)


def _model_name(printer) -> str:
    """The model name the bed geometry is keyed by, built as tools/plate_check builds it."""
    model = getattr(getattr(printer, "config", None), "printer_model", None)
    return "Bambu Lab " + str(getattr(model, "value", model) or "").upper().replace("_", " ")


# Failure watch: one picture every WATCH_PERIOD_S seconds while a job runs.
WATCH_PERIOD_S = 10.0
LIGHT_SETTLE_S = 6.0     # a chamber light that came on this recently may still be settling the picture
DARK_FLOOR = 16.0        # a picture whose mean grey is under this is too dark to judge
STALE_AFTER_S = 60.0     # while RUNNING, a watch that has done nothing for this long reads as stale
HEALTH_EVERY_S = 50.0
MEMORY_EVERY_S = 60.0
HISTORY_ROWS = 360
NAME_WAIT_TICKS = 3      # ticks a job may go without a name before its run is called "unnamed"
_SAME_START_S = 1.0       # two start times this close are the same job

# States considered "job active".
_ACTIVE_STATES = {"RUNNING", "PAUSE"}
# Telemetry older than this cannot say whether the print still moves, so the stall count reads None.
TELEMETRY_STALE_S = 300.0

# States a job starts from: a change from one of these (or from no state seen yet) into an active
# state is a new job, and on_update starts the watch over. PREPARE is here because a print goes
# PREPARE -> RUNNING; PAUSE is not, so a resume inside a job never resets anything.
_IDLE_STATES = {"IDLE", "FINISH", "FAILED", "SLICING", "INIT", "", "PREPARE"}


# Severity of each failure-watch alert, as notifications.raise_alert takes it.
_ALERT_SEVERITY = {
    "failure_suspected": "high", "watch_lost": "high",
    "failure_cleared": "medium", "watch_restored": "medium",
    "watch_off": "low", "light_turned_on": "low",
}


# The alerts that say something bad, and the ones that take it back: the part of the memory file's `told` each sets.
_TOLD = {
    "watch_lost": ("lost", True), "watch_restored": ("lost", False),
    "failure_suspected": ("failing", True), "failure_cleared": ("failing", False),
}


class _PrinterMonitor:
    """Tracks one printer's job state and runs the failure watch."""

    def __init__(self, name: str, clock=time.monotonic) -> None:
        self.name = name
        self._clock = clock  # the failure watch reads its ages on this clock only
        self._lock = threading.Lock()
        self._last_gcode_state: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Bumped by the job-start reset, under self._lock. A tick remembers the generation it
        # started in and writes nothing once it has moved on (see _feed).
        self._job_generation: int = 0
        # Stall count inputs, all on the monotonic clock: when telemetry last arrived, the layer it
        # named, and when that layer or the print state last changed.
        self._last_update_time: Optional[float] = None
        self._layer: Optional[int] = None
        self._layer_since: float = 0.0
        # Failure watch state. Its memory file is read here, as the monitor is made.
        memory = _read_memory(name)
        self._watch = failure_watch.Watch(*memory["camera"]) if memory.get("camera") else failure_watch.Watch()
        self._last: Optional[dict] = memory.get("last")
        self._run_record: Optional[dict] = memory.get("run")
        self._light_run: Optional[str] = memory.get("light_run")
        self._told: dict = memory.get("told") or _untold(None)
        self._run_id: Optional[str] = None
        self._name_waits = 0
        self._job_open = False
        self._light_prev: Optional[bool] = None
        self._light_on_at: Optional[float] = None
        self._prev_jpeg: Optional[bytes] = None
        self._frame_score: Optional[float] = None
        self._judged_at: Optional[float] = None
        self._detail = ""
        self._history: deque = deque(maxlen=HISTORY_ROWS)
        self._last_raw: Optional[tuple[bytes, list]] = None  # (jpeg, boxes) of the last judged frame
        self._picture: Optional[bytes] = _read_picture(name)
        self._seq = 0            # bumped by each judged frame
        self._picture_seq = 0    # the judged frame the saved picture is of
        self._memory_dirty = False
        self._force_memory = False
        self._memory_at: float = clock()
        self._health_at: Optional[float] = None
        self._health_sig: Optional[tuple] = None
        self._started_at: float = clock()
        self._job_started: Optional[float] = None  # set by a job start; _age_ref_locked also counts the monitor start
        self._last_idle_at: Optional[float] = None

    # ── Public API ────────────────────────────────────────────────────────────

    def layer_stall_minutes(self) -> Optional[float]:
        """Minutes the running print has stayed on one layer.

        0.0 whenever the printer is not RUNNING, and from the moment a print starts, resumes or
        moves to a new layer. None when no telemetry arrived for TELEMETRY_STALE_S: the count is
        then unknown, never zero.
        """
        with self._lock:
            return self._stall_locked()

    def _stall_locked(self) -> Optional[float]:
        """layer_stall_minutes with the lock held."""
        now = time.monotonic()
        if self._last_update_time is None or now - self._last_update_time > TELEMETRY_STALE_S:
            return None
        if self._last_gcode_state != "RUNNING":
            return 0.0
        return round((now - self._layer_since) / 60.0, 1)

    def telemetry_age_s(self) -> Optional[float]:
        """Seconds since telemetry last arrived. None before the first telemetry."""
        with self._lock:
            return self._telemetry_locked()

    def _telemetry_locked(self) -> Optional[float]:
        """telemetry_age_s with the lock held."""
        if self._last_update_time is None:
            return None
        return round(time.monotonic() - self._last_update_time, 1)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"job-monitor-{self.name}", daemon=True
        )
        self._thread.start()
        log.info("job_monitor: started for %s", self.name)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        with self._lock:
            self._mark(force=True)
        self._flush()
        log.info("job_monitor: stopped for %s", self.name)

    def on_update(self) -> None:
        """Called by session_manager update callback — fast, non-blocking."""
        try:
            from session_manager import session_manager
            state = session_manager.get_state(self.name)
            if state is None:
                return
            new_state = state.gcode_state or ""
            prev_state = self._last_gcode_state

            job = session_manager.get_job(self.name)
            layer = job.current_layer if job else None
            light = _light_now(session_manager.get_printer(self.name))
            now = time.monotonic()
            with self._lock:
                self._last_update_time = now
                if layer != self._layer or new_state != prev_state:
                    self._layer, self._layer_since = layer, now
                self._last_gcode_state = new_state
                self._note_light_locked(light, self._clock())

            if prev_state == new_state:
                return

            log.debug("job_monitor[%s]: gcode_state %s → %s", self.name, prev_state, new_state)

            # A new job started: the watch starts over. The generation is bumped under the same lock, so a
            # tick of the previous job that is still running writes nothing after this.
            if new_state in _ACTIVE_STATES and (prev_state is None or prev_state in _IDLE_STATES):
                log.info("job_monitor[%s]: job started (%s) — resetting per-job state", self.name, new_state)
                with self._lock:
                    self._job_generation += 1
                    self._start_watch_job_locked()

        except Exception as e:
            log.debug("job_monitor[%s]: on_update error: %s", self.name, e)

    # ── Background loop ───────────────────────────────────────────────────────

    def _run(self) -> None:
        """Main monitor loop — runs in a daemon thread."""
        with self._lock:
            self._write_health_locked()  # a failing left by a dead server goes before the first tick
        # Give sessions a moment to connect on startup.
        self._pause(5.0)

        # On startup: if a job is already active, its state is the one the first tick sees.
        try:
            from session_manager import session_manager
            state = session_manager.get_state(self.name)
            if state and state.gcode_state in _ACTIVE_STATES:
                log.info("job_monitor[%s]: job already active at startup (%s)", self.name, state.gcode_state)
                self._last_gcode_state = state.gcode_state
        except Exception as e:
            log.debug("job_monitor[%s]: startup state check error: %s", self.name, e)

        while not self._stop_event.is_set():
            start = self._clock()
            try:
                self._watch_tick()
            except Exception as e:
                log.warning("job_monitor[%s]: tick error: %s", self.name, type(e).__name__)
            now = self._clock()
            self._pause(next_tick(start, now) - now)

    def _pause(self, seconds: float) -> None:
        """Wait the given seconds, or until stop() is called."""
        self._stop_event.wait(max(0.0, seconds))

    # ── Failure watch ────────────────────────────────────────────────────────

    def _watch_tick(self) -> None:
        """One failure-watch tick: one picture, at most one input to Watch, then the publish steps."""
        with self._lock:
            generation = self._job_generation  # the job this tick belongs to
        try:
            self._watch_step(generation)
        except Exception as exc:  # a tick that fails while the print runs is a miss
            log.warning("job_monitor[%s]: watch tick error: %s", self.name, type(exc).__name__)
            self._feed(generation, "missed", "no_picture", detail=type(exc).__name__)
        self._flush()
        gcode, _job = _read_session(self.name)
        with self._lock:
            self._health_maybe_locked(gcode)

    def _watch_step(self, generation: int) -> None:
        """The rows of the tick table, in order: the first row that matches decides the input."""
        import api_server
        import public_url
        from PIL import Image, ImageStat
        from bpm.bambutools import parseStage
        from camera import detector, protocol
        from session_manager import session_manager

        gcode, job = _read_session(self.name)
        if gcode not in _ACTIVE_STATES:
            self._feed(generation, "idle", "no_job")
            return
        if gcode == "PAUSE":
            self._feed(generation, "idle", "paused")
            return
        if job is not None and failure_view.is_stage_gated(job.stage_id):
            self._feed(generation, "idle", "stage", stage=parseStage(job.stage_id))
            return
        if not self._settle_run(generation, job):
            return
        self._flush(only_forced=True)  # a new run record goes to disk now, before the slow steps below
        if not detector.configured():
            self._feed(generation, "idle", "no_detector")
            return
        printer = session_manager.get_printer(self.name)
        if printer is None:
            self._feed(generation, "missed", "no_picture", detail="no printer session")
            return
        if protocol.get_protocol(printer) == "none":
            self._feed(generation, "idle", "no_camera")
            return
        if self._light_blocks(printer, generation) or not self._acts_for(generation):
            return
        try:
            jpeg = _capture_one_frame(self.name)
        except Exception as exc:
            log.debug("job_monitor[%s]: frame capture raised %s", self.name, type(exc).__name__)
            self._feed(generation, "missed", "no_picture", detail=type(exc).__name__)
            return
        if not jpeg:
            self._feed(generation, "missed", "no_picture")
            return
        try:
            picture = Image.open(io.BytesIO(jpeg)).convert("RGB")
        except Exception as exc:
            log.debug("job_monitor[%s]: picture not decodable: %s", self.name, type(exc).__name__)
            self._feed(generation, "missed", "no_picture", detail=type(exc).__name__, jpeg=jpeg)
            return
        with self._lock:
            previous = self._prev_jpeg
        if previous is not None and jpeg == previous:
            self._feed(generation, "missed", "same_picture", jpeg=jpeg)
            return
        if ImageStat.Stat(picture.convert("L")).mean[0] < DARK_FLOOR:
            self._feed(generation, "missed", "too_dark", jpeg=jpeg)
            return
        port = api_server.get_port()
        if port == 0:
            self._feed(generation, "missed", "detector_down", detail="the REST server is not running", jpeg=jpeg)
            return
        if not self._acts_for(generation):
            return
        try:
            boxes = detector.detect(jpeg, public_url.base(port))
        except detector.DetectorError as exc:
            self._feed(generation, "missed", "detector_down", detail=str(exc), jpeg=jpeg)
            return
        score, marked = failure_view.marked(boxes, _model_name(printer), picture.size)
        self._feed(generation, "judged", score, jpeg=jpeg, boxes=marked, size=picture.size)

    def _settle_run(self, generation: int, job) -> bool:
        """Settle the run id once per job. False when the tick must stop here: the job has no name yet (no
        input this tick, for NAME_WAIT_TICKS ticks) or the job has already moved on."""
        name, start = _job_name(job), _job_start(job)
        with self._lock:
            if generation != self._job_generation:
                return False
            if self._run_id is not None:
                return True
            if not name:
                self._name_waits += 1
                if self._name_waits <= NAME_WAIT_TICKS:
                    return False
                name = "unnamed"
            self._run_record = _match_run(self._run_record, name, start)
            self._run_id = self._run_record["id"]
            told = self._told if self._told["run"] == self._run_id else _untold(self._run_id)
            # A loss told before the run had its id is this run's loss too.
            self._told = {**told, "lost": told["lost"] or self._watch.lost}
            self._watch.owe(self._told["lost"], self._told["failing"])
            self._job_open = True
            self._mark(force=True)
            return True

    def _light_blocks(self, printer, generation: int) -> bool:
        """Row 8. True when the light is off, or came on under LIGHT_SETTLE_S ago: the tick then ends as a miss."""
        light = _light_now(printer)
        now = self._clock()
        with self._lock:
            self._note_light_locked(light, now)
            settling = self._light_on_at is not None and now - self._light_on_at < LIGHT_SETTLE_S
        if light is False:
            self._maybe_light_on(printer, generation)
        if light is False or settling:
            self._feed(generation, "missed", "light_off")
            return True
        return False

    def _note_light_locked(self, light: Optional[bool], now: float) -> None:
        """Track the light. An off-to-on change starts the settle time; unknown to on does not."""
        if light is None:
            return
        if light and self._light_prev is False:
            self._light_on_at = now
        self._light_prev = light

    def _acts_for_locked(self, generation: int, gcode: str) -> bool:
        """A step acts only for the job it began in: same generation, RUNNING, run id settled. Lock held."""
        return generation == self._job_generation and gcode == "RUNNING" and self._run_id is not None

    def _acts_for(self, generation: int) -> bool:
        gcode, _job = _read_session(self.name)
        with self._lock:
            return self._acts_for_locked(generation, gcode)

    def _maybe_light_on(self, printer, generation: int) -> None:
        """Turn the chamber light on once per run, when the user asked for it (pref <name>:watch_light). It acts
        only for the job it was decided in, and checks again once the mark is on disk."""
        import user_prefs
        if user_prefs.get_pref(f"{self.name}:watch_light") is not True:
            return
        with self._lock:
            gcode, job = _read_session(self.name)
            if not self._acts_for_locked(generation, gcode) or self._light_run == self._run_id:
                return
            self._light_run = self._run_id
            self._mark(force=True)
            payload = self._alert_payload_locked(self._watch.reading, job)  # the job the decision was made for
        self._flush()  # the mark is on disk before the light is touched
        if not self._acts_for(generation):
            return
        try:
            printer.light_state = True
        except Exception as exc:
            log.warning("job_monitor[%s]: could not turn the chamber light on: %s", self.name, type(exc).__name__)
            return
        self._announce(["light_turned_on"], payload)

    def _feed(self, generation: int, kind: str, arg, *, stage: str = "", detail: str = "",
              jpeg: Optional[bytes] = None, boxes: Optional[list] = None, size: Optional[tuple] = None) -> None:
        """Give one input to Watch under the lock. Dropped when the job has changed, or when a miss or a judged
        frame arrives while the printer is not RUNNING (the tick table's re-check)."""
        with self._lock:
            gcode, job = _read_session(self.name)
            if generation != self._job_generation:
                log.info("job_monitor[%s]: a new job started during the tick — dropping it", self.name)
                return
            if kind != "idle" and gcode != "RUNNING":
                log.debug("job_monitor[%s]: printer no longer RUNNING — dropping the tick", self.name)
                return
            before = self._watch.reading.state
            if kind == "idle":
                reading, alerts = self._watch.idle(arg, stage)
                self._last_idle_at = self._clock()
                if arg == "no_job" and self._job_open:
                    self._job_open = False  # the job ended: the memory file goes now
                    self._mark(force=True)
            elif kind == "missed":
                reading, alerts = self._watch.missed(arg)
            else:
                reading, alerts = self._watch.judged(arg)
            self._detail = detail if kind == "missed" else ""
            if jpeg is not None:
                self._prev_jpeg = jpeg
            if kind == "judged":
                self._take_judged_locked(reading, arg, jpeg, boxes, size, job)
            if gcode in _ACTIVE_STATES:
                self._history.append(self._history_row(reading, kind, arg, boxes, job))
            if before != "failing" and reading.state == "failing":
                self._mark(force=True)
            self._note_told_locked(alerts)
            payload = self._alert_payload_locked(reading, job)
        self._announce(alerts, payload)

    def _take_judged_locked(self, reading, score: float, jpeg: bytes, boxes: list, size: tuple, job) -> None:
        self._seq += 1
        self._last = {
            "state": reading.state, "lift": reading.lift, "print_lift": reading.print_lift,
            "frame_score": score, "boxes": boxes, "frame_width": size[0], "frame_height": size[1],
            "judged_at": datetime.now(timezone.utc).isoformat(), "job_name": _job_name(job), "run_id": self._run_id,
        }
        self._last_raw = (jpeg, boxes)
        self._picture = None
        self._frame_score = score
        self._judged_at = self._clock()
        self._mark()

    def _history_row(self, reading, kind: str, arg, boxes: Optional[list], job) -> dict:
        judged = kind == "judged"
        surest = max((b["confidence"] for b in boxes if b["on_bed"]), default=0.0) if judged else None
        return {
            "ts": time.time(), "state": reading.state, "reason": reading.reason, "lift": reading.lift,
            "print_lift": reading.print_lift, "frame_score": arg if judged else None, "surest": surest,
            "remaining_min": getattr(job, "remaining_minutes", None), "run_id": self._run_id,
        }

    def _start_watch_job_locked(self) -> None:
        """A new job: the watch starts over, the per-job picture and run state go, and the health file is rewritten."""
        self._watch.new_job()
        self._run_id = None
        self._name_waits = 0
        self._job_open = False
        self._history.clear()
        self._frame_score = None
        self._judged_at = None
        self._detail = ""
        self._prev_jpeg = None
        self._job_started = self._clock()
        self._write_health_locked()

    def _mark(self, force: bool = False) -> None:
        """The memory file has changed. force writes it at once rather than at its next due time."""
        self._memory_dirty = True
        self._force_memory = self._force_memory or force

    def _health_part_locked(self) -> dict:
        reading = self._watch.reading
        return {
            "state": reading.state, "reason": reading.reason, "lift": reading.lift,
            "frame_score": self._frame_score, "run_id": self._run_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "layer_stall_minutes": self._stall_locked(), "telemetry_age_s": self._telemetry_locked(),
        }

    def _write_health_locked(self) -> None:
        """Write the health file: the failure watch's part, whole. The lock is held."""
        _save_result(self.name, self._health_part_locked())
        reading = self._watch.reading
        self._health_at = self._clock()
        self._health_sig = (reading.state, reading.reason)

    def _health_maybe_locked(self, gcode: str) -> None:
        """Rewrite the health file when the state or reason changed, or when it is due while the print runs."""
        reading = self._watch.reading
        due = gcode in _ACTIVE_STATES and (self._health_at is None or self._clock() - self._health_at >= HEALTH_EVERY_S)
        if due or (reading.state, reading.reason) != self._health_sig:
            self._write_health_locked()

    def _flush(self, only_forced: bool = False) -> None:
        """Write the memory file when it is forced or due, then the boxed picture when it is of a newer frame.
        only_forced writes nothing unless a write was forced: an early call must not put a stale frame on disk."""
        now = self._clock()
        with self._lock:
            if only_forced and not self._force_memory:
                return
            if not self._memory_dirty or (not self._force_memory and now - self._memory_at < MEMORY_EVERY_S):
                return
            self._memory_dirty = False
            self._force_memory = False
            self._memory_at = now
            try:
                _write_atomic(_memory_path(self.name), json.dumps(self._memory_locked()).encode())
            except (TypeError, ValueError) as exc:
                log.warning("job_monitor[%s]: memory file not written: %s", self.name, type(exc).__name__)
            newer = self._seq != self._picture_seq
            raw, seq = self._last_raw, self._seq
        if newer and raw is not None:
            self._write_picture(raw, seq)

    def _write_picture(self, raw: tuple, seq: int) -> None:
        try:
            picture = failure_view.boxed_jpeg(raw[0], raw[1])
        except ValueError as exc:
            log.warning("job_monitor[%s]: watch picture not saved: %s", self.name, exc)
            picture = None
        with self._lock:
            self._picture_seq = seq
            if picture is not None and self._last_raw is raw:
                self._picture = picture
        if picture is not None:
            _write_atomic(_picture_path(self.name), picture)

    def _memory_locked(self) -> dict:
        mean, count = self._watch.camera
        return {"camera": {"mean": mean, "count": count}, "last": self._last,
                "run": self._run_record, "light_run": self._light_run, "told": self._told}

    def _note_told_locked(self, kinds: list[str]) -> None:
        """Keep on disk which bad news of this run has not been taken back, for a server that starts again.
        Before the run has its id there is nothing to keep it under: _settle_run reads it from Watch then."""
        for kind in kinds:
            if kind in _TOLD and self._run_id is not None:
                part, still = _TOLD[kind]
                self._told = {**self._told, part: still}
                self._mark(force=True)

    def _announce(self, kinds: list[str], payload: dict) -> None:
        """Raise each alert, in order, with the lock let go. An error is logged and stops nothing."""
        for kind in kinds:
            try:
                notifications.raise_alert(self.name, kind, _ALERT_SEVERITY[kind], payload)
            except Exception as exc:
                log.warning("job_monitor[%s]: %s not raised: %s", self.name, kind, type(exc).__name__)

    def _alert_payload_locked(self, reading, job) -> dict:
        """The payload of every failure-watch alert. Built with the lock held, so it is the job and the reading
        of the tick that raised the alert."""
        return {
            "run_id": self._run_id or "unsettled",
            "state": reading.state, "reason": reading.reason, "stage": reading.stage, "detail": self._detail,
            "lift": reading.lift, "print_lift": reading.print_lift, "frame_score": self._frame_score,
            "job_name": _job_name(job),
            "layer": getattr(job, "current_layer", None), "total_layers": getattr(job, "total_layers", None),
            "progress_pct": getattr(job, "print_percentage", None),
        }

    def _stale_locked(self, gcode: str, reading, now: float) -> bool:
        """The stale rule: a RUNNING print whose watch is watching or only resting, and has neither judged a picture
        nor been told to rest for STALE_AFTER_S. A healthy tick renews a rest, so a rest that grows old means the
        ticks hang. Lock held."""
        return (gcode == "RUNNING"
                and (reading.state in failure_watch.WATCHING or reading.reason in failure_watch.RESTING)
                and now - self._age_ref_locked() > STALE_AFTER_S)

    def take_stale(self) -> list[tuple[str, str, dict]]:
        """Call the watch stale when the stale rule holds. Returns its alerts as (kind, severity, payload) for the
        caller to queue; raises nothing itself."""
        with self._lock:
            gcode, job = _read_session(self.name)
            if not self._stale_locked(gcode, self._watch.reading, self._clock()):
                return []
            reading, kinds = self._watch.stale()
            self._note_told_locked(kinds)
            self._detail = ""
            self._history.append(self._history_row(reading, "stale", None, None, job))
            self._health_maybe_locked(gcode)
            payload = self._alert_payload_locked(reading, job)
        self._flush(only_forced=True)  # the ticks may be stuck, so no later tick can be trusted to write it
        return [(kind, _ALERT_SEVERITY[kind], payload) for kind in kinds]

    def _age_ref_locked(self) -> float:
        """The latest of the last judged frame, the job's start, the last idle input and the monitor's start."""
        return max(t for t in (self._judged_at, self._job_started, self._last_idle_at, self._started_at)
                   if t is not None)

    def watch_view(self) -> dict:
        """The failure watch's answer for this printer: the reading, the job context and the newest judged frame."""
        gcode, job = _read_session(self.name)
        now = self._clock()
        with self._lock:
            reading = self._watch.reading
            state, reason = reading.state, reading.reason
            if self._stale_locked(gcode, reading, now):
                state, reason = "not_watching", "stale"  # in this answer only: Watch is not told
            last = dict(self._last) if self._last is not None else None
            if last is not None:
                last["past"] = gcode not in _ACTIVE_STATES or last["run_id"] != self._run_id
            view = {
                "state": state, "reason": reason, "stage": reading.stage, "detail": self._detail,
                "judged": reading.judged, "lift": reading.lift, "print_lift": reading.print_lift,
                "misses": reading.misses, "frame_score": self._frame_score,
                "frame_age_s": None if self._judged_at is None else round(now - self._judged_at, 1),
                "run_id": self._run_id, "gcode_state": gcode, "job_name": _job_name(job),
                "layer": getattr(job, "current_layer", None), "total_layers": getattr(job, "total_layers", None),
                "progress_pct": getattr(job, "print_percentage", None),
                "remaining_min": getattr(job, "remaining_minutes", None),
            }
        view["layer_stall_minutes"] = self.layer_stall_minutes()
        view["telemetry_age_s"] = self.telemetry_age_s()
        view["last"] = last
        return view

    def watch_history(self) -> list[dict]:
        with self._lock:
            return list(self._history)

    def watch_picture(self) -> Optional[bytes]:
        """The last judged picture with its boxes drawn: kept until the next judged frame, drawn when asked for."""
        with self._lock:
            if self._picture is not None:
                return self._picture
            raw = self._last_raw
        if raw is None:
            return None
        try:
            picture = failure_view.boxed_jpeg(raw[0], raw[1])
        except ValueError as exc:
            log.warning("job_monitor[%s]: watch picture does not fit: %s", self.name, exc)
            return None
        with self._lock:
            if self._last_raw is raw:
                self._picture = picture
        return picture


def next_tick(start: float, now: float, period: float = WATCH_PERIOD_S) -> float:
    """The first start + n * period that lies after now."""
    return start + (math.floor((now - start) / period) + 1) * period


# ── Module-level singleton registry ───────────────────────────────────────────

_monitors: dict[str, _PrinterMonitor] = {}
_registry_lock = threading.Lock()


def register(printer_name: str) -> None:
    """Create and start a monitor for a printer (idempotent)."""
    with _registry_lock:
        if printer_name not in _monitors:
            m = _PrinterMonitor(printer_name)
            _monitors[printer_name] = m
            m.start()
            log.info("job_monitor: registered %s", printer_name)


def on_update(printer_name: str) -> None:
    """Forward a session_manager update event to the relevant monitor."""
    m = _monitors.get(printer_name)
    if m:
        m.on_update()


def layer_stall_minutes(printer_name: str) -> Optional[float]:
    """Minutes the printer's running print has stayed on one layer; None when unknown."""
    m = _monitors.get(printer_name)
    return m.layer_stall_minutes() if m else None


def get_watch(printer_name: str) -> Optional[dict]:
    """The failure watch's reading for a printer, or None for an unknown printer."""
    m = _monitors.get(printer_name)
    return m.watch_view() if m else None


def take_stale(printer_name: str) -> list[tuple[str, str, dict]]:
    """The alerts a stale failure watch raises now, as (kind, severity, payload); [] when none or unknown."""
    m = _monitors.get(printer_name)
    return m.take_stale() if m else []


def get_watch_history(printer_name: str) -> list[dict]:
    """The failure watch's history rows for a printer, newest last; [] for an unknown printer."""
    m = _monitors.get(printer_name)
    return m.watch_history() if m else []


def get_watch_picture(printer_name: str) -> Optional[bytes]:
    """The last judged picture of a printer with its boxes drawn, or None."""
    m = _monitors.get(printer_name)
    return m.watch_picture() if m else None


def stop_all() -> None:
    """Stop all monitors (called on server shutdown)."""
    with _registry_lock:
        for m in _monitors.values():
            m.stop()
        _monitors.clear()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _capture_one_frame(printer_name: str) -> Optional[bytes]:
    """Capture one JPEG frame using the correct protocol for this printer."""
    from session_manager import session_manager
    from tools.camera import _capture_jpeg

    printer = session_manager.get_printer(printer_name)
    if printer is None:
        log.debug("job_monitor[%s]: no printer session for frame capture", printer_name)
        return None
    return _capture_jpeg(printer)
