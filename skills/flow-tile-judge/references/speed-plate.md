# The speed plate, and ranking tiles with the lamp light taken out

The max flow tower finds where a wall breaks. A flat top gets rough well before that. The speed plate finds the fastest speed
that still prints a smooth top: flat tiles, one flow ratio, and only the volumetric speed changes.

`rank_flow_tiles` also ranks a flow rate plate from `build_flow_rate_tiles` when one photo could not separate its tiles.

## Order of the whole calibration

1. Dry spool, then the nozzle temperature: skill `temperature-tower`.
2. Max flow tower: `max-flow-tower.md`. It gives the top of the speeds worth testing.
3. Flow ratio tiles, printed under that limit: the main page.
4. Speed plate at the new ratio, up to the tower's limit. Then a second plate with small steps around the first rough speed.
5. The report page, with steps 2 to 4 in `history`.

## Build it

1. Upload an unsliced project `.3mf` with one object, as for the flow tiles. No test model is needed.
2. `build_flow_speed_tiles("mat.3mf", [3.0, 3.1, 3.2, 3.3, 3.4, 3.5], 0.6, 0.97)` takes the project, the speeds in mm3/s, the nozzle and the
   flow ratio. It writes `mat.speed_tiles.3mf` and the plan `mat.speed_tiles.json`. Each speed is cut into the underside of its tab.
3. Set the nozzle temperature on `mat.speed_tiles.3mf` with `apply_slice_settings` when the project holds another one. Leave the
   speeds and the filament's max volumetric speed alone: the build raised that cap over the fastest tile, in this file only.
4. Slice and print it as on the main page. The walls and the first layer run at the slowest speed, so only the solid and top
   layers differ.

## Photograph it

Leave the part on the plate. Each photo gets its own light surface, so the tiles must stay put while the light on them changes.

1. `capture_photo(name, clear_glare="mat.speed_tiles.json", user_permission=True)` where the print left the bed. If it says there is no
   glare to clear, a plain `capture_photo(name)` does.
2. Move the bed and take a plain capture, with the chamber light on, at three to five heights. On the H2D, 60, 55, 50, 45 and 40
   worked. The move is a write with rules of its own: read Limits in `printer-camera.md` first. Ask once for the whole series, and
   name every height.
3. Send the bed back to the plan's `camera.bed_z` at the end.

A tile needs 2 photos that can read it, each with another readable tile in it. Every tile must link to the rest through shared photos,
or the call is refused. Glare costs only the patches it covers, not the whole tile.

## Rank it

`rank_flow_tiles([{"photo": "a.png", "tiles": "mat.speed_tiles.json"}, {"photo": "b.png", "tiles": "mat.speed_tiles.json", "bed_z": 50}], filament="green TPU, 210 C")`

`bed_z` is the height you moved to. Leave it out for the photo where the print left the bed.

| Field | Meaning |
|---|---|
| `scores` | per tile: 1 is the average tile, lower is smoother. `low` and `high` span every version of the sum and, from 3 photos on, the sum with each photo left out |
| `gap` | two scores under this many times apart are a tie. Never under 2 |
| `halves` | the method's own error: each tile is cut in two, and this is how far apart two halves of one print still read. Over 2 it widens `gap` |
| `clean_to` | the fastest speed before the first jump. A jump is a score at least `gap` times over every slower tile |
| `rough_from` | the first rough speed. Null when there is no jump: the limit may lie outside the range |
| `tied` | the tiles that cannot be told from the smoothest, itself included |
| `left_out` | tiles with no score, each with its reason |

- The pick on a speed plate is `clean_to`, not the smoothest tile: under the limit every speed is good, and faster is better.
- **Look at the outlines on the page before you trust a score.** An outline off its tile means a wrong `bed_z`.
- Each speed sits in one place, so a rough score may be a bad place. When the answer matters, print a second plate with `shuffle=1`
  and give the photos of both plates in one call, each with its own plan.
- `provisional` stays true until you pass a `touch_pick`. Ask one question: does the `rough_from` tile feel rougher than the `clean_to`
  tile? Then call the tool again with `touch_pick`.

## Tiles off the plate

The label is under the tab, so a loose tile seen from the top has no name. Its surface cannot give the name back: the fine pattern
in a photo changes with the lamp. For a phone photo, have the user lay the tiles in speed order, or show the undersides once.
Compare only parts of the faces that sit in equal light. A dim face scores smoother than it is.

## Finish with the report

Every calibration ends with its page open in front of the user. Give `history` one row for each earlier test, then open
`report_url` for them, or hand them the link when you have no browser. Do not write a page of your own.

The answer goes in the filament preset as `Max volumetric speed`. Saving it is the user's job.

## How far to trust it

The method comes from one plate of green TPU on one H2D, 11 photos at six bed heights. There the raw scores of a single photo
followed the tile's place, and the ranking put the jump at the same speed with the lamp fade photo left out. A wider plate of the
same filament read smooth to the camera up to 5.5 mm3/s where the user's finger stopped near 3.5. And on the
ranked plate the user's finger agreed on which side of the jump was smoother, but called the difference tiny where the photos read
it about 7 times rougher. So the photos can point to a speed. The size of a jump is not how it feels, and only touch confirms it.
