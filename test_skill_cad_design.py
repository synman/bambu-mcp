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
    assert "scripts/install_pythonscad.sh" in SKILL_MD and "references/pythonscad-build.md" in SKILL_MD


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


# --- the PythonSCAD installer (scripts/install_pythonscad.sh) ---------------------

INSTALL = SKILL_DIR / "scripts" / "install_pythonscad.sh"
GUIDE_PATH = SKILL_DIR / "references" / "pythonscad-build.md"
PINNED = "30634633395d8ef97c6da05820cd037a8de50472"
PACKAGES = ("bison boost cairo cgal cmake double-conversion eigen flex fontconfig freetype gettext glew glib gmp "
            "harfbuzz hidapi libffi libxml2 libzip mpfr nettle ninja opencascade opencsg pkgconf python@3.12 ragel"
            ).split()
REFUSAL = "install_pythonscad: this build is proven only on an Apple Silicon Mac with Homebrew. Nothing was changed."
INSTALL_FLAGS = ("--dir", "--force", "--skip-brew", "--help")
ENGINE_REL = Path("build") / "PythonSCAD.app" / "Contents" / "MacOS" / "PythonSCAD"
CALLED = TMP / "called"


def install_text():
    return INSTALL.read_text(encoding="utf-8")


def guide_text():
    return GUIDE_PATH.read_text(encoding="utf-8")


def fake_bin(tag, uname_s="Darwin", uname_m="arm64", fail=("brew", "git", "cmake")):
    """A folder of fake commands. Each failing fake logs its call to CALLED/<tag>-<name> and exits 99."""
    bin_dir = TMP / f"bin_{tag}"
    bin_dir.mkdir(parents=True, exist_ok=True)
    write(bin_dir / "uname", f"#!/bin/sh\ncase \"$1\" in\n  -s) echo {uname_s} ;;\n  -m) echo {uname_m} ;;\nesac\n")
    (bin_dir / "uname").chmod(0o755)
    for name in fail:
        path = write(bin_dir / name, f"#!/bin/sh\nmkdir -p '{CALLED}'\ntouch '{CALLED}/{tag}-{name}'\nexit 99\n")
        path.chmod(0o755)
    return bin_dir


def called(tag, name):
    return (CALLED / f"{tag}-{name}").exists()


def run_install(args, bin_dir=None, home=None):
    path = ":".join([*([str(bin_dir)] if bin_dir else []), "/usr/bin", "/bin"])
    env = {"PATH": path, "HOME": str(home or TMP / "home")}
    proc = subprocess.run(["/bin/bash", str(INSTALL), *args], capture_output=True, text=True, env=env, timeout=120)
    return proc.returncode, proc.stdout, proc.stderr


def fake_built_engine(dir_, plate="exact (B-Rep): 1 solid", edit="exact (B-Rep): 1 solid",
                      off="segmented (PolySet): 1 solid", log=None):
    """A fake finished build at DIR/build/...: prints the STEP export line for the -o target it was given.
    With log, each run appends its arguments as one line to that file."""
    path = dir_ / ENGINE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = {"plate.step": "STEP export: " + plate, "edit.step": "STEP export: " + edit,
             "off.step": "STEP export: " + off}
    record = f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n" if log else ""
    text = (f"#!{sys.executable}\nimport sys\n{record}"
            f"LINES = {lines!r}\nprint(LINES[sys.argv[sys.argv.index('-o') + 1]])\n")
    write(path, text).chmod(0o755)
    return path


def test_installer_refuses_a_non_apple_silicon_host_before_making_anything():
    for tag, uname_s, uname_m in (("linux", "Linux", "x86_64"), ("intel", "Darwin", "x86_64")):
        target = TMP / f"refuse_{tag}"
        rc, out, err = run_install(["--dir", str(target)], fake_bin(tag, uname_s, uname_m))
        assert rc == 2 and out == "" and err.strip() == REFUSAL, (tag, rc, out, err)
        assert not target.exists(), tag


def test_installer_refuses_when_brew_is_not_on_path():
    target = TMP / "nobrew_target"
    rc, out, err = run_install(["--dir", str(target)], fake_bin("nobrew", fail=()))
    assert rc == 2 and out == "" and err.strip() == REFUSAL, (rc, out, err)
    assert not target.exists()


