# K value (flow dynamics) on the H2D

Read this when a user asks which flow dynamics setting to use, why a K value looks wrong, or where
the printer keeps its K values. K is pressure advance: it tells the printer how much the filament
pushes back at a corner. A wrong K leaves gaps or bulges at corners.

## Auto or manual

Source: Bambu's flow dynamics calibration page. Not checked on a printer by us, except where marked.

- Use **Auto** by default. Auto on the H2D purges at the wiper and reads the extrusion force with the
  toolhead's eddy current sensor. It runs in the print dialog.
- **Manual (Pattern method, 0.002 step):** use it only when Auto gives a K that jumps by more than 10
  percent between runs, or when the corners look bad. Pick the sharpest corner with no gaps. A K that
  is too high is also sharp, but it leaves gaps.
- Auto is unreliable with damp filament, a worn or partly blocked nozzle, soft filament such as TPU,
  a third-party hotend, and a 0.2 mm nozzle (use manual there).
- Auto K is set higher than manual K on purpose, to stop corners piling up. The two numbers are not
  meant to match.
- Our judgment, not from a source: at a K near 0.020, a 10 percent jitter is 0.002, the same as one
  manual step. Manual is not clearly finer. Run Auto two or three times first. Go to manual only if the
  spread is more than about 10 percent.

### What the print option does

The print dialog's Flow Dynamics option decides which K is used:

| Setting | K used |
|---|---|
| Auto | Auto calibration, reused until the filament, nozzle or hotend changes |
| On | Auto calibration on every print |
| Off | the saved manual K. This is the only setting that uses a manual value. |

Rerun the calibration after a new filament brand or model, a new or worn nozzle, or a changed max
volumetric speed or temperature.

## Flow ratio is separate

- The flow dynamics option changes K only. It does not change the flow ratio.
- The flow ratio is a filament preset value. The slicer multiplies it into every extrusion amount, so it
  applies in Auto, On and Off alike.
- Bambu's note says automatic flow rate calibration is for the X1 series only. Not checked by us on the H2D.
- If the flow ratio changes a lot, recheck K after. OrcaSlicer's guide puts pressure advance first and
  the flow ratio second, since the two affect each other a little. Not checked by us on the H2D.

## Where the printer keeps K values

The printer keeps a K table for its calibrated filaments. The table is not in the tray report.

- A tray's `cali_idx` in the regular status report points to a row of that table. An index of -1 means
  no saved row, so the printer uses its default.
- Read the table with `get_extrusion_calibrations(name)`. It is read-only and safe during a print.
  Each row has `cali_idx`, `extruder_id` (0 right, 1 left), `filament_id`, `k_value` (a string),
  `name`, `nozzle_diameter` and `nozzle_id`.
- Measured on an H2D with 0.6 mm nozzles: a PLA row read 0.022 and an ABS row read 0.024, on both nozzles.
- `get_extrusion_calibrations` returns an error, not an empty list, when no reply comes. An empty list
  means nothing is saved.

### A K of 0.0 is not a reading

- The tray report does not carry K, only `cali_idx`. A `k` of 0.0 shown for a tray by any client is a
  default for a missing field, not a K value. This server shows `k` as null when a tray has no saved row.
- The printer does have a K for a calibrated spool. Read it from the table above by `cali_idx`.
- Measured on an H2D: the raw tray report gave no K on all seven trays, after a clean Auto run and a state
  refresh.

## Quick checks

| Symptom | Check |
|---|---|
| Corners have gaps | Manual K may be too high. Lower it by one step and print again. |
| Corners bulge or pile up | K may be too low. Raise it by one step. |
| Auto K changes between runs | Check the filament is dry, then run Auto again. Use manual only if it still drifts. |
| K shows 0.0 or null for a tray | That is no reading, not a value. Use the table by `cali_idx`. |
