"""The speed plate and the ranking that takes the lamp light out: shapes, project, sums, tools and page. All data is made up.

Run directly (no pytest needed):  .venv/bin/python3 test_speed_tiles.py
"""

import collections
import inspect
import json
import math
import re
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
from PIL.PngImagePlugin import PngInfo  # noqa: E402

import test_tower_build as fixtures  # noqa: E402
from camera import plate_view  # noqa: E402
from photo import light, report, source, tile_shapes, tower_build as tb  # noqa: E402
from test_flow_camera_plan import H2D  # noqa: E402
from test_flow_camera_wiring import _dirs  # noqa: E402
from tools import _registry, calibration_photos as tool, print_tuning as tuning  # noqa: E402

FILAMENT = {"filament_self_index": ["5", "6", "6"], "filament_flow_ratio": ["0.95", "1", "1"],
            "filament_max_volumetric_speed": ["20", "3.2", "9"], "slow_down_layer_time": ["8", "8", "8"],
            "initial_layer_speed": ["50", "5"], "different_settings_to_system": ["wall_loops", "", "", "", "", "", "fan"]}
SPEEDS = [3.0, 3.5, 4.0, 4.5]


def _base(**extra):
    return fixtures._base(**(FILAMENT | H2D | extra))


def _error(call):
    try:
        call()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("no error")


# --- the shape ---------------------------------------------------------------------------------------------------

def test_every_tile_is_one_closed_solid_with_its_speed_cut_in():
    whole = (40 * 20 + 20 * 10) * tile_shapes.HEIGHT
    for label in ("3.0", "8", "12.5", "99.9", "14", "67"):
        text, points = tile_shapes.mesh(label, 4)
        faces = [tuple(int(v) for v in f) for f in re.findall(r'v1="(\d+)" v2="(\d+)" v3="(\d+)"', text)]
        edges = collections.Counter((a, b) for f in faces for a, b in zip(f, f[1:] + f[:1]))
        assert all(n == 1 and edges[b, a] == 1 for (a, b), n in edges.items()), label
        p = np.array(points)
        volume = sum(np.dot(p[a], np.cross(p[b], p[c])) for a, b, c in faces) / 6
        cuts = tile_shapes._cuts(label)
        want = whole - tile_shapes.CUT * sum((c - a) * (d - b) for a, b, c, d in cuts)
        assert math.isclose(volume, want, abs_tol=0.01) and volume < whole, (label, volume, want)
        assert all(10 < a < c < 30 and 20 < b < d < 30 for a, b, c, d in cuts), (label, cuts)
        assert tuple(p.min(axis=0)) == (42, 32, 0) and tuple(p.max(axis=0)) == (82, 62, 1.4), label


def test_a_label_reads_left_to_right_from_below():
    def centres(label):
        return [40 - (a + c) / 2 for a, _, c, _ in tile_shapes._cuts(label)]
    one, dot, five = centres("1.5")[:2], centres("1.5")[2], centres("1.5")[3:]
    assert max(one) < dot < min(five), (one, dot, five)


# --- the project -------------------------------------------------------------------------------------------------

def test_only_the_speed_of_the_solid_layers_differs_between_tiles():
    data, info = tb.speed_tiles(_base(), SPEEDS, 0.6, 0.97)
    settings, _ = fixtures._tiles(data)
    assert sorted(settings) == [f"flowspeed_{s:.1f}" for s in SPEEDS]
    area = 0.3 * (0.72 - 0.3 * (1 - math.pi / 4)) * 0.97
    for s in SPEEDS:
        got = settings[f"flowspeed_{s:.1f}"]
        assert got["top_surface_speed"] == got["internal_solid_infill_speed"] == ",".join([f"{round(s / area, 1):g}"] * 2), got
        assert got["outer_wall_speed"] == got["sparse_infill_speed"] == ",".join([f"{round(3 / area, 1):g}"] * 2), got
        assert got["print_flow_ratio"] == "1" and got["top_solid_infill_flow_ratio"] == "1,1" and got["extruder"] == "6", got
    differ = {k for k in settings["flowspeed_3.0"] if len({s[k] for s in settings.values()}) > 1}
    assert differ == {"name", "top_surface_speed", "internal_solid_infill_speed"}, differ
    assert info["unit"] == "mm3/s" and info["flow_ratio"] == 0.97 and [t["mm3s"] for t in info["tiles"]] == SPEEDS, info


