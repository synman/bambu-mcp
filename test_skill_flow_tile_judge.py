"""skills/flow-tile-judge states limits, formulas and error words; each is compared with photo/ and its tools.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_flow_tile_judge.py
"""

import inspect
import re
import sys
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import test_tower_build as fixtures  # noqa: E402
from camera import plate_view  # noqa: E402
from camera.protocol import TCP_TLS_MODELS  # noqa: E402
from photo import fade, light, source, standard as std, tiles, tower, tower_build  # noqa: E402
from tools import _registry, calibration_photos as tool, camera as cam, print_tuning  # noqa: E402

FOLDER = ROOT / "skills" / "flow-tile-judge"
MAIN = (FOLDER / "SKILL.md").read_text()
TOWER = (FOLDER / "references" / "max-flow-tower.md").read_text()
CAMERA = (FOLDER / "references" / "printer-camera.md").read_text()
SPEED = (FOLDER / "references" / "speed-plate.md").read_text()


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
    assert "with one object" in text and "one object" in inspect.getsource(tower_build._tile_project)
    assert "`mat.flow_tiles.3mf`" in text and '"flow_tiles"' in inspect.getsource(print_tuning.build_flow_rate_tiles)
    assert "1 + label / 100" in text and "1 + tile['percent'] / 100" in inspect.getsource(tower_build.flow_tiles)
    assert "BambuStudio --slice 1 --outputdir OUT --export-3mf tiles.gcode.3mf mat.flow_tiles.3mf" in section
    assert "`Metadata/slice_info.config`" in text and "flow dynamics calibration off" in text
    assert "`apply_slice_settings`" in text and "apply_slice_settings" in {fn.__name__ for fn in _registry.registered_tools()}
    source = inspect.getsource(tower_build.flow_tiles) + inspect.getsource(tower_build._tile_project)
    assert "nozzle_temperature" not in source and "filament_max_volumetric_speed" not in source


def test_the_example_box_has_the_shape_of_a_face():
    x0, y0, x1, y1 = map(int, re.search(r'"-5": \[(\d+), (\d+), (\d+), (\d+)\]', MAIN).groups())
    assert abs((x1 - x0) / (y1 - y0) - std.FACE_MM[0] / std.FACE_MM[1]) < 0.05


def test_the_error_words_are_the_ones_raised():
    code = " ".join(inspect.getsource(m) for m in (source, std, tiles, tool, fade, cam))
    for words in ("no file named", "is not a picture this server can read", "is not inside the", "do not go around the face", "is not one of the tiles",
                  "taken with the chamber light off", "is not a tile plan from build_flow_rate_tiles", "fit only a capture_photo picture",
                  "no camera view for its printer", "that tile plan is a speed plate", "tile plan's boxes are for a", "no glare to clear",
                  "frames were caught as the lamp faded", "sends no video"):
        assert words in code, words
        assert words.removeprefix("is ") in _flat(MAIN), words


def test_the_photo_skill_ties_to_no_device():
    for text in (MAIN, TOWER, CAMERA, SPEED):
        assert "adb" not in text.lower() and "pixel phone" not in text.lower()


def test_the_photo_step_reports_the_light_as_the_skill_says():
    from tools import calibration_photos as photos
    assert "`chamber_light_on`" in CAMERA and "`warning`" in CAMERA
    assert '"chamber_light_on"' in photos.capture_photo.__doc__
    assert "says whether the chamber light was on" in MAIN


def test_the_camera_page_states_the_capture_and_judge_rules_the_code_keeps():
    text = _flat(CAMERA)
    capture = inspect.signature(tool.capture_photo).parameters
    assert capture["bursts"].default == source.MAX_BURSTS == 3 and "three bursts" in text
    assert "`capture_photo(name, ambient_check=True, user_permission=True)`" in text
    assert {"ambient_check", "user_permission"} <= set(capture)
    assert f"`ambient_share` over {std.AMBIENT_MAX:g}" in text and f"The limit is {std.AMBIENT_MAX * 100:g}%" in text
    assert f"`strict` is {std.AMBIENT_INFLATES:g}" in text and f"stands {std.AMBIENT_INFLATES:g} times further out" in text
    judge = inspect.getsource(tool.judge_flow_tiles)
    for reason in ("other light was not measured", "other light is over the limit", "only one burst was taken"):
        assert reason in judge, reason
    assert '"other light"' in judge and "`other light` check" in text
    for field in ("`still` false", "`repeats`", "`chamber_light_on` false", "`repeats.flipped`", "`more_open`"):
        assert field in text, field
    for key in ('"repeats"', '"still"', '"dark_photo"', '"ambient_share"'):
        assert key in tool.capture_photo.__doc__, key
    assert "puts the light back as it was" in text and "light ends as it was" in source.lit_and_dark.__doc__
    assert "every node ends as `chamber_light` was" in text and "leaves them all as ``chamber_light`` was" in tool.capture_photo.__doc__
    assert "`ambient_share` null" in text and '"ambient_share": None' in inspect.getsource(tool.capture_photo)
    assert "each from its own stretch of time" in text and "array_split" in inspect.getsource(source._store)


