"""skills/flow-tile-judge states limits, formulas and error words; each is compared with photo/ and its tools.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_flow_tile_judge.py
"""

import inspect
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from photo import source, standard as std, tiles, tower, tower_build  # noqa: E402
from tools import _registry, calibration_photos as tool, print_tuning  # noqa: E402

FOLDER = ROOT / "skills" / "flow-tile-judge"
MAIN = (FOLDER / "SKILL.md").read_text()
TOWER = (FOLDER / "references" / "max-flow-tower.md").read_text()
CAMERA = (FOLDER / "references" / "printer-camera.md").read_text()


def _flat(text):
    return " ".join(text.split())


def test_the_limits_are_the_codes_own():
    text = _flat(MAIN)
    for want in (
        f"| size | {std.FULL_LINE_PX:g} pixels per printed line |",
        f"| sharpness | line detail of {std.SOFT:g} |",
        f"| contrast | dark seams over {std.DARK_WORKS * 100:g}% of the most open tile |",
        f"brightest tile within {std.SHEEN_RATIO:g} times the darkest",
        f"scales within {std.MAX_TILT:g} times of each other",
        f"when over {std.MAX_CLIP * 100:g}% of it is blown out",
        f"it has under {std.MIN_LINE_PX:g} pixel per printed line",
        f"{std.FACE_MM[0]:g} x {std.FACE_MM[1]:g} mm rectangle",
        f"Even the best tile has over {std.CLOSED_DARK * 100:g}% of its face in open seams",
        f"a rank correlation of {std.TREND:g} or more over {std.TREND_TILES} or more tiles",
    ):
        assert want in text, want


def test_the_checks_in_the_table_are_the_ones_graded_in_that_order():
    m = {"line_px": 9, "tilt": 1, "median": 0.3, "clipped": 0, "dark": 0.4, "rough": 0.4, "sharp": 1}
    names = [c["check"] for c in std.grade({"0": m, "5": m})[1]]
    rows = [r.split("|")[1].strip() for r in MAIN.split("| Check |")[1].split("\n\n")[0].splitlines()[2:]]
    assert rows == names, (rows, names)
    assert std.grade({"0": m, "5": m})[0] == "full"
    for weak, value in (("line_px", 3), ("sharp", 0.2), ("dark", 0.05)):
        assert std.grade({k: m | {weak: value} for k in ("0", "5")})[0] == "narrow", weak
    for caution, value in (("tilt", 3),):
        assert std.grade({k: m | {caution: value} for k in ("0", "5")})[0] == "full", caution


def test_the_ratio_example():
    assert "Old 0.98 and pick `5` gives 1.029" in MAIN and tiles.new_ratio(0.98, "5") == 1.029


def test_the_tower_numbers():
    text = _flat(TOWER)
    assert f"Line width is nozzle x 1.75, layer height is nozzle x {tower.LAYER_PER_NOZZLE:g}" in text
    assert f"less {tower.MARGIN:g}%" in text and f"over {tower.MARKS_OFF:g} layers" in text
    assert f"every {tower.MARK_MM:g} mm" in text
    layers = tower.nominal_flow(55, 86, 1, 0.6)
    assert abs(layers[-1][1] - (86 - 55 + 1) / 1) < 0.5, layers[-1]


def test_the_calls_shown_match_the_tools():
    for text, fn in ((MAIN, tool.judge_flow_tiles), (TOWER, tool.judge_flow_tower)):
        call = re.search(rf"`{fn.__name__}\((.*)\)`", text).group(1)
        names = set(re.findall(r"(?<![\w\"])(\w+)=", call))
        assert len(names) >= 4 and names <= set(inspect.signature(fn).parameters), names


BUILD = ("plan_calibration_tower", "apply_slice_settings", "ramp_flow_tower", "read_flow_tower")


