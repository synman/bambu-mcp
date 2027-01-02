# Telemetry history: fields and traps

## Fields for get_monitoring_series

Telemetry (rolling 60 minutes, one point per printer state update, so spacing and count vary):

| Field | Meaning |
|---|---|
| `tool`, `tool_target` | first nozzle, actual and target, degrees C |
| `tool_1`, `tool_1_target` | second nozzle (empty on a single-nozzle printer) |
| `bed`, `bed_target` | bed |
| `chamber`, `chamber_target` | chamber |
| `part_fan`, `aux_fan`, `exhaust_fan`, `heatbreak_fan` | percent |

Failure watch (one point per judged picture, from the print's failure watch, at most its 360 newest records):

| Field | Meaning |
|---|---|
| `frame_score` | the sum of the detector's confidences on the bed in one picture. Not a percent. |
| `lift` | how far the last pictures are above this camera's normal. Not a percent. |
| `remaining_min` | minutes left in the print |

Names are exact and case-sensitive. A wrong one returns an error that lists the valid fields.

## Reply shapes

| URL from | JSON |
|---|---|
| `get_monitoring_series` | `{"field", "series": {"name", "data": [{"t", "v"}]}}` |
| `get_monitoring_history` | `{"summary", "gcode_state_durations"}`, plus `health` when there are records |
| `get_monitoring_history(raw=True)` | `{"collections", "gcode_state_durations", "events"}`, plus `health` |
| `get_monitoring_data` | `{"collections", "gcode_state_durations", "events"}` |

`t` is epoch seconds. `events` marks target changes only (for example a new bed target), not state or fan changes.
In `health`, each failure-watch field has `min`, `max`, `avg`, `last` and `count`. Null points are not counted.

## Traps

- A reading the server could not get is stored as 0.0. A dip to zero is often missing data, not a cold nozzle.
- `tool` is the first nozzle, not "the active one". On an H2D, `tool` is the right nozzle and `tool_1` the left.
- A paused or dropped MQTT session still returns a URL, and the data stays frozen with no error. Check
  `get_printer_connection_status` when freshness matters.
- History is in memory: it is empty after a server restart. It starts with a printer's first update, so for one
  just added `open_charts` says `not_connected` until it answers.
- `gcode_state_durations` is seconds per state for the current job, idle time included. It resets only on a new job
  name, so a `FAILED` entry can be left over from an earlier run. Read the current state instead.
- No failure-watch points while the printer is idle, paused, or in a preparation or maintenance stage (leveling,
  heating, filament change, calibration, pause). The first one comes after the watch has judged a picture.
- A tick that judged nothing is a gap in the reading, never a zero. The statistics leave it out.
- On the dashboard, **Failure drivers** with no shape says the state and the reason in words. A shape from an earlier
  job is captioned `past:`. Do not read it as the print's current state.
