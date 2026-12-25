# LAN protocol

## Access and ports

The server works over the LAN only, with no vendor cloud. The printer's 8-character LAN access code (on its
screen, under network settings) is the password for MQTT, FTPS, the camera and the file tunnel. User name is
`bblp`. TLS certificates are self-signed and are not verified. Never print or log the access code.

| Port | Protocol | Use |
|---|---|---|
| 8883 | MQTT over TLS | state and commands |
| 990 | FTPS, implicit TLS | files on the USB stick or SD card |
| 322 | RTSPS | camera on X1, X2, P2 and H series |
| 6000 | binary over TLS | A1 and P1: camera. H2, P2S, X2D: file tunnel. See `file-tunnel.md` |
| 2021 | UDP, SSDP | discovery broadcasts from printers |

## MQTT topics

| Direction | Topic |
|---|---|
| Commands to the printer | `device/{serial}/request` |
| Everything from the printer | `device/{serial}/report` |

`send_mqtt_command` adds the topic itself: you pass only the JSON body.

## Message shape

One root key names the family, and inside it `command` names the action:

```json
{"print": {"sequence_id": "0", "command": "pause"}}
```

| Root key | Carries |
|---|---|
| `print` | print control, AMS, G-code, nozzle and climate commands, and `push_status` state reports |
| `system` | lights (`ledctrl`), accessories, error dialog (`uiop`) |
| `xcam` | AI detector settings (`xcam_control_set`) |
| `info` | `get_version`, answered with a `module` list of firmware versions |
| `pushing` | `pushall` |
| `update` | printer rename |
| `upgrade` | firmware. Never send it |

`sequence_id` is a string. The library sends `"0"` and does not use it to match replies. A printer echo of a
command carries `command`, usually `result` and `reason`, and a `sequence_id`. An echo means the command was
accepted, not that the state has changed: steady state comes from `push_status`.

## Push-all and partial updates

`push_status` is the continuous state report. A report can carry only some fields, and the library keeps the
previous value for the rest, so a field can be old even while reports arrive. A refresh publishes both:

```json
{"info": {"sequence_id": "0", "command": "get_version"}}
{"pushing": {"sequence_id": "0", "command": "pushall", "push_target": 1, "version": 1}}
```

`force_state_refresh` and `trigger_printer_refresh` do this, and only while the session is `CONNECTED`. In any
other state they send nothing and still report success.

## Command names

| Root | `command` | Dedicated tool |
|---|---|---|
| `print` | `pause`, `resume`, `stop` | `pause_print`, `resume_print`, `stop_print` |
| `print` | `gcode_line` (G-code in `param`, newline terminated) | `send_gcode` |
| `print` | `print_speed` (`param` `"1"` to `"4"`) | `set_print_speed` |
| `print` | `clean_print_error` | `clear_print_error` |
| `print` | `skip_objects` (`obj_list`) | `skip_objects` |
| `print` | `print_option` | `set_print_option` |
| `print` | `ams_control` (`param` `pause`, `resume`, `reset`, `done`, `abort`) | `send_ams_control_command` |
| `print` | `ams_change_filament` | `load_filament`, `unload_filament` |
| `print` | `ams_filament_setting`, `ams_filament_drying`, `ams_user_setting`, `ams_get_rfid` | see `filament` |
| `print` | `extrusion_cali_get`, `extrusion_cali_set`, `extrusion_cali_sel`, `extrusion_cali` | get and select have tools |
| `print` | `select_extruder` (`extruder_index`) | `swap_tool` |
| `print` | `set_nozzle`, `refresh_nozzle` | `set_nozzle_config`, `refresh_nozzles` |
| `print` | `set_ctt` (chamber target), `set_airduct` (air duct mode) | `set_chamber_temp` |
| `print` | `project_file` | `print_file` |
| `system` | `ledctrl`, nodes `chamber_light`, `chamber_light2`, `column_light` | `set_chamber_light` |

`print.resume` and `print.ams_control` with `resume` are separate commands. A filament runout or AMS fault needs
the AMS one, which `send_ams_control_command` pairs with a print resume.

## project_file (start a print)

Use `print_file`. These fields are for reading an echo or diagnosing a start.

| Field | Meaning |
|---|---|
| `url` | where the file is. `ftp://<path>` on most models, `file:///sdcard<path>` on A1, A2L and P1 series. Bambu Studio and touchscreen starts use other forms, such as `brtc://emmc/<name>` or `file:///media/usb0/...` |
| `file` | path on the card |
| `param` | plate G-code inside the 3MF, `Metadata/plate_<n>.gcode` |
| `md5` | file hash, or empty. The printer echoes what was sent |
| `subtask_name` | job name. A touchscreen start may send the project title here, not the file name |
| `bed_type` | plate type name in lower case |
| `use_ams`, `ams_mapping` | AMS use and one tray id per filament (-1 unused); `ams_mapping2` repeats it as `ams_id` and `slot_id` pairs |
| `bed_leveling`, `flow_cali`, `layer_inspect`, `vibration_cali`, `timelapse` | pre-print options. H2 and X2 series take the first four as integers 0 or 1, others as booleans |
| `auto_bed_leveling`, `extrude_cali_flag`, `nozzle_offset_cali` | 0 off, 1 on, 2 auto, on models that support them |
| `profile_id`, `project_id`, `subtask_id`, `task_id` | cloud ids, `"0"` on the LAN |

A start from the screen may produce no `project_file` message at all, so an empty `project_file_command` in
`get_job_info` is not an error. Screen reprints from internal storage point at a file FTPS cannot read.

## Bitfields

`stat`, `fun`, `fun2`, `cfg` and `aux` are hex strings; `home_flag` is a signed integer. Count bits from the
least significant end: `(value >> bit) & 1`. Prefer the decoded fields from the server's tools.

`home_flag`:

| Bit | Meaning |
|---|---|
| 4 | auto recovery on |
| 7 | calibrate remaining filament on |
| 10 | auto switch filament on |
| 17 | sound on |
| 18 | sound supported |
| 19 | tangle detect supported |
| 20 | tangle detect on |
| 24 | nozzle blob detect on |
| 25 | nozzle blob detect supported |
| 28 | air print detect on |
| 29 | air print detect supported |

`stat` (read only when `fun` bit 12 says there is a door sensor):

| Bit | Meaning |
|---|---|
| 23 | chamber door open |
| 24 | chamber lid open |

`fun` (capabilities):

| Bit | Meaning |
|---|---|
| 12 | has chamber door sensor |
| 42 | spaghetti detector supported |
| 43 | purge chute pile-up detector supported |
| 44 | nozzle clumping detector supported |
| 45 | air printing detector supported |

`xcam.cfg` (detectors): on bits 7 (spaghetti), 10 (pile-up), 13 (clumping), 16 (air printing), each followed by
a 2-bit sensitivity starting at bit 8, 11, 14 and 17 (0 low, 1 medium, 2 high).

## SSDP discovery

Printers broadcast on UDP 2021. `discover_printers` only listens, for 15 seconds by default.

| Header | Meaning |
|---|---|
| `USN` | serial number |
| `LOCATION` | IP address |
| `devname.bambu.com` | announced name |
| `devmodel.bambu.com` | model code |
| `devversion.bambu.com` | firmware version |
| `devbind.bambu.com` | binding state |
| `devconnect.bambu.com` | connection mode (`lan`, `cloud`) |

The access code is not broadcast. A result of zero printers is not proof of none: if port 2021 is already in use
on the server's host (Bambu Studio, a second scan), the scan returns empty without an error. Multicast and
broadcast also do not cross most subnets.
