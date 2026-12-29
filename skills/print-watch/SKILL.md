---
name: print-watch
description: Watching a running print for failure with the server's camera health monitor and the printer's own AI detectors. Covers analyze_active_job, open_job_state, verdict (clean/warning/critical), anomaly and strand scores, success_probability, decision_confidence, false alarms, what to do on a warning, X-Cam detectors (spaghetti, air printing, nozzle clumping, purge chute pile-up, build plate marker, first layer inspection) and their sensitivity, and the pending alert queue. Load when a user says "how is my print", "is it failing", "spaghetti", "did it detach", "check the print health", "watch the print", "why did it warn", "turn off the detector", "any alerts", "what changed", or when a job_started or health_escalated alert arrives.
---

# print-watch: is this print still good?

Sibling skills: `printer-state` (job state, stages, HMS, pause and recovery, temperatures),
`camera-and-charts` (snapshots, streams, dashboards, chamber light), `printing` (start a print).

Writes (detectors, pause, stop) need `user_permission=True` and the user's go-ahead.

## Two separate watchers

| | Server health score | Printer X-Cam detectors |
|---|---|---|
| Runs | in this server, on camera frames | in printer firmware |
| Can halt the print | No, it only reports | Yes (spaghetti, air printing, clumping, purge chute are set to halt) |
| Read it with | `analyze_active_job`, `get_monitoring_history`, `get_pending_alerts` | `get_detector_settings`, HMS errors |
| Inputs | camera signals, material, progress, temps, humidity, settings | its own vision model |

The server score ignores what the X-Cam detectors have found. It reads only the spaghetti detector's
on/sensitivity setting, to move its thresholds. Check `get_hms_errors` too.

## Which tool

| Need | Tool | Note |
|---|---|---|
| Fresh judgement now | `analyze_active_job` | new frame; does not read or feed the monitor |
| What the monitor has seen over time | `get_monitoring_history` | returns a URL; fetch it, read the `health` key |
| One health series | `get_monitoring_series` | `success_pct`, `confidence`, `hot_pct`, `strand_score`, `diff_score`, `remaining_min` |
| Show the human the monitor's images | `open_job_state` | cached; check `timestamp` |
| Raw frame, no scoring | `get_snapshot` | returns a URL |
| Show the human live video | `view_stream` | the best confirmation |
| What changed since last look | `get_pending_alerts` | drains the queue by default |

`success_pct` in the health series is a fraction (0 to 1), not a percentage.

Order for "how is my print": `get_print_progress` (is it printing, which stage), then
`get_pending_alerts(name, clear=False)`, then `analyze_active_job(name, categories=["X","C"])`,
then `get_monitoring_history` for the trend.

`analyze_active_job` returns images as base64 `data:` URIs. A string of base64 is not a look at the
picture: decode it to an image file you can view, or fetch a `get_snapshot` URL. Do not describe what
you have not seen. It does not check that a job is running or printing, so on an idle or preheating
printer its numbers mean nothing.

## The background monitor

- One per printer, started by the printer's first update. That includes a printer added while the server runs.
- Works only in gcode_state RUNNING or PAUSE. A loop tick runs about every 10 s.
- Full analysis every 60 s. A hot-pixel pre-check every 10 s forces one early when at least 6% of the
  air zone is brighter than 120 (of 255).
- **Trap:** bright filament or glare can trip the pre-check on every tick. Then analyses are about 10 s
  apart, so "5 samples" spans under a minute and the 60-record history about 10 minutes, not an hour.
- Stage gating: in a named activity stage (codes 1-58, 70-77, 245-247: leveling, preheat, filament
  change, calibration, every pause stage) no frame is analysed. It stores a placeholder with
  `verdict` "clean", score 0.0, no images and no stable verdict. That "clean" means "not looked".
  `open_job_state` then answers `no_images`. Codes -1, 0, 100, 255 and unknown codes are analysed.
- A new job (into RUNNING or PAUSE from IDLE, FINISH, FAILED, SLICING, INIT, PREPARE or unset) clears
  the cached result, history, verdict window and reference frame. A pause and resume clears nothing.
- After a print ends the last result stays until the next job starts, so it may describe a finished job.
  After a server restart a reloaded result has no images.
- A failed frame capture leaves the previous result in place. Check `timestamp`.
- **Reference frame** (for `diff_score`): the first analysed frame, kept at most 10 minutes, then
  replaced by the next frame. So the diff is "change over 0 to 10 minutes", reads 0.0 right after a
  renewal, and a failure that has stopped moving fades into the reference.