def test_the_filament_in_use_gets_the_ratio_the_room_and_no_slowdown():
    project = json.loads(fixtures._entries(tb.speed_tiles(_base(), SPEEDS, 0.6, 0.97)[0])[tb.PROJECT])
    assert project["filament_flow_ratio"] == ["0.95", "0.97", "0.97"]
    assert project["filament_max_volumetric_speed"] == ["20", "5", "9"], "4.5 x 1.1, and a higher cap stays"
    assert project["slow_down_layer_time"] == ["8", "0", "0"]
    assert project["initial_layer_speed"] == ["15.7", "5"], "never over the slowest tile"
    differs = project["different_settings_to_system"]
    assert set(differs[6].split(";")) == {"fan", "filament_flow_ratio", "filament_max_volumetric_speed", "slow_down_layer_time"}
    assert "initial_layer_speed" in differs[0].split(";") and "wall_loops" in differs[0] and differs[1:6] == [""] * 5


def test_a_project_with_no_variant_list_is_read_by_filament_number():
    plain = {k: ["1"] * 6 for k in ("filament_flow_ratio", "filament_max_volumetric_speed", "slow_down_layer_time")}
    project = json.loads(fixtures._entries(tb.speed_tiles(_base(filament_self_index=None, **plain), SPEEDS, 0.6, 1.1)[0])[tb.PROJECT])
    assert project["filament_flow_ratio"] == ["1"] * 5 + ["1.1"]
    assert "for filament 6" in _error(lambda: tb.speed_tiles(_base(filament_self_index=["1", "2", "3"]), SPEEDS, 0.6, 1))
    assert "no usable slow_down_layer_time" in _error(lambda: tb.speed_tiles(_base(slow_down_layer_time=None), SPEEDS, 0.6, 1))


def test_speed_does_not_rise_with_place_and_a_shuffle_moves_the_tiles():
    for count in range(4, 13):
        orders = [tb.spread_order(count, s) for s in (0, 1)]
        for order in orders:
            assert sorted(order) == list(range(count))
            assert abs(np.corrcoef(range(count), order)[0, 1]) < 0.25, (count, order)
        assert orders[0] != orders[1], count
    a, b = (tb.speed_tiles(_base(), SPEEDS, 0.6, 1, s)[1]["layout"] for s in (0, 1))
    assert a != b and sorted(sum(a, [])) == sorted(sum(b, [])), (a, b)


def test_bad_speeds_and_ratios_are_refused():
    def words(speeds, ratio=1.0):
        return _error(lambda: tb.speed_tiles(_base(), speeds, 0.6, ratio))
    assert "2 to 12 different" in words([5]) and "2 to 12 different" in words([5, 5.04]) and "2 to 12 different" in words(range(1, 15))
    assert "0.5 to 99.9" in words([0.2, 3]) and "0.5 to 99.9" in words([5, 120]) and "list of volumetric" in words("ab") and "list of volumetric" in words(7)
    assert "flow_ratio" in words([3, 4], 97)
    assert [t["label"] for t in tb.speed_tiles(_base(), [10, 8], 0.6, 1)[1]["tiles"]] == ["8", "10"]


# --- the sums ----------------------------------------------------------------------------------------------------

PLACES = {"3.0": (60, 60), "3.1": (110, 60), "3.2": (60, 100), "3.3": (110, 100)}
TRUE = {"3.0": 0.8, "3.1": 0.8, "3.2": 0.8, "3.3": 4.0}


