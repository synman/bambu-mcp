# Chamber heat-up reference

Read this when a user asks if the chamber is warm enough for a material, how long a heat-up takes,
how to heat the chamber faster, or why an idle nozzle drops back to 38 C.

Every temperature or fan change below is a printer write. Each one needs the user's own go-ahead
and `user_permission=True`.

## Which printers have a chamber heater

| Models | Chamber sensor | Active chamber heater |
|---|---|---|
| H2D, H2D Pro, H2C, H2S | yes | yes |
| X1, X1C, X1E, P2S | yes | no, passive heating only |
| P1S, P1P | no | no |
| A1, A1 mini | no enclosure | no |

Source: the printer profile fields in Bambu Studio. The H2D ABS profile sets a chamber target of
65 C. The X1C ABS profile sets none. The P1, A1 and P2S rows are not checked on hardware by us.

## Material thresholds (chamber)

| Item | Value | Where it comes from |
|---|---|---|
| H2D ABS chamber target | 65 C | Bambu Studio H2D ABS profile |
| Minimum for ABS | about 40 C | estimate, not from any Bambu source, not checked by us |
| Recommended for ABS | 50 to 55 C | estimate, not from any Bambu source, not checked by us |

Do not judge "ready to print ABS" by the set point alone. Compare the measured chamber temperature.

On a passive chamber (no heater), the chamber levels off at about 40 to 50 C with the bed at 100 C, and
warms slowly. Not measured by us. `set_chamber_temp` on those printers only stores the target.

## Measured heat-up: H2D, cold start

Measured on an H2D. Bed 110 C, chamber target 65 C, aux fan 100 percent, exhaust fan 0 percent,
start at 22 C ambient. Nozzle and firmware version were not recorded for these runs.

| Chamber C | Minutes from start |
|---|---|
| 22 | 0.0 |
| 42 | 5.0 |
| 49 | 10.0 |
| 55 | 15.0 |
| 60 | 20.0 |
| 63 | 25.0 |
| 65 | 28.4 |

The chamber stays flat for about 1.3 minutes while the bed heats.

### Fastest heat-up setup

Send these two writes together. The bed is the main heat source. The chamber heater finishes the
last few degrees.

1. `set_chamber_temp(name, temp=65, user_permission=True)`
2. `set_bed_temp(name, temp=110, user_permission=True)`

- Do not set the fans. In heating mode the H2D turns the aux and exhaust fans off by itself and runs its
  circulation fan (measured on firmware 01.03.00.00, see `fans-and-models.md`). The run above also sent
  aux 100 and exhaust 0. What the fans really did during it was not recorded.
- Any exhaust airflow or an open door vents heat and slows the heat-up a lot.

## Heat-up time model

Model: `T(t) = T_target - (T_target - T_start) * exp(-t / tau)`, with `t` in seconds from when the
bed starts its main ramp. Fitted `tau` is 560 s (9.3 min) on the H2D run above.

- The model runs slow near 22 to 42 C and runs long near the target. Above 62 C it over-estimates the
  remaining time by 5 to 7 min. From ambient, use the milestone table instead.
- A fitted `tau` above 700 s or below 400 s means the setup differs. Check the exhaust fan, then the bed.

### Remaining time from a measured chamber temperature

Cold start, target 65 C. Empirical is from the milestone table. Model uses `tau` = 560 s.

| Chamber now | Elapsed (approx.) | Empirical remaining | Model remaining |
|---|---|---|---|
| 25 C | 0.8 min | 27.6 min | 37 min |
| 40 C | 4.5 min | 23.9 min | 33 min |
| 50 C | 10.8 min | 17.6 min | 28 min |
| 60 C | 20.0 min | 8.4 min | 18 min |
| 64 C | 26.7 min | 1.7 min | 3 min |

### Projection steps

1. Read `get_monitoring_series(name, "chamber")` and `get_monitoring_series(name, "bed")`.
2. Find the heat start: the first point where the bed is above 25 C. Drop the first 78 seconds after it.
3. If the chamber is within 3 C of a milestone, read the remaining time from the table.
4. Otherwise fit the model with a starting `tau` of 560 s, and check `tau` against the 400 to 700 s range.

How much to trust it: under 3 min of data, give the milestone answer and say it will sharpen. From 3 to 6 min,
say about 5 min either way. Over 9 min, say about 2 min either way.

## Idle nozzle target resets

When `gcode_state` is `IDLE`, `FINISH` or `FAILED`, the H2D firmware resets a raised nozzle target to
38 C after about 300 seconds.

| gcode_state | Reset seen | Note |
|---|---|---|
| `IDLE` | yes | measured on an H2D, 3 cold-start trials, mean 300.7 s |
| `FINISH`, `FAILED` | expected | same quiet state, not checked by us |
| `PAUSE`, `RUNNING`, `PREPARE` | no | firmware keeps the target; `PAUSE` not checked by us |

- Setting the same target again while the nozzle is already at it does not restart the countdown.
  The countdown starts when the nozzle reaches the target.
- To keep an idle nozzle hot, watch the target about every 10 seconds. When it drops, set it again with
  `set_nozzle_temp`. Each re-set starts a fresh countdown. Do not send a raw `M104` line for this.
