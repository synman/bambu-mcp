---
name: print-watch
description: Watching a running print for failure. Covers the failure watch (state, reason, lift, suspect, failing, not watching, failure_suspected, watch_lost), the printer's own X-Cam detectors and their sensitivity, the alert queue (failure_suspected, watch_lost, watch_off, light_turned_on), the detector settings, and what to do. Load when a user says "how is my print", "is it failing", "spaghetti", "did it detach", "check the print", "watch the print", "why did it warn", "turn off the detector", "any alerts", or when a failure_suspected or watch_lost alert arrives.
---

# print-watch: is this print still good?

Sibling skills: `printer-state` (job state, stages, HMS, pause, temperatures), `camera-and-charts` (pictures,
streams, charts, chamber light), `printing` (start a print).

Writes (detectors, pause, stop, the light setting) need `user_permission=True` and the user's go-ahead.

## Two watchers, side by side

| | Failure watch (this server) | Printer's own detectors (firmware) |
|---|---|---|
| Runs on | one camera picture each 10 s, in this server | the printer's own vision |
| First 5 minutes of a print | Silent: it needs 30 judged pictures first | The only cover then |
| Can halt the print | No. It only reports | Yes, for the four set to halt (see below) |
| Read it with | `analyze_active_job`, `open_job_state`, `get_monitoring_series`, `get_pending_alerts` | `get_detector_settings`, `get_hms_errors` |

The failure watch does not read the printer's detectors. Check both.

## Which tool

| Need | Tool | Note |
|---|---|---|
| A fresh judgement now | `analyze_active_job(name, categories)` | Takes a new picture and judges it. It reads the watch's state, reason and lift into its answer, and never feeds the watch. |
| The watch's own reading | `analyze_active_job` (state, reason, lift) | Same call. `open_job_state(name)` shows the last judged picture to a human. |
| The trend over the print | `get_monitoring_series(name, "frame_score")` or `"lift"` | One point per judged picture. Unjudged ticks leave no point. |
| Summary of the series | `get_monitoring_history(name)` | Count, min, max, avg and last for `frame_score`, `lift` and `remaining_min`. |
| A raw frame, no judgement | `get_snapshot(name)` | Returns a URL. |
| Live video for the human | `view_stream(name)` | The best confirmation. |
| What changed since the last look | `get_pending_alerts(name)` | Removes what it returns. `clear=False` only peeks. |

Order for "how is my print":
1. `get_print_progress(name)`: is it printing, and at which stage?
2. `get_pending_alerts(name, clear=False)`: what changed?
3. `analyze_active_job(name, categories=["X", "C"])`: the judgement now, with the picture.
4. `get_monitoring_series(name, "frame_score")`: the trend.

`analyze_active_job` returns `picture_jpg` and `raw_jpg` as base64 `data:` URIs. Base64 is not a look at the
picture. Decode it to an image file and open that file, or use a `get_snapshot` URL. Do not describe a picture
you have not seen. The tool does not check that the printer is printing. On an idle printer its numbers mean nothing.

## States

| State | Means | Do |
|---|---|---|
| `not_watching` | No picture is being judged. `reason` says why. | Never report this as "fine". Read the reason in the next table. |
| `starting` | Fewer than 30 pictures judged in this job. No trend yet. | Rely on the printer's own detectors. Look at the picture yourself. |
| `clear` | `lift` is under 0.38. The trend reads low. | Report it with the picture's time. Nothing to change. |
| `suspect` | `lift` is between 0.38 and 0.78, and not far above the print's own normal. | **A look, not an alarm.** Look at the picture now. Check again in a minute or two. Tell the user what you see. |
| `failing` | `lift` is above 0.78, or well above the print's own normal. Stays here until six calm pictures in a row. | Look now. Show the user (`view_stream` or `open_job_state`). Offer `pause_print` (can resume) or `stop_print` (cannot). Do not call either yourself. |

## Reasons

`reason` is empty in every state but `not_watching`. While `not_watching`, the reason is:

| Reason | Means | Do |
|---|---|---|
| `waiting` | No judgement yet: no job seen, or a new job has just started. | Wait for the next picture. |
| `no_job` | The printer is not printing. | Nothing to watch. Check `printer-state`. |
| `paused` | The printer is paused. Pictures are not judged while paused. | Nothing is judged until the print resumes. |
| `stage` | A preparation or maintenance stage: leveling, heating, filament change, calibration, pause. `stage` holds its name. | Wait for the stage to end. |
| `no_detector` | No detector is set up on this server. Nothing judges the pictures. | See "No detector set up" below. |
| `no_camera` | The printer model has no camera. | Use state, progress and HMS errors only. |
| `no_picture` | A picture could not be taken. `detail` says why. | Check the camera and the connection (`camera-and-charts`). |
| `too_dark` | The picture is too dark to judge (mean grey under 16). | Check the chamber light. A dark picture is not a clear one. |
| `same_picture` | The camera sent the same picture twice in a row. | The camera may be frozen. Check the stream. |
| `light_off` | The chamber light is off, or came on less than 6 s ago. | Turn the light on, or set `watch_light` (see below). |
| `detector_down` | The detector failed, or the REST server is not running. `detail` says which. | Check the server's port and the detector address. |
| `stale` | Telemetry arrives, but the watch has done nothing for over 60 s while RUNNING: no picture judged, no stage or pause seen. | Check the camera and the server. |

