# Judging tiles with the printer's own camera

Try it before asking for a phone photo when the user wants no hands. A chamber camera gives about 1 to 2 pixels per printed line, so
its photos grade `narrow`: it finds the clearly open tiles and cannot rank the closed ones. Tested on an H2D only.

1. Wait for the print to end. Nothing may move.
2. Check the light with `get_chamber_light`. Turning it on is a printer write and needs the user's go-ahead. Wait 6 seconds after
   it changes.
3. **No daylight.** Sun through the door raised every score two to three times and made repeats disagree. Shoot after dark or cover
   the door.
4. `capture_photo(name)`. If `frames_averaged` is well under `frames_taken`, something moved: do it again.
   Its answer holds `chamber_light_on`. When that is false it also holds a `warning`: the photo was taken in the dark and
   does not score, so get the light on and capture again before you judge.
5. The tiles look tilted from here, so give four corners per tile, not a flat box.
6. If `left_out` says glare, the bed height can be changed so the glare band moves. That is a write too: `send_gcode` with `G90`
   then `G1 Z50 F1200`, one height per go-ahead, printer idle, homed since it was switched on, and nothing in
   the way of the bed. Never move a printer that has not been homed. On the H2D, Z 40 to 60 gave raking light with the least glare. Z 20
   is too flat a view and Z 220 loses the front row. Read `raw-commands` first.
7. Judge two or more heights and compare. The set of open tiles should repeat. On white ABS at five heights -15 was always open, -20
   was open or lost to glare, -10 was open four times out of five, and -5 to 20 could never be told apart.

The tabs are too small here to read a minus sign. Two digits plus the plate layout leave the layout or its mirror. The
stripes settle it: the heavily striped corner is -20 and the opposite corner is 20.

The top tile can score smoothest of all. That may be overfill that has flowed flat. Give the open set, give the set it could not
separate, and ask for the touch pick among those.
