---
name: flow-tile-judge
description: Judge filament flow calibration prints from a photo taken by any camera, a phone or the printer's own. Three jobs. Flow rate (flow ratio, extrusion multiplier) tiles, coarse or fine pass, turned into a new flow ratio. And the max volumetric speed (max flow) tower, turned into a speed limit. And the speed plate, which finds the fastest volumetric speed that still prints a smooth top, ranked from several photos. Use when a user prints or photographs any of them, or asks "which tile is best", "look at my flow tiles", "under or over extruded", "5 feels the smoothest", "what flow ratio do I set", "why was my photo refused", "where does the tower break", "what max volumetric speed do I set", "show me the calibration report". Not for K value or pressure advance lines, temperature towers or a finished part.
---

# Flow tiles and the max flow tower

**Touch decides.** Bambu's own test for tiles is the smoothest one to the fingertip. A photo is a stand-in: it narrows the
choice, and on dark filament it can name a likely winner. When touch and photo disagree, touch wins, and you say so.

| Tool | What it does |
|---|---|
| `judge_flow_tiles` | grades the photo, scores the tiles it can, works out the new ratio, builds a report page |
| `compare_flow_tile_photos` | measures the print lines in two or more tilted photos, calls each tile flat, over or under |
| `rank_flow_tiles` | ranks the tiles of a planned plate over several printer camera photos with the lamp light taken out, builds the final report page |
| `build_flow_speed_tiles` | builds a plate of tiles that differ only in volumetric speed |
| `judge_flow_tower` | turns the layer where the wall breaks into a limit, builds a report page |
| `capture_photo` | averages bursts from the printer's camera into one still and its repeat pictures, can measure other light with the chamber light off, can clear the lamp's glare off the tiles, and says whether the chamber light was on |

For the tower, read `references/max-flow-tower.md` now. It also shows how to build the tower's file with
`plan_calibration_tower`, `apply_slice_settings`, `ramp_flow_tower` and `read_flow_tower`. For the speed plate, or when the printer's
camera cannot separate the tiles of a planned plate, read `references/speed-plate.md`. The rest of this page is about flow rate tiles.
For what a photo can and cannot decide on flow tiles, the lighting and exposure, and where the sources stop, read `references/photo-limits.md` before you judge a tile photo.

## Build the tiles with no slicer window

1. POST two files to `/api/upload_file_to_host`: an unsliced project `.3mf` with one object and the right printer, nozzle
   and filament preset, and the slicer's own test model from its resources folder,
   `calib/filament_flow/flowrate-test-pass1.3mf` for coarse or `flowrate-test-pass2.3mf` for fine.
2. `build_flow_rate_tiles("mat.3mf", "flowrate-test-pass1.3mf", 0.4, 12)` takes the project, the model, the nozzle and the
   filament's max volumetric speed. It writes `mat.flow_tiles.3mf` and the tile plan `mat.flow_tiles.json`, and it moves the
   tiles to where the printer's own camera sees them best when it knows that printer's lens. Each tile prints at the project object's filament,
   at flow ratio 1 + label / 100 of the preset's. It does not change the filament's own values: when the test needs
   another nozzle temperature or max volumetric speed than the project holds, set them on `mat.flow_tiles.3mf` with
   `apply_slice_settings` before slicing, or the slicer keeps the project's.
3. Copy that file from the server's uploads folder, since no route sends it back. Slice it on a workstation with Bambu
   Studio. The server has no slicer.
   `BambuStudio --slice 1 --outputdir OUT --export-3mf tiles.gcode.3mf mat.flow_tiles.3mf`
4. If the command line left `printer_model_id` empty in `Metadata/slice_info.config` of the sliced file, set the
   printer's model id there.
5. Take the labels from the tool's `layout`: rows from back to front, each left to right, seen from the front of the
   printer.
6. Print it with the `printing` skill, with flow dynamics calibration off.

## 1. Get one photo

Any camera works. The server grades the picture, not the device.

- **A phone or other camera:** POST the file to `/api/upload_file_to_host` (form field `myFile`), then use the file name it
  returns. That route is a write, so it needs the user's go-ahead and, on a shared server, the admin token.
- **The printer's camera:** it costs no hands but sees less, and it has its own steps: read `references/printer-camera.md` now
  and follow it from the build on. A bare `capture_photo(name)` with hand-drawn boxes is the weakest way to use it.

