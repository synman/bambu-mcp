---
name: cad-design
description: Design a part to print and check the model. Use when a user wants a bracket, clip, spacer, plate or other small part made to a size, says "design a part", "make me a clip that fits", "model this bracket", or asks whether a designed part will print. It writes an OpenSCAD file, renders it with the PythonSCAD engine, draws it, measures it, checks it can be printed, and can slice it through the user's saved slicer project; printing stays with the printing skill. Not for a temperature tower (temperature-tower) or one bad spot on a finished part (print-flaw-tune).
---

# Design a part and check the model

This skill turns a plain ask into a checked STL file, which it can then slice for the user's printer. It writes an OpenSCAD model, renders it with the PythonSCAD
engine, draws it, measures it and checks that it can be printed. A number comes from the mesh, never from a picture.
Pictures judge shape and placement only.

## What you need

- `PY`: a Python that has numpy and matplotlib. A system `python3` often lacks numpy.
  - Installed plugin, `local` mode: `${CLAUDE_PLUGIN_DATA}/venv/bin/python3`, the venv the plugin's launcher built.
  - Installed plugin, `remote` mode: the launcher builds no venv, so the file above is missing. Make one once with
    `python3 -m venv ${CLAUDE_PLUGIN_DATA}/cad && ${CLAUDE_PLUGIN_DATA}/cad/bin/python3 -m pip install numpy matplotlib`,
    then use `${CLAUDE_PLUGIN_DATA}/cad/bin/python3`.
  - Read through `get_skill` with no plugin: any Python that has both.
- `SCRIPT`: the script file. In an installed plugin it is `${CLAUDE_PLUGIN_ROOT}/skills/cad-design/scripts/part_check.py`.
  When this skill is read through `get_skill` with no plugin, use the `skills/cad-design/scripts/part_check.py` file in
  the server folder.
- `SLICE`: the slicing script. In an installed plugin it is `${CLAUDE_PLUGIN_ROOT}/skills/cad-design/scripts/slice_part.py`.
  When this skill is read through `get_skill` with no plugin, use the `skills/cad-design/scripts/slice_part.py` file.
- The PythonSCAD engine. `PY SCRIPT engine` shows the one it found. Build it once with
  `bash ${CLAUDE_PLUGIN_ROOT}/skills/cad-design/scripts/install_pythonscad.sh` (about 500 MB and a few minutes, on an
  Apple Silicon Mac with Homebrew only), see `references/pythonscad-build.md`. Or point `BAMBU_CAD_ENGINE` at a
  PythonSCAD or OpenSCAD program the user already has.
- For exact STEP the engine program takes `--enable=occt`: `engine --enable=occt -o part.step part.scad`. Read the
  `STEP export:` line every time; `segmented` means flat faces.

Every command below is written `PY SCRIPT <command> ...` or `PY SLICE <command> ...`. Put the values from above in
place of `PY`, `SCRIPT` and `SLICE`.

## Steps

1. Ask for what is missing: the sizes that matter, what the part mates with, the printer and nozzle, and the filament.
2. Write `part.scad` with every number named at the top.
3. `render` it to an STL.
4. `draw` it and look at the three views for shape and placement only.
5. `measure` it and compare each number the user gave with the mesh.
6. `printable` it and read each check.
7. Hand off (see below).

For what FDM printing needs from a part, read `references/printability.md`.

## Commands

| Command | What it does | Example |
|---|---|---|
| `engine` | prints the engine path it found | `PY SCRIPT engine` |
| `render` | runs the engine on a .scad file and writes an STL, with a 300 second limit | `PY SCRIPT render part.scad part.stl` |
| `measure` | bounding box, volume, watertight and open edge count | `PY SCRIPT measure part.stl` |
| `printable` | the five print checks against the bed and nozzle | `PY SCRIPT printable part.stl --bed 325 320 320 --nozzle 0.4` |
| `draw` | one PNG: top, front and side views at one scale, sizes in mm | `PY SCRIPT draw part.stl part.png` |
| `slicer` | prints the slicer program it found and its kind (`bambu` or `orca`) | `PY SLICE slicer` |
| `swap` | puts the part's mesh into the user's saved project, see Slice | `PY SLICE swap project.3mf part.stl out.3mf --name clip` |
| `slice` | slices a saved project with the slicer, with a 900 second limit | `PY SLICE slice out.3mf out_dir --printer-model-id O1D` |
| `info` | time, weight, printer id, support flag and objects of a sliced file | `PY SLICE info out_dir/out.gcode.3mf` |

Every command prints one JSON object. A failure prints `{"error": ...}` with a plain reason and exits 1. When the
engine fails, the reason ends with the last line of its error output. A render that runs past 300 seconds stops with
"did not finish in 300 seconds".

## What each check proves and what it cannot

| Check | Passes when | Proves | Cannot see |
|---|---|---|---|
| `fits_bed` | each size of the whole part's bounding box is at most the bed size on its axis | the whole part fits the bed on each axis | where the part sits on the bed, or clearance to the bed edge |
| `watertight` | every edge is used by exactly two triangles | the mesh is closed, so a slicer can fill it | a closed mesh that is inside out |
| `flat_base` | the area of triangles with all three points within 0.01 mm of the lowest z is at least 20 mm² | the part has at least that area lying flat on its lowest plane | warping after printing |
| `overhang` | no face tilts more than 45 degrees below the horizon, except the flat base | the mesh has no downward face past 45 degrees, apart from the flat base | wall thickness and bridges, which the agent must judge |
| `small_size` | the smaller of size x and y, from the whole part's bounding box, is at least 2 × nozzle | the whole part is at least two nozzle widths wide in x and y | any feature inside the part, wall thickness, bridges, and anything in z |

## Trust a check only after it failed once

Plant a fault before you trust a green result. Copy the model to `planted.scad` and change one size on purpose, for
example make it 300 mm wide. Then run `PY SCRIPT render planted.scad planted.stl` and
`PY SCRIPT printable planted.stl --bed 256 256 256`. The `fits_bed` check must go red. Only after that is a green
result from the real part worth trusting.

## Hand-off

Say, in this order:

- what was made, in one line;
- each check with its number: the bounding box size, volume, open edges, flat area, overhang area and the smaller of
  size x and y;
- what no check covered: wall thickness, bridges, features inside the part, clearances and the fit with the mating
  part, unless you measured it;
- every assumption, such as a printer, nozzle or filament the user did not name.

## Slice

The slicer needs a project the user saved for their own printer, nozzle, plate and filament. This skill never invents
presets. Read `references/slicing.md` first.

1. Ask the user for their saved project (a `.3mf` they saved in Bambu Studio or OrcaSlicer, with one object on the plate).
2. `PY SLICE swap project.3mf part.stl out.3mf --name clip`: puts the checked mesh in place of the saved object.
3. `PY SLICE slice out.3mf out_dir --printer-model-id O1D`: slices it. The id is the printer's model code, not its
   name: see `references/slicing.md` for where to read it.
4. Read the time, weight and `support_used` back to the user, with the file path.
5. Hand off to the `printing` skill. It uploads the file and calls `print_file` only after the full summary and the
   user's yes. This skill never prints.

The way of working here was inspired by text-to-cad (MIT). See CREDITS.md.