def _shot(tilt, places=PLACES, true=TRUE, noise=0.0, seed=0, skip=()):
    """Patches under one lamp whose strength falls off exponentially across the plate."""
    rng, out = np.random.default_rng(seed), {}
    for k, (cx, cy) in places.items():
        out[k] = [] if k in skip else [
            (cx + u, cy + v, u > 0, v > 0, math.log(true[k]) + tilt[0] * (cx + u) / 50 + tilt[1] * (cy + v) / 50 + noise * rng.normal())
            for u in (-15, -10, -5, 5, 10, 15) for v in (-5, 5)]
    return out


def test_the_lamp_is_taken_out_where_a_raw_average_is_fooled():
    tilts = [(1.5, 1.5), (2.0, 0.5)]
    tilts = [(-a, -b) for a, b in tilts]
    shots = [_shot(t, noise=0.05, seed=i) for i, t in enumerate(tilts)]
    raw = {k: np.mean([np.exp(p[-1]) for s in shots for p in s[k]]) for k in TRUE}
    assert raw["3.3"] < raw["3.0"], raw
    got = light.solve(shots)
    scores = {k: s["score"] for k, s in got["scores"].items()}
    middle = math.exp(np.mean(np.log(list(TRUE.values()))))
    assert all(abs(math.log(scores[k] / (TRUE[k] / middle))) < 0.35 for k in TRUE), scores
    assert got["gap"] == light.MIN_GAP and got["halves"] < 1.5 and light.first_break(got["scores"], got["gap"]) == ("3.2", "3.3", True)
    assert all(s["low"] <= s["score"] <= s["high"] and s["photos"] == 2 for s in got["scores"].values()), got


def test_halves_that_do_not_agree_widen_the_tie():
    shots = [_shot(t) for t in ((-1, 0), (0, -1), (1, 1))]
    for shot in shots:  # one tile printed three times rougher on one half: no smooth lamp explains that
        shot["3.1"] = [(*p[:4], p[4] + (math.log(9) if p[2] else 0)) for p in shot["3.1"]]
    got = light.solve(shots)
    assert got["gap"] == got["halves"] > light.MIN_GAP, got


def test_a_tile_needs_two_photos_and_one_tile_is_no_ranking():
    got = light.solve([_shot((0, 0)), _shot((-1, 0)), _shot((0, 1), skip=("3.1",)), _shot((1, 0), skip=("3.1", "3.2"))])
    assert {k: s["photos"] for k, s in got["scores"].items()} == {"3.0": 4, "3.1": 2, "3.2": 3, "3.3": 4}
    got = light.solve([_shot((0, 0)), _shot((-1, 0), skip=("3.1",))])
    assert got["left_out"] == {"3.1": 1} and "3.1" not in got["scores"], got
    assert "under 2 tiles" in _error(lambda: light.solve([_shot((0, 0)), _shot((0, 0), skip=("3.0", "3.1", "3.2"))]))
    one_half = [{k: [p for p in s if p[2] and p[3]] * 2 for k, s in _shot(t).items()} for t in ((0, 0), (1, 0))]
    assert "both of its halves" in _error(lambda: light.solve(one_half))


def test_tiles_no_photo_links_are_refused_not_ranked():
    """Equal tiles, and a lamp five times stronger in the photos that show only the second group: no jump may come of it."""
    same, late = dict.fromkeys(TRUE, 1.0), dict.fromkeys(TRUE, 5.0)
    pair = [_shot((0, 0), true=same, skip=("3.2", "3.3")), _shot((-1, 0), true=same, skip=("3.2", "3.3"))]
    other = [_shot(t, true=late, skip=("3.0", "3.1")) for t in ((0, 0), (0, 1))]
    said = _error(lambda: light.solve(pair + other))
    assert "3.0, 3.1 and 3.2, 3.3" in said and "add a photo that shows both" in said, said
    alone = [_shot(t, true=late, skip=("3.0", "3.1", "3.3")) for t in ((0, 0), (0, 1))]
    got = light.solve(pair + alone)
    assert got["left_out"] == {"3.2": 2, "3.3": 0} and {k: s["photos"] for k, s in got["scores"].items()} == {"3.0": 2, "3.1": 2}, got


