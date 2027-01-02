"""
camera/job_monitor.py — Background per-printer job health monitor.

Responsibilities:
  1. Detect job start: when gcode_state transitions into RUNNING/PAUSE from any
     state a job can start from (IDLE, FINISH, FAILED, SLICING, INIT, unset, or
     PREPARE, the state a print normally passes through before it reaches RUNNING;
     see _IDLE_STATES), or on MCP startup when a job is already active, reset the
     per-job state (cached and persisted result, confidence window, health
     history, timers, and the analyzer's diff reference frame) so the next loop
     tick runs at once. A change between RUNNING and PAUSE inside a job is not a
     job start. The first frame an analysis captures becomes the diff reference,
     so it is taken once the job is printing, not during preheating or leveling.
  2. Every 60 seconds while a job is active (RUNNING or PAUSE) and printing, run the
     full analyze() pipeline and cache the resulting result. While the job is in a
     preparation or maintenance stage (camera.job_analyzer.is_stage_gated) no camera
     work is done and an image-less "stage_gated" result is cached instead.
  3. Expose get_latest_result(printer_name) so /job_state can serve the cache
     instantly without triggering a live analysis on every browser poll.
  4. Run the failure watch beside the old engine (camera/failure_watch.py): one picture every 10 seconds
     while a job runs, judged by the detector and published by get_watch, get_watch_history and
     get_watch_picture.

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
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("bambu_mcp." + __name__)

import notifications
from camera import failure_view, failure_watch
from camera.status_helpers import build_active_filament

_PERSIST_DIR = Path.home() / ".bambu-mcp"


# Keys the failure watch writes into the health file. Its copy wins over the old engine's where both have one.
_NEW_PART_KEYS = frozenset({"state", "reason", "lift", "frame_score", "run_id", "timestamp",
                            "layer_stall_minutes", "telemetry_age_s"})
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


def _save_result(printer_name: str, result: dict) -> None:
    """The one writer of the health file. It stores the result without its image fields."""
    try:
        slim = {k: v for k, v in result.items() if not k.endswith("_png")}
        _write_atomic(_persist_path(printer_name), json.dumps(slim).encode())
    except Exception as e:
        log.debug("job_monitor: failed to persist result for %s: %s", printer_name, type(e).__name__)


def _load_result(printer_name: str) -> Optional[dict]:
    """The old engine's last result from disk. A file with no verdict counts as none, and the keys the
    failure watch writes are dropped from it."""
    try:
        p = _persist_path(printer_name)
        if p.exists():
            data = json.loads(p.read_text())
            if isinstance(data, dict) and "verdict" in data:
                return {k: v for k, v in data.items() if k not in _NEW_PART_KEYS}
    except Exception as e:
        log.debug("job_monitor: failed to load persisted result for %s: %s", printer_name, type(e).__name__)
    return None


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
    return {
        "camera": (camera["mean"], camera["count"]) if _has_keys(camera, ("mean", "count")) else None,
        "last": last if _has_keys(last, _LAST_KEYS) and isinstance(last["boxes"], list) else None,
        "run": run if _valid_run(run) else None,
        "light_run": light_run if isinstance(light_run, str) else None,
    }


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
        if not saved["minted"] and abs(start - saved["start"]) <= SAME_START_S:
            return saved
        if saved["minted"] and start <= saved["start"] + SAME_START_S:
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


# How often to run full analysis while a job is active (seconds).
ANALYZE_INTERVAL = 60
# How often to run the fast hot-pixel pre-check (seconds).
PRECHECK_INTERVAL = 10
# Hot-pixel threshold that triggers a forced full-analysis cycle.
PRECHECK_HOT_PCT_TRIGGER = 0.06  # ~Obico warning-grade; sourced from Obico threshold 0.08 minus margin

# Failure watch (the second engine): one picture every WATCH_PERIOD_S seconds while a job runs.
WATCH_PERIOD_S = 10.0
LIGHT_SETTLE_S = 6.0     # a chamber light that came on this recently may still be settling the picture
DARK_FLOOR = 16.0        # a picture whose mean grey is under this is too dark to judge
STALE_AFTER_S = 60.0     # while RUNNING, a watch that has judged nothing for this long reads as stale
HEALTH_EVERY_S = 50.0
MEMORY_EVERY_S = 60.0
HISTORY_ROWS = 360
NAME_WAIT_TICKS = 3      # ticks a job may go without a name before its run is called "unnamed"
SAME_START_S = 1.0       # two start times this close are the same job

# States considered "job active".
_ACTIVE_STATES = {"RUNNING", "PAUSE"}
# States a job starts from: a change from one of these (or from no state seen yet) into an active
# state is a new job, and on_update resets the per-job state. PREPARE is here because a print goes
# PREPARE -> RUNNING; PAUSE is not, so a resume inside a job never resets anything.
# Telemetry older than this cannot say whether the print still moves, so the stall count reads None.
TELEMETRY_STALE_S = 300.0

_IDLE_STATES = {"IDLE", "FINISH", "FAILED", "SLICING", "INIT", "", "PREPARE"}

# Stage gating: full camera analysis runs only while the job is printing. The stage is
# ActiveJobInfo.stage_id (the printer's stg_cur, kept on the job record, not on BambuState).
# camera.job_analyzer.is_stage_gated says which stages hold analysis back (bed leveling,
# preheating, filament change, calibration, pauses: every activity bpm's parseStage names) and
# parseStage supplies the name, so there is no second stage table here.
#
# A stored result reports "stage" as 255 while printing and as the activity code while gated: the
# HUD in camera/mjpeg_server.py shows STANDBY for any result whose stage is not 255, and
# api_server.py's no-result fallback uses the same convention. "stage_gated" carries the flag.
_STAGE_PRINTING = 255
_STAGE_PRINTING_NAME = "printing"

# Confidence accumulation: severity ordering for tie-breaking.
_VERDICT_SEVERITY: dict[str, int] = {"clean": 0, "warning": 1, "critical": 2}


# Severity of each failure-watch alert, as notifications.raise_alert takes it.
_ALERT_SEVERITY = {
    "failure_suspected": "high", "watch_lost": "high",
    "failure_cleared": "medium", "watch_restored": "medium",
    "watch_off": "low", "light_turned_on": "low",
}


def _stable_verdict(window: deque) -> Optional[str]:
    """Return the mode verdict from the window (min 3 samples); tie-break = more severe."""
    if len(window) < 3:
        return None
    counts = Counter(window)
    max_count = max(counts.values())
    # All verdicts tied at the max count — pick most severe.
    candidates = [v for v, c in counts.items() if c == max_count]
    return max(candidates, key=lambda v: _VERDICT_SEVERITY.get(v, 0))


def _fp_trend(history: list) -> str:
    """Characterise the direction of failure_probability over the rolling window."""
    if len(history) < 3:
        return "building"
    vals   = history
    recent = sum(vals[-2:]) / 2
    older  = sum(vals[:-2]) / max(len(vals) - 2, 1)
    if older < 0.005:
        return "stable"
    ratio = recent / older
    if ratio > 1.20:
        return "escalating"
    if ratio < 0.80:
        return "improving"
    return "stable"


class _PrinterMonitor:
    """Tracks one printer's job state and runs background analysis."""

    def __init__(self, name: str, clock=time.monotonic) -> None:
        self.name = name
        self._clock = clock  # the failure watch reads its ages on this clock only
        self._lock = threading.Lock()
        self._last_gcode_state: Optional[str] = None
        self._latest_result: Optional[dict] = _load_result(name)  # pre-load from disk
        self._last_analyze_time: float = 0.0
        self._last_gated_time: float = 0.0   # separate from _last_analyze_time: a gated result must not use up the analysis interval
        self._last_precheck_time: float = 0.0
        self._last_precheck_hot_pct: Optional[float] = None
        self._confidence_window: deque = deque(maxlen=5)
        self._health_history: deque = deque(maxlen=60)    # rolling health-history records
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Bumped by the job-start reset, under self._lock. An analysis remembers the generation it
        # started in and writes nothing once it has moved on (see _run_analyze).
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

    def get_latest_result(self) -> Optional[dict]:
        with self._lock:
            return self._latest_result

    def get_health_history(self) -> list:
        with self._lock:
            return list(self._health_history)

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

            # A new job started: drop everything the previous job left behind.
            if new_state in _ACTIVE_STATES and (prev_state is None or prev_state in _IDLE_STATES):
                from camera.job_analyzer import clear_reference
                log.info("job_monitor[%s]: job started (%s) — resetting per-job state", self.name, new_state)
                # Reset analyze timer so next loop tick triggers immediately.
                self._last_analyze_time = 0.0
                self._last_gated_time = 0.0
                # One critical section: bump the generation, drop the per-job accumulators, the cached
                # and persisted result of the previous job and its diff reference. An analysis of the
                # previous job that is still capturing or analysing (_run_analyze) checks the
                # generation under this same lock before every write, so it cannot land between these
                # steps or after them. The diff reference outlives a job by up to its 10 minute TTL;
                # without clearing it the new job's first analysis would diff against the previous
                # job's last frame. The first frame the next analysis captures becomes the new job's
                # reference.
                with self._lock:
                    self._job_generation += 1
                    self._confidence_window.clear()
                    self._health_history.clear()
                    self._latest_result = None
                    clear_reference(self.name)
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

        # On startup: if a job is already active, treat it as a fresh start.
        try:
            from session_manager import session_manager
            state = session_manager.get_state(self.name)
            if state and state.gcode_state in _ACTIVE_STATES:
                log.info("job_monitor[%s]: job already active at startup (%s) — capturing initial reference", self.name, state.gcode_state)
                self._last_gcode_state = state.gcode_state
                self._last_analyze_time = 0.0  # run immediately on first tick
                self._last_gated_time = 0.0
        except Exception as e:
            log.debug("job_monitor[%s]: startup state check error: %s", self.name, e)

        while not self._stop_event.is_set():
            start = self._clock()
            for step in (self._watch_tick, self._tick):
                try:
                    step()
                except Exception as e:
                    log.warning("job_monitor[%s]: tick error: %s", self.name, type(e).__name__)
            now = self._clock()
            self._pause(next_tick(start, now) - now)

    def _pause(self, seconds: float) -> None:
        """Wait the given seconds, or until stop() is called."""
        self._stop_event.wait(max(0.0, seconds))

    def _tick(self) -> None:
        from session_manager import session_manager
        from bpm.bambutools import parseStage
        from camera.job_analyzer import is_stage_gated
        with self._lock:
            generation = self._job_generation  # read before the state, so a reset after this is seen at the store
        state = session_manager.get_state(self.name)
        if state is None:
            return

        gcode_state = state.gcode_state or ""
        if gcode_state not in _ACTIVE_STATES:
            return  # nothing to do while idle

        now = time.monotonic()
        job = session_manager.get_job(self.name)
        stage = job.stage_id if job else _STAGE_PRINTING

        # --- Stage gating ---
        if is_stage_gated(stage):
            # Publish a gated result without running the camera pipeline. Gating leaves
            # _last_analyze_time alone, so the first analysis runs on the first tick after the
            # stage ends instead of up to ANALYZE_INTERVAL later.
            if now - self._last_gated_time >= ANALYZE_INTERVAL:
                self._last_gated_time = now
                self._store_gated_result(stage, parseStage(stage), generation)
            return

        # --- Fast pre-check (10s) ---
        precheck_triggered = False
        if now - self._last_precheck_time >= PRECHECK_INTERVAL:
            self._last_precheck_time = now
            precheck_triggered = self._run_precheck()

        # --- Full analysis (60s, or immediately on pre-check trigger) ---
        due_for_analysis = (now - self._last_analyze_time >= ANALYZE_INTERVAL)
        if due_for_analysis or precheck_triggered:
            self._last_analyze_time = now
            self._run_analyze(state)

    def _run_precheck(self) -> bool:
        """Lightweight hot-pixel scan.  Returns True if threshold exceeded (triggers full analysis)."""
        try:
            jpeg = _capture_one_frame(self.name)
            if not jpeg:
                return False
            import numpy as np
            from PIL import Image
            import io

            img  = Image.open(io.BytesIO(jpeg)).convert("RGB")
            arr  = np.array(img)
            h, w = arr.shape[:2]
            # Air zone: top 40% × inner 80%
            r0, r1 = 0, int(h * 0.40)
            c0, c1 = int(w * 0.10), int(w * 0.90)
            zone = arr[r0:r1, c0:c1]
            brightness = zone.mean(axis=2)
            hot_pct = float((brightness > 120).sum()) / brightness.size

            with self._lock:
                self._last_precheck_hot_pct = hot_pct

            triggered = hot_pct >= PRECHECK_HOT_PCT_TRIGGER
            if triggered:
                log.info("job_monitor[%s]: pre-check triggered (hot_pct=%.3f ≥ %.3f) — forcing full analysis",
                         self.name, hot_pct, PRECHECK_HOT_PCT_TRIGGER)
            return triggered
        except Exception as e:
            log.debug("job_monitor[%s]: pre-check error: %s", self.name, e)
            return False

    def _store_gated_result(self, stage: int, stage_name: str, generation: int) -> None:
        """Store a stage-gated result (no camera analysis performed) for the job of ``generation``."""
        from datetime import datetime, timezone
        from camera.job_analyzer import compute_decision_confidence
        try:
            from session_manager import session_manager
            state = session_manager.get_state(self.name)
            ctx = _build_context(self.name, state) if state else {}
        except Exception as exc:
            log.debug("printer context unavailable for a gated result: %s", type(exc).__name__)
            ctx = {}
        dc = compute_decision_confidence(0, True, ctx)
        result = {
            "stage":        stage,
            "stage_name":   stage_name,
            "stage_gated":  True,
            "verdict":      "clean",
            "anomaly_score": 0.0,
            "timestamp":    datetime.now(timezone.utc).isoformat(),
            "stable_verdict":      None,
            "success_probability": None,
            "decision_confidence": dc,
            "factor_contributions": None,
            "layer_stall_minutes": self.layer_stall_minutes(),
            "telemetry_age_s": self.telemetry_age_s(),
        }
        with self._lock:
            if generation != self._job_generation:
                log.info("job_monitor[%s]: a new job started during the gated result — dropping it", self.name)
                return
            self._latest_result = result
            self._write_health_locked()
        log.debug("job_monitor[%s]: stage-gated result stored (stage=%d %s)", self.name, stage, stage_name)

    def _run_analyze(self, state) -> None:
        """Capture a frame and run the full analysis pipeline."""
        from bpm.bambutools import parseStage
        from camera.job_analyzer import analyze as _analyze, store_reference, get_reference, is_stage_gated
        from session_manager import session_manager
        import base64
        from datetime import datetime, timezone

        printer_name = self.name
        # The job this analysis belongs to. The capture and the analysis below are slow, and the
        # next job's start (on_update) can reset the per-job state while they run; every write
        # further down re-checks the generation under self._lock and drops the result of a job that
        # is no longer current.
        with self._lock:
            generation = self._job_generation

        # Capture frame directly — no dependency on an active MJPEG stream.
        jpeg: Optional[bytes] = None
        try:
            jpeg = _capture_one_frame(printer_name)
        except Exception as e:
            log.warning("job_monitor[%s]: frame capture failed: %s", printer_name, e)
            return

        if not jpeg:
            log.debug("job_monitor[%s]: no frame available, skipping tick", printer_name)
            return

        # If no reference is stored yet for this printer, this IS the reference. Checked and stored
        # under the lock the reset clears the reference under: a frame captured for the previous job
        # must not become the new job's reference.
        with self._lock:
            if generation != self._job_generation:
                log.info("job_monitor[%s]: a new job started during the capture — dropping this analysis", printer_name)
                return
            ref_jpeg, ref_age = get_reference(printer_name)
            if ref_jpeg is None:
                log.info("job_monitor[%s]: storing initial reference frame", printer_name)
                store_reference(printer_name, jpeg)
                ref_jpeg, ref_age = get_reference(printer_name)

        # Build printer context (mirrors _serve_job_state / analyze_active_job).
        try:
            printer_context = _build_context(printer_name, state)
        except Exception as e:
            log.warning("job_monitor[%s]: context build failed: %s", printer_name, e)
            return

        # Fetch project thumbnail + layout for composite panels (mirrors analyze_active_job).
        project_thumbnail_uri: Optional[str] = None
        project_layout_uri: Optional[str] = None
        try:
            from session_manager import session_manager as _sm
            job = _sm.get_job(printer_name)
            if job and job.gcode_file:
                from tools.files import get_plate_thumbnail, get_plate_topview
                project_info = getattr(job, "project_info", None)
                plate_num = getattr(project_info, "plate_num", None) or getattr(job, "plate_num", 1) or 1
                file_path = (getattr(project_info, "id", None) or "").strip() or job.gcode_file
                if file_path.endswith(".3mf"):
                    thumb = get_plate_thumbnail(printer_name, file_path, plate_num=plate_num, quality="standard")
                    if "data_uri" in thumb:
                        project_thumbnail_uri = thumb["data_uri"]
                    topview = get_plate_topview(printer_name, file_path, plate_num=plate_num, quality="standard")
                    if "data_uri" in topview:
                        project_layout_uri = topview["data_uri"]
        except Exception as e:
            log.debug("job_monitor[%s]: could not fetch project info: %s", printer_name, e)

        try:
            with self._lock:
                _current_window_size = len(self._confidence_window)
                _steady_so_far = _stable_verdict(self._confidence_window)
            report = _analyze(jpeg, printer_context, reference_jpeg=ref_jpeg,
                              reference_age_s=ref_age, quality="auto",
                              window_size=_current_window_size,
                              stable_verdict=_steady_so_far,
                              project_thumbnail_uri=project_thumbnail_uri,
                              project_layout_uri=project_layout_uri)
        except Exception as e:
            log.warning("job_monitor[%s]: analyze failed: %s", printer_name, e)
            return

        # Confidence accumulation — deque(maxlen=5), stable after 3+ samples.
        with self._lock:
            if generation != self._job_generation:
                log.info("job_monitor[%s]: a new job started during the analysis — dropping its result", printer_name)
                return
            self._confidence_window.append(report.verdict)
            window_snapshot = list(self._confidence_window)
            precheck_hot_pct = self._last_precheck_hot_pct

        sv = _stable_verdict(window_snapshot)
        stage = printer_context["stage_id"]
        if is_stage_gated(stage):
            stage_name = parseStage(stage)
        else:
            stage, stage_name = _STAGE_PRINTING, _STAGE_PRINTING_NAME

        # Failure probability — Bayesian model, updated every analysis cycle.
        from camera.job_analyzer import compute_failure_probability, compute_decision_confidence
        factors: dict | None = None
        try:
            fp, factors = compute_failure_probability(
                report.score, report.thresh_warn, report.thresh_crit,
                printer_context, stable_verdict=sv,
            )
        except Exception as e:
            log.debug("job_monitor[%s]: failure_probability error: %s", printer_name, e)
            fp = None

        ph = round(1.0 - fp, 4) if fp is not None else None
        dc = compute_decision_confidence(len(window_snapshot), False, printer_context)

        with self._lock:
            if generation != self._job_generation:
                log.info("job_monitor[%s]: a new job started during the analysis — dropping its result", printer_name)
                return
            if fp is not None:
                self._health_history.append({
                    "ts":            time.time(),
                    "success_pct":   ph,
                    "confidence":    dc,
                    "hot_pct":       round(report.hot_pct, 4),
                    "strand_score":  round(report.strand_score, 4),
                    "diff_score":    round(report.diff_score, 4) if report.diff_score is not None else None,
                    "remaining_min": printer_context.get("remaining_minutes"),
                    "factors":       dict(factors) if factors else {},
                })
            fp_history_snapshot = [1.0 - r["success_pct"] for r in self._health_history
                                   if r.get("success_pct") is not None]

        fp_trend = _fp_trend(fp_history_snapshot)
        fp_peak  = max(fp_history_snapshot) if fp_history_snapshot else fp

        def _uri(b):
            return "data:image/png;base64," + base64.b64encode(b).decode() if b else None

        result = {
            # core scoring
            "verdict":        report.verdict,
            "anomaly_score":  round(report.score, 4),
            "hot_pct":        round(report.hot_pct, 4),
            "strand_score":   round(report.strand_score, 4),
            "diff_score":     round(report.diff_score, 4) if report.diff_score is not None else None,
            "reference_age_s": round(report.reference_age_s, 1) if report.reference_age_s is not None else None,
            "quality":        report.quality,
            # stage
            "stage":          stage,
            "stage_name":     stage_name,
            "stage_gated":    False,
            # primary health indicators (use these for agent decisions)
            "success_probability":   ph,
            "decision_confidence":   dc,
            "factor_contributions":  factors,
            # stable verdict and history
            "stable_verdict":            sv,
            "success_probability_trend": fp_trend,
            "success_probability_min":   round(1.0 - fp_peak, 4) if fp_peak is not None else None,
            # job context
            "layer":         printer_context.get("layer", 0),
            "total_layers":  printer_context.get("total_layers", 0),
            "progress_pct":  printer_context.get("progress_pct", 0),
            "layer_stall_minutes": self.layer_stall_minutes(),
            "telemetry_age_s": self.telemetry_age_s(),
            "timestamp":     datetime.now(timezone.utc).isoformat(),
            # image assets
            "job_state_composite_png": _uri(report.job_state_composite_png),
            "raw_png":                 _uri(report.raw_png),
            "annotated_png":           _uri(report.annotated_png),
            "factors_radar_png":       _uri(getattr(report, "factors_radar_png", None)),
            "health_panel_png":        _uri(report.health_panel_png),
            "project_thumbnail_png":   _uri(report.project_thumbnail_png),
            "project_layout_png":      _uri(report.project_layout_png),
        }

        # The check, the cached result and the persisted copy are one critical section: the reset
        # deletes the persisted file under this lock, so a stale copy cannot be written after it.
        with self._lock:
            if generation != self._job_generation:
                log.info("job_monitor[%s]: a new job started during the analysis — dropping its result", printer_name)
                return
            self._latest_result = result
            self._write_health_locked()

        log.info("job_monitor[%s]: analysis complete — verdict=%s stable=%s score=%.3f layer=%s/%s",
                 printer_name, report.verdict, sv or "building",
                 report.score, printer_context.get("layer", "?"), printer_context.get("total_layers", "?"))


    # ── Failure watch (the second engine) ─────────────────────────────────────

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
        from camera.job_analyzer import is_stage_gated
        from session_manager import session_manager

        gcode, job = _read_session(self.name)
        if gcode not in _ACTIVE_STATES:
            self._feed(generation, "idle", "no_job")
            return
        if gcode == "PAUSE":
            self._feed(generation, "idle", "paused")
            return
        if job is not None and is_stage_gated(job.stage_id):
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
        """Write the health file: the old engine's last result joined with the failure watch's part, which wins
        where both have a name. The lock is held."""
        _save_result(self.name, {**(self._latest_result or {}), **self._health_part_locked()})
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
                "run": self._run_record, "light_run": self._light_run}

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
        """The stale rule: a RUNNING print whose watch is watching or waiting for a job, and has judged nothing
        for STALE_AFTER_S. Lock held."""
        return (gcode == "RUNNING" and (reading.state in failure_watch.WATCHING or reading.reason == "waiting")
                and now - self._age_ref_locked() > STALE_AFTER_S)

    def take_stale(self) -> list[tuple[str, str, dict]]:
        """Call the watch stale when the stale rule holds. Returns its alerts as (kind, severity, payload) for the
        caller to queue; raises nothing itself."""
        with self._lock:
            gcode, job = _read_session(self.name)
            if not self._stale_locked(gcode, self._watch.reading, self._clock()):
                return []
            reading, kinds = self._watch.stale()
            self._detail = ""
            self._history.append(self._history_row(reading, "stale", None, None, job))
            self._health_maybe_locked(gcode)
            payload = self._alert_payload_locked(reading, job)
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


