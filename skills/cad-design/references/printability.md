# What a part needs to print on an FDM printer

An FDM printer lays melted filament one line at a time, layer on layer. A part prints well when each layer
rests on something solid, and when its walls and holes are sized to the nozzle.

## What the part needs

- **A flat base.** The first layers must lie on the bed over a real area. A part that stands on an edge or a point
  has almost no contact and tips or lifts.
- **Walls at least two lines wide.** A wall one nozzle line wide has no inner line to hold it, so it comes out thin or
  gappy. Two lines is the least that closes.
- **Overhangs up to about 45 degrees.** A face that tilts further below the horizon has nothing under it, and the
  filament sags or curls. Such faces need support or a new orientation.
- **Short bridges.** A flat span across open air can carry itself for a few millimetres. A long span sags.
- **Holes print a little small.** The filament spreads a little, so a hole comes out a fraction under its drawn size.
  Drill or ream it to size when the fit matters.
- **Small features against the nozzle.** A feature narrower than about two nozzle widths is hard to form. Fine detail
  below that size is better left out or made larger.

## What the script checks, and what the agent judges

The script checks these from the mesh, with numbers:

- the bounding box of the whole part fits the bed;
- every edge of the mesh is used by exactly two triangles;
- there is a flat base of enough area;
- no face tilts past 45 degrees below the horizon, apart from the flat base;
- the bounding box of the whole part is at least two nozzle widths in x and y.

The bounding box is the only size the script reads. It sees no feature inside the part.

The agent judges these from the model's own numbers and the user's need:

- wall thickness, from the wall dimensions in the `.scad` file and the measured size;
- bridges, from the open spans the model has;
- hole sizes against the fit the user needs;
- whether the part is oriented so its overhangs can print at all.

No script check sees wall thickness or bridges. Say so in the hand-off.
