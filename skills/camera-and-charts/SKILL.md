---
name: camera-and-charts
description: Printer camera, live view, images and charts. Load for "show me the printer", "take a picture" or snapshot or photo, "open the camera", live stream or video, "what does it look like", chamber light on or off, dark or glare frames, what the camera can see, the job state images, plate viewer or plate layout pages, telemetry charts or dashboard, temperature or fan history, monitoring series, gzip+base64 compressed replies, oversized image or data replies, and server ports or URLs.
---

# Camera and charts

Sibling skills: `print-watch` (the failure watch, the detectors), `printing` (start a print, plates and mapping),
`printer-state` (live temperatures, fans, stage, connection), `flow-tile-judge` (flow calibration photos),
`raw-commands` (G-code and MQTT).

## Which tool

| Need | Tool |
|---|---|
| A still that you look at | `get_snapshot` (returns a URL) |
| The human wants to watch live | `view_stream` |
| A live view URL without opening a browser | `start_stream` |
| Protocol, or is a stream already running | `get_stream_url` (starts nothing) |
| Free the camera and ports | `stop_stream` |
| Analyze a running print from a fresh frame | `analyze_active_job` (see `print-watch`) |
| Show the human the watch's last judged picture | `open_job_state` |
| Show the human a file's plates | `open_plate_viewer`, `open_plate_layout` |
| A plate image that you look at | `get_plate_thumbnail`, `get_plate_topview` |
| Show the human telemetry charts | `open_charts` |
| Numbers over time | `get_monitoring_history`, then `get_monitoring_series` |
| Ports and base URL | `get_server_info` |

"Show me" means open or hand over a URL. Never paste a `data_uri` to a person.

## The server may be on another machine

Every URL, file path and browser action belongs to the machine running the server.

- `path`, `paths`, `saved_path` and `output_path` are server files. You can read them only if you
  share that machine. Otherwise use the URL or the `data_uri`.
- Tools try to open a browser or viewer on the server. On a server with no desktop they open nothing and say
  `opened: false` or `opened: 0`. Even `opened: true` means the server's screen, not necessarily the user's.
  So always give the user the returned URL, or open it yourself on the user's machine.
- A URL that says `localhost` is right only on the server itself. From elsewhere, replace `localhost` with the
  host name you use to reach the server. The port must be reachable too.

## Get a still

1. Call `get_snapshot(name, resolution, quality, include_status)`. It returns `{"url": ...}` and captures nothing yet.
2. Fetch the URL into a file. It answers with JSON holding a base64 image, not raw JPEG, so never print it.
3. Decode to a file and open the file.

```bash
curl -s "$URL" -o snap.json
python3 -I -c 'import json,base64; d=json.load(open("snap.json")); u=d.pop("data_uri",None); u and open("snap.jpg","wb").write(base64.b64decode(u.split(",",1)[1])); print(d)'
```

The second line prints everything except the image, including `error` when the capture failed. Keys are sorted, so
`data_uri` comes before `saved_path`: a truncated dump loses the path.

While a stream is running, `GET <stream url>snapshot` returns the latest frame as plain `image/jpeg`
(503 while it has none). That is the shortest way to a JPEG file.

The JSON has `data_uri`, `saved_path`, `width`, `height`, `resolution`, `quality`, `protocol` (`rtsps` or
`tcp_tls`), `timestamp`, and `status` when `include_status=true` (state, progress, layers, temperatures, fans, HMS
errors, filament, speed, Wi-Fi). Use `status` when you need the picture and the numbers from the same moment.
`saved_path` is overwritten by the next call with the same parameters.

### Resolution and quality

| Profile | `resolution` | `quality` | Rough size | Use |
|---|---|---|---|---|
| native | `native` | 85 | 1 to 4 MB | measurement, calibration |
| high | `1080p` | 85 | 500 KB to 2 MB | fine detail |
| standard | `720p` | 75 | 200 to 400 KB | routine looks (ask for this) |
| low | `480p` | 65 | 80 to 150 KB | quick check |
| preview | `180p` | 55 | 20 to 40 KB | thumbnail |

- Allowed: `native`, `1080p`, `720p`, `480p`, `360p`, `180p`. `quality` is a whole number from 1 to 100.
  The defaults are `native` and 85, the largest, so pass `720p` and 75 for routine looks. Sizes are rough upper guides.
- Every setting but `native` is a box the frame is shrunk to fit. It keeps its shape and is never enlarged: a
  1680x1080 H2D frame at `720p` comes back 1120x720. Use `native` for anything you measure.
  `native` with quality 85 is the camera's own bytes.
- Never poll with `native`.

### Errors

| Where | Error | Do |
|---|---|---|
| tool | `not_connected` | Wrong name or printer not added. Check `get_configured_printers`. |
| tool | `invalid_resolution`, `invalid_quality` | Use the values above. |
| URL, HTTP 400 | `no_camera` | The model is not recognized as having a camera. Do not retry. |
| URL, HTTP 400 | `stream_failed` | Camera did not answer (`detail` says why). Check the printer is on and reachable, retry once. |
| URL | connection refused or timeout | Wrong host or port. See the section above and `get_server_info`. |

