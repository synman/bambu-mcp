"""skills/cad-design: the part checks, the engine lookup, render and draw, and the skill's own numbers.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_cad_design.py
No test needs the PythonSCAD engine: a fake engine script stands in for it.
"""

import argparse
import importlib.util
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import traceback
import types
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent
SKILL_DIR = ROOT / "skills" / "cad-design"
SCRIPT = SKILL_DIR / "scripts" / "part_check.py"
SKILL_MD = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
TMP = Path(tempfile.mkdtemp(prefix="cad-design-test-"))

_spec = importlib.util.spec_from_file_location("part_check", SCRIPT)
pc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pc)

CHECKS = ("fits_bed", "watertight", "flat_base", "overhang", "small_size")


def box_tris(x, y, z):
    """A closed box, 12 triangles, outward winding."""
    p = np.array([[0, 0, 0], [x, 0, 0], [x, y, 0], [0, y, 0],
                  [0, 0, z], [x, 0, z], [x, y, z], [0, y, z]], dtype=float)
    quads = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (3, 7, 6, 2), (0, 4, 7, 3), (1, 2, 6, 5)]
    out = []
    for a, b, c, d in quads:
        out.append([p[a], p[b], p[c]])
        out.append([p[a], p[c], p[d]])
    return np.array(out)


def sloped(deg):
    """One triangle whose outward normal points deg degrees below the horizon."""
    t = np.radians(deg)
    p0 = np.array([0.0, 0.0, 0.0])
    p1 = np.array([10.0, 0.0, 0.0])
    p2 = np.array([0.0, 10 * np.sin(t), 10 * np.cos(t)])
    return np.array([[p0, p2, p1]])


def binary_stl(tris):
    body = b"".join(b"\x00" * 12 + np.asarray(t, "<f4").tobytes() + b"\x00\x00" for t in tris)
    return b"\x00" * 80 + struct.pack("<I", len(tris)) + body


def ascii_stl(tris):
    lines = ["solid box"]
    for t in tris:
        lines += ["  facet normal 0 0 0", "    outer loop"]
        lines += [f"      vertex {v[0]:g} {v[1]:g} {v[2]:g}" for v in t]
        lines += ["    endloop", "  endfacet"]
    lines.append("endsolid box")
    return ("\n".join(lines) + "\n").encode()


def write(path, data):
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


BOX_STL = write(TMP / "box.stl", binary_stl(box_tris(10, 20, 30)))


FAKE_BODIES = {
    "box": "shutil.copyfile(BOX, out)",
    "empty": "open(out, 'wb').close()",
    "exit3": "sys.exit(3)",
    "stderr": "sys.stderr.write('first line\\nboom: the part is open\\n\\n'); sys.exit(3)",
    "longerr": "sys.stderr.write('x' * 500 + '\\n'); sys.exit(3)",
    "sleep": "import time; time.sleep(30)",
    "silent": "pass",
}


def fake_engine_text(mode):
    """A stand-in engine program: 'box' writes the box STL to -o, 'empty' writes nothing, the others fail or wait."""
    return (
        f"#!{sys.executable}\n"
        "import shutil, sys\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        f"BOX = {str(BOX_STL)!r}\n"
        f"{FAKE_BODIES[mode]}\n"
    )


def fake_engine(mode, name="engine"):
    path = TMP / f"{name}_{mode}.py"
    path.write_text(fake_engine_text(mode), encoding="utf-8")
    path.chmod(0o755)
    return path


def run_cli(args, env=None):
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                          env=os.environ.copy() if env is None else env, timeout=120)
    return proc.returncode, proc.stdout.strip()


def _check_row(name):
    return [line for line in SKILL_MD.splitlines() if line.startswith(f"| `{name}` |")]


# --- reading and measuring -------------------------------------------------

def test_a_box_measures_right():
    got = pc.measure(box_tris(10, 20, 30))
    assert got["triangles"] == 12, got
    assert got["size_mm"] == [10, 20, 30] and got["min_mm"] == [0, 0, 0] and got["max_mm"] == [10, 20, 30], got
    assert abs(got["volume_mm3"] - 6000) < 1e-6, got
    assert got["watertight"] is True and got["open_edges"] == 0, got


