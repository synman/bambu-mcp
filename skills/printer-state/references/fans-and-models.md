# Fans by model

Source: Bambu Lab's published fan overview. The server reports every fan field for every model, so
0 percent can simply mean the fan is not there.

| Fan | Field | Models |
|---|---|---|
| Hotend (heatbreak) | `heatbreak_pct` | all |
| Part cooling | `part_cooling_pct` | all |
| Auxiliary part cooling | `aux_pct` | H2, P1P, P1S, P2S, X1 series |
| Chamber regulator / exhaust | `exhaust_pct` | H2, X1 series, P1S, P2S |
| Chamber heat circulation | `circulation_pct` | H2 only |
| Toolhead enhanced cooling (add-on) | `enhanced_cooling_pct` | H2 with the module fitted |

- A1 and A1 mini: part and hotend fans only.
- A P1P with the enclosure kit still reports itself as a P1P.

## Serial prefix to model

The server infers the model from the first three characters of the serial number.

| Prefix | Model | Prefix | Model |
|---|---|---|---|
| 00M | X1C | 093 | H2S |
| 00W | X1 | 094 | H2D |
| 03W | X1E | 239 | H2D_PRO |
| 01S | P1P | 31B | H2C |
| 01P | P1S | 20P | X2D |
| 030 | A1_MINI | 32X | H3C |
| 039 | A1 | 26A | A2L |
| 22E | P2S | other | UNKNOWN |

## H2 chamber fans and the heater

The H2D has two chamber fans, and the heater uses one of them.

- Airduct part 16 is the part cooling fan (`part_cooling_pct`). Part 32 is the auxiliary part cooling fan
  (`aux_pct`). Part 48 is the chamber exhaust regulator (`exhaust_pct`). Part 96 is the chamber heat
  circulation fan, beside the heater element (`circulation_pct`).

Measured on an H2D, firmware 01.03.00.00. Nozzle not recorded.

- While the chamber heater runs (heating mode), the printer turns the aux and exhaust fans off.
  Both read 0 percent. The circulation fan runs, and the heatbreak fan runs. This is the
  printer's own rule, not a telemetry gap.
- At the set point, the circulation fan holds its speed while the heater power drops. Bambu's wiki
  describes this. Not checked by us.
- A reading of 0 on aux or exhaust during a chamber heat-up is expected. Do not report it as a fault.

## Air filtration

- Air filtration is a sub-mode of the air duct, not a separate fan. The printer reports it as
  `subMode` 1 with `subFunc` 1, while `modeCur` stays 0 (cooling).
- Measured on an H2D, firmware 01.03.00.00: turning filtration on left the exhaust at its set
  value. With the printer idle, an exhaust set to 100 percent stayed at 100 after the filter went on.
- Changing this is a printer write. The printer reports the sub-mode but no MCP tool sets it. Ask the
  user to change it on the printer screen.

## Toolhead Enhanced Cooling Fan (H2D add-on)

Bambu sells this as an accessory for the H2D. It ships built in on the H2C and H2D Pro. It replaces
the toolhead front cover, and it blows air across the hotend fins and the extruder gears. The
Bambu wiki says it is supported from firmware 01.03.00.00. Not checked by us on 01.04.

- **Installed:** the touchscreen, under Control then Air Management then Modes and Fan, shows
  "Toolhead Enhanced Cooling Fan Installed". Measured on an H2D, firmware 01.03.00.00.
- **Detection in telemetry:** `device.ext_tool` shows type `F000` with `mount_3d` 1 when the fan is
  mounted. `mount_3d` 3 with an empty type means the fan is mounted but its cable is not plugged in.
- **Connector alarm:** HMS `0300-A600-0001-0002` ("has lost communication; check the connector") is
  a Historical, non-critical entry. `get_hms_errors` decodes it.
- **Control:** `set_fan_speed` with `fan="enhanced_cooling"` sends `M106 P9`. Measured: `S255` spun the
  fan up, `S0` stopped it, with the printer idle. This is a printer write: the user decides, each time.
- **Run state is not reported** on firmware 01.03.00.00. The printer acks the command but publishes no
  fan speed. `get_fan_speeds` shows the last commanded value, not a measured speed.
- **Automatic run:** the stock start G-code turns the fan on at full speed for the whole print when any
  filament has a softening temperature of 50 C or less. Above 50 C, it stays off. Not checked by us on
  other firmware. Changing the threshold edits the machine start G-code. Back it up first.
- **Plug:** the plug only goes in one way. Line up the pins before inserting. Reversing it can damage
  the port.
- **Clip clearance:** Bambu's wiki says some H2D batches have a front-door cable clip that can touch
  the fan at the largest print size. The wiki gives a fix: move the clip to the preset spot above the
  old one, re-route the cables, then move the toolhead through its full travel. One user report of
  lost front-right corner space was not checked by us. One H2D checked by us had no clip problem.
