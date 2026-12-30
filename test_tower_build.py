"""photo/tower_build.py and the five tools over it: plan, set a project, ramp a sliced vase, read it back, and build
the flow rate test tiles.

Run directly (no pytest needed):  .venv/bin/python3 test_tower_build.py
"""

import hashlib
import inspect
import io
import json
import math
import re
import sys
import tempfile
import types
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import api_server  # noqa: E402
from photo import tower, tower_build as tb  # noqa: E402
from tools import _registry, print_tuning as tool  # noqa: E402

LAYER = 0.48
SIDE = 30.0
PER_MM = 0.2  # filament per mm of wall


def _raises(words, call):
    try:
        call()
    except ValueError as exc:
        assert words in str(exc), (words, str(exc))
    else:
        raise AssertionError(words)


def _gcode(layers=20, speed=1200, header=True, skip=()):
    """A one-wall square vase: a brim layer, then one speed line and four sides per layer, and a trailer."""
    out = ["; filament_diameter = 1.75,1.75", "; enable_wrapping_detection = 0", "; enable_prime_tower = 0",
           "; timelapse_type = 0"] + (["; outer_wall_speed = 20,20"] if header else []) + ["M83", "G1 X0 Y0 F60000"]
    side = f"E{PER_MM * SIDE:g}"
    loop = [f"G1 X{SIDE:g} Y0 {side}", f"G1 X{SIDE:g} Y{SIDE:g} {side}", f"G1 X0 Y{SIDE:g} {side}", f"G1 X0 Y0 {side}"]
    for n in range(1, layers + 1):
        out += [f"; Z_HEIGHT: {n * LAYER:g}", "G1 E-1 F1800", "G1 E1 F1800"]
        if n == 1:
            out += ["G1 F600"] + loop
        elif n not in skip:
            out += [f"G1 F{speed}"] + loop
        else:
            out += [f"G1 X{SIDE:g} Y0 {side} F900"] + loop[1:]
    out += [f"; Z_HEIGHT: {layers * LAYER:g}", "M104 S0"]
    return "\n".join(out) + "\n"


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def _entries(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n) for n in z.namelist()}


def _sliced(text=None):
    text = text or _gcode()
    return _zip({"Metadata/plate_1.gcode": text, "Metadata/plate_1.gcode.md5": "0" * 32,
                 "Metadata/slice_info.config": '<metadata key="printer_model_id" value=""/>'})


def _project(**extra):
    settings = {"nozzle_temperature": ["220", "220"], "layer_height": "0.2", "enable_prime_tower": "0",
                "layer_change_gcode": "M73\n"} | extra
    return _zip({tb.PROJECT: json.dumps(settings), "3D/3dmodel.model": "<model/>"})


def test_the_temperature_plan():
    got = tb.plan("temperature", 0.6, 195, 210)
    assert got["settings"] == {"nozzle_temperature": "195", "nozzle_temperature_initial_layer": "195",
                               "enable_wrapping_detection": "0", "enable_prime_tower": "0", "timelapse_type": "0",
                               "brim_type": "outer_only", "brim_width": "5"}, got
    assert got["layer_change_gcode"] == "M104 S{min(210, 195 + 5*int((layer_z-0.01)/10))}"
    assert (got["steps"], got["height_mm"], got["bottom_c"], got["top_c"], got["order"]) == (4, 40, 195, 210, "warmer up")
    down = tb.plan("temperature", 0.6, 230, 200, 10)
    assert down["layer_change_gcode"] == "M104 S{max(200, 230 - 10*int((layer_z-0.01)/10))}"
    assert (down["steps"], down["order"]) == (4, "cooler up")


def test_the_max_flow_plan():
    got = tb.plan("max_flow", 0.6, 3, 12)
    assert got["settings"] == {
        "layer_height": "0.48", "initial_layer_print_height": "0.48", "outer_wall_line_width": "1.05",
        "spiral_mode": "1", "spiral_mode_smooth": "0", "wall_loops": "1", "top_shell_layers": "0",
        "bottom_shell_layers": "1", "sparse_infill_density": "0%", "enable_overhang_speed": "0",
        "brim_type": "outer_only", "brim_width": "4", "brim_object_gap": "0", "enable_prime_tower": "0",
        "timelapse_type": "0", "enable_wrapping_detection": "0", "retract_when_changing_layer": "0",
        "filament_retract_when_changing_layer": "0", "slow_down_layer_time": "0",
        "filament_max_volumetric_speed": "200", "outer_wall_speed": "20", "initial_layer_speed": "10",
        "wall_generator": "classic", "detect_thin_wall": "0", "precise_outer_wall": "0"}, got
    assert (got["layers"], got["height_mm"]) == (63, 30.24)
    assert math.isclose(got["rise_per_mm"], 9 / 30.24, abs_tol=1e-4)
    small = tb.plan("max_flow", 0.4, 5, 20)
    assert small["height_mm"] == round(small["layers"] * 0.32, 2)


