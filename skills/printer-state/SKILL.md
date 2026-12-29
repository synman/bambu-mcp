---
name: printer-state
description: >-
  Read and manage a Bambu Lab printer's live state: job status (idle, running, paused, finished,
  FAILED), stage codes, progress and time left, HMS and print errors (active or historical, how to
  clear them), why a print paused and how to resume, nozzle, bed and chamber temperatures, chamber
  heating and heat-up time, fans, airduct mode, air filtration, idle nozzle cooling, connection
  problems (offline, stale data, access code, MQTT session, reconnect, refresh), firmware,
  temperature history, and discovering, adding or removing printers. Load it for "what is my
  printer doing", "why did it stop", "what is this error", "heat the chamber", "it is stuck
  preparing" or "printer is not connecting".
---

# Printer state, errors, climate and connection

Every per-printer tool takes `name`. Names are user-chosen and case-sensitive, so call
`get_configured_printers` first and never guess. Every write needs `user_permission=True` and the
user's go-ahead.

Sibling skills: `printing` (start a print), `filament` (AMS, drying, nozzles), `print-watch` (health,
detectors, alerts), `camera-and-charts` (snapshots, streams, light), `raw-commands` (G-code, MQTT).

## Which read tool

| Need | Tool |
|---|---|
| State, percent, layer, time left, stage | `get_print_progress` (has `gcode_state`) |
| Job identity: file, plate, `stage_id` | `get_job_info` (no `gcode_state`) |
| Temperatures | `get_temperatures`; `get_climate` adds door, lid and AC mode |
| Fans | `get_fan_speeds` |
| Errors | `get_hms_errors` |
| Everything, airduct and filtration fields | `get_printer_state` |
| What the hardware supports | `get_capabilities` |
| Model, serial, firmware, Wi-Fi | `get_printer_info`, `get_firmware_version`, `get_wifi_signal` |

Values are the last telemetry received, not a fresh read. They go stale **with no error** while the
session is paused or dropped. If a number matters, check the connection first (see Connection).

`get_printer_state` returns a payload over 300 characters as `{"compressed": true, "data": ...}`:
base64 then gzip then JSON.

## Job state (`gcode_state`)

| Value | Meaning | Trap |
|---|---|---|
| `IDLE` | no job | also what a session that has not synced can look like |
| `PREPARE` | pre-print setup | layer 0 here is normal |
| `RUNNING` | printing, or still calibrating and heating | read `stage_name` before calling layer 0 stuck |
| `PAUSE` | held | find the cause before resuming |
| `FINISH` | done | job fields are still there |
| `FAILED` | the **last** job failed or was stopped | the printer is **not** blocked |
| `SLICING`, `INIT` | on-device slicing, starting up | |

- **FAILED after a stop is healthy.** A stopped or failed job stays `FAILED` until the next job
  starts. If `print_error` is 0 and only Historical HMS entries exist, submit the new job. Never
  hold a job back for `FAILED` alone.
- **Empty job fields** (no name, 0 percent, `stage_id` 0) usually mean this session has no status
  report yet, for example just after a restart. They do not prove the printer has never printed.
- **Disagreeing sources.** Another app that just restarted can show `IDLE` mid-print until its first
  full report. A monitoring restart cannot stop a print: the printer runs the job itself.
- **Prepare time and layer 0.** Heating, bed leveling, flow calibration and nozzle cleaning all run
  before layer 1, so `current_layer` 0 for several minutes is expected (stage names say which step).
- **Time.** `elapsed_minutes` and `remaining_minutes` are in minutes. `remaining_minutes` is the
  printer's own estimate. `elapsed_minutes` is computed by the server from when PREPARE or RUNNING
  was first seen, and updates only while `RUNNING` when the remaining value changes, so it includes
  preparation and pauses and can lag. It is not print-head time.

## Stages

`stage_name` is already decoded. Common: 1 Auto bed leveling, 2 Heatbed preheating, 4 Changing
filament, 7 Heating hotend, 13 Homing toolhead, 14 Cleaning nozzle tip, 19 Calibrating flow,
100 Printing, 255 Completed. 0 and -1 are blank. The full table, including pause stages, is in
[references/stage-codes.md](references/stage-codes.md); read it when you only have a number.

## Errors: HMS and `print_error`

`get_hms_errors` returns `{"hms_errors": [...], "print_error": int}`. Each entry has `code`, `msg`,
`module`, `severity`, `is_critical`, `type`, `url`. To look an error up, give the user `msg` and
`url`; do not invent a meaning when `msg` says "Unknown HMS Error". HMS `0C00-0100-0002-001B` (no Bambu text) and firmware updates or downgrades are in [references/firmware-notes.md](references/firmware-notes.md); read it before an update.