def test_binary_and_ascii_stl_read_back_equal():
    tris = box_tris(10, 20, 30)
    got_bin = pc.read_stl(write(TMP / "box_bin.stl", binary_stl(tris)))
    got_ascii = pc.read_stl(write(TMP / "box_ascii.stl", ascii_stl(tris)))
    assert got_bin.shape == (12, 3, 3), got_bin.shape
    assert np.array_equal(got_bin, got_ascii) and np.array_equal(got_bin, tris)


def test_read_stl_refuses_bad_files():
    cases = {
        "empty": (b"", "empty"),
        "text": (b"hello there, not a mesh\n", "neither a binary nor an ASCII STL"),
        "count": (b"\x00" * 80 + struct.pack("<I", 5) + binary_stl(box_tris(1, 1, 1))[84:], "does not fit"),
        "no triangles": (b"\x00" * 80 + struct.pack("<I", 0), "no triangles"),
        "ascii without facets": (b"solid x\n  vertex 1 2 3\nendsolid x\n", "no complete triangles"),
    }
    for label, (data, words) in cases.items():
        path = write(TMP / f"bad_{label.replace(' ', '_')}.stl", data)
        try:
            pc.read_stl(path)
        except ValueError as exc:
            assert words in str(exc), (label, str(exc))
        else:
            raise AssertionError(label)


def test_one_triangle_removed_is_not_watertight():
    got = pc.measure(box_tris(10, 20, 30)[1:])
    assert got["watertight"] is False and got["open_edges"] == 3, got


def test_points_are_rounded_to_a_tenth_of_a_micron_before_matching():
    near = box_tris(10, 20, 30)
    near[0, 0, 0] += 1e-7
    assert pc.measure(near)["watertight"] is True
    far = box_tris(10, 20, 30)
    far[0, 0, 0] += 1e-3
    assert pc.measure(far)["watertight"] is False


# --- planted faults: each must go red ---------------------------------------

def test_planted_bed_fault_goes_red():
    got = pc.printable(box_tris(300, 20, 20), bed=(256, 256, 256))
    assert got["fits_bed"]["ok"] is False, got["fits_bed"]


def test_planted_flat_base_fault_goes_red():
    # a 10 mm cube turned 45 degrees about y stands on an edge: no triangle lies flat on the lowest plane
    c, s = np.cos(np.radians(45)), np.sin(np.radians(45))
    rot = np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])
    got = pc.printable(box_tris(10, 10, 10) @ rot.T, bed=(325, 320, 320))
    assert got["flat_base"]["ok"] is False, got["flat_base"]


def test_planted_overhang_fault_goes_red():
    got = pc.printable(sloped(60), bed=(325, 320, 320))
    assert got["overhang"]["ok"] is False and got["overhang"]["value"] > 0, got["overhang"]


def test_planted_small_size_fault_goes_red():
    got = pc.printable(box_tris(0.5, 10, 10), bed=(325, 320, 320), nozzle=0.4)
    assert got["small_size"]["ok"] is False, got["small_size"]


# --- one test per row of the state model -------------------------------------

def test_row_fits_bed_compares_each_axis_to_the_bed():
    tris = box_tris(10, 20, 30)
    at = pc.printable(tris, bed=(10, 20, 30))["fits_bed"]
    assert at["ok"] is True and at["value"] == [10, 20, 30] and at["limit"] == [10, 20, 30], at
    assert pc.printable(tris, bed=(10, 20, 29.9))["fits_bed"]["ok"] is False


def test_row_watertight_reports_open_edges():
    assert pc.printable(box_tris(10, 20, 30), bed=(325, 320, 320))["watertight"]["ok"] is True
    open_box = pc.printable(box_tris(10, 20, 30)[1:], bed=(325, 320, 320))["watertight"]
    assert open_box["ok"] is False and open_box["value"] == 3 and open_box["limit"] == 0, open_box


def test_row_flat_base_limit_and_tolerance():
    side = pc.FLAT_BASE_MIN_MM2 / 10
    at = pc.printable(box_tris(side, 10, 10), bed=(325, 320, 320))["flat_base"]
    assert at["ok"] is True and abs(at["value"] - pc.FLAT_BASE_MIN_MM2) < 1e-9 and at["limit"] == pc.FLAT_BASE_MIN_MM2, at
    assert pc.printable(box_tris(side - 0.5, 10, 10), bed=(325, 320, 320))["flat_base"]["ok"] is False

    def sheet(lift):
        t1 = [[0, 0, 0], [5, 0, 0], [0, 5, 0]]
        t2 = [[5, 0, 0], [5, 5, 0], [0, 5, lift]]
        return np.array([t1, t2], dtype=float)
    assert pc.printable(sheet(0.005), bed=(325, 320, 320))["flat_base"]["ok"] is True
    assert pc.printable(sheet(0.02), bed=(325, 320, 320))["flat_base"]["ok"] is False