def test_help_prints_usage_and_makes_nothing():
    home = TMP / "home_help"
    rc, out, err = run_install(["--help"], fake_bin("help"), home)
    assert rc == 0 and out.startswith("Usage: install_pythonscad.sh") and err == "", (rc, out, err)
    assert not home.exists() and not called("help", "brew")


def test_an_existing_build_is_checked_and_not_rebuilt():
    d = TMP / "built"
    engine = fake_built_engine(d)
    rc, out, err = run_install(["--dir", str(d)], fake_bin("built"))
    assert rc == 0, (rc, out, err)
    lines = out.splitlines()
    assert lines[0] == f"install_pythonscad: already built at {engine}", out
    assert lines[1:4] == ["STEP export: exact (B-Rep): 1 solid", "STEP export: exact (B-Rep): 1 solid",
                          "STEP export: segmented (PolySet): 1 solid"], out
    assert lines[-1] == f"install_pythonscad: ready, engine at {engine}", out
    assert not list(CALLED.glob("built-*")), list(CALLED.glob("built-*"))


def test_an_existing_build_with_segmented_plate_exits_1():
    d = TMP / "built_bad_plate"
    fake_built_engine(d, plate="segmented (PolySet): 1 solid")
    rc, out, err = run_install(["--dir", str(d)], fake_bin("builtbadplate"))
    assert rc == 1 and "plate.step" in err and "install_pythonscad: ready, engine at" not in out, (rc, out, err)


def test_an_existing_build_with_wrong_edit_or_off_run_exits_1():
    for label, kwargs, run in (("edit", {"edit": "segmented (PolySet): 1 solid"}, "edit.step"),
                               ("off", {"off": "exact (B-Rep): 1 solid"}, "off.step")):
        d = TMP / f"built_bad_{label}"
        fake_built_engine(d, **kwargs)
        rc, out, err = run_install(["--dir", str(d)], fake_bin(f"builtbad{label}"))
        assert rc == 1 and run in err and "install_pythonscad: ready, engine at" not in out, (label, rc, out, err)


def test_brew_install_runs_first_and_stops_the_script_on_failure():
    d = TMP / "brewfirst"
    rc, out, err = run_install(["--dir", str(d)], fake_bin("brewfirst"))
    assert rc == 99 and called("brewfirst", "brew") and not called("brewfirst", "git"), (rc, out, err)


def test_skip_brew_goes_straight_to_the_source_step():
    d = TMP / "skipbrew"
    rc, out, err = run_install(["--dir", str(d), "--skip-brew"], fake_bin("skip"))
    assert rc == 99 and called("skip", "git") and not called("skip", "brew"), (rc, out, err)
    assert not called("skip", "cmake")