| `type` | Source | Note |
|---|---|---|
| `device_error` | `print_error` is non-zero | listed first; carries `actions`, the prompt's buttons |
| `device_hms` | the printer's HMS list | code `HMS_XXXX-XXXX-XXXX-XXXX` |
| `command_error` | the printer refused a command | stays until that command is sent again or accepted |

**Active or historical** is decided by this server, by position: with a `device_error` present,
only the **first** `device_hms` stays active; every later one, or all of them when `print_error`
is 0, reads `severity: "Historical"`, `is_critical: false`. Act on entries that are not Historical.
It is not proof the hardware is healthy: the printer never reports "cleared".

The module is the first byte of the code (03 mainboard, 05 and 12 AMS, 07 toolhead, 0B camera,
10 HMS). The second byte sets severity (00 Fatal, 01 Error, 02 Warning, other Info).

**Cancel code:** `print_error` 50348044 (`HMS_0300-400C`, "task was canceled") follows a stop. It
decodes as Fatal but is harmless and normally clears itself in seconds. If it lingers, clear it.

**Clearing:** `clear_print_error(name, print_error=<value>)`. It sends both the clear and the
"dialog acknowledged" command; without the second the printer keeps re-raising the error. Do not
hand-build the clear with `send_mqtt_command`. Clearing does not fix the cause and does not resume.

## Pause, resume and stop

`pause_print` is reversible. `stop_print` is not. `skip_objects` drops single parts and keeps the
rest printing. For a pause, read `stage_id` (from `get_job_info`) and `get_hms_errors` together.

| Stage | Cause | Recovery |
|---|---|---|
| 16 | user pause | `resume_print` |
| 5 | pause written into the G-code (M400) | do the manual step, `resume_print` |
| 6 | filament ran out | fix spool, `send_ams_control_command(cmd="RESUME")` |
| 4 | filament change stuck | `send_ams_control_command(cmd="RESUME")` |
| 26 | AMS lost | probably the AMS `RESUME` too (inferred, not observed) |
| 17 | front cover came off | refit, `resume_print` |
| 20, 21 | nozzle or bed temperature fault | fix the cause, `resume_print` |

- `RESUME` through the AMS unblocks the feed **and** resumes the job. Do not also call
  `resume_print`.
- When the `device_error` entry has `actions`, follow them: `resume`, `done`, `abort` go to
  `send_ams_control_command` (`resume` with `resume_print=False`), `clean_print_error` goes to
  `clear_print_error`; `assistant` and `close` cannot be sent from here.
- **AMS fault while paused:** `get_hms_errors`, then `clear_print_error` with the code, then restore
  any bed or chamber target that dropped to 0 and let it recover, then AMS `RESUME`.
- An A1 can keep a stale stage 4 while paused, so also read `print_error`.

## Temperatures and heating

Nozzle list: a single-nozzle printer has one entry with `id` -1. A two-nozzle H2D has `id` 0
(**right**) and 1 (**left**).

| Tool | Notes |
|---|---|
| `set_nozzle_temp(temp, extruder=0)` | 0 right or only, 1 left. -1 lets the printer pick (not proven to heat both); to heat both call twice |
| `set_bed_temp(temp)` | 0 turns it off |
| `set_chamber_temp(temp)` | see below |

Targets are truncated to integers. These tools enforce no upper limit and have no active-print
check, so take the value from the filament's range (`get_spool_info`) and do not change targets on
a running print without saying what it will affect. Success means "sent": read the target back.

**Chamber.** With `has_chamber_temp` (H2D, for example) `set_chamber_temp` sends the target and
switches the airduct: below 40 to cooling mode (no heating), 40 and above to heating mode. Without
it (A1, P1S) nothing is sent; the number is only stored for external tools.

**Idle nozzle cooling (H2D).** In `IDLE` (and likely `FINISH`, `FAILED`) the firmware silently drops
a raised nozzle target to 38 C about 300 s after the nozzle reaches temperature. Re-sending the
same target while hot does **not** restart that timer. To hold heat, read the target about every
10 s and send it again once it has dropped. A pause or a running job is not affected (inferred for
pause). Other models are not measured.

**Heat-up time (H2D chamber).** One measured cold start, 22 to 65 C, bed at 110 C, exhaust closed:

| Chamber C | 22 | 42 | 49 | 55 | 60 | 63 | 65 |
|---|---|---|---|---|---|---|---|
| Minutes from start | 0 | 5 | 10 | 15 | 20 | 25 | 28.4 |

Plan on about half an hour; subtract the elapsed column for time left. A cooler bed, open exhaust
or open door makes it slower. In heating mode the printer runs its own fans, so do not set them. The heat-up milestones, ETA steps and idle nozzle timeout are in [references/chamber-heat.md](references/chamber-heat.md); read it before you promise a time.

Homing (`G28`) on an H2D takes about 47 s; `gcode_state` stays `IDLE` throughout. The measured homing and tool-change times are in [references/h2d-timings.md](references/h2d-timings.md); read it before you pick a wait.

