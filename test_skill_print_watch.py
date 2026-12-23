"""Pins the numbers, enum values and limits of skills/print-watch to the code.

Each test reads the skill text and asks the code for the same value, so either side drifting turns it
red. Nothing here touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_print_watch.py
"""

import inspect
import re
import sys
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import notifications as alerts  # noqa: E402
from camera import job_analyzer as ja  # noqa: E402
from camera import job_monitor as jm  # noqa: E402

SKILL_DIR = ROOT / "skills" / "print-watch"
SKILL = (SKILL_DIR / "SKILL.md").read_text()
SCORING = (SKILL_DIR / "references" / "scoring.md").read_text()
TEXT = " ".join(SKILL.split())
SCORING_TEXT = " ".join(SCORING.split())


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


def fail_p(score=0.0, stable="clean", **over):
    ctx = {"progress_pct": 0, "printer_series": "P1", "has_chamber": True, "active_filament": {"type": "PLA"}}
    ctx.update(over)
    return ja.compute_failure_probability(score, 0.08, 0.20, ctx, stable)[0]


def test_frontmatter_length_and_link():
    front = SKILL.split("---")[1].strip().splitlines()
    assert [line.split(":")[0] for line in front] == ["name", "description"]
    assert front[0] == "name: print-watch"
    assert len(front[1].split(":", 1)[1].strip()) < 900
    assert len(SKILL.splitlines()) < 250
    assert "references/scoring.md" in SKILL


def test_every_tool_named_is_registered():
    from tools._registry import ANNOTATIONS
    verbs = r"(?:get|set|open|analyze|view|pause|stop|skip)_[a-z0-9_]+"
    named = set(re.findall(rf"`({verbs})[`(]", SKILL))
    assert len(named) > 15
    assert not named - set(ANNOTATIONS), named - set(ANNOTATIONS)


def test_monitor_timing_and_window():
    says(TEXT, f"Full analysis every {jm.ANALYZE_INTERVAL} s")
    says(TEXT, f"pre-check every {jm.PRECHECK_INTERVAL} s")
    says(TEXT, f"at least {jm.PRECHECK_HOT_PCT_TRIGGER:.0%} of the air zone is brighter than {ja._THRESH_BRIGHT}")
    pre = inspect.getsource(jm._PrinterMonitor._run_precheck)
    assert f"brightness > {ja._THRESH_BRIGHT}" in pre
    mon = jm._PrinterMonitor("skill-test-nobody")
    says(TEXT, f"last {mon._confidence_window.maxlen} verdicts, at least 3; a tie takes the worse")
    says(TEXT, f"the {mon._health_history.maxlen}-record history")
    assert jm._stable_verdict(deque(["clean"] * 2)) is None
    assert jm._stable_verdict(deque(["clean", "clean", "critical", "critical"])) == "critical"
    assert ja._REFERENCE_TTL == 600
    says(TEXT, f"kept at most {ja._REFERENCE_TTL // 60} minutes")


def test_states_and_stage_gate():
    assert jm._ACTIVE_STATES == {"RUNNING", "PAUSE"}
    says(TEXT, "only in gcode_state RUNNING or PAUSE")
    for state in jm._IDLE_STATES - {""}:
        assert state in TEXT, state
    gated = {n for n in range(-5, 400) if ja.is_stage_gated(n)}
    assert gated == set(range(1, 59)) | set(range(70, 78)) | set(range(245, 248))
    says(TEXT, "codes 1-58, 70-77, 245-247")


def test_air_zone():
    assert (ja._AIR_TOP, ja._AIR_BOTTOM, ja._AIR_LEFT, ja._AIR_RIGHT) == (0.0, 0.4, 0.1, 0.9)
    says(TEXT, "top 40% of the frame, between 10% and 90% of its width")


def test_thresholds_by_sensitivity():
    table = {r[0].split(",")[0]: (float(r[1]), float(r[2])) for r in rows(SKILL, "| Spaghetti detector setting")}
    from bpm.bambutools import DetectorSensitivity
    assert set(table) == {s.value for s in DetectorSensitivity}
    for level, want in table.items():
        ctx = {"detectors": {"spaghetti_detector": {"enabled": True, "sensitivity": level}}}
        assert ja._spaghetti_weights(ctx)[2:] == want, level
        ctx["detectors"]["spaghetti_detector"]["enabled"] = False
        assert ja._spaghetti_weights(ctx)[2:] == table["medium"]


