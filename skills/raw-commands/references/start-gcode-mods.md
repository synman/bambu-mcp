# Start G-code, markers and M1002 codes

Read this before you change a printer's start G-code, before you inject a marker line to watch a print over
MQTT, or before you use an M1002 line.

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

The stage numbers and their names are in `codes-and-enums.md`, beside this file. That table is the one the server
decodes `stage_name` with. Prefer `stage_name` from `get_job_info` over a number.

- Code 72 was seen on an H2D, and the display read "Hotend type detection". It is not the G39 nozzle check
  during a print. G39 is a separate routine.
- Bambu Studio's H2D profile comments name 29 and 49 as waiting for the chamber to cool or heat, 54 as waiting
  for the bed, 39 as the two-nozzle XY offset calibration and 66 as the end of the air purge. Not checked by us.

## Other M1002 verbs

- `judge_flag <name>` reads a firmware flag for the next `M622` or `M623` block.
- `set_flag <name>=<0|1>` writes a firmware flag. Bambu's start G-code has these as commented toggles.
- `set_filament_type:<TYPE>` announces the active filament during a load or switch. `UNKNOWN` can appear briefly.
- `push_ref_mode` and `pop_ref_mode` save and restore the reference mode around a manual relative move.

## Other notes

- `M117` and `M118` are not implemented by Bambu firmware.
- `M114`, `M115` and `M105` return nothing over MQTT that the telemetry does not already push.
- The most complete public G-code list for these printers is a third-party community atlas, not Bambu's.
