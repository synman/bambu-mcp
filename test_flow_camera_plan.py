"""The tile-plan wiring: the camera view, the plan file and a judge call that takes its boxes from the plan.

The fake camera and the scratch folders come from test_flow_camera_wiring.py. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_flow_camera_plan.py
"""

import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402

import test_tower_build as fixtures  # noqa: E402
from camera import plate_view  # noqa: E402
from photo import tiles as T  # noqa: E402
from test_flow_camera_wiring import (  # noqa: E402
    BED, FakeCamera, FakePrinter, PLATE_IMG, _dirs, _picture, _rig)
from tools import calibration_photos as tool, print_tuning as tuning  # noqa: E402

H2D = {
    "printer_model": "Bambu Lab H2D",
    "printable_area": ["0x0", "350x0", "350x320", "0x320"],
    "extruder_printable_area": ["25x0,325x0,325x320,25x320"],
}


def _write_inputs(d, **extra):
    (d.up / "mat.3mf").write_bytes(fixtures._base(**(H2D | extra)))
    (d.up / "pass1.3mf").write_bytes(fixtures._model())


def _numbers_are_plain(value) -> bool:
    if isinstance(value, dict):
        return all(_numbers_are_plain(v) for v in value.values())
    if isinstance(value, list):
        return all(_numbers_are_plain(v) for v in value)
    return type(value) in (int, float, bool, str, type(None))


def _planned_printer_setup(d, nozzle):
    """Writes the inputs, builds the tile plan at this nozzle, and returns (plan name, plan dict)."""
    _write_inputs(d)
    built = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", nozzle, 7)
    return built["plan"], json.loads((d.up / built["plan"]).read_text())


def test_camera_placement_writes_the_3mf_and_a_plan_with_the_camera_view():
    with _dirs() as d:
        _write_inputs(d)
        r = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
        assert "error" not in r, r
        assert r["placed"] is True, r
        assert (d.up / r["file"]).is_file() and r["plan"] == "mat.flow_tiles.json", r
        plan = json.loads((d.up / r["plan"]).read_text())
    assert plan["nozzle_mm"] == 0.6 and plan["line_mm"] == r["line_mm"] and plan["xy_scale"] == r["xy_scale"]
    assert plan["tiles"] == r["tiles"] and plan["camera"] == r["camera"], plan
    cam_block = r["camera"]
    labels = [t["label"] for t in r["tiles"]]
    assert set(cam_block["boxes"]) == set(labels) and set(cam_block["line_px"]) == set(labels), cam_block
    assert all(len(box) == 4 and all(len(p) == 2 for p in box) for box in cam_block["boxes"].values()), cam_block
    assert cam_block["min_line_px"] == min(cam_block["line_px"].values()), cam_block
    view = plate_view.view("Bambu Lab H2D")
    assert cam_block["bed_z"] == round(view.end_gap(r["height"]), 2), cam_block
    assert _numbers_are_plain(cam_block), cam_block


def test_grid_placement_keeps_the_centred_block_and_still_gives_the_camera_view():
    with _dirs() as d:
        _write_inputs(d)
        r = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7, "grid")
    assert "error" not in r, r
    assert r["placed"] is False and r["camera"] is not None, r
    centred = fixtures.tb.flow_tiles(fixtures._base(**H2D), fixtures._model(), 0.6, 7)[1]
    assert r["tiles"] == centred["tiles"], r["tiles"]


def test_a_printer_model_with_no_lens_fit_has_no_camera_view():
    with _dirs() as d:
        _write_inputs(d, printer_model="Bambu Lab A1")
        r = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
        assert "error" not in r and r["camera"] is None and r["placed"] is False, r
        assert json.loads((d.up / r["plan"]).read_text())["camera"] is None


def test_a_place_other_than_camera_or_grid_is_refused_and_writes_nothing():
    with _dirs() as d:
        _write_inputs(d)
        r = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7, "other")
        assert r == {"error": 'place is "camera" or "grid"'}, r
        assert sorted(p.name for p in d.up.iterdir()) == ["mat.3mf", "pass1.3mf"]


def test_an_existing_plan_name_is_refused_and_the_3mf_of_that_call_is_removed():
    with _dirs() as d:
        _write_inputs(d)
        (d.up / "mat.flow_tiles.json").write_text("{}")
        r = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
        assert "already exists" in r.get("error", ""), r
        assert not (d.up / "mat.flow_tiles.3mf").exists()


def test_a_plan_judges_the_printers_photo_with_its_own_boxes_minus_the_out_of_view_ones():
    printer = FakePrinter(on=True)
    with _dirs() as d, _rig(FakeCamera(BED, printer), printer):
        _write_inputs(d)
        built = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
        shot = tool.capture_photo("P/1", 2, 1)
        plan = json.loads((d.up / built["plan"]).read_text())
        out = plan["camera"]["out_of_view"]
        boxes = {k: v for k, v in plan["camera"]["boxes"].items() if k not in out}
        via_plan = tool.judge_flow_tiles(shot["photo"], built["plan"])
        direct = tool.judge_flow_tiles(shot["photo"], boxes, plan["nozzle_mm"],
                                       line_mm=plan["line_mm"] / plan["xy_scale"])
    assert "error" not in via_plan, via_plan
    assert set(via_plan["tiles"]) == set(boxes), (sorted(via_plan["tiles"]), sorted(boxes))
    assert via_plan["grade"] == direct["grade"] and via_plan["tiles"] == direct["tiles"], (via_plan, direct)
    assert any("the boxes come from the tile plan for a Bambu Lab H2D" in w for w in via_plan["warnings"]), via_plan["warnings"]