- `analyze_active_job(store_as_reference=True)` overwrites the monitor's reference too, and that call's
  `diff_score` is 0.0. Leave it False unless you mean it.

## Reading the numbers

The camera looks at the **air zone**: top 40% of the frame, between 10% and 90% of its width. That was
calibrated on the H2D front-left camera, where the back edge of the bed sits near 40%. On other models
the zone may not line up with the space above the bed (inference).

| Field | What it is | What it does not prove |
|---|---|---|
| `hot_pct` | share of air zone brighter than 120 | not heat; it is visible light. White parts, lamps, glare count |
| `strand_score` | mean response to line-shaped edges | rails, cables, gantry and part edges are lines too |
| `diff_score` | mean pixel change from the reference | toolhead motion or a light switch changes it. null = no usable reference or stage suppressed |
| `anomaly_score` | weighted sum of diff, strand, local variance, edge, hot | not a probability; no object is recognised |
| `verdict` | this one frame against the thresholds | one frame |
| `stable_verdict` | most common of the monitor's last 5 verdicts, at least 3; a tie takes the worse | null until 3 samples |
| `success_probability` | prior for material, printer, progress, settings, scaled by the camera | not a measurement of this part |
| `decision_confidence` | how much input data there was | says nothing about correctness |
| `layer_stall_minutes` | minutes the running print has stayed on one layer. 0 when not RUNNING and after a start, resume or layer change. Also in `get_print_progress` | null = no telemetry for 5 minutes, so unknown, not zero. One large layer can take long |
| `telemetry_age_s` | seconds since the printer last sent telemetry | null = none yet. over 300 = the stall count is unknown and the other state values are old |

| Spaghetti detector setting | warning at | critical at |
|---|---|---|
| high | 0.06 | 0.15 |
| medium, or detector off | 0.08 | 0.20 |
| low | 0.12 | 0.30 |

The row applies only while the detector is enabled; disabled always uses 0.08 / 0.20.

### The traps that matter

1. **A high `success_probability` does not clear a bad frame.** The camera multiplies a material and
   progress prior. Late in a print, or with PLA, it stays near 1.0 even on a maximum anomaly score.
   Judge failure from `verdict`, `anomaly_score` and your own look at the frame.
2. **`analyze_active_job` always returns `stable_verdict` null**: one frame cannot be steady. Its
   `success_probability` leaves out the "steady clean" discount (x0.65), so it reads a little lower than the
   monitor's. Use `verdict`; `open_job_state` has the monitor's steady one.
3. **Its `decision_confidence` tops out at 0.76** (one sample), 0.685 without print settings. The health
   panel drawn in the images shows probability x confidence, labelled CLEAN at 0.70, WARN at 0.50,
   else CRIT. A WARN or CRIT badge there can be low confidence only. It is not `verdict`.
4. **Print settings move `success_probability`, never `anomaly_score` or `verdict`.** Raft, brim, support, infill,
   wall loops and first layer height count, read from the sliced file. A file that could not be read counts for
   nothing, and a setting the file does not carry is taken at its default.
5. **Early in a print** (under 5% progress) the diff weight is halved and confidence is lower, while
   the prior is at its highest. First layers need your eyes.

Full weights, material rates, humidity and hazard tables: read `references/scoring.md` when you need to
explain why a number is what it is or what would move it.

## False alarms, and how to confirm by eye

Likely causes (inferred from how the signals work): chamber light switched or door opened; toolhead or
gantry inside the air zone at capture; a tall or bright part reaching into the zone; glare or a lamp;
thin frame hardware; a dark filament or an open-frame printer making `hot_pct` weak.

1. `analyze_active_job(name, categories=["C","D"], quality="standard")`; compare `raw_png` with
   `annotated_png` and `diff_png`.
2. Repeat after a minute or two. Motion and glare move or vanish; a real failure stays or grows.
3. Real failure looks like: a tangle of loose loops on or around the part, the part shifted, tipped or
   gone, the nozzle moving with nothing coming out under it, a blob growing on the nozzle.
4. If the frame is too dark, ask to turn on the chamber light (see `camera-and-charts`); wait a few
   seconds and ignore the first frame after the change.
5. The camera is at the front-left on H2D. The near edge of the plate and the near-left corner are out
   of view, and the carriage hides some spots. A clean frame cannot clear what it cannot see.

## What to do

| Result | Do |
|---|---|
| clean | Report it with the frame's age. Nothing to change |
| warning | Look at the images, run again shortly, check `get_hms_errors`. Tell the user what you see |
| critical | Look now. Show the user (`view_stream` or `open_job_state`). Offer `pause_print` (can resume) or `stop_print` (cannot) |
| one object of several failed | Offer `skip_objects` (see `printing`) |