## Fans, airduct and filtration

`set_fan_speed(name, fan, speed_percent)`, `fan` one of `part_cooling`, `aux`, `exhaust`,
`enhanced_cooling`, 0 to 100. The slicer's G-code can override it during a print.
`get_fan_speeds` also reports `heatbreak_pct` and `circulation_pct` (not settable).

- All fields are reported for every model; a fan the printer lacks reads 0. Which model has which
  fan is in [references/fans-and-models.md](references/fans-and-models.md); read it before telling a
  user a fan is broken.
- On H2 printers, **heating mode stops aux and exhaust** and runs the circulation fan. Zeros there
  are correct.
- `enhanced_cooling_pct` is only the last value this server session commanded, not a measurement.

**Airduct mode** (`get_printer_state`, `climate`): `airduct_mode` 0 cooling, 1 heating, -1 none.
Use it when `get_climate` says `air_conditioning_mode: "NOT_SUPPORTED"`: that tool reports cooling
mode that way too.

**Filtration:** `climate.air_filtration_on` is the cooling-mode "Use cooling filter" switch
(`airduct_sub_mode` 1). It means something only when `get_capabilities` shows
`has_cooling_filter`. No dedicated tool switches it; the printer's own screen does. Which fans it
moves is undocumented, so do not promise an effect. A raw `set_airduct` command also carries the
mode and would pull a heating printer into cooling (see `raw-commands`).

## Connection and sessions

The server holds one MQTT session per printer. Diagnose in this order:

1. `get_printer_connection_status`: `configured`, `session_active`, `connected`, `service_state`,
   `recent_update`. The `connected` flag from `get_configured_printers` only means a session object
   exists, so do not trust it.
2. Act on the state:

| Seen | Meaning | Do |
|---|---|---|
| `CONNECTED`, `recent_update` true | healthy | nothing |
| `CONNECTED`, `recent_update` false | no report for 30 s, re-announce asked | wait a little, then `force_state_refresh`; if still stale, `start_printer` |
| `CONNECTED` but values frozen | stale session | `start_printer` (a refresh may not fix it) |
| `PAUSED` | telemetry paused | `resume_mqtt_session` |
| `DISCONNECTED` | dropped | the client retries itself; recheck |
| `QUIT` | first connect failed or session ended; no automatic retry | fix the cause, `start_printer` |
| no session | disconnected or failed to start | `start_printer` |

- **Wrong access code** usually shows as a session that does not stay connected, not as an error.
  Re-read it on the printer's LAN settings screen and use `update_printer_credentials`.
- **Printer pings but will not connect:** its MQTT service can hang (seen on an A1, sometimes with
  file-transfer TLS errors too). After checking power, IP and code, ask the user to power-cycle it,
  making sure no print is running. It can recur within minutes.
- `start_printer` reports success even for an unreachable host. Recheck the status.
- `trigger_printer_refresh` and `force_state_refresh` are the same request, send only while
  `CONNECTED`, and report success either way.
- `disconnect_printer` also stops the camera stream and is **remembered across server restarts**.
  `pause_mqtt_session` only stops telemetry. `remove_printer` deletes credentials for good.
- `dump_log` shows the server log. `truncate_log` destroys it.

## Discover and register

1. `discover_printers` (blocks for the timeout, default 15 s). `count: 0` does not prove there are
   none: a busy discovery port gives the same result, and a server on another network or in a
   container may not hear the announcements (inferred). Do not run two scans at once.
2. Ask the user for the access code (it is never announced) and a name.
3. `add_printer(name, ip, serial, access_code)`. It **overwrites** an existing name. To change one
   field use `update_printer_credentials`.
4. Confirm with `get_printer_connection_status`. History, charts and the job health monitor start
   with the printer's first update.

`rename_printer` renames the device itself, not the name this server uses.

## Firmware and capabilities

`firmware_version` is `""` until the printer replies; `ams_firmware_version` also stays `""` without
an AMS. The model comes from the serial prefix. Capability flags fill in from telemetry, so a False
right after connecting can mean "not reported yet".

## History

`get_monitoring_history` gives min, max, average and last for temperatures and fans over a rolling
60 minutes; `get_monitoring_series(name, field)` gives one series (`tool`, `tool_1`, `bed`,
`chamber`, `part_fan`, `aux_fan`, `exhaust_fan`, `heatbreak_fan`, plus a `_target` series for each
of the four temperatures). Samples arrive with printer messages, so spacing varies. History is in
memory and lost on server restart. A small `FAILED` time in `gcode_state_durations` can be the
previous job's end, not a failure of this one.

## Refusals and errors

A tool that fails returns `{"error": "<reason>"}`. Many write tools answer a success with plain text, so check for `error` first.
`user_permission must be True`: nothing was sent, so ask, then repeat. `not connected`: check the
name, then `start_printer`. `is not configured`: wrong name, or `add_printer` first.