def test_force_removes_only_the_build_folder_then_rebuilds():
    d = TMP / "forced"
    fake_built_engine(d)
    (d / "keep.txt").write_text("keep", encoding="utf-8")
    rc, out, err = run_install(["--dir", str(d), "--force"], fake_bin("forced"))
    assert rc == 99 and called("forced", "brew"), (rc, out, err)
    assert "already built" not in out and not (d / "build").exists(), out
    assert (d / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_installer_holds_the_pinned_commit_the_occt_switch_and_the_step_lines():
    script = install_text()
    assert PINNED in script and PINNED in guide_text()
    assert "-DENABLE_OCCT=ON" in script and "-DENABLE_OCCT=ON" in guide_text()
    assert "--enable=occt -o plate.step plate.scad" in script and "STEP export: exact" in script
    assert "STEP export: segmented" in script and "-o off.step plate.scad" in script


def test_installer_and_guide_hold_every_package_of_the_list():
    for pkg in PACKAGES:
        assert pkg in install_text(), pkg
        assert pkg in guide_text(), pkg


def test_installer_never_uses_sudo_or_edits_a_profile():
    script = install_text()
    assert not re.search(r"\bsudo\b", script)
    assert ".zshrc" not in script and ".bash_profile" not in script


def test_installer_has_strict_mode_a_bash_shebang_and_the_executable_bit():
    script = install_text()
    assert script.startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in script
    assert INSTALL.stat().st_mode & 0o111 and os.access(INSTALL, os.X_OK)


def test_guide_and_skill_name_only_real_flags_and_the_guide_names_each():
    for flag in INSTALL_FLAGS:
        assert flag in guide_text(), flag
    for text in (guide_text(), SKILL_MD):
        for line in text.splitlines():
            if "install_pythonscad.sh" in line:
                for tok in re.findall(r"(?<![\w-])--[a-z][a-z-]*", line):
                    assert tok in INSTALL_FLAGS, (tok, line)


def test_guide_is_short_and_says_the_homebrew_step_was_not_replayed():
    guide = guide_text()
    assert len(guide.splitlines()) <= 150, len(guide.splitlines())
    assert "never replayed on a fresh Mac" in guide


RECIPE_D_FLAGS = (
    "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_PREFIX_PATH=/opt/homebrew", "-DOPENSCAD_VERSION=2026.12.27",
    "-DENABLE_OCCT=ON", "-DHEADLESS=ON", "-DNULLGL=ON", "-DENABLE_TESTS=OFF", "-DEXPERIMENTAL=ON",
    "-DENABLE_PYTHON=ON", "-DPYTHON_VERSION=3.12", "-DPython3_EXECUTABLE=/opt/homebrew/opt/python@3.12/bin/python3.12",
    "-DENABLE_CDR=OFF", "-DUSE_MIMALLOC=OFF", "-DENABLE_GAMEPAD=OFF", "-DUSE_CCACHE=OFF",
)


def test_installer_refuses_linux_even_when_the_machine_reports_arm64():
    target = TMP / "refuse_linux_arm"
    rc, out, err = run_install(["--dir", str(target)], fake_bin("linuxarm", "Linux", "arm64"))
    assert rc == 2 and out == "" and err.strip() == REFUSAL, (rc, out, err)
    assert not target.exists()


def test_default_folder_under_home_is_the_one_already_built_names():
    home = TMP / "home_default"
    engine = fake_built_engine(home / ".bambu-mcp" / "pythonscad")
    rc, out, err = run_install([], fake_bin("defaultdir"), home)
    assert rc == 0 and out.splitlines()[0] == f"install_pythonscad: already built at {engine}", (rc, out, err)


def test_brew_runs_with_the_three_homebrew_variables_set_to_1():
    bin_dir = fake_bin("brewenv", fail=())
    log = TMP / "brew_env.txt"
    write(bin_dir / "brew", f"#!/bin/sh\nenv > '{log}'\nexit 99\n").chmod(0o755)
    rc, out, err = run_install(["--dir", str(TMP / "brewenv")], bin_dir)
    assert rc == 99, (rc, out, err)
    env_lines = set(log.read_text(encoding="utf-8").splitlines())
    for var in ("HOMEBREW_NO_AUTO_UPDATE=1", "HOMEBREW_NO_INSTALL_UPGRADE=1",
                "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1"):
        assert var in env_lines, var


def test_unknown_option_exits_2_names_it_and_makes_nothing():
    target = TMP / "unknown_opt"
    rc, out, err = run_install(["--bogus", "--dir", str(target)], fake_bin("unknownopt"))
    assert rc == 2 and out == "" and "--bogus" in err, (rc, out, err)
    assert not target.exists() and not called("unknownopt", "brew")


def test_dir_without_a_value_stops_with_its_named_error():
    rc, out, err = run_install(["--dir"], fake_bin("dirnoval"))
    assert rc != 0 and out == "" and "--dir needs a folder" in err, (rc, out, err)


def test_engine_flags_per_run_occt_on_plate_and_edit_only():
    d = TMP / "flags"
    log = TMP / "engine_args.txt"
    fake_built_engine(d, log=log)
    rc, out, err = run_install(["--dir", str(d)], fake_bin("flags"))
    assert rc == 0, (rc, out, err)
    runs = log.read_text(encoding="utf-8").splitlines()
    assert runs == ["--enable=occt -o plate.step plate.scad",
                    "--enable=occt -o edit.step edit.scad",
                    "-o off.step plate.scad"], runs


def test_fetch_and_configure_run_the_recipe_calls_in_order():
    d = TMP / "fetch"
    src = d / "pythonscad-src"
    target = d / ENGINE_REL
    staged = fake_built_engine(TMP / "fetch_stage")
    log = TMP / "fetch_calls.txt"
    bin_dir = fake_bin("fetch", fail=())
    write(bin_dir / "brew", "#!/bin/sh\nexit 0\n").chmod(0o755)
    write(bin_dir / "git", f"#!/bin/sh\necho \"git $*\" >> '{log}'\n"
          "if [ \"$1\" = init ]; then mkdir -p \"$3\"; fi\nexit 0\n").chmod(0o755)
    write(bin_dir / "cmake", f"#!/bin/sh\necho \"cmake $*\" >> '{log}'\n[ -d pythonscad-src ] || exit 3\n"
          f"if [ \"$1\" = --build ]; then\n  mkdir -p '{target.parent}'\n  cp '{staged}' '{target}'\n"
          f"  chmod +x '{target}'\nfi\nexit 0\n").chmod(0o755)
    rc, out, err = run_install(["--dir", str(d), "--skip-brew"], bin_dir)
    assert rc == 0, (rc, out, err)
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls[:5] == [
        f"git init -q {src}",
        f"git -C {src} remote add origin https://github.com/pythonscad/pythonscad.git",
        f"git -C {src} fetch -q --depth 1 origin {PINNED}",
        f"git -C {src} checkout -q FETCH_HEAD",
        f"git -C {src} submodule update -q --init --recursive --depth 1",
    ], calls
    assert len(calls) == 7 and calls[6] == "cmake --build build -j8", calls
    configure = calls[5].split()
    assert configure[:7] == ["cmake", "-S", "pythonscad-src", "-B", "build", "-G", "Ninja"], configure
    for flag in RECIPE_D_FLAGS:
        assert flag in configure, flag
    assert "install_pythonscad: ready, engine at" in out, out


def test_a_relative_dir_is_made_absolute_before_use():
    base = TMP / "reldir_base"
    (base / "rel").mkdir(parents=True, exist_ok=True)
    fake_built_engine(base / "rel")
    proc = subprocess.run(["/bin/bash", str(INSTALL), "--dir", "rel"], capture_output=True, text=True,
                          cwd=str(base), env={"PATH": f"{fake_bin('reldir')}:/usr/bin:/bin",
                                              "HOME": str(TMP / "home")}, timeout=120)
    expected = Path(os.path.realpath(base)) / "rel" / ENGINE_REL
    assert proc.returncode == 0 and proc.stdout.splitlines()[0] == f"install_pythonscad: already built at {expected}", \
        (proc.returncode, proc.stdout, proc.stderr)


def test_a_file_that_is_not_executable_is_not_a_finished_build():
    d = TMP / "notexec"
    engine = d / ENGINE_REL
    engine.parent.mkdir(parents=True, exist_ok=True)
    write(engine, f"#!{sys.executable}\n").chmod(0o644)
    rc, out, err = run_install(["--dir", str(d)], fake_bin("notexec"))
    assert rc == 99 and "already built" not in out and called("notexec", "brew"), (rc, out, err)


def test_a_run_that_prints_no_export_line_fails_and_says_no_line():
    d = TMP / "noline"
    engine = d / ENGINE_REL
    engine.parent.mkdir(parents=True, exist_ok=True)
    write(engine, f"#!{sys.executable}\n").chmod(0o755)
    rc, out, err = run_install(["--dir", str(d)], fake_bin("noline"))
    assert rc == 1 and "STEP export: (no line)" in out and "plate.step" in err, (rc, out, err)


def test_step_check_writes_the_two_scad_files_in_the_check_folder():
    d = TMP / "checkfiles"
    fake_built_engine(d)
    rc, out, err = run_install(["--dir", str(d)], fake_bin("checkfiles"))
    assert rc == 0, (rc, out, err)
    plate = (d / "check" / "plate.scad").read_text(encoding="utf-8")
    edit = (d / "check" / "edit.scad").read_text(encoding="utf-8")
    assert plate == "$fn=90;\ndifference(){ cube([40,30,5]); translate([10,15,-1]) cylinder(d=8,h=7); }\n", plate
    assert edit == f'$fn=90;\nunion(){{ import("{d}/check/plate.step"); translate([28,15,4]) cylinder(d=10,h=8); }}\n', edit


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
