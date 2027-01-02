# The failure watch: the numbers

The long form of the failure watch in `SKILL.md`. Every number here is in the code:
`camera/failure_watch.py` (averages, trend, latch, misses), `camera/job_monitor.py` (ticks, stale rule, files),
`camera/failure_view.py` (stage gate), `notifications.py` (alert severities).

## Pictures and ticks

- One picture each 10 s (`WATCH_PERIOD_S` = 10) while the job is RUNNING.
- `frame_score` = the sum of the detector's confidences for the boxes on the bed. A box off the bed is listed in
  the answer and not counted.
- A picture whose mean grey is under 16 (`DARK_FLOOR`) is `too_dark`.
- A picture with the same bytes as the one before is `same_picture`.
- The chamber light is off, or came on less than 6 s ago (`LIGHT_SETTLE_S`): `light_off`.
- Stage gate: activity stages 1 to 58, 70 to 77 and 245 to 247 (leveling, heating, filament change, calibration,
  pause). No picture is judged there. The reason is `stage`.

## The averages

| Average | What it is | Span |
|---|---|---|
| short | exponential average of `frame_score`. Each picture moves it by 2/13 of the gap. | 12 pictures (`SHORT_SPAN`) |
| print mean | average of `frame_score` over this print | capped at 310 pictures (`PRINT_SPAN`) |
| camera normal | average of `frame_score` over pictures read `clear` or `suspect` | capped at 7200 pictures (`CAMERA_SPAN`) |

- The camera normal is kept across prints and restarts. It is used only once it has 310 pictures
  (`CAMERA_MIN`). Before that the normal is 0, so `lift` equals the short average.
- `lift` = short average minus the normal in use.
- `print_lift` = print mean minus the normal in use.
- Pictures read `failing` do not update the camera normal.

## The trend rule and its edges

| Condition, checked in this order | State |
|---|---|
| fewer than 30 judged pictures in this job (`START_FRAMES`) | `starting` |
| `lift` > 0.78 (`HIGH`). Exactly 0.78 is not above it. | `failing` |
| 0.38 ≤ `lift` ≤ 0.78 and `lift` > 3.8 × `print_lift` (`RATIO`) | `failing` |
| `lift` < 0.38 (`LOW`). Exactly 0.38 is not below it. | `clear` |
| anything else | `suspect` |

## The latch

- The first `failing` from the trend sets the latch. It raises `failure_suspected` once.
- While the latch is set, a judged picture reads `failing`, whatever the trend says. In a pause, a stage or after three misses the state reads `not_watching`, and the latch stays set under it. `failure_suspected` is not raised again while it is set.
- The latch clears after six pictures in a row with `lift` under 0.38 (`RUN_FRAMES` = 6). Then the state reads
  `clear` and `failure_cleared` is raised.
- A new job clears the latch.

## Misses

- Misses count in a row. Any judged picture resets the count.
- Misses 1 and 2: the state stays as it was while it was watching. Otherwise the state reads `not_watching` with
  reason `waiting`.
- From the third miss in a row (`MISS_LIMIT` = 3), the state reads `not_watching` with the miss's reason.
- Within one job, `watch_lost` is raised once at that point and not again until `watch_restored`. A new job starts without that flag, so `watch_lost` can come again in a new job with no `watch_restored` before it.
- `watch_restored` is raised after six judged pictures in a row (`RUN_FRAMES` = 6) following a `watch_lost`.
- Idle reasons (`no_job`, `paused`, `stage`, `no_detector`, `no_camera`) reset the miss count. All of them except
  `stage` also start both runs again from zero (see Runs).
- `watch_off` is raised once per job for `no_detector` or `no_camera`.

## Runs

- A run is a count of pictures in a row, and there are two, each needing six. The judged run counts judged pictures; `watch_restored` needs six in a row after a `watch_lost`. The calm run counts pictures with `lift` under 0.38, and it counts only while the latch is set or while a failure told before a restart is still to be taken back; it clears both after six.
- A miss, a stale reading and every idle reason but `stage` start both runs again from zero. `stage` leaves them as they are.

## The stale rule

- While RUNNING, the watch is watching, or resting (`waiting`, `no_job`, `paused` or `stage`), and for over 60 s
  (`STALE_AFTER_S`) no picture was judged and no check renewed the rest: the answer reads `not_watching` with reason
  `stale`. A working watch renews a rest about every 10 s, so a long stage is never stale.
- The `watch_lost` alert with reason `stale` follows when the alert check runs.
- `layer_stall_minutes` and `telemetry_age_s` are separate: with no telemetry for 300 s (`TELEMETRY_STALE_S`), the stall
  count reads null, not 0.

## Timing inside a job

- The job's run id is settled once its name is known. If the name is empty for three ticks (`NAME_WAIT_TICKS`), the
  run is called `unnamed`.
- A new job starts the watch over: the averages, misses, latch, runs and alerts of the job are reset. The in-memory
  history is cleared. The camera normal is not reset.
- A server that starts again in the middle of a job starts the watch over too, but it knows what was told about this
  job. What is no longer so is taken back: `watch_restored` after six judged pictures in a row, `failure_cleared` after
  six calm ones, the first of them the 30th of the new count. What is still so is told again, so a second `watch_lost`
  or `failure_suspected` can come with nothing between.
- The history keeps the 360 newest rows (`HISTORY_ROWS`). Each row carries `ts`, `state`, `reason`, `lift`,
  `print_lift`, `frame_score` (null when the tick judged nothing), `surest` and `remaining_min`.
- `get_monitoring_series` leaves out null points. A tick that judged nothing is a gap, never a zero.

## Files it keeps

All files are in `~/.bambu-mcp/`. The name of the printer has its spaces replaced by `_`.

| File | Holds | When it is written |
|---|---|---|
| `failure_watch_<printer>.json` | the camera normal (mean and count), the last judged picture's numbers, the run record, whether the light was turned on for this run, and whether a loss or a failure was told and not yet taken back | in the same turn as the `.jpg`, at most every 60 s (`MEMORY_EVERY_S`), or at once when a write is forced |
| `job_health_<printer>.json` | the job's health record | about every 50 s (`HEALTH_EVERY_S`) while a job is active, and at once when the state or the reason changes |
| `failure_watch_<printer>.jpg` | the last judged picture with its boxes drawn | in the same turn as the `.json`, and only when a newer picture was judged |

The alert queue is in memory only. It is lost on restart.

## The answers from the tools

- `analyze_active_job` reports the watch's state, reason, stage, detail, judged count, `lift`, `print_lift` and
  `run_id`, and a fresh judgement of its own picture. The fresh picture is never fed to the watch.
- `open_job_state` shows the last judged picture. The watch keeps it until the next judged picture.
- A past reading (from an earlier job) is marked `past`. Check it before you say "now".