def test_the_plan_errors():
    for words, args in (
        ('kind is "temperature" or "max_flow"', ("flow", 0.6, 1, 2)),
        ("start and end must differ", ("temperature", 0.6, 200, 200)),
        ("the range must be a whole number of steps", ("temperature", 0.6, 200, 212)),
        ("a tower has two or more steps", ("temperature", 0.6, 200, 200.000000001)),
        ("step must be above 0", ("temperature", 0.6, 200, 210, -5)),
        ("end must be above start", ("max_flow", 0.6, 12, 3)),
        ("start must be above 0", ("max_flow", 0.6, 0, 3)),
        ("nozzle_mm", ("max_flow", 0, 3, 12)),
    ):
        _raises(words, lambda: tb.plan(*args))


def test_settings_go_into_the_project_and_nothing_else_moves():
    before = _project()
    line = "M104 S{195}"
    data, got = tb.apply_settings(before, {"nozzle_temperature": 195, "layer_height": "0.48",
                                           "enable_prime_tower": "0", "no_such_key": "1"}, line)
    project = json.loads(_entries(data)[tb.PROJECT])
    assert project["nozzle_temperature"] == ["195", "195"] and project["layer_height"] == "0.48"
    assert "no_such_key" not in project
    assert project["layer_change_gcode"] == "M73\nM104 S{195}\n"
    assert got["changed"]["layer_height"] == ["0.2", "0.48"]
    assert got["changed"]["layer_change_gcode"] == ["M73\n", "M73\nM104 S{195}\n"]
    assert got["unchanged"] == ["enable_prime_tower"] and got["missing"] == ["no_such_key"], got
    assert _entries(data)["3D/3dmodel.model"] == b"<model/>"
    again, second = tb.apply_settings(data, {}, line)
    assert json.loads(_entries(again)[tb.PROJECT])["layer_change_gcode"].count(line) == 1
    assert second["unchanged"] == ["layer_change_gcode"] and not second["changed"]
    both = tb.apply_settings(before, {"layer_change_gcode": "M1\n"}, line)[1]
    assert both["changed"]["layer_change_gcode"] == ["M73\n", f"M1\n{line}\n"], both


def test_a_project_is_refused_when_it_is_not_one():
    _raises("not a 3MF project", lambda: tb.apply_settings(b"nope", {}))
    _raises("not a 3MF project", lambda: tb.apply_settings(_zip({"a": "b"}), {}))
    _raises("already sliced", lambda: tb.apply_settings(
        _zip({tb.PROJECT: "{}", "Metadata/plate_2.gcode": "G1"}), {}))
    _raises("one value", lambda: tb.apply_settings(_project(), {"layer_height": [1]}))


def test_a_ramp_makes_a_straight_rise():
    before = _sliced()
    data, info = tb.ramp(before, 3, 12)
    old, new = _entries(before), _entries(data)
    text = new["Metadata/plate_1.gcode"].decode()
    assert (info["layers"], info["speed_lines_changed"]) == (20, 19), info
    area = math.pi * 1.75 ** 2 / 4
    assert math.isclose(info["mm3_per_mm"], PER_MM * area, abs_tol=1e-3) and info["wall_minutes"] > 0
    assert new["Metadata/plate_1.gcode.md5"].decode() == hashlib.md5(new["Metadata/plate_1.gcode"]).hexdigest().upper()
    assert new["Metadata/slice_info.config"] == old["Metadata/slice_info.config"]
    assert "G1 F600" in text and "G1 F1200" not in text
    rows = {layer: flow for layer, _, flow in tower.gcode_flow(text)}
    for layer in (2, 10, 20):
        assert math.isclose(rows[layer], 3 + 9 * layer / 20, abs_tol=0.02), (layer, rows[layer])
    got = tb.check(text)
    assert got["straight"] and got["layers"] == 20 and math.isclose(got["end_mm3s"], 12, abs_tol=0.02), got
    _raises("found no wall speed line to change", lambda: tb.ramp(data, 3, 12))


