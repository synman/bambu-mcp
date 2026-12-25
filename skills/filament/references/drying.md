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
