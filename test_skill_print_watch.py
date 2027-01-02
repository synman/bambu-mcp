"""Pins the print-watch skill to the code: the states, reasons, numbers, alert rows, tools and errors it names.

Each test reads the skill text and asks the code for the same value, so either side drifting turns it red.
The failure watch is driven by its own state machine, with no printer, network or file.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_print_watch.py
"""

import inspect
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import notifications as alerts  # noqa: E402
from camera import failure_watch as fw  # noqa: E402
from camera import failure_view  # noqa: E402
from camera import job_monitor as jm  # noqa: E402
from camera.spot_rule import FULL_WIDTH, first_look  # noqa: E402

SKILL_DIR = ROOT / "skills" / "print-watch"
SKILL = (SKILL_DIR / "SKILL.md").read_text()
SCORING = (SKILL_DIR / "references" / "scoring.md").read_text()
TEXT = " ".join(SKILL.split())
SCORING_TEXT = " ".join(SCORING.split())
CHART_SKILL = (ROOT / "skills" / "camera-and-charts" / "SKILL.md").read_text()
HISTORY = (ROOT / "skills" / "camera-and-charts" / "references" / "history.md").read_text()


def rows(text, header):
    """Cells of the markdown table whose header row starts with *header*."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(header))
    out = []
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        out.append([c.strip() for c in line.strip("|").split("|")])
    return out


def says(text, phrase):
    assert phrase in text, f"skill no longer says: {phrase!r}"


def test_frontmatter_length_and_link():
    front = SKILL.split("---")[1].strip().splitlines()
    assert [line.split(":")[0] for line in front] == ["name", "description"]
    assert front[0] == "name: print-watch"
    description = front[1].split(":", 1)[1].strip()
    assert len(description) < 900
    for word in ("state", "lift", "failing", "suspect", "not watching", "failure_suspected", "watch_lost"):
        assert word in description, word
    assert len(SKILL.splitlines()) <= 250, len(SKILL.splitlines())
    assert "references/scoring.md" in SKILL
    assert len(SCORING.splitlines()) <= 120, len(SCORING.splitlines())


def test_every_tool_named_is_registered():
    from tools._registry import ANNOTATIONS
    verbs = r"(?:get|set|open|analyze|view|start|stop|pause|skip)_[a-z0-9_]+"
    named = set(re.findall(rf"`({verbs})[`(]", SKILL + SCORING + CHART_SKILL + HISTORY))
    assert len(named) > 15
    assert not named - set(ANNOTATIONS), named - set(ANNOTATIONS)


def test_states_and_reasons_are_the_codes_states_and_reasons():
    states = {row[0].strip("`") for row in rows(SKILL, "| State | Means")}
    assert states == {"not_watching", "starting", "clear", "suspect", "failing"}, states
    assert states - {"not_watching"} == fw.WATCHING, states
    reasons = {row[0].strip("`") for row in rows(SKILL, "| Reason | Means")}
    assert reasons == fw.MISS_REASONS | fw.IDLE_REASONS | {"waiting", "stale"}, reasons


def test_the_reading_numbers_stand_in_the_code():
    says(TEXT, f"Fewer than {fw.START_FRAMES} pictures judged")
    says(TEXT, f"between {fw.LOW:g} and {fw.HIGH:g}")
    says(TEXT, f"above {fw.HIGH:g}")
    says(TEXT, f"under {fw.LOW:g}")
    says(TEXT, f"span {fw.SHORT_SPAN} pictures")
    says(TEXT, f"{fw.CAMERA_MIN} pictures")
    assert fw.RUN_FRAMES == 6
    says(TEXT, "Six calm pictures in a row")
    says(TEXT, f"one picture about every {int(jm.WATCH_PERIOD_S)} s")
    says(TEXT, f"for over {jm.STALE_AFTER_S:.0f} s")
    assert fw.RESTING == {"waiting", "no_job", "paused", "stage"}
    says(SCORING_TEXT, "or resting (`waiting`, `no_job`, `paused` or `stage`)")
    says(TEXT, f"under {jm.DARK_FLOOR:.0f}")
    says(TEXT, f"less than {jm.LIGHT_SETTLE_S:.0f} s")
    says(SCORING_TEXT, f"{fw.RATIO:g}")
    says(SCORING_TEXT, f"capped at {fw.PRINT_SPAN} pictures")
    says(SCORING_TEXT, f"capped at {fw.CAMERA_SPAN} pictures")
    says(SCORING_TEXT, f"keeps the {jm.HISTORY_ROWS} newest rows")
    says(SCORING_TEXT, f"every {jm.MEMORY_EVERY_S:.0f} s")
    says(SCORING_TEXT, f"about every {jm.HEALTH_EVERY_S:.0f} s")
    assert jm.NAME_WAIT_TICKS == 3
    says(SCORING_TEXT, "for three ticks")
    says(SCORING_TEXT, f"{jm.TELEMETRY_STALE_S:.0f} s")
    assert fw.MISS_LIMIT == 3
    says(SCORING_TEXT, "From the third miss in a row")


def test_the_trend_the_latch_and_the_calm_run_do_what_the_skill_says():
    watch = fw.Watch()
    for _ in range(fw.START_FRAMES - 1):
        assert watch.judged(0.0)[0].state == "starting"
    assert watch.judged(0.0)[0].state == "clear"
    for _ in range(40):
        reading, alerts_now = watch.judged(3.0)
        if reading.state == "failing":
            break
    assert reading.state == "failing" and alerts_now == ["failure_suspected"], (reading, alerts_now)
    raised = []
    for _ in range(400):
        reading, alerts_now = watch.judged(0.0)
        raised += alerts_now
        if reading.state == "clear":
            break
    assert reading.state == "clear" and raised == ["failure_cleared"], (reading, raised)


def _lost_watch() -> fw.Watch:
    watch = fw.Watch()
    for _ in range(fw.START_FRAMES):
        watch.judged(0.0)
    for _ in range(fw.MISS_LIMIT):
        watch.missed("no_picture")
    return watch


def test_a_failing_reading_stays_failing_for_five_calm_pictures_and_clears_on_the_sixth():
    assert fw.RUN_FRAMES == 6
    watch = fw.Watch()
    for _ in range(fw.START_FRAMES):
        watch.judged(0.0)
    for _ in range(40):
        if watch.judged(3.0)[0].state == "failing":
            break
    assert watch.reading.state == "failing"
    first = next(reading for reading in (watch.judged(0.0)[0] for _ in range(400)) if reading.lift < fw.LOW)
    assert first.state == "failing", first
    after = [watch.judged(0.0)[0].state for _ in range(5)]
    assert after == ["failing"] * 4 + ["clear"], after


def test_watch_restored_comes_after_six_judged_pictures_whatever_the_trend():
    watch = _lost_watch()
    for _ in range(fw.RUN_FRAMES - 1):
        assert "watch_restored" not in watch.judged(3.0)[1]
    reading, alerts = watch.judged(3.0)
    assert alerts.count("watch_restored") == 1 and reading.state == "failing", (reading, alerts)


def test_a_miss_a_stale_reading_or_an_idle_reason_but_stage_starts_the_judged_run_again():
    cases = {"miss": (lambda w: w.missed("no_picture"), 6), "stale": (lambda w: w.stale(), 6),
             "no_job": (lambda w: w.idle("no_job"), 6), "stage": (lambda w: w.idle("stage", "heating"), 3)}
    for label, (reset, expect) in cases.items():
        watch = _lost_watch()
        for _ in range(3):
            watch.judged(0.0)
        reset(watch)
        restored_at = next(n for n in range(1, 20) if "watch_restored" in watch.judged(0.0)[1])
        assert restored_at == expect, (label, restored_at)


def test_a_new_job_clears_the_lost_flag_so_watch_lost_can_come_again_before_any_restore():
    watch = _lost_watch()
    watch.new_job()
    for _ in range(fw.START_FRAMES):
        watch.judged(0.0)
    raised = []
    for _ in range(fw.MISS_LIMIT):
        raised += watch.missed("no_picture")[1]
    assert raised == ["watch_lost"], raised


def test_a_pause_keeps_the_latch_and_the_next_judged_picture_reads_failing_again():
    watch = fw.Watch()
    for _ in range(fw.START_FRAMES):
        watch.judged(0.0)
    for _ in range(40):
        if watch.judged(3.0)[0].state == "failing":
            break
    assert watch.reading.state == "failing"
    reading, _ = watch.idle("paused")
    assert reading.state == "not_watching", reading
    reading, alerts = watch.judged(0.0)
    assert reading.state == "failing" and alerts == [], (reading, alerts)


def test_the_reason_is_empty_in_every_state_but_not_watching():
    watch = fw.Watch()
    assert (watch.reading.state, watch.reading.reason) == ("not_watching", "waiting")
    assert watch.judged(0.0)[0].state == "starting" and watch.reading.reason == ""
    for _ in range(fw.START_FRAMES - 1):
        watch.judged(0.0)
    assert watch.reading.state == "clear" and watch.reading.reason == ""
    for _ in range(40):
        if watch.judged(3.0)[0].state == "failing":
            break
    assert watch.reading.state == "failing" and watch.reading.reason == ""


def test_the_health_file_is_written_at_once_when_the_state_or_the_reason_changes():
    import test_failure_monitor as tfm
    with tfm.world_env() as w, tfm._write_spy() as spy:
        mon = tfm.monitor(w)
        before = tfm._healths(spy)
        with mon._lock:
            mon._watch.idle("paused")
            mon._health_maybe_locked("RUNNING")
        assert tfm._healths(spy) == before + 1
        with mon._lock:
            mon._health_maybe_locked("RUNNING")
        assert tfm._healths(spy) == before + 1


def test_the_watch_picture_is_written_with_the_memory_file_at_most_every_60_seconds_and_a_new_job_keeps_it():
    import test_failure_monitor as tfm
    with tfm.world_env() as w, tfm._write_spy() as spy:
        mon = tfm.monitor(w)
        mon._watch_tick()
        before = len(tfm._kind(spy, "failure_watch_", ".jpg"))
        w.clock.advance(10.0)
        w.picture = tfm.fresh(2)
        mon._watch_tick()
        assert len(tfm._kind(spy, "failure_watch_", ".jpg")) == before
        w.clock.advance(50.0)
        w.picture = tfm.fresh(3)
        mon._watch_tick()
        assert len(tfm._kind(spy, "failure_watch_", ".jpg")) == before + 1
        assert mon.watch_picture() is not None
        with mon._lock:
            mon._start_watch_job_locked()
        assert mon.watch_picture() is not None


def test_the_print_watch_line_of_the_prompt_names_only_states_and_alerts_the_code_has():
    line = next(x for x in (ROOT / "prompts" / "context.py").read_text().splitlines() if x.startswith("- print-watch:"))
    named = set(re.findall(r"[a-z_]+", line.split("(", 1)[1].split(")", 1)[0]))
    known = set(fw.WATCHING) | {"not_watching", "state", "reason", "lift"} | set(jm._ALERT_SEVERITY)
    assert named <= known, named - known
    assert {"suspect", "failing", "not_watching", "failure_suspected", "watch_lost"} <= named, named


def test_three_misses_in_a_row_show_the_reason_and_lose_the_watch_once():
    watch = fw.Watch()
    for _ in range(fw.START_FRAMES):
        watch.judged(0.0)
    lost = []
    for _ in range(fw.MISS_LIMIT):
        reading, alerts_now = watch.missed("no_picture")
        lost += alerts_now
    assert reading.state == "not_watching" and reading.reason == "no_picture", reading
    assert lost == ["watch_lost"], lost
    watch.missed("no_picture")
    assert watch.reading.reason == "no_picture"


def test_the_alert_rows_are_the_alerts_the_code_raises():
    table = {r[0].strip("`"): r[1] for r in rows(SKILL, "| type | severity")}
    src = inspect.getsource(alerts)
    emitted = dict(re.findall(r'_emit\(ps, name, "([a-z_]+)",\s*"([a-z]+)"', src))
    job_rows = {k: v for k, v in table.items() if not k.startswith(("failure_", "watch_", "light_", "spot_"))}
    assert job_rows == emitted, (job_rows, emitted)
    failure_rows = {k: v for k, v in table.items() if k in jm._ALERT_SEVERITY}
    assert failure_rows == jm._ALERT_SEVERITY, failure_rows
    assert len(failure_rows) == 6 and not any(k.startswith("health_") for k in table), table
    says(TEXT, f"holds {alerts.MAX_ALERTS} per printer")
    assert alerts.STAGE_DEBOUNCE_S == alerts.HMS_DEBOUNCE_S


def test_the_spot_alert_rows_are_the_kinds_and_severities_the_spot_check_raises():
    from tools import spot_check
    raised = dict(re.findall(r'kind, severity = "(spot_[a-z]+)", "([a-z]+)"', inspect.getsource(spot_check._alert_if_due)))
    table = {r[0].strip("`"): r[1] for r in rows(SKILL, "| type | severity") if r[0].strip("`").startswith("spot_")}
    assert table == raised, (table, raised)


def test_the_spot_alert_payload_keys_are_the_keys_the_check_sends():
    from tools import spot_check
    sent = re.search(r"for key in \(([^)]*)\)", inspect.getsource(spot_check._alert_if_due)).group(1)
    keys = ", ".join(re.findall(r'"([a-z_]+)"', sent))
    cells = {r[0].strip("`"): r[2] for r in rows(SKILL, "| type | severity") if r[0].strip("`").startswith("spot_")}
    assert cells["spot_confirmed"] == keys, (cells["spot_confirmed"], keys)
    assert cells["spot_unsettled"].startswith("the same keys"), cells["spot_unsettled"]


def test_the_spot_section_sits_before_the_detectors_and_holds_the_code_numbers_marks_and_tools():
    from tools import spot_check as sc
    lines = SKILL.splitlines()
    start = lines.index("## One spot you are not sure of")
    end = lines.index("## The printer's own X-Cam detectors")
    assert start < end and not any(line.startswith("## ") for line in lines[start + 1:end])
    assert end - start <= 25, end - start
    section = " ".join(lines[start:end])
    for phrase in (
        f"{sc.FIRST_FRAMES} frames", f"one every {int(sc.FIRST_GAP_S)} s", f"{sc.LAST_FRAMES} more frames",
        f"one every {int(sc.LAST_GAP_S)} s", f"waits {int(sc.WAIT_S)} s", f"within {int(sc.LATE_S)} s",
        f"within {int(sc.MARK_FIRST_S // 60)} minutes",
    ):
        says(section, phrase)
    for kind in sc.MARK_KINDS:
        says(section, f"`{kind}`")
    says(section, "only a bed that slides in the picture can give `confirmed`: the A1 and the A1 mini")
    assert sc.SLIDING == {"A1", "A1_MINI"}, sc.SLIDING
    still = [{"mark": "seen", "anchor": [500.0, 300.0], "spot": [540.0, 300.0]}] * sc.FIRST_FRAMES
    assert first_look(still, FULL_WIDTH) == ("could_not_tell", "nothing_moved")
    gone = [{"mark": "clear", "anchor": None, "spot": None}] * sc.FIRST_FRAMES
    assert first_look(gone, FULL_WIDTH)[1] == "not_there" and "`not_there`" in section
    for tool in ("start_spot_check", "finish_spot_check"):
        says(section, f"`{tool}(")


def test_the_alert_docstring_names_both_spot_alerts_with_their_severity():
    from tools.notifications import get_pending_alerts
    doc = get_pending_alerts.__doc__
    for row in rows(SKILL, "| type | severity"):
        kind = row[0].strip("`")
        assert kind in doc, kind
        if kind.startswith("spot_"):
            assert f"{kind} [{row[1]}]" in doc, kind


def test_the_type_line_of_the_docstring_lists_each_alert_of_the_table():
    from tools.notifications import get_pending_alerts
    listed = re.search(r"One of: ([a-z_,\s]+)\.", get_pending_alerts.__doc__).group(1)
    assert {t.strip() for t in listed.split(",")} == {r[0].strip("`") for r in rows(SKILL, "| type | severity")}


def test_the_alert_payload_keys_are_the_ones_the_notifications_tool_documents():
    from tools.notifications import get_pending_alerts
    doc = get_pending_alerts.__doc__
    for key in ("run_id", "state", "reason", "stage", "detail", "lift", "print_lift", "frame_score", "job_name"):
        assert key in doc, key
    assert inspect.signature(get_pending_alerts).parameters["clear"].default is True


def test_the_detector_tools_and_defaults_are_the_code():
    from tools import detectors
    for row in rows(SKILL, "| Detector | Set with"):
        fn = getattr(detectors, row[1].strip("`"))
        params = inspect.signature(fn).parameters
        if row[2] == "none":
            assert "sensitivity" not in params, row[0]
        else:
            assert params["sensitivity"].default == "medium", row[0]
        assert params["user_permission"].default is False
    setters = [n for n in dir(detectors) if n.startswith("set_")]
    assert len(setters) == len(rows(SKILL, "| Detector | Set with"))


def test_the_detector_settings_are_named_as_the_code_reads_them():
    from camera import detector
    says(TEXT, detector.URL_ENV)
    says(TEXT, detector.TOKEN_FILE_ENV)


def test_the_light_setting_is_the_key_the_monitor_reads_and_the_guard_refuses():
    from tools import system
    says(TEXT, f"`set_user_pref(name, \"watch_light\", True, user_permission=True)`")
    assert system._LIGHT_KEY_SUFFIX == ":watch_light"
    assert "user_permission=True" in TEXT and "permission_required" in TEXT
    assert 'get_pref(f"{self.name}:watch_light") is not True' in inspect.getsource(jm._PrinterMonitor._maybe_light_on)


def test_the_files_the_watch_keeps_are_the_files_the_monitor_writes():
    says(SCORING_TEXT, "`failure_watch_<printer>.json`")
    says(SCORING_TEXT, "`job_health_<printer>.json`")
    says(SCORING_TEXT, "`failure_watch_<printer>.jpg`")
    assert jm._memory_path("P").name == "failure_watch_P.json"
    assert jm._persist_path("P").name == "job_health_P.json"
    assert jm._picture_path("P").name == "failure_watch_P.jpg"


def test_the_stage_gate_is_the_activity_stage_set():
    says(SCORING_TEXT, "1 to 58, 70 to 77 and 245 to 247")
    assert failure_view._ACTIVITY_STAGES == (
        frozenset(range(1, 59)) | frozenset(range(70, 78)) | frozenset(range(245, 248)))


def test_both_pages_say_it_knows_only_a_tangle():
    readme = (ROOT / "README.md").read_text()
    for page, head in ((SKILL, "## Its limits"), (readme, "### What it cannot do")):
        part = " ".join(page.split(head + "\n", 1)[1].split("\n## ")[0].split("\n### ")[0].split())
        for phrase in ("a tangle of loose filament", "A part that came loose", "the state reads `clear`",
                       "the printer's own detectors on"):
            assert phrase in part, (head, phrase)
    limits = " ".join(SKILL.split("## Its limits\n", 1)[1].split("\n## ")[0].split())
    assert "never call a print failing from one picture" in limits


def test_the_tool_the_route_and_the_chart_say_it_knows_only_a_tangle():
    import api_server
    from tools import camera, charts
    tool = " ".join(camera.analyze_active_job.__doc__.split())
    assert "knows only a tangle of loose filament. A part that came loose" in tool
    assert "then the state reads ``clear``: look at the picture too" in tool
    routes = " ".join(inspect.getsource(api_server).split())
    assert "knows only a tangle of loose filament: a part that came loose can still read clear" in routes
    assert "The detector knows a tangle, not its cause." in charts._DRIVER_CAPTION
    for module in (camera, charts, api_server):
        assert "knows failure" not in inspect.getsource(module), module.__name__


def test_documented_errors_exist():
    from tools import camera, system
    src = inspect.getsource(camera) + inspect.getsource(system)
    for row in rows(SKILL, "| Answer | Meaning"):
        code = row[0].strip("`")
        assert f'"{code}"' in src, code


def test_no_old_field_or_name_is_left_in_the_skills():
    skills = TEXT + SCORING_TEXT + " ".join(CHART_SKILL.split()) + " ".join(HISTORY.split())
    for old in ("verdict", "anomaly", "strand_score", "diff_score", "hot_pct", "success_pct", "success_probability",
                "decision_confidence", "stable_verdict", "health_escalated", "health_recovered", "composite",
                "no_images", "analysis_failed", "factor_contributions", "radar", "success_probability"):
        assert old not in skills, old


def test_both_pages_say_what_a_restart_in_the_middle_of_a_print_does():
    says(TEXT, "a loss or a failure that still holds is told again, and one that no longer holds is taken back")
    says(SCORING_TEXT, "`watch_restored` after six judged pictures in a row, `failure_cleared` after six calm ones, "
                       f"the first of them the {fw.START_FRAMES}th of the new count")
    assert fw.RUN_FRAMES == 6
    says(SCORING_TEXT, "while the latch is set or while a failure told before a restart is still to be taken back")
    says(SCORING_TEXT, "whether a loss or a failure was told and not yet taken back")
    says(" ".join((ROOT / "PRIVACY.md").read_text().split()), "the run and which warnings were told about it")


if __name__ == "__main__":
    import traceback

    failed = 0
    for tname, fn in sorted(globals().items()):
        if tname.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {tname}")
            except Exception:
                failed += 1
                print(f"FAIL {tname}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
