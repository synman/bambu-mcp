"""Tests for camera/failure_watch.py: public surface, the brief's numbers, and a model-based fuzz.

Run: run_tests.py test_failure_watch.py
"""

import dataclasses
import logging
import math
import random
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import camera.failure_watch as fw  # noqa: E402
from camera.failure_watch import Reading, Watch  # noqa: E402

log = logging.getLogger("bambu_mcp." + __name__)

ALL_STATES = frozenset({"not_watching", "starting", "clear", "suspect", "failing"})
ALL_REASONS = fw.IDLE_REASONS | fw.MISS_REASONS | {"waiting", "stale", ""}
ALL_ALERTS = frozenset({"failure_suspected", "failure_cleared", "watch_lost", "watch_restored", "watch_off"})
WATCH_STATES = frozenset({"starting", "clear", "suspect", "failing"})
SCORES = (0, 0.05, 0.3, 0.5, 0.9, 1.5)
STAGES = ("printing", "cooling", "heating")
SEEDS = 300
INPUTS = 400


def _feed(watch, scores):
    """Judge each score in order and return every alert raised, in order."""
    alerts = []
    for score in scores:
        alerts += watch.judged(score)[1]
    return alerts


def _until(watch, score, done):
    """Judge ``score`` until the latest reading satisfies ``done``; return the alerts on the way."""
    alerts = []
    for _ in range(2000):
        if done(watch.reading):
            return alerts
        alerts += watch.judged(score)[1]
    raise AssertionError("the condition was never reached")


def _latched():
    """A new job whose latch is set: 30 judged frames at 1.5 give failing at the 30th."""
    watch = Watch()
    assert _feed(watch, [1.5] * 30) == ["failure_suspected"]
    assert watch.reading.state == "failing"
    return watch


def _watch_with_lift(history, target):
    """A watch whose lift after ``history`` is exactly ``target``: the camera mean is nudged by ulps."""
    base = Watch()
    _feed(base, history)
    camera_mean = base.reading.lift - target  # with no camera in use the lift is the short average
    for _ in range(400):
        watch = Watch(camera_mean, 310)
        _feed(watch, history)
        if watch.reading.lift == target:
            return watch
        toward = math.inf if watch.reading.lift > target else -math.inf
        camera_mean = math.nextafter(camera_mean, toward)
    raise AssertionError(f"no camera mean gives a lift of exactly {target}")


def _raises_value_error(call):
    try:
        call()
    except ValueError as exc:
        log.debug("refused: %s", exc)
        return True
    return False


def test_the_limits_and_sets_are_the_brief_numbers():
    assert (fw.START_FRAMES, fw.SHORT_SPAN, fw.PRINT_SPAN, fw.CAMERA_SPAN, fw.CAMERA_MIN) == (30, 12, 310, 7200, 310)
    assert (fw.LOW, fw.HIGH, fw.RATIO, fw.MISS_LIMIT, fw.RUN_FRAMES) == (0.38, 0.78, 3.8, 3, 6)
    assert fw.WATCHING == {"starting", "clear", "suspect", "failing"}
    assert fw.IDLE_REASONS == {"no_job", "paused", "stage", "no_detector", "no_camera"}
    assert fw.MISS_REASONS == {"no_picture", "too_dark", "same_picture", "detector_down", "light_off"}


def test_reading_is_frozen_and_has_the_public_fields():
    names = tuple(field.name for field in dataclasses.fields(Reading))
    assert names == ("state", "reason", "stage", "judged", "lift", "print_lift", "misses")
    refused = False
    try:
        Watch().reading.state = "clear"
    except dataclasses.FrozenInstanceError:
        refused = True
    assert refused


def test_a_bad_camera_start_logs_a_warning_and_a_good_one_does_not():
    with mock.patch.object(fw.log, "warning") as warn:
        assert Watch(-1.0, 5).camera == (0.0, 0)
        assert warn.call_count == 1
        Watch(0.5, 400)
        assert warn.call_count == 1