def test_weights_and_strand_caps():
    base = {r[0]: float(r[1]) for r in rows(SCORING, "| Signal | Base weight")}
    src = inspect.getsource(ja._spaghetti_weights)
    for key, val in base.items():
        assert f'"{key}": {val:.2f}' in src, key
    caps = [float(r[1]) for r in rows(SCORING, "| Nozzle (mm)")]
    got = [ja._spaghetti_weights({"nozzle_diameter_mm": d, "printer_series": "P1"})[1] for d in (0.2, 0.4, 0.6, 0.8)]
    assert got == caps
    for series, mod in (("H2", 1.15), ("X1", 1.15), ("A1", 0.85)):
        assert abs(ja._spaghetti_weights({"nozzle_diameter_mm": 0.4, "printer_series": series})[1] - 0.5 * mod) < 1e-9
    body = inspect.getsource(ja._analyse_spaghetti)
    assert "max(score, 0.05)" in body
    assert ja._signal_ranges("P1", 0.5) == {"diff": (0.0, 1.0), "strand": (0.0, 0.5), "edge": (0.0, 0.3),
                                            "local_var": (ja._TEXTURE_FLOOR, ja._TEXTURE_FULL), "hot_pct": (0.0, 1.0)}
    h2 = {r[0]: (float(r[1]), float(r[2])) for r in rows(SCORING, "| H2 signal")}
    assert ja._signal_ranges("H2", 0.5) == h2
    says(SCORING_TEXT, f"(mean 8x8 standard deviation - {ja._TEXTURE_FLOOR:g}) / {ja._TEXTURE_FULL - ja._TEXTURE_FLOOR:g}")


def _score(frame):
    h, w = frame.shape[:2]
    return ja._analyse_spaghetti(frame, None, w, h, {"progress_pct": 50})[0]


def test_texture_counts_only_above_what_a_normal_frame_shows():
    """A quiet frame gains nothing from the texture term, a tangled one does."""
    import numpy as np
    rng = np.random.default_rng(1)
    share = ja._spaghetti_weights({"progress_pct": 50})[0]["local_var"]

    def textured(sd):
        return np.clip(rng.normal(90, sd, (200, 300)), 0, 255).astype(np.uint8)[..., None].repeat(3, axis=2)

    def without_term(frame):
        full, ja._TEXTURE_FULL = ja._TEXTURE_FULL, 1e9
        try:
            return _score(frame)
        finally:
            ja._TEXTURE_FULL = full

    quiet, tangled = textured(16), textured(45)
    assert _score(quiet) == without_term(quiet)
    assert _score(tangled) - without_term(tangled) > share * 0.4


def _score_signals(series, **signals):
    """Score a flat frame whose five signals are forced, through the real scoring code."""
    import numpy as np
    zone = (slice(0, 80), slice(30, 270))
    frame = np.zeros((200, 300, 3), np.uint8)
    ref = np.zeros_like(frame)
    ref[zone] = round(signals["diff"] * 255)
    lit = round(signals["hot_pct"] * 80)
    frame[:lit, 30:270] = 121
    ref[:lit, 30:270] = 121 + round(signals["diff"] * 255)
    kernels = ja._apply_kernel
    n = []

    def fake(_img, _kernel):
        n.append(1)
        s, e = signals["strand"], signals["edge"]
        return np.full((80, 240), s if len(n) == 1 else (4 * e - s) / 3, np.float32)
    ja._apply_kernel = fake
    try:
        return ja._analyse_spaghetti(frame, ref, 300, 200, {
            "printer_series": series, "progress_pct": 50, "nozzle_diameter_mm": 0.6})[0]
    finally:
        ja._apply_kernel = kernels