def get_latest_result(printer_name: str) -> Optional[dict]:
    """Return the most recent cached analysis result, or None if not yet available."""
    m = _monitors.get(printer_name)
    return m.get_latest_result() if m else None


def layer_stall_minutes(printer_name: str) -> Optional[float]:
    """Minutes the printer's running print has stayed on one layer; None when unknown."""
    m = _monitors.get(printer_name)
    return m.layer_stall_minutes() if m else None


def get_health_history(printer_name: str) -> list:
    """Return the rolling health-history records for a printer, newest last.

    Each record is a dict with keys: ts (epoch float), success_pct, confidence,
    hot_pct, strand_score, diff_score (may be None), remaining_min (may be None),
    factors (dict of factor_name → float contribution).
    Returns an empty list if the printer has no monitor or no records yet.
    """
    m = _monitors.get(printer_name)
    return m.get_health_history() if m else []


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


def _build_context(printer_name: str, state) -> dict:
    """Build the printer_context dict expected by job_analyzer.analyze()."""
    from session_manager import session_manager
    job    = session_manager.get_job(printer_name)
    config = session_manager.get_config(printer_name)

    climate = state.climate
    nozzles_list = [
        {"id": e.id, "temp": e.temp, "target": e.temp_target}
        for e in (state.extruders or [])
    ]
    nozzle        = nozzles_list[0]["temp"]   if nozzles_list else getattr(state, "active_nozzle_temp", 0)
    nozzle_target = nozzles_list[0]["target"] if nozzles_list else getattr(state, "active_nozzle_temp_target", 0)

    from tools.state import _active_hms
    hms_errors = [
        {"code": e.get("code", ""), "msg": e.get("msg", ""), "is_critical": True}
        for e in _active_hms(state.hms_errors or [])
    ]

    detectors = {}
    if config:
        detectors = {
            "spaghetti_detector":      {"enabled": getattr(config, "spaghetti_detector", False),
                                        "sensitivity": getattr(config, "spaghetti_detector_sensitivity", "medium")},
            "nozzleclumping_detector": {"enabled": getattr(config, "nozzleclumping_detector", False)},
            "airprinting_detector":    {"enabled": getattr(config, "airprinting_detector", False)},
        }

    active_ams_id = getattr(state, "active_ams_id", -1)
    ams_hum = 0
    if active_ams_id >= 0:
        au = next((u for u in (getattr(state, "ams_units", None) or [])
                   if u.ams_id == active_ams_id), None)
        if au:
            ams_hum = getattr(au, "humidity_index", 0)

    # Material-aware scoring context
    printer_obj = session_manager.get_printer(printer_name)
    _model = getattr(getattr(printer_obj, "config", None), "printer_model", None)
    try:
        from bpm.bambutools import getPrinterSeriesByModel
        _series = getPrinterSeriesByModel(_model).name if _model else "UNKNOWN"
    except Exception as exc:
        log.debug("printer series unknown: %s", type(exc).__name__)
        _series = "UNKNOWN"
    _active_nozzle = getattr(state, "active_nozzle", None)
    _speed_raw = getattr(printer_obj, "speed_level", 0) if printer_obj else 0
    _speed_name = getattr(_speed_raw, "name", str(_speed_raw)).upper()
    _caps = getattr(getattr(printer_obj, "config", None), "capabilities", None) if printer_obj else None
    _flow_type = getattr(getattr(_active_nozzle, "flow", None), "name", "STANDARD") if _active_nozzle else "STANDARD"

    # Active filament (mirrors tools/camera.py _build_status logic)
    active_filament = build_active_filament(state)

    return {
        "job_name":              (job.subtask_name or job.gcode_file or "") if job else "",
        "gcode_state":           state.gcode_state or "IDLE",
        "layer":                 job.current_layer    if job else 0,
        "total_layers":          job.total_layers     if job else 0,
        "progress_pct":          job.print_percentage if job else 0,
        "remaining_minutes":     job.remaining_minutes if job else 0,
        "nozzle_temp":           nozzle,
        "nozzle_target":         nozzle_target,
        "bed_temp":              climate.bed_temp        if climate else 0,
        "bed_target":            climate.bed_temp_target if climate else 0,
        "chamber_temp":          climate.chamber_temp    if climate else 0,
        "part_fan_pct":          climate.part_cooling_fan_speed_percent if climate else 0,
        "aux_fan_pct":           climate.aux_fan_speed_percent          if climate else 0,
        "exhaust_fan_pct":       climate.exhaust_fan_speed_percent      if climate else 0,
        "ams_humidity":          ams_hum,
        "hms_errors":            hms_errors,
        "detectors":             detectors,
        # Material-aware scoring context
        "active_filament":       active_filament,
        "stage_id":              getattr(job, "stage_id", 255) if job else 255,
        "printer_series":        _series,
        "nozzle_diameter_mm":    getattr(_active_nozzle, "diameter_mm", 0.4) if _active_nozzle else 0.4,
        "nozzle_flow_type":      _flow_type,
        "speed_level":           _speed_name,
        "is_chamber_light_on":   getattr(printer_obj, "light_state", False) if printer_obj else False,
        "is_chamber_door_open":  getattr(climate, "is_chamber_door_open", False) if climate else False,
        "is_chamber_lid_open":   getattr(climate, "is_chamber_lid_open", False) if climate else False,
        "has_chamber":           getattr(_caps, "has_chamber_temp", False) if _caps else False,
        "print_settings":        getattr(getattr(job, "project_info", None), "metadata", {}).get("slicer_settings", {}),
    }
