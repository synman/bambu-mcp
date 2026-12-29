# H2D timings reference

Read this when a homing or tool change seems stuck, when you time a wait on an H2D, or when you
calibrate the two nozzles and need to know how the carriage moves.

Everything here was measured on an H2D with two nozzles. The nozzle size and firmware version were
not recorded for these runs. Re-measure after the printer is serviced or its camera is replaced.

## Homing (G28)

Measured on an idle H2D at 20 C room temperature, 3 trials.

| Fact | Value |
|---|---|
| G28 finishes at | 46.5 to 46.9 s (mean 46.7 s) |
| Safe wait for "done" | 65 s (longest trial plus 18 s margin) |
| Camera noise floor, at rest | about 2.2 px average frame difference |
| "Stable" threshold | 1.5 times the noise floor, about 3.3 px |
| Done rule | 4 frames in a row at or under the threshold |

- `gcode_state` stays `IDLE` for the whole homing. Use the camera frame difference to see when it ends.
- Phase 1 (0 to 23 s) is XY homing. A pause of about one frame near 23 s is not the end. The head is
  between phases.
- Phase 2 (27 to 42 s) is the Z probe and bed touch.
- Do not declare homing done on the 23 s pause.

### How to measure it again

1. Take 3 still frames at rest. Average the frame-to-frame difference. That is the noise floor.
2. Send G28 and note the time.
3. Every 2 s, compare the new frame with the one before.
4. Done when 4 comparisons in a row are at or under 1.5 times the noise floor.
5. Run 3 trials. Set the wait to the longest done time plus 18 s.

The G28 command is a printer motion. Send it only with the user's go-ahead.

## Tool change (swap_tool)

Measured with a 480p camera snapshot, 3 trials each way. The head was at (80, 80) at 2 mm height.

| Direction | Trial 1 | Trial 2 | Trial 3 | Longest |
|---|---|---|---|---|
| T0 to T1 | 7.22 s | 7.27 s | 7.21 s | 7.27 s |
| T1 to T0 | 11.14 s | 11.19 s | 11.04 s | 11.19 s |

- The two directions are not the same. T1 to T0 takes about 4 s longer. The carriage moves once,
  then moves again around 4 s as T0 re-engages.
- Safe wait for a tool change: 16.2 s. That is the longest T1 to T0 time plus 5 s.
- Settle rule: 3 frames in a row at or under 1.5 times the noise floor.
- Noise floor at 480p is about 2.7 px. Do not use the 2.2 px homing floor for a tool change. The
  resolution and the camera height both change it.
- The first frame after the head moves can read 9 to 11 px. That is the camera adjusting, not motion.
  Skip it.

### How to measure it again

1. Home, move to (80, 80) at a safe height, then lower to 2 mm.
2. Take 5 still frames at rest. Average the frame differences for the noise floor.
3. Call `swap_tool` to T1 and note the time.
4. Poll about every 2 s and find the settle point (rule above).
5. Call `swap_tool` back to T0 and repeat.
6. Run 3 trials each way. Set the noise floor to the mean of all measurements.
   Set the wait to the longest settle time plus 5 s.

## Which nozzle is where (dual extruder)

- T0 is the right nozzle. It is the default after power-on and after G28.
- T1 is the left nozzle.
- T1's tip sits 25 mm to the left of T0's tip in X. This was read from the Bambu Studio H2D profile
  printable areas: T0 X 25 to 350 mm, T1 X 0 to 325 mm.
- With T0 active at (x, y), T1's tip is at (x - 25, y). With T1 active at (x, y), T0's tip is at
  (x + 25, y). The firmware moves the carriage for you once the active tool is set.

### Rules that matter for measurement

- Heating a nozzle does not move the carriage. Only the tool switch does. A nozzle you heat but do not
  select is not where you think it is.
- Switch tools with `swap_tool`. Do not send raw `T0` or `T1` G-code for this.
- After every tool switch and move, take a new idle reference frame for the nozzle that is now active.
  The old frame shows the other nozzle's position.
- Before a measurement, the active nozzle must be the one you want measured. Leave the printer with
  T0 active.

Each swap and move is a printer action. Get the user's go-ahead before running a calibration sequence.
