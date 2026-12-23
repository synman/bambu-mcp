# The two-photo read: print lines, measured

`compare_flow_tile_photos` measures how strong the print lines are on each tile and which way they lean. One photo cannot tell
a lamp's reflection from a ridge, so a tile gets a call only when it is usable in **two photos that agree**. Touch still decides.

## Take the photos

| Do | Why |
|---|---|
| Every tile you want compared in one frame, on a dark matte surface | numbers compare only inside one photo |
| Fill the frame with them | the read needs 15 pixels per mm |
| Each tile whole, a finger width inside the frame | a tile with a corner in the outer 3% of the frame is not used |
| Tilt the camera about halfway between flat and straight down | straight down, ridges and flat tiles read alike |
| One low lamp from one side, not mirrored in the tiles, no flash | a mirrored lamp reads as ridges |
| The main camera, not macro. Tap a tile to focus. Pull the exposure down if white looks blown out | macro fits one tile, and one tile compares to nothing |
| Second photo: turn the whole group half a turn, leave lamp and camera where they are | a real ridge turns with its tile, glare stays put |
| Send it as shot | a filter or sharpening changes the numbers |

### Say it to the user

When they are on a call or away from the screen, say these one at a time, before they shoot:

1. "Lay every tile you want compared in one frame, on something dark and matte."
2. "Fill the frame with them. Keep each tile whole, a finger width inside the edge."
3. "Tilt the camera about halfway between flat and straight down."
4. "One lamp, low, from one side. Move until you don't see it shining back off the tiles. No flash."
5. "Main camera, not macro. Tap a tile to focus. If the white looks blown out, pull the exposure down."
6. "Take one. Then turn the whole group half a turn, leave the lamp and camera alone, and take another."
7. "Send them as shot. No crop, no edit."

## Call it

Mark four corners per face, going around it, tab left out. Read the labels as in step 2 of the main page.

`compare_flow_tile_photos([{"photo": "a.jpg", "tiles": {"-3": [[1512, 845], [2762, 805], [2912, 1175], [1437, 1220]], "-1": [...]}}, {"photo": "b.jpg", "tiles": {...}}], filament="white ABS")`

Open `report_url` and check that each outline sits on its tile. A wrong outline gives wrong numbers.

## Read the answer

| Number | Meaning |
|---|---|
| `lines` | the regular stripe at the line pitch, in percent of brightness |
| `rest` | all other texture: bumps, blobs, pits |
| `total` | both together, lower is flatter |
| `skew` | above 0 is narrow bright crests, the look of ridges. Below 0 is narrow dark grooves, the look of gaps |
| `pitch_mm` | the stripe's period. Far from the printed line width means a wrong outline |

| Rule | Number |
|---|---|
| usable size | 15 pixels per mm or more |
| glare | over 3% blown out is not used |
| rough | `total` at least 2 times the flattest usable tile in that photo |
| which way | mean `skew` of +0.4 or more is over, -0.4 or less is under |

| `call` | Say |
|---|---|
| `flat` | in the flat set |
| `ridges, over` | too much flow |
| `grooves, under` | too little flow |
| `rough, way unclear` | rough, and the photos do not show which way |
| `no call` | the `why`, in plain words, and ask for that shot again. Never count it as flat |

**The pick:** the middle of the flat set, and with an even count the higher of the middle two. If no tile above or below the set
was called rough, say that side was never bounded. It is provisional until a fingertip confirms it, as in step 4.

Send `sheet_url` in a chat: every tile's centre, squared up, with its numbers. To make it, each face is warped flat to 30 pixels
per mm and divided by a 1 mm blur of itself, which removes shade. All tiles then get one shared stretch, from 15% darker than
their surroundings to 15% brighter, so two can be compared by eye.

## How far to trust it

The numbers come from one print set: white ABS, a 0.6 mm nozzle, a few phone photos. The half turn is reasoned, not yet tried.
It reads light, not height. Treat the first run on a new filament as a test of the method too.
