"""skills/temperature-tower states a rule, limits, calls, error words and a worked case; each is compared with photo/temp_tower.py and its tools.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_temperature_tower.py
"""

import inspect
import io
import re
import sys
import types
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from photo import source, stops, temp_tower as tt, tower_build as tb  # noqa: E402
from tools import print_tuning as tool  # noqa: E402

MAIN = (ROOT / "skills" / "temperature-tower" / "SKILL.md").read_text()


def _flat(text):
    return " ".join(text.split())


def _gcode(temps, per_step=3, layer=0.5, tail="M104 S0\n"):
    out, z = ["M83", "M109 S140", f"M104 S{temps[0]}"], 0.0
    for temp in temps:
        for _ in range(per_step):
            z += layer
            out += [f"; Z_HEIGHT: {z:g}", f"M104 S{temp}", "G1 X10 Y0 E1"]
    return "\n".join(out) + "\n" + tail


def _zip(name):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, _gcode([195, 200]))
    return buf.getvalue()


def _case():
    table = MAIN.split("## Worked case")[1].split("| temp_c |")[1].split("\n\n")[0]
    keys = ("temp_c", "z_from", *tt.MARKS)
    rows = [dict(zip(keys, (float(c) if i < 2 else int(c) for i, c in enumerate(re.findall(r"[\d.]+", line)))))
            for line in table.splitlines()[2:]]
    assert len(rows) == 7, rows
    return rows


def test_the_reader_joins_layers_into_steps_and_ignores_the_shutdown_line():
    got = tt.steps(_gcode([195, 200, 205, 210]))
    assert [s["temp_c"] for s in got["steps"]] == [195, 200, 205, 210], got
    assert [s["layers"] for s in got["steps"]] == [3, 3, 3, 3] and got["steps"][1]["z_from"] == 1.5, got
    assert (got["bottom_c"], got["top_c"], got["order"], got["step_c"], got["even_heights"]) == (195, 210, "warmer up", 5, True)
    assert tt.steps(_gcode([230, 225, 220]))["order"] == "cooler up"
    mixed = tt.steps(_gcode([200, 210, 205]))
    assert mixed["order"] == "mixed" and mixed["step_c"] is None, mixed


def test_the_check_table_names_the_fields_the_reader_returns():
    table = MAIN.split("| Field | Must be |")[1].split("\n\n")[0]
    got = tt.steps(_gcode([195, 200]))
    for name in re.findall(r"`(\w+)`", table.replace("`warmer up`", "").replace("`cooler up`", "").replace("`mixed`", "")):
        assert name in got, name
    for word in ("warmer up", "cooler up", "mixed"):
        assert f"`{word}`" in table and f'"{word}"' in inspect.getsource(tt.steps), word


def test_the_clump_check_is_read_from_the_slice_settings():
    text = _gcode([195, 200])
    assert tt.steps(text)["clump_check"] is None
    assert tt.steps("; enable_wrapping_detection = 1\n" + text)["clump_check"] is True
    assert tt.steps("; enable_wrapping_detection = 0\n" + text)["clump_check"] is False
    assert "| `clump_check` | false." in MAIN
    table = MAIN.split("| Setting | Value | Why |")[1].split("\n\n")[0]
    assert re.findall(r"^\| `(\w+)` \| `0` \|", table, re.M) == ["enable_wrapping_detection", "enable_prime_tower", "timelapse_type"]
    assert "enable_wrapping_detection" in inspect.getdoc(tool.read_temperature_tower)


def test_uneven_steps_are_flagged():
    text = "M83\n" + "".join(f"; Z_HEIGHT: {z}\nM104 S{t}\nG1 X1 E1\n" for z, t in ((1, 200), (2, 200), (3, 205), (9, 205)))
    assert tt.steps(text)["even_heights"] is False


def test_the_weights_and_the_tie_rule_are_the_codes_own():
    text = _flat(MAIN)
    w = tt.WEIGHTS
    assert (f"The score is {w['stringing']} x `stringing` + {w['bridge']} x `bridge` + {w['overhang']} x `overhang` + `walls`."
            in text) and w["walls"] == 1
    assert "On a tie the hotter step wins" in text
    even = [dict(temp_c=t, z_from=z, stringing=1, bridge=1, overhang=1, walls=1) for t, z in ((200, 0), (205, 10), (210, 20))]
    assert tt.rank(even)["pick_c"] == 210 and tt.rank(even)["runner_up_c"] == 205


