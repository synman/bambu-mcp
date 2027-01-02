"""The failure charts and the health series: tools/charts.py (Failure Reading, Failure drivers), the
frame_score / lift / remaining_min series in tools/system.py, the REST routes and the dashboard order.

The bench (session, camera, detector, clock) is the one test_failure_report.py uses. Nothing touches a printer,
the network, the daemon or a desktop.

Run directly (no pytest needed):  .venv/bin/python3 test_failure_drivers_chart.py
"""

import base64
import contextlib
import gzip
import json
import math
import os
import random
import re
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402

import api_server  # noqa: E402
import test_failure_report as tfr  # noqa: E402
from camera import failure_watch  # noqa: E402
from data_collector import data_collector  # noqa: E402
from tools import charts, system  # noqa: E402

NAME = tfr.NAME
_APP = tfr._APP


def _close(a: float, b: float) -> bool:
    return abs(a - b) < 1e-9


def _row(frame=None, lift=None, run="r1", remaining=30.0, print_lift=None, ts=1000.0, state="clear"):
    """One history row, as the monitor writes it."""
    return {"ts": ts, "state": state, "reason": "", "lift": lift, "print_lift": print_lift, "frame_score": frame,
            "surest": None, "remaining_min": remaining, "run_id": run}


def _last(**over) -> dict:
    """The last judged picture of the watch, as the watch holds it (boxes included)."""
    last = {"state": "failing", "reason": "", "lift": 0.78, "print_lift": 0.2, "frame_score": 0.78, "boxes": [],
            "run_id": "r1", "past": False, "job_name": "job-1", "judged_at": "2027-01-02T12:30:00+00:00",
            "judged_at_iso": None}
    last.update(over)
    return last


def _watch(last, gcode: str = "RUNNING", state: str | None = None, **over) -> dict:
    watch = {"state": state or (last["state"] if last else "not_watching"), "reason": "", "stage": "", "detail": "",
             "gcode_state": gcode, "last": last, "judged": 12, "lift": None, "print_lift": None,
             "layer_stall_minutes": 0.0, "telemetry_age_s": 0.0, "run_id": "r1", "job_name": "job-1"}
    watch.update(over)
    return watch


def _arms(last=None, history=None, **watch_over):
    last = _last() if last is None else last
    rows = [_row(frame=0.5, lift=0.5)] if history is None else history
    return charts._driver_arms(_watch(last, **watch_over), rows)


def _lasting(rows) -> float:
    return _arms(history=rows)["LASTING"]


@contextlib.contextmanager
def _collected(name: str = NAME):
    """A telemetry collector for the printer, as the server makes one at start."""
    data_collector.register_printer(name)
    try:
        yield
    finally:
        with data_collector._lock:
            data_collector._collectors.pop(name, None)


def _unwrap(r: dict) -> dict:
    """The tool's answer, gunzipped when the tool compressed a large envelope (as the docstrings tell callers)."""
    if r.get("compressed"):
        return json.loads(gzip.decompress(base64.b64decode(r["data"])))
    return r


def _svg_text(svg: str) -> str:
    return re.sub(r"\s+", " ", svg)


# --- _driver_arms: each arm at and over its limit -----------------------------------------------


def test_score_is_the_frame_score_over_the_high_limit_and_cut_at_1():
    assert _close(_arms(_last(frame_score=0.39))["SCORE"], 0.5)
    assert _close(_arms(_last(frame_score=0.78))["SCORE"], 1.0)
    assert _close(_arms(_last(frame_score=1.5))["SCORE"], 1.0)


def test_lift_is_the_lift_over_the_high_limit_not_under_0_and_cut_at_1():
    assert _close(_arms(_last(state="clear", lift=0.39))["LIFT"], 0.5)
    assert _close(_arms(_last(lift=0.78))["LIFT"], 1.0)
    assert _close(_arms(_last(lift=1.2))["LIFT"], 1.0)
    assert _close(_arms(_last(state="clear", lift=-0.2))["LIFT"], 0.0)


