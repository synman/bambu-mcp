---
name: purge-tune
description: Cut the filament a multicolor print throws away at every color change, without one color bleeding into the next. Use before any print with two or more filaments, and when a user asks "how much will it purge", "why so much poop", "the slicer's defaults are wasteful", "what flushing multiplier should I use", "tune the flush volumes", says white came out gray or a color looks dirty after a change, or wants a purge test print. It reads the waste of a sliced file pair by pair, predicts it at lower multipliers, writes volumes into a project, builds a strip test for every pair and turns the reading into volumes. Not for loading or drying spools (filament), flow ratio (flow-tile-judge), or a stringy spot (print-flaw-tune).
---

# Tune the purge of color changes

At each change the printer pushes out filament until the old color is gone. The slicer guesses how much from the two colors, and
its guess runs high for most pairs of one material. Over hundreds of changes that guess can weigh as much as the part.
**Read the purge before you ask for the go-ahead on any print with two or more filaments, and name it in the summary.**

| Tool | What it does |
|---|---|
| `read_purge` | grams and changes per pair in a sliced file, and the grams at 0.8, 0.65 and 0.5 |
| `set_purge_volumes` | writes a volume for every pair into a copy of the project |
| `build_purge_strips` | a test plate: one flat strip right after every change, for every ordered pair |
| `judge_purge_strips` | turns where each strip came clean into the volume that pair needs |

None of them touches a printer. Siblings: `printing` (upload and start), `filament` (spools and slots), `print-flaw-tune`.

## 1. Read it

POST the sliced file to `/api/upload_file_to_host` (form field `myFile`), then `read_purge("part.gcode.3mf", plate=1)`.

Tell the user three numbers: `purge_g` of `print_g`, `swaps`, and what the multiplier you suggest would save. Then read `notes`.

Cut the number of changes first when you can, since it saves more than any volume. A thicker layer, another orientation, more
copies on the plate (the same changes serve all of them), or on a printer with two nozzles the worst pair on different nozzles.

## 2. Pick a scale with no test

These come from users' reports, not from a measurement on this printer. They hold for pairs of one material.

| Case | Scale |
|---|---|
| a prime tower is printed, colors are close or go from light to dark | 0.5 to 0.65 |
| no prime tower, or a print by object | 0.65 |
| black, red or another strong color into white or a clear filament | 0.8 for that pair, or test it |
| PLA to PETG, a support filament, any other change of material | never lower it |

- Dark into light needs the most, light into dark the least. So one number for all pairs is set by the worst pair, and every other
  pair pays for it. Single volumes in `pairs` are better than one scale.
- Less purge means more old color goes into the next line laid. With no prime tower that line is on the part.
- `flush_into_infill` and `flush_into_objects` work only with a prime tower, and a print by object cannot have one.
- `under_minimum` true means less than the nozzle holds is pushed through. Do not go there without a test.
- A material change is about strength. A clean color does not prove a strong bond, so the tools refuse to lower it.

`set_purge_volumes("part.3mf", 0.65, {"3>2": 480})` writes `part.purge.3mf`. It needs the unsliced project. Filament numbers are
the slicer's own, from 1, and `"3>2"` is a change from filament 3 to filament 2. Slice the new file, run `read_purge` on it, and only then print.
Or type the same number in the slicer's flushing volumes window, as its multiplier. The slicer can recount the volumes
when a filament's color changes, so read the slice again after any such edit.

## 3. Measure it

Worth it when one set of spools will print many changes, or when a guess let color bleed. Four filaments take 12 changes, about
7.5 g and 50 minutes on a 0.4 mm nozzle. The result belongs to those spools, that printer and that nozzle.

1. `build_purge_strips("part.3mf", [1, 2, 3, 4])`. Each change purges `start_mm3`, then lays `span_mm3` in one strip, so a strip
   shows volumes from 100 to 500 by default. Take filaments of one nozzle.
2. Slice the file it names. Keep its settings. `BambuStudio --slice 1 --outputdir OUT --export-3mf strips.gcode.3mf part.purge_strips.3mf`
3. Run `read_purge` on the slice: every ordered pair must show one change. Print it with the `printing` skill.
4. Read each strip in place, in even light. `strips` names them left to right, seen from the front of the printer. The first one, "start", is no test.
   The dirty end is at the front. A small notch is every 10 mm, a deep one every 50 mm. Find where the color **stops changing**
   against the far end of the same strip, and give that distance from the front in mm. Give null when it still changes at the far end.
5. `judge_purge_strips("strips.gcode.3mf", {"1>2": 85, "2>1": 30, "3>2": None})`. Needed volume = start + read + margin. The margin is 30
   mm³ by default, our own choice.
6. `not_clean` pairs: keep the slicer's volume, or test again with a higher `start_mm3`.
7. `set_purge_volumes` with the `pairs` it gave. Slice, `read_purge`, print.

Look by eye or with a helper that can see images. No tool here scores the color of a strip.

## 4. After the print

Look at the lightest walls right after a change from the darkest filament. A tint there means that one pair needs more: raise it
alone, by 50 to 100 mm³, and leave the rest.

## Worked case

A toy truck in four PLA colors on an A1, by object, no prime tower: 579 changes, 150.4 g of purge in a 317.5 g print. `read_purge`
predicted 86.5 g at 0.65 and 59.2 g at 0.5. Sliced again at 0.65 and at 0.5, the files held 86.5 g and 59.2 g.

## Words of its errors

`has no color change`, `no flush volumes`, `is not a pair`, `already sliced`, `changes material`, `different nozzles`,
`strips of`, `has no strip for`, `not laid from one end to the other`.

## How far to trust it

The grams are exact for the file: they match slices at other multipliers. With a prime tower an estimate runs a few grams off, since
less purge also goes into infill. The strip plate was sliced and read back, not yet printed. So treat the first strip test as a test of the
method too, and check its answer on a small multicolor part.
