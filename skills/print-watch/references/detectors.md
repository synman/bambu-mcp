# X-Cam detectors reference

Read this when a user wants to turn a printer detector on or off, change its sensitivity, or asks
whether a change will work during a print. It covers the bit layout of the detector settings, what
each printer model supports, and what is still not known.

Every detector change is a printer write. Each one needs `user_permission=True` and the user's
go-ahead for that exact change. A detector change does not stop or pause a print.

## The detectors

| Detector | Setter | Sensitivity |
|---|---|---|
| Spaghetti (failed print, loose strands) | `set_spaghetti_detection` | low, medium, high |
| Air printing (no plastic coming out) | `set_air_printing_detection` | low, medium, high |
| Nozzle clumping | `set_nozzle_clumping_detection` | low, medium, high |
| Purge chute pile-up | `set_purge_chute_detection` | low, medium, high |
| Build plate marker | `set_buildplate_marker_detection` | on or off |
| First layer inspection | `set_first_layer_inspection` | on or off |

Read the current state with `get_detector_settings`. Its `supported` field says which detectors the
printer has. Ignore `enabled` for support checks: a detector can be off and still supported.

## Changing a detector during a print

- On an H2D, enable and sensitivity changes are accepted while the printer is printing. No idle state
  is needed. Observed on an H2D with the nozzle clumping detector.
- A detector that keeps false-tripping can be turned down, or turned off, during a job. The print keeps
  running.
- Omitting a sensitivity in a set call sends medium and overwrites the current level. Read the current
  level first and pass it back.
- After any set, read back with `get_detector_settings`. The readback is the only proof the change took.
- Not known: whether a change takes effect at once or at the next layer. Not known for X1, P1S or H2S.
- Build plate marker and first layer inspection run near the start of a print. A change during a print
  probably does nothing to the current job. Not checked by us.

## Printer telemetry: `xcam.cfg`

On firmware for the H2D and newer, the detector states arrive as one integer, `xcam.cfg`. Bit layout
from the telemetry we decoded. Not checked against Bambu's own documentation.

| Bits | Detector | Value |
|---|---|---|
| 7 | spaghetti, enabled | 1 = on |
| 8 to 9 | spaghetti sensitivity | 0 low, 1 medium, 2 high |
| 10 | purge chute pile-up, enabled | 1 = on |
| 11 to 12 | purge chute pile-up sensitivity | 0 low, 1 medium, 2 high |
| 13 | nozzle clumping, enabled | 1 = on |
| 14 to 15 | nozzle clumping sensitivity | 0 low, 1 medium, 2 high |
| 16 | air printing, enabled | 1 = on |
| 17 to 18 | air printing sensitivity | 0 low, 1 medium, 2 high |

Older firmware (X1, P1 and A1 series) has no `xcam.cfg`. It uses separate keys instead:

- `spaghetti_detector`, `pileup_detector`, `clump_detector`, `airprint_detector`, and
  `buildplate_marker_detector`: each is on or off.
- `print_halt`: on or off. When on, it acts as medium sensitivity.
- `first_layer_inspector`: on or off. Its presence tells the server the model has the lidar.

## Which printer has which detector

Printers report their detector support in the `fun` field, one bit per capability.

| Bit | Capability |
|---|---|
| 12 | chamber door sensor |
| 42 | spaghetti detector |
| 43 | purge chute pile-up detector |
| 44 | nozzle clumping detector |
| 45 | air printing detector |

- The server reads this for you. Use `get_detector_settings` and `supported`. Do not decode `fun` by hand
  unless you are debugging.
- A printer without a bit set has no detector for it. Do not offer a setter for it.

## Open questions

- Does a sensitivity change apply at once, or at the next layer?
- Do X1, P1S and H2S show the same behaviour on a change during a print?
- Which firmware first added `xcam.cfg`? Not checked by us.