def test_the_camera_page_states_the_glare_rules_the_code_keeps():
    text = _flat(CAMERA)
    capture = inspect.signature(tool.capture_photo).parameters
    assert {"clear_glare", "user_permission"} <= set(capture)
    assert '`capture_photo(name, clear_glare="mat.flow_tiles.json", user_permission=True)`' in text
    assert f"At least {fade.MIN_FRAMES} are needed" in text and "up to `frames` times `bursts`" in text
    assert "It takes up to a minute" in text and source.PAIR_TIME_LIMIT_S < 60
    assert "averages the frames where every tile is lit and clear" in text
    assert "puts the light back as it was" in text and "light ends as it was" in source.without_glare.__doc__
    assert '`clear_glare={"0": [left, top, right, bottom]}`' in text and tool._outlines({"0": [1, 2, 5, 9]})[1] is None
    assert "The A1, A2L and P1 series send single pictures and are refused before the light is touched" in text
    assert {m.name for m in TCP_TLS_MODELS} == {"A1", "A1_MINI", "A2L", "P1P", "P1S"}
    for key in ("glare_before", "glare_after", "frames_averaged", "ambient_share"):
        assert f"`{key}`" in text and key in tool.capture_photo.__doc__, key
    assert text.index("When glare leaves a tile out") < text.index("`send_gcode`"), "clearing the glare comes before moving the bed"
    assert "with `clear_glare`" in _flat(MAIN) and "`clear_glare`" in (FOLDER.parent / "camera-and-charts" / "SKILL.md").read_text()


def test_the_camera_page_says_a_score_mixes_flow_with_place():
    """The same surface under fading light scores differently from place to place, so a score alone is not flow."""
    from PIL import Image
    line_mm, px, (w, h) = 0.72, 6.0, (400, 200)
    y, x = np.mgrid[0:h, 0:w]
    wave = np.sin(2 * np.pi * (x + y) / 2 ** 0.5 / px)

    def rough(strength):
        img = Image.fromarray(np.clip(128 * (1 + strength * wave), 0, 255).astype(np.uint8)).convert("RGB")
        return std.measure(img, [(0, 0), (w, 0), (w, h), (0, h)], line_mm)["rough"]

    faded = rough(np.linspace(0.3, 0.03, w)[None, :])
    assert rough(0.3) > faded > rough(0.03), "one flow, three lights, three scores"
    text = _flat(CAMERA)
    assert "A score mixes the tile's flow with its place on the plate" in text
    assert "The build prints each label in one place" in text
    built = fixtures.tb.flow_tiles(fixtures._base(), fixtures._model(), 0.6, 7)[1]
    labels = [label for row in built["layout"] for label in row]
    assert len(labels) > 5 and len(labels) == len(set(labels)), labels


def test_the_camera_page_calls_the_other_light_share_a_top_figure():
    """A camera that turns itself up in the dark raises the share, so the page may not state it as the true share."""
    from PIL import Image
    lit = Image.new("RGB", (40, 40), (150, 150, 150))
    true, settled = (std.ambient_share(Image.new("RGB", (40, 40), (v,) * 3), lit) for v in (4, 32))
    assert settled > 5 * true > 0, (true, settled)
    text = _flat(CAMERA)
    assert "The number reads high, never low, since the camera turns itself up in the dark" in text
    assert "An upper bound" in std.ambient_share.__doc__
    assert "Other light may give up to" in inspect.getsource(tool.capture_photo)


def test_a_dark_warning_owns_up_to_the_light_nodes_it_cannot_see():
    assert "only another light node on, which the printer does not report" in _flat(CAMERA)
    assert "only another light node on, which the printer does not report" in tool.LIGHT_OFF


def test_a_tile_is_open_only_when_every_repeat_says_so():
    one = {"grade": "narrow", "checks": [], "left_out": {}, "measure": "roughness", "leads": None, "none_closed": False,
           "trend": None, "test_next": None, "warnings": [],
           "tiles": {k: {"score": v, "noise": 0.001} for k, v in (("0", 0.01), ("5", 0.05), ("10", 0.02))}}
    got = tiles.consensus([one | {"more_open": ["5", "10"], "cannot_separate": ["0"]},
                           one | {"more_open": ["5"], "cannot_separate": ["0", "10"]}])
    assert got["more_open"] == ["5"] and got["repeats"]["flipped"] == ["10"], got
    assert "read open in **every** repeat" in CAMERA and "only when every repeat agrees" in _flat(MAIN)