What makes a photo pass, for whoever takes it:

| Do | Why |
|---|---|
| All tiles in one frame | light differs too much between shots to compare across two |
| Straight above, tiles filling the frame | a tilted tile loses pixels on its short side |
| One low lamp from one side, no flash, no sun | side light puts seams in shade, flash and daylight wash them out |
| Move the lamp until no tile has a white patch | a tile that is blown out cannot be scored |
| Hold still, tap to focus on a tile | blur of half a printed line destroys the order |

## 2. Label and box every tile

Look at the full-size picture, or have a helper that can see images do it. For each tile you need the signed digit on its tab
and a box around the **whole raised face, without the tab**, in full-size pixels after the picture is turned upright. The face is a 40
x 20 mm rectangle and the tab sticks out of the middle of one long side, so a face seen from straight above is twice as long as wide. Use
`[left, top, right, bottom]`, or four `[x, y]` corners when the tile looks tilted. A box around part of a face gives a wrong size and tilt.

Read each label from a zoomed, upright crop of its tab. The minus sign is fused to the digit, and one missed sign flips the
answer from under to over. A plus tile carries no sign, so a bare `10` means +10. Then check the set:

- **Coarse pass:** nine tiles, -20 to 20 in steps of 5, each once.
- **Fine pass:** ten tiles, -9 to 0, each once.
- A photo of only some tiles is fine: give those, and say which were not in it.

A set that fits is not proof: with every sign flipped the coarse plate still looks orderly. Read the sign on both the 20 and the
-20 tab. The slicer's plate, seen from its front, puts 20, 15, 10 in the back row, 5, 0, -5 in the middle and -20, -15, -10 in front, left to right.
The photo may be turned. If a label stays unreadable, ask. Never guess it.

## 3. Judge

`judge_flow_tiles(photo, {"-5": [674, 333, 1334, 663], "0": [...]}, nozzle_mm=0.4, touch_pick="", old_ratio=0.98, filament="black PLA")`

Pass the real `nozzle_mm`: it sets how wide a printed line is, and so whether the photo is sharp and large enough.
Tiles from `build_flow_rate_tiles` print their top lines 1.2 times the nozzle wide, not the usual 1.05: pass the build's
`line_mm` divided by its `xy_scale` as `line_mm`. For a `capture_photo` picture, pass the tile plan's file name as `tiles` instead of boxes: nozzle, line width and
outlines then come from the plan.

### The grade

| `grade` | You may say | You may not say |
|---|---|---|
| `full` | which tile `leads`, or, when `leads` is null, the set in `cannot_separate` | that one tile of a tied set beats another |
| `narrow` | which tiles are `more_open` (less smooth), and the set it is between | any single winner |
| `refused` | what to change in the next photo | anything about the tiles |

`checks` says why, one row each. The first three decide between full and narrow. The last three are cautions.

| Check | Full read needs | If it is weak |
|---|---|---|
| size | 4 pixels per printed line | get closer, or use a better camera |
| sharpness | line detail of 0.3 | focus, hold still, use more light |
| contrast | dark seams over 10% of the most open tile | normal on white or light filament: go to touch |
| glare and dark | every tile usable | see `left_out`, then move the lamp. For the printer's own camera capture again with `clear_glare` |
| even light | brightest tile within 3 times the darkest | trust small gaps less |
| tilt | both sides of the face seen at scales within 2 times of each other | shoot from straight above, or fix the boxes |

One tile alone is left out, with its reason, when over 2% of it is blown out, it is too dark to show a seam, or it has under 1
pixel per printed line. Under two usable tiles, the photo is refused. **If a left-out tile sits next to the best ones, the
photo did not test it.** Say that, since it may be the real winner.

### The score

Lower is more closed. `dark share` is the share of a tile sitting in dark seams. It only ranks tiles where seams go dark, so it is
used on a full grade. `roughness` is how much the brightness varies after the lamp's fall-off is divided out. It works on any
colour but only finds clearly open tiles: on white filament a closed tile and a slightly open one read the same.

- **Neither score in this step sees too much flow.** A too-high tile can look just as closed, or closer to perfect. Only a fingertip finds
  the ridges. For tiles above the pick, say the photo cannot settle it.
