---
name: filament
description: Filament, AMS and nozzle work on Bambu Lab printers. Use for what is loaded; AMS units, slots, tray ids, external spool holders and which nozzle each feeds; AMS models (AMS 2 Pro, AMS HT, AMS Lite); setting a slot's or external spool's material, colour or temperatures; RFID rescan; load or unload and why the printer refuses; drying filament (limits, cannot start, stop); AMS settings; K value, pressure advance, flow dynamics, saved profiles, cali_idx, K reading 0 or empty; nozzle diameter, type, flow type, telling the printer after a nozzle swap, switching the active nozzle on H2D.
---

# Filament, AMS and nozzles

Every write needs `user_permission=True` and the user's go-ahead for that action.

Read before writing, and read again after: a write's success string usually means only that the command was published.

## Which tool

| Need | Tool |
|---|---|
| Units, humidity, temperature, dryer state, which nozzle each feeds | `get_ams_units` (`get_ams_status` returns the same payload) |
| What filament is in each slot, K, the active spool | `get_spool_info` |
| External holder(s) only | `get_external_spool` |
| Material codes, temperatures, drying presets | `get_filament_catalog` |
| Set or clear a slot's filament | `set_ams_filament_setting` |
| Re-read an RFID tag | `calibrate_ams_remaining` |
| Load / unload | `load_filament` / `unload_filament` |
| Answer a load prompt, abort a load | `send_ams_control_command` |
| Dry / stop drying | `start_ams_dryer` / `stop_ams_dryer` |
| RFID-scan and remaining-estimate settings | `set_ams_user_setting` |
| Saved K profiles / switch one | `get_extrusion_calibrations` / `select_extrusion_calibration` |
| Nozzle hardware | `get_nozzle_info`, `set_nozzle_config`, `refresh_nozzles`, `swap_tool` |

Starting a print and its AMS mapping: skill `printing`. HMS errors and pause recovery: `printer-state`. Flow ratio and max flow: `flow-tile-judge`.

## AMS models

`model` in `get_ams_units`. The number is bpm's `AMSModel` value.

| model | Value | Slots | Dryer °C | Serial prefix |
|---|---|---|---|---|
| `UNKNOWN` | 0 | unknown | none | - |
| `AMS_1` | 1 | 4 | none | 006 |
| `AMS_LITE` | 2 | 4 | none | 03C |
| `AMS_2_PRO` | 3 | 4 | 45-65 | 19C |
| `AMS_HT` | 4 | 1 | 45-85 | 19F |

`UNKNOWN` means the unit has not reported yet. Wait and read again.

## Numbering (the main source of wrong-slot mistakes)

Four different numbers exist. Do not swap them.

| Number | What it is | Used by |
|---|---|---|
| `unit_id` | 0-based position in the `units` list | the AMS write tools |
| `ams_id` | firmware id: 0-3 for 4-slot units, 128 and up for AMS HT | reported; HTTP routes |
| `tray_id` | absolute tray number (table below) | `select_extrusion_calibration`, print mapping |
| spool `id` | bpm's list id from `get_spool_info` | reading only |

- A tool given `unit_id` tries it as a position first, then as a raw `ams_id`. Read `get_ams_units` each session; never assume the order.
- `chip_id` is the unit's serial string, not a number to compute with.

| Tray | `tray_id` | spool `id` |
|---|---|---|
| 4-slot unit | `ams_id * 4 + slot` (unit 0 slot 2 = 2, unit 1 slot 0 = 4) | same |
| AMS HT | `ams_id + slot` (128, a second unit 129) | 16, a second unit 17 |
| External holder, only one or LEFT | 254 | 254 |
| External holder, RIGHT (two-nozzle) | 255 | 255 |

Trap: an AMS HT spool shows `id` 16 but its `tray_id` is 128. The `id` is `ams_id - 128 + 16`; never send it as a tray.

### Which nozzle a unit feeds

- Two-nozzle printers: extruder 0 is RIGHT, extruder 1 is LEFT. Read each unit's `assigned_to_extruder` (`RIGHT_EXTRUDER` / `LEFT_EXTRUDER`). A common H2D setup is AMS 2 Pro to the right and AMS HT to the left, but it depends on how the units are plumbed.
- Single-nozzle printers: the field stays `SINGLE_EXTRUDER`.

## Reading what is loaded