def test_the_range_leaves_out_no_photo_that_holds_the_groups_together():
    same, late = dict.fromkeys(TRUE, 1.0), dict.fromkeys(TRUE, 5.0)
    bridge = _shot((0, 0), true=same)
    shots = [_shot((0, 0), true=same, skip=("3.2", "3.3")), bridge, _shot((0, 0), true=late, skip=("3.0", "3.1"))]
    got = light.solve(shots)
    assert all(abs(s["low"] - 1) < 0.02 and abs(s["high"] - 1) < 0.02 for s in got["scores"].values()), got
    chain = light._groups({(0, "a"), (0, "b"), (1, "c"), (1, "d"), (2, "b"), (2, "c"), (3, "e")})
    assert sorted(map(sorted, chain)) == [["a", "b", "c", "d"], ["e"]], chain


def test_two_plates_in_another_order_tell_a_bad_place_from_a_bad_speed():
    """A spot of the plate that prints rough follows the place, so the second plate puts it under another speed."""
    swapped = dict(zip(PLACES, list(PLACES.values())[::-1]))
    flat = dict.fromkeys(PLACES, 1.0)
    bad = flat | {"3.3": 6.0}      # the first plate: 3.3 sits at the bad spot
    moved = flat | {"3.0": 6.0}    # the second one: 3.0 sits there
    alone = light.solve([_shot((0, 0), true=bad), _shot((1, 0), true=bad)])
    assert light.first_break(alone["scores"], alone["gap"])[1] == "3.3"
    both = light.solve([_shot((0, 0), true=bad), _shot((1, 0), true=bad), _shot((0, 0), swapped, moved), _shot((1, 0), swapped, moved)])
    assert light.first_break(both["scores"], both["gap"]) == (None, None, None), both["scores"]


def test_the_first_jump_is_over_every_slower_tile():
    def at(*values, gap=2.0):
        return light.first_break({str(i + 1): {"score": v} for i, v in enumerate(values)}, gap)
    assert at(0.5, 0.2, 0.6, 1.0, 8, 2) == ("4", "5", True), "0.6 is 3 times 0.2 but not twice 0.5"
    assert at(1, 1, 4, 0.9) == ("2", "3", False)
    assert at(1, 1.9, 3.7) == (None, None, None) and at(1, 2.1) == ("1", "2", True) and at(1, 2.1, gap=3) == (None, None, None)
    assert at(9, 1, 1) == (None, None, None)
    ten = light.first_break({"9": {"score": 1}, "10": {"score": 5}}, 2)
    assert ten == ("9", "10", True), "speeds sort as numbers"


# --- patches and the tool ----------------------------------------------------------------------------------------

def _face(rough, lamp, seed=0):
    """A 320 x 160 px face with 45 degree lines, rough by its own share times the lamp's across the face."""
    y, x = np.mgrid[0:160, 0:320]
    wave = np.sin(2 * np.pi * (x + y) / math.sqrt(2) / (0.72 * 8))
    lum = 0.3 * (1 + rough * np.linspace(*lamp, 320)[None, :] * wave + np.random.default_rng(seed).normal(0, 0.004, y.shape))
    s = np.clip(lum, 0, 1)
    return Image.fromarray((np.where(s <= 0.0031308, s * 12.92, 1.055 * s ** (1 / 2.4) - 0.055) * 255).round().astype("uint8")).convert("RGB")


