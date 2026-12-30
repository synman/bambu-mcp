---
name: temperature-tower
description: Pick the nozzle temperature for a filament from a temperature tower. Use when a user wants to "run a temp tower", "find the best temperature", "tune the temperature for this spool", says a print is stringy or the bridges sag and asks what temperature to use, or shows a printed tower and asks "which step is best". It plans the range, builds the tower in any step order, checks the sliced file before it prints, turns a look at each step into four marks and ranks the steps by a fixed rule. Covers flexible filament such as TPU, where a tall tower sways. Not for flow tiles or a max flow tower (flow-tile-judge), or one bad spot on a finished part (print-flaw-tune).
---

# Pick a nozzle temperature from a tower

A temperature tower is one part printed in steps, each step at its own temperature. Two things here are fixed in code, so
they come out the same every time: which temperature each step really printed at, and which step wins once each has marks.
Looking at the part and giving the marks is still a judgment.

| Tool | What it does |
|---|---|
| `plan_calibration_tower` | gives the settings and the temperature line for a tower |
| `apply_slice_settings` | writes them into a copy of the project file |
| `read_temperature_tower` | reads the sliced file and lists the temperature and height of every step |
| `rank_temperature_tower` | ranks the rated steps by a fixed rule and names the temperature to use |

Siblings: `flow-tile-judge` (flow ratio and max flow, run after this), `print-flaw-tune` (one bad spot), `printing` (starting
the print), `filament` (drying: a wet spool strings at every temperature).

## 1. Plan the range

- Centre the range on the temperature the filament prints at now, 5 C per step, 10 mm per step. Six or seven steps is plenty.
- Keep inside the range printed on the spool. Dry the spool first if it may be wet.
- **Flexible filament: put the coldest step at the bottom and keep the tower short.** A tall soft tower sways as it grows, and
  the sway roughens the top steps whatever their temperature. Cold steps fail from poor bonding and hot steps from strings,
  so the hot steps are the ones that can stand being up high. Four steps, 40 mm, is a good limit.

## 2. Build the tower

Either way works:

- **The slicer's own calibration.** Bambu Studio and Orca Slicer have a temperature tower under their calibration menu. It
  takes a start and an end temperature and writes the temperature change itself. Its hottest step is at the bottom.
- **Any step order.** The calibration model is a stack of equal steps, each with its number molded in. Cut the model into its
  10 mm steps, restack them in the order you want, and add one line to `layer_change_gcode` that sets the temperature from
  the height. For 195 C at the bottom, 5 C warmer every 10 mm, 210 C at the top:
  `M104 S{min(210, 195 + 5*int((layer_z-0.01)/10))}`. The `min` holds the last layer at the top step when it ends just over
  it. A tower that gets cooler going up needs `max` there. Set
  `nozzle_temperature` and `nozzle_temperature_initial_layer` to the bottom step.

The molded number on each step must be the temperature that step prints at. A tower that reads backwards will be misjudged.

**Slice a calibration tower with nothing that takes the nozzle off the part.** Every trip away lets the filament ooze, and
the blob it brings back looks like a temperature fault.

| Setting | Value | Why |
|---|---|---|
| `enable_wrapping_detection` | `0` | the nozzle clump check parks the nozzle |
| `enable_prime_tower` | `0` | one filament needs no wipe tower |
| `timelapse_type` | `0` | a smooth timelapse parks the nozzle every layer |

To set up a restacked tower with no slicer window:

1. `plan_calibration_tower("temperature", 0.6, 195, 210)` takes the nozzle, the bottom and the top temperature, in steps
   of 5 C unless you pass `step`. It returns `settings` (the three above, both nozzle temperatures and a 5 mm outer brim) and
   the `layer_change_gcode` line.
2. POST a project `.3mf` that holds the tower model, with the right printer, nozzle and filament preset, to
   `/api/upload_file_to_host`.
3. `apply_slice_settings("tower.3mf", settings, layer_change_gcode)` writes a new `tower.planned.3mf`. It reads and writes
   on the server. Check that `missing` is empty.
4. Fetch that file and slice it on a workstation with Bambu Studio. The server has no slicer.
   `BambuStudio --slice 1 --outputdir OUT --export-3mf tower.gcode.3mf tower.planned.3mf`

