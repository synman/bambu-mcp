# H2D firmware notes

Read this before you update an H2D's firmware, before you go back to an older version, or when an H2D
shows an HMS entry with no meaning from Bambu. Bambu publishes little on these points, so most of what
follows is from owner reports, and each one says so.

Firmware is a printer write. Updating, downgrading and offline installs need the user's own decision and
their hands on the printer.

## Versions

| Version | Date | What it is |
|---|---|---|
| 01.03.00.00 | 2026-03-03 | stable release; adds the Toolhead Enhanced Cooling Fan |
| 01.04.00.00 | 2026-08-26 | stable release, the larger update (below) |
| 01.04.20.00 | listed 2026-11-16 | latest offline package on Bambu's download page |

- No stable release sits between 01.03.00.00 and 01.04.20.00 in the sources we read.
- A public beta, 01.04.15.00, appeared around 2026-10-23. No notes were published for it.
- An H2D on 01.03.00.00 that upgrades to 01.04.20.00 gets all of 01.04.00.00 too.
- Printers reported 01.04.20.00 by about 2026-11-03, from forum posts. The download page date may be the
  offline package date. No source says so.
- Check the running version with `get_firmware_version`. Do not assume it from the product name.

## What 01.04.20.00 lists

Bambu lists three changes:

1. "Improved software security." No source says what changed.
2. "Improved system stability when printing with 3rd-party filaments."
3. A fix for a failed print start from an incompatible sliced file, which also blocked later G-code prints.

The entry gives no known issues, no minimum Bambu Studio version and no AMS versions. Bambu's table of fixed
vulnerabilities has no H2D row. Not checked by us.

## What 01.04.00.00 adds

Source: Bambu's firmware release history. Not checked by us on the hardware.

- Filament Track Switch support. Needs Bambu Studio 2.8.1.55 or Handy 3.24.0, or later.
- Manual colour reset for RFID filament. On and off toggle for foreign object detection.
- Detects a missing build plate. Better spaghetti and purge chute detection.
- Better remaining-filament estimate. Needs AMS 01.00.07.00, AMS 2 Pro 05.00.22.22 or AMS HT 05.00.22.19.
- New circular hole compensation. Do not mix parts printed before and after this change.
- Detected faults marked on the live view. Better print-then-cut offset detection. Reworked upgrade page.
- Known issues: external spool info is erased (set it again after the upgrade), and PTFE tube detachment
  detection is off (also off in older releases).

## Owner reports on 01.04 (anecdotes, no failure rate)

- **Z-axis knock on fast Z moves.** Seven posters in one forum thread have it. Four still had it on
  01.04.20.00. None reports damage. Going back to 01.03.00.00 stopped it for two owners. Changing Z-hop from
  Auto to Normal stopped it for one. One owner says Bambu support plans a fix, with no date.
- **Plate damage and calibration failure.** One owner says the nozzle scraped the build plate after the update
  to 01.04.20.00. Calibration failed after a reinstall and passed after a downgrade. Another reports two
  clumps that scratched the plate. Others run it with no trouble, and no cause is shown.
- **AMS "feed resistance" stops on 01.04.00.00.** Three posters report new feed stops. A downgrade cured one
  and not another. Nobody in that thread reports on 01.04.20.00.

## Internal model storage

On one H2D on 01.04.20.00, the local port 6000 refused to list or read internal models, and FTPS showed only
the USB stick. The maintainer of a Home Assistant integration says such jobs cannot be read locally. These
worked on the same owner's printer: export the model to a USB stick and start it from the touchscreen, or
sign in to Bambu Cloud.

## Installing an offline package and going back

1. Put the package on the root of a USB stick. Do not rename or unzip it.
2. On the printer: Settings, Firmware, Update Offline.
3. Allow 20 to 30 minutes. Do not power off during it.

Bambu's FAQ says the package includes AMS firmware. No bridge version is named, so do not assume an upgrade
path from an old version. Bambu's offline guide lists rolling back as a use. H2D owners report it works.
Not checked by us.

Open questions, none answered by the sources we read:

- Does the "improved software security" change touch Developer Mode or LAN-only mode?
- Is the AMS feed-resistance problem fixed on 01.04.20.00?
- Does a rollback keep calibrations and settings? No owner reports a loss, and Bambu does not say.

## HMS 0C00-0100-0002-001B

Bambu has no published meaning for this code. Its lookup for H2D serials returns no text, and its H2 wiki page
is missing.

Two third-party reports tie it to a stopped print:

- On an H2S, the user-cancel echo is code 131099 with attr 201326848, at level Warning.
  Source: https://github.com/maziggy/bambuddy/issues/2728
- On an H2D, after a job was stopped from a client, the printer showed `gcode_state` `FAILED`, `print_error` 0,
  and this one Warning. Source: https://github.com/DMontgomery40/bambu-printer-mcp/issues/200

As an inference, it looks like the mark a user stop leaves, not a fault. Other triggers are not ruled out.
Unknown: what clears it. Do not clear it, or restart the printer to test this, without the user's decision.

`get_hms_errors` shows it as Historical when `print_error` is 0, which matches the reports. Do not hold a print
because of it.