def test_a_normal_h2_frame_is_clean_and_a_tangle_is_not():
    """The highest readings of a good H2D print stay under the most sensitive warning line."""
    seen = {r[0]: float(r[3]) for r in rows(SCORING, "| H2 signal")}
    seen.pop("local_var")
    assert _score_signals("H2", **seen) < 0.06
    assert _score_signals("P1", **seen) > 0.08, "other series still count from zero"
    tangle = {"diff": 0.19, "strand": 0.293, "edge": 0.095, "hot_pct": 0.36}
    assert _score_signals("H2", **tangle) >= 0.20
    for key, low in (("diff", 0.0), ("strand", 0.10), ("edge", 0.03), ("hot_pct", 0.0)):
        quiet = {"diff": 0.0, "strand": 0.10, "edge": 0.03, "hot_pct": 0.0}
        at_start = dict(quiet, **{key: ja._SCENE_RANGES["H2"][key][0] - 0.004})
        assert _score_signals("H2", **at_start) < 0.01, (key, low)


def test_weight_modifiers():
    def ratio(key, other, **ctx):
        base = ja._spaghetti_weights({"printer_series": "UNKNOWN"})[0]
        new = ja._spaghetti_weights({"printer_series": "UNKNOWN", **ctx})[0]
        return round((new[key] / new[other]) / (base[key] / base[other]), 4)

    def colour(hexa):
        return {"active_filament": {"type": "PLA", "color": hexa}}

    change = {r[0]: r[1] for r in rows(SCORING, "| Condition | Change")}
    for cond, ctx in (
        ("filament luminance under 64", colour("#000000")),
        ("luminance 64-127", colour("#606060")),
        ("luminance 192 and up", colour("#ffffff")),
        ("A1 series", {"printer_series": "A1"}),
        ("chamber light on", {"is_chamber_light_on": True}),
        ("door or lid open", {"is_chamber_door_open": True}),
    ):
        assert ratio("hot_pct", "strand", **ctx) == float(change[cond].split("x")[1]), cond
    for cond, ctx in (("progress under 5%", {"progress_pct": 1}), ("speed SPORT", {"speed_level": "SPORT"}),
                      ("speed LUDICROUS", {"speed_level": "LUDICROUS"})):
        base_ctx = {"progress_pct": 50, "printer_series": "UNKNOWN"}
        a = ja._spaghetti_weights(base_ctx)[0]
        b = ja._spaghetti_weights({**base_ctx, **ctx})[0]
        assert round((b["diff"] / b["strand"]) / (a["diff"] / a["strand"]), 4) == float(change[cond].split("x")[1]), cond
    says(SCORING_TEXT, "stage " + ", ".join(str(n) for n in sorted(ja._DIFF_SUPPRESS_STAGES)))
    assert ja._HOT_SUPPRESS_STAGES == {17}


def test_material_and_humidity_tables():
    curve = {"front": "front_loaded", "distributed": "distributed", "mixed": "mixed"}
    got = {r[0]: (float(r[1]), float(r[2]), int(r[3]), curve[r[4]]) for r in rows(SCORING, "| Material | Enclosed")}
    assert got.pop("anything else") == ja._MATERIAL_DEFAULT
    assert got == ja._MATERIAL_PROFILES
    hum = {int(r[0]): [float(v) for v in r[1:]] for r in rows(SCORING, "| Tier | 0")}
    assert hum == ja._HYGRO_PENALTY
    assert fail_p(active_filament={"type": "PCTG"}) == fail_p(active_filament={"type": "PC"})
    assert fail_p(active_filament={"type": "PA6-GF"}) == fail_p(active_filament={"type": "PA"})


def test_hazard_and_series():
    for progress, left in rows(SCORING, "| Progress | Hazard"):
        pct = float(progress.split("%")[0])
        assert abs(ja._hazard_remaining(pct, "front_loaded") - float(left)) < 1e-9, progress
    ref = fail_p(progress_pct=0, stable="critical", score=0.08)
    for series, mult in rows(SCORING, "| Series | Multiplier"):
        got = fail_p(stable="critical", score=0.08, printer_series=series.split(",")[0])
        assert abs(got / ref - float(mult)) < 0.01, series


