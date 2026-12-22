# Codes and enums

## gcode_state

| Value | Meaning |
|---|---|
| `IDLE` | no job |
| `PREPARE` | pre-print steps (homing, leveling, heating) |
| `RUNNING` | printing |
| `PAUSE` | paused by user, sensor or error |
| `FINISH` | completed |
| `FAILED` | last job ended in error; says nothing about the printer now |
| `SLICING`, `INIT` | rare: processing on device, starting up |

## Models and serial prefixes

The model is read from the first three characters of the serial. The series is the first two letters of the
model name.

| Model | Serial prefix | Series | SSDP and Studio model code |
|---|---|---|---|
| `X1C` | 00M | X1 | BL-P001 |
| `X1` | 00W | X1 | BL-P002 |
| `X1E` | 03W | X1 | C13 |
| `P1P` | 01S | P1 | C11 |
| `P1S` | 01P | P1 | C12 |
| `A1_MINI` | 030 | A1 | N1 |
| `A1` | 039 | A1 | N2S |
| `P2S` | 22E | P2 | N7 |
| `H2S` | 093 | H2 | O1S |
| `H2D` | 094 | H2 | O1D |
| `H2D_PRO` | 239 | H2 | O1E |
| `H2C` | 31B | H2 | O1C, O1C2 |
| `X2D` | 20P | X2 | N6 |
| `H3C` | 32X | H3 | N10 |
| `A2L` | 26A | A2 | N9 |

Any other prefix is `UNKNOWN`. Judge features from `get_capabilities`, not the model name, where possible.

## Active tool

| `ActiveTool` | Value | Meaning |
|---|---|---|
| `SINGLE_EXTRUDER` | -1 | one-nozzle printer |
| `RIGHT_EXTRUDER` | 0 | right nozzle (`T0`), primary |
| `LEFT_EXTRUDER` | 1 | left nozzle (`T1`) |
| `NOT_ACTIVE` | 15 | changing |

## Plate types, speed, AMS control, session

| `PlateType` | Value |
|---|---|
| `AUTO` | 0 |
| `COOL_PLATE` | 1 |
| `ENG_PLATE` | 2 |
| `HOT_PLATE` | 3 |
| `TEXTURED_PLATE` | 4 |
| `NONE` | 999 |

| `SpeedLevel` | Value |
|---|---|
| `QUIET` | 1 |
| `STANDARD` | 2 |
| `SPORT` | 3 |
| `LUDICROUS` | 4 |

`AMSControlCommand`: `PAUSE`, `RESUME`, `RESET`, `DONE` (filament extruded, continue), `ABORT` (cancel a load or
unload).

Session state (`get_session_status`): `NO_STATE`, `CONNECTED`, `DISCONNECTED`, `PAUSED`, `QUIT`.

## M1002

`M1002` is not motion. It is a firmware control line followed by a verb. The slicer's preview and time estimate
ignore it.

| Verb | Effect |
|---|---|
| `gcode_claim_action : N` | sets the on-screen stage, reported back as `stg_cur` (`stage_id`) |
| `set_gcode_claim_speed_level : N` | sets the speed indicator (inferred) |
| `judge_flag <name>` | tests a firmware flag for the following `M622` and `M623` block |
| `set_flag <name>=0` or `1` | sets a firmware flag |
| `judge_last_extrude_cali_success` | tests the last flow calibration |
| `set_filament_type:<TYPE>` | announces the active filament type |
| `push_ref_mode`, `pop_ref_mode` | save and restore relative or absolute mode around a jog |

The printer accepts any stage number, so an unused one (such as 99, shown as `Stage [99]`) works as a marker
inside a print file: put it right after the line you want to prove ran. G-code read from a print file is not
echoed line by line over MQTT, so this is the way to observe it. Seen on an A1; a later stage line overwrites it.

## Stage codes (`stg_cur`)

0 and -1 are blank. Prefer `stage_name` from `get_job_info`. Labels 70, 71, 76 and 77 have not been seen on a
printer, so treat them as unverified. Codes from 29 up are mostly newer-model stages.

| Code | Label |
|---|---|
| 1 | Auto bed leveling |
| 2 | Heatbed preheating |
| 3 | Sweeping XY mech mode |
| 4 | Changing filament |
| 5 | M400 pause |
| 6 | Filament runout pause |
| 7 | Heating hotend |
| 8 | Calibrating extrusion |
| 9 | Scanning bed surface |
| 10 | Inspecting first layer |
| 11 | Identifying build plate |
| 12 | Calibrating Micro Lidar |
| 13 | Homing toolhead |
| 14 | Cleaning nozzle tip |
| 15 | Temp check |
| 16 | Paused by user |
| 17 | Front cover falling |
| 18 | Lidar calibration (alt) |
| 19 | Calibrating flow |
| 20 | Nozzle temp malfunction |
| 21 | Bed temp malfunction |
| 22 | Filament unloading |
| 23 | Skip step pause |
| 24 | Filament loading |
| 25 | Motor noise calibration |
| 26 | AMS lost pause |
| 27 | Fan speed pause |
| 28 | Chamber control error |
| 29 | Cooling chamber |
| 30 | Custom Gcode pause |
| 31 | Motor noise showoff |
| 32 | Nozzle cover pause |
| 33 | Cutter error pause |
| 34 | First layer error pause |
| 35 | Nozzle clog pause |
| 36 | Absolute accuracy pre-check |
| 37 | Chamber control |
| 38 | Absolute accuracy post-check |
| 39 | Nozzle Offset Calibration |
| 40 | Bed level high temperature |
| 41 | Check quick release |
| 42 | Check door and cover |
| 43 | Laser calibration |
| 44 | Check platform |
| 45 | Check birdeye camera position |
| 46 | Calibrate birdeye camera |
| 47 | Bed level phase 1 |
| 48 | Bed level phase 2 |
| 49 | Heating chamber |
| 50 | Heated bed cooling |
| 51 | Print calibration lines |
| 52 | Check material |
| 53 | Calibrating live view camera |
| 54 | Waiting for heatbed temperature |
| 55 | Check material position |
| 56 | Calibrating cutter model offset |
| 57 | Measuring surface |
| 58 | Thermal preconditioning |
| 70 | Leading filament |
| 71 | Reached toolhead |
| 72 | Hotend type detection |
| 73 | Build-plate alignment |
| 74 | Heatbed object detection |
| 75 | Heatbed object detection |
| 76 | Cutting |
| 77 | Tool switching |
| 100 | Printing |
| 245 | Enhanced fan full speed |
| 246 | Enhanced fan half speed |
| 247 | Enhanced fan off |
| 255 | Completed |

## Fan numbers in G-code

`M106 P1` part cooling, `P2` auxiliary, `P3` chamber exhaust, `P9` toolhead enhanced cooling (H2 series with the
module). `M104` sets a nozzle target and `M140` the bed. Use the tools rather than these lines.