def test_a_ramp_without_the_header_or_with_gaps():
    assert tb.ramp(_sliced(_gcode(header=False)), 3, 12)[1]["speed_lines_changed"] == 19
    assert tb.ramp(_sliced(_gcode(speed=900)), 3, 12)[1]["speed_lines_changed"] == 19
    assert tb.ramp(_sliced(_gcode(skip=(5,))), 3, 12)[1]["speed_lines_changed"] == 18
    _raises("only 14 of 19 layers have a wall speed line", lambda: tb.ramp(_sliced(_gcode(skip=range(2, 7))), 3, 12))
    _raises("has no Metadata/plate_2.gcode", lambda: tb.ramp(_sliced(), 3, 12, 2))
    _raises("has no Metadata/plate_1.gcode", lambda: tb.ramp(b"G1 X1", 3, 12))
    _raises("end must be above start", lambda: tb.ramp(_sliced(), 12, 3))
    _raises("start must be above 0", lambda: tb.ramp(_sliced(), 0, 3))


def test_the_check_reads_what_takes_the_nozzle_away():
    text = tb.ramp(_sliced(), 3, 12)[0]
    text = _entries(text)["Metadata/plate_1.gcode"].decode()
    got = tb.check(text)
    assert (got["clump_check"], got["prime_tower"], got["timelapse"]) == (False, False, False), got
    assert [r["layer"] for r in got["table"]] == [10, 20]
    on = text.replace("detection = 0", "detection = 1").replace("tower = 0", "tower = 1").replace("type = 0", "type = 1")
    got = tb.check(on)
    assert (got["clump_check"], got["prime_tower"], got["timelapse"]) == (True, True, True), got
    bare = "\n".join(line for line in text.splitlines() if not line.startswith("; enable") and "timelapse" not in line)
    got = tb.check(bare)
    assert (got["clump_check"], got["prime_tower"], got["timelapse"]) == (None, None, None), got
    _raises("flow does not rise with height", lambda: tb.check(_gcode()))
    _raises("found no layers", lambda: tb.check("G1 X1"))
    lumpy = text.split("; Z_HEIGHT: 4.8\n")
    lumpy[1] = lumpy[1].replace("G1 F", "G1 F9", 1)
    assert tb.check("; Z_HEIGHT: 4.8\n".join(lumpy))["straight"] is False


def test_the_tools_write_new_files_and_never_over_one():
    saved = api_server._UPLOADS
    with tempfile.TemporaryDirectory() as folder:
        api_server._UPLOADS = folder
        try:
            Path(folder, "t.3mf").write_bytes(_project())
            Path(folder, "v.gcode.3mf").write_bytes(_sliced())
            got = tool.apply_slice_settings("t.3mf", {"layer_height": "0.48"})
            assert got["file"] == "t.planned.3mf" and Path(folder, got["file"]).is_file(), got
            assert "already exists" in tool.apply_slice_settings("t.3mf", {})["error"]
            got = tool.ramp_flow_tower("v.gcode.3mf", 3, 12)
            assert got["file"] == "v.ramped.gcode.3mf", got
            assert "already exists" in tool.ramp_flow_tower("v.gcode.3mf", 3, 12)["error"]
            assert tool.read_flow_tower(got["file"])["straight"] is True
            assert Path(folder, "v.gcode.3mf").read_bytes() == _sliced() or _entries(
                Path(folder, "v.gcode.3mf").read_bytes()) == _entries(_sliced())
        finally:
            api_server._UPLOADS = saved


def test_the_tools_answer_bad_input_with_an_error_dict():
    for got in (
        tool.plan_calibration_tower("x", 0.6, 1, 2),
        tool.plan_calibration_tower("temperature", "n", 1, 2),
        tool.apply_slice_settings("no-such.3mf", {}),
        tool.ramp_flow_tower("no-such.3mf", 3, 12),
        tool.ramp_flow_tower("x.3mf", 3, 12, plate=0),
        tool.read_flow_tower("no-such.gcode"),
        tool.read_flow_tower("x.gcode", plate=True),
    ):
        assert set(got) == {"error"} and got["error"], got
    assert tool.plan_calibration_tower("temperature", 0.6, 195, 210, 0)["steps"] == 4


