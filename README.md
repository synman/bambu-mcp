# Bambu Lab MCP Server

**Version: 2.0.4** · Follows [Semantic Versioning](https://semver.org/)

An MCP (Model Context Protocol) server that lets AI agents monitor and control Bambu Lab 3D
printers. It is built on [bambu-printer-manager](https://github.com/synman/bambu-printer-manager)
and keeps one live MQTT session per printer. The same process serves a REST API and live
camera streams. A container is optional.

**Documentation:** <https://synman.github.io/bambu-printer-manager/bambu-mcp/>, with the full
MCP tool reference and REST API reference.

---

## Features

- MCP tools for discovery, state, print control, climate, filament and AMS, nozzles,
  detectors, files, camera, alerts and charts. Every tool carries a title and read-only,
  destructive, idempotent and open-world annotations.
- Write protection: every state-changing tool refuses unless called with `user_permission=True`,
  and tools that would disturb a print refuse while the printer is printing.
- A REST API over the same sessions, with a Swagger UI at `/api/docs`.
- Live camera streams for every model through the bambu-mse-stream relay: RTSPS H.264 passed
  through for X1, P2S and H2 series, TLS port 6000 stills encoded once for A1 and P1, played in
  the browser as fragmented MP4 (Media Source Extensions).
- A print failure watch: while a print runs, a detector you run beside the server judges its
  camera pictures, and the watch reports what it sees. It never pauses or stops a print. See
  [Print failure watch](#print-failure-watch).
- Printer credentials encrypted at rest with AES-256-GCM, keychain-backed master key.
- Eleven skills that teach an agent to use the tools and read the results: `printing`, `print-watch`,
  `printer-state`, `filament`, `camera-and-charts`, `raw-commands`, `flow-tile-judge`, `print-flaw-tune`, `temperature-tower`, `purge-tune` and `cad-design` (design a part, check its model and slice it). A client that
  supports the MCP Skills extension loads them itself (mcp 2.4 or later). `get_skill` reads them on any client.
  Set `BAMBU_MCP_SERVE_SKILLS=0` when a plugin delivers the skills, so the server serves none of them. The
  default serves them, and `get_skill` works either way.
- Flow calibration photos from any camera: the server grades the photo first, then scores the tiles or
  the max flow tower and builds a report page. From several photos it takes the lamp light out and ranks
  a plate, a speed plate it builds itself included. For the printer's own camera it can place the tiles where that
  camera sees best and clear the lamp's glare off them.
- One error shape: a tool that fails returns `{"error": "<reason>"}`, the same in the reply's text and
  in its structured half. A call with a missing or wrong-typed argument never reaches the tool: the
  MCP SDK refuses it with its own error.
- 4 `bambu://rules/*` resources, a `bambu://alerts/{name}` alert feed and one prompt,
  `bambu_system_context`.

> **Security:** the REST API and camera streams listen on all network interfaces. Without an
> admin token everything is open. With one, every MCP tool call, every REST write and the log and file
> transfer routes need it, and other REST reads and the camera pages stay open. Run bambu-mcp only on a
> trusted network.

---

## Installation

### Prerequisites

- Python 3.12+
- LAN access to your printers

### Setup

```bash
git clone https://github.com/synman/bambu-mcp.git
cd bambu-mcp
python3 make.py
```

`make.py` creates `.venv/` inside the project and installs the package with all dependencies.
Run it again after any upstream dependency change.

### Add your first printer

1. **Discover**: call `discover_printers()` to find printers on your network by SSDP.
2. **Get access code**: on the printer touchscreen, Settings, Network, Access Code.
3. **Add**: call `add_printer(...)` with the name, IP, serial and access code, and
   `user_permission=True`.
4. **Verify**: call `get_printer_state(name="myprinter")`.

---

## Install as a Claude Code plugin

To run the printer server on this computer:

```bash
claude plugin marketplace add synman/bambu-mcp
claude plugin install bambu-mcp@bambu-mcp --config mode=local
```

If a bambu-mcp server already runs elsewhere, do not install with `mode=local`. Install in remote
mode as shown under "Use a server that already runs" below.

- Needs Python 3.12 or later and `git` on PATH (the printer library installs from GitHub).
- The first start builds a virtual environment in the plugin's data folder and installs the
  server's dependencies from `pyproject.toml`, which can take minutes. If the server does not come up, start Claude Code with `MCP_TIMEOUT=300000`, or build
  the environment first with `BAMBU_MCP_MODE=local python3 plugin_launch.py --setup --data <the plugin's data folder>`.
- An install from before 1.23.0 that has no `Server address` stops after the update until its `Mode`
  is set to `local`, with `claude plugin configure bambu-mcp@bambu-mcp` or the `/plugin` screen.
- Printers are added in chat with `add_printer`.
- Printer state stays in `~/.bambu-mcp`. The log and uploaded files move to the plugin's data folder.

### Use a server that already runs

The plugin has a `Mode` setting. `local` runs the printer server on this computer. `remote`, or a
`Server address` with no mode, uses a server that already runs. With neither set the plugin stops
with a message and starts nothing, so a lost setting can never start a second server on the same
printers.

To use a server that already runs elsewhere, install with its MCP address:

```bash
claude plugin marketplace add synman/bambu-mcp
claude plugin install bambu-mcp@bambu-mcp --config mode=remote --config server_url=https://printers.example.com/mcp
```

Then set `Server token` to that server's admin token, with `claude plugin configure bambu-mcp@bambu-mcp`
or the `/plugin` screen. The same two ways change `Mode` and `Server address` later. In `local` mode
the address and the token are not used.

In remote mode the plugin starts nothing local, holds no printer session, and passes tool calls to that server.
Never run both against the same printers, since each server holds its own session to every printer.

## Client Configuration

### Claude Desktop

Merge the `"bambu-mcp"` entry from `config/claude_desktop.example.json` into
`~/Library/Application Support/Claude/claude_desktop_config.json`, replacing `<install-dir>`.

### GitHub Copilot CLI

Merge `config/copilot_mcp.example.json` into your Copilot MCP configuration.

### Streamable HTTP

Run `.venv/bin/python3 server.py --transport streamable-http` and point the client at
`http://127.0.0.1:25099/mcp`. Running it as a supervised daemon or a container:
`docs/operators-guide.md`. To listen beyond this machine you must set an admin token.

---

## Tools

<!-- gen_docs:tools:begin -->
127 tools (64 read-only, 63 write) and 90 REST routes. Full reference: [bambu-mcp docs](https://synman.github.io/bambu-printer-manager/bambu-mcp/).

| Category | Tools |
|---|---|
| [Printer State](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/state/) | `get_ams_status`, `get_capabilities`, `get_fan_speeds`, `get_hms_errors`, `get_job_info`, `get_print_progress`, `get_printer_info`, `get_printer_state`, `get_spool_info`, `get_temperatures`, `get_wifi_signal` |
| [Print Control](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/print-control/) | `clear_print_error`, `pause_print`, `resume_print`, `select_extrusion_calibration`, `send_gcode`, `set_print_option`, `set_print_speed`, `skip_objects`, `stop_print` |
| [Climate](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/climate/) | `get_chamber_light`, `get_climate`, `set_bed_temp`, `set_chamber_light`, `set_chamber_temp`, `set_fan_speed`, `set_nozzle_temp` |
| [Filament & AMS](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/filament/) | `calibrate_ams_remaining`, `get_ams_units`, `get_external_spool`, `get_extrusion_calibrations`, `get_filament_catalog`, `load_filament`, `send_ams_control_command`, `set_ams_filament_setting`, `set_ams_user_setting`, `start_ams_dryer`, `stop_ams_dryer`, `unload_filament` |
| [Nozzles](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/nozzle/) | `get_nozzle_info`, `refresh_nozzles`, `set_nozzle_config`, `swap_tool` |
| [Detectors](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/detectors/) | `get_detector_settings`, `set_air_printing_detection`, `set_buildplate_marker_detection`, `set_first_layer_inspection`, `set_nozzle_clumping_detection`, `set_purge_chute_detection`, `set_spaghetti_detection` |
| [Printer Management](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/management/) | `add_printer`, `disconnect_printer`, `get_configured_printers`, `get_printer_connection_status`, `remove_printer`, `start_printer`, `update_printer_credentials` |
| [Files](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/files/) | `create_folder`, `delete_file`, `download_file`, `get_3mf_entry_by_id`, `get_3mf_entry_by_name`, `get_all_project_info`, `get_current_job_project_info`, `get_file_info`, `get_plate_thumbnail`, `get_plate_topview`, `get_project_info`, `list_sdcard_files`, `open_plate_layout`, `open_plate_viewer`, `preview_ams_mapping`, `print_file`, `refresh_sdcard`, `rename_sdcard_file`, `upload_file` |
| [System](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/system/) | `dump_log`, `force_state_refresh`, `get_firmware_version`, `get_server_info`, `get_session_status`, `get_user_pref`, `pause_mqtt_session`, `rename_printer`, `resume_mqtt_session`, `set_print_options`, `set_user_pref`, `trigger_printer_refresh`, `truncate_log` |
| [Discovery](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/discovery/) | `discover_printers` |
| [Raw Commands](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/commands/) | `send_mqtt_command` |
| [Camera](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/camera/) | `analyze_active_job`, `get_stream_url`, `open_job_state`, `start_stream`, `stop_stream`, `view_stream` |
| [Alerts](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/notifications/) | `get_pending_alerts` |
| [Snapshots & Monitoring Data](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/snapshots/) | `get_monitoring_data`, `get_monitoring_history`, `get_monitoring_series`, `get_snapshot` |
| [Charts](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/charts/) | `open_charts`, `render_charts_html`, `render_charts_panels` |
| [Calibration Photos](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/calibration-photos/) | `capture_photo`, `compare_flow_tile_photos`, `judge_flow_tiles`, `judge_flow_tower`, `rank_flow_tiles` |
| [Plate Check](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/plate-check/) | `check_plate` |
| [Print Tuning](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/print-tuning/) | `apply_slice_settings`, `build_flow_rate_tiles`, `build_flow_speed_tiles`, `build_purge_strips`, `compare_gcode_stops`, `judge_purge_strips`, `plan_calibration_tower`, `ramp_flow_tower`, `rank_temperature_tower`, `read_flow_tower`, `read_purge`, `read_temperature_tower`, `set_purge_volumes` |
| [Skills](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/skills/) | `get_skill` |
| [Spot Check](https://synman.github.io/bambu-printer-manager/bambu-mcp/tools/spot-check/) | `finish_spot_check`, `start_spot_check` |
<!-- gen_docs:tools:end -->

---

## Architecture

```
bambu-mcp/
├── server.py            ← Entry point: tools, resources, prompt, startup
├── sdk.py               ← The one module that knows the MCP SDK version; wraps every tool
├── admin_gate.py        ← Admin token check for the MCP mount and REST writes
├── public_url.py        ← Links the server hands out, and whether it has a desktop
├── Dockerfile, deploy/  ← Container image and an example compose file
├── api_server.py        ← REST API and OpenAPI document
├── session_manager.py   ← Persistent BambuPrinter MQTT sessions
├── data_collector.py    ← Telemetry history per printer
├── notifications.py     ← State-change alert queue
├── alert_outlet.py      ← Alert plug-ins: trusted folders that get alerts (see the operators guide)
├── secrets_store.py     ← AES-256-GCM secrets store
├── auth.py              ← Printer credential CRUD on top of secrets_store
├── job_project.py       ← Running job's resolved .3mf path per printer
├── port_pool.py         ← Shared port pool for the REST API and camera streams
├── daemon_port.py       ← Streamable HTTP port and singleton handling
├── gen_docs.py          ← Generates the published docs pages and the Tools section above
├── make.py              ← Cross-platform venv installer
├── camera/              ← camera relay, stream page, RTSPS and TCP-TLS clients, job monitor and failure watch
├── bench/               ← Measures the failure detector on public photos of failed prints
├── calibration/         ← Calibration scripts. `bed_fit.py` checks the lens fit on your pictures, and refits it
├── photo/               ← Calibration photo standard, tile and tower scoring, report pages
├── skills/              ← One folder per served skill, each with a SKILL.md
├── tools/               ← Tool modules, plus _registry.py (registration and annotations)
├── resources/rules.py   ← bambu://rules/* readers (redacted)
├── prompts/context.py   ← bambu_system_context prompt
├── docs/                ← Operators guide, LAN file tunnel protocol, site overview source
└── config/              ← Example client configs and settings template
```

Trusted folders can receive every alert through `BAMBU_MCP_ALERT_PLUGINS`; see [Alert plug-ins](docs/operators-guide.md#alert-plug-ins).

## Print failure watch

While a print runs, the server takes a picture from the printer's camera about every 10 seconds. A
detector that you run beside the server judges each one. From the scores the server works out how the
print is going, and raises an alert when it looks like it is failing. The watch never pauses or stops a
print.

### What it needs

The detector is the one from the Obico project. Run it as its own container, from its own image, under
the AGPL-3.0 licence of that project. This server holds none of its code. The example in
`deploy/compose.example.yaml` shows it as an optional service.

- Image: `ghcr.io/thespaghettidetective/obico-ml-api-cpu:2026.12.28-g49d1f0d6@sha256:5c2583a77b6afb701d0d26927d6e8ef023222463fe0e80545beb834e70861da1`.
  It is pinned because another model moves the scores the alert limits were measured on.
- It listens on port 3333 in the container. Its health page is `/hc/`, and its body is `ok` when the
  model is loaded. Loading can take over two minutes.
- It takes its token from the environment variable `ML_API_TOKEN`. With that empty, it answers anyone
  who can reach it.
- It fetches each picture from this server itself, and gives up when the connection takes over
  0.1 seconds. So it must run close by: on the same machine or on the same wired network.
- It needs about 1 GB of memory and 4 CPU cores at most. One picture takes about half a second on a desktop CPU.

Two settings on this server turn the watch on:

- `BAMBU_MCP_DETECTOR_URL`: the address of the detector, for example `http://127.0.0.1:25200`.
- `BAMBU_MCP_DETECTOR_TOKEN_FILE`: a file that holds the detector's token. It must be the same value
  as the detector's `ML_API_TOKEN`.

The detector must be able to reach this server at `BAMBU_MCP_PUBLIC_HOST` on the REST port, because it
fetches each picture from there. When it cannot, the watch reads `not_watching` with the reason
`detector_down` after three pictures in a row that it could not judge, and the `watch_lost` alert is
raised. With `BAMBU_MCP_DETECTOR_URL` unset, the reason is `no_detector`, and there is no failure watch.

### The states

- `not_watching`: no judgement now. The reason says why, for example `waiting`, `no_job`, `paused`,
  `stage`, `no_detector`, `no_camera`, `no_picture`, `too_dark`, `same_picture`, `detector_down`,
  `light_off` or `stale`.
- `starting`: the first 29 judged pictures of the job.
- `clear`: the trend is low. The trend is the average score of the recent pictures, less what this
  camera usually scores.
- `suspect`: the trend is between the two limits, and not far above this print's own average.
- `failing`: the trend is over the high limit, or it is between the two and far above this print's own
  average. It stays `failing` until the trend has been low for six judged pictures in a row.

The alerts are `failure_suspected` (when the watch first reads `failing`), `failure_cleared`,
`watch_lost`, `watch_restored`, `watch_off` (no detector or no camera) and `light_turned_on`.

### What it cannot do

- It knows only a tangle of loose filament. A part that came loose, a layer shift, a clog or printing in
  the air can give no score at all, and then the state reads `clear`. Keep the printer's own detectors on.
- It knows no cause. A `failing` reading says the picture looks like a tangle, not why.
- It can miss a tangle, above all a small one: see `bench/README.md` for the counts.
- On a printer with no lens fit, every box counts, because the server cannot tell which boxes are on the bed.
- With no detector set, there is no failure watch at all.

### Spot checks

A spot check confirms or drops one spot that someone already marked on a photo, and it can confirm
only on a printer whose bed slides, such as the A1 and the A1 mini.

## Logging

Every module logs under one name, `bambu_mcp`. Lines go to the log file (`BAMBU_MCP_LOG_FILE`), and
warnings and errors also go to stderr. No line holds an access code, a printer serial or a camera url.

| Setting | What it does | Default |
|---|---|---|
| `BAMBU_MCP_LOG_LEVEL` | the level at start: `DEBUG`, `INFO` or `WARNING` | `INFO` |
| `BAMBU_MCP_LOG_SWITCH` | path of the switch file that changes the level on a running server | `~/.bambu-mcp/log-switch` |
| `BAMBU_MCP_LOG_MAX_BYTES` | size at which the log file rotates | `10485760` (10 MiB) |
| `BAMBU_MCP_LOG_KEEP` | how many rotated files are kept, gzipped, as `<log file>.1.gz` and up | `5` |
| `BAMBU_MCP_LOG_MAX_DAYS` | age in days after which a rotated file is deleted | `14` |

The log never grows past its bound: at most the live file plus the kept files, each under the size cap. A
rotated file is deleted when it passes the age, checked at start, at each rotation and once a day. A
bound that is not a whole number above 0 is ignored with one WARNING, and the default is used. A line
break inside a logged value is written as the text `\n`, so one event is always one line. A switch line
may name the server's own loggers and `bpm`, and no other library.

Flip the level with no restart:

```bash
echo DEBUG > "$BAMBU_MCP_LOG_SWITCH"            # the server's own lines, for 60 minutes
echo "DEBUG bpm until=2026-01-31T18:00" > "$BAMBU_MCP_LOG_SWITCH"   # one library, until a set time (UTC)
rm "$BAMBU_MCP_LOG_SWITCH"                      # back to the start level
```

The server reads the file on the next tool call or HTTP request. The switch can never hide a warning
or an error, and it writes one WARNING line for every change. `POST /api/set_log_level` and the
`SIGUSR1` and `SIGUSR2` signals still work: see `docs/operators-guide.md`.

---

## Versioning

The version of record is `__version__` in `server.py`, plain semver with no suffix. `pyproject.toml`
repeats it, and so does the README header line, which `python make.py version-sync` refreshes.
`test_version.py` fails when one of the three differs. The MCP `initialize` response reports it
as `serverInfo.version`. The REST OpenAPI `info.version` and the mDNS record read the same constant.
Nothing derives it from package metadata.

Raise it by hand with every change to a serving file:

- MAJOR: a tool removed or renamed, or a parameter or return shape changed incompatibly.
- MINOR: a tool or behaviour added.
- PATCH: a fix, hardening, or a wording change to a tool description, docstring or the server instructions.

Tests, docs, config, `bench/`, `calibration/` and the standalone scripts (`make.py`, `gen_docs.py`, `run_tests.py`,
`smoke_test.py`, `thermal_snapshot_monitor.py`) need no bump. `SERVING` in
`hooks/version_bump_gate.py` lists the files that do: the top-level modules the daemon imports
and every `.py` under `tools/`, `camera/`, `prompts/` and `resources/`. A pre-commit gate blocks a commit that stages
one while `__version__` is unchanged against HEAD. Install it once per clone:
`python3 hooks/version_bump_gate.py --install`. The steps to release a change, and to read the
version back from the running daemon, are in `docs/operators-guide.md` — Release a change.

---

## Dependencies

bambu-mcp consumes the libraries below and names them here so the set is known. It carries
nothing about the programs that consume it.

Declared in `pyproject.toml`:

| Package | Used for |
|---|---|
| `bambu-printer-manager` | the printer sessions: MQTT, FTPS and state (the one Bambu-specific dependency) |
| `mcp` | the MCP server and its streamable-http transport |
| `flask`, `flask-cors` | the REST API |
| `av`, `pillow`, `numpy` | camera frames, stills and the job-health image analysis |
| `matplotlib` | the chart tools (`tools/charts.py`) and the camera coordinate transform |
| `cryptography`, `keyring` | the encrypted printer-credential file and its master key |
| `zeroconf` | the mDNS record that advertises the API |
| `setproctitle` | the process title |

Used through a declared package, so not declared again: `pydantic`, `starlette` and `uvicorn`
(through `mcp`, for alert models and the HTTP mount) and `webcolors` (through
`bambu-printer-manager`, for filament colour names).

Standalone scripts only, not installed with the server: `scipy`
(`thermal_snapshot_monitor.py`) and `pyarrow` (`bench/photos.py`, for one of its two photo sets).

Outside programs, needed only by the `cad-design` skill and installed by no step here:

| Program | Used for |
|---|---|
| PythonSCAD or OpenSCAD | rendering a model. The skill's install script builds PythonSCAD on an Apple Silicon Mac with Homebrew and `git`, about 500 MB: `skills/cad-design/references/pythonscad-build.md` |
| Bambu Studio or OrcaSlicer | slicing a checked part: `skills/cad-design/references/slicing.md` |

`test_dependencies.py` enforces the package lists above. A third-party import in a Python file that git
tracks or does not ignore fails it unless it is declared, listed above or in that test. So does a
declared package that nothing imports.

---

## License, credits and privacy

bambu-mcp is MIT licensed. See [LICENSE](LICENSE), [CREDITS.md](CREDITS.md) and [PRIVACY.md](PRIVACY.md).

## Documentation

- Published docs: <https://synman.github.io/bambu-printer-manager/bambu-mcp/>. The pages are
  generated by `gen_docs.py` from the tool docstrings, `api_server.py` and
  `docs/site/overview.md`. After changing any of those, run
  `.venv/bin/python3 gen_docs.py ../bambu-printer-manager/docs/bambu-mcp` and commit the
  regenerated pages in bambu-printer-manager. `test_gen_docs.py` fails while the pages in a
  bambu-printer-manager checkout beside this one differ from the code.
- `docs/operators-guide.md`: daemon administration, restarts, logging and ports.
- `docs/lan-file-tunnel-protocol.md`: the port 6000 LAN file tunnel on H2-series, P2S and X2D.