def test_camera_span_at_work_from_a_count_above_7200():
    watch = Watch(0.5, 7300)
    _feed(watch, [0.5] * 29)
    reading, _ = watch.judged(1.0)
    assert reading.state == "clear"  # lift 0.0736 under LOW, so the frame feeds the camera average
    mean, count = watch.camera
    assert count == 7301
    assert math.isclose(mean, 0.5 + (1.0 - 0.5) / 7200, rel_tol=1e-12)


def test_new_job_resets_the_job_and_keeps_the_camera():
    watch = Watch(0.5, 400)
    _feed(watch, [1.5] * 30)
    watch.idle("no_detector")
    reading, alerts = watch.new_job()
    assert reading == Reading("not_watching", "waiting", "", 0, None, None, 0)
    assert alerts == [] and watch.camera == (0.5, 400)
    assert watch.idle("no_camera")[1] == ["watch_off"]


def test_idle_no_job_and_paused_reset_misses_and_leave_not_watching():
    watch = Watch()
    watch.missed("no_picture")
    for reason in ("no_job", "paused"):
        reading, alerts = watch.idle(reason)
        assert (reading.state, reading.reason, reading.misses, alerts) == ("not_watching", reason, 0, [])


def test_idle_stage_keeps_the_name_only_for_the_stage_reason():
    watch = Watch()
    reading, alerts = watch.idle("stage", "printing")
    assert (reading.state, reading.reason, reading.stage, alerts) == ("not_watching", "stage", "printing", [])
    assert watch.idle("paused", "printing")[0].stage == ""


def test_idle_no_detector_and_no_camera_raise_watch_off_once_per_job():
    watch = Watch()
    reading, alerts = watch.idle("no_detector")
    assert alerts == ["watch_off"] and reading.reason == "no_detector"
    reading, alerts = watch.idle("no_camera")
    assert alerts == [] and reading.reason == "no_camera"
    watch.new_job()
    assert watch.idle("no_camera")[1] == ["watch_off"]


def test_missed_one_or_two_keeps_a_watching_state_and_the_third_is_lost():
    watch = Watch()
    _feed(watch, [0.5] * 30)
    assert watch.reading.state == "suspect"
    for expected_misses in (1, 2):
        reading, alerts = watch.missed("too_dark")
        assert (reading.state, reading.reason, reading.misses, alerts) == ("suspect", "", expected_misses, [])
    reading, alerts = watch.missed("same_picture")
    assert (reading.state, reading.reason, reading.misses, alerts) == ("not_watching", "same_picture", 3, ["watch_lost"])
    reading, alerts = watch.missed("light_off")
    assert (reading.reason, reading.misses, alerts) == ("light_off", 4, [])


def test_missed_from_not_watching_is_waiting():
    reading, alerts = Watch().missed("no_picture")
    assert (reading.state, reading.reason, reading.misses, alerts) == ("not_watching", "waiting", 1, [])


def test_stale_sets_lost_with_reason_stale_and_alerts_once_and_keeps_misses():
    watch = Watch()
    watch.missed("no_picture")
    reading, alerts = watch.stale()
    assert (reading.state, reading.reason, reading.misses, alerts) == ("not_watching", "stale", 1, ["watch_lost"])
    assert watch.stale()[1] == []


def test_judged_under_30_is_starting_and_restores_a_lost_watch_on_the_sixth_good_frame():
    watch = Watch()
    reading, alerts = watch.judged(0.5)
    assert (reading.state, reading.judged, alerts) == ("starting", 1, [])
    watch.stale()
    assert _feed(watch, [0.5] * 5) == []
    assert _feed(watch, [0.5]) == ["watch_restored"]
    assert _feed(watch, [0.5]) == []


def test_judged_29_is_starting_and_the_30th_gets_a_verdict():
    watch = Watch()
    _feed(watch, [0.5] * 29)
    assert watch.reading.state == "starting"
    assert watch.judged(0.5)[0].state == "suspect"