def test_a_plan_is_refused_for_a_photo_of_another_size_than_the_one_its_boxes_are_for():
    with _dirs() as d:
        name, plan = _planned_printer_setup(d, 0.6)
        assert plan["camera"]["picture"] == list(plate_view.view("Bambu Lab H2D").picture) == [1680, 1080], plan["camera"]
        wide = _picture("wide", np.full((1080, 1920, 3), 180, np.uint8), {})  # every box still lands inside
        r = tool.judge_flow_tiles(wide, name)
    assert "are for a 1680 x 1080 camera picture and this one is 1920 x 1080" in r.get("error", ""), r


def test_a_fingertip_can_pick_a_tile_the_camera_does_not_see():
    with _dirs() as d:
        name, plan = _planned_printer_setup(d, 0.6)
        shot = _picture("shot", BED, {})
        victim = sorted(plan["camera"]["boxes"], key=float)[-1]
        plan["camera"]["out_of_view"] = [victim]
        (d.up / "copy.json").write_text(json.dumps(plan))
        r = tool.judge_flow_tiles(shot, "copy.json", touch_pick=victim, old_ratio=1.0)
        page = Path(r["report_path"]).read_text()
        wrong = tool.judge_flow_tiles(shot, "copy.json", touch_pick="77")
    assert r["pick"] == victim and r["provisional"] is False and r["new_ratio"] == T.new_ratio(1.0, victim), r
    assert victim not in r["tiles"] and "The photo could not score that tile." in page
    assert "touch_pick '77' is not one of the tiles" in wrong["error"] and victim in wrong["error"], wrong


def test_a_label_listed_out_of_view_is_not_scored_and_says_so():
    printer = FakePrinter(on=True)
    with _dirs() as d, _rig(FakeCamera(BED, printer), printer):
        _write_inputs(d)
        built = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
        shot = tool.capture_photo("P/1", 2, 1)
        plan = json.loads((d.up / built["plan"]).read_text())
        victim = sorted(plan["camera"]["boxes"], key=float)[0]
        plan["camera"]["out_of_view"] = plan["camera"]["out_of_view"] + [victim]
        (d.up / "copy.json").write_text(json.dumps(plan))
        r = tool.judge_flow_tiles(shot["photo"], "copy.json")
    assert "error" not in r, r
    assert victim not in r["tiles"], sorted(r["tiles"])
    assert any(f"tile {victim} is not in the camera's view" in w for w in r["warnings"]), r["warnings"]


def test_a_plan_given_with_an_uploaded_picture_is_refused():
    with _dirs() as d:
        _write_inputs(d)
        PLATE_IMG.save(d.up / "upload.png")
        built = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
        r = tool.judge_flow_tiles("upload.png", built["plan"])
    assert "fit only a capture_photo picture" in r.get("error", ""), r


def test_the_camera_view_reads_each_line_width_at_the_middle_of_the_face_not_of_the_tile():
    view = plate_view.view("Bambu Lab H2D")
    face_ = [[49.0, 97.0], [89.0, 97.0], [89.0, 117.0], [49.0, 117.0]]   # the tab makes the tile's own middle y 112
    info = {"height": 2.1, "line_mm": 0.72, "line_angle": 45,
            "tiles": [{"label": "0", "x": 69.0, "y": 112.0, "face": face_}]}
    got = tuning._camera_view(view, info)
    gap = view.end_gap(2.1)
    assert got["line_px"]["0"] == round(view.line_px(69.0, 107.0, 0.72, 45, 2.1, gap), 2), got
    assert got["line_px"]["0"] != round(view.line_px(69.0, 112.0, 0.72, 45, 2.1, gap), 2), got
    assert got["boxes"]["0"] == view.box(face_, 2.1, gap) and got["bed_z"] == round(gap, 2), got
    assert got["out_of_view"] == [] and got["min_line_px"] == got["line_px"]["0"], got