def test_the_flexible_rule_and_its_height_are_the_codes_own():
    text = _flat(MAIN)
    assert (f"the `overhang` and `walls` marks of a step that starts {tt.FLEX_TRUST_MM:g} mm up or higher are not counted"
            in text) and tt.WOBBLE_MARKS == ("overhang", "walls")
    rows = [dict(temp_c=200, z_from=tt.FLEX_TRUST_MM - 0.1, stringing=0, bridge=0, overhang=3, walls=3),
            dict(temp_c=205, z_from=tt.FLEX_TRUST_MM, stringing=0, bridge=0, overhang=3, walls=3)]
    got = {r["temp_c"]: r for r in tt.rank(rows, True)["ranked"]}
    assert got[200]["score"] == 9 and got[200]["not_counted"] == [], got
    assert got[205]["score"] == 0 and got[205]["not_counted"] == ["overhang", "walls"], got
    assert all(r["score"] == 9 for r in tt.rank(rows)["ranked"])


def test_close_and_at_edge_mean_what_the_table_says():
    text = _flat(MAIN)
    assert f"| `close` true | the runner-up is within {tt.CLOSE_SCORE} point |" in text
    assert "| `at_edge` true | the pick is the bottom or top step |" in text
    def rows(a, b, c):
        return [dict(temp_c=t, z_from=z, stringing=s, bridge=0, overhang=0, walls=0) for t, z, s in ((200, 0, a), (205, 10, b), (210, 20, c))]
    mid = tt.rank(rows(2, 0, 2))
    assert (mid["pick_c"], mid["close"], mid["at_edge"]) == (205, False, False), mid
    edge = tt.rank(rows(0, 1, 2))
    assert (edge["pick_c"], edge["at_edge"]) == (200, True), edge
    walls = [dict(temp_c=200, z_from=0, stringing=0, bridge=0, overhang=0, walls=0),
             dict(temp_c=205, z_from=10, stringing=0, bridge=0, overhang=0, walls=tt.CLOSE_SCORE),
             dict(temp_c=210, z_from=20, stringing=0, bridge=0, overhang=1, walls=0)]
    assert tt.rank(walls)["close"] is True and tt.rank(walls[::2])["close"] is False


def test_the_worked_case_ranks_as_the_skill_says():
    case, rows = _flat(MAIN.split("## Worked case")[1]), _case()
    for flexible in (False, True):
        got = tt.rank(rows, flexible)
        pick, runner = got["ranked"][0], got["ranked"][1]
        words = (f"With `flexible={flexible}` the pick is {pick['temp_c']:g} with score {pick['score']} and the runner-up is "
                 f"{runner['temp_c']:g} with score {runner['score']}, {'close' if got['close'] else 'not close'}.")
        assert words in case, words
    assert [r["z_from"] for r in rows] == [round(9.9 * i, 1) for i in range(7)]


def test_the_marks_table_has_the_four_marks_and_four_grades():
    table = MAIN.split("| Mark | 0 | 1 | 2 | 3 |")[1].split("\n\n")[0]
    assert tuple(re.findall(r"^\| `(\w+)`", table, re.M)) == tt.MARKS
    assert all(line.count("|") == 6 for line in table.splitlines()[2:])


def test_the_calls_shown_match_the_tools():
    for name, shown in (("read_temperature_tower", r"`read_temperature_tower\((.*)\)`"), ("rank_temperature_tower", r"`rank_temperature_tower\((.*)\)`")):
        fn = getattr(tool, name)
        params = inspect.signature(fn).parameters
        call = re.search(shown, MAIN).group(1)
        for key, value in re.findall(r"(\w+)=(\w+)", call):
            assert key in params and repr(params[key].default) == value, (name, key, value)
    table = MAIN.split("| Tool |")[1].split("\n\n")[0]
    assert re.findall(r"^\| `(\w+)`", table, re.M) == ["plan_calibration_tower", "apply_slice_settings",
                                                     "read_temperature_tower", "rank_temperature_tower"]