def test_the_camera_page_names_the_plan_fields_the_build_returns():
    text = _flat(CAMERA)
    code = "".join(map(inspect.getsource, (print_tuning._camera_view, print_tuning.build_flow_rate_tiles, print_tuning._build_tiles)))
    for field in ("line_px", "min_line_px", "resolved", "boxes", "picture", "bed_z", "out_of_view"):
        assert f"`camera.{field}`" in text and f'"{field}"' in code, field
    assert "`placed`" in text and "`plan`" in text and '"plan"' in code
    assert "`mat.flow_tiles.json`" in text and "`mat.flow_tiles.json`" in _flat(MAIN) and '"flow_tiles"' in code and '{kind}.json"' in code
    assert '`judge_flow_tiles(photo, tiles="mat.flow_tiles.json")`' in text
    assert inspect.signature(print_tuning.build_flow_rate_tiles).parameters["place"].default == "camera"
    assert f"`min_line_px` is under {plate_view.RESOLVES_PX:g}" in text
    for page in (text, _flat(MAIN)):
        assert "1.2 times the nozzle wide" in page
        assert "`line_mm` divided by its `xy_scale`" in page
    assert 'plan["line_mm"] / plan["xy_scale"]' in inspect.getsource(tool.judge_flow_tiles)
    assert "divided by the build's ``xy_scale``" in tool.judge_flow_tiles.__doc__
    assert "tiles too big to all fit" in text
    assert "nozzle_mm * 1.2" in inspect.getsource(tower_build._tile_project)
    assert f"not the usual {std.LINE_PER_NOZZLE:g}" in _flat(MAIN)


def test_the_speed_page_shows_calls_that_fit_and_names_what_they_write():
    text = _flat(SPEED)
    registered = {fn.__name__ for fn in _registry.registered_tools()}
    for fn in (print_tuning.build_flow_speed_tiles, tool.rank_flow_tiles):
        call = re.search(rf"`{fn.__name__}(\(.*?\))`", SPEED).group(1)
        inspect.signature(fn).bind(*eval(f"(lambda *a, **k: (a, k)){call}")[0])  # noqa: S307
        assert set(eval(f"(lambda *a, **k: k){call}")) <= set(inspect.signature(fn).parameters)  # noqa: S307
        assert fn.__name__ in registered and f"`{fn.__name__}`" in _flat(MAIN), fn.__name__
    code = inspect.getsource(print_tuning)
    assert "`mat.speed_tiles.3mf`" in text and "`mat.speed_tiles.json`" in text and '"speed_tiles"' in code and "`references/speed-plate.md`" in _flat(MAIN)
    speeds = eval(re.search(r"`build_flow_speed_tiles\(\"mat.3mf\", (\[.*?\])", SPEED).group(1))  # noqa: S307
    assert tower_build.SPEED_COUNT[0] <= len(speeds) <= tower_build.SPEED_COUNT[1]
    assert "raised that cap over the fastest tile, in this file only" in text and tower_build.CAP_ROOM > 1
    assert "The walls and the first layer run at the slowest speed" in text
    assert "shuffle=1" in text and "shuffle" in inspect.signature(print_tuning.build_flow_speed_tiles).parameters


def test_the_speed_page_states_the_ranking_rules_the_code_keeps():
    text = _flat(SPEED)
    ranking = inspect.getsource(tool.rank_flow_tiles)
    for field in re.findall(r"^\| `(\w+)` \|", SPEED, re.M):
        assert f'"{field}"' in ranking, field
    assert f"Never under {light.MIN_GAP:g}" in text and f"Over {light.MIN_GAP:g} it widens `gap`" in text
    assert f"A tile needs {light.MIN_PHOTOS} photos" in text
    assert light.first_break({"1": {"score": 1}, "2": {"score": 2}, "3": {"score": 2}}, 2) == ("1", "2", True)
    assert "A jump is a score at least `gap` times over every slower tile" in text
    assert "The pick on a speed plate is `clean_to`, not the smoothest tile" in text and "clean_to if speed" in ranking
    assert "Leave it out for the photo where the print left the bed" in text and 'plan["camera"]["bed_z"]' in inspect.getsource(tool._read_shot)
    assert "`provisional` stays true until you pass a `touch_pick`" in text and '"provisional": touch is None' in ranking
    assert "Every calibration ends with its page open in front of the user" in text
    assert "`rank_flow_tiles` takes the height as `bed_z`" in _flat(CAMERA) and "read `speed-plate.md`" in _flat(CAMERA)


def test_the_h2d_numbers_on_the_camera_page_come_out_of_the_lens_fit():
    view = plate_view.view("Bambu Lab H2D")
    height, line = 2.1, 0.72   # a 0.6 mm nozzle: 7 layers of 0.3 mm, top lines 1.2 times the nozzle
    placed = view.place([(40.0, 30.0)] * 9, (25.0, 0.0, 325.0, 320.0), height, line)
    block = [(175 + dx, 160 + dy) for dy in (-32, 0, 32) for dx in (-42, 0, 42)]

    def worst(spots):
        return min(view.line_px(x, y, line, 45.0, height, view.end_gap(height)) for x, y in spots)

    want = f"the worst tile {worst(placed):.1f} pixels per line when placed and {worst(block):.1f} in the centred block"
    assert want in _flat(CAMERA), want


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
