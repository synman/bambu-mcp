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

Health (from the print monitor, at most the 60 newest analysis records, not limited by the 60 minutes):
`success_pct`, `confidence`, `hot_pct`, `strand_score`, `diff_score`, `remaining_min`.

Names are exact and case-sensitive. A wrong one returns `invalid_field` with the valid list.

## Reply shapes

| URL from | JSON |
|---|---|
| `get_monitoring_series` | `{"field", "series": {"name", "data": [{"t", "v"}]}}` |
| `get_monitoring_history` | `{"summary", "gcode_state_durations"}`, plus `health` when there are records |
| `get_monitoring_history(raw=True)` | `{"collections", "gcode_state_durations", "events"}`, plus `health` |
| `get_monitoring_data` | `{"collections", "gcode_state_durations", "events"}` |

`t` is epoch seconds. `events` marks target changes only (for example a new bed target), not state or fan changes.

## Traps

- A reading the server could not get is stored as 0.0. A dip to zero is often missing data, not a cold nozzle.
- `tool` is the first nozzle, not "the active one". On an H2D, `tool` is the right nozzle and `tool_1` the left.
- A paused or dropped MQTT session still returns a URL, and the data stays frozen with no error. Check
  `get_printer_connection_status` when freshness matters.
- History is in memory: it is empty after a server restart. It starts with a printer's first update, so for one
  just added `open_charts` says `not_connected` until it answers.
- `gcode_state_durations` is seconds per state for the current job, idle time included. It resets only on a new job
  name, so a `FAILED` entry can be left over from an earlier run. Read the current state instead.
- No health records while idle or during preparation stages (leveling, heating, filament change, calibration, pause).
  The first one comes soon after printing starts, then about every 60 s.
- On the dashboard, a failure radar with every factor at 0.5 is a placeholder, not a measurement. The camera
  calibration panel is a fixed H2D drawing, not data about this printer.