A miss shows its reason only after three misses in a row. Before that, the state stays as it was.

## How the reading works

The long form, with every span and edge, is in [references/scoring.md](references/scoring.md).

1. The watch judges one picture about every 10 s while the job is RUNNING.
2. `frame_score` is the sum of the detector's confidences for the boxes on the bed. Boxes off the bed are listed, not counted.
3. `lift` is a short average of `frame_score` (span 12 pictures) minus this camera's normal.
4. The camera's normal is the average of pictures read clear or suspect. It is kept across prints. It counts only after 310 pictures; before that it is 0.
5. `print_lift` is this print's own average minus the same normal. The trend uses both.
6. Limits 0.38 and 0.78. The first 30 judged pictures give `starting`. Six calm pictures in a row clear a failing reading.

## Its limits

- It knows one thing: a tangle of loose filament. A part that came loose, a layer shift, a clog or printing in the air
  can give no box at all, and then the state reads `clear`. Keep the printer's own detectors on for those, and look.
- It does not know the cause of a tangle.
- Open infill can draw a weak box. On one good A1 print, 32 of 601 pictures scored over 0.38, never two in a row, and
  the state stayed `clear`. So never call a print failing from one picture.
- It does not judge surface quality, layer adhesion or dimensions.
- No percent chance of success exists. Do not invent one.
- A part hidden by the gantry, or out of the camera's view, is not seen.
- A printer with no history can miss a middling failure in its first 5 to 7 minutes, because the normal is not yet known.
- A fixed thing in view that scores high gives one alert in every print.

## "What is the chance this print works?"

There is no percent. Answer with the state, the reason, the `lift` and the last picture. Say that the watch gives no
percent. Then say what you saw in the picture.

## No detector set up

`no_detector` means the server has no address for the detector. Two settings, by name, in the server's environment:

- `BAMBU_MCP_DETECTOR_URL`: the detector's address. Without it, nothing judges the pictures.
- `BAMBU_MCP_DETECTOR_TOKEN_FILE`: the file that holds the detector's token, when the detector needs one.

These are operator settings. Tell the user. Do not change them yourself. Until they are set, only the printer's own
detectors watch the print.

## What to do on each alert

- `failure_suspected`: open the picture (`open_job_state` or `analyze_active_job` with `X`), look, and tell the user
  what you see. Never pause or stop on your own.
- `watch_lost`: this print is not being judged now. Read the `reason`. Until `watch_restored`, rely on the printer's
  own detectors and on your own look at the picture.
- `watch_off`: nothing judges this job. With `no_detector`, see "No detector set up". With `no_camera`, the model has
  no camera.
- `light_turned_on`: the server turned the chamber light on, because `<printer>:watch_light` is true. Tell the user.
  The server does not turn it off again.
- `spot_confirmed`: look at the `sheet`, and tell the user what it shows. Never pause or stop on your own.
- `spot_unsettled`: this printer cannot settle it. Look at the spot yourself from another bed height or light.
- `failure_cleared`: the trend reads low again, after six calm pictures in a row. Tell the user.
- `watch_restored`: six judged pictures in a row after a `watch_lost`. The watch judges pictures again; it says nothing about the trend. Tell the user.
- After a server restart in the middle of a print, a loss or a failure that still holds is told again, and one that no
  longer holds is taken back.

### The light setting

`set_user_pref(name, "watch_light", True, user_permission=True)` lets the server turn the chamber light on by itself,
once per job, when it finds the light off in a running print. Set it only with the user's go-ahead. Without
`user_permission` set to the boolean true, the server refuses the key with `permission_required` and stores nothing.
Every other preference key needs no permission.

## One spot you are not sure of

Use this when somebody already pointed at one spot on a photo, and it is not clear whether it is on the part, a glare
or a mark. It never searches for a spot. A tangle, a loose part or a dragging nozzle does not wait for it: act on
those at once.

It works by watching the spot move with the part, so only a bed that slides in the picture can give `confirmed`: the
A1 and the A1 mini. On any other printer the fixed feature stays still, and the best answer is `not_there`.

1. `start_spot_check(name, photo, spot, anchor, what)`. The `anchor` is one fixed feature of the part close to the
   spot, the same in both looks. It answers `check_id`, `crop` and `ready_at`.
2. After `ready_at`, `finish_spot_check(check_id)` gives 12 frames, one every 15 s.
3. A fresh reader, a helper that can see images, gets the frames and the crop and marks each frame `seen`, `clear`
   or `hidden`, with the place of the spot and of the anchor. Do not tell it what you think.
4. `finish_spot_check(check_id, marks)` within 10 minutes of the last frame.
5. The server waits 300 s, then takes 4 more frames, one every 5 s. Mark them the same way within 180 s.

