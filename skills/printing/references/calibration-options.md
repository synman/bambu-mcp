# Calibration options before a print (H2D)

Read this before you choose the nozzle offset, flow or resonance options for a print on an H2D, or
before you tell a user what the printer does with them. Each option below is a printer write when
you send it: the user decides each print.

## Nozzle offset calibration

Use the `nozzle_offset_calibration` option of `print_file`: `off`, `on` or `auto`. The printer's
default is `auto`, and Bambu Studio turns it off by itself for a plate that uses one nozzle.

| Value | What the printer does before the print |
|---|---|
| `auto` | quick check, before the print. Default. |
| `on` | complete calibration, before the print |
| `off` | no check. Uses the saved high-precision offset, if one exists. |

- Use `off` only after the High-Precision Nozzle Offset Calibration has been run. Without it, keep
  `auto`. Bambu's wiki says high-precision data is used only when the option is `off` before the print
  is sent. Firmware 01.01.02.08 or later.
- The offset matters when a print uses both nozzles.
- The normal offset calibration uses the eddy current sensor behind the bed. It covers X, Y and Z.
  The high-precision one prints a model and reads it with the toolhead camera. It covers X and Y only.
- To run the high-precision calibration: printer screen, Settings, Calibration, High-Precision Nozzle
  Offset Calibration. Bambu's wiki asks for one dark filament and one light filament, one for each nozzle,
  the chamber fill light on, and a clean camera lens. The run is a printer action. Get the user's go-ahead.
- Not known: whether a print on `auto` overwrites the stored high-precision value, or only ignores it.
  Redo the high-precision run after any nozzle or hotend swap. That last point is our inference, not
  a Bambu quote.

Wire value for reference: the print command's `nozzle_offset_cali` is 0 for off, 1 for on and 2 for auto.
That meaning comes from a third-party networking project, not from Bambu. The H2D echoed 2 for an auto
start. Not checked by us on the printer.

## Flow rate calibration (Bambu Studio, skip the coarse pass)

If you calibrate flow in Bambu Studio and only need the fine pass:

1. Open the Calibration tab, and pick the filament on its preset page.
2. Choose the stage "Fine Calibration based on flow ratio". It skips the coarse pass and asks for a
   start ratio you type.
3. Do not use the top menu's Calibration, Flow rate, Fine item. That path loads the tiles as a plain model
   and does not give this choice.
4. The fine tiles run only from 0 to minus 9 percent. Start high enough that your guess lies below the
   start ratio.
5. Check the job after it starts. Studio keeps old choices. One job started as a coarse, PLA, right
   nozzle pass when the fine ABS, left nozzle pass was wanted.

Checked in Bambu Studio 02.09.02.65 on an H2D. The stage name is from the software's own text. The
on-screen position was not seen by us.

## Vibration calibration and first layer inspection

- Bambu Studio has never offered either as a print option in the versions we read, back to 1.0.10.
  It sends `vibration_cali` false and `layer_inspect` true as fixed values. Other third-party projects
  disagree. Not a user choice.
- The stock start G-code already runs a resonance sweep before the print. It is the M970 family, then
  M974 and M975 S1. On the models whose templates we checked, no print option gates it. The sweep is
  short by user report, about a second or two per axis. Not measured by us.
- So sending `vibration_cali` false does not remove the sweep. Users who want it gone edit the start
  G-code. That changes the printer's behaviour for every print, so ask first.
- What the printer does with `vibration_cali` true: not measured.
- First layer inspection on the X1 family needs the micro lidar. Its failure shows as an HMS error. The
  H2D's detection list has no first layer inspection. Camera-based first layer inspection on the H2D is
  not confirmed.
- Whether `layer_inspect` or the separate printer setting decides inspection is not established.

## Open questions

- What does a printer do when `vibration_cali` is true? A paired test with the stage list and start time
  would settle it.
- Does `layer_inspect` switch inspection on for one print, or does the printer setting decide, and which
  wins when they disagree?
- What does an H2D do with `layer_inspect` true?