def test_row_overhang_limit_is_the_named_angle():
    below = pc.printable(sloped(pc.OVERHANG_DEG - 1), bed=(325, 320, 320))["overhang"]
    above = pc.printable(sloped(pc.OVERHANG_DEG + 1), bed=(325, 320, 320))["overhang"]
    assert below["ok"] is True and below["value"] == 0, below
    assert above["ok"] is False and above["value"] > 0, above


def test_row_small_size_limit_is_the_named_multiple_of_the_nozzle():
    nozzle = 0.4
    edge = pc.SMALL_FACTOR * nozzle
    ok = pc.printable(box_tris(edge, 10, 10), bed=(325, 320, 320), nozzle=nozzle)["small_size"]
    bad = pc.printable(box_tris(edge - 0.01, 10, 10), bed=(325, 320, 320), nozzle=nozzle)["small_size"]
    assert ok["ok"] is True and ok["limit"] == edge, ok
    assert bad["ok"] is False, bad


# --- the skill states the same numbers ---------------------------------------

def test_the_skill_states_the_named_limits():
    assert f"{pc.FLAT_BASE_MIN_MM2:g} mm²" in SKILL_MD
    assert f"{pc.OVERHANG_DEG:g} degrees" in SKILL_MD
    assert f"{pc.SMALL_FACTOR:g} × nozzle" in SKILL_MD
    assert f"within {pc.FLAT_TOL_MM:g} mm of the lowest z" in SKILL_MD


def test_the_skill_table_says_what_overhang_and_small_size_cannot_see():
    for name in CHECKS:
        assert len(_check_row(name)) == 1, (name, _check_row(name))
    for name in ("overhang", "small_size"):
        row = _check_row(name)[0]
        assert "wall thickness" in row and "bridge" in row, row


# --- engine lookup, render, draw -------------------------------------------------

def test_engine_env_var_wins_when_it_names_a_file():
    mine = write(TMP / "my_engine", "x")
    with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(mine)}):
        assert pc.find_engine() == str(mine)


def test_engine_lookup_order_and_error():
    home = TMP / "home"
    default = home / ".bambu-mcp" / "pythonscad" / "build" / "PythonSCAD.app" / "Contents" / "MacOS" / "PythonSCAD"
    default.parent.mkdir(parents=True, exist_ok=True)
    write(default, "x")
    code, out = run_cli(["engine"], env={"HOME": str(home), "PATH": ""})
    assert code == 0 and json.loads(out) == {"engine": str(default)}, (code, out)
    code, out = run_cli(["engine"], env={"HOME": str(home), "PATH": "", "BAMBU_CAD_ENGINE": str(TMP / "gone")})
    assert code == 0 and json.loads(out) == {"engine": str(default)}, (code, out)
    bare_path_dir = TMP / "bin"
    bare_path_dir.mkdir(exist_ok=True)
    on_path = write(bare_path_dir / "pythonscad", "x")
    on_path.chmod(0o755)
    code, out = run_cli(["engine"], env={"HOME": str(TMP / "nohome"), "PATH": str(bare_path_dir)})
    assert code == 0 and json.loads(out) == {"engine": str(on_path)}, (code, out)
    code, out = run_cli(["engine"], env={"HOME": str(TMP / "nohome"), "PATH": ""})
    assert code == 1 and len(out.splitlines()) == 1, (code, out)
    assert json.loads(out) == {"error": "no PythonSCAD engine found. Set BAMBU_CAD_ENGINE to its path."}, out


def test_render_runs_the_engine_with_a_timeout_and_no_shell():
    scad = write(TMP / "part.scad", "cube(1);\n")
    out = TMP / "spy.stl"
    engine = fake_engine("box")
    seen = {}
    real_run = subprocess.run

    def spy(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return real_run(cmd, **kw)

    with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(engine)}), mock.patch.object(subprocess, "run", spy):
        pc.render(str(scad), str(out))
    assert seen["cmd"] == [str(engine), "-o", str(out), str(scad)], seen["cmd"]
    assert seen["timeout"] == 300 and pc.RENDER_TIMEOUT_S == 300, seen.get("timeout")
    assert not seen.get("shell", False)


