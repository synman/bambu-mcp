# The max volumetric speed tower

A one-wall vase in a slalom shape, printed faster on every layer, so flow rises with height. Where the hotend can no longer
melt plastic fast enough the wall breaks: layers part, gap and curl. That height is the limit.

## Pick the range before printing

The slicer's default, 5 to 20 in steps of 0.5, is far too low for a high flow nozzle. The tower comes out clean and proves nothing.

1. Read the stock limit for this filament and nozzle in the slicer's filament preset, `Max volumetric speed`.
2. Start about 10 under it, end about 30 over the start, step 1.
3. If it is clean to the rim, the limit is above the range. Run again starting near the old end.

Line width is nozzle x 1.75, layer height is nozzle x 0.8, and the tower is (end - start + 1) / step mm tall.

## Stock limits and a measured example

Bambu's own presets for the H2D with a 0.6 mm High Flow nozzle set these limits (Bambu Studio 02.09.01.70):

| Filament preset | Standard nozzle | High Flow nozzle |
|---|---|---|
| Bambu PLA Matte | 30 mm3/s | 40 mm3/s |
| Bambu ABS | 25 mm3/s | 35 mm3/s |

- Bambu's wiki aims this test at generic or third-party filament, whose limit may not be set right. Bambu
  presets are already set. To check the stock number anyway, use start 30, end 50, step 1.
- Bambu's wiki gives the formula: limit = start + (failure height in mm x step), then cut 5 to 10 percent.
- Measured on an H2D, black Bambu PLA Matte, High Flow 0.6 mm, 220 C, flow ratio 1.029, 0.48 mm layers,
  1.05 mm line: the 30 to 50 tower stayed clean to the rim, at real flow about 61 mm3/s. A second tower, 55 to
  86, broke 47 to 55 layers up at real flow 81 to 86 mm3/s. The limit taken was 73 (81 less 10 percent).
  Not checked by us on other filaments, nozzles or printers.
- A tower that stays clean is not proof of a good limit. It only shows the break is above the range. Calipers
  on the wall can back a higher number. Measured on this tower: a nominal 1.05 mm wall read 0.99 to 1.02 mm,
  with no thinning seen up to real flow 61.

## Build the tower with no slicer window

The model is the structure of Studio's own speed test. These tools set it up and ramp it; they do not make the mesh.

1. `plan_calibration_tower("max_flow", 0.6, 3, 12)` takes the nozzle, the start and the end flow. It returns `settings`.
2. POST a project `.3mf` that holds the tower model, with the right printer, nozzle and filament preset, to
   `/api/upload_file_to_host`. Then `apply_slice_settings("flow.3mf", settings)` writes `flow.planned.3mf`. Check that
   `missing` is empty.
3. Copy that file from the server's uploads folder, since no route sends it back. Slice it on a workstation with Bambu
   Studio. The server has no slicer.
   `BambuStudio --slice 1 --outputdir OUT --export-3mf tower.gcode.3mf flow.planned.3mf`
4. Upload the sliced file, then `ramp_flow_tower("tower.gcode.3mf", 3, 12)`. It writes `tower.ramped.gcode.3mf`. The slicer
   shows one speed for every layer, so its time estimate no longer holds.
5. `read_flow_tower("tower.ramped.gcode.3mf")` and check:

| Field | Must be |
|---|---|
| `straight` | true |
| `start_mm3s` | a little over the planned start: it is read at layer 3 |
| `end_mm3s` | the planned end |
| `clump_check` | false |
| `prime_tower` | false |
| `timelapse` | false |

6. Print it with the `printing` skill.

## While it prints

The layer counter sits at 0 or 1 for the first ten minutes, through prepare, base and brim. That is normal. The chamber camera
catches collapse, lean and spaghetti. It did not show the first gaps on a tower where a phone photo did, so never read the break from
it. If the wall is plainly failing, the user may want to stop: that is `stop_print`, with their go-ahead. Note the layer first.

## Photograph it

- One long wall square on, base and rim both in frame, filling the picture.
- One light at the wall's end, level with it, aimed along the face. A light behind the wall shows nothing on dark filament.
- Aim for 10 pixels or more per layer, or the layers cannot be counted.

## Read the break

Someone who can see the picture counts layers from the base, 1 being the first, to where trouble first shows, once per visible
face, with a confidence word. Give the first broken layer, not the last whole one. A long face may break at different heights: give its lowest. Have a second reader count again without seeing the first answer. Signs, mildest first: a sheen band, wavy
lines, gaps between layers, beads, curled loops, a ragged rim. A wall can go from clean to broken within two layers.

Also note the pixel rows of the base and the rim, and of any of the model's own marks: a faint step about 0.5 mm tall every 2 mm
up one long wall. They are a ruler built into the part. List only marks really seen, never rows filled in from the expected spacing.

If the top has collapsed, do not use the top of the debris as the rim. Measure the pixels per layer over at least 10 clean layers near the base, and set
`rim_y` that many pixels times the tower's layer count above `base_y`. Say that you did. Without a base and a rim row, leave `photo_rows` out.

## Get the limit

`judge_flow_tower([{"layer": 49, "face": "middle", "confidence": "high"}], start=55, end=86, step=1, nozzle_mm=0.6, photo="tower.jpg", photo_rows={"base_y": 1785, "rim_y": 1030, "marks_y": [1736, 1690]})`

- **Better: the sliced file.** Upload the tower's G-code and pass `gcode_file`, with the typed `start`, `end` and `step` too: `warnings` then says when
  the file is not the one the user described. Settle that before you give a limit. The real flow ran about 5% above the typed numbers on
  one test, because the flow ratio was over 1.
- The limit is the lowest trusted break less 10%, Bambu's own margin, rounded down. A low-confidence read is listed and does not set
  the limit unless it is the only kind.
- `mark_check.ok` false means the marks and the layer count disagree by over 1.5 layers. Fix the base and rim rows first.
- `limit` null means the tower is clean. Say the limit is above the range and give the next range. Never call the top value the
  limit.

The limit goes in the filament preset as `Max volumetric speed`. Saving it is the user's job. The test project sets that field to a
very high value, so start a new project before saving any preset.

## How far to trust it

It holds for one filament, nozzle and temperature. One tower is one sample, and two readers repeat the read, not the print. A photo does
not show a wall that is slightly thin. Calipers do: the wall should keep one thickness from the base to the break.
