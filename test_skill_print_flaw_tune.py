"""skills/print-flaw-tune states limits, a call, error words and a worked case; each is compared with photo/stops.py and its tool.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_print_flaw_tune.py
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

from photo import source, stops  # noqa: E402
from tools import files, print_tuning as tool  # noqa: E402

MAIN = (ROOT / "skills" / "print-flaw-tune" / "SKILL.md").read_text()

GCODE = """M83
; Z_HEIGHT: 1
G1 X0 Y0 F600
G1 X10 Y0 E1
G1 X11 Y0 E-.5
G1 E-.5
G1 X13 Y0
G1 E1
G1 X20 Y0 E.7
G1 X100 Y0
G1 X120 Y0 E2
G1 E-1
G1 X130 Y0
G1 E1
G1 X140 Y0 E1
"""
BOX = [0, -1, 50, 1]


def _flat(text):
    return " ".join(text.split())


def test_a_stop_is_one_pull_back_with_its_wipe_and_travel():
    assert "A **stop** is one pull back with its wipe and travel, up to the push that ends it." in _flat(MAIN)
    got = stops.compare(GCODE, BOX)
    assert got["area"]["stops"] == 1 and got["area"]["short_hop_stops"] == 1, got
    assert got["rest"]["stops"] == 1 and got["rest"]["short_hop_stops"] == 0, got
    assert got["area"]["filament_mm_per_mm"] == 0.1 and got["plastic_ratio"] == 1.0, got
    assert got["area"]["mm_per_s"] == 10.0, got


def test_the_height_range_limits_the_count():
    two = GCODE + "; Z_HEIGHT: 2\nG1 X0 Y0\nG1 X10 Y0 E1\nG1 E-1\nG1 X12 Y0\nG1 E1\nG1 X20 Y0 E1\n"
    assert stops.compare(two, BOX)["area"]["stops"] == 2
    assert stops.compare(two, BOX, z_high=1)["area"]["stops"] == 1
    assert "`z_high=0` means the top" in MAIN


def test_the_table_limits_are_the_codes_own():
    text = _flat(MAIN)
    assert f"| `more plastic` | `plastic_ratio` is {stops.MORE_PLASTIC:g} or more |" in text
    assert f"| `starts and stops` | `stop_ratio` is {stops.MANY_STOPS:g} or more |" in text
    assert "| `not the path` | neither |" in text
    assert stops.points_to(stops.MANY_STOPS, 1.0, 9) == "starts and stops"
    assert stops.points_to(stops.MANY_STOPS - 0.1, 1.0, 9) == "not the path"
    assert stops.points_to(None, 1.0, 9) == "starts and stops" and stops.points_to(None, 1.0, 0) == "not the path"
    assert stops.points_to(9.0, stops.MORE_PLASTIC, 9) == "more plastic"
    assert stops.points_to(9.0, stops.MORE_PLASTIC - 0.01, 9) == "starts and stops"


def test_the_worked_case_reads_as_the_table_says():
    case = MAIN.split("## Worked case")[1]
    ratio, plastic = float(re.search(r"`stop_ratio` ([\d.]+)", case).group(1)), float(re.search(r"`plastic_ratio` ([\d.]+)", case).group(1))
    area, rest = (float(v) for v in re.search(r"([\d.]+) per metre, against ([\d.]+) per metre", case).groups())
    assert round(area / rest, 1) == ratio
    assert f"`points_to` was `{stops.points_to(ratio, plastic, 1442)}`" in case


def test_the_call_shown_matches_the_tool_and_its_default():
    call = re.search(r"`compare_gcode_stops\((.*)\)`", MAIN).group(1)
    names = set(re.findall(r"(?<![\w\"])(\w+)=", call))
    params = inspect.signature(tool.compare_gcode_stops).parameters
    assert len(names) >= 4 and names <= set(params), names
    assert f"short_hop_mm={params['short_hop_mm'].default:g}" in call and stops.SHORT_HOP_MM == params["short_hop_mm"].default


def test_the_tools_named_exist():
    table = MAIN.split("| Tool |")[1].split("\n\n")[0]
    names = re.findall(r"^\| `(\w+)`", table, re.M)
    assert names == ["compare_gcode_stops", "get_project_info", "get_plate_topview"], names
    for name in names[1:]:
        assert callable(getattr(files, name)), name
    assert "bbox_objects" in inspect.getdoc(files.get_project_info)


def test_a_sliced_3mf_gives_its_plate():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Metadata/plate_2.gcode", GCODE)
    assert stops.gcode_text(buf.getvalue(), 2) == GCODE and stops.gcode_text(GCODE.encode()) == GCODE


def test_the_error_words_are_the_ones_raised():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Metadata/plate_2.gcode", GCODE)
    cases = (
        ("has no Metadata/plate_", lambda: stops.gcode_text(buf.getvalue(), 1)),
        ("neither G-code nor a 3MF", lambda: stops.gcode_text(b"PK not a zip")),
        ("box is four numbers", lambda: stops.compare(GCODE, [5, 0, 1, 1])),
        ("box is four numbers", lambda: stops.compare(GCODE, "wide")),
        ("has no M83 line", lambda: stops.compare(GCODE.replace("M83\n", ""), BOX)),
        ("no filament is laid", lambda: stops.compare(GCODE, [900, 900, 901, 901])),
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


def test_the_tool_answers_with_an_error_dict():
    got = tool.compare_gcode_stops("no-such-file.gcode", BOX)
    assert set(got) == {"error"} and "no file named" in got["error"], got
    assert "plate is a whole number" in tool.compare_gcode_stops("x.gcode", BOX, plate=0)["error"]


def test_the_slicer_setting_names_are_spelled_once_each_way():
    for name in ("retraction_minimum_travel", "wall_loops", "wall_generator", "layer_change_gcode", "retraction_length"):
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