def test_rise_is_0_under_the_low_limit_and_1_at_or_over_it_when_print_lift_is_not_positive():
    assert _close(_arms(_last(state="clear", lift=0.37, print_lift=0.1))["RISE"], 0.0)
    assert _close(_arms(_last(lift=0.38, print_lift=0.1))["RISE"], 1.0)
    assert _close(_arms(_last(lift=0.5, print_lift=0.0))["RISE"], 1.0)
    assert _close(_arms(_last(lift=0.5, print_lift=-0.1))["RISE"], 1.0)


def test_rise_is_lift_over_ratio_times_print_lift_and_cut_at_1():
    assert _close(_arms(_last(lift=0.5, print_lift=0.2))["RISE"], 0.5 / (failure_watch.RATIO * 0.2))
    assert _close(_arms(_last(lift=0.9, print_lift=0.1))["RISE"], 1.0)


def test_surest_box_is_the_highest_confidence_of_the_boxes_on_the_bed_and_0_with_none():
    boxes = [{"confidence": 0.3, "on_bed": True}, {"confidence": 0.9, "on_bed": True},
             {"confidence": 0.99, "on_bed": False}]
    assert _close(_arms(_last(boxes=boxes))["SUREST BOX"], 0.9)
    assert _close(_arms(_last(boxes=[]))["SUREST BOX"], 0.0)
    assert _close(_arms(_last(boxes=[{"confidence": 0.99, "on_bed": False}]))["SUREST BOX"], 0.0)
    assert _close(_arms(_last(boxes=[{"confidence": 1.0, "on_bed": True}]))["SUREST BOX"], 1.0)


def test_lasting_counts_judged_rows_newest_back_at_or_over_the_low_limit_over_30():
    streak = [_row(frame=0.5, lift=0.5) for _ in range(15)]
    assert _close(_lasting(streak), 0.5)
    assert _close(_lasting([_row(frame=0.5, lift=0.5) for _ in range(30)]), 1.0)
    assert _close(_lasting([_row(frame=0.5, lift=0.5) for _ in range(31)]), 1.0)


def test_lasting_passes_over_rows_that_judged_nothing_and_stops_at_a_low_row():
    with_gap = [_row(frame=0.5, lift=0.5), _row(frame=None), _row(frame=0.5, lift=0.5)]
    assert _close(_lasting(with_gap), 2 / 30)
    stopped = [_row(frame=0.1, lift=0.1), _row(frame=0.5, lift=0.5), _row(frame=0.5, lift=0.5)]
    assert _close(_lasting(stopped), 2 / 30)


def test_lasting_ignores_rows_of_another_run():
    own = [_row(frame=0.5, lift=0.5) for _ in range(3)]
    other = [_row(frame=0.9, lift=0.9, run="r0") for _ in range(40)]
    assert _close(_lasting(other + own), 3 / 30)


# --- _driver_arms: every None case --------------------------------------------------------------


def test_no_watch_or_no_last_picture_is_None():
    assert charts._driver_arms(None, [_row(frame=0.5, lift=0.5)]) is None
    assert charts._driver_arms(_watch(None), [_row(frame=0.5, lift=0.5)]) is None


def test_a_last_picture_that_is_not_clear_suspect_or_failing_is_None():
    assert _arms(_last(state="not_watching")) is None
    assert _arms(_last(state="starting")) is None


def test_a_running_printer_the_watch_is_not_judging_is_None():
    assert _arms(_last(state="clear"), state="starting") is None
    assert _arms(_last(state="clear"), state="not_watching") is None


def test_a_paused_printer_the_watch_is_not_judging_is_None():
    assert _arms(_last(), gcode="PAUSE", state="not_watching") is None


def test_no_judged_row_of_the_last_runs_id_is_None():
    assert _arms(history=[_row(frame=0.5, lift=0.5, run="r0")]) is None
    assert _arms(history=[_row(frame=None, lift=None, run="r1")]) is None


def test_a_past_reading_keeps_its_shape_after_the_job_has_ended():
    assert _arms(_last(past=True), gcode="IDLE", state="not_watching") is not None


