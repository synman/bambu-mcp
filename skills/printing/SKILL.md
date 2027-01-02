---
name: printing
description: Start and control a print on a Bambu Lab printer. Use to get a .3mf onto the printer and find it (upload, download, delete, rename, SD card or USB stick), read plates and project info, gather the pre-print facts and confirm one summary, map filaments to AMS slots and tray ids (AMS HT, external spool, two nozzles, left or right), pick bed type, bed leveling, flow calibration, nozzle offset and timelapse, check the start, re-print, skip objects, pause, resume, stop or set speed. Words a user would say - "print this", "start plate 2", "send the file to the printer", "which spool will it use", "print from the external spool", "skip that part", "cancel the print", "make it quieter".
---

# Printing

Every tool that changes something needs `user_permission=True` and the user's go-ahead. Without it the tool only returns a refusal that names the consequence.

Siblings: `printer-state` (job state, stages, HMS, pause causes and recovery), `filament` (loading, drying, K values, nozzle setup), `print-watch` (the failure watch and alerts during the print), `camera-and-charts`, `flow-tile-judge`, `purge-tune` (waste at color changes), `raw-commands`.

## Order of work

1. Printer name: `get_configured_printers`. Names are user-chosen and case-sensitive; do not guess from a model.
2. Printer free and healthy: `get_print_progress`, `get_hms_errors`. After a server restart, state can read IDLE or empty until telemetry arrives (allow about a minute).
3. File on the printer: find it, or upload it (below).
4. Plates and facts: `get_project_info` / `get_all_project_info`, `preview_ams_mapping`, `get_ams_units`, `get_spool_info`, `get_nozzle_info`.
5. Plate clear: look for yourself (below).
6. One summary, then the user's go-ahead.
7. `print_file`.
8. Check the start.

## Is the plate clear?

`print_file` refuses until someone has said so. Check it yourself before you ask for the go-ahead. Do not ask the user to look when the printer has a camera.

1. `check_plate(name, user_permission=True)`. It turns the chamber light on when it is off, takes one picture and says which part of the plate that picture cannot show. The light needs the user's go-ahead like any write.
2. Look at the picture, or have a helper that can see images do it. Look for a finished part, a brim, strings and tools. The tool does not say the plate is clear. Only your look does.
3. `not_seen` names a part? Then `next` gives the bed height that shows it. Ask the user for that one move in a line, send it with `send_gcode`, and call `check_plate` again with that `bed_z`. The looks add up. First look for anything tall: a part you cannot see yet can be standing there.
4. `not_seen` null means this camera was never measured. Say yourself which part the picture leaves out. `next` says which way the picture faces when the server knows. On an A1 the left of the picture is the front of the bed.
5. Pass `plate_clear="camera"` to `print_file`. It refuses when no look counts, or when this job prints where no look could see. A look counts for 30 minutes and until the next job.

No camera, or no bed height that shows it: say so, and let the user look. Pass `plate_clear="user"` only for their own words, never on a guess.

Never call a part of the plate clear, or hidden for good, without the bed height tried or offered.

## Find or upload the file

| Need | Tool |
|---|---|
| Browse | `list_sdcard_files(name, "/")`, or one folder such as `"/_jobs/"` |
| Find by file name (.3mf only, exact, case-sensitive) | `get_3mf_entry_by_name` |
| One known path | `get_file_info` |
| Put a file on the printer | `upload_file(name, local_path, remote_path, user_permission=True)` |

`local_path` is a path on the machine that runs the server, not yours. Sending from another machine, storage limits, download, delete, rename and file errors are in [references/files-and-storage.md](references/files-and-storage.md): read it before any of those.

Print a sliced file (`.gcode.3mf`). An unsliced `.3mf` has no plate or filament data.

A job sent from the slicer's "Print Plate", or kept in the printer's internal storage, does not appear in any listing here and cannot be started with `print_file`. Re-print it at the printer's screen, or export the file and upload it. A same-named file on the stick may be a different version.

## Plates and project info