def test_render_succeeds_with_a_fake_engine():
    with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(fake_engine("box"))}):
        got = pc.render(str(write(TMP / "ok.scad", "cube(1);\n")), str(TMP / "ok.stl"))
    assert got == {"stl": str(TMP / "ok.stl"), "triangles": 12}, got


def test_render_refuses_an_engine_exit_and_no_output():
    scad = str(write(TMP / "bad.scad", "cube(1);\n"))
    for mode, words in (("exit3", "exited with code 3"), ("empty", "wrote no STL"), ("silent", "wrote no STL")):
        with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(fake_engine(mode))}):
            try:
                pc.render(scad, str(TMP / f"{mode}.stl"))
            except ValueError as exc:
                assert words in str(exc), (mode, str(exc))
            else:
                raise AssertionError(mode)


def test_draw_writes_a_png():
    out = pc.draw(box_tris(10, 20, 30), str(TMP / "box.png"))
    assert Path(out).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", out


# --- the command line and the skill's examples ------------------------------

def test_cli_prints_one_json_object_and_fails_as_json():
    code, out = run_cli(["measure", str(BOX_STL)])
    assert code == 0 and len(out.splitlines()) == 1 and json.loads(out)["volume_mm3"] == 6000, (code, out)
    code, out = run_cli(["printable", str(BOX_STL), "--bed", "325", "320", "320"])
    got = json.loads(out)
    assert code == 0 and len(out.splitlines()) == 1 and set(got) == set(CHECKS) and got["fits_bed"]["ok"], (code, out)
    code, out = run_cli(["measure", str(TMP / "missing.stl")])
    assert code == 1 and "error" in json.loads(out), (code, out)
    assert got["small_size"]["limit"] == 0.8, got["small_size"]
    code, out = run_cli(["draw", str(BOX_STL), str(TMP / "cli.png")])
    assert code == 0 and json.loads(out) == {"png": str(TMP / "cli.png")}, (code, out)
    code, out = run_cli(["bogus"])
    assert code == 1 and "error" in json.loads(out), (code, out)


def test_every_command_example_names_a_real_command():
    parser = pc.build_parser()
    names = set(next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices)
    assert names == {"engine", "render", "measure", "printable", "draw"}, names
    examples = set(re.findall(r"PY SCRIPT\s+(\w+)", SKILL_MD))
    assert examples <= names, examples - names
    assert examples == names, names - examples
    assert "python3 scripts/" not in SKILL_MD and "Run the commands below" not in SKILL_MD


def test_the_skill_defines_the_two_plugin_paths_once():
    assert SKILL_MD.count("${CLAUDE_PLUGIN_DATA}/venv/bin/python3") == 1, SKILL_MD.count("${CLAUDE_PLUGIN_DATA}")
    assert SKILL_MD.count("${CLAUDE_PLUGIN_ROOT}/skills/cad-design/scripts/part_check.py") == 1
    assert "numpy and matplotlib" in SKILL_MD and "the server's own venv" not in SKILL_MD


def test_the_small_size_row_says_the_whole_part_and_its_bounding_box():
    row = _check_row("small_size")[0]
    assert "whole part" in row and "bounding box" in row, row
    assert "no feature is narrower" not in SKILL_MD


def test_printability_note_says_the_script_reads_the_bounding_box():
    note = (SKILL_DIR / "references" / "printability.md").read_text(encoding="utf-8")
    assert "bounding box" in note and "inside the part" in note


def test_skill_head_credit_and_length():
    assert len(SKILL_MD.splitlines()) <= 150, len(SKILL_MD.splitlines())
    head = SKILL_MD.split("---")[1].strip().splitlines()
    assert head[0] == "name: cad-design", head[0]
    desc = [line for line in head if line.startswith("description: ")]
    assert len(desc) == 1, head
    value = desc[0][len("description: "):]
    assert ": " not in value and " #" not in value and "Not for" in value, value
    assert "The way of working here was inspired by text-to-cad (MIT). See CREDITS.md." in SKILL_MD
    assert "Slicing is not in this version yet." in SKILL_MD
    assert "The engine install script is not in this version yet." in SKILL_MD