Never pause or stop on your own. A verdict is evidence to put in front of the user, not a decision.
Restarting this server does not touch a running print.

## Printer X-Cam detectors

Read support per printer from `get_detector_settings` (`supported`); ignore `enabled` and
`sensitivity` where it is false. Support comes from printer telemetry, so do not guess it from the model.

| Detector | Set with | Sensitivity | Watches for |
|---|---|---|---|
| spaghetti | `set_spaghetti_detection` | low/medium/high | loose strands |
| air printing | `set_air_printing_detection` | low/medium/high | extruding into air, clog |
| nozzle clumping | `set_nozzle_clumping_detection` | low/medium/high | blob on the nozzle |
| purge chute pile-up | `set_purge_chute_detection` | low/medium/high | waste backing up, multicolor |
| build plate marker | `set_buildplate_marker_detection` | none | plate marker, before the print |
| first layer inspection | `set_first_layer_inspection` | none | scan after layer 1 |

- The four with a sensitivity are sent with halt on. **Omitting `sensitivity` sends "medium"** and
  overwrites the current level; read it first and pass it back.
- A set returns once the command is published. A readback right after echoes your request, not the printer.
- On firmware that reports no `cfg` field (older X1, P1, A1 style telemetry), the shown level becomes
  "medium" whenever the printer reports halt on, so it may not be the real level.
- Mid-print: on H2D, enable and sensitivity changes are accepted while printing, so a detector that
  keeps false-tripping can be lowered without cancelling. Other models: untested. Plate marker and first
  layer act near the start, so changing them later likely does nothing for this job (inference).
- First layer inspection uses the micro lidar: Bambu Studio marks it supported only on X1, X1 Carbon
  and X1E. It is not listed by `get_detector_settings`; `get_capabilities` shows `has_lidar`, where False
  means "not confirmed".
- Older firmware-level versions of blob and air-print checks are `nozzle_blob_detect` and
  `air_print_detect`, changed with `set_print_option`, no sensitivity.
- Lowering the spaghetti detector also raises this server's warning and critical thresholds.
- The bit layout of the detector settings, and which printer reports which detector, are in [references/detectors.md](references/detectors.md); read it before a detector change on a printer you have not used.

## Alerts

`get_pending_alerts(name)` returns and **removes** queued alerts. Use `clear=False` to peek. Others can
drain the same queue, so an empty list is not proof that nothing happened. Poll it; do not count on a
push alone. The queue holds 50 per printer and is lost on server restart. A client that supports MCP
subscriptions can listen to `bambu://alerts/<name>`; it is told to re-read when an alert is queued.

| type | severity | payload |
|---|---|---|
| job_started | high | subtask_name, gcode_file, plate_num |
| job_finished | high | the same three, elapsed_min, layer_num |
| job_failed | high | subtask_name, gcode_file, plate_num |
| job_paused | medium | the same three, stage_id, stage_name |
| job_resumed | low | subtask_name, gcode_file, plate_num |
| stage_change | medium | stage and previous stage |
| hms_error_new | high | errors: code, description |
| hms_error_cleared | medium | prev_error_count |
| health_escalated | high | from_verdict, to_verdict, score |
| health_recovered | medium | from_verdict, to_verdict, score |

- `job_started` fires when printing starts, after the preparation stages, not when the file is sent.
- Health alerts follow `stable_verdict`, at most one per 60 s. Each job is judged on its own: its first stable
  verdict alerts when it is warning or critical, with `from_verdict` null, and is silent when clean.
- On H2 series the score counts only what rises above a normal frame, so a warning there means something in view
  changed. Look at the frame before you worry the user.
- `score` is the latest frame's `anomaly_score`, which can disagree with `to_verdict`.
- Repeats of one stage or HMS code within 30 s are suppressed. A fault that came back after `hms_error_cleared` and
  stays is raised once those 30 s are over. Only active HMS faults alert.
- A FAILED state means the last job failed, not that the printer is broken (see `printer-state`).

## Errors

| Answer | Meaning and recovery |
|---|---|
| `not_connected` | no session for that name; `get_configured_printers`, then `get_session_status` |
| `no_camera` | model has no camera; use state and HMS only |
| `stream_failed` | frame capture failed; retry once, then check the camera connection |
| `analysis_failed` | scoring raised; report `detail`, look at a `get_snapshot` frame instead |
| `no_result` | monitor has nothing yet: wait |
| `no_images` | stage gated or reloaded after restart; use `analyze_active_job` |