- **`more_open` means less smooth, not under.** A tile above the pick can land there from the shadows of ridges or blobs. You may say
  what you see on it by eye, as your own reading. The tiles below the pick that land there are under.
- **`none_closed` true means no pick at all.** Even the best tile has over 10% of its face in open seams, so ranking the tiles only names
  the least open one. The right flow is outside the range. `test_next` says `higher` or `lower` when the scores fall or rise steadily with
  flow, a rank correlation of 0.7 or more over 5 or more tiles. When it is null the photo does not show which way: have a helper that
  can see compare the lowest and the highest tile, and print a range past the more filled end. Never fall back to the lowest score.
- **A pick at the top of the range** means a higher flow was not tried. On the fine pass that is normal at `0`.
- Score raw pictures only. A contrast stretch per tile changes the order.
- Two photos of the same print are repeats. Judge each alone and see whether they agree. A `capture_photo` picture carries its
  own repeats and the tool compares them: a tile is in `more_open` only when every repeat agrees, and `repeats.flipped` lists the rest.

## 3b. When one photo cannot pick

On light filament, and on most fine passes, step 3 ends `narrow` or tied. Then read `references/two-photo-read.md` and
use `compare_flow_tile_photos`. It needs two **tilted** photos, not the straight-down one from step 1, and the page has the
guide to tell the user, in lines you can say aloud. It can find too much flow, which step 3 cannot. It still cannot rank the
flat tiles, so step 4 stays.

## 4. Get the touch pick

Ask one short question: which tile feels smoothest in the middle? Skip it if they already said. Then call the tool again with
`touch_pick`, so the page and the ratio follow the finger. Until then `provisional` is true, and you call the pick provisional. If
they cannot tell two neighbours apart, take the higher flow.

## 5. The ratio

New ratio = old ratio x (100 + digit) / 100. Old 0.98 and pick `5` gives 1.029. `new_ratio` holds it when you pass `old_ratio`.

- After the **coarse** pass it is the starting ratio for the fine pass.
- After the **fine** pass the digit applies to the ratio the fine pass ran with. A pick of `0` keeps it.

The old ratio is in the slicer's filament preset. No tool here reads it. Without it, answer "old x 1.05". Saving the preset is
the user's job.

## 6. Tell the user

Every calibration ends with its report page in front of the user. Open `report_url` for them, or link it (null when the server cannot serve links, then give `report_path`, a file on the server): it shows the photo with each tile outlined, close-ups under one shared brightness, the scores and the checks.
Keep the message short: the pick or the set it is between, whether a finger confirmed it, any tile left out, and the new ratio.

## When a call fails

| `error` says | Do |
|---|---|
| no file named ... | capture or upload first, then pass the bare file name, not a path |
| not a picture this server can read | send a JPEG or PNG, since some phone formats are not supported |
| not inside the ... photo | the box is from a resized or unturned copy: use full-size upright pixels |
| corners do not go around the face | list them in order around the tile |
| touch_pick ... is not one of the tiles | pass a label you also gave in `tiles` |
| taken with the chamber light off | it is the dark picture of an ambient check, or the light was off: pass the lit photo |
| that tile plan is a speed plate | one photo cannot rank speeds: use `rank_flow_tiles`, see `references/speed-plate.md` |
| not a tile plan from build_flow_rate_tiles | pass the `plan` name the build returned |
| no glare to clear | nothing on the tiles is blown out: capture without `clear_glare` |
| frames were caught as the lamp faded | too few were usable: try once more, then see Limits in `references/printer-camera.md` |
| sends no video | `clear_glare` cannot work on this printer's camera: capture without it |
| fit only a capture_photo picture | a plan's outlines are for the printer's camera: draw boxes for any other photo |
| no camera view for its printer | the server has no lens fit for that printer: draw the boxes yourself |
| tile plan's boxes are for a ... camera picture | the plan is for another printer's camera: pass the right plan, or draw the boxes yourself |

## How far to trust it

The limits come from phone photos of black matte PLA and white ABS and a chamber camera series, on one two-nozzle printer with a 0.6
mm nozzle. On the black PLA photos the lead matched the fingertip on the coarse pass and tied with it on the fine pass. On white
ABS no photo named a winner. The chamber camera's repeat and other-light rules come from green TPU tiles on the same printer.
So treat the first run on a new filament as a test of the score too, and calibrate the filament you will really use, since a
different colour can need a different flow.