def _steady_lift(score):
    """The lift after 30 frames at one steady score, with no camera in use."""
    watch = Watch()
    _feed(watch, [score] * 30)
    return watch.reading.lift


def _steady_history(target):
    """30 frames at one score whose short average is just above ``target``: the camera mean stays small."""
    return [target * 1.001 / _steady_lift(1.0)] * 30


def test_trend_edges_are_exact_at_low_and_high():
    assert _watch_with_lift(_steady_history(fw.HIGH), fw.HIGH).reading.state == "suspect"  # not over HIGH
    over = math.nextafter(fw.HIGH, math.inf)
    assert _watch_with_lift(_steady_history(over), over).reading.state == "failing"
    assert _watch_with_lift(_steady_history(fw.LOW), fw.LOW).reading.state == "suspect"  # not under LOW
    under = math.nextafter(fw.LOW, -math.inf)
    assert _watch_with_lift(_steady_history(under), under).reading.state == "clear"


def test_the_low_and_high_ends_of_the_band_are_inside_it():
    # lift exactly at each end, with the ratio clause true: both ends in, so failing
    for target in (fw.LOW, fw.HIGH):
        history = [0.0] * 29 + [13 * target * 1.001 / 2]  # short average just above target, print average small
        assert _watch_with_lift(history, target).reading.state == "failing"


def test_trend_ratio_line_is_strict_at_exact_equality():
    history = [0.0] * 25 + [1.0] * 5
    original = fw.RATIO
    try:
        plift = _watch_with_lift(history, 0.5).reading.print_lift
        fw.RATIO = 0.5 / plift
        for _ in range(400):
            if fw.RATIO * plift == 0.5:
                break
            fw.RATIO = math.nextafter(fw.RATIO, math.inf if fw.RATIO * plift < 0.5 else -math.inf)
        assert fw.RATIO * plift == 0.5
        assert _watch_with_lift(history, 0.5).reading.state == "suspect"  # lift == RATIO * print_lift: not over
        for _ in range(400):
            if fw.RATIO * plift < 0.5:
                break
            fw.RATIO = math.nextafter(fw.RATIO, -math.inf)
        assert fw.RATIO * plift < 0.5
        assert _watch_with_lift(history, 0.5).reading.state == "failing"
    finally:
        fw.RATIO = original


def test_latch_released_on_sixth_low_frame_and_a_high_lift_resets_the_run():
    watch = _latched()
    assert _until(watch, 0.5, lambda r: r.lift <= fw.HIGH) == []
    assert fw.LOW <= watch.reading.lift <= fw.HIGH and watch.reading.state == "failing"
    assert _until(watch, 0.0, lambda r: r.lift < fw.LOW) == []
    assert _feed(watch, [0.0] * 2) == []
    assert watch.judged(1.5)[0].lift >= fw.LOW
    assert _until(watch, 0.0, lambda r: r.lift < fw.LOW) == []
    assert _feed(watch, [0.0] * 4) == [] and watch.reading.state == "failing"
    reading, alerts = watch.judged(0.0)
    assert alerts == ["failure_cleared"] and reading.state == "clear"


def test_a_frame_exactly_at_low_is_not_a_low_frame():
    # latched at the 30th; the zeros bring the lift down to just above LOW; the frame at 46 is exactly LOW
    watch = _watch_with_lift([5.0] * 30 + [0.0] * 15 + [0.25], fw.LOW)
    assert watch.reading.state == "failing"  # lift == LOW is not under LOW
    assert _feed(watch, [0.0] * 5) == [] and watch.reading.state == "failing"
    assert watch.judged(0.0)[1] == ["failure_cleared"]


def _three_low_frames():
    watch = _latched()
    _until(watch, 0.0, lambda r: r.lift < fw.LOW)
    assert _feed(watch, [0.0] * 2) == []
    return watch