def test_the_error_words_are_the_ones_raised():
    row = dict(temp_c=200, z_from=0, stringing=0, bridge=0, overhang=0, walls=0)
    cases = (
        ("has no Z_HEIGHT lines", lambda: tt.steps("M83\nG1 X1 E1\n")),
        ("this is not a temperature tower", lambda: tt.steps(_gcode([210, 210]))),
        ("two or more steps", lambda: tt.rank([row])),
        ("two or more steps", lambda: tt.rank("hot")),
        ("each step needs", lambda: tt.rank([row, {"temp_c": 205}])),
        ("0 (clean) to 3 (bad)", lambda: tt.rank([row, dict(row, temp_c=205, walls=4)])),
        ("0 (clean) to 3 (bad)", lambda: tt.rank([row, dict(row, temp_c=205, walls=True)])),
        ("is rated twice", lambda: tt.rank([row, dict(row)])),
    )
    for words, call in cases:
        assert f"`{words}`" in MAIN, words
        try:
            call()
        except ValueError as exc:
            assert words in str(exc), (words, exc)
        else:
            raise AssertionError(words)
    assert "`no file named`" in MAIN and "no file named" in inspect.getsource(source.find)
    assert "`neither G-code nor a 3MF`" in MAIN and "`has no Metadata/plate_`" in MAIN
    for words, data in (("has no Metadata/plate_", _zip("Metadata/plate_2.gcode")), ("neither G-code nor a 3MF", b"PK not a zip")):
        try:
            stops.gcode_text(data, 1)
        except ValueError as exc:
            assert words in str(exc), (words, exc)
        else:
            raise AssertionError(words)


def test_the_tools_answer_with_an_error_dict():
    got = tool.read_temperature_tower("no-such-file.gcode")
    assert set(got) == {"error"} and "no file named" in got["error"], got
    assert tt.steps(stops.gcode_text(_zip("Metadata/plate_1.gcode")))["top_c"] == 200
    assert "`plate is a whole number`" in MAIN
    assert "plate is a whole number" in tool.read_temperature_tower("x.gcode", plate=0)["error"]
    assert "two or more steps" in tool.rank_temperature_tower([])["error"]
    good = tool.rank_temperature_tower(_case(), flexible=True)
    assert good["pick_c"] == 210 and "error" not in good


def test_the_plan_shown_is_the_plan_made():
    text = _flat(MAIN)
    call = re.search(r"`plan_calibration_tower\((.*?)\)`", MAIN).group(1)
    got = tool.plan_calibration_tower(*(eval(a) for a in call.split(", ")))  # noqa: S307
    assert (got["bottom_c"], got["top_c"]) == (195, 210), got
    assert got["layer_change_gcode"] == re.search(r"`(M104 S\{.+?\})`", MAIN).group(1)
    table = MAIN.split("| Setting | Value | Why |")[1].split("\n\n")[0]
    for key, value in re.findall(r"^\| `(\w+)` \| `(\w+)` \|", table, re.M):
        assert got["settings"][key] == value, key
    assert f"in steps of {tb.DEFAULT_STEP_C} C unless you pass `step`" in text
    assert got["settings"]["brim_type"] == "outer_only" and f"a {got['settings']['brim_width']} mm outer brim" in text
    params = list(inspect.signature(tool.apply_slice_settings).parameters)
    assert "`apply_slice_settings(\"tower.3mf\", settings, layer_change_gcode)`" in MAIN
    assert params == ["project_file", "settings", "layer_change_gcode"]
    assert "`tower.planned.3mf`" in MAIN and "`missing`" in MAIN
    assert "BambuStudio --slice 1 --outputdir OUT --export-3mf tower.gcode.3mf tower.planned.3mf" in MAIN


def test_the_gcode_line_shown_sets_the_steps_it_says():
    line = re.search(r"`M104 S\{(.+?)\}`", MAIN).group(1)
    temps = [eval(line, {"int": int, "layer_z": z}) for z in (0.3, 10.0, 10.3, 39.9)]  # noqa: S307
    assert temps == [195, 195, 200, 210], temps
    for name in ("layer_change_gcode", "nozzle_temperature", "nozzle_temperature_initial_layer"):
        assert f"`{name}`" in MAIN, name


if __name__ == "__main__":
    import traceback

    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and isinstance(fn, types.FunctionType):
            try:
                fn()
                print(f"ok   {name}")
            except Exception:
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