A still comes from the camera, not MQTT, so a paused MQTT session still gives a picture. Without a running stream each
fetch opens a new camera connection (15 s timeout for RTSPS, 30 s for TCP-TLS).

## Take a good still

1. Read `get_chamber_light(name)`. It is `{"on": bool}` from the first light node only, and `false` also means no
   report has arrived yet.
2. To change it: `set_chamber_light(name, on, user_permission=True)` with the user's go-ahead. It switches all the
   chamber light nodes together, or one alone with `node=`. After one alone, put all back with `node` empty. A read straight
   after can still show the old value.
3. After a light change wait at least 6 seconds, then take a still and throw it away. The camera's exposure is still
   adjusting.
4. Take the still you keep, then put the light back if you changed it.

| Situation | What helps |
|---|---|
| General viewing | Light on. |
| Glare, bright window, blue patch | Daylight through the glass door. Cover it or wait; it can change readings far more than the thing you measure. |
| A chamber lamp leaves a white patch on the part | `capture_photo` with `clear_glare` and a box around the part: it averages frames caught as the lamp goes off. See `flow-tile-judge`. |
| Comparing frames | Same light, same room light, same bed height, same resolution and quality. |
| Light reads off but the frame is not dark | Other sources reach the chamber. It is not a true dark frame. |
| Noisy detail | Average several stills. This does not add resolution. |

**Bed height.** On the H2D and other CoreXY machines the bed moves in Z and the toolhead does not, so bed height
decides what the camera sees. Calibration views are taken with the bed near the top (about Z 2). Moving it is a printer
write: there is no dedicated tool, only `send_gcode` with `user_permission=True` after the user agrees, and it is
refused during a print. Never move an axis on a printer that has not been homed, and never while something on the plate
or in the chamber could be hit. See `raw-commands`.

What the camera can and cannot show: read [references/camera.md](references/camera.md) before you judge a surface,
claim something is absent, or ask why part of the view is missing.

## Live view

`view_stream(name)` starts the stream if needed and opens it. `start_stream(name, port)` only starts it.
Both return `url`, `port`, `protocol`. A second call returns the running one and ignores `port`.

- The page shows live video at the camera's native size plus an overlay: state and speed badges, job name, progress,
  layers, times, temperatures, fans, filament, humidity, Wi-Fi, HMS links, door or lid warning, FPS gauge, plate
  preview (isometric and layout) while a print is active.
- On the same base URL: `snapshot` (JPEG), `status` (telemetry JSON), `stats` (input frame rate), `thumbnail`,
  `layout`, `job_state` (the failure watch's reading, its history and the printer's detectors, JSON) and `failure_picture` (its last judged picture as JPEG; 204 while there is none). The page's right-side FAILURE WATCH panel reads `job_state` about every 8 seconds and shows `failure_picture`.
- **The stream page listens on all network interfaces with no authentication.** Anyone who can reach the port sees
  video and job data. Say so when you hand the URL over, and `stop_stream` when done.
- **Lifetime.** An RTSPS stream stops itself 10 s after the last video viewer leaves, and never does if no viewer
  attached. A TCP-TLS stream (A1, P1) runs until `stop_stream`. A server restart ends all. If the page is dead,
  call `view_stream` again.
- The server holds one camera session per stream. Other clients of the same camera can run alongside it.
- `start_stream` errors: `no_camera`, `stream_failed` (the relay has 20 s to start; `detail` says why),
  `not_connected`. `stop_stream` returns `{"stopped": false}` when nothing was running.
- `get_stream_url` returns `protocol`, `streaming`, `local_mjpeg_url` (the page URL, old key name) and, for RTSPS,
  `rtsps_url` with the password masked. An external player needs the printer's access code from the user.

## Job state images

`open_job_state(name)` shows the failure watch's last judged picture in the desktop viewer. It captures nothing new
and judges nothing. It returns `opened` (1 when a desktop opened it), `urls` (give these to the user), `paths`, and
the watch's `state`, `reason` and `lift`, with the picture's `frame_score`, `judged_at`, `job_name` and `past`.

- `past: true` means the picture is from an earlier job. Say so. It stays until the watch judges the next picture, so a `past` picture can be from a job that has ended.
- `no_result`: the watch has judged no picture yet for this printer. It judges only while RUNNING. Retry shortly.
- `unsafe_output_path`: the file path is a symbolic link or resolves outside /tmp. Nothing was written.
- `write_failed`: the file could not be written, for example on a full disk. `detail` says why.

`analyze_active_job(name, categories)` takes a fresh picture and returns the watch's reading with its own judgement
of that picture. `categories` takes letters, upper or lower case, default `["X"]`:

- `X`: `picture_jpg`, the picture with its boxes drawn.
- `C`: `raw_jpg`, the camera's own JPEG.
- `P`: `project_thumbnail_png` and `project_layout_png`, the job's plate pictures.

A letter other than X, C or P is `invalid_category`, and nothing is taken. The pictures are base64 `data:` URIs.
Decode one to a file before you look at it. The meaning of the numbers is in `print-watch`.

## Plate pages and plate images

For a `.3mf` on the printer's SD card (`file_path` is its full SD path).

| Tool | Gives |
|---|---|
| `open_plate_viewer(name, file_path, target_plate)` | HTML page of every plate: isometric, top-down, layout. Returns `url`, `plates`. |
| `open_plate_layout(name, file_path, plate_num)` | One annotated top-down PNG. Returns `url`, `objects`, `unique_parts`, `bed_mm`. Counts include the wipe tower. |
| `get_plate_thumbnail`, `get_plate_topview` | `data_uri` JPEG. `quality` `preview` (max 320x180), `standard` (max 640x360, default), `full`. Aspect kept. |

- `url` can be null when the REST API is not running. Use the viewer (not the raw image tools) to confirm a plate
  before a print.
- To avoid base64, fetch `/api/plate_thumbnail?printer=<name>&file=<path>&plate=<n>&quality=standard` (or
  `plate_topview`), which returns a JPEG. Percent-encode the values.
- An absent `plate_num` silently renders another plate while echoing your number. Check the file's plate list first
  (see `printing`).
- The first read may download the file from the printer, which takes a while.

## Charts and history

`open_charts(name)` builds a dashboard: temperatures, fans, **Failure Reading**, **Failure drivers**, camera
view of the plate and AMS remaining. The plate is drawn from the lens fit for the printer's model, and says
`No camera fit for this printer` when there is none. It returns `url` (live, refreshes every 30 s) and
`output_path`. Give the user the `url`.

- **Failure Reading** plots `frame_score`, `lift` and the time left in minutes over time. A gap is a tick that
  judged nothing. The title reads `Failure Reading. Now: <state>`, with ` (<reason>)` after it when there is a
  reason, and `Now: none` with no watch. When the last judged picture is from an ended job and rows are drawn, it
  reads `Failure Reading. Past job: <job name>. Now: <state>`, the job name cut at 60 characters.
- **Failure drivers** is a five-arm spider chart of the last judged picture: SCORE, LIFT, RISE, SUREST BOX and
  LASTING. Beside it is the print state pie, titled `Print State Durations. This session` beside a past shape
  because it counts every job since the server started. The drivers title reads `Failure drivers. Past job` for a
  shape from an ended job, and `Failure drivers. Now: <state>` otherwise (`Now: none` with no watch). With no
  shape, the panel says the state and the reason in words. Do not call `render_charts_html` or
  `render_charts_panels` yourself: each is several hundred KB of SVG.

For numbers, start with the summary, then pull one field. Fields, limits and traps:
[references/history.md](references/history.md), read it before you interpret a series.

| Tool | The URL gives |
|---|---|
| `get_monitoring_history(name)` | `summary` per field (count, min, max, avg, last) and state durations. Start here. |
| `get_monitoring_series(name, field)` | One field, about 120K characters. |
| `get_monitoring_history(name, raw=True)` | All series plus health records, about 280K characters. |
| `get_monitoring_data(name)` | All series, no health records, about 280K characters. |

All four return a URL, served as plain JSON. Save it (`curl -s "$URL" -o series.json`), then query the file with `jq`.

## Big and compressed replies

- Camera and history tools return URLs or `data_uri` values: always go through a file.
- Some other tools (for example `get_printer_state`, `list_sdcard_files`, `get_filament_catalog`) wrap a reply over
  300 characters as `{"compressed": true, "encoding": "gzip+base64", "original_size_bytes", "compressed_size_bytes",
  "data"}`. Image replies are never wrapped. Decode the saved reply:

```bash
python3 -I -c 'import json,base64,gzip,sys; r=json.load(open(sys.argv[1])); print(json.dumps(json.loads(gzip.decompress(base64.b64decode(r["data"])))))' reply.json
```

## Server, ports and access

`get_server_info()` returns `api_port`, `api_url`, `pool_start`, `pool_end`, `pool_size`, `pool_available`,
`pool_claimed`, `stream_count`, `streams` (`{name: {port, url}}`) and `alert_plugins` (one row per alert plug-in,
`[]` when the alert plug-in setting is unset).

- The REST API, stream pages and camera relays share one pool, 49152 to 49351 unless the server is set otherwise.
  Never assume a port; read it.
- API docs: `<api_url>/docs`.
- A server with an admin token requires `Authorization: Bearer <token>` on MCP tool calls, REST writes and the log and
  file-transfer reads. Snapshot, chart, plate and history reads stay open. An HTTP 403 means the token is missing.