def test_printability_note_is_short_and_linked():
    note = (SKILL_DIR / "references" / "printability.md").read_text(encoding="utf-8")
    assert len(note.splitlines()) <= 60, len(note.splitlines())
    assert "references/printability.md" in SKILL_MD


def test_trust_a_check_after_it_failed_once_is_in_the_skill():
    assert "Trust a check only after it failed once" in SKILL_MD


def test_weld_rounding_keeps_sub_millimetre_points_apart():
    for shift in (2e-5, 4e-4):
        tris = box_tris(10, 20, 30)
        tris[0, 0, 0] += shift
        got = pc.measure(tris)
        assert got["watertight"] is False and got["open_edges"] > 0, (shift, got)


def test_an_edge_used_three_times_counts_as_open():
    extra = np.array([[[0, 0, 0], [0, 20, 0], [5, 5, 5]]], dtype=float)
    got = pc.measure(np.vstack([box_tris(10, 20, 30), extra]))
    assert got["open_edges"] == 3 and got["watertight"] is False, got


def test_volume_is_positive_for_an_inside_out_box():
    got = pc.measure(box_tris(10, 20, 30)[:, ::-1])
    assert abs(got["volume_mm3"] - 6000) < 1e-6 and got["watertight"] is True, got


def test_a_box_resting_on_the_bed_has_no_overhang():
    got = pc.printable(box_tris(10, 20, 30), bed=(325, 320, 320))["overhang"]
    assert got["ok"] is True and got["value"] == 0.0, got


def test_a_zero_area_triangle_does_not_fault_the_checks():
    degenerate = np.array([[[0, 0, 0], [5, 0, 0], [10, 0, 0]]], dtype=float)
    with np.errstate(divide="raise", invalid="raise"):
        got = pc.printable(np.vstack([box_tris(10, 20, 30), degenerate]), bed=(325, 320, 320))
    assert got["overhang"]["ok"] is True and got["overhang"]["value"] == 0.0, got["overhang"]


def test_the_engine_error_names_the_last_stderr_line():
    scad = str(write(TMP / "stderr.scad", "cube(1);\n"))
    with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(fake_engine("stderr"))}):
        try:
            pc.render(scad, str(TMP / "stderr.stl"))
        except ValueError as exc:
            assert str(exc) == "the engine exited with code 3: boom: the part is open", str(exc)
        else:
            raise AssertionError("no error")


def test_the_engine_error_keeps_a_long_stderr_line_to_300_characters():
    scad = str(write(TMP / "longerr.scad", "cube(1);\n"))
    with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(fake_engine("longerr"))}):
        try:
            pc.render(scad, str(TMP / "longerr.stl"))
        except ValueError as exc:
            assert str(exc) == f"the engine exited with code 3: {'x' * 300}", str(exc)
        else:
            raise AssertionError("no error")


def test_the_engine_timeout_reads_as_a_plain_line():
    scad = str(write(TMP / "slow.scad", "cube(1);\n"))
    with mock.patch.dict(os.environ, {"BAMBU_CAD_ENGINE": str(fake_engine("sleep"))}), \
            mock.patch.object(pc, "RENDER_TIMEOUT_S", 1):
        try:
            pc.render(scad, str(TMP / "slow.stl"))
        except ValueError as exc:
            assert str(exc) == "the engine did not finish in 1 seconds", str(exc)
        else:
            raise AssertionError("no timeout")


def test_engine_on_path_prefers_pythonscad_over_openscad():
    bin_dir = TMP / "path_bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("pythonscad", "openscad"):
        write(bin_dir / name, fake_engine_text("silent")).chmod(0o755)
    code, out = run_cli(["engine"], env={"HOME": str(TMP / "nohome"), "PATH": str(bin_dir)})
    assert code == 0 and json.loads(out) == {"engine": str(bin_dir / "pythonscad")}, (code, out)


def test_draw_png_is_pinned_at_960_by_320():
    data = Path(pc.draw(box_tris(10, 20, 30), str(TMP / "pin.png"))).read_bytes()
    assert struct.unpack(">II", data[16:24]) == (960, 320), struct.unpack(">II", data[16:24])


if __name__ == "__main__":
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