def test_the_camera_view_says_when_its_worst_tile_has_too_few_pixels_per_line():
    view = plate_view.view("Bambu Lab H2D")
    face_ = [[49.0, 97.0], [89.0, 97.0], [89.0, 117.0], [49.0, 117.0]]
    tile = {"label": "0", "x": 69.0, "y": 112.0, "face": face_}
    far = {"label": "5", "x": 300.0, "y": 300.0, "face": [[280.0, 285.0], [320.0, 285.0], [320.0, 305.0], [280.0, 305.0]]}
    wide = tuning._camera_view(view, {"height": 2.1, "line_mm": 0.72, "line_angle": 45, "tiles": [tile]})
    assert wide["min_line_px"] >= plate_view.RESOLVES_PX and wide["resolved"] is True, wide
    thin = tuning._camera_view(view, {"height": 2.1, "line_mm": 0.24, "line_angle": 45, "tiles": [tile]})
    assert thin["min_line_px"] < plate_view.RESOLVES_PX and thin["resolved"] is False, thin
    both = tuning._camera_view(view, {"height": 2.1, "line_mm": 0.72, "line_angle": 45, "tiles": [tile, far]})
    assert both["min_line_px"] == both["line_px"]["5"] < both["line_px"]["0"], both
    edge = dict(tile, label="9")
    at_two = 0.72 * plate_view.RESOLVES_PX / view.line_px(69.0, 107.0, 0.72, 45, 2.1, view.end_gap(2.1))
    exact = tuning._camera_view(view, {"height": 2.1, "line_mm": at_two, "line_angle": 45, "tiles": [edge]})
    assert exact["min_line_px"] == plate_view.RESOLVES_PX and exact["resolved"] is True, exact


def test_the_plans_nozzle_is_the_one_scored_so_an_out_of_range_plan_nozzle_is_refused():
    printer = FakePrinter(on=True)
    with _dirs() as d, _rig(FakeCamera(BED, printer), printer):
        name, plan = _planned_printer_setup(d, 0.6)
        shot = _picture("shot", BED, {})
        plan["nozzle_mm"] = 1.5
        (d.up / "copy.json").write_text(json.dumps(plan))
        r = tool.judge_flow_tiles(shot, "copy.json")
    assert "nozzle_mm is the nozzle diameter" in r.get("error", ""), r


def test_the_plans_line_width_is_divided_by_its_xy_scale_before_scoring():
    with _dirs() as d:
        name, plan = _planned_printer_setup(d, 0.8)
        assert plan["xy_scale"] > 1.2, plan["xy_scale"]
        shot = _picture("shot", BED, {})
        boxes = {k: v for k, v in plan["camera"]["boxes"].items() if k not in plan["camera"]["out_of_view"]}
        via_plan = tool.judge_flow_tiles(shot, name)
        direct = tool.judge_flow_tiles(shot, boxes, plan["nozzle_mm"], line_mm=plan["line_mm"] / plan["xy_scale"])
    assert set(via_plan["tiles"]) == set(boxes) and via_plan["tiles"] == direct["tiles"], (via_plan["tiles"], direct["tiles"])


def test_an_explicit_line_mm_beats_the_plans_width_for_the_scoring():
    with _dirs() as d:
        name, plan = _planned_printer_setup(d, 0.8)
        shot = _picture("shot", BED, {})
        default = tool.judge_flow_tiles(shot, name)
        explicit = tool.judge_flow_tiles(shot, name, line_mm=plan["line_mm"] / plan["xy_scale"] / 2)
    assert default["tiles"], default
    for label in default["tiles"]:
        assert abs(2 * explicit["tiles"][label]["line_px"] - default["tiles"][label]["line_px"]) <= 0.25, (
            label, explicit["tiles"][label], default["tiles"][label])


def test_a_plan_with_a_zero_or_negative_nozzle_width_or_scale_is_refused_as_not_a_plan():
    with _dirs() as d:
        name, plan = _planned_printer_setup(d, 0.6)
        PLATE_IMG.save(d.up / "upload.png")
        for key in ("nozzle_mm", "line_mm", "xy_scale"):
            for bad in (0, -0.5):
                (d.up / "bad.json").write_text(json.dumps(plan | {key: bad}))
                r = tool.judge_flow_tiles("upload.png", "bad.json")
                assert "is not a tile plan from build_flow_rate_tiles" in r.get("error", ""), (key, bad, r)


def test_the_plan_file_keeps_the_builds_own_xy_scale_for_a_larger_nozzle():
    with _dirs() as d:
        _write_inputs(d)
        r = tuning.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.8, 7)
        plan = json.loads((d.up / r["plan"]).read_text())
    assert r["xy_scale"] > 1.2 and plan["xy_scale"] == r["xy_scale"], (plan["xy_scale"], r["xy_scale"])


def test_the_camera_view_projects_boxes_at_the_tile_height_and_reads_lines_at_the_plan_angle():
    view = plate_view.view("Bambu Lab H2D")
    face_ = [[49.0, 97.0], [89.0, 97.0], [89.0, 117.0], [49.0, 117.0]]
    info = {"height": 2.1, "line_mm": 0.72, "line_angle": 20, "tiles": [{"label": "0", "x": 69.0, "y": 112.0, "face": face_}]}
    got = tuning._camera_view(view, info)
    gap = view.end_gap(2.1)
    assert got["boxes"]["0"] == view.box(face_, 2.1, gap), got["boxes"]
    assert got["boxes"]["0"] != view.box(face_, 0.0, gap), "the box must move with the tile's height"
    assert got["line_px"]["0"] == round(view.line_px(69.0, 107.0, 0.72, 20, 2.1, gap), 2), got["line_px"]
    assert got["line_px"]["0"] != round(view.line_px(69.0, 107.0, 0.72, 135, 2.1, gap), 2), "135 degrees must differ"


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