def test_a_pause_resets_the_low_run():
    watch = _three_low_frames()
    watch.idle("paused")
    assert _feed(watch, [0.0] * 3) == []
    assert watch.reading.state == "failing"


def test_a_stage_keeps_the_low_run():
    watch = _three_low_frames()
    watch.idle("stage", "cooling")
    assert _feed(watch, [0.0] * 3) == ["failure_cleared"]
    assert watch.reading.state == "clear"


def test_a_latch_through_a_pause_raises_no_second_failure_suspected():
    watch = _latched()
    watch.idle("paused")
    reading, alerts = watch.judged(1.5)
    assert alerts == [] and reading.state == "failing"


def test_lost_watch_five_good_one_miss_five_good_is_not_restored():
    watch = Watch()
    watch.stale()
    assert _feed(watch, [0.5] * 5) == []
    watch.missed("no_picture")
    assert _feed(watch, [0.5] * 5) == []
    assert _feed(watch, [0.5]) == ["watch_restored"]


def test_lost_watch_three_good_stage_three_good_is_restored_on_the_sixth():
    watch = Watch()
    watch.stale()
    assert _feed(watch, [0.5] * 3) == []
    watch.idle("stage", "printing")
    assert _feed(watch, [0.5] * 2) == []
    assert _feed(watch, [0.5]) == ["watch_restored"]


def test_a_resume_after_a_pause_never_shows_the_old_clear_before_a_judged_frame():
    watch = Watch()
    _feed(watch, [0.0] * 40)
    assert watch.reading.state == "clear"
    watch.idle("paused")
    assert watch.reading.state == "not_watching"
    reading, _ = watch.judged(0.0)
    assert (reading.state, reading.judged) == ("clear", 41)


def test_every_value_error_leaves_reading_and_camera_as_they_were():
    watch = Watch(0.4, 400)
    _feed(watch, [0.5] * 30)
    before = (watch.reading, watch.camera)
    bad_calls = (lambda: watch.idle("bogus"), lambda: watch.missed("bogus"), lambda: watch.missed("paused"),
                 lambda: watch.judged(-0.1), lambda: watch.judged(math.nan), lambda: watch.judged(math.inf),
                 lambda: watch.judged(True), lambda: watch.judged("0.5"), lambda: watch.judged(None),
                 lambda: watch.judged(10**400))
    for call in bad_calls:
        assert _raises_value_error(call)
        assert (watch.reading, watch.camera) == before


def test_bad_camera_start_starts_both_at_zero():
    for mean, count in ((-0.1, 5), (math.nan, 5), (True, 5), (0.5, True), (0.5, -1), (0.5, 1.5), (10**400, 5)):
        assert Watch(mean, count).camera == (0.0, 0)
    assert Watch(0.5, 400).camera == (0.5, 400)


def test_averages_by_hand():
    watch = Watch()
    _feed(watch, [0.5, 1.0])
    reading = watch.reading
    assert reading.judged == 2 and reading.state == "starting"
    # short: 1/13 after 0.5, then 1/13 + (1 - 1/13) * 2/13 = 37/169
    assert math.isclose(reading.lift, 37 / 169, rel_tol=1e-12)
    # print: 0.5 after 0.5, then 0.5 + (1 - 0.5) / 2 = 0.75
    assert math.isclose(reading.print_lift, 0.75, rel_tol=1e-12)


def test_camera_average_is_fed_only_by_clear_and_suspect_frames():
    watch = Watch()
    _feed(watch, [0.5] * 29)
    assert watch.camera == (0.0, 0)
    watch.judged(0.5)
    assert watch.camera == (0.5, 1)
    failing = Watch()
    _feed(failing, [1.5] * 30)
    assert failing.reading.state == "failing" and failing.camera == (0.0, 0)


def test_the_camera_average_is_used_from_310_frames_not_309():
    below = Watch(0.5, 309)
    below.judged(1.0)
    assert math.isclose(below.reading.lift, 2 / 13, rel_tol=1e-12)
    at = Watch(0.5, 310)
    at.judged(1.0)
    assert math.isclose(at.reading.lift, 2 / 13 - 0.5, rel_tol=1e-12)