# --- the drawing: every state draws, and the words are there ------------------------------------


def test_a_shape_draws_the_title_the_five_arm_names_and_their_legend_texts():
    watch = _watch(_last(boxes=[{"confidence": 0.9, "on_bed": True}]))
    svg = _svg_text(charts._row_analysis(watch, [_row(frame=0.5, lift=0.5)], {}))
    assert "Failure drivers" in svg
    for arm in charts._ARMS:
        assert arm in svg, arm
    for text in charts._ARM_TEXT.values():
        assert text.replace("'", "&#x27;") in svg or text in svg, text
    assert charts._DRIVER_CAPTION in svg, "the caption is missing"


def test_no_shape_draws_the_state_and_the_reason_in_words_and_no_arm():
    watch = _watch(None, gcode="IDLE", state="not_watching", reason="waiting")
    svg = _svg_text(charts._row_analysis(watch, [], {}))
    assert "No shape to draw" in svg and "not_watching" in svg and "waiting" in svg, svg[:200]


def test_a_past_shape_is_captioned_with_its_job_and_the_time_in_us_eastern():
    watch = _watch(_last(past=True), gcode="IDLE", state="not_watching")
    svg = _svg_text(charts._row_analysis(watch, [_row(frame=0.5, lift=0.5, run="r1")], {}))
    assert "past: job-1, 01/02/2027 07:30 AM EST" in svg, svg[:300]


def test_an_unreadable_judged_time_is_captioned_time_unknown_and_logged_at_warning():
    watch = _watch(_last(past=True, judged_at="not a time"), gcode="IDLE", state="not_watching")
    with tfr._capturing("bambu_mcp.tools.charts") as lines:
        svg = _svg_text(charts._row_analysis(watch, [_row(frame=0.5, lift=0.5, run="r1")], {}))
    assert "time unknown" in svg, svg[:300]
    assert [level for level, _ in lines] == ["WARNING"], lines


def _random_reading(rng: random.Random) -> tuple[dict, list]:
    """One random watch and its history, in every shape the monitor can write."""
    last = None
    if rng.random() < 0.8:
        boxes = [{"confidence": rng.random(), "on_bed": rng.random() < 0.5} for _ in range(rng.randint(0, 3))]
        last = _last(state=rng.choice(["clear", "suspect", "failing", "not_watching"]),
                     frame_score=rng.choice([0.0, rng.random() * 2]),
                     lift=rng.choice([None, rng.uniform(-0.5, 1.5)]),
                     print_lift=rng.choice([None, rng.uniform(-0.5, 1.0)]), boxes=boxes,
                     run_id=rng.choice(["r0", "r1"]), past=rng.random() < 0.3,
                     job_name=rng.choice([None, "job"]))
    watch = _watch(last, gcode=rng.choice(["RUNNING", "PAUSE", "IDLE", "FINISH"]),
                   state=rng.choice(["clear", "suspect", "failing", "not_watching", "starting"]),
                   reason=rng.choice(["", "waiting", "stale", "stage"]))
    history = [_row(frame=rng.choice([None, rng.random()]), lift=rng.choice([None, rng.uniform(-0.5, 1.5)]),
                    remaining=rng.choice([None, 12.0]), run=rng.choice(["r0", "r1"]), ts=1000.0 + i)
               for i in range(rng.randint(0, 40))]
    return watch, history


def test_driver_arms_is_0_to_1_or_None_on_200_random_readings():
    rng = random.Random(7)
    for _ in range(200):
        watch, history = _random_reading(rng)
        arms = charts._driver_arms(watch, history)
        if arms is None:
            continue
        assert list(arms) == list(charts._ARMS), arms
        assert all(0.0 <= v <= 1.0 and not math.isnan(v) for v in arms.values()), arms