COARSE = ("20", "15", "10"), ("5", "0", "m5"), ("m20", "m15", "m10")  # back row first, left to right


def _mesh(x, y):
    """A 30 x 20 x 1.4 mm wedge of four corners, its low left corner at x, y."""
    corners = ((x, y, 0), (x + 30, y, 0), (x, y + 20, 0), (x, y, 1.4))
    points = "".join(f'<vertex x="{a:g}" y="{b:g}" z="{c:g}" />' for a, b, c in corners)
    faces = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}" />' for a, b, c in ((0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3)))
    return f"<mesh><vertices>{points}</vertices><triangles>{faces}</triangles></mesh>"


def _model(names=None, moved=False):
    """A test model laid out as COARSE, or some names in one row. moved puts each tile's place in its build item."""
    if names is None:
        places = [(f"flowrate_{n}", c * 40, (2 - r) * 30) for r, row in enumerate(COARSE) for c, n in enumerate(row)]
    else:
        places = [(n, i * 40, 0) for i, n in enumerate(names)]
    objects, items = [], []
    for i, (name, x, y) in enumerate(sorted(places), 1):
        objects.append(f'<object id="{i}" name="{name}" type="model">{_mesh(0, 0) if moved else _mesh(x, y)}</object>')
        move = f' transform="1 0 0 0 1 0 0 0 1 {x} {y} 0"' if moved else ""
        items.append(f'<item objectid="{i}"{move}/>')
    return _zip({"3D/3dmodel.model": f"<model><resources>{''.join(objects)}</resources>"
                                     f"<build>{''.join(items)}</build></model>"})


def _base(objects=1, part_extruder="", **extra):
    settings = {"printable_area": ["0x0", "300x0", "300x200", "0x200"], "initial_layer_print_height": "0.25",
                "layer_height": "0.2", "enable_prime_tower": "1", "enable_wrapping_detection": "1",
                "timelapse_type": "0", "reduce_crossing_wall": "0", "top_surface_speed": ["200", "30"],
                "internal_solid_infill_speed": ["250", "250"], "different_settings_to_system": ["wall_loops", ""]} | extra
    part = f'<metadata key="extruder" value="{part_extruder}"/>' if part_extruder else ""
    one = ('<object id="2"><metadata key="name" value="mat"/><metadata key="extruder" value="6"/>'
           f'<part id="1" subtype="normal_part">{part}</part></object>')
    plate = ('  <plate>\n    <metadata key="plater_id" value="1"/>\n    <metadata key="filament_maps" value="1 2"/>\n'
             '    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>\n    <model_instance>\n'
             '      <metadata key="object_id" value="2"/>\n    </model_instance>\n  </plate>\n')
    return _zip({tb.PROJECT: json.dumps(settings), "Metadata/model_settings.config":
                 f"<config>\n{one * objects}\n{plate}</config>\n",
                 "3D/3dmodel.model": '<model><metadata name="Application">BambuStudio-1</metadata></model>',
                 "Metadata/plate_1.png": "png", "3D/Objects/object_9.model": "old",
                 "Metadata/custom_gcode_per_layer.xml": "<pause/>"})


def _tiles(data):
    """{tile name: its settings} and {tile name: its build transform} of a built project."""
    entries = _entries(data)
    blocks = re.findall(r'<object id="(\d+)">(.*?)</object>', entries["Metadata/model_settings.config"].decode(), re.S)
    moves = {i: [float(v) for v in t.split()] for i, t in re.findall(
        r'<item objectid="(\d+)"[^>]*transform="([^"]+)"', entries["3D/3dmodel.model"].decode())}
    settings = {i: dict(re.findall(r'<metadata key="(\w+)" value="([^"]*)"', body.split("<part")[0])) for i, body in blocks}
    return ({s["name"]: s for s in settings.values()}, {settings[i]["name"]: moves[i] for i in settings})


def test_flow_tiles_take_their_ratio_from_their_name_and_keep_the_layout():
    data, info = tb.flow_tiles(_base(), _model(), 0.6, 7)
    settings, moves = _tiles(data)
    assert {n: s["print_flow_ratio"] for n, s in settings.items()} == {
        f"flowrate_{n}": f"{1 + int(n.replace('m', '-')) / 100:.2f}" for row in COARSE for n in row}
    assert info["layout"] == [["20", "15", "10"], ["5", "0", "-5"], ["-20", "-15", "-10"]], info["layout"]
    assert moves["flowrate_0"][9:11] == [150, 100] and moves["flowrate_20"][9:11] == [110, 130], moves
    middle = next(t for t in info["tiles"] if t["label"] == "0")
    assert (middle["flow_ratio"], middle["x"], middle["y"]) == (1.0, 150, 100), middle
    assert tb.flow_tiles(_base(), _model(moved=True), 0.6, 7)[1] == info


