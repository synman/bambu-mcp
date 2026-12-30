# Slicing a checked part

## Why a saved project and not a bare STL

A bare STL does not slice for a two-nozzle printer: the slicer returns code 190 because it does not know the
printer, nozzle, plate or filament. A project the user saved in their slicer carries all four. So the part's mesh
goes into that project, and the slicer slices the project from the command line.

## How the user saves the project

In Bambu Studio or OrcaSlicer: pick the printer, the nozzle, the plate and the filament. Add any one object to the
plate. Then File, Save Project As. The object is replaced, so it does not matter which one it is.

## What `swap` keeps and drops

`swap` keeps the project settings, the slice info, the filament sequence, the content types and the package
relationships byte for byte. It drops the saved object, the thumbnails, the pictures and every other entry. It writes
one object holding the part's mesh, centred on the bed in x and y, resting on z = 0. It keeps the saved object's
extruder number and the plate's choice of nozzle for each filament. A part wider or deeper than the bed is refused, and
the error names both sizes.

On a two-nozzle printer each nozzle reaches only part of the bed. When the plate says which nozzle prints the part, a
part that would stick out of that nozzle's reach at the bed's centre is put at the middle of the reach instead, and a
part too big for it is refused. `reach_mm` in the answer is the area used. When the plate leaves the nozzle to the slicer, `reach_mm` is the
whole bed: check the sliced file yourself.

## The two slicers

- Bambu Studio 02.09.x and OrcaSlicer 2.5.5 both slice a saved project with
  `--slice 1 --outputdir DIR --export-3mf out.gcode.3mf project.3mf`.
- OrcaSlicer refuses a project saved by a newer Bambu Studio unless `--allow-newer-file` comes first. Without it the
  return code is 232. The script adds the flag for OrcaSlicer only.
- `BAMBU_CAD_SLICER` names the program to use. Without it the script looks at the two apps, then on the PATH.

## Return codes

- 190: measured with a bare STL, no saved project, for a two-nozzle printer. A saved project is the route. The message
  holds the slicer's last output line.
- A relative output folder made Bambu Studio fail with 243 at export (`Unable to open the file out.gcode.3mf.tmp`), so
  the script hands the slicer absolute paths.
- 232: OrcaSlicer read a project saved by a newer Bambu Studio. The script passes `--allow-newer-file` for OrcaSlicer.
- A run past 900 seconds stops with a plain line.

## The printer model id

The command line leaves `printer_model_id` empty in the sliced file. The id must be set before the file reaches a
printer. It is the printer's model code, such as `O1D`, not its model name, such as `H2D`. `discover_printers` reports the
code as `model`, and the model table in the `raw-commands` skill, its `codes-and-enums.md` file, maps each name
to its code. `get_printer_info` gives the name, not the code. Do not guess the code. The script cannot tell a name
from a code. The script refuses an id that is not 1 to 16 letters, digits or `-`,
and it refuses to change an id the file already names.

## What was tried

Only macOS was tried. Bambu Studio 02.09.x sliced a saved project and the result was read back. OrcaSlicer sliced a
saved project too, but we never printed an OrcaSlicer file.

## Printing

Printing is not this skill's job. The sliced file goes to the `printing` skill, which uploads it and calls
`print_file` only after the full summary and the user's yes.