def test_no_drawing_raises_on_a_dozen_picked_states():
    states = [
        (_watch(None, gcode="IDLE", state="not_watching", reason="waiting"), []),
        (_watch(_last(state="clear"), state="starting"), [_row(frame=0.2, lift=0.1)]),
        (_watch(_last(state="suspect", lift=0.5), state="suspect"), [_row(frame=0.5, lift=0.5)]),
        (_watch(_last(state="failing", lift=0.9, print_lift=0.1), state="failing"),
         [_row(frame=0.9, lift=0.9, ts=1.0), _row(frame=None, ts=2.0), _row(frame=0.9, lift=0.9, ts=3.0)]),
        (_watch(_last(past=True, job_name=None), gcode="IDLE", state="not_watching"), [_row(frame=0.5, lift=0.5)]),
        (_watch(_last(past=True, judged_at="not a time"), gcode="IDLE", state="not_watching"),
         [_row(frame=0.5, lift=0.5)]),
        (_watch(_last(state="clear", lift=-0.4, frame_score=0.0), state="clear"), [_row(frame=0.0, lift=-0.4)]),
        (_watch(_last(state="failing", boxes=[{"confidence": 1.0, "on_bed": True}]), state="failing"),
         [_row(frame=1.5, lift=2.0)]),
        (_watch(None, gcode="PAUSE", state="not_watching", reason="paused"), []),
        (_watch(_last(state="clear"), gcode="IDLE", state="not_watching"), [_row(frame=None, lift=None)]),
        (_watch(_last(state="suspect"), gcode="FINISH", state="not_watching"), [_row(frame=0.4, lift=0.4, run="r0")]),
        (_watch(_last(state="clear", lift=0.0), state="clear"), [_row(frame=0.3, lift=0.0, remaining=None)]),
    ]
    for watch, history in states:
        assert "<svg" in charts._row_analysis(watch, history, {"RUNNING": 1.0}), watch
        assert "<svg" in charts._row_analysis(watch, history, {}), watch
        assert "<svg" in charts._row_health(history, watch), watch


# --- _row_health: gaps, the legend, the axis -----------------------------------------------------


def test_a_tick_that_judged_nothing_is_a_gap_in_the_line_and_never_a_zero():
    history = [_row(frame=0.2, lift=0.1, ts=1.0), _row(frame=None, lift=None, ts=2.0),
               _row(frame=0.5, lift=0.4, ts=3.0)]
    fig = charts._draw_health(history, None)
    try:
        lines = {line.get_label(): np.asarray(line.get_ydata(), dtype=float) for line in fig.axes[0].get_lines()}
        frame = lines["Frame score"]
        assert list(frame[[0, 2]]) == [0.2, 0.5], frame
        assert math.isnan(frame[1]), frame
        assert not np.any(frame == 0.0), frame
        assert math.isnan(lines["Lift"][1]) and lines["Lift"][2] == 0.4, lines["Lift"]
    finally:
        charts.plt.close(fig)


def test_the_legend_names_the_three_lines():
    fig = charts._draw_health([_row(frame=0.2, lift=0.1, remaining=20.0)], None)
    try:
        legend = fig.axes[1].get_legend()   # on the right axis, so it is drawn over the right axis's line
        texts = [t.get_text() for t in legend.get_texts()]
        assert texts == ["Frame score", "Lift", "Time left (min)"], texts
        assert legend.axes is fig.axes[1] and legend.get_frame().get_alpha() == 1.0, legend
    finally:
        charts.plt.close(fig)


def test_the_left_axis_tops_at_1_and_grows_with_the_data():
    fig = charts._draw_health([_row(frame=0.5, lift=0.1)], None)
    try:
        assert fig.axes[0].get_ylim()[1] == 1.0, fig.axes[0].get_ylim()
    finally:
        charts.plt.close(fig)
    fig = charts._draw_health([_row(frame=2.0, lift=0.1)], None)
    try:
        assert _close(fig.axes[0].get_ylim()[1], 2.1), fig.axes[0].get_ylim()
    finally:
        charts.plt.close(fig)


def test_the_threshold_lines_are_named_suspect_and_failing():
    svg = _svg_text(charts._row_health([_row(frame=0.2, lift=0.1)], None))
    assert "suspect" in svg and "failing" in svg