def test_the_build_section_names_tools_that_exist_with_calls_that_fit():
    section = TOWER.split("## Build the tower with no slicer window")[1].split("\n## ")[0]
    registered = {fn.__name__ for fn in _registry.registered_tools()}
    for name in BUILD:
        assert name in registered and f"`{name}`" in _flat(MAIN), name
        calls = re.findall(rf"`{name}\((.*?)\)`", section)
        assert calls, name
        for call in calls:
            args = [a.strip() for a in call.split(",")]
            inspect.signature(getattr(print_tuning, name)).bind(*args)
    assert "BambuStudio --slice 1 --outputdir OUT --export-3mf tower.gcode.3mf flow.planned.3mf" in section
    assert "`flow.planned.3mf`" in _flat(section) and "`tower.ramped.gcode.3mf`" in section


def test_the_build_section_states_what_the_code_does():
    section = TOWER.split("## Build the tower with no slicer window")[1].split("\n## ")[0]
    call = re.search(r"`plan_calibration_tower\((.*?)\)`", section).group(1)
    got = print_tuning.plan_calibration_tower(*(eval(a) for a in call.split(", ")))  # noqa: S307
    assert (got["layers"], got["height_mm"], got["start_mm3s"], got["end_mm3s"]) == (63, 30.24, 3, 12), got
    table = section.split("| Field | Must be |")[1].split("\n\n")[0]
    fields = re.findall(r"^\| `(\w+)` \|", table, re.M)
    assert fields == ["straight", "start_mm3s", "end_mm3s", "clump_check", "prime_tower", "timelapse"], fields
    for name in fields:
        assert f'"{name}"' in inspect.getsource(tower_build.check), name
    assert f"at layer {tower_build.CHECK_FROM}" in table


def test_the_tile_build_section_states_what_the_code_does():
    section = MAIN.split("## Build the tiles with no slicer window")[1].split("\n## ")[0]
    text = _flat(section)
    call = re.search(r"`build_flow_rate_tiles\((.*?)\)`", section).group(1)
    inspect.signature(print_tuning.build_flow_rate_tiles).bind(*(a.strip() for a in call.split(",")))
    assert "build_flow_rate_tiles" in {fn.__name__ for fn in _registry.registered_tools()}
    doc = _flat(inspect.getdoc(print_tuning.build_flow_rate_tiles))
    for want in ("calib/filament_flow/flowrate-test-pass1.3mf", "flowrate-test-pass2.3mf", "from back to front"):
        assert want in text and want in doc, want
    assert "with one object" in text and "one object" in inspect.getsource(tower_build.flow_tiles)
    assert "`mat.flow_tiles.3mf`" in text and '.flow_tiles.3mf"' in inspect.getsource(print_tuning.build_flow_rate_tiles)
    assert "1 + label / 100" in text and "1 + tile['percent'] / 100" in inspect.getsource(tower_build.flow_tiles)
    assert "BambuStudio --slice 1 --outputdir OUT --export-3mf tiles.gcode.3mf mat.flow_tiles.3mf" in section
    assert "`Metadata/slice_info.config`" in text and "flow dynamics calibration off" in text
    assert "`apply_slice_settings`" in text and "apply_slice_settings" in {fn.__name__ for fn in _registry.registered_tools()}
    source = inspect.getsource(tower_build.flow_tiles)
    assert "nozzle_temperature" not in source and "filament_max_volumetric_speed" not in source


def test_the_example_box_has_the_shape_of_a_face():
    x0, y0, x1, y1 = map(int, re.search(r'"-5": \[(\d+), (\d+), (\d+), (\d+)\]', MAIN).groups())
    assert abs((x1 - x0) / (y1 - y0) - std.FACE_MM[0] / std.FACE_MM[1]) < 0.05


def test_the_error_words_are_the_ones_raised():
    code = " ".join(inspect.getsource(m) for m in (source, std, tiles, tool))
    for words in ("no file named", "is not a picture this server can read", "is not inside the", "do not go around the face", "is not one of the tiles"):
        assert words in code, words
        assert words.removeprefix("is ") in _flat(MAIN), words


def test_the_photo_skill_ties_to_no_device():
    for text in (MAIN, TOWER, CAMERA):
        assert "adb" not in text.lower() and "pixel phone" not in text.lower()


def test_the_photo_step_reports_the_light_as_the_skill_says():
    from tools import calibration_photos as photos
    assert "`chamber_light_on`" in CAMERA and "`warning`" in CAMERA
    assert '"chamber_light_on"' in photos.capture_photo.__doc__
    assert "says whether the chamber light was on" in MAIN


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