def test_camera_ratio_environment_stability_settings():
    one = dict(stable="critical", active_filament={"type": "PLA"}, has_chamber=False)
    base = fail_p(0.08, **one) / 1.5
    for score, lr in ((0.0, 0.30), (0.04, 0.5), (0.20, 3.0), (1.0, 8.0)):
        assert abs(fail_p(score, **one) / base - lr) < 0.01, (score, lr)
    env = {r[0]: float(r[1]) for r in rows(SCORING, "| Condition | Multiplier")}
    for cond, ctx in (("nozzle within 3 C of target", {"nozzle_temp": 220, "nozzle_target": 220}),
                      ("nozzle more than 10 C off", {"nozzle_temp": 200, "nozzle_target": 220}),
                      ("bed more than 5 C off", {"bed_temp": 52, "bed_target": 60}),
                      ("bed more than 10 C off", {"bed_temp": 40, "bed_target": 60})):
        assert abs(fail_p(0.08, **one, **ctx) / fail_p(0.08, **one) - env[cond]) < 0.01, cond
    for cond, material, temp in (("ABS, ASA, PA, PC family with chamber under 30 C", "ABS", 25),
                                 ("PLA family with chamber over 50 C", "PLA", 55)):
        mat = {**one, "active_filament": {"type": material}}
        assert abs(fail_p(0.08, chamber_temp=temp, **mat) / fail_p(0.08, **mat) - env[cond]) < 0.01, cond
    stab = [float(r[1]) for r in rows(SCORING, "| Stable verdict")]
    for verdict, score, want in ((None, 0.10, stab[0]), ("clean", 0.10, stab[1]), ("warning", 0.10, stab[2]),
                                 ("warning", 0.19, stab[3]), ("critical", 0.19, stab[4])):
        assert abs(fail_p(score, verdict) / fail_p(score, "critical") - want) < 0.01, (verdict, score)
    one["active_filament"] = {"type": "PC"}  # humidity tier 3, so the brim row's tier term shows
    plain = fail_p(0.08, **one)
    for ps, want in (({"brim_type": "no_brim", "wall_loops": "3", "sparse_infill_density": "25%"}, 1.10 + 3 * 0.05),
                     ({"brim_type": "mouse_ear", "wall_loops": "3", "sparse_infill_density": "25%"}, 0.92),
                     ({"brim_type": "outer", "wall_loops": "1", "sparse_infill_density": "25%"}, 1.15)):
        assert abs(fail_p(0.08, print_settings=ps, **one) / plain - want) < 0.01, ps
    says(SCORING_TEXT, "| no brim | 1.10 + 0.05 x humidity tier |")


def test_every_slicer_setting_the_library_delivers_counts():
    """Under the names and in the text form bpm's slicer_settings uses."""
    from bpm import bambuproject
    documented = bambuproject.ProjectInfo.__doc__ or ""
    source = inspect.getsource(bambuproject)
    neutral = {"brim_type": "outer_brim", "enable_support": "0", "support_type": "normal(auto)", "raft_layers": "0",
               "sparse_infill_density": "25%", "wall_loops": "3", "initial_layer_height": "0.2"}
    for key in neutral:
        assert f'"{key}"' in source or f"`{key}`" in documented, key
    table = {r[0]: float(r[1]) for r in rows(SCORING, "| Setting | Multiplier") if "+" not in r[1]}
    base = fail_p(0.2, "critical", print_settings=neutral)
    for label, change in (("raft (replaces the brim rows)", {"raft_layers": "3", "brim_type": "no_brim"}),
                          ("normal supports", {"enable_support": "1"}),
                          ("tree supports", {"enable_support": "1", "support_type": "tree(auto)"}),
                          ("infill under 10%", {"sparse_infill_density": "0%"}),
                          ("infill 10% to under 20%", {"sparse_infill_density": "10%"}),
                          ("infill 40% or more", {"sparse_infill_density": "40%"}),
                          ("first layer 0.25 mm or thicker", {"initial_layer_height": "0.3"}),
                          ("mouse ear brim", {"brim_type": "mouse_ear"}),
                          ("1 wall loop", {"wall_loops": "1"}), ("2 wall loops", {"wall_loops": "2"})):
        got = fail_p(0.2, "critical", print_settings={**neutral, **change}) / base
        assert abs(got - table.pop(label)) < 0.01, (label, got)
    assert not table, table
    # text that is no number falls back to the default instead of raising
    assert fail_p(0.2, "critical", print_settings={**neutral, "wall_loops": "", "raft_layers": None}) > 0


def test_worked_values():
    table = rows(SCORING, "| Material | Progress | Score")
    assert len(table) == 4
    for material, progress, score, stable, want in table:
        got = fail_p(float(score), stable, printer_series="H2", progress_pct=float(progress[:-1]),
                     active_filament={"type": material})
        assert abs(got - float(want)) < 1e-9, (material, progress, got)


