"""
camera/failure_watch.py — Print failure watch state for one printer.

A pure state machine: it reads no clock, file, network or environment. A monitor feeds it one
input per tick (a judged frame, a miss, an idle or stale report, or a new job) and acts on the
returned Reading and the alert names.
"""

from __future__ import annotations

import dataclasses
import logging
import math

log = logging.getLogger("bambu_mcp." + __name__)

WATCHING = frozenset({"starting", "clear", "suspect", "failing"})
IDLE_REASONS = frozenset({"no_job", "paused", "stage", "no_detector", "no_camera"})
RESTING = frozenset({"waiting", "no_job", "paused", "stage"})  # not watching for now, and no word of a loss is due
MISS_REASONS = frozenset({"no_picture", "too_dark", "same_picture", "detector_down", "light_off"})
START_FRAMES = 30
SHORT_SPAN = 12
PRINT_SPAN = 310
CAMERA_SPAN = 7200
CAMERA_MIN = 310
LOW = 0.38
HIGH = 0.78
RATIO = 3.8
MISS_LIMIT = 3
RUN_FRAMES = 6


@dataclasses.dataclass(frozen=True)
class Reading:
    state: str                # not_watching | starting | clear | suspect | failing
    reason: str               # "" while watching
    stage: str                # the stage name, only for reason "stage", else ""
    judged: int               # judged frames in this job
    lift: float | None        # short average minus the camera average in use; None before frame 1
    print_lift: float | None  # print average minus the camera average in use; None like lift
    misses: int


def _is_amount(value: object) -> bool:
    """A finite number of 0 or more. A bool is not a number, and an int too large for a float is not finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError as exc:
        log.debug("not a finite number: %s", type(exc).__name__)
        return False
    return math.isfinite(number) and number >= 0


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class Watch:
    """The failure watch of one printer: one job at a time, with the camera average kept across jobs."""

    def __init__(self, camera_mean: float = 0.0, camera_count: int = 0) -> None:
        if not (_is_amount(camera_mean) and _is_count(camera_count)):
            log.warning("camera average not restored: mean and count must be valid, starting both at 0")
            camera_mean, camera_count = 0.0, 0
        self._camera_mean = camera_mean
        self._camera_count = camera_count
        self._reset_job()
        self._reading = Reading("not_watching", "waiting", "", 0, None, None, 0)

    def _reset_job(self) -> None:
        self._short = 0.0
        self._print_mean = 0.0
        self._print_count = 0
        self._judged = 0
        self._misses = 0
        self._latch = False
        self._lost = False
        self._owed_back = False
        self._owed_clear = False
        self._off = False
        self._low_run = 0
        self._good_run = 0
        self._lift: float | None = None
        self._print_lift: float | None = None

    @property
    def reading(self) -> Reading:
        return self._reading

    @property
    def camera(self) -> tuple[float, int]:
        return self._camera_mean, self._camera_count

    @property
    def lost(self) -> bool:
        """True from a `watch_lost` until the `watch_restored` that takes it back, or a new job."""
        return self._lost

    def _show(self, state: str, reason: str = "", stage: str = "") -> Reading:
        self._reading = Reading(state, reason, stage, self._judged, self._lift, self._print_lift, self._misses)
        return self._reading

    def _end_runs(self) -> None:
        self._low_run = 0
        self._good_run = 0

    def new_job(self) -> tuple[Reading, list[str]]:
        self._reset_job()
        return self._show("not_watching", "waiting"), []

    def owe(self, lost: bool, failing: bool) -> None:
        """What was told about this same job before the watch started over, and never taken back. The good news that
        takes it back is then raised once, when it is true: `watch_restored` for lost, `failure_cleared` for failing."""
        self._owed_back, self._owed_clear = lost, failing

    def idle(self, reason: str, stage: str = "") -> tuple[Reading, list[str]]:
        if reason not in IDLE_REASONS:
            raise ValueError(f"idle reason {reason!r} is not one of {sorted(IDLE_REASONS)}")
        self._misses = 0
        if reason == "stage":
            return self._show("not_watching", reason, stage), []
        self._end_runs()
        alerts: list[str] = []
        if reason in ("no_detector", "no_camera") and not self._off:
            self._off = True
            alerts.append("watch_off")
        return self._show("not_watching", reason), alerts

    def missed(self, reason: str) -> tuple[Reading, list[str]]:
        if reason not in MISS_REASONS:
            raise ValueError(f"miss reason {reason!r} is not one of {sorted(MISS_REASONS)}")
        self._misses += 1
        self._end_runs()
        if self._misses < MISS_LIMIT:
            if self._reading.state in WATCHING:
                return self._show(self._reading.state), []
            return self._show("not_watching", "waiting"), []
        alerts = [] if self._lost else ["watch_lost"]
        self._lost = True
        return self._show("not_watching", reason), alerts

    def stale(self) -> tuple[Reading, list[str]]:
        self._end_runs()
        alerts = [] if self._lost else ["watch_lost"]
        self._lost = True
        return self._show("not_watching", "stale"), alerts

    def judged(self, score: float) -> tuple[Reading, list[str]]:
        if not _is_amount(score):
            raise ValueError(f"score must be a finite number of 0 or more, not {score!r}")
        camera_in_use = self._camera_mean if self._camera_count >= CAMERA_MIN else 0.0
        self._misses = 0
        self._good_run += 1
        self._judged += 1
        self._short += (score - self._short) * 2 / (SHORT_SPAN + 1)
        self._print_count += 1
        self._print_mean += (score - self._print_mean) / min(PRINT_SPAN, self._print_count)
        self._lift = self._short - camera_in_use
        self._print_lift = self._print_mean - camera_in_use
        alerts: list[str] = []
        if (self._lost or self._owed_back) and self._good_run == RUN_FRAMES:
            alerts.append("watch_restored")
            self._lost = self._owed_back = False
        if self._judged < START_FRAMES:
            state = "starting"
        else:
            state = self._trend(self._lift, self._print_lift, alerts)
        if state in ("clear", "suspect"):
            self._camera_count += 1
            self._camera_mean += (score - self._camera_mean) / min(CAMERA_SPAN, self._camera_count)
        return self._show(state), alerts

    def _trend(self, lift: float, print_lift: float, alerts: list[str]) -> str:
        if lift > HIGH or (LOW <= lift <= HIGH and lift > RATIO * print_lift):
            verdict = "failing"
        elif lift < LOW:
            verdict = "clear"
        else:
            verdict = "suspect"
        if not self._latch and verdict == "failing":
            self._latch = True
            self._low_run = 0  # a debt may have counted low frames before it
            alerts.append("failure_suspected")
            return verdict
        if not self._latch and not self._owed_clear:
            return verdict
        self._low_run = self._low_run + 1 if lift < LOW else 0
        if self._low_run < RUN_FRAMES:
            return "failing" if self._latch else verdict
        self._latch = self._owed_clear = False
        self._low_run = 0
        alerts.append("failure_cleared")
        return "clear"
