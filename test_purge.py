"""photo/purge.py, its four tools and skills/purge-tune: reading, setting, building and judging, each against made-up slices.

Run directly (no pytest needed):  .venv/bin/python3 test_purge.py
"""

import inspect
import io
import json
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import api_server  # noqa: E402
from photo import purge, tower_build as tb  # noqa: E402
from tools import _registry, print_tuning as tool  # noqa: E402

AREA = 3.141592653589793 * 1.75 ** 2 / 4
GRAB = 17.4
MAIN = (ROOT / "skills" / "purge-tune" / "SKILL.md").read_text()
PRINTING = (ROOT / "skills" / "printing" / "SKILL.md").read_text()
TOOLS = ("read_purge", "set_purge_volumes", "build_purge_strips", "judge_purge_strips")


def _flat(text):
    return " ".join(text.split())


def _raises(words, call):
    try:
        call()
    except ValueError as exc:
        assert words in str(exc), (words, str(exc))
    else:
        raise AssertionError(words)


def _gcode(order, cells, multiplier=1.0, told=True, moves=None, **config):
    """A slice that loads order[0] and changes to each next filament. cells is the raw matrix."""
    n = round(len(cells) ** 0.5)
    head = {"filament_type": ";".join(["PLA"] * n), "filament_colour": ";".join(["#000000", "#FFFFFF", "#FF0000"][:n]),
            "filament_density": ",".join(["1.25"] * n), "filament_diameter": ",".join(["1.75"] * n),
            "flush_multiplier": f"{multiplier:g}", "flush_volumes_matrix": ",".join(f"{c * multiplier:g}" for c in cells),
            "grab_length": f"{GRAB}", "nozzle_volume": "92", "filament_map": ",".join(["1"] * n), "print_sequence": "by layer",
            "enable_long_retraction_when_cut": "2", "filament_long_retractions_when_cut": ",".join(["1"] * n),
            "filament_retraction_distances_when_cut": ",".join(["18"] * n)} | config
    out = ["; total filament weight [g] : 10.00,20.00"] + [f"; {k} = {v}" for k, v in head.items()] + ["M83"]
    last = None
    for f in order:
        out.append(f"M620 S{f}A   ; switch")
        if last is not None:
            mm = max(0.0, cells[last * n + f] * multiplier / AREA - GRAB)
            out += ["M620.10 A0 F500 L1 H0.4", f"M620.10 A1 F500 L{mm:.5f} H0.4 T240"] if told else []
            out += ["; FLUSH_START", f"G1 E{mm:.5f} F500", "; FLUSH_END", "G1 E-2 F1800", "G1 E2 F300"]
        out += ["M620 S255", "; FEATURE: Outer wall"] + (moves or ["G1 X1 Y1 F6000", "G1 X2 Y1 E1"])
        last = f
    return "\n".join(out) + "\n"


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def _project(**extra):
    n = len(extra.get("filament_type", ["PLA"] * 3))
    settings = {"filament_type": ["PLA"] * n, "filament_colour": ["#000000", "#FFFFFF", "#FF0000"][:n],
                "flush_volumes_matrix": [str(0 if a == b else 100 * (a + 1) + b) for a in range(n) for b in range(n)],
                "flush_multiplier": ["1.2"], "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "nozzle_diameter": ["0.4"], "printer_model": "Example", "initial_layer_print_height": "0.2",
                "nozzle_volume": ["92"], "different_settings_to_system": ["", "", ""]} | extra
    config = '<config>\n  <object id="2">\n    <metadata key="extruder" value="1"/>\n  </object>\n</config>\n'
    return _zip({tb.PROJECT: json.dumps(settings), tb._MODEL: "<model/>", tb._MODEL_SETTINGS: config})