def test_no_rows_says_no_reading_yet_with_the_state_and_reason_in_words():
    svg = _svg_text(charts._row_health([], _watch(None, gcode="IDLE", state="not_watching", reason="waiting")))
    assert "No reading yet" in svg and "State: not_watching. Reason: waiting." in svg, svg[:200]


# --- the series: tools and routes read the watch's history -------------------------------------


def test_the_series_tool_gives_each_field_from_the_watch_and_leaves_out_the_gaps():
    with tfr.bench() as b, _collected():
        mon = tfr._monitor(b)
        tfr._start_run(b, mon)
        tfr._judge(mon, [tfr.Box(0.3, *tfr.ON_BED, 10, 10)])
        tfr._miss(mon, "no_picture")
        tfr._judge(mon, [tfr.Box(0.6, *tfr.ON_BED, 10, 10)])
        frame = _unwrap(system.get_monitoring_series(NAME, "frame_score"))
        lift = _unwrap(system.get_monitoring_series(NAME, "lift"))
        rem = _unwrap(system.get_monitoring_series(NAME, "remaining_min"))
    assert [p["v"] for p in frame["series"]["data"]] == [0.3, 0.6], frame
    assert len(lift["series"]["data"]) == 3, lift
    assert [p["v"] for p in rem["series"]["data"]] == [33, 33, 33], rem


def test_the_series_tool_refuses_an_old_health_field_as_unknown():
    with tfr.bench(), _collected():
        for old in ("success_pct", "strand_score"):
            r = system.get_monitoring_series(NAME, old)
            assert "Unknown field" in r["error"] and "frame_score" in r["error"], r


def test_the_history_statistics_are_over_the_judged_rows_only():
    with tfr.bench() as b, _collected():
        mon = tfr._monitor(b)
        tfr._start_run(b, mon)
        tfr._judge(mon, [tfr.Box(0.2, *tfr.ON_BED, 10, 10)])
        tfr._miss(mon, "no_picture")
        tfr._judge(mon, [tfr.Box(0.6, *tfr.ON_BED, 10, 10)])
        stats = _unwrap(system.get_monitoring_history(NAME))["health"]["frame_score"]
    assert stats["count"] == 2 and _close(stats["min"], 0.2) and _close(stats["max"], 0.6), stats
    assert _close(stats["avg"], 0.4) and _close(stats["last"], 0.6), stats


def test_the_routes_answer_the_new_fields_and_refuse_the_old_ones():
    client = _APP.test_client()
    with tfr.bench() as b, _collected(), \
            mock.patch.object(api_server, "_get_printer", lambda args=None: (b.printer, NAME)):
        mon = tfr._monitor(b)
        tfr._start_run(b, mon)
        tfr._judge(mon, [tfr.Box(0.3, *tfr.ON_BED, 10, 10)])
        ok = client.get(f"/api/monitoring_series?printer={NAME}&field=frame_score")
        old = client.get(f"/api/monitoring_series?printer={NAME}&field=success_pct")
        stats = client.get(f"/api/monitoring_history?printer={NAME}")
    body = ok.get_json()
    assert ok.status_code == 200 and [p["v"] for p in body["series"]["data"]] == [0.3], body
    assert old.status_code == 400 and "Unknown field" in old.get_json()["error"], old.get_json()
    assert stats.get_json()["health"]["frame_score"]["count"] == 1, stats.get_json()


def test_the_dashboard_has_six_panels_in_the_old_order():
    with tfr.bench() as b, _collected():
        mon = tfr._monitor(b)
        tfr._start_run(b, mon)
        tfr._judge(mon, [tfr.Box(0.3, *tfr.ON_BED, 10, 10)])
        page = charts.render_charts_html(NAME)
        panels = charts.render_charts_panels(NAME)["panels"]
    titles = re.findall(r"<h2>(.*?)</h2>", page)
    assert titles == ["Temperature History", "Fan Speeds", "Failure Reading", "Failure drivers",
                      "Camera Calibration", "AMS Filament"], titles
    assert len(panels) == 6 and all("<svg" in p for p in panels), len(panels)
    assert "Failure Reading" in panels[2] and "Failure drivers" in panels[3], "panels are out of order"