def test_new_printer_40_at_zero_then_600_at_1_5_raises_suspected_once_and_never_clears():
    watch = Watch()
    alerts = _feed(watch, [0.0] * 40 + [1.5] * 600)
    assert alerts == ["failure_suspected"]
    assert watch.reading.state == "failing"


def test_new_printer_at_1_5_from_its_first_frame_raises_suspected_at_the_30th():
    watch = Watch()
    events = []
    for index in range(1, 601):
        events += [(index, alert) for alert in watch.judged(1.5)[1]]
    assert events == [(30, "failure_suspected")]


def test_new_printer_steady_at_0_6_for_2000_frames_raises_nothing():
    watch = Watch()
    states, alerts = [], []
    for _ in range(2000):
        reading, raised = watch.judged(0.6)
        states.append(reading.state)
        alerts += raised
    assert alerts == []
    assert states[29] == "suspect" and states[-1] == "clear"


def test_known_limit_new_printer_20_at_zero_then_600_at_0_6_raises_no_alert():
    watch = Watch()
    assert _feed(watch, [0.0] * 20 + [0.6] * 600) == []


class _Model:
    """The state table of the brief, written again from its rows, with its own literal numbers."""

    def __init__(self, camera_mean, camera_count):
        self.camera_mean, self.camera_count = camera_mean, camera_count
        self.new_job()

    def reading(self):
        return (self.state, self.reason, self.stage, self.n, self.lift, self.print_lift, self.misses)

    def new_job(self):
        self.short, self.print_mean, self.print_count, self.n = 0.0, 0.0, 0, 0
        self.misses, self.low, self.good = 0, 0, 0
        self.latch = self.lost = self.off = False
        self.owed_back = self.owed_clear = False
        self.lift = self.print_lift = None
        self.state, self.reason, self.stage = "not_watching", "waiting", ""
        return []

    def idle(self, reason, stage):
        self.misses = 0
        if reason == "stage":
            self.state, self.reason, self.stage = "not_watching", "stage", stage
            return []
        self.low = self.good = 0
        self.state, self.reason, self.stage = "not_watching", reason, ""
        if reason in ("no_detector", "no_camera") and not self.off:
            self.off = True
            return ["watch_off"]
        return []

    def missed(self, reason):
        self.misses += 1
        self.low = self.good = 0
        if self.misses <= 2:
            if self.state not in WATCH_STATES:
                self.state, self.reason = "not_watching", "waiting"
            self.stage = ""
            return []
        alerts = [] if self.lost else ["watch_lost"]
        self.lost = True
        self.state, self.reason, self.stage = "not_watching", reason, ""
        return alerts

    def stale(self):
        self.low = self.good = 0
        alerts = [] if self.lost else ["watch_lost"]
        self.lost = True
        self.state, self.reason, self.stage = "not_watching", "stale", ""
        return alerts

    def judged(self, score):
        camera_in_use = self.camera_mean if self.camera_count >= 310 else 0.0
        self.misses = 0
        self.good += 1
        self.n += 1
        self.short += (score - self.short) * 2 / 13
        self.print_count += 1
        self.print_mean += (score - self.print_mean) / min(310, self.print_count)
        self.lift = self.short - camera_in_use
        self.print_lift = self.print_mean - camera_in_use
        alerts = []
        if (self.lost or self.owed_back) and self.good == 6:
            alerts.append("watch_restored")
            self.lost = self.owed_back = False
        if self.n < 30:
            state = "starting"
        elif self.latch:
            self.low = self.low + 1 if self.lift < 0.38 else 0
            if self.low == 6:
                self.latch, self.low = False, 0
                alerts.append("failure_cleared")
                state = "clear"
            else:
                state = "failing"
        elif self.lift > 0.78 or (0.38 <= self.lift <= 0.78 and self.lift > 3.8 * self.print_lift):
            state = "failing"
            self.latch, self.low, self.owed_clear = True, 0, False
            alerts.append("failure_suspected")
        elif self.lift < 0.38:
            state = "clear"
        else:
            state = "suspect"
        if self.owed_clear and self.n >= 30:
            self.low = self.low + 1 if self.lift < 0.38 else 0
            if self.low == 6:
                self.owed_clear, self.low = False, 0
                alerts.append("failure_cleared")
        if state in ("clear", "suspect"):
            self.camera_count += 1
            self.camera_mean += (score - self.camera_mean) / min(7200, self.camera_count)
        self.state, self.reason, self.stage = state, "", ""
        return alerts