def _settings(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return json.loads(z.read(tb.PROJECT)), z.read(tb._MODEL_SETTINGS).decode()


CELLS = [0, 600, 150, 100, 0, 200, 300, 400, 0]


def test_the_reader_counts_each_pair_and_the_first_load_is_no_change():
    got = purge.read(_gcode([0, 1, 0, 1, 2], CELLS))
    assert (got["swaps"], got["print_g"], got["multiplier"]) == (4, 30.0, 1.0), got
    rows = {r["pair"]: r for r in got["pairs"]}
    assert set(rows) == {"1>2", "2>1", "2>3"} and rows["1>2"]["swaps"] == 2
    left = 600 - GRAB * AREA
    assert rows["1>2"]["purged_mm3"] == round(left) and rows["1>2"]["purge_g"] == round(2 * left * 1.25 / 1000, 1)
    assert rows["1>2"]["minimum_mm3"] == 48 and got["pairs"][0]["pair"] == "1>2", rows
    assert abs(got["purge_share"] - got["purge_g"] / 30) < 0.01


def test_a_file_that_does_not_tell_the_length_is_read_from_the_flush_moves():
    assert purge.read(_gcode([0, 1, 2], CELLS, told=False))["pairs"] == purge.read(_gcode([0, 1, 2], CELLS))["pairs"]


def test_an_estimate_is_what_a_slice_at_that_multiplier_holds():
    order = [0, 1, 0, 2, 1, 2, 0]
    want = {m: purge.read(_gcode(order, CELLS, m))["purge_g"] for m in purge.GUESSES}
    for made_at in purge.GUESSES:
        got = purge.read(_gcode(order, CELLS, made_at))
        assert {e["multiplier"]: e["purge_g"] for e in got["estimates"]} == want, (made_at, got["estimates"], want)
        assert got["pairs"][0]["auto_mm3"] == 600


def test_a_prime_tower_puts_a_floor_under_the_purge():
    moves = ["G1 X1 Y1 F6000", "; FEATURE: Prime tower", "G1 X2 Y1 E500", "; FEATURE: Outer wall", "G1 X3 Y1 E1"]
    got = purge.read(_gcode([0, 2], CELLS, moves=moves))
    assert got["prime_tower"] is True and got["tower_g"] > 0
    assert got["estimates"][-1]["purge_g"] == round(purge.TOWER_FLOOR_MM3 * 1.25 / 1000, 1)
    assert purge.read(_gcode([0, 2], CELLS, enable_prime_tower="1"))["prime_tower"] is False


def test_the_notes_name_what_does_nothing_and_what_is_risky():
    got = " ".join(purge.read(_gcode([0, 1], CELLS, flush_into_infill="1", print_sequence="by object"))["notes"])
    assert "flush_into_infill does nothing here" in got and "by object cannot have one" in got and "default" in got
    low = purge.read(_gcode([0, 2], CELLS, 0.3))
    assert low["pairs"][0]["under_minimum"] is True and "1>3" in low["notes"][-1], low
    mixed = purge.read(_gcode([0, 1], CELLS, 0.5, filament_type="PLA;PETG;PLA"))
    assert mixed["pairs"][0]["other_material"] and mixed["estimates"][-1]["purge_g"] == mixed["estimates"][0]["purge_g"]


def test_a_change_to_the_other_nozzle_purges_what_that_nozzle_last_held():
    text = _gcode([0, 1, 2, 1], CELLS, filament_map="1,2,1", told=False).replace(
        "flush_volumes_matrix = ", "flush_volumes_matrix = " + ",".join(map(str, CELLS)) + ",").replace(
        "flush_multiplier = 1", "flush_multiplier = 1,1")
    got = purge.read(text)
    assert [r["pair"] for r in got["pairs"]] == ["1>3"] and got["pairs"][0]["nozzle"] == 1, got["pairs"]


def test_the_reader_refuses_what_holds_no_change():
    _raises("has no color change", lambda: purge.read(_gcode([0], CELLS)))
    _raises("no flush volumes", lambda: purge.read("G1 X1 E1\n"))
    _raises("no flush volumes", lambda: purge.read(_gcode([0, 1], CELLS, flush_volumes_matrix="0,1,2")))


def test_volumes_are_written_as_given_and_scaled_elsewhere():
    data, got = purge.set_volumes(_project(), 0.5, {"1>2": 333})
    project, _ = _settings(data)
    assert project["flush_volumes_matrix"] == ["0", "333", "51", "100", "0", "101", "150", "150", "0"], project["flush_volumes_matrix"]
    assert project["flush_multiplier"] == ["1"] and got["multiplier_was"] == ["1.2"] and "flush_multiplier_fast" not in project
    assert [r["from"] for r in got["pairs"]] == ["given"] + ["scaled"] * 5


def test_a_change_of_material_is_never_lowered():
    data, got = purge.set_volumes(_project(filament_type=["PLA", "PETG", "PLA"]), 0.5)
    kept = {r["pair"]: (r["from"], r["set_mm3"], r["auto_mm3"]) for r in got["pairs"]}
    assert kept["1>2"] == ("kept", 101, 101) and kept["1>3"] == ("scaled", 51, 102), kept
    _raises("changes material", lambda: purge.set_volumes(_project(filament_type=["PLA", "PETG", "PLA"]), 0.5, {"1>2": 60}))


def test_bad_volumes_are_refused():
    for words, call in (("scale is", lambda: purge.set_volumes(_project(), 0)),
                        ("is not a pair", lambda: purge.set_volumes(_project(), 1, {"1>4": 100})),
                        ("is not a pair", lambda: purge.set_volumes(_project(), 1, {"2>2": 100})),
                        ("is not a pair", lambda: purge.set_volumes(_project(), 1, {"1-2": 100})),
                        ("mm3", lambda: purge.set_volumes(_project(), 1, {"1>2": 0})),
                        ("pairs is a dict", lambda: purge.set_volumes(_project(), 1, [1])),
                        ("not a 3MF project", lambda: purge.set_volumes(b"x", 1)),
                        ("already sliced", lambda: purge.set_volumes(_zip({tb.PROJECT: "{}", "Metadata/plate_1.gcode": ""}), 1)),
                        ("no filament types", lambda: purge.set_volumes(_zip({tb.PROJECT: "{}"}), 1))):
        _raises(words, call)


def test_every_ordered_pair_comes_exactly_once():
    for filaments in ([1, 2], [3, 1, 2], [1, 2, 3, 4], [5, 1, 4, 2, 3]):
        order = purge.every_pair(filaments)
        pairs = list(zip(order, order[1:]))
        assert len(pairs) == len(set(pairs)) == len(filaments) * (len(filaments) - 1), (filaments, order)
        assert all(a != b for a, b in pairs)


def test_a_strip_plate_holds_one_strip_per_pair_and_one_purge_for_all():
    data, got = purge.build_strips(_project(), [1, 2, 3])
    project, config = _settings(data)
    assert got["strips"][0] == "start" and len(got["strips"]) == 7 and got["swaps"] == 6
    assert (got["length_mm"], got["width_mm"], got["height_mm"], got["span_mm3"]) == (200, 10, 0.2, 400), got
    used = [int(v) for v in re.findall(r'<object id="\d+">\s*<metadata key="name" [^>]*>\s*<metadata key="extruder" value="(\d)"', config)]
    assert [f"{a}>{b}" for a, b in zip(used, used[1:])] == got["strips"][1:], (used, got["strips"])
    assert set(project["flush_volumes_matrix"]) == {"0", "100"} and project["flush_multiplier"] == ["1"]
    for key, value in purge.STRIP_SETTINGS.items():
        assert project[key] == value, key
    assert "flush_into_infill" in project["different_settings_to_system"][0]


def test_a_strip_is_one_closed_solid_with_its_notches():
    text, points = purge._strip(10, 200, 0.2)
    faces = [tuple(map(int, f)) for f in re.findall(r'v1="(\d+)" v2="(\d+)" v3="(\d+)"', text)]
    edges = [(f[i], f[(i + 1) % 3]) for f in faces for i in range(3)]
    assert len(edges) == len(set(edges)) and all((b, a) in set(edges) for a, b in edges)
    assert len({y for x, y, _ in points if x == 10 - purge.TICK_DEPTH[1]}) >= 6, "three deep notches"


def test_strips_that_cannot_work_are_refused():
    two = {"flush_volumes_matrix": ["0", "1", "1", "0"] * 2, "filament_type": ["PLA"] * 2, "filament_map": ["1", "2"]}
    for words, call in (("different filament numbers", lambda: purge.build_strips(_project(), [1, 1])),
                        ("different filament numbers", lambda: purge.build_strips(_project(), [1, 9])),
                        ("different filament numbers", lambda: purge.build_strips(_project(), [1])),
                        ("start_mm3 is", lambda: purge.build_strips(_project(), [1, 2], 10)),
                        ("span_mm3 is", lambda: purge.build_strips(_project(), [1, 2], 100, 5000)),
                        ("different nozzles", lambda: purge.build_strips(_project(**two), [1, 2])),
                        ("strips of", lambda: purge.build_strips(_project(printable_area=["0x0", "90x0", "90x256", "0x256"]), [1, 2, 3]))):
        _raises(words, call)


def _laid(start=30, lines=200, step=1):
    """Lines across a strip, each 1 mm further: 2 mm3 per mm."""
    out = [f"G1 X0 Y{start} F6000"]
    for k in range(lines):
        out.append(f"G1 X{10 if k % 2 == 0 else 0} Y{start + k * step} E{2 / AREA:.6f}")
    return out


def test_a_reading_becomes_start_plus_laid_plus_margin():
    text = _gcode([0, 1, 0], [0, 100, 100, 0], moves=_laid())
    got = purge.judge(text, {"1>2": 85})
    row = got["strips"][0]
    assert abs(row["read_mm3"] - 172) <= 2 and row["start_mm3"] == 100, row
    assert got["pairs"] == {"1>2": row["needs_mm3"]} and abs(row["needs_mm3"] - (100 + 172 + purge.MARGIN_MM3)) <= 2
    assert got["not_read"] == ["2>1"] and got["not_clean"] == []
    assert purge.judge(text, {"1>2": 0}, 0)["pairs"] == {"1>2": 100}
    assert purge.judge(text, {"1>2": None}) ["not_clean"] == ["1>2"] and purge.judge(text, {"1>2": None})["pairs"] == {}


def test_a_material_pair_is_read_but_not_handed_on():
    got = purge.judge(_gcode([0, 1], [0, 100, 100, 0], moves=_laid(), filament_type="PLA;PETG"), {"1>2": 20})
    assert got["strips"][0]["other_material"] and got["pairs"] == {}


def test_what_is_no_strip_is_refused():
    good = _gcode([0, 1], [0, 100, 100, 0], moves=_laid())
    there_and_back = _laid() + [f"G1 X0 Y{y} E1" for y in range(229, 100, -1)] + ["G1 X0 Y240 E1"]
    for words, call in (("has no strip for", lambda: purge.judge(good, {"2>1": 5})),
                        ("clean_mm of", lambda: purge.judge(good, {"1>2": 900})),
                        ("clean_mm is a dict", lambda: purge.judge(good, {})),
                        ("margin_mm3", lambda: purge.judge(good, {"1>2": 5}, -1)),
                        ("not laid from one end to the other",
                         lambda: purge.judge(_gcode([0, 1], [0, 100, 100, 0], moves=there_and_back), {"1>2": 5}))):
        _raises(words, call)


def test_the_tools_go_from_project_to_volumes_and_never_write_twice():
    with tempfile.TemporaryDirectory() as tmp:
        folder, old = Path(tmp), api_server._safe_upload_path
        found = tool.source.find
        api_server._safe_upload_path = lambda name: folder / name
        tool.source.find = lambda name: folder / name
        try:
            (folder / "p.3mf").write_bytes(_project())
            (folder / "s.gcode").write_text(_gcode([0, 1, 0], [0, 100, 100, 0], moves=_laid()))
            assert tool.build_purge_strips("p.3mf", [1, 2])["file"] == "p.purge_strips.3mf"
            assert "already exists" in tool.build_purge_strips("p.3mf", [1, 2])["error"]
            pairs = tool.judge_purge_strips("s.gcode", {"1>2": 50})["pairs"]
            got = tool.set_purge_volumes("p.3mf", 0.65, pairs)
            assert got["file"] == "p.purge.3mf" and got["pairs"][0]["set_mm3"] == pairs["1>2"]
            assert "already exists" in tool.set_purge_volumes("p.3mf", 0.65)["error"]
            assert tool.read_purge("s.gcode")["swaps"] == 2
            for bad in (tool.read_purge("none.gcode"), tool.read_purge("s.gcode", plate=0), tool.set_purge_volumes("s.gcode", 1),
                        tool.judge_purge_strips("s.gcode", "x"), tool.build_purge_strips("p.3mf", "12")):
                assert set(bad) == {"error"}, bad
        finally:
            api_server._safe_upload_path, tool.source.find = old, found


def test_the_hints_and_the_descriptions():
    for name in TOOLS:
        doc = inspect.getdoc(getattr(tool, name))
        assert len(doc) <= 2048 and "WHEN to use" in doc and "``purge-tune`` skill" in _flat(doc), name
        assert _registry.ANNOTATIONS[name][1] is (name in ("read_purge", "judge_purge_strips")), name


def test_the_skill_says_what_the_code_does():
    flat = _flat(MAIN)
    assert re.findall(r"^\| `(\w+)` \|", MAIN, re.M) == list(TOOLS)
    for name, call in re.findall(r"`((?:%s))\((.*?)\)`" % "|".join(TOOLS), MAIN):
        args = eval(f"(lambda *a, **k: (a, k))({call})")  # noqa: S307
        inspect.signature(getattr(tool, name)).bind(*args[0], **args[1])
    code = inspect.getsource(purge)
    for word in re.findall(r"`([^`]+)`", MAIN.split("## Words of its errors")[1].split("##")[0]):
        assert word in code, word
    assert f"margin is {purge.MARGIN_MM3:g} mm³" in flat and "from 100 to 500 by default" in flat
    build = inspect.signature(tool.build_purge_strips).parameters
    assert (build["start_mm3"].default, build["span_mm3"].default) == (100, 400)
    for field in ("purge_g", "print_g", "swaps", "notes"):
        assert f'"{field}"' in code and f"`{field}`" in MAIN, field
    assert (purge.TICK_MM, purge.GUESSES[1:]) == (10, (0.8, 0.65, 0.5))
    assert "not yet printed" in flat


def test_the_printing_skill_asks_for_the_purge():
    assert "`read_purge`" in PRINTING and "`purge-tune`" in PRINTING


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, type(exc).__name__, exc)
    print(failed, "failed")
    sys.exit(bool(failed))