1. `get_ams_units`: `tray_exists` gives one presence flag per slot. `humidity_index` runs 1 (wet) to 5 (dry), so HIGHER IS DRIER; only 1-2 is a problem; 0 is no reading.
2. `get_spool_info`: type, colour, `tray_info_idx` (catalog material code), `cali_idx`, `k`, temperatures. Empty `type` means no filament there, so list length is not spool count. `color` is either a CSS name or `#RRGGBBAA`. `remaining_percent` -1 means no reading (always so for a real external spool and for an AMS Lite slot). `name` is filled for recognized Bambu tags; identify a spool by colour plus `tray_info_idx`.
3. `get_nozzle_info`: `tray_state` (`UNLOADED` 0, `LOADED` 1, `LOADING` 2, `UNLOADING` 3) per extruder. It is derived, not a sensor in the hotend; on a single-nozzle printer a print from the external spool reads `UNLOADED`.
4. `get_external_spool`: `loaded: true` only means an entry exists. Check each entry's `type`.

`active_tray_id` in `get_nozzle_info` differs by printer: single-nozzle gives the absolute tray (an AMS HT: 128 and up); two-nozzle gives the slot inside the unit the nozzle draws from (AMS HT reads 0). 254/255 are holders, -1 is none.

## Setting a slot's filament

1. `get_filament_catalog(search="PLA Basic")` or `filament_type="ABS"` for the code and temperature range. Large replies (over 300 characters) come back `compressed: true`: base64-decode `data`, then gunzip.
2. `set_ams_filament_setting(name, unit_id, slot_id, filament_id, filament_name, filament_type, color, nozzle_temp_min, nozzle_temp_max, user_permission=True)`.
3. `get_spool_info` to confirm.

- Send every field every time. Omitted text goes out empty, omitted temperatures as -1, and an omitted `color` becomes opaque white.
- `color`: a CSS name or `RRGGBB` without `#`.
- `filament_id="no_filament"` clears the slot; other fields are ignored.
- AMS HT: the command reaches the printer as `ams_id` 128, `slot_id` 0, `tray_id` 0, the form Bambu Studio sends. Not tried on a printer; check the result.
- External spool: the tool has no holder option. From its arithmetic, a `unit_id` whose `ams_id` is 0 with `slot_id=254` (or 255 for the right holder) produces that tray id. Inference from code, not a documented use; needs that unit to exist. Verify with `get_external_spool`: a printer can echo success and not apply a holder change (seen on an A1).

## RFID rescan and AMS settings

- `calibrate_ams_remaining(name, unit_id, slot_id)` asks for a tag re-read. Only tagged Bambu spools carry data. Results arrive later; read `get_spool_info`.
- `set_ams_user_setting(name, setting, value)`: `calibrate_remain_flag` (estimate remaining filament), `startup_read_option` (scan at power-on), `tray_read_option` (scan on insert). One command carries all three, the other two from the last telemetry, which is False until a status report arrives. Do not call it right after connecting.

## Load and unload

- `load_filament(name, unit_id, slot_id)`. Holder: `slot_id` 254 or 255 with any valid `unit_id` (so the printer needs a connected AMS unit for this tool).
- `unload_filament(name)` picks the unit or holder of the active tray, else unit 0. Pass `unit_id` to choose.
- Both are blocked in `RUNNING` and `PREPARE`, and wait 5 s for a refusal. No refusal is not proof: follow with `get_nozzle_info` / `get_spool_info`.

| Result | Meaning, what to do |
|---|---|
| `error` says the printer is currently RUNNING or PREPARE | Wait, pause or cancel; a pause is a `printer-state` topic |
| refused, "The AMS is drying" (`HMS_0500-C04F`) | `stop_ams_dryer`, or wait. Check `dryer.state` before loading |
| refused, other text | Act on the printer's reason; it also sits in `get_hms_errors` as a `command_error` until resent or accepted, so it can outlive its cause |
| external load then waits, "feed filament into the PTFE tube" | Normal. The user pushes filament in, then `send_ams_control_command(cmd="RESUME", resume_print=False)` |

Prompt buttons are listed in the `device_error` entry's `actions` from `get_hms_errors`:

| `cmd` | Effect |
|---|---|
| `PAUSE` | pause the AMS feed |
| `RESUME` | continue or retry; also resumes the print unless `resume_print=False` |
| `RESET` | reset the AMS |
| `DONE` | "filament extruded, continue" |
| `ABORT` | cancel the load or unload |

This tool has no active-print guard. Do not call `resume_print` after a `RESUME` that resumed the job.

Unverified: AMS HT load while idle, AMS HT unload, loading from a unit other than the first.

## Drying

Only `AMS_2_PRO` and `AMS_HT` can dry. See [references/drying.md](references/drying.md) for per-material temperature and hours, refusal codes and dryer states; read it before choosing values.
TPU (flexible filament): which nozzle takes which hardness, hand feed, drying, starting flow and the stringing and blob checks are in [references/tpu.md](references/tpu.md); read it before any TPU print.