def _close(a, b):
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)


def _next_input(rng, run):
    """Return one random input. ``run`` holds the score in progress and its frames left."""
    roll = rng.random()
    if roll < 0.80:
        if run[1] == 0:
            run[0], run[1] = rng.choice(SCORES), rng.randint(1, 12)
        run[1] -= 1
        return ("judged", run[0])
    if roll < 0.90:
        return ("missed", rng.choice(sorted(fw.MISS_REASONS)))
    if roll < 0.97:
        reason = rng.choice(sorted(fw.IDLE_REASONS))
        return ("idle", reason, rng.choice(STAGES) if reason == "stage" else "")
    if roll < 0.99:
        return ("stale",)
    return ("new_job",)


def _run_seed(seed, seen):
    rng = random.Random(seed)
    camera_mean = rng.choice([0.0, 0.2, 0.5, 0.9, rng.uniform(0.0, 1.5)])
    camera_count = rng.choice([0, 5, 309, 310, 400, rng.randint(0, 1000)])
    watch, model, run = Watch(camera_mean, camera_count), _Model(camera_mean, camera_count), [0.0, 0]
    latch_open = lost_open = owed_back = owed_clear = False
    off_count = 0
    for _ in range(INPUTS):
        kind = _next_input(rng, run)
        camera_before = watch.camera
        if kind[0] == "judged":
            got, want_alerts = watch.judged(kind[1]), model.judged(kind[1])
        elif kind[0] == "missed":
            got, want_alerts = watch.missed(kind[1]), model.missed(kind[1])
        elif kind[0] == "idle":
            got, want_alerts = watch.idle(kind[1], kind[2]), model.idle(kind[1], kind[2])
        elif kind[0] == "stale":
            got, want_alerts = watch.stale(), model.stale()
        else:
            got, want_alerts = watch.new_job(), model.new_job()
            latch_open = lost_open = owed_back = owed_clear = False
            off_count = 0
            if rng.random() < 0.5:  # the same job after a restart: what was told of it is owed
                owed_back, owed_clear = rng.random() < 0.5, rng.random() < 0.5
                watch.owe(owed_back, owed_clear)
                model.owed_back, model.owed_clear = owed_back, owed_clear
        reading, alerts = got
        assert alerts == want_alerts, (kind, alerts, want_alerts)
        want = model.reading()
        assert (reading.state, reading.reason, reading.stage, reading.judged, reading.misses) == (
            want[0], want[1], want[2], want[3], want[6]), (kind, reading, want)
        assert _close(reading.lift, want[4]) and _close(reading.print_lift, want[5]), (kind, reading, want)
        assert watch.camera[1] == model.camera_count and _close(watch.camera[0], model.camera_mean)

        if reading.state in WATCH_STATES:
            assert kind[0] == "judged" or (kind[0] == "missed" and reading.misses <= 2), kind
        if kind[0] in ("idle", "stale") or (kind[0] == "missed" and reading.misses >= 3):
            assert reading.state == "not_watching", (kind, reading)
        for alert in alerts:
            seen["alerts"].add(alert)
            if alert == "failure_suspected":
                assert not latch_open, "two failure_suspected with no failure_cleared between"
                latch_open, owed_clear = True, False
            elif alert == "failure_cleared":
                assert latch_open or owed_clear
                seen["owed"].update({"clear"} if owed_clear else ())
                latch_open = owed_clear = False
            elif alert == "watch_lost":
                assert not lost_open, "two watch_lost with no watch_restored between"
                lost_open = True
            elif alert == "watch_restored":
                assert lost_open or owed_back
                seen["owed"].update({"back"} if owed_back and not lost_open else ())
                lost_open = owed_back = False
            elif alert == "watch_off":
                off_count += 1
                assert off_count <= 1, "watch_off more than once in one job"
        assert watch.camera[1] >= camera_before[1], "the camera count fell"
        if watch.camera != camera_before:
            assert kind[0] == "judged" and reading.state in ("clear", "suspect"), (kind, reading)
        seen["states"].add(reading.state)
        seen["reasons"].add(reading.reason)