- `get_project_info(name, path, plate_num)` returns one plate; `get_all_project_info` returns all of them.
- Plate numbers can be sparse (1, 5, 6, 12). Read `plates`; never count from 1 to the number of plates. Plates numbered above 30 are ignored by `get_all_project_info` and the plate viewer.
- **An absent plate silently becomes another plate** in the info, image and preview tools. `print_file` still sends the number you gave. Check that the number is in `plates` before you preview or print.
- `metadata.filament`: the plate's filaments (`id` is 1-based, `type`, `color`).
- `metadata.ams_mapping` is a placeholder of filament ids. Never pass it to `print_file`.
- `metadata.map.bed_type` and `metadata.map.nozzle_diameter`: what the file was sliced for.
- `metadata.filament_extruders`: the slicer's extruder per filament (index `id - 1`). `metadata.external_spool_trays`: the external holder per filament (255, 254, or -1 unused).
- `metadata.map.bbox_objects`: objects with `name` and `id`; ignore `wipe_tower` names.
- To show the user the plates, call `open_plate_viewer` (all plates) or `open_plate_layout` (one plate, labelled) and give them the returned `url`. Raw image data in a chat is useless to a person.

## The one summary

Gather everything first, then show it all at once and wait. Separate confirmations of single options in earlier turns do not count, because the user never saw the whole job.

| Item | From |
|---|---|
| Printer, file, plate, part names | project info |
| Bed type: is that plate on the bed? | `metadata.map.bed_type` |
| Sliced nozzle size against the installed one (the server does not compare them) | `metadata.map.nozzle_diameter`, `get_nozzle_info` |
| Each filament, its tray, spool, colour and match label | `preview_ams_mapping` |
| Two or more filaments: grams purged of grams printed, changes, and what less purge would save | `read_purge` on the sliced file, then the `purge-tune` skill. Tune it before the go-ahead, not after |
| Bed leveling, flow calibration, nozzle offset, timelapse | `get_user_pref(name, key)` |

Stored preference keys and the value to use when nothing is stored:

| Key | Default |
|---|---|
| `bed_leveling` | on |
| `flow_calibration` | off |
| `nozzle_offset_calibration` | auto (off for a one-nozzle plate) |
| `timelapse` | off |

Label each "(your preference)" or "(default)". After a successful start, save what was used with `set_user_pref`.

## Which spool feeds which filament

`print_file` with no `ams_mapping` resolves it from the spools the printer last reported; `preview_ams_mapping` shows that exact result without printing.

| Match label | Meaning |
|---|---|
| Excellent Match, Good Match | same material, colour distance under 50, or under 150 |
| Type Match | same material, wrong colour. It WILL print; tell the user |
| Color Match Only | **different material**, accepted because colour distance is under 60. It WILL print; warn clearly |

A list you pass is checked first: a number that is no tray and no holder is refused and nothing is sent. A list of holders only prints without the AMS.
A filament with no acceptable spool makes `print_file` refuse and list what is loaded. Two filaments of one material may share a tray.

### Writing `ams_mapping` yourself

A list indexed by filament id (first element is filament 1), one tray id each, `-1` for an id the plate does not use. A holder may stand in the list beside an AMS tray, and the job then uses the AMS. It is sent as written: nothing checks material or colour. On two nozzles a holder that is not the one the filament was sliced for is refused, but an AMS tray is not checked against the slice.

| Source | Tray id |
|---|---|
| 4-slot AMS (`ams_id` 0 and up) | `ams_id * 4 + slot_id` |
| AMS HT (`ams_id` 128 and up, one slot each) | `ams_id + slot_id`: first HT 128, second 129 |
| External holder, right or only | 255 (may stand in the list beside AMS trays; alone, use `use_ams=False`) |
| External holder, left on two nozzles | 254 (may stand in the list beside AMS trays; alone, use `use_ams=False`) |
| Unused filament id | `-1` |

Take `ams_id` from `get_ams_units` or `get_spool_info`, never a unit's position in the list. An HT id times 4 gives 512, which is wrong. A single-nozzle printer's telemetry calls its one holder 254.

### Two nozzles

Extruder 0 is RIGHT, extruder 1 is LEFT. A spool must feed the nozzle the filament was sliced for; only re-slicing changes that nozzle.

- Automatic mapping only uses AMS units on the right side for the filament (`assigned_to_extruder` in `get_ams_units`).
- If the file or the unit does not say which side, the filter rules nothing out: check the preview yourself.
- In your own mapping you must apply this rule to the AMS trays too: the tool does not check them.
- `metadata.filament_extruders` holds the slicer's logical numbers, not 0/1 sides. Use it to see whether the used filaments share one nozzle; use `external_spool_trays` (255 right, 254 left) to name the side.
- The vendor's Filament Track Switch accessory removes the fixed AMS-to-nozzle binding and does not support external spools; this server has not been checked against it.

### External spool