def test_patches_carry_their_place_and_skip_glare_and_dark():
    square, face = [(0, 0), (320, 0), (320, 160), (0, 160)], [[100, 50], [140, 50], [140, 70], [100, 70]]
    img = _face(0.3, (1, 1))
    got = light.patches(img, square, face)
    assert len(got) == 16 and {p[:2] for p in got} == {(102.5 + 5 * i, y) for i in range(8) for y in (57.5, 62.5)}, "the rim rows are not read"
    assert all(p[2] == (p[0] > 120) and p[3] == (p[1] > 60) for p in got)
    faded = {p[0]: p[4] for p in light.patches(_face(0.3, (1, 0.1)), square, face)}
    assert faded[102.5] > faded[122.5] > faded[137.5], faded
    white = np.asarray(img).copy()
    white[:, :160] = 255
    assert {p[2] for p in light.patches(Image.fromarray(white), square, face)} == {True}
    assert light.patches(Image.new("RGB", (320, 160), (2, 2, 2)), square, face) == []


def _photo(plan, folder, name, bed_z, lamp, rough, repeats=0, facts=True):
    """A made-up chamber picture: every tile of the plan drawn where the lens would see it at this bed height."""
    view, sheet = plate_view.view(plan["printer_model"]), Image.new("RGB", (1680, 1080), (60, 60, 60))
    for i, t in enumerate(plan["tiles"]):
        quad, rows = view.box(t["face"], plan["height"], bed_z), []
        for (u, v), (x, y) in zip(((0, 0), (320, 0), (320, 160), (0, 160)), quad):
            rows += [[x, y, 1, 0, 0, 0, -u * x, -u * y], [0, 0, 0, x, y, 1, -v * x, -v * y]]
        c = np.linalg.solve(np.array(rows, float), np.array([0, 0, 320, 0, 320, 160, 0, 160], float))
        at = t["x"] / 60 + t["y"] / 60
        strength = math.exp(lamp * at)
        face = _face(rough[t["label"]] * strength, (1, 1), i)
        warped = face.transform(sheet.size, Image.PERSPECTIVE, tuple(c), Image.BICUBIC)
        mask = Image.new("L", (320, 160), 255).transform(sheet.size, Image.PERSPECTIVE, tuple(c), Image.NEAREST)
        sheet.paste(warped, (0, 0), mask)
    names = [name] + [name.replace("photo_H2D", f"photo_H2D-r{n + 1}") for n in range(repeats)]
    for each in names:
        info = PngInfo()
        if facts:
            info.add_text(source.FACTS_KEY, json.dumps({"camera": "printer", "repeats": names[1:] if each == name else []}))
        sheet.save(folder / each, pnginfo=info, compress_level=1)
    return name


def _name(n):
    return f"photo_H2D_20260101-00000{n}_0a1b2c.png"


class _plate:
    """A built speed plate and three photos of it, the last speed four times rougher. The lamp favours the far corner."""

    def __enter__(self):
        self.d = _dirs().__enter__()
        (self.d.up / "mat.3mf").write_bytes(_base())
        self.built = tuning.build_flow_speed_tiles("mat.3mf", SPEEDS, 0.6, 0.97)
        assert "error" not in self.built, self.built
        self.plan = json.loads((self.d.up / self.built["plan"]).read_text())
        rough = {"3.0": 0.08, "3.5": 0.055, "4.0": 0.08, "4.5": 0.32}
        import public_url
        self.gen = public_url.GENERATED_DIR
        self.photos = [{"photo": _photo(self.plan, self.gen, _name(1), self.plan["camera"]["bed_z"], -0.5, rough, repeats=1), "tiles": self.built["plan"]}]
        self.photos += [{"photo": _photo(self.plan, self.gen, _name(n), z, lamp, rough), "tiles": self.built["plan"], "bed_z": z}
                        for n, z, lamp in ((2, 60, -0.3), (3, 50, -0.6))]
        return self

    def __exit__(self, *exc):
        self.d.__exit__(*exc)


