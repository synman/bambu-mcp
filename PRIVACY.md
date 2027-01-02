# Privacy

This file says what bambu-mcp stores, what it connects to, what it exposes on
your network, and what it sends. Each statement matches the code in this repo.

## What it stores on your machine

Most state goes in `~/.bambu-mcp`:

- Printer credentials: `secrets.enc`, encrypted with AES-256-GCM. The key is
  kept in the OS keychain, or in `master.key` in the same folder when no
  keychain is available. An environment variable can supply the key instead.
- Printers you disconnected: `connection_<printer>.json`. Printers that are
  connected have no file.
- Your preferences: `user_prefs.json`.
- The running job's project path: `active_project_<printer>.json`, removed
  when the job ends.
- The last job-health reading of each printer: `job_health_<printer>.json`. It
  holds the watch's state and reason, its lift and frame score, the run ID, a
  time stamp, the layer stall in minutes and the age of the telemetry.
- The failure watch of each printer: `failure_watch_<printer>.json`, which holds
  the camera average, the last judged reading, the run and which warnings were
  told about it, and `failure_watch_<printer>.jpg`, the last judged picture with
  its boxes drawn on it. The picture stays until the next judged picture of that
  printer replaces it.
- Plate images for the stream page: `plate_thumb_<printer>.png` and
  `plate_layout_<printer>.png`.
- The daemon's port and process ID: `daemon.port` and `daemon.pid`. These are
  written only in streamable HTTP mode (`server.py`).
- The largest response size seen so far: `response_size_tracker.json`. The
  file is rewritten each time a response is larger than every response before it.
- The log level switch: `log-switch`, unless `BAMBU_MCP_LOG_SWITCH` names
  another path.

Four things are stored outside that folder:

- The server log, `bambu-mcp.log`, in the install folder. The environment
  variable `BAMBU_MCP_LOG_FILE` can name another path.
- Uploaded files, in an `uploads` folder beside the code. The environment
  variable `BAMBU_MCP_UPLOADS_DIR` can name another folder. Installed as a
  Claude Code plugin, the log and the uploads go in the plugin's data folder.
- The MCP client file `~/.copilot/mcp-config.json`. The server writes the
  `MAX_MCP_OUTPUT_TOKENS` entry in it only when a response sets a new largest
  size and a quarter of that size in characters, rounded up, is more than the
  token limit the server started with. The new value takes effect at the next
  restart.
- Pictures and pages the tools make for you to look at, in `/tmp`, the folder
  `public_url.py` names: calibration photos and their report pages, plate
  pictures, the last judged picture, the charts page and the spot check's
  pictures. The REST API serves all of them but the charts page at
  `/api/generated` to anyone who can reach it and knows the file name. A spot check removes nothing when it
  ends. Its pictures are removed when a later spot check starts on the same
  printer, and when a spot check cannot start or cannot record its answer.

## What it connects to

- Your own printers on the local network. The server opens MQTT, FTPS and
  camera sessions to each printer you add, using the address, serial number
  and access code you gave it.
- The local network, through mDNS. The server advertises a `_bambu-mcp._tcp`
  service with its version, the API address and the names of your printers.
  The REST API registers it when the API starts, in every mode that starts
  the API (see below).
- The API docs page loads Swagger UI files from `unpkg.com` in the browser
  that opens it. The server does not make that request itself.
- In streamable HTTP mode only, the daemon's health check calls the REST API
  on `127.0.0.1`.
- The print failure detector, set by `BAMBU_MCP_DETECTOR_URL`. When a detector
  address is set, camera pictures of a running print are fetched by that
  detector, about one every 10 seconds, from a one-use address on this server.
  With no address set, none are.

Other than these, the shipped Python files contact no host. Every other
web address in them is `localhost`, `127.0.0.1` or `0.0.0.0`, or is a link in a
docstring that the code does not open.

## What it exposes on your network

Which listeners open depends on the transport the server is started with.

- Stdio mode (the default): the REST API opens. A camera stream server and its
  relay open only when a stream is started. No daemon port opens.
- Streamable HTTP mode: the same REST API and camera listeners, plus the daemon
  port that serves the MCP tools.
- The `sse` transport is neither of these. This file does not cover its listener.

### REST API

- Address: all interfaces (`0.0.0.0`), on a port from the shared pool that
  starts at 49152 (`api_server.py`, `port_pool.py`). It starts at server
  startup in both stdio and streamable HTTP mode (`server.py`).
- With no admin token set (`BAMBU_MCP_ADMIN_TOKEN_SHA256` empty), nothing is
  gated. Anyone who can reach the port can read and write (`admin_gate.py`).
