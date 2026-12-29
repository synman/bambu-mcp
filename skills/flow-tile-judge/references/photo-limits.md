# Photo limits for flow tiles

Read this before you judge flow tiles from a photo, or before you tell a user what a photo can prove.
It says what a photo can and cannot decide, how to light and expose the tiles, and what the sources
do not cover.

## Short answer

- No validated photo method for flow tiles turned up in the sources we read. Touch and eye decide.
  A photo is a cross-check on the touch pick.
- The H2D chamber camera gives about 4 pixels per mm at the bed. A 0.4 mm nozzle's top-surface lines are
  about 0.45 mm apart, which is below what the camera can resolve. Stripes in its image can be
  aliasing. Do not rank closed tiles from a chamber camera.
- A phone photo at a much higher pixel scale, plus touch, is the working method.
- Not checked by us: any camera or pixel scale other than these.

## What a photo cannot tell you

| Question | Photo answer |
|---|---|
| Is the tile over-extruded? | No image test was found. Over-extrusion shows as ridges at line pitch, which the camera does not resolve. |
| How tall is a ridge or gap? | No. An image has no depth. |
| Is a stripe a real line? | Not from spacing alone. Stripe spacing can be a sampling artefact. |
| What caused it? | An image alone cannot name the cause. Only a controlled sweep with one changed setting can. |
| Which of two close tiles is better? | Not from a chamber camera. Differences can sit inside the noise. |

A dark patch can be a groove, a shaded slope or a duller spot. One lamp direction cannot tell them apart.

## Lighting

- One low lamp from one side, in a dark room. Judge the middle of the widest part of each tile. Bambu's
  manual says "light from the left" and a look at the middle of each sample. That wording is second-hand,
  through a third-party summary.
- Machine-vision practice runs low-angle light at about 10 to 15 degrees, and up to 45. Not specific to
  flow tiles. Not checked by us on tiles.
- A second photo with the lamp on the opposite side can show ridge versus groove, because a shadow flips
  when the lamp moves. This is an untested method. It needs a stand so the tile does not move.
- Glossy or satin tiles throw glints. Glints can look like ridges. Sheen varies by brand, so do not
  treat gloss as a pass sign.
- Black filament has low contrast in its relief. Calibrate black on black. Its best flow may differ from
  a lighter colour of the same material.
- White filament: light scatters inside the plastic and fills seam shadows. A fixed dark cut at half the
  tile's median can read near zero on every tile. Take the cut from the set's own spread, report the
  dark share at two or three cuts, and refuse to rank when the seam signal is within noise. These steps
  are our inference, not a tested method.
- Cool the ABS tiles to room temperature before the photo. ABS shrinks slightly as it cools, enough to
  lift a corner and change the light. No source gives a cooling time.

## Camera settings

- Tripod. Shoot straight down. Fix focus, exposure and white balance by hand. No digital zoom.
- Expose bright but do not clip. Clipped highlights cannot be recovered. A dark matte background helps.
- Put a grey or white card in the frame, with all tiles, in one shot.
- Phone JPEG output applies strong smoothing, sharpening and tone mapping. Those change fine texture.
  Prefer raw (DNG) where the phone offers it. Some phones merge several frames into one raw file, so a
  DNG can carry processing too.
- Our test idea, not a tested result: shoot one frame as JPEG and as DNG, and see whether the tile order
  changes.

## Correcting the light

- A flat-field correction divides the image by a shot of a blank, uniform target, after the dark frame
  is subtracted. Use a blank matte white sheet at the same bed height, lamp and exposure. Average a few
  frames.
- Estimating the flat from the tile image itself (a blur divide) can make the light more uneven, not
  less. In one published test on 12 image sets, a single-image smoothing fix made it worse. The test used
  microscope images, not printed tiles.
- Correct the light once for the whole frame. Do not stretch each tile by its own minimum and maximum.
  Per-tile stretches change the gap measurement. Keep sharpening and local contrast for display images
  only.
- Dark-share numbers move with the gain chosen. Report the gain. A number is not a physical quantity.

## Scoring

- The dark-pixel share can track gaps, the under-extrusion side. It cannot flag over-extrusion.
- An over-extrusion score needs a second term, for ridges or the bright area along the spiral contact
  line. No validated term was found.
- Score the middle of the widest area only. Edges and corners look over-filled at any flow.
- Caliper wall thickness on a single-wall shell is a cheap numeric check. Bambu notes that rounded
  walls make the reading unreliable.

## Measured roughness and photometric stereo

- A raking-light roughness method was validated on photographic papers at about 205 pixels per mm. That
  is about 50 times the H2D chamber camera's scale. The sources do not show it works at camera scale.
- Photometric stereo needs three or more lamp directions. It was validated on machined roughness
  standards, not on printed tiles. Translucent plastic blurs the recovered slopes.
- Gloss, specular glints and strongly directional lines all bias roughness numbers.

## Tie rules

- Reject any tile that shows faint gaps.
- On a tie between two tiles, take the higher flow. This is the common guide rule.
- The fingertip test is the label. The photo score is a cross-check.

## Not covered by the sources we read

- Any published photo method for over-extrusion.
- Any published photo method on white or black filament at camera scale.
- Cooling time for ABS tiles.
- Lamp angle set in degrees for flow tiles.
- Phone DNG versus JPEG tile ranking.
