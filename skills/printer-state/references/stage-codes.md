# Stage codes

`get_job_info` returns `stage_id` and the decoded `stage_name`. A code not listed here reads
`Stage [N]`. 0 and -1 are blank (no stage). 100 and 255 are normal, not faults. Recovery steps for
pauses are in the skill body; codes without one there have no verified recovery, so read
`get_hms_errors` and the printer's screen.

| Code | Stage |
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
