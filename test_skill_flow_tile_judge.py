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

from photo import source, standard as std, tiles, tower  # noqa: E402
from tools import calibration_photos as tool  # noqa: E402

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
