# TPU on the H2D

Read this before you print any TPU (flexible filament) on an H2D: which nozzle takes which hardness,
how it feeds, how to dry it, and where to start the flow and speed. Bambu's own TPU presets are the
starting point. A third-party spool needs its own numbers, and each one below says which it is.

TPU is soft, takes up water and jams easily. Check the spool, the dryer and the hotend before you
blame the slicer.

## Which hotend takes which TPU

Source: Bambu's H2 TPU printing guide. It is the only source for this table.

| TPU | Left hotend | Right hotend | Standard nozzle | High Flow nozzle |
|---|---|---|---|---|
| 85A | not supported, high clog risk | yes | 0.6, 0.8 mm | not 0.4; 0.6 and 0.8 with caution |
| 90A | yes | yes | 0.4, 0.6, 0.8 mm | all, with caution |
| 95A HF | yes | yes | 0.4, 0.6, 0.8 mm | 0.4, 0.6, 0.8 mm |

- The High Flow hotend takes 85A, 90A and 95A HF. It does not take TPU for AMS.
- Only TPU for AMS feeds from the AMS. Every other TPU is fed by hand, through the AMS HT rear outlet,
  the TPU inlet at the back of the H2D, or a top rack. 85A skips the PTFE tube.

## Build plate and glue

- Bambu's table lists Smooth PEI and Textured PEI for every grade. The H2 guide allows every plate except
  Cool Plate SuperTack. Glue is not needed for 85A and 90A. Use liquid glue or a glue stick for 95A HF and
  TPU for AMS. Textured PEI over Smooth PEI is a community choice, because TPU can pull the smooth coating off.

## Drying

Source: Bambu's dry-filament page. Wet TPU gives holes, pits, bubbles, stringing and under-extrusion.

| Method | Setting | Note |
|---|---|---|
| AMS HT | 75 C, 18 h | Bambu's TPU 95A HF row |
| Convection oven | 70 C, 8 h | |
| H series bed | 80 to 90 C, 12 h | cover the spool with a box and turn it every 6 h |
| AMS 2 Pro | 65 C | may not dry it fully |

- The H2D guide says TPU can swell during a dry. Check the spool after the dry, not just the timer.
- `start_ams_dryer` starts a dry. Each one needs the user's own go-ahead.

## Starting settings

Bambu's own presets, from the Bambu Studio profiles. Use them as limits, not as settings for a third-party spool.

| Preset | Max volumetric speed (mm3/s) | Nozzle C | Flow ratio | Retraction mm |
|---|---|---|---|---|
| Bambu TPU 95A (H2D) | 3.6 | 230 | 1.0 | 2 |
| Bambu TPU 90A (H2D, 0.6 nozzle) | 2.8 | 225 | 1.05 | 0.6 |
| Bambu TPU 95A HF (H2D) | 12 | 230 | 1.0 | 2 |
| Generic TPU (H2D) | 3.2 | 240 | 1.0 | base value |
| Bambu TPU 85A | 2.2 | (see preset) | (see preset) | (see preset) |

- The 12 mm3/s row is Bambu's High Flow TPU. It does not apply to a plain third-party 95A.
- Every Bambu TPU base preset uses a flow ratio of 1.0. A third-party 95A can list 190 to 235 C on its
  label; check the label before you copy a preset's temperature.

## Speed

- The cap sets the pace. At 0.62 mm lines, 3.2 mm3/s gives about 19 mm/s at 0.30 mm layers. The process
  profile's 200 to 300 mm/s does not apply.
- Web guides put plain 95A at 2 to 5 mm3/s, some good brands at 8. Not checked by us on the H2D. Start
  under the cap and raise it in steps after a clean print.

## Flow calibration

- Bambu says flow dynamics calibration often fails on TPU. Not checked by us on the H2D.
- Our judgment, not from a source: print first. Calibrate flow only if the top surface shows gaps or
  bulges, or the fit matters.

## Flow tiles that never close

Measured on an H2D with a 0.6 mm High Flow nozzle, a third-party 95A at 210 C, and a user preset capped at
7 mm3/s. Every tile asked for the same 7.0 mm3/s, and the head slowed as the flow ratio rose. The tiles never
got more plastic per second, so none closed.

- Check the cap first. 7 mm3/s on a 210 C TPU is about twice Bambu's 3.6 for 95A, and the nozzle is 20 C
  colder. A cold nozzle delivers less than it is asked for.
- A wet or dragging spool gives a shortfall that changes during the print, so the tiles do not close in a
  steady order.
- Retest with the cap near 3 mm3/s on a dried spool. If the tiles close near a flow ratio of 1.0, raise the
  cap in steps. If they still do not close, raise the nozzle to 225 to 230 C and test again.

## Blobs and stringing

- A blob at the start of each layer, in the same corner every time, is start-point ooze. High flow and a
  0.6 mm nozzle leave more ooze than a 0.4 mm nozzle. Change TPU retraction in 0.2 mm steps.
- Bambu's plain 95A preset uses 2 mm of retraction. A preset of 0.4 mm is a common cause of blobs.
- Stringing that eases as the nozzle cools points at temperature. Pick the hottest clean step.

## Hand-fed prints

- Keep the spool dry until the print starts. Start a hand-fed print with `use_ams=False` in `print_file`,
  after the user confirms the plan. The print is a printer action.

## Filament buffer connector stops taking the PTFE tube

Seen on an H2D: the buffer connector for the left nozzle stopped holding the tube. Try this first:

1. Power the printer off and unplug it.
2. Blow compressed air into both sides of the connector.
3. Feed a length of filament through it and move it around.
4. Push the PTFE tube in again, and check it holds.

That fixed the fault with no parts and no teardown. If it does not hold, Bambu says every pneumatic connector
on the printer and AMS is the same part, so one can be pried out of a PTFE tube coupler. The buffer does not
need replacing. The buffer and connector guides are on Bambu's wiki. Power off first. Tubes above the cable
chain go to the right extruder, and tubes below it go to the left.