# --- the pins that hold one side of a rule -----------------------------------------------------


def test_the_allowed_states_count_on_an_idle_printer_and_the_others_do_not():
    # On an idle printer no other rule answers first, so each allowed state must give its shape.
    for state in ("clear", "suspect", "failing"):
        assert _arms(_last(state=state), gcode="IDLE", state="not_watching") is not None, state
    for state in ("not_watching", "starting"):
        assert _arms(_last(state=state), gcode="IDLE", state="not_watching") is None, state


def test_a_lift_of_exactly_the_low_limit_counts_toward_lasting():
    at_low = [_row(frame=0.5, lift=failure_watch.LOW) for _ in range(15)]
    assert _close(_lasting(at_low), 0.5)
    below = [_row(frame=0.5, lift=failure_watch.LOW - 0.01)] + at_low
    assert _close(_lasting(below), 0.5), "a lift under the low limit was counted"


def test_the_left_axis_goes_below_0_for_a_negative_lift_and_the_words_sit_at_their_own_height():
    fig = charts._draw_health([_row(frame=0.2, lift=-0.3), _row(frame=0.4, lift=0.1)], None)
    try:
        ax = fig.axes[0]
        assert ax.get_ylim()[0] <= -0.3, ax.get_ylim()  # the floor reaches the negative lift of -0.3
        words = {t.get_text(): t.get_position()[1] for t in ax.texts}
        assert words["suspect"] == failure_watch.LOW and words["failing"] == failure_watch.HIGH, words
    finally:
        charts.plt.close(fig)


def test_the_right_axis_holds_remaining_min_and_nothing_else():
    fig = charts._draw_health([_row(frame=0.2, lift=0.1, remaining=20.0), _row(frame=0.4, lift=0.3, remaining=10.0)],
                              None)
    try:
        right = [list(line.get_ydata()) for line in fig.axes[1].get_lines()]
        left = [line.get_label() for line in fig.axes[0].get_lines()]
        assert right == [[20.0, 10.0]], right  # the minutes left, not the lift (0.1, 0.3)
        assert left[:2] == ["Frame score", "Lift"], left
    finally:
        charts.plt.close(fig)


def test_the_failure_reading_title_says_the_state_in_words_and_the_reason_when_there_is_one():
    rows = [_row(frame=0.2, lift=0.1, remaining=20.0)]
    cases = [
        (_watch(_last(state="failing"), state="failing"), rows, "Failure Reading. Now: failing"),
        (_watch(None, gcode="IDLE", state="not_watching", reason="no_job"), rows,
         "Failure Reading. Now: not_watching (no_job)"),
        (None, rows, "Failure Reading. Now: none"),
    ]
    for watch, history, title in cases:
        fig = charts._draw_health(history, watch)
        try:
            assert fig.axes[0].get_title() == title, (fig.axes[0].get_title(), title)
        finally:
            charts.plt.close(fig)


def _ended_last(job_name="job-1", **over):
    return _last(past=True, job_name=job_name, **over)


def test_the_failure_reading_title_names_the_ended_job_only_when_rows_of_it_are_drawn():
    rows = [_row(frame=0.2, lift=0.1, remaining=20.0)]
    ended = _watch(_ended_last(), gcode="IDLE", state="not_watching", reason="no_job")
    cases = [
        (ended, rows, "Failure Reading. Past job: job-1. Now: not_watching (no_job)"),
        (ended, [], "Failure Reading. Now: not_watching (no_job)"),
        (_watch(_last(), gcode="RUNNING", state="failing"), rows, "Failure Reading. Now: failing"),
        (_watch(_ended_last(job_name=None), gcode="IDLE", state="not_watching", reason="no_job"), rows,
         "Failure Reading. Past job: unknown job. Now: not_watching (no_job)"),
        (_watch(_ended_last("n" * 61), gcode="IDLE", state="not_watching", reason="no_job"), rows,
         "Failure Reading. Past job: " + "n" * 60 + ". Now: not_watching (no_job)"),
    ]
    for watch, history, title in cases:
        fig = charts._draw_health(history, watch)
        try:
            assert fig.axes[0].get_title() == title, (fig.axes[0].get_title(), title)
        finally:
            charts.plt.close(fig)