def test_confidence_and_fresh_analysis_limits():
    full = {"progress_pct": 50, "ams_humidity": 3, "print_settings": {"a": 1}, "active_filament": {"type": "PLA"}}
    assert ja.compute_decision_confidence(5, False, full) == 1.0
    one = ja.compute_decision_confidence(1, False, full)
    bare = ja.compute_decision_confidence(1, False, {**full, "print_settings": {}})
    says(TEXT, f"tops out at {one:g}** (one sample), {bare:g} without print settings")
    weights = [float(r[1]) for r in rows(SCORING, "| Term | Weight")]
    assert weights == [0.30, 0.25, 0.15, 0.10, 0.10, 0.10]
    assert abs(1.0 - ja.compute_decision_confidence(5, True, full) - weights[1]) < 1e-9
    assert not hasattr(ja.JobStateReport(), "stable_verdict")
    from tools import camera
    fresh = inspect.getsource(camera.analyze_active_job)
    assert "printer_context, stable_verdict=None," in fresh and '"stable_verdict":        None,' in fresh
    says(TEXT, "`analyze_active_job` always returns `stable_verdict` null")
    monitor = inspect.getsource(jm._PrinterMonitor._run_analyze)
    assert "printer_context, stable_verdict=sv," in monitor, "an unknown steady verdict must stay unknown"
    assert abs(fail_p(0.10, "clean") / fail_p(0.10, "critical") - 0.65) < 0.01
    says(TEXT, '"steady clean" discount (x0.65)')
    panel = inspect.getsource(ja._build_health_panel_png)
    assert "comp >= 0.70" in panel and "comp >= 0.50" in panel
    says(TEXT, "labelled CLEAN at 0.70, WARN at 0.50")


def test_alert_types_severities_and_limits():
    src = inspect.getsource(alerts)
    emitted = dict(re.findall(r'_emit\(ps, name, "([a-z_]+)",\s*"([a-z]+)"', src))
    table = {r[0]: r[1] for r in rows(SKILL, "| type | severity")}
    assert table == emitted
    says(TEXT, f"holds {alerts.MAX_ALERTS} per printer")
    says(TEXT, f"at most one per {alerts.HEALTH_DEBOUNCE_S:g} s")
    says(TEXT, f"within {alerts.STAGE_DEBOUNCE_S:g} s are suppressed")
    assert alerts.STAGE_DEBOUNCE_S == alerts.HMS_DEBOUNCE_S
    from tools.notifications import get_pending_alerts
    assert inspect.signature(get_pending_alerts).parameters["clear"].default is True


def test_detector_tools_and_defaults():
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


def test_documented_errors_exist():
    from tools import camera
    src = inspect.getsource(camera)
    for row in rows(SKILL, "| Answer | Meaning"):
        code = row[0].strip("`")
        assert f'"{code}"' in src, code


def test_layer_stall_count_is_as_the_skill_says():
    import tools.state as state_tool
    says(TEXT, "`layer_stall_minutes` | minutes the running print has stayed on one layer")
    says(TEXT, f"null = no telemetry for {jm.TELEMETRY_STALE_S / 60:.0f} minutes, so unknown, not zero")
    says(TEXT, "Also in `get_print_progress`")
    assert '"layer_stall_minutes"' in state_tool.get_print_progress.__doc__
    for fn in (jm._PrinterMonitor._store_gated_result, jm._PrinterMonitor._run_analyze):
        assert '"layer_stall_minutes": self.layer_stall_minutes()' in inspect.getsource(fn), fn.__name__
        assert '"telemetry_age_s": self.telemetry_age_s()' in inspect.getsource(fn), fn.__name__
    says(TEXT, "`telemetry_age_s` | seconds since the printer last sent telemetry")
    says(TEXT, f"over {jm.TELEMETRY_STALE_S:.0f} = the stall count is unknown")
    mon = jm._PrinterMonitor("skill-test-stall")
    assert mon.layer_stall_minutes() is None
    assert mon.telemetry_age_s() is None
    src = inspect.getsource(jm._PrinterMonitor.layer_stall_minutes)
    assert 'self._last_gcode_state != "RUNNING"' in src and "return 0.0" in src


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