Pass `use_ams=False` and no `ams_mapping` for a job from the holder alone. The holder is derived from the plate (right holder for a right-nozzle filament, left for left) and cannot be chosen, so tell the user which holder to load. A printer with no AMS needs this too, because the default `use_ams=True` refuses.

- Two-nozzle printer and a plate with no extruder map: refused rather than guessed. Re-slice.
- A job mixing AMS trays and an external holder: write the list yourself, e.g. `[128, -1, -1, 255]`, and tell the user it has not yet been tried on a printer.

## Options for `print_file`

`bed_type`: `auto`, `cool_plate`, `eng_plate`, `hot_plate`, `textured_plate`. Any other value silently becomes `auto`, so check the spelling.

`bed_leveling`, `flow_calibration`, `nozzle_offset_calibration` take `off`, `on` or `auto` (true is on, false is off). `auto` is a quick check that skips the calibration when not needed. Any other value is an error and nothing is sent.

| Option | Models with it | Elsewhere |
|---|---|---|
| `auto` for leveling and flow | A2L, P2S, H2S, H2D, H2D Pro, H2C, X2D, H3C | `auto` runs the full calibration |
| Nozzle offset | H2D, H2D Pro, H2C, X2D, H3C | not sent |

Tool defaults: `bed_leveling` True, `flow_calibration` False, `nozzle_offset_calibration` "auto", `timelapse` False.
When to use `off` for the nozzle offset, the Bambu Studio fine flow pass, and what the start G-code's resonance sweep does with the vibration option are in [references/calibration-options.md](references/calibration-options.md); read it before you pick those options.

Nozzle offset `off` is right when:
- the plate uses one nozzle (the slicer does this itself; the tool does not, so you pass it);
- the user ran the High-Precision Nozzle Offset Calibration from the printer screen and wants to keep it (per the vendor, the H2D needs `off` for those values to be used). Otherwise leave `auto`.

Vibration compensation and first layer inspection are not options. The library sends vibration off and first layer inspection on, as Bambu Studio does, and the stock start G-code runs its own short vibration sweep anyway, so the noise at the start is normal. A server built with an older library sends vibration on.

## Start, then check

`success` means the command was **published**. `started` true means the printer itself then reported that it runs. With `started` false, do not say the print began, and do not send it again to "retry": read on.

1. `get_print_progress`: `gcode_state` should reach PREPARE then RUNNING, and `subtask_name` should be your file.
2. `get_hms_errors`: a non-zero `print_error` or a `command_error` entry explains a refusal (for example `07FF_8012`, the printer could not use the AMS mapping).
3. `get_job_info`: `project_file_command.print` is the printer's echo of an accepted command. Check `url`, `param` (plate), `use_ams`, `ams_mapping`, `ams_mapping2`, `bed_type`, `auto_bed_leveling`, `extrude_cali_flag` (flow), `nozzle_offset_cali` (0 off, 1 on, 2 auto) and `timelapse`. An echo whose file is not yours is from an earlier job. The reply includes large images.

The tool is blocked while the state is RUNNING or PREPARE, even with permission. It is **not** blocked while PAUSE or while the state is still empty, so check the state yourself.

A lingering error from a cancelled job (`0300_400C`): `clear_print_error`, then start.

## Re-print

A file still on the printer is printed again the same way: `print_file`, with a fresh preview and summary, because spools may have changed since.

## During the print

| Need | Tool | Notes |
|---|---|---|
| Hold | `pause_print` / `resume_print` | resume moves the toolhead again. For AMS pauses see `printer-state` |
| Cancel | `stop_print` | cannot be resumed |
| Drop some parts | `skip_objects(name, [ids], user_permission=True)` | cannot be undone |
| Speed | `set_print_speed` | `quiet` 1, `standard` 2, `sport` 3, `ludicrous` 4; preference key `speed_level` |

Pause, resume and stop watch the printer for up to 15 s and end in `Confirmed` or `NOT confirmed`. Only the first is proof. The other two return "sent" strings. `stop_print` and `pause_print` do not queue behind other writes.

Skip objects: only while RUNNING (the tool does not check). Ids are `metadata.map.bbox_objects[].id` for **the plate now printing**; they differ per plate and file, and a wrong id is not rejected. If `get_job_info` shows `plate_num_assumed` true, the loaded plate may not be the printing one: confirm with the user first. Verify with `skipped_objects` in `get_print_progress`.

`get_current_job_project_info` always answers `no_active_job`. Use `get_job_info`, then `get_3mf_entry_by_name` with `subtask_name` + `.gcode.3mf`. A print started at the printer's screen may have no `subtask_name`.