def test_flow_tiles_are_set_as_the_slicers_own_test_sets_them():
    data, info = tb.flow_tiles(_base(), _model(), 0.6, 7)
    got = _tiles(data)[0]["flowrate_0"]
    want = {"extruder": "6", "wall_loops": "3", "top_one_wall_type": "topmost", "sparse_infill_density": "35%",
            "top_area_threshold": "100%", "bottom_shell_layers": "1", "top_shell_layers": "5",
            "detect_thin_wall": "1", "filter_out_gap_fill": "0", "sparse_infill_pattern": "zig-zag",
            "top_surface_line_width": "0.72", "internal_solid_infill_line_width": "0.72",
            "top_surface_pattern": "monotonic", "infill_direction": "45", "ironing_type": "no ironing",
            "top_surface_speed": "32,30", "internal_solid_infill_speed": "32,32", "top_solid_infill_flow_ratio": "1,1"}
    assert {k: got[k] for k in want} == want, got
    entries = _entries(data)
    project = json.loads(entries[tb.PROJECT])
    assert {k: project[k] for k in ("layer_height", "initial_layer_print_height", "reduce_crossing_wall",
                                    "enable_wrapping_detection", "enable_prime_tower", "timelapse_type")} == {
        "layer_height": "0.3", "initial_layer_print_height": "0.3", "reduce_crossing_wall": "1",
        "enable_wrapping_detection": "0", "enable_prime_tower": "0", "timelapse_type": "0"}
    assert set(project["different_settings_to_system"][0].split(";")) == {
        "wall_loops", "layer_height", "initial_layer_print_height", "reduce_crossing_wall",
        "enable_wrapping_detection", "enable_prime_tower"}
    assert info["top_speed"] == 32
    config = entries["Metadata/model_settings.config"].decode()
    assert 'key="filament_maps" value="1 2"' in config and "thumbnail" not in config
    assert config.count("<model_instance>") == 9 and 'value="mat"' not in config
    assert "BambuStudio-1" in entries["3D/3dmodel.model"].decode()
    assert not {"Metadata/plate_1.png", "Metadata/custom_gcode_per_layer.xml"} & set(entries)
    meshes = [n for n in entries if n.startswith("3D/Objects/")]
    assert len(meshes) == 9 and b"old" not in entries["3D/Objects/object_9.model"]
    assert entries["3D/_rels/3dmodel.model.rels"].count(b"<Relationship ") == 9
    assert 'x="-15.000000" y="-10.000000" z="-0.700000"' in entries["3D/Objects/object_1.model"].decode()


def test_flow_tiles_scale_with_the_nozzle():
    for nozzle, layer, first, z_scale, xy in ((0.4, 0.2, 0.25, 1.45 / 1.4, 1), (0.6, 0.3, 0.3, 1.5, 1),
                                              (0.8, 0.4, 0.4, 2.0, 0.8 / 0.6)):
        data, info = tb.flow_tiles(_base(), _model(), nozzle, 7)
        assert (info["layer_height"], info["first_layer"]) == (layer, first), (nozzle, info)
        assert math.isclose(info["z_scale"], z_scale, abs_tol=1e-4) and math.isclose(info["xy_scale"], xy, abs_tol=1e-4)
        move = _tiles(data)[1]["flowrate_20"]
        assert math.isclose(move[0], xy, abs_tol=1e-4) and math.isclose(move[4], xy, abs_tol=1e-4)
        assert math.isclose(move[8], z_scale, abs_tol=1e-4) and math.isclose(move[11], 0.7 * z_scale, abs_tol=1e-4)
        assert math.isclose(move[9], 150 - 40 * xy, abs_tol=1e-3) and math.isclose(move[10], 100 + 30 * xy, abs_tol=1e-3)


def test_flow_tiles_hold_the_speed_to_the_max_flow():
    assert tb.flow_tiles(_base(), _model(), 0.4, 7)[1]["top_speed"] == 72
    data, info = tb.flow_tiles(_base(), _model(), 0.6, 500)
    got = _tiles(data)[0]["flowrate_0"]
    assert (got["top_surface_speed"], got["internal_solid_infill_speed"]) == ("200,30", "250,250"), got
    assert info["top_speed"] == 200


