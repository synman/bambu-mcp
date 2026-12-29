---
name: raw-commands
description: Raw G-code and raw MQTT on Bambu Lab printers, plus the protocol facts behind them. Load before calling send_gcode or send_mqtt_command, or when asked to "send gcode", "home the printer", "move the toolhead", "send an MQTT command", "push all", "why was my command blocked", "did the command work", or to explain the protocol. Covers which dedicated tool to try first, what the two raw tools refuse and what they do NOT screen, how to check a result, MQTT topics and message shapes, project_file fields, M1002 stage codes, T0/T1 on two-nozzle printers, enums (gcode_state, models, serial prefixes, plate types), stat and home_flag bitfields, SSDP discovery, ports, and the port 6000 LAN file tunnel, internal eMMC storage and FTPS.
---

# Raw commands and protocol facts

Raw commands are the last resort: they skip the validation, model handling and read-back logic the dedicated
tools have. Every write needs `user_permission=True` and the user's go-ahead for that exact command.

## Use the dedicated tool first

| Need | Tool |
|---|---|
| Pause, resume, stop | `pause_print`, `resume_print`, `stop_print` |
| Dismiss an error dialog | `clear_print_error` |
| Skip a failed object | `skip_objects` |
| Print speed | `set_print_speed` |
| Nozzle, bed, chamber temperature | `set_nozzle_temp`, `set_bed_temp`, `set_chamber_temp` (also picks the air duct mode) |
| Fans | `set_fan_speed` |
| Light | `set_chamber_light` (all light nodes, or one with `node=`) |
| Change the active extruder | `swap_tool` |
| Declare the installed nozzle | `set_nozzle_config`; re-read with `refresh_nozzles` |
| Load, unload, AMS control, drying, AMS options | `load_filament`, `unload_filament`, `send_ams_control_command`, `start_ams_dryer`, `stop_ams_dryer`, `set_ams_user_setting` |
| Spool identity, calibration profile, RFID re-scan | `set_ams_filament_setting`, `select_extrusion_calibration`, `calibrate_ams_remaining` |
| Print options and detectors | `set_print_option`, `set_print_options`, `set_spaghetti_detection`, `set_air_printing_detection`, `set_nozzle_clumping_detection`, `set_purge_chute_detection`, `set_first_layer_inspection`, `set_buildplate_marker_detection` |
| Start a print | `print_file` (never a hand-built `project_file`) |
| Refresh stale state (push-all) | `force_state_refresh` or `trigger_printer_refresh` |
| Rename the printer | `rename_printer` |
| Files on the USB stick or SD card | `list_sdcard_files`, `upload_file`, `download_file`, `delete_file` |

For details use the sibling skills: `printing`, `printer-state`, `filament`, `camera-and-charts`.

## When raw is justified

| Case | Tool |
|---|---|
| Home (`G28`) or a manual jog (`G91`, `G0 X10`, `G90`) on an idle printer: no dedicated tool exists | `send_gcode` |
| Another well-understood G-code with no tool in the table above | `send_gcode` |
| A documented MQTT command with no tool | `send_mqtt_command` |

A dedicated tool that fails is not a reason to go raw. Find out why it failed first.

## What the two tools refuse

| Refusal | `send_gcode` | `send_mqtt_command` |
|---|---|---|
| `user_permission` not True | yes | yes |
| No session under that printer name | yes | yes |
| Invalid JSON | n/a | yes |
| Active print (`gcode_state` `RUNNING` or `PREPARE`) | yes | **no** |
| Dangerous code or command | **no** | **no** |
| Second confirmation | **no** | **no** |

- **Nothing screens the content.** The server has no list of dangerous codes and asks for no second
  confirmation, even if another description says so. You are the only check.
- Never send firmware update commands (any `upgrade` message, or the G-code that flashes firmware, `M997`) or a
  factory reset (`M502`) unless the user's own words name that action in this turn. There is no dedicated tool
  for either, and this skill gives no recipe.
- The active-print block reads cached telemetry. It lets the command through when the state is empty (before the
  first report) or stale (session paused or dropped), and in every other state **including `PAUSE`**. Before a
  move in `PAUSE`, remember the toolhead is over an unfinished part.
- Never use `send_mqtt_command` to get around the block (`gcode_line` or `select_extruder` mid-print). Firmware
  does not reject injected G-code or tool swaps, and a swap mid-print drives a nozzle into the part.

`send_gcode` answers a success with text (`G-code sent to '<name>'.`) and any failure with `{"error": "<reason>"}`, a block
during a print included. Separate lines with newlines. `send_mqtt_command` returns a dict (`success`, `command`, or `error`).

## Check the result

**Success means handed to the MQTT client, nothing more.** The publish result is not checked and no tool waits
for the printer's reply. Messages go at QoS 0, so one sent while the link is down is normally lost rather than
queued. Do not resend blindly: a relative move sent twice moves twice.

1. Before: `get_session_status` shows `connected: true`. Read the value you expect to change.
2. Send one command.
3. After a few seconds, read it back. If it did not change, `force_state_refresh`, then read again.

| Changed | Read with |
|---|---|
| Temperatures | `get_temperatures` |
| Fans | `get_fan_speeds` (the enhanced cooling fan reports no run state, only the commanded value) |
| Light | `get_chamber_light` (first light node only) |
| Pause, resume, stop | `get_print_progress` (`gcode_state`) |
| Stage | `get_job_info` (`stage_id`, `stage_name`) |
| Speed, options, active tool, door, lid | `get_printer_state`, `get_climate` |
| Errors raised | `get_hms_errors` |
| A started job | `get_job_info` (`project_file_command` is the printer's echo) |

Homing and jogs have no read-back: no tool reports toolhead position. Ask the user or look with `get_snapshot`.
Command echoes are not in `dump_log` at the server's default log level, even refused ones.

To check that G-code is reaching an **idle** printer with no motion or heat, send `M1002 gcode_claim_action : 99`
and read `stage_id` 99 from `get_job_info`, then send `M1002 gcode_claim_action : 0` to clear it. Both are writes.

## Traps

- **Temperature and fan G-code**: use the tools. They handle the nozzle index and the fan numbers.
- **Two nozzles (H2D):** `T0` and extruder 0 are the **RIGHT** nozzle, `T1` and extruder 1 the **LEFT**. This is
  the reverse of the usual habit. Change tools with `swap_tool`, not a raw `T` code.
- **External spool and AMS ids** in raw payloads are easy to get wrong (AMS HT is `128 + slot`). See `filament`.
- **A raw `project_file`** must match model-specific URL forms and value types. Use `print_file`.
- **The lights are MQTT, not G-code** (`ledctrl`).
- **A command the printer ignores looks identical to one that worked.** Always read back.

## Reference files

| Read | When |
|---|---|
| [references/protocol.md](references/protocol.md) | writing or decoding MQTT: ports, topics, message shapes, command names, `project_file`, bitfields, SSDP |
| [references/codes-and-enums.md](references/codes-and-enums.md) | decoding a stage code, state, model, serial prefix, tool, plate type or M1002 line |
| [references/file-tunnel.md](references/file-tunnel.md) | files on port 6000 versus FTPS, internal eMMC storage, storage capability bits, the A1/P1 camera protocol |
| [references/start-gcode-mods.md](references/start-gcode-mods.md) | changing a start G-code, the enhanced fan line, a marker line to watch a print over MQTT, or the M1002 stage codes |