No route sends an uploaded file back: copy the new file from the server's uploads folder. If you cannot reach that folder,
change the three settings and the line in the slicer window instead.

## 3. Check the sliced file before it prints

POST the sliced file to `/api/upload_file_to_host` (form field `myFile`) and use the file name it returns. That route is a
write, so it needs the user's go-ahead and, on a shared server, the admin token.

`read_temperature_tower("tower.gcode.3mf", plate=1)`

Check five things, and do not print until all five are right:

| Field | Must be |
|---|---|
| `bottom_c` and `top_c` | the two ends you planned |
| `order` | `warmer up` or `cooler up` as planned, never `mixed` |
| `step_c` | your step, not null |
| `even_heights` | true |
| `clump_check` | false. True means slice again with it off. Null means the file does not say, so check the slicer |

Errors come back as `{"error": ...}`. The words to match: `no file named`, `has no Metadata/plate_`, `neither G-code nor a 3MF`,
`has no Z_HEIGHT lines`, `this is not a temperature tower`, `plate is a whole number`.

## 4. Print it

Starting a print needs the user's go-ahead for that print: use the `printing` skill. Turn off flow calibration for the tower.

## 5. Give each step four marks

Look at the part, or have a helper that can see images read the photos. One close photo of each long side, lit from one side.
Give every step four whole-number marks, 0 to 3:

| Mark | 0 | 1 | 2 | 3 |
|---|---|---|---|---|
| `stringing` | none | a few fine hairs | many hairs | thick strings or blobs |
| `bridge` | flat and closed | slight sag | sagging loops | loose strands, failed |
| `overhang` | sharp edge and cone | slightly rough | lumpy or ribbed | curled, ragged |
| `walls` | even | slight waviness | wavy or rough | pitted or gapped |

- Read the molded number on each step to be sure which end is which.
- Ask the user to bend or pull the coldest steps. **A step whose layers split is out**, whatever its marks: leave it out of the
  ratings. A photo cannot show bond strength.
- Take `temp_c` and `z_from` for each step from `read_temperature_tower`.

## 6. Rank the steps

`rank_temperature_tower(ratings, flexible=False)`

The score is 3 x `stringing` + 3 x `bridge` + 2 x `overhang` + `walls`. The lowest score wins. On a tie the hotter step
wins, because hotter layers bond better. With `flexible=True`, the `overhang` and `walls` marks of a step that starts 20 mm up or higher are
not counted, since sway spoils those two. Each row lists what was left out in `not_counted`.

| Field | Meaning | Do next |
|---|---|---|
| `pick_c` | the temperature to use | set it in the filament preset: saving it is the user's |
| `close` true | the runner-up is within 1 point | print a short tower of `pick_c` and `runner_up_c`, coldest at the bottom |
| `at_edge` true | the pick is the bottom or top step | the best may lie outside: print again with the range moved that way |

The words of its errors: `two or more steps`, `each step needs`, `0 (clean) to 3 (bad)`, `is rated twice`.

## 7. Report

Say, in this order: the pick, the runner-up, the marks table, what was not counted and why, and what the photos could not
tell. Call a pick from photos alone provisional until the user has felt the part. Then run the max flow tower at the pick:
the flow limit depends on the temperature.

## Worked case

A soft TPU, 0.6 mm nozzle, tower from 230 C at the bottom to 200 C at the top, seven steps.

| temp_c | z_from | stringing | bridge | overhang | walls |
|---|---|---|---|---|---|
| 230 | 0 | 3 | 3 | 1 | 3 |
| 225 | 9.9 | 2 | 3 | 0 | 0 |
| 220 | 19.8 | 2 | 2 | 0 | 0 |
| 215 | 29.7 | 2 | 1 | 0 | 0 |
| 210 | 39.6 | 1 | 0 | 0 | 1 |
| 205 | 49.5 | 1 | 1 | 2 | 2 |
| 200 | 59.4 | 1 | 0 | 3 | 2 |

With `flexible=False` the pick is 210 with score 4 and the runner-up is 215 with score 9, not close. With `flexible=True`
the pick is 210 with score 3 and the runner-up is 200 with score 3, close. The top steps score worse only on the marks that
sway spoils, so the next print is a short tower with 195 C at the bottom and 210 C at the top.