def test_the_failure_drivers_title_says_past_job_or_the_state_in_words():
    rows = [_row(frame=0.5, lift=0.5)]
    cases = [
        (_watch(_ended_last(), gcode="IDLE", state="not_watching"), rows, "Failure drivers. Past job"),
        (_watch(_last(), gcode="RUNNING", state="failing"), rows, "Failure drivers. Now: failing"),
        (_watch(None, gcode="IDLE", state="not_watching", reason="waiting"), [], "Failure drivers. Now: not_watching"),
        (None, [], "Failure drivers. Now: none"),
        (_watch(_ended_last(), gcode="IDLE", state="not_watching"), [], "Failure drivers. Now: not_watching"),
    ]
    for watch, history, title in cases:
        fig = charts._draw_analysis(watch, history, {})
        try:
            assert fig.axes[0].get_title() == title, (fig.axes[0].get_title(), title)
        finally:
            charts.plt.close(fig)


def test_the_state_pie_says_this_session_only_beside_a_past_shape():
    rows = [_row(frame=0.5, lift=0.5)]
    cases = [
        (_watch(_ended_last(), gcode="IDLE", state="not_watching"), rows, "Print State Durations. This session"),
        (_watch(_last(), gcode="RUNNING", state="failing"), rows, "Print State Durations"),
        (_watch(_ended_last(), gcode="IDLE", state="not_watching"), [], "Print State Durations"),
    ]
    for watch, history, title in cases:
        fig = charts._draw_analysis(watch, history, {})
        try:
            assert fig.axes[2].get_title() == title, (fig.axes[2].get_title(), title)
        finally:
            charts.plt.close(fig)


def test_a_low_shape_has_a_dot_at_each_of_its_five_arm_values():
    watch = _watch(_last(frame_score=0.05, lift=0.05, print_lift=0.2, state="clear"), gcode="RUNNING", state="clear")
    history = [_row(frame=0.05, lift=0.05)]
    arms = charts._driver_arms(watch, history)
    assert arms is not None and max(arms.values()) < 0.2, arms
    fig = charts._draw_analysis(watch, history, {})
    try:
        dots = [line for line in fig.axes[0].get_lines() if line.get_marker() == "o"]
        assert len(dots) == 1, len(dots)
        assert list(dots[0].get_ydata()) == [arms[name] for name in charts._ARMS], (dots[0].get_ydata(), arms)
    finally:
        charts.plt.close(fig)


def test_the_failure_reading_legend_is_one_row_under_the_plot_and_clear_of_the_clock_times():
    history = [_row(frame=0.2, lift=0.1, remaining=20.0, ts=1000.0),
               _row(frame=0.4, lift=0.3, remaining=10.0, ts=1600.0)]
    fig = charts._draw_health(history, None)
    try:
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        plot = fig.axes[0].get_window_extent(renderer)
        legend = fig.axes[1].get_legend()
        box = legend.get_window_extent(renderer)
        assert _shared_area(box, plot) == 0, (box, plot)
        texts = legend.get_texts()
        assert [t.get_text() for t in texts] == ["Frame score", "Lift", "Time left (min)"], texts
        assert len({round(t.get_window_extent(renderer).y0) for t in texts}) == 1, "the legend is not one row"
        clock = [t.get_window_extent(renderer) for t in fig.axes[0].get_xticklabels() if t.get_text()]
        assert clock, "no clock times drawn"
        for label in clock:
            assert _shared_area(box, label) == 0, (box, label)
        assert box.y1 < min(label.y0 for label in clock), "the legend is not under the clock times"
    finally:
        charts.plt.close(fig)


def _shared_area(a, b) -> float:
    w = min(a.x1, b.x1) - max(a.x0, b.x0)
    h = min(a.y1, b.y1) - max(a.y0, b.y0)
    return max(0.0, w) * max(0.0, h)