The answer is `confirmed`, or another `answer` with its `reason` and `meaning` in plain words. Tell the user the
`meaning` and show the `sheet`. It takes about 9 minutes with quick marks. A small mark is a notice until a check
says `confirmed`. A pause, a new job or a lost printer ends it.

## The printer's own X-Cam detectors

Read support per printer from `get_detector_settings` (`supported`); ignore `enabled` and `sensitivity` where it is
false. Support comes from printer telemetry, so do not guess it from the model.

| Detector | Set with | Sensitivity | Watches for |
|---|---|---|---|
| spaghetti | `set_spaghetti_detection` | low/medium/high | loose strands |
| air printing | `set_air_printing_detection` | low/medium/high | extruding into air, clog |
| nozzle clumping | `set_nozzle_clumping_detection` | low/medium/high | blob on the nozzle |
| purge chute pile-up | `set_purge_chute_detection` | low/medium/high | waste backing up, multicolor |
| build plate marker | `set_buildplate_marker_detection` | none | plate marker, before the print |
| first layer inspection | `set_first_layer_inspection` | none | scan after layer 1 |

- The four with a sensitivity are sent with halt on. **Omitting `sensitivity` sends "medium"** and overwrites the
  current level. Read it first and pass it back.
- A set returns once the command is published. A readback right after echoes your request, not the printer.
- On firmware that reports no `cfg` field (older X1, P1 and A1 style telemetry), the shown level becomes "medium"
  whenever the printer reports halt on, so it may not be the real level.
- Mid-print: on H2D, enable and sensitivity changes are accepted while printing, so a detector that keeps
  false-tripping can be lowered without cancelling. Other models: untested. Plate marker and first layer act near
  the start, so changing them later likely does nothing for this job (inference).
- First layer inspection uses the micro lidar: Bambu Studio marks it supported only on X1, X1 Carbon and X1E. It is
  not listed by `get_detector_settings`. `get_capabilities` shows `has_lidar`, where False means "not confirmed".
- Older firmware-level versions of blob and air-print checks are `nozzle_blob_detect` and `air_print_detect`,
  changed with `set_print_option`, no sensitivity.
- The bit layout of the detector settings, and which printer reports which detector, are in
  [references/detectors.md](references/detectors.md). Read it before a detector change on a printer you have not used.

## Alerts

`get_pending_alerts(name)` returns and **removes** queued alerts. Use `clear=False` to peek. Others can drain the same
queue, so an empty list is not proof that nothing happened. Poll it. Do not count on a push alone. The queue holds 50
per printer and is lost on server restart. A client that supports MCP subscriptions can listen to
`bambu://alerts/<name>`; it is told to re-read when an alert is queued.

| type | severity | payload |
|---|---|---|
| job_started | high | subtask_name, gcode_file, plate_num |
| job_finished | high | the same three, elapsed_min, layer_num |
| job_failed | high | subtask_name, gcode_file, plate_num |
| job_paused | medium | the same three, stage_id, stage_name |
| job_resumed | low | subtask_name, gcode_file, plate_num |
| stage_change | medium | stage_id, stage_name, prev_stage_id, prev_stage_name |
| hms_error_new | high | errors: code, description |
| hms_error_cleared | medium | prev_error_count |
| failure_suspected | high | run_id, state, reason, stage, detail, lift, print_lift, frame_score, job_name, layer, total_layers, progress_pct |
| failure_cleared | medium | the same keys as failure_suspected |
| watch_lost | high | the same keys. `reason` is no_picture, too_dark, same_picture, detector_down, light_off or stale |
| watch_restored | medium | the same keys |
| watch_off | low | the same keys. `reason` is no_detector or no_camera |
| light_turned_on | low | the same keys |
| spot_confirmed | high | check_id, run_id, what, answer, reason, sheet, seconds_between |
| spot_unsettled | low | the same keys. Only on a printer whose bed does not slide, when nothing moved |

- `job_started` fires when printing starts, after the preparation stages, not when the file is sent.
- `failure_suspected` fires once, when the trend first reads failing, and does not fire again until the reading has
  cleared. `failure_cleared` follows six calm pictures in a row.
- `watch_off` and `light_turned_on` fire once per job.
- Repeats of one stage or HMS code within 30 s are suppressed. A fault that came back after `hms_error_cleared` and
  stays is raised once those 30 s are over. Only active HMS faults alert.
- A FAILED state means the last job failed, not that the printer is broken (see `printer-state`).

## Errors

| Answer | Meaning and recovery |
|---|---|
| `not_connected` | No session for that name. `get_configured_printers`, then `get_session_status`. |
| `no_camera` | The model has no camera. Use state and HMS only. |
| `stream_failed` | The picture could not be taken. Retry once, then check the camera connection. |
| `invalid_category` | `categories` held a letter other than X, C or P. Nothing was taken. |
| `no_result` | No picture is judged yet for this printer. The watch judges only while RUNNING. Retry shortly. |
| `permission_required` | A `watch_light` preference was sent without `user_permission` set to true. Nothing was stored. |