def test_flow_tiles_print_with_the_base_objects_filament():
    assert _tiles(tb.flow_tiles(_base(), _model(), 0.6, 7)[0])[0]["flowrate_m5"]["extruder"] == "6"
    data = tb.flow_tiles(_base(part_extruder="3"), _model(), 0.6, 7)[0]
    assert {s["extruder"] for s in _tiles(data)[0].values()} == {"3"}


def test_flow_tiles_refuse_what_they_cannot_build():
    sliced = _zip({tb.PROJECT: "{}", "Metadata/model_settings.config": "", "3D/3dmodel.model": "",
                   "Metadata/plate_1.gcode": "G1"})
    for words, args in (
        ("not a 3MF project", (b"nope", _model(), 0.6, 7)),
        ("not a 3MF project", (_zip({"a": "b"}), _model(), 0.6, 7)),
        ("lacks the bed size", (_base(printable_area=None), _model(), 0.6, 7)),
        ("no usable top_surface_speed", (_base(top_surface_speed=None), _model(), 0.6, 7)),
        ("must hold one object", (_base(objects=2), _model(), 0.6, 7)),
        ("already sliced", (sliced, _model(), 0.6, 7)),
        ("the model file is not a 3MF", (_base(), b"nope", 0.6, 7)),
        ("no flowrate objects", (_base(), _model(["cube"]), 0.6, 7)),
        ("no flowrate objects", (_base(), _zip({"a": "b"}), 0.6, 7)),
        ("'flowrate_x' is not", (_base(), _model(["flowrate_0", "flowrate_x"]), 0.6, 7)),
        ("'cube' is not", (_base(), _model(["flowrate_0", "cube"]), 0.6, 7)),
        ("nozzle_mm", (_base(), _model(), 0.05, 7)),
        ("nozzle_mm", (_base(), _model(), 1.4, 7)),
        ("max_flow_mm3s must be above 0", (_base(), _model(), 0.6, 0)),
        ("max_flow_mm3s must be above 0", (_base(), _model(), 0.6, float("nan"))),
        ("too low", (_base(), _model(), 0.6, 0.1)),
    ):
        _raises(words, lambda: tb.flow_tiles(*args))


def test_the_tile_tool_writes_one_new_file():
    saved = api_server._UPLOADS
    with tempfile.TemporaryDirectory() as folder:
        api_server._UPLOADS = folder
        try:
            Path(folder, "mat.3mf").write_bytes(_base())
            Path(folder, "pass1.3mf").write_bytes(_model())
            got = tool.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)
            assert got["file"] == "mat.flow_tiles.3mf" and len(got["tiles"]) == 9, got
            assert Path(folder, got["file"]).is_file()
            assert "already exists" in tool.build_flow_rate_tiles("mat.3mf", "pass1.3mf", 0.6, 7)["error"]
            assert set(tool.build_flow_rate_tiles("mat.3mf", "no.3mf", 0.6, 7)) == {"error"}
        finally:
            api_server._UPLOADS = saved


def test_the_docstrings_fit_and_the_hints_are_right():
    for name, read_only in (("plan_calibration_tower", True), ("apply_slice_settings", False),
                            ("ramp_flow_tower", False), ("read_flow_tower", True),
                            ("build_flow_rate_tiles", False)):
        doc = inspect.getdoc(getattr(tool, name))
        assert len(doc) <= 2048 and "sends nothing to a printer" in doc, (name, len(doc))
        assert _registry.ANNOTATIONS[name][1:4] == (read_only, False, read_only), name
        for param in inspect.signature(getattr(tool, name)).parameters:
            assert f"{param}:" in doc, (name, param)