1. `get_ams_units`: check `dryer` is not null and `dryer.refusal_message` is `""`.
2. Pick values from the catalog (`drying_temp_idle`, `drying_hours_idle`; `_print` variants while printing). Stored preferences: `get_user_pref(name, "ams0:target_temp")`, also `duration_hours`, `rotate_tray`. Defaults 55 °C, 4 h.
3. `start_ams_dryer(name, unit_id, target_temp, duration_hours, rotate_tray)`. `duration_hours` is HOURS, 1-999 (the slicer's screen stops at 24; firmware does not). `dryer.remaining_minutes` is minutes.
4. It waits up to 10 s for `DRYING`.

The tool checks the unit's limits, not the filament's: a temperature above the material's heat distortion temperature can deform the spool's filament. With mixed materials, use the most sensitive one.

| Reply | Meaning |
|---|---|
| `Nothing was sent` | no dryer, not reported yet, out of range, or the printer's stated reason |
| `refused the AMS dryer start ... (HMS code)` | printer's reply; fix the reason, retry |
| `did not reach DRYING within 10s` | command WAS sent; read `get_ams_units` before retrying |
| `already DRYING before the command` | cannot confirm new values; check `temp_target` and `remaining_minutes` |

- Filament past the AMS outlet blocks a START (`HMS_0500-C04B`): unload first. A running dry is not stopped by it.
- AMS 2 Pro, target below the current temperature: in the hold phase `temp_actual` reads exactly the target. The true temperature shows again after stopping. AMS HT does not do this (observed on an H2D).
- Stop: `stop_ams_dryer(name, unit_id)`; confirm `dryer.state`.

## K value and saved flow profiles

K (pressure advance, "flow dynamics") is not the flow ratio. The flow ratio is a slicer preset value.

- Each tray has `cali_idx`: the row of the printer's saved table it uses. -1 is the default profile, and then `k` is null: no reading, never zero. On an H2D the tray report carries no K, only `cali_idx`; a 0.0 shown by some client is a placeholder, not a measurement.
- `get_extrusion_calibrations(name)`: read-only, safe during a print. `calibrations` rows: `cali_idx`, `extruder_id` (0 right, 1 left), `filament_id`, `k_value` (string), `name`, `nozzle_diameter`, `nozzle_id`. `trays`: which row each loaded tray uses. It errors rather than returning empty when the session is down, nozzle size is unknown or no reply comes in 5 s. An empty list means nothing is saved.
- `select_extrusion_calibration(name, tray_id, cali_idx)`: choose a row matching the tray's material, extruder and nozzle diameter. Uses `tray_id`, not spool `id`. No active-print guard: call only when idle. Then confirm with `get_extrusion_calibrations`. For AMS HT the command carries `ams_id` 128, `slot_id` 0 and `tray_id` 128, as Bambu Studio sends it; not tried on a printer.

Vendor guidance for the H2D (not enforced here): a saved manual K is used only when the print's flow dynamics calibration option is Off. Auto is unreliable with damp filament, a worn or partly clogged nozzle, TPU, third-party hotends or a 0.2 mm nozzle. Recalibrate after changing filament brand, nozzle, temperature or max volumetric speed.
Auto versus manual K, the reply shape of the table and the flow dynamics option are in [references/k-value.md](references/k-value.md); read it before you change K.

## Nozzles

`get_nozzle_info` gives per extruder `diameter_mm`, `nozzle_type`, `flow_type`. `extruder_id` -1 means single-nozzle. 0.0 / `UNKNOWN` means nothing reported.

| Field | Accepted by `set_nozzle_config` |
|---|---|
| `diameter` | 0.2, 0.4, 0.6, 0.8 (never pass 0: it is sent) |
| `nozzle_type` | `stainless_steel`, `hardened_steel`, `tungsten_carbide`, `brass`, `e3d` |
| `flow_type` | `standard`, `high_flow`, `tpu_high_flow` |

- `brass` and `e3d`: single-nozzle printers only. On two-nozzle printers the call fails AFTER it has already switched the active nozzle.
- `flow_type` has no effect on single-nozzle printers.
- `extruder`: 0 right (default), 1 left, -1 both. Not range-checked. Never pass back the reported -1 from a single-nozzle printer as "this nozzle"; there it means both.
- Use hardened steel or harder for abrasive (carbon or glass fibre, glow) filament.

After a physical nozzle swap:
1. `refresh_nozzles` (asks the printer to report; whether it re-detects hardware is not established).
2. `get_nozzle_info`.
3. If wrong, `set_nozzle_config`, then read again.

`set_nozzle_config` can change the active nozzle as a side effect. `swap_tool(name, extruder_id)` selects one; with no id it toggles from the cached value, so pass 0 or 1. It does not check the printer has two nozzles. `set_nozzle_config` and `swap_tool` are blocked in `RUNNING` and `PREPARE`; a mid-print swap on an H2D drives the idle nozzle into the part. After a swap on an H2D allow about 15 s before reading position or taking a snapshot (measured: right to left about 7 s, left to right about 11 s).