def test_fuzz_keeps_the_invariants():
    seen = {"states": set(), "reasons": set(), "alerts": set(), "owed": set()}
    failing = []
    for seed in range(SEEDS):
        try:
            _run_seed(seed, seen)
        except AssertionError as exc:
            log.error("fuzz seed %s failed: %s", seed, exc)
            failing.append(seed)
    assert failing == [], f"failing seeds: {failing[:10]}"
    assert seen["states"] == ALL_STATES
    assert seen["reasons"] == ALL_REASONS
    assert seen["alerts"] == ALL_ALERTS
    assert seen["owed"] == {"back", "clear"}, "the fuzz never took back what was told before a restart"


def test_a_new_job_clears_the_short_average():
    watch = Watch()
    _feed(watch, [1.5] * 10)
    watch.new_job()
    assert watch.judged(0.0)[0].lift == 0.0


def test_a_new_job_clears_the_print_average():
    # 0.03 + (0.01 - 0.03) is not 0.01, so the first frame reads back as judged only from a cleared mean
    watch = Watch()
    _feed(watch, [0.03] * 10)
    watch.new_job()
    assert watch.judged(0.01)[0].print_lift == 0.01


def test_a_new_job_clears_the_print_count():
    watch = Watch()
    _feed(watch, [1.0] * 10)
    watch.new_job()
    assert watch.judged(1.0)[0].print_lift == 1.0


def test_a_new_job_clears_the_judged_count():
    watch = Watch()
    _feed(watch, [0.0] * 5)
    reading, _ = watch.new_job()
    assert reading.judged == 0
    assert watch.judged(0.0)[0].judged == 1


def test_a_new_job_clears_the_misses():
    watch = Watch()
    watch.missed("no_picture")
    watch.missed("no_picture")
    reading, _ = watch.new_job()
    assert reading.misses == 0
    reading, alerts = watch.missed("no_picture")
    assert reading.misses == 1 and alerts == []


def test_a_new_job_clears_the_latch():
    watch = _latched()
    watch.new_job()
    assert _feed(watch, [0.0] * 30) == []
    assert watch.reading.state == "clear"


def test_a_new_job_clears_the_lost_flag():
    watch = Watch()
    watch.stale()
    watch.new_job()
    assert _feed(watch, [0.5] * 6) == []


def test_a_new_job_clears_the_off_flag():
    watch = Watch()
    watch.idle("no_detector")
    watch.new_job()
    assert watch.idle("no_camera")[1] == ["watch_off"]


def test_a_new_job_clears_the_lift_and_the_print_lift():
    watch = Watch()
    _feed(watch, [0.5] * 30)
    reading, _ = watch.new_job()
    assert reading.lift is None and reading.print_lift is None


def test_a_new_job_clears_the_low_run():
    # job one ends with a low run of 3 under its latch; job two latches by the ratio rule at lift 0.3846,
    # so its very next frame is low and would release at once if the carried run survived
    watch = _latched()
    _until(watch, 0.0, lambda r: r.lift < fw.LOW)
    _feed(watch, [0.0] * 2)
    watch.new_job()
    assert _feed(watch, [0.0] * 29) == []
    assert _feed(watch, [2.5]) == ["failure_suspected"]
    assert _feed(watch, [0.0] * 5) == [] and watch.reading.state == "failing"  # five low frames in job two
    assert watch.judged(0.0)[1] == ["failure_cleared"]  # the sixth