def test_the_plate_goes_from_build_to_report():
    with _plate() as p:
        assert p.built["file"] == "mat.speed_tiles.3mf" and p.built["plan"] == "mat.speed_tiles.json" and p.built["placed"]
        assert p.plan["unit"] == "mm3/s" and p.plan["flow_ratio"] == 0.97
        again = tuning.build_flow_speed_tiles("mat.3mf", SPEEDS, 0.6, 0.97, shuffle=1)
        assert again["plan"] == "mat.speed_tiles_1.json" and "already exists" in tuning.build_flow_speed_tiles("mat.3mf", SPEEDS, 0.6, 0.97)["error"]
        assert "speed plate" in tool.judge_flow_tiles(_name(1), p.built["plan"])["error"]
        history = [{"test": "Max flow tower", "result": "8 <b>", "decided_by": "Photo"}]
        r = tool.rank_flow_tiles(p.photos, filament="green TPU", history=history)
        assert "error" not in r, r
        assert (r["clean_to"], r["rough_from"], r["pick"], r["provisional"], r["unit"]) == ("4.0", "4.5", "4.0", True, "mm3/s"), r
        assert r["smoothest"] == "3.5", "the pick is the fastest clean speed, not the smoothest tile"
        assert {s["photos"] for s in r["scores"].values()} == {3} and r["left_out"] == {} and set(r["tied"]) == {"3.0", "3.5", "4.0"}, r
        page = Path(r["report_path"]).read_text(encoding="utf-8")
        for want in ("The photos point to 4.0 mm\u00b3/s", "turns rough at 4.5", "Max volumetric speed", "green TPU", "0.97", "8 &lt;b&gt;",
                     "Bed at 50 mm", "Bed at 60 mm", *(f'<div class="lab">{k}</div>' for k in r["scores"]), *(f"{s['score']:.2f}" for s in r["scores"].values())):
            assert want in page, want
        assert "Left out" not in page and page.count('class="tile pick"') == 1 and ">+4" not in page
        assert r["report_url"] == f"http://x/{Path(r['report_path']).name}"
        touched = tool.rank_flow_tiles(p.photos, touch_pick="4.5")
        assert touched["pick"] == "4.5" and not touched["provisional"] and any("disagree" in w for w in touched["warnings"]), touched
        won = Path(touched["report_path"]).read_text(encoding="utf-8")
        assert "4.5 mm\u00b3/s wins" in won and "Your own pick decided it." in won and "ingertip decided" not in won
        assert "not one of the tiles" in tool.rank_flow_tiles(p.photos, touch_pick="9")["error"]
        same = tool.rank_flow_tiles([p.photos[0], {"photo": _photo(p.plan, p.gen, _name(4), 99.05, -0.5, dict.fromkeys(("3.0", "3.5", "4.0", "4.5"), 0.1)),
                                                   "tiles": p.built["plan"]}])
        assert any("one bed height" in w for w in same["warnings"]), same


def test_the_ranking_refuses_what_it_cannot_place():
    with _plate() as p:
        a, b = p.photos[:2]

        def words(photos, **more):
            return tool.rank_flow_tiles(photos, **more)["error"]
        assert "2 to 16" in words([a]) and "2 to 16" in words("x") and "listed twice" in words([a, a]) and "each photo is" in words([a, {"photo": "x", "tiles": {}}])
        assert "no file named" in words([a, b | {"photo": "photo_none.png"}]) and "no file named" in words([a, b | {"tiles": "none.json"}])
        for z in (0, -5, 900, "high", float("nan")):
            assert "bed height" in words([a, b | {"bed_z": z}]), z
        assert "history row" in words([a, b], history=[{"test": "x"}])
        phone = _photo(p.plan, p.gen, _name(5), 55, -0.3, dict.fromkeys(("3.0", "3.5", "4.0", "4.5"), 0.1), facts=False)
        assert "not a capture_photo picture" in words([a, b | {"photo": phone}])
        info = PngInfo()
        info.add_text(source.FACTS_KEY, '{"camera": "printer"}')
        Image.new("RGB", (640, 480)).save(p.gen / _name(6), pnginfo=info)
        assert "640 x 480" in words([a, b | {"photo": _name(6)}])
        (p.d.up / "other.json").write_text(json.dumps(p.plan | {"printer_model": "Someone's printer"}))
        assert "no lens fit" in words([a, b | {"tiles": "other.json"}])
        fewer = p.plan | {"tiles": p.plan["tiles"][:3]}
        (p.d.up / "fewer.json").write_text(json.dumps(fewer))
        assert "same labels" in words([a, b | {"tiles": "fewer.json"}])
        assert "history row" in words([a, b], history=5)


