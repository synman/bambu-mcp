# Start G-code, markers and M1002 codes

Read this before you change a printer's start G-code, before you inject a marker line to watch a print over
MQTT, or before you read a `stg_cur` stage number that the status tool does not name.

Every change here is a printer write or a printer-profile write. The user decides each one.

## The stock fan block

The H2D start G-code has one enhanced toolhead fan line, `M106 P9`:

- Full speed (`M106 P9 S255`) when the lowest softening temperature among the print's filaments is 50 C or
  less. Otherwise the fan stays off. The value is `min_vitrification_temperature`, the lowest across the job,
  so one low-softening filament takes the full-fan branch.
- The stock end G-code turns P9 off with `M106 P9 S0`.
- P9 publishes no run state on firmware 01.03. See `fans-and-models.md` in the printer-state skill.

## Changing a start G-code

Bambu Studio reads its machine profiles from its `system` folder under Application Support, not from the app
bundle. Before any edit:

- Close Bambu Studio first. It reads the file at launch.
- A new Studio version, or a profile sync with no app update, rewrites `system` from the bundle. That wipes a
  hand edit. Check the file after each Studio update, and after its first launch.
- A beta channel has its own `system` folder. Edit the folder of the channel the user runs.
- A user machine preset that overrides `machine_start_gcode` is not touched by the system sync. That is the
  durable place for a change.
- Studio 02.09.01.70 indents the stock fan block by four spaces. Anchor on the inner `{if ...}` block, assert
  exactly one match, and keep the indent on every new line.
- After an edit, check that each new marker code appears once. A second run of the same patch can double a line.

These are edits to the user's printer configuration. Get the user's go-ahead for the exact change, and keep a
backup of the original file.

## Watching a line run during a print over MQTT

- A line the printer reads from the print file during a print is not echoed over MQTT. Only the interactive
  `gcode_line` command gets an echo. A bare comment such as `; fan on` is invisible.
- Only a line that sets a value the printer reports can be seen. `M1002 gcode_claim_action : N` does that. It
  sets the printer's stage value, reported back as `stg_cur`. It does not move, heat or save a setting. It needs
  no Developer LAN Mode. An example, placed right after the line you want to confirm:

```
M106 P9 S255
M1002 gcode_claim_action : 99
```

Rules for a marker:

- Use a number nothing else uses, such as 99. The printer accepts any integer and reports it back, shown as
  `Stage [99]`.
- Do not use 255. The printer reads it as `Completed`, which looks like a finished job.
- Do not reuse a real stage number such as 7 (heating hotend). It reads as that real stage.
- The value is a set. A later stage line overwrites it, so poll fast enough to catch it, then clear it with 0.
- A marker proves the line ran. It does not prove the fan moved air.

Tested on an idle A1 with `send_gcode`, read back with `get_job_info`. Nothing moved. 99 read back as
`Stage [99]`, 255 as Completed, 7 as Heating hotend. The fan marker was not tested on a running print.

## M1002 stage codes

The same enum appears in `stg_cur` and in `gcode_claim_action`. From community notes on X1-era printers and
Bambu Studio's H2D profile comments. "Observed" means seen in live H2D use. Anything else is not checked by us.

| Code | Meaning | Source |
|---|---|---|
| 0 | idle, clear messages | both |
| 1 | auto bed leveling | both |
| 2, 9, 10 | preheating bed, scanning bed surface, inspecting first layer | X1-era note |
| 3 | sweeping XY, mechanical mode | both |
| 4 | changing filament | both |
| 5, 6, 16, 17, 20, 21 | pause: M400, runout, user, front cover off, nozzle fault, bed fault | X1-era note |
| 7 | heating hotend | X1-era note |
| 8 | calibrating extrusion | both |
| 11 | identifying build plate type | both |
| 12, 18 | calibrating micro lidar | X1-era note |
| 13 | homing toolhead | both |
| 14 | cleaning nozzle tip | both |
| 15, 19 | checking extruder temperature, calibrating extruder flow | X1-era note |
| 29, 49 | waiting for chamber cooling, or heating (before M191) | H2D profile comment |
| 39 | XY toolhead-offset calibration, dual nozzle | H2D profile comment |
| 54 | waiting for bed temperature (before M190) | H2D profile comment |
| 66 | finishing air purge | H2D profile comment |
| 72 | hotend type detection | observed on an H2D; the display reads "Hotend type detection" |
| 73 | build plate alignment | H2D profile comment |
| 74, 75 | foreign-object check on the heatbed: 74 textured PEI, 75 other plates | H2D profile comment |
| 255 | completed (sentinel) | both |

- Codes 24, 51 and 58 appear in the H2D enum. Their meaning is not confirmed.
- Codes 70, 71, 76 and 77 have labels in one third-party parser, and they were not seen in live use. Only 72
  was seen, and it always meant hotend type detection. Do not rely on those labels.
- Code 72 is not the G39 nozzle check during a print. G39 is a separate routine.

## Other M1002 verbs

- `judge_flag <name>` reads a firmware flag for the next `M622` or `M623` block.
- `set_flag <name>=<0|1>` writes a firmware flag. Bambu's start G-code has these as commented toggles.
- `set_filament_type:<TYPE>` announces the active filament during a load or switch. `UNKNOWN` can appear briefly.
- `push_ref_mode` and `pop_ref_mode` save and restore the reference mode around a manual relative move.

## Other notes

- `M117` and `M118` are not implemented by Bambu firmware.
- `M114`, `M115` and `M105` return nothing over MQTT that the telemetry does not already push.
- The most complete public G-code list for these printers is a third-party community atlas, not Bambu's.