- With an admin token set, every write (any method other than GET, HEAD or
  OPTIONS) needs `Authorization: Bearer <token>`. So do three GET routes:
  `/api/dump_log`, `/api/upload_file_to_host` and `/api/download_file_from_printer`
  (`admin_gate.py`). A request without the token is refused with HTTP 403
  (`api_server.py`).
- Other GET routes stay open on the network, without a token. They return
  printer data, for example charts, camera stills and plate images
  (`admin_gate.py`).
- `/api/detector_frame` is a GET route, so it stays open like the others. It
  answers only the one-use key of a picture the server holds for the detector,
  for 30 seconds, and each picture once (`api_server.py`, `camera/detector.py`).

### Camera stream server

- Address: all interfaces. It binds `("", port)` (`camera/mjpeg_server.py`),
  on a port from the shared pool. One server runs for each printer whose
  stream is started, in either mode. `tools/camera.py` says it listens on all
  network interfaces.
- Authentication: none. `camera/mjpeg_server.py` checks no Authorization header,
  and `tools/camera.py` says it has NO authentication.
- Anyone on the network who can reach the port can read:
  - the live video (`/stream.mp4`) and still frames (`/snapshot`, `/thumbnail`,
    `/layout`, `/failure_picture`) (`camera/mjpeg_server.py`);
  - the job state (`/status`, `/job_state`), which holds the job name,
    temperatures, fan speeds and HMS errors (`tools/camera.py`);
  - the relay's statistics (`/stats`) (`camera/mjpeg_server.py`).
- Anyone who can reach the port can also call `/open`, which opens a browser
  window on the host machine (`camera/mjpeg_server.py`).
- The server stops at `stop_stream`, or on auto-stop for RTSPS printers only
  (`tools/camera.py`).

### Camera relay

- Address: `127.0.0.1` only. The server starts it with `--bind 127.0.0.1`
  (`camera/mse_relay.py`), and its own default is also `127.0.0.1`
  (`camera/mse_relay_server.py`).
- Only this machine can reach it. It holds the camera session to the printer
  (`tools/camera.py`), and the stream server above proxies its routes to
  the network (`camera/mjpeg_server.py`).

### Daemon port (streamable HTTP mode only)

- Address: `127.0.0.1` by default. The environment variable `BAMBU_MCP_HOST`
  names another address (`daemon_port.py`). Default port `25099`
  (`daemon_port.py`).
- A non-loopback address is refused unless `BAMBU_MCP_ADMIN_TOKEN_SHA256` is
  set (`server.py`, `admin_gate.py`).
- With an admin token set, every MCP tool call needs the bearer token, reads
  included, because the reads return logs and printers' addresses
  (`admin_gate.py`). `/healthz` stays open (`admin_gate.py`).
- The MCP mount accepts requests whose host name is this machine's public
  name, the names in `BAMBU_MCP_ALLOWED_HOSTS`, `127.0.0.1` or `localhost`
  (`server.py`).

## Usage statistics and calls home

The server sends no usage statistics and makes no call home. A search of the
shipped Python files found no analytics, telemetry or reporting code.

## Installed as a Claude Code plugin

- The prompt hook (`hooks/design_trigger.py`) is handed each prompt you send,
  by Claude Code. It looks for a few design phrases in the first 20,000
  characters and may add two lines of context that point at the `cad-design`
  skill. It stores nothing, writes no file and contacts no host.
- The closing hook (`hooks/closing_check.py`) is handed the last message of each
  turn and the path of the session's transcript. It reads the end of that file
  only to see whether this plugin's printer tools were used. It may ask Claude
  once to check the plate by camera instead of asking you to. It stores nothing,
  writes no file and contacts no host.
- The launcher (`plugin_launch.py`) builds a Python virtual environment in the
  plugin's data folder, with a lock file beside it. See Installing below for
  what it downloads.
- In remote mode (`Mode` set to `remote`, or a server address with no `Mode`),
  tool calls and their results go to that address and nowhere else. The token
  is kept in Claude Code's credential store and is sent only to that address.
  In local mode the address and the token are not used and nothing is sent
  there.
- The `cad-design` skill's scripts run only when asked. They read and write
  the model, picture and slicer files you name, and they start the PythonSCAD
  engine and your own slicer program on this machine.
- `skills/cad-design/scripts/install_pythonscad.sh` runs only when you run it.
  It installs build packages with Homebrew, fetches the PythonSCAD source and
  its submodules from GitHub, and builds in `~/.bambu-mcp/pythonscad`, about
  500 MB.

## Installing

Installing downloads Python packages from PyPI, and the `bambu-printer-manager`
library from GitHub. `pyproject.toml` declares both.