def test_a_plan_file_that_is_not_whole_is_named_in_the_error():
    with _plate() as p:
        a, tiles, camera = p.photos[0], p.plan["tiles"], p.plan["camera"]
        odd = [{k: v for k, v in p.plan.items() if k != gone} for gone in ("height", "tiles", "printer_model")]
        odd += [p.plan | bad for bad in (
            {"height": "x"}, {"height": 0}, {"height": 10 ** 400}, {"tiles": None}, {"tiles": []}, {"tiles": [t | {"face": 5} for t in tiles]},
            {"tiles": [t | {"face": t["face"][:3]} for t in tiles]}, {"tiles": [{k: v for k, v in t.items() if k != "label"} for t in tiles]},
            {"tiles": [t | {"label": "nan"} for t in tiles]}, {"tiles": [t | {"label": 3} for t in tiles]},
            {"camera": {k: v for k, v in camera.items() if k != "bed_z"}}, {"printer_model": [1]}, {"flow_ratio": "0.97"}, {"line_mm": 1000})]
        for n, plan in enumerate(odd):
            (p.d.up / f"odd{n}.json").write_text(json.dumps(plan))
            said = tool.rank_flow_tiles([q | {"tiles": f"odd{n}.json"} for q in p.photos]).get("error", "")
            assert f"'odd{n}.json' is not a whole tile plan" in said, (n, said)
        info = PngInfo()
        info.add_text(source.FACTS_KEY, '{"camera": "printer", "repeats": 5}')
        Image.open(p.gen / a["photo"]).save(p.gen / _name(7), pnginfo=info)
        assert "error" not in tool.rank_flow_tiles([a | {"photo": _name(7)}, *p.photos[1:]])
        for speeds, more in ((SPEEDS, {"shuffle": float("inf")}), ([3, 10 ** 400], {}), (SPEEDS, {"flow_ratio": 10 ** 400})):
            assert tuning.build_flow_speed_tiles("mat.3mf", speeds, 0.6, **({"flow_ratio": 1.0} | more))["error"], (speeds, more)


def test_a_flow_rate_plate_is_ranked_with_signed_labels_and_no_break():
    with _plate() as p:
        names = dict(zip(("3.0", "3.5", "4.0", "4.5"), ("-10", "-5", "0", "5")))
        plan = {k: v for k, v in p.plan.items() if k not in ("unit", "flow_ratio")}
        plan["tiles"] = [t | {"label": names[t["label"]]} for t in plan["tiles"]]
        (p.d.up / "rate.json").write_text(json.dumps(plan))
        r = tool.rank_flow_tiles([q | {"tiles": "rate.json"} for q in p.photos])
        assert r["unit"] == "percent" and r["clean_to"] is None and r["rough_from"] is None and r["pick"] is None, r
        assert set(r["tied"]) == {"-10", "-5", "0"} and not any("speed" in w for w in r["warnings"]), r
        page = Path(r["report_path"]).read_text(encoding="utf-8")
        assert f"It is between {report.MINUS}10, {report.MINUS}5, 0" in page and '<div class="lab">+5</div>' in page


def test_the_tools_say_what_they_do():
    for fn, read_only in ((tool.rank_flow_tiles, True), (tuning.build_flow_speed_tiles, False)):
        doc = inspect.getdoc(fn)
        assert len(doc) <= 2048 and _registry.ANNOTATIONS[fn.__name__][1] is read_only, (fn.__name__, len(doc))
        assert all(f"{param}:" in doc for param in inspect.signature(fn).parameters), fn.__name__
    assert "sends\nnothing to a printer" in inspect.getdoc(tuning.build_flow_speed_tiles)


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