# A server that starts again in the middle of a print: what was told before is taken back once it is no longer true

def _raised_at(watch, scores):
    """The alerts of a run of judged frames, each with the number of the frame that raised it."""
    return [(n, alert) for n, score in enumerate(scores, 1) for alert in watch.judged(score)[1]]


def test_a_loss_told_before_a_restart_is_taken_back_once_on_the_sixth_good_frame():
    watch = Watch()
    watch.owe(True, False)
    assert _raised_at(watch, [0.0] * 50) == [(6, "watch_restored")]


def test_a_failure_told_before_a_restart_is_taken_back_once_after_six_low_frames_with_a_verdict():
    watch = Watch()
    watch.owe(False, True)
    assert _raised_at(watch, [0.0] * 50) == [(35, "failure_cleared")]  # a verdict needs 30 frames


def test_nothing_owed_takes_nothing_back():
    watch = Watch()
    watch.owe(False, False)
    assert _raised_at(watch, [0.0] * 50) == []


def test_an_owed_failure_shows_the_verdict_of_now():
    watch = Watch()
    watch.owe(False, True)
    _feed(watch, [0.0] * 30)
    assert watch.reading.state == "clear"
    watch = Watch()
    watch.owe(False, True)
    _feed(watch, [0.5] * 60)
    assert watch.reading.state == "suspect"


def test_a_frame_that_is_not_low_starts_the_count_of_an_owed_failure_again():
    watch = Watch()
    watch.owe(False, True)
    _feed(watch, [0.5] * 40)
    _until(watch, 0.0, lambda r: r.lift < fw.LOW)  # the first low frame
    assert _feed(watch, [0.0] * 3) == []  # four
    _until(watch, 0.9, lambda r: r.state == "suspect")
    _until(watch, 0.0, lambda r: r.lift < fw.LOW)  # the first again
    assert _feed(watch, [0.0] * 4) == []
    assert watch.judged(0.0)[1] == ["failure_cleared"]  # the sixth


def test_a_failure_that_still_holds_after_a_restart_is_told_again_and_taken_back_once():
    watch = Watch()
    watch.owe(False, True)
    assert _raised_at(watch, [1.5] * 30) == [(30, "failure_suspected")]
    assert _feed(watch, [0.0] * 60) == ["failure_cleared"]


def test_low_frames_counted_for_a_debt_do_not_shorten_the_next_failures_low_run():
    watch = Watch()
    watch.owe(False, True)
    assert _feed(watch, [0.0] * 33) == []  # four low frames counted for the debt
    assert watch.judged(2.5)[1] == ["failure_suspected"]
    assert _feed(watch, [0.0] * 5) == [] and watch.reading.state == "failing"
    assert watch.judged(0.0)[1] == ["failure_cleared"]


def test_a_loss_that_still_holds_after_a_restart_is_told_again_and_taken_back_once():
    watch = Watch()
    watch.owe(True, False)
    assert [watch.missed("no_picture")[1] for _ in range(3)] == [[], [], ["watch_lost"]]
    assert _raised_at(watch, [0.0] * 20) == [(6, "watch_restored")]


def test_a_new_job_owes_nothing():
    watch = Watch()
    watch.owe(True, True)
    watch.new_job()
    assert _raised_at(watch, [0.0] * 50) == []


def test_lost_is_true_from_the_loss_to_the_sixth_good_frame():
    watch = Watch()
    assert watch.lost is False
    watch.stale()
    assert watch.lost is True
    _feed(watch, [0.0] * 5)
    assert watch.lost is True
    watch.judged(0.0)
    assert watch.lost is False


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