def test_the_failure_reading_left_axis_is_named_score_and_lift():
    fig = charts._draw_health([_row(frame=0.2, lift=0.1, remaining=20.0)], None)
    try:
        assert fig.axes[0].get_ylabel() == "Score and lift", fig.axes[0].get_ylabel()
    finally:
        charts.plt.close(fig)


def test_the_dashboard_passes_the_watch_to_the_failure_reading_panel():
    watch = _watch(None, gcode="IDLE", state="not_watching", reason="waiting")
    panels = charts._draw_rows(NAME, {}, False, [], [], watch, {}, "Bambu Lab H2D")
    svg = _svg_text(panels[2])
    assert "No reading yet" in svg and "not_watching" in svg and "waiting" in svg, svg[:200]


def test_the_spider_plots_the_five_arms_in_order_with_limit_as_the_outer_ring_and_1_at_the_edge():
    watch = _watch(_last(lift=0.5, print_lift=0.2, frame_score=0.39, boxes=[{"confidence": 0.7, "on_bed": True}]))
    history = [_row(frame=0.39, lift=0.5)]
    fig = charts._draw_analysis(watch, history, {})
    try:
        radar = fig.axes[0]
        values = [float(v) for v in radar.lines[0].get_ydata()[:5]]
        expected = charts._driver_arms(watch, history)
        assert values == [expected[name] for name in charts._ARMS], (values, expected)
        assert radar.get_ylim()[1] == 1.0, radar.get_ylim()
        assert [t.get_text() for t in radar.get_yticklabels()][-1] == "limit"
    finally:
        charts.plt.close(fig)


def test_the_caption_says_past_only_for_a_past_picture_and_names_an_unnamed_job_unknown():
    current = _watch(_last(past=False), state="failing")
    svg = _svg_text(charts._row_analysis(current, [_row(frame=0.78, lift=0.78)], {}))
    assert "past:" not in svg and charts._DRIVER_CAPTION in svg
    unnamed = _watch(_last(past=True, job_name=None), gcode="IDLE", state="not_watching")
    svg = _svg_text(charts._row_analysis(unnamed, [_row(frame=0.5, lift=0.5, run="r1")], {}))
    assert "past: unknown job, " in svg, svg[:300]


def test_the_caption_time_is_the_servers_local_time_in_two_zones():
    old = os.environ.get("TZ")
    try:
        for zone, want in (("UTC", "01/02/2027 12:30 PM UTC"), ("America/New_York", "01/02/2027 07:30 AM EST")):
            os.environ["TZ"] = zone
            time.tzset()
            assert charts._local_time("2027-01-02T12:30:00+00:00") == want, zone
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def test_an_unreadable_time_is_time_unknown_and_logged_at_warning():
    with tfr._capturing("bambu_mcp.tools.charts") as lines:
        assert charts._local_time(None) == "time unknown"
    assert [level for level, _ in lines] == ["WARNING"], lines


def _assert_cells_fit(fig) -> None:
    try:
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        table = fig.axes[1].tables[0]
        for (row, col), cell in table.get_celld().items():
            text = cell.get_text().get_window_extent(renderer)
            box = cell.get_window_extent(renderer)
            assert text.x0 >= box.x0 - 0.5 and text.x1 <= box.x1 + 0.5, (row, col, cell.get_text().get_text())
            assert text.y0 >= box.y0 - 0.5 and text.y1 <= box.y1 + 0.5, (row, col, cell.get_text().get_text())
    finally:
        charts.plt.close(fig)


def test_every_legend_cell_text_fits_inside_its_cell():
    _assert_cells_fit(charts._draw_analysis(_watch(None, gcode="IDLE", state="not_watching"), [], {}))


def test_a_legend_text_longer_than_its_cell_is_wrapped_to_fit_it():
    long = " ".join(["the arm reads the last judged picture, and how far it sits over the print's own normal"] * 2)
    with mock.patch.dict(charts._ARM_TEXT, {charts._ARMS[-1]: long}):
        _assert_cells_fit(charts._draw_analysis(_watch(None, gcode="IDLE", state="not_watching"), [], {}))


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