PRIORITY = ["0", "5", "-5", "10", "-10", "15", "-15", "20", "-20"]
PRINTABLE_EXTRUDER = ["0x0,275x0,275x200,0x200", "25x0,300x0,300x200,25x200"]
SPOTS = [(30.0 + 60 * (k % 4), 40.0 + 60 * (k // 4)) for k in range(9)]


def _points_model(points: list[tuple[float, float, float]]):
    """A one-tile test model (flowrate_0) whose mesh has exactly these vertices."""
    vertices = "".join(f'<vertex x="{a:g}" y="{b:g}" z="{c:g}" />' for a, b, c in points)
    mesh = f'<mesh><vertices>{vertices}</vertices><triangles><triangle v1="0" v2="1" v3="2" /></triangles></mesh>'
    return _zip({"3D/3dmodel.model": '<model><resources><object id="1" name="flowrate_0" type="model">'
                                     f'{mesh}</object></resources><build><item objectid="1"/></build></model>'})


def _tab_model(side: int):
    """One flow rate tile: a 40 x 20 face and a 20 x 10 label tab on the +y side (side 1) or the -y side (side -1)."""
    tab = (20, 30) if side > 0 else (-10, 0)
    corners = [(0, 0), (40, 0), (40, 20), (0, 20), (10, tab[0]), (30, tab[0]), (30, tab[1]), (10, tab[1])]
    return _points_model([(a, b, 0) for a, b in corners])


def test_without_a_placement_the_new_keys_say_what_was_built():
    data, info = tb.flow_tiles(_base(), _model(), 0.6, 7)
    assert tb.flow_tiles(_base(), _model(), 0.6, 7, None)[0] == data
    assert (info["line_mm"], info["line_angle"], info["height"], info["placed"]) == (0.72, 45, 2.1, False), info
    assert info["area"] == [0.0, 0.0, 300.0, 200.0] and info["printer_model"] == "", info
    assert tb.flow_tiles(_base(printer_model="Bambu Lab H2D"), _model(), 0.6, 7)[1]["printer_model"] == "Bambu Lab H2D"
    assert all(len(t["size"]) == 2 and len(t["face"]) == 4 for t in info["tiles"]), info["tiles"]


def test_a_tab_stays_out_of_the_face():
    for side, rel_y in ((1, (-15.0, 5.0)), (-1, (-5.0, 15.0))):
        tile = tb.flow_tiles(_base(), _tab_model(side), 0.6, 7)[1]["tiles"][0]
        assert tile["size"] == [40.0, 30.0], tile
        xs = [p[0] - tile["x"] for p in tile["face"]]
        ys = [p[1] - tile["y"] for p in tile["face"]]
        assert (min(xs), max(xs)) == (-20.0, 20.0) and (min(ys), max(ys)) == rel_y, (side, tile)
    tile = tb.flow_tiles(_base(), _model(["flowrate_0"]), 0.6, 7)[1]["tiles"][0]
    assert tile["size"] == [30.0, 20.0], tile
    xs = [p[0] - tile["x"] for p in tile["face"]]
    ys = [p[1] - tile["y"] for p in tile["face"]]
    assert (min(xs), max(xs), min(ys), max(ys)) == (-15.0, 15.0, -10.0, 10.0), tile


def test_a_placement_sets_the_centres_in_priority_order():
    calls = []

    def place(sizes, area, height, line, angle):
        calls.append((sizes, area, height, line, angle))
        return SPOTS

    data, info = tb.flow_tiles(_base(extruder_printable_area=PRINTABLE_EXTRUDER), _model(), 0.6, 7, place)
    assert len(calls) == 1
    sizes, area, height, line, angle = calls[0]
    assert sizes == [(30.0, 20.0)] * 9 and area == (25.0, 0.0, 275.0, 200.0), calls[0]
    assert math.isclose(height, 2.1) and line == 0.72 and angle == 45.0, calls[0]
    _, moves = _tiles(data)
    for k, label in enumerate(PRIORITY):
        name = f"flowrate_{label.replace('-', 'm')}"
        assert (moves[name][9], moves[name][10]) == SPOTS[k], (name, moves[name])
    assert {t["label"]: (t["x"], t["y"]) for t in info["tiles"]} == {
        label: SPOTS[k] for k, label in enumerate(PRIORITY)}, info["tiles"]
    assert info["placed"] is True
    assert info["layout"] == [["-20"], ["-10", "15", "-15", "20"], ["0", "5", "-5", "10"]], info["layout"]


def test_without_an_extruder_area_the_tiles_may_use_the_whole_bed():
    calls = []
    tb.flow_tiles(_base(), _model(), 0.6, 7, lambda *args: calls.append(args[1]))
    assert calls == [(0.0, 0.0, 300.0, 200.0)], calls


def test_a_placement_that_returns_none_keeps_the_centred_block():
    data, info = tb.flow_tiles(_base(), _model(), 0.6, 7, lambda *args: None)
    assert data == tb.flow_tiles(_base(), _model(), 0.6, 7)[0] and info["placed"] is False


def test_a_centre_off_the_bed_is_refused_by_the_bed_check():
    base = _base(extruder_printable_area=PRINTABLE_EXTRUDER)
    off = [(300.0, 100.0)] + SPOTS[1:]    # only the first tile: its right edge is 15 mm past the 300 mm bed
    _raises("leaves the printable area", lambda: tb.flow_tiles(base, _model(), 0.6, 7, lambda *args: off))


def test_overlapping_centres_are_refused_by_the_overlap_check():
    base = _base(extruder_printable_area=PRINTABLE_EXTRUDER)
    twins = [(30.0, 40.0), (30.0, 40.0)] + SPOTS[2:]
    _raises("two tiles overlap", lambda: tb.flow_tiles(base, _model(), 0.6, 7, lambda *args: twins))


def test_a_wrong_number_of_centres_is_refused_by_the_count_check():
    base = _base(extruder_printable_area=PRINTABLE_EXTRUDER)
    _raises("centres", lambda: tb.flow_tiles(base, _model(), 0.6, 7, lambda *args: SPOTS[:3]))


def test_a_missing_null_or_empty_extruder_area_is_the_bed_box():
    for extra in ({}, {"extruder_printable_area": None}, {"extruder_printable_area": []}):
        info = tb.flow_tiles(_base(**extra), _model(), 0.6, 7)[1]
        assert info["area"] == [0.0, 0.0, 300.0, 200.0], (extra, info["area"])


def test_an_unreadable_extruder_area_is_refused():
    bad = ("0x0,300x0,300x200,0x200",                          # a string, not a list
           [5],                                               # a list holding a non-string
           ["0x0,1xq,300x200"],                               # an entry with a point that is not a number
           ["0x0,10x0,10x10,0x10", "100x0,110x0,110x10,100x10"])   # two areas that do not overlap
    for value in bad:
        _raises("extruder_printable_area is not readable",
                lambda: tb.flow_tiles(_base(extruder_printable_area=value), _model(), 0.6, 7))


def test_scaled_tiles_carry_their_scale_into_size_face_and_placement():
    xy = 0.8 / 0.6
    tab = _tab_model(1)

    def check(tile: dict) -> None:
        assert all(math.isclose(a, b, abs_tol=2e-3) for a, b in zip(tile["size"], (40 * xy, 30 * xy))), tile
        xs = [p[0] - tile["x"] for p in tile["face"]]
        ys = [p[1] - tile["y"] for p in tile["face"]]
        assert math.isclose(min(xs), -20 * xy, abs_tol=2e-3) and math.isclose(max(xs), 20 * xy, abs_tol=2e-3), tile
        assert math.isclose(min(ys), -15 * xy, abs_tol=2e-3) and math.isclose(max(ys), 5 * xy, abs_tol=2e-3), tile

    info = tb.flow_tiles(_base(), tab, 0.8, 7)[1]
    assert math.isclose(info["xy_scale"], xy, abs_tol=1e-4), info
    check(info["tiles"][0])
    sizes_seen = []

    def place(sizes, area, height, line, angle):
        sizes_seen.append(sizes)
        return [(150.0, 100.0)]

    placed = tb.flow_tiles(_base(), tab, 0.8, 7, place)[1]
    assert len(sizes_seen) == 1 and len(sizes_seen[0]) == 1, sizes_seen
    assert all(math.isclose(a, b, abs_tol=2e-3) for a, b in zip(sizes_seen[0][0], (40 * xy, 30 * xy))), sizes_seen
    assert (placed["tiles"][0]["x"], placed["tiles"][0]["y"]) == (150.0, 100.0), placed["tiles"]
    check(placed["tiles"][0])


def test_a_face_is_never_larger_than_its_tile():
    # 15 mm deep, the near side 40 mm wide and the far side 20 mm wide: no tab, so the face is the whole box
    model = _points_model([(0, 0, 0), (40, 0, 0), (30, 15, 0), (10, 15, 0)])
    tile = tb.flow_tiles(_base(), model, 0.6, 7)[1]["tiles"][0]
    assert tile["size"] == [40.0, 15.0], tile
    xs = [p[0] - tile["x"] for p in tile["face"]]
    ys = [p[1] - tile["y"] for p in tile["face"]]
    assert (min(xs), max(xs), min(ys), max(ys)) == (-20.0, 20.0, -7.5, 7.5), tile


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
