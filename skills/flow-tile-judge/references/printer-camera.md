# Judging tiles with the printer's own camera

Try it before asking for a phone photo when the user wants no hands. A chamber camera gives about 2 to 4 pixels per printed
line, so its photos grade `narrow`: it finds the clearly open tiles and cannot rank the closed ones. Every number here was
measured on one H2D.

The tools carry the steps. Follow them in this order.

## Before the print: put the tiles where the camera sees them

`build_flow_rate_tiles` with `place="camera"`, its default, moves the tiles to the part of the plate the camera sees best. It
needs a lens fit for the project's printer model, and the server has one for the H2D. Its answer says what the camera will get:

| Field | Meaning |
|---|---|
| `placed` | true when the tiles were moved. False means no lens fit for this printer model, `place="grid"`, or tiles too big to all fit where the camera sees. When `camera` is not null there is a lens fit |
| `camera.line_px` | pixels from one printed line to the next, per tile, counted across the lines |
| `camera.min_line_px` | the worst tile's `line_px` |
| `camera.resolved` | false when `min_line_px` is under 2: the lines are finer than the picture can hold, so plan on a phone photo or a fingertip |
| `camera.boxes` | each tile's outline in the photo, so no box needs drawing |
| `camera.picture` | the photo size those outlines are for. A photo of another size is refused |
| `camera.bed_z` | the bed height those outlines are for: where the print's own end leaves the bed |
| `camera.out_of_view` | tiles the camera cannot see at all |
| `plan` | the tile plan file, `mat.flow_tiles.json`. Pass its name to `judge_flow_tiles` as `tiles` |

On the H2D with a 0.6 mm nozzle the lens fit gives the worst tile 3.0 pixels per line when placed and 2.2 in the centred block.
`camera` is null when the server has no lens fit for the printer: then draw the boxes yourself, as below.

## After the print

1. Wait for the print to end. Nothing may move. Leave the bed where the print left it: the plan's outlines fit only there.
2. `capture_photo(name, ambient_check=True, user_permission=True)`. It takes one picture with the chamber light off, then three
   bursts with it on, and puts the light back as it was. The printer reports only its first light node, so every node ends as
   `chamber_light` was: if you had lit one node alone, set it again after. Switching the light is a printer write, so get the
   user's go-ahead first.
3. Read its answer before you judge:

| Field | Do |
|---|---|
| `ambient_share` null, with a `warning` | the two pictures could not be compared. Capture again |
| `ambient_share` over 0.25, with a `warning` | other light, such as daylight through the door, may be on the plate. Shade the printer or wait for dark, then capture again |
| `still` false | a frame was dropped because something moved or the light changed. Capture again |
| `chamber_light_on` false, with a `warning` | only without `ambient_check`: the photo was taken in the dark, or with only another light node on, which the printer does not report. Either way it does not score |
| `repeats` | the repeat pictures, one per burst, each from its own stretch of time. `judge_flow_tiles` finds them by itself |

4. `judge_flow_tiles(photo, tiles="mat.flow_tiles.json")`, with the capture's `photo` and the build's `plan`. The nozzle, the line
   width and the outlines come from the plan.

With no plan, give four corners per tile, since the tiles look tilted from here, and pass the build's `line_mm` divided by its
`xy_scale`: the tile builder prints its top lines 1.2 times the nozzle wide, and grows the tiles for a wide nozzle.

## When glare leaves a tile out

A tile near a lamp's reflection is pure white in the photo, so `left_out` names it. Clear the glare first. Do not move the bed yet.

`capture_photo(name, clear_glare="mat.flow_tiles.json", user_permission=True)`, then judge its `photo` as in step 4.

It blinks one lamp in short pulses. The camera needs about a second to turn itself up, so the frame it takes as the lamp goes
off holds only part of the light and the white patch is gone. The server averages the frames where every tile is lit and clear.
It takes up to a minute, moves nothing, and puts the light back as it was. The light blinks, so get the user's go-ahead first.

| Field | Meaning |
|---|---|
| `glare_before`, `glare_after` | share of the tiles that is blown out with the lamp on, and in the photo you get |
| `frames_averaged` | frames caught, up to `frames` times `bursts`. At least 6 are needed |
| `ambient_share` | measured from the dark moments between, before the camera turns itself up, so it is close to true here |

- On one H2D six tiles went from 16% blown out to 0%, with 24 frames in 36 seconds.
- It needs a camera that sends video. The A1, A2L and P1 series send single pictures and are refused before the light is touched.
- With no plan, give the boxes: `clear_glare={"0": [left, top, right, bottom]}`. Any other part of the plate works the same way.
- It clears glare. It does not remove the effect of place on the plate, see Limits.
- An error that says nothing is blown out means there is no glare to clear: use the capture from step 2.
- An error that says too few frames were caught means the lamp hardly shows as it fades. Try once more, then move the bed as
  in Limits.

## What the answer means

A capture is judged from its repeat pictures, not from one picture.

- `more_open` holds only the tiles that read open in **every** repeat. Report these.
- `repeats.flipped` holds the tiles that read open in some repeats and closed in others. The camera does not call them, and
  neither do you.
- The `other light` check says how much of the light on the tiles stays, at most, when the chamber light is off. The limit is 25%.
  The number reads high, never low, since the camera turns itself up in the dark: on one H2D the dark picture settled at 32 of
  255, but read about 4 just after the light went off. So a share under the limit clears the photo, and one over it is only a
  maybe. A `clear_glare` capture has no such error, since its dark frames come right after the light went off.
- `strict` is 3 when other light was over the limit or was not measured, or when only one burst was taken. Then a tile is called
  open only when it stands 3 times further out than usual, and a warning says why. A strict read that names a tile still
  counts. A strict read that names none proves little.
- The tool's own `line_px` per tile is lower than the plan's `camera.line_px`: it counts the tile's worst direction, the plan
  counts across the lines.

Why it is built this way: one still plate of green TPU tiles, judged from seven separate bursts, gave four different sets of
open tiles, and one tile was in all of them. Shading the printer took the other light on the tiles from 92% to 15%, and the same
one tile was still the only one open in every burst.

## Limits

- The camera cannot rank the closed tiles, and it does not see too much flow. Give the open set, the flipped set and the set it
  could not separate, then ask for the touch pick among those.
- A score mixes the tile's flow with its place on the plate. The lamps rake across the plate, so on one still plate the printed
  lines faded up to 10 times from one side of a tile to the other, and a tile is one flow. A low score may only mean a dull
  place. Two tiles compare fairly where their edges meet, since the light there is the same. The build prints each label in one
  place, so no single photo can divide the light out. `rank_flow_tiles` does it from photos at several bed heights: read
  `speed-plate.md`. The fingertip still settles it.
- The top tile can score smoothest of all. That may be overfill that has flowed flat.
- The tabs are too small here to read a minus sign. With a plan the labels come from the build. Without one, two digits plus the
  plate layout leave the layout or its mirror, and the stripes settle it: the heavily striped corner is the lowest flow.
- If `left_out` still says glare after `clear_glare`, the bed height can be changed so the glare band moves. That is a write too: `send_gcode` with `G90`
  then `G1 Z50 F1200`, one height per go-ahead, printer idle, homed since it was switched on, and nothing in the way of the
  bed. Never move a printer that has not been homed. On the H2D, Z 40 to 60 gave raking light with the least glare. Z 20 is
  too flat a view and Z 220 loses the front row. Read `raw-commands` first. After a move the plan's outlines no longer fit
  `judge_flow_tiles`, so give it four corners per tile. `rank_flow_tiles` takes the height as `bed_z` and works the outlines out.
