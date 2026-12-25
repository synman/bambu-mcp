---
name: print-flaw-tune
description: Find out why one spot on a finished print came out rough, stringy, blobby or lumpy while the rest is fine, and which slicer settings to change. Use when a user shows or describes a finished part and asks "why is that wall rough", "it's stringy there", "is it over extruding", "why is that spot worse than the rest", "is that lump part of the design", "can you tune that" or "fix that in the G-code". It checks the photo against the model, reads the sliced file for that spot, names the likely cause, ranks the fixes and proves one on a small test piece. Not for flow tiles or a max flow tower (flow-tile-judge), or a print that is failing right now (print-watch).
---

# Tune one bad spot on a finished print

The order is photo, model, sliced file, ranked fixes, small test piece. Each step rules out a cause, so keep the order.

| Tool | What it does |
|---|---|
| `compare_gcode_stops` | counts nozzle stops and filament laid in one area of the sliced file, against the rest |
| `get_project_info` | lists each object's place on the bed, to choose the area |
| `get_plate_topview` | shows the plate from above, to match the photo to the bed |

Siblings: `flow-tile-judge` (flow ratio and max flow from calibration prints), `filament` (drying, K values),
`printing` (starting the test piece), `print-watch` (a print failing now).

## 1. See the flaw

- Look at the photos, or have a helper that can see images do it. For each area of the part, note what is wrong and what the
  photo cannot show.
- Ask how it feels. Touch beats the photo.
- Note where the part is **fine**. A flaw in one spot points to the shape or the tool path. A flaw all over points to the
  filament, the temperature or the flow ratio, and the big flat top is the place to check that.

## 2. Is it in the model?

Never call a lump a flaw, or part of the design, before you compare it with the model.

1. Take the mesh from the project 3MF: `3D/Objects/object_*.model`. The part's place on the bed is the build item's
   transform in `3D/3dmodel.model`.
2. Render the area from above and close up, in any tool that draws a mesh.
3. Match the render to the photo. List what is in both, and what is only in the photo.

Only what the photo has and the model lacks is a flaw. Heights alone mislead: on the worked case below the holes were design,
and the lumps on their rims were not.

## 3. Read the sliced file for that spot

Use the file that was printed, a `.gcode` or the sliced `.3mf`. POST it to `/api/upload_file_to_host` (form field `myFile`)
and use the file name it returns. That route is a write, so it needs the user's go-ahead and, on a shared server, the admin token.

`compare_gcode_stops("mat.gcode.3mf", [222, 268.5, 348, 278.5], z_low=5, z_high=0, plate=1, short_hop_mm=5)`

- `box` is in bed millimetres, as the G-code has them: model coordinates plus the build item's offset. The `bbox_objects` of
  `get_project_info` are in the same coordinates.
- Set `z_low` and `z_high` to the heights where the flaw is, so the rest of the print is a fair match. `z_high=0` means the top.
- A **stop** is one pull back with its wipe and travel, up to the push that ends it.

Read `points_to`, then the two ratios behind it:

| `points_to` | When | Likely cause |
|---|---|---|
| `more plastic` | `plastic_ratio` is 1.05 or more | the slicer lays more there: line width, overlap or gap fill |
| `starts and stops` | `stop_ratio` is 2 or more | the filament leaks a little at every stop, soft filament most of all |
| `not the path` | neither | cooling, an overhang, or the filament itself: check layer time, fan, and whether the flaw is all over |

The tool reads what the file asks for, not what the filament did. A flow ratio that is wrong for the filament shows all over
the part and never in `plastic_ratio`. Say "likely" until a test piece shows it. `short_hop_stops` is how many stops a longer
minimum travel could remove.

Errors come back as `{"error": ...}`. The words to match: `no file named`, `has no Metadata/plate_`, `neither G-code nor a 3MF`,
`box is four numbers`, `has no M83 line`, `no filament is laid`.

## 4. Rank the fixes

Change the slicer settings and slice again: that can be repeated and saved in a preset. Edit G-code by hand only for what the
slicer cannot do. For `starts and stops`, try in this order:

1. **Temperature.** Use the pick of a temperature tower for this filament. Cooler often strings less.
2. **Short hops.** Raise `retraction_minimum_travel`, so short hops do not pull back.
3. **Fewer starts.** Fewer `wall_loops`, or `wall_generator` set to `classic` in place of `arachne`.
4. **Cooler at that height only.** An `M104` line in `layer_change_gcode` for those layers.
5. **Pull back length.** `retraction_length`, in small steps, last. Too much can jam soft filament.

For `more plastic`, look at the line widths and `gap_infill` there, then the filament's flow ratio with the `flow-tile-judge` skill.

Run `compare_gcode_stops` on each new slice before printing. If `stops_per_m` in the area did not drop, the change did nothing.
A lower number is not a better part yet. Only a print shows that.

## 5. Prove it small

- Print only the bad area, not the whole part. Keep the layer height, filament, nozzle and wall count of the full print.
- Change one thing per piece. Two changes at once teach nothing.
- A print needs the user's go-ahead for that print. Offer the test piece and wait.
- The user's touch picks the winner. Saving the preset is theirs.

## 6. Report

Say, in this order: what is design and what is flaw, the likely cause with `stop_ratio` and `plastic_ratio`, the ranked fixes,
and what you could not tell. A fix that has not been printed is reported as untested.

## Worked case

A soft TPU mat, 0.6 mm nozzle, 225 C. One wall was rough and the flat top was even. The model has a row of 2.2 mm holes
along that wall. Above 5 mm the wall had 1442 stops, 49.3 per metre, against 13.2 per metre elsewhere: `stop_ratio` 3.7,
`plastic_ratio` 1.009, and 538 of the stops were short hops. `points_to` was `starts and stops`: the holes, not over extrusion.
