# Drying reference

Read this before choosing a temperature or duration, or when a dry will not start.

## Per-material presets

Values come from the catalog `get_filament_catalog` serves; look up the exact profile there, this is the family view. Cells are temperature °C / hours. "Limit" is the filament's heat distortion temperature. An empty or unknown tray: the slicer falls back to PLA Basic.

| Material | Code | AMS 2 Pro idle | AMS 2 Pro printing | AMS HT idle | AMS HT printing | Limit °C |
|---|---|---|---|---|---|---|
| PLA | GFA00 | 45 / 12 | 45 / 12 | 45 / 12 | 45 / 12 | 45 |
| Support for PLA | GFS02 | 60 / 12 | 50 / 12 | 60 / 12 | 50 / 12 | 50 |
| PETG | GFG00 | 65 / 12 | 55 / 12 | 65 / 12 | 55 / 12 | 75 |
| PCTG | GFG97 | 65 / 12 | 55 / 12 | 65 / 12 | 55 / 12 | 75 |
| ABS | GFB00 | 65 / 12 | 65 / 12 | 80 / 8 | 75 / 8 | 90 |
| ASA | GFB01 | 65 / 12 | 65 / 12 | 80 / 8 | 80 / 8 | 100 |
| PC | GFC00 | 65 / 12 | 65 / 12 | 80 / 8 | 80 / 8 | 105 |
| PA / PAHT-CF | GFN04 | 65 / 12 | 65 / 12 | 85 / 12 | 85 / 12 | 165 |
| PET-CF | GFT01 | 65 / 12 | 65 / 12 | 80 / 12 | 80 / 12 | 165 |
| PPS-CF | GFT02 | 65 / 12 | 65 / 12 | 85 / 12 | 85 / 12 | 165 |
| PVA | GFS04 | 65 / 12 | 65 / 12 | 85 / 18 | 70 / 18 | 75 |
| TPU 95A | GFU01 | 65 / 12 | 45 / 12 | 75 / 18 | 45 / 18 | 45 |
| TPU for AMS | GFU02 | 65 / 12 | 45 / 12 | 75 / 18 | 45 / 18 | 45 |

- TPU's idle AMS 2 Pro value is above its own limit. Treat the limit as the warning and prefer the lower printing value when in doubt.
- A profile's `drying_full_dry` lists the units that can fully dry it. It is advice: the other unit may leave it damp (ABS, PC, PA and TPU list only the AMS HT).

## Why a dry cannot start

`dryer.refusals` holds the printer's codes; `dryer.refusal_message` is the text. Empty list: can start. Only 6: a dry is running.

| Code | Name | Do |
|---|---|---|
| 0 | `TASK_OCCUPIED` | system busy; wait |
| 1 | `INSUFFICIENT_POWER` | too many units drying; stop one or plug in the unit's power |
| 2 | `AMS_BUSY` | calibrating, reading RFID, loading or unloading; wait |
| 3 | `FILAMENT_AT_OUTLET` | unload first |
| 4 | `INITIATING_DRYING` | wait |
| 5 | `NOT_SUPPORTED_IN_2D_MODE` | leave 2D mode |
| 6 | `DRYING_IN_PROGRESS` | stop it first to change settings |
| 7 | `UPGRADING` | wait for the firmware update |
| 8 | `INSUFFICIENT_POWER_PLUG_IN` | plug in the unit's power |
| 10 | `FILAMENT_AT_OUTLET_MANUAL_UNLOAD` | unload by hand |

## Dryer states (`dryer.state`)

| State | Value |
|---|---|
| `OFF` | 0 |
| `CHECKING` | 1 |
| `DRYING` | 2 |
| `COOLING` | 3 |
| `STOPPING` | 4 |
| `ERROR` | 5 |
| `CANNOT_STOP_HEAT_OOC` | 6 |
| `PRODUCT_TEST` | 7 |

`CANNOT_STOP_HEAT_OOC` is heat out of control: tell the user at once. `dryer.sub_status` is `OFF`, `HEATING` or `DEHUMIDIFY`. `dryer.temp_target`, `duration_target_hours` and `filament_target` are the running order (-1, -1, empty when idle). `fail_message` / `fail_code` hold the last refused command.

## Softening temperature and unit limits

The drying command also sends a cooling target: the filament's softening temperature. Bambu Studio's
filament profiles hold it. Without a profile, the value is 50 C.

| Material | Softening C | Material | Softening C |
|---|---|---|---|
| PLA, TPU | 50 | PC | 90 |
| PETG, PCTG | 60 | PVA | 75 |
| ABS | 80 | PA, PAHT-CF, PPS | 150 |
| ASA | 85 | Support for PLA | 55 |

- Hard limits on the units, as Bambu Studio sets them: AMS 2 Pro 45 to 65 C, AMS HT 45 to 85 C.
- Bambu Studio's screen takes 1 to 24 hours. The firmware accepts more; see the SKILL for the tool's range.
- Bambu Studio disables Start when the target is above the filament's heat distortion temperature and that
  filament is loaded in the tray. That value is in the catalog beside the softening one, and it is not the
  same number. Not checked by us on the printer itself.

## AMS 2 Pro temperature during a dry

Measured on an H2D with an AMS 2 Pro, firmware not recorded. A dry target below the unit's current
temperature makes the AMS 2 Pro report its temperature as exactly the target while it holds. The real
reading returns when the dry stops.

- The AMS HT does not do this. Its reading follows the real temperature.
- Bambu Studio shows the same reading, so the printer is reporting it, not the MCP server. The cause is
  not confirmed.
- While the unit holds and its reading equals the target, do not report that number as the real
  temperature. The real temperature is not known until the dry stops.

## A load refused from a drying unit

A load from an AMS HT that is drying is refused. The refusal comes back in the command reply with error
code `0x0500C04F`: "The AMS is drying and cannot perform this operation at the moment." Nothing loads.

- `print_error` stays 0. The refusal shows in `get_hms_errors` as a `command_error` entry.
- `load_filament` waits up to 5 seconds for a refusal and returns it as an error with the printer's own
  reason. A refusal that comes later than that shows only in `get_hms_errors`.
- Check `dryer.state` before a load. `DRYING` blocks it. Stop the dry, or wait for it to end. A stop is a
  printer write: get the user's go-ahead first.
