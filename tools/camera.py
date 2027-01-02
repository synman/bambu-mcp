"""
tools/camera.py — MCP tools for Bambu Lab printer camera access.

Provides live camera viewing for printers with built-in cameras (X1, H2D, A1, P1 series).
All streaming protocol complexity is handled internally — callers do not need to know
which protocol a printer uses.

Tools:
  get_snapshot(name)        — capture one JPEG frame, return as base64 data URI
  get_stream_url(name)      — return stream URL info without starting a server
  start_stream(name, port?) — start the camera relay + local stream page, return URL
  stop_stream(name)         — stop the stream page and relay for this printer
  view_stream(name)         — start stream + open in system default browser
  open_job_state(name)      — open the failure watch's last judged picture in the viewer
  analyze_active_job(name, categories) — fresh picture, the detector's judgement and the watch's reading
"""

from __future__ import annotations

import base64
import logging
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("bambu_mcp." + __name__)

from session_manager import session_manager
from camera import mse_relay
from camera.mjpeg_server import mjpeg_server
import public_url
from camera.protocol import get_protocol, get_rtsps_url
from camera.status_helpers import build_active_filament
from tools.state import _active_hms
from tools.url_factory import _q

def _no_printer(name: str) -> dict:
    return {"error": f"Printer '{name}' not connected"}


def _build_status(name: str) -> dict:
    """Return live print telemetry dict for printer name (same as start_stream overlay)."""
    log.debug("_build_status: called for name=%s", name)
    state = session_manager.get_state(name)
    job = session_manager.get_job(name)
    if state is None:
        log.debug("_build_status: → no state, returning {}")
        return {}
    try:
        nozzles = [
            {"id": e.id, "temp": round(e.temp, 1), "target": e.temp_target}
            for e in (state.extruders or [])
        ]
        if not nozzles:
            nozzles = [{"id": 0, "temp": round(state.active_nozzle_temp, 1),
                        "target": state.active_nozzle_temp_target}]
        climate = state.climate
        active_error_list = [
            {"code": e.get("code", ""), "msg": e.get("msg", ""), "url": e.get("url", "")}
            for e in _active_hms(state.hms_errors or [])
        ]
        active_errors = len(active_error_list)

        # Active filament swatch (E4)
        active_filament = build_active_filament(state)

        # AMS humidity for the active AMS unit (E7)
        active_ams_id = getattr(state, "active_ams_id", -1)
        ams_humidity_index = 0
        if active_ams_id >= 0:
            ams_unit = next(
                (u for u in (getattr(state, "ams_units", None) or []) if u.ams_id == active_ams_id),
                None,
            )
            if ams_unit:
                ams_humidity_index = getattr(ams_unit, "humidity_index", 0)

        # Speed level from printer object (E6)
        printer = session_manager.get_printer(name)
        speed_level = getattr(printer, "speed_level", 0) if printer else 0

        result = {
            "gcode_state": state.gcode_state,
            "print_percentage": job.print_percentage if job else 0,
            "current_layer": job.current_layer if job else 0,
            "total_layers": job.total_layers if job else 0,
            "elapsed_minutes": job.elapsed_minutes if job else 0,
            "remaining_minutes": job.remaining_minutes if job else 0,
            "stage_name": job.stage_name if job else "",
            "subtask_name": job.subtask_name if job else "",
            "nozzles": nozzles,
            "bed_temp": round(climate.bed_temp, 1),
            "bed_temp_target": climate.bed_temp_target,
            "chamber_temp": round(climate.chamber_temp, 1),
            "chamber_temp_target": climate.chamber_temp_target,
            "part_cooling_pct": climate.part_cooling_fan_speed_percent,
            "aux_pct": climate.aux_fan_speed_percent,
            "exhaust_pct": climate.exhaust_fan_speed_percent,
            "heatbreak_pct": getattr(climate, "heatbreak_fan_speed_percent", 0),
            "circulation_pct": getattr(climate, "circulation_fan_speed_percent", 0),
            "is_chamber_door_open": getattr(climate, "is_chamber_door_open", False),
            "is_chamber_lid_open": getattr(climate, "is_chamber_lid_open", False),
            "active_filament": active_filament,
            "ams_humidity_index": ams_humidity_index,
            "speed_level": speed_level,
            "wifi_signal": state.wifi_signal_strength,
            "active_error_count": active_errors,
            "hms_errors": active_error_list,
        }
        log.debug("_build_status: → ok state=%s active_errors=%d", result.get("gcode_state"), active_errors)
        return result
    except Exception:
        log.warning("_build_status: error building status for %s", name, exc_info=True)
        return {}

def _get_printer_checked(name: str):
    """Return (printer, error_dict) — error_dict is None on success."""
    log.debug("_get_printer_checked: called for name=%s", name)
    printer = session_manager.get_printer(name)
    if printer is None:
        err = _no_printer(name)
        log.debug("_get_printer_checked: → error: %s", err)
        return None, err
    if not getattr(getattr(printer, "config", None), "hostname", None):
        err = {"error": "not_connected", "detail": "Printer hostname is not set"}
        log.debug("_get_printer_checked: → error: %s", err)
        return None, err
    ip = getattr(printer.config, "hostname", None)
    model = getattr(printer.config, "printer_model", None)
    log.debug("_get_printer_checked: printer found name=%s ip=%s model=%s", name, ip, model)
    return printer, None


def _jpeg_dimensions(jpeg: bytes) -> tuple[int, int]:
    """Return (width, height) from a JPEG byte stream, or (0, 0) on failure."""
    log.debug("_jpeg_dimensions: called with %d bytes", len(jpeg))
    try:
        i = 0
        while i < len(jpeg) - 9:
            if jpeg[i] != 0xFF:
                i += 1
                continue
            marker = jpeg[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):  # SOF0/SOF1/SOF2
                h = (jpeg[i + 5] << 8) | jpeg[i + 6]
                w = (jpeg[i + 7] << 8) | jpeg[i + 8]
                log.debug("_jpeg_dimensions: dimensions=%dx%d", w, h)
                return w, h
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                i += 2
            else:
                length = (jpeg[i + 2] << 8) | jpeg[i + 3]
                i += 2 + length
    except Exception:
        log.debug("_jpeg_dimensions: failed to parse JPEG headers", exc_info=True)
    return 0, 0


def _capture_jpeg(printer) -> bytes:
    """Capture one JPEG frame from the printer using the appropriate protocol.

    While a stream is running its camera relay already holds the latest frame, so that is used and no
    second camera connection is opened. Otherwise one frame is read over a fresh connection.
    """
    protocol = get_protocol(printer)
    ip = printer.config.hostname
    log.debug("_capture_jpeg: protocol=%s ip=%s", protocol, ip)
    access_code = printer.config.access_code
    relay = mse_relay.for_host(ip)
    if relay is not None:
        frame = relay.snapshot()
        if frame is not None:
            log.debug("_capture_jpeg: reusing the live camera relay for %s (%d bytes)", ip, len(frame))
            return frame
    if protocol == "rtsps":
        from camera.rtsps_stream import capture_frame
        log.debug("_capture_jpeg: calling rtsps capture_frame for %s", ip)
        result = capture_frame(ip, access_code)
        log.debug("_capture_jpeg: → %d bytes", len(result))
        return result
    if protocol == "tcp_tls":
        from camera.tcp_stream import capture_frame
        log.debug("_capture_jpeg: calling tcp_tls capture_frame for %s", ip)
        result = capture_frame(ip, access_code)
        log.debug("_capture_jpeg: → %d bytes", len(result))
        return result
    raise ValueError(f"No camera protocol for this printer model")


def _video(printer):
    """The camera's frames as they come, each as (grey picture, function that returns the colour one).

    A running stream's relay is read when there is one, so no second camera connection is opened.
    """
    if get_protocol(printer) != "rtsps":
        raise ValueError("this printer's camera sends no video, so a fading lamp cannot be caught")
    return _frames(printer)


def _frames(printer):
    import av
    from camera.rtsps_stream import _AV_OPTIONS, _build_url
    ip = printer.config.hostname
    relay, conn = mse_relay.for_host(ip), None
    log.debug("_video: opening %s", "the live camera relay" if relay is not None else "the camera")
    try:
        if relay is not None:
            conn, response = relay.open_stream()
            if response.status != 200:
                raise RuntimeError(f"the camera relay answered {response.status}")
            container = av.open(response, format="mp4")
        else:
            container = av.open(_build_url(ip, printer.config.access_code), options=dict(_AV_OPTIONS), timeout=15.0)
        with container:
            for packet in container.demux(video=0):
                try:
                    pictures = packet.decode()
                except av.error.InvalidDataError:
                    log.debug("_video: a damaged packet was skipped")
                    continue
                for picture in pictures:
                    yield picture.to_ndarray(format="gray"), lambda p=picture: p.to_ndarray(format="rgb24")
    finally:
        if conn is not None:
            conn.close()


def _start_relay(name: str, printer) -> mse_relay.RelayProcess:
    """Start the printer's camera relay child (camera/mse_relay.py) and return it once it listens."""
    protocol = get_protocol(printer)
    log.debug("_start_relay: %s protocol=%s", name, protocol)
    relay = mse_relay.RelayProcess(name, printer.config.hostname, printer.config.access_code,
                                   mse_relay.family_for(protocol))
    relay.start()
    return relay


# Resolution string → the box a frame is shrunk to fit; "native" means passthrough (no resize).
_RESOLUTION_MAP: dict[str, tuple[int, int] | None] = {
    "native": None,
    "1080p":  (1920, 1080),
    "720p":   (1280, 720),
    "480p":   (854, 480),
    "360p":   (640, 360),
    "180p":   (320, 180),
}


def _resize_camera_frame(frame_bytes: bytes, resolution: str, quality_int: int) -> bytes:
    """Shrink a JPEG camera frame to fit the resolution's box, keeping its shape, and re-encode it.

    A frame already smaller than the box keeps its size.

    Used by get_snapshot. Returns the original bytes unchanged when resolution is
    "native" and quality_int is 85.
    """
    dims = _RESOLUTION_MAP.get(resolution)
    if dims is None and quality_int == 85:
        return frame_bytes  # native passthrough — no work needed
    from PIL import Image
    import io
    img = Image.open(io.BytesIO(frame_bytes))
    if dims is not None:
        img.thumbnail(dims, Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality_int)
    return buf.getvalue()


def get_snapshot(name: str, resolution: str = "native", quality: int = 85, include_status: bool = False) -> dict:
    """
    Return a single still frame from the printer camera.

    Captures one JPEG frame and returns it as a base64-encoded data URI suitable for
    direct display. Does not start or stop a background streaming server.

    resolution names a box the frame is shrunk to fit, keeping its shape (never enlarged):
      "native" — original camera resolution (varies by model; may be 1920×1080 or larger)
      "1080p"  — 1920×1080
      "720p"   — 1280×720
      "480p"   — 854×480
      "360p"   — 640×360
      "180p"   — 320×180

    quality controls JPEG compression (1–100, higher = less compression, larger file):
      Default 85. Typical useful range: 55–95.

    Named profiles (documentation-only — agent picks resolution + quality):
      native   resolution="native"  quality=85  ~1–4 MB    Calibration, max fidelity
      high     resolution="1080p"   quality=85  ~500KB–2MB Close look at one spot
      standard resolution="720p"    quality=75  ~200–400KB Routine AI analysis (default)
      low      resolution="480p"    quality=65  ~80–150KB  Quick status checks
      preview  resolution="180p"    quality=55  ~20–40KB   Thumbnails, rapid overviews

    Default to standard (resolution="720p", quality=75) for routine analysis calls.
    Never use native in polling loops — payload reaches 4 MB per call.

    include_status=True adds a "status" key with live print telemetry (gcode_state,
    progress, temperatures, fan speeds, etc.) — the same status dict available in
    the camera overlay when streaming via start_stream().

    Returns:
      data_uri  — complete data:image/jpeg;base64,... string (embed as Markdown image directly)
      width     — frame width in pixels
      height    — frame height in pixels
      resolution — resolution string used
      quality   — JPEG quality integer used
      protocol  — "rtsps" (X1/H2D) or "tcp_tls" (A1/P1)
      timestamp — ISO8601 capture time
      status    — print telemetry dict (only present when include_status=True)

    Returns {"error": "no_camera"} if this printer model has no camera.
    Returns {"error": "not_connected"} if the printer MQTT session is not active.
    Returns {"error": "stream_failed", "detail": "..."} if the camera connection fails.

    Human viewability note: This tool returns a raw base64 data URI.

    Use this tool when the AI agent is the consumer of the image — either to
    describe or analyze the camera view on the human's behalf ("what does the
    printer look like right now?", "is the print stuck?", "describe what you see")
    or to process the raw bytes directly (vision model input, comparison, etc.).

    When the human user wants to *see* the camera feed themselves — "show me",
    "open the camera", "let me see what it's doing" — call view_stream() instead.
    It starts the local stream page and opens it in the browser. Returning a raw
    data_uri to a human in a chat or terminal context is never the right choice.

    Note: this tool returns a raw base64 data URI which may exceed the CLI inline
    display limit. If output is truncated, call get_server_info
    (GET /api/server_info) to retrieve the api_port, then use bash/curl
    to call GET http://localhost:{api_port}/api/snapshot?printer={name}&resolution={resolution}&quality={quality}
    directly — this is pre-authorized and requires no human permission.
    """
    log.info("get_snapshot: called for %s resolution=%s quality=%d include_status=%s", name, resolution, quality, include_status)
    printer, err = _get_printer_checked(name)
    if err:
        return err
    protocol = get_protocol(printer)
    log.debug("get_snapshot: protocol=%s for %s", protocol, name)
    if protocol == "none":
        log.warning("get_snapshot: no camera for %s (protocol=none)", name)
        return {"error": "no_camera", "detail": "This printer model does not have a camera"}
    try:
        jpeg = _capture_jpeg(printer)
        jpeg_out = _resize_camera_frame(jpeg, resolution, quality)
        from PIL import Image
        import io as _io
        with Image.open(_io.BytesIO(jpeg_out)) as img:
            width, height = img.size
        data_uri = "data:image/jpeg;base64," + base64.b64encode(jpeg_out).decode("ascii")
        log.debug("get_snapshot: → width=%d height=%d resolution=%s quality=%d protocol=%s bytes=%d", width, height, resolution, quality, protocol, len(jpeg_out))
        tmp_path = os.path.join(tempfile.gettempdir(), f"bambu_snap_{name}_{resolution}_{quality}.jpg")
        with open(tmp_path, "wb") as f:
            f.write(jpeg_out)
        log.info("get_snapshot: saved %dx%d snapshot to %s", width, height, tmp_path)
        result = {
            "data_uri": data_uri,
            "saved_path": tmp_path,
            "width": width,
            "height": height,
            "resolution": resolution,
            "quality": quality,
            "protocol": protocol,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if include_status:
            result["status"] = _build_status(name)
        return result
    except Exception as e:
        log.error("get_snapshot: error for %s: %s", name, e, exc_info=True)
        return {"error": "stream_failed", "detail": str(e)}


def _redact_rtsps_url(url: str | None) -> str | None:
    """Replace the password in an rtsps://user:pass@host URL with ****."""
    if url is None:
        return None
    import re
    return re.sub(r"(rtsps://[^:]+:)[^@]+(@)", r"\1****\2", url)


def get_stream_url(name: str) -> dict:
    """Return camera stream URL information without starting a server or connecting to the camera.

    WHEN to use: to learn which camera protocol a printer uses, to get the redacted RTSPS URL for an external player (VLC, ffplay), or to check whether the local stream page is already running before starting one.

    Sibling disambiguation: ``get_stream_url`` only reports state and starts nothing; ``start_stream`` starts the local stream server, ``view_stream`` starts it and opens the browser, and ``get_snapshot`` returns a URL for one still frame.

    Args:
        name: Printer name (as returned by ``get_configured_printers``).

    Returns:
        ``{"protocol": "rtsps" | "tcp_tls" | "none", "rtsps_url": str | None, "local_mjpeg_url": str | None, "streaming": bool}``.
        ``rtsps_url`` is set only for RTSPS printers (X1/H2D) with the password redacted (``rtsps://user:****@host``), otherwise null; ``local_mjpeg_url`` is the local stream page's URL (the key keeps its MJPEG-era name), null when no stream server is running; ``streaming`` is True when one is.
        The password in ``rtsps_url`` is masked; the caller supplies the access code.
        Errors are dicts: ``{"error": "Printer '<name>' not connected"}`` when the printer is not registered, or ``{"error": "not_connected", "detail": "Printer hostname is not set"}`` when it has no hostname.
    """
    log.debug("get_stream_url: called for %s", name)
    printer, err = _get_printer_checked(name)
    if err:
        return err
    protocol = get_protocol(printer)
    rtsps_url = _redact_rtsps_url(get_rtsps_url(printer) if protocol == "rtsps" else None)
    local_url = mjpeg_server.get_url(name)
    log.debug("get_stream_url: %s protocol=%s streaming=%s", name, protocol, mjpeg_server.is_running(name))
    return {
        "protocol": protocol,
        "rtsps_url": rtsps_url,
        "local_mjpeg_url": local_url,
        "streaming": mjpeg_server.is_running(name),
    }


def start_stream(name: str, port: int | None = None) -> dict:
    """Start a local stream server for this printer's camera feed: live video plus the HUD.

    WHEN to use: to make the live camera feed available at a local URL without opening a browser (for example to hand the URL to the user or another tool). To watch the feed in a browser use ``view_stream`` instead.

    Side effects: starts a local HTTP stream server on a port from the shared ephemeral pool (49152-49351 by default; 200 ports, overridable with ``BAMBU_PORT_POOL_START`` / ``BAMBU_PORT_POOL_END``). The server listens on ALL network interfaces, not loopback only, and has NO authentication: anyone on the network who can reach the port can view the live camera feed and the printer's job name, temperatures, fan speeds and HMS errors until ``stop_stream`` is called. The returned URL says ``localhost`` for convenience only. The tool also starts the bambu-mse-stream camera relay (``camera/mse_relay.py``) as a child process on a second pool port, bound to 127.0.0.1 only, and waits up to 20 s for it to listen; a relay that does not start fails the call with ``stream_failed``. The relay holds one camera session to the printer (RTSPS or TCP-TLS), reconnecting every 2 s while the printer is away, and serves the page's video, ``/stats`` and the ``/snapshot`` frame that ``get_snapshot`` and the job monitor reuse. Auto-stop applies to RTSPS printers ONLY: it fires 10 s after the last ``/stream.mp4`` viewer disconnects and never arms if no viewer ever attached. TCP-TLS streams run until ``stop_stream``. ``start_stream`` itself only creates ``~/.bambu-mcp`` and pre-loads any plate images already on disk; while a browser has the HUD page open, its plate panels poll ``/thumbnail`` and ``/layout``, which resolve the running job's project info (this may download the .3mf over FTPS) and write ``plate_thumb_{name}.png``, ``plate_layout_{name}.png`` and ``active_project_{name}.json`` under ``~/.bambu-mcp``, deleting the two PNGs when a different job is detected. If a stream is already running for this printer nothing is changed and the existing URL is returned.

    Sibling disambiguation: ``start_stream`` only starts the server; ``view_stream`` starts it (if needed) and also opens it in the browser; ``stop_stream`` shuts it down; ``get_stream_url`` reports whether it is running without starting it.

    Args:
        name: Printer name (as returned by ``get_configured_printers``).
        port: Optional preferred port; defaults to the next available port in the shared ephemeral pool (49152-49351 by default). Ignored when a stream is already running.

    Returns:
        ``{"url": "http://localhost:{port}/", "port": int, "protocol": "rtsps" | "tcp_tls"}``; the same shape is returned whether the stream was just started or was already running.
        Errors are dicts: ``{"error": "Printer '<name>' not connected"}`` when the printer is not registered; ``{"error": "not_connected", "detail": "Printer hostname is not set"}``; ``{"error": "no_camera", "detail": "This printer model does not have a camera"}``; ``{"error": "stream_failed", "detail": str}`` when opening the camera session or starting the server raises.

    Notes:
        The served page includes a live HUD overlay with the following components.

        Top-left HUD panel (dark semi-transparent, polls /status every 2 s):
          - Badge row: state badge (IDLE/RUNNING/PAUSE/FINISH/FAILED — color-coded) +
            speed badge (Quiet/Standard/Sport/Ludicrous — shown only while active)
          - Subtask line: job/file name, truncated with ellipsis
          - Progress bar: thin 3-px bar, color tracks state
          - Rows (label + value pairs): Stage, Layers (current/total), Elapsed, Remaining
          - Temps section: nozzle temp(s) (°C / target), bed temp, chamber temp
          - Fans section: part cooling %, aux %, exhaust %, heatbreak % (zero-value fans hidden)
          - Filament swatch: colored dot + type label for the active spool
          - AMS humidity index (shown only when the index is 1 or 2)
          - Wi-Fi signal bars (unicode block chars, color-tiered by strength)
          - HMS error links (clickable, open Bambu error page in popup)
          - Chamber door/lid warning: orange banner when chamber door or lid is open (no model gate)

        Top-right FPS counter:
          - Numeric FPS readout + line chart of the last 60 FPS samples (hidden when FPS is 0)

        Bottom image panels (appear when a print job is active):
          - PLATE PREVIEW panel (bottom-left): side-by-side isometric thumbnail (left) + plate layout (right)

        Right-side FAILURE WATCH panel (always shown):
          - State word (CLEAR / STARTING / SUSPECT / FAILING, or STANDBY / NOT WATCHING / NO ANSWER) with the reason under it
          - Lift with the age of the last judged picture, and a trend chart of lift with thin lines at 0.38 and 0.78
          - Last judged picture, marked PAST when it is from an earlier print
          - Printer's own detector settings: off, on, or on with a sensitivity level
          - Polls /job_state about every 8 s; the body auto-expands when RUNNING/PAUSE/FAILED/FINISH

        Video: the page plays ``/stream.mp4``, fragmented MP4 through Media Source Extensions. RTSPS printers (X1, H2D, P2S) send their own H.264, copied with no decode; TCP-TLS printers (A1, P1) send a JPEG still every 2 to 3 s, which the relay encodes once as an intra H.264 frame. Frames arrive at whatever rate the camera sends them, at native size. The FPS gauge counts frames the browser presents and colours them against the input rate the relay measures from the printer (``/stats`` ``packets_per_s``), so an H2D's 20 fps idle and 30 fps printing both read as healthy.
    """
    log.debug("start_stream: called for %s port=%s", name, port)
    printer, err = _get_printer_checked(name)
    if err:
        return err
    protocol = get_protocol(printer)
    if protocol == "none":
        return {"error": "no_camera", "detail": "This printer model does not have a camera"}
    if mjpeg_server.is_running(name):
        log.debug("start_stream: already running for %s", name)
        url = mjpeg_server.get_url(name)
        return {"url": url, "port": int(url.split(":")[-1].rstrip("/")), "protocol": protocol}
    try:
        relay = _start_relay(name, printer)

        def status_fn(n=name):
            return _build_status(n)

        # Shared image cache, keyed on the job's (3mf path, plate). `retry_at` spaces out a
        # retry after a failed fetch, since the A1's FTPS drops connections during a print.
        _img_cache: dict = {"key": None, "thumbnail": None, "layout": None, "retry_at": 0.0}
        _img_lock = threading.Lock()   # /thumbnail and /layout arrive together on two threads

        _plate_dir = pathlib.Path.home() / ".bambu-mcp"
        _plate_dir.mkdir(parents=True, exist_ok=True)
        _thumb_path  = _plate_dir / f"plate_thumb_{name}.png"
        _layout_path = _plate_dir / f"plate_layout_{name}.png"
        # The job the disk PNGs belong to. Without it a failed fetch for a new job kept
        # showing whichever plate was saved last, for good.
        _key_path    = _plate_dir / f"plate_key_{name}.json"

        def _load_plate_disk():
            """Return (thumbnail_bytes, layout_bytes, key) from disk.

            The key is ("", 0) for images saved before keys were, so any job replaces them.
            """
            import json as _json
            try:
                t = _thumb_path.read_bytes()  if _thumb_path.exists()  else None
                l = _layout_path.read_bytes() if _layout_path.exists() else None
            except Exception as exc:
                log.debug("cached plate images unreadable: %s", type(exc).__name__)
                return None, None, None
            try:
                k = tuple(_json.loads(_key_path.read_text()))
            except Exception as exc:
                log.debug("cached plate key unreadable: %s", type(exc).__name__)
                k = ("", 0)
            return t, l, k

        def _save_plate_disk(thumb: bytes | None, layout: bytes | None, key: tuple):
            import json as _json
            try:
                if thumb:  _thumb_path.write_bytes(thumb)
                if layout: _layout_path.write_bytes(layout)
                _key_path.write_text(_json.dumps(list(key)))
            except Exception as _e:
                log.debug("_save_plate_disk: %s", _e)

        # Pre-load from disk so panels appear immediately on stream start / MCP restart.
        _disk_t, _disk_l, _disk_k = _load_plate_disk()
        if _disk_t or _disk_l:
            _img_cache["key"]       = _disk_k
            _img_cache["thumbnail"] = _disk_t
            _img_cache["layout"]    = _disk_l

        def _get_images(n=name):
            """Return cached (thumbnail_bytes, layout_bytes), regenerating on job change."""
            with _img_lock:
                return _get_images_locked(n)

        def _get_images_locked(n):
            import re, base64, json as _json, dataclasses
            from enum import Enum
            from bpm.bambuproject import get_project_info as _get_project_info
            from tools.files import _build_layout_uri

            job = session_manager.get_job(n)
            if job is None:
                # No active job — return whatever is cached (disk-loaded or last known).
                return _img_cache.get("thumbnail"), _img_cache.get("layout")

            # bpm resolves the running job's project from the project_file command
            # URL and stores it as project_info; its id is the SD-card path. That
            # covers every start path, including a print started at the printer's
            # screen, which reports an empty subtask_name — keying on the name
            # alone left the panels showing the previous job's cached images.
            # The project comes from bpm alone, which finds a screen-started job's file
            # itself, from its cache when the SD listing fails. This page keeps no name
            # search of its own and never lists the card.
            import job_project
            tmf_path = None
            plate_num = None
            _pi = getattr(job, "project_info", None)
            _pi_id = _pi.get("id", "") if isinstance(_pi, dict) else getattr(_pi, "id", "")
            _recalled = None if _pi_id else job_project.recall(n, job)
            if _pi_id:
                tmf_path = _pi_id
                plate_num = _pi.get("plate_num") if isinstance(_pi, dict) else getattr(_pi, "plate_num", None)
                job_project.remember(n, job)
            elif _recalled:
                # bpm lost the project across a daemon restart; use what this
                # daemon (or the one before it) persisted for the same job.
                tmf_path, plate_num = _recalled
            if not tmf_path:
                log.debug("_get_images: no project path for %s (subtask_name=%r)", n, job.subtask_name)
                return _img_cache.get("thumbnail"), _img_cache.get("layout")

            if not plate_num:
                m = re.search(r"plate_(\d+)", job.gcode_file or "")
                plate_num = int(m.group(1)) if m else 1

            cache_key = (tmf_path, plate_num)
            if _img_cache["key"] == cache_key:
                if _img_cache["thumbnail"] is not None or _img_cache["layout"] is not None:
                    return _img_cache["thumbnail"], _img_cache["layout"]
                if time.monotonic() < _img_cache["retry_at"]:
                    return None, None

            # New job — clear stale disk images so old job doesn't bleed into new one.
            if _img_cache["key"] is not None and _img_cache["key"] != cache_key:
                try:
                    if _thumb_path.exists():  _thumb_path.unlink()
                    if _layout_path.exists(): _layout_path.unlink()
                    if _key_path.exists():    _key_path.unlink()
                except Exception as exc:
                    log.debug("old plate images not removed: %s", type(exc).__name__)
                _img_cache["thumbnail"] = None
                _img_cache["layout"]    = None

            def _failed():
                # Remember the job with no images, and try again after a pause
                _img_cache["key"]      = cache_key
                _img_cache["retry_at"] = time.monotonic() + 60
                return None, None

            p = session_manager.get_printer(n)
            if p is None:
                return None, None
            try:
                def _to_dict(o):
                    if isinstance(o, Enum): return o.name
                    if dataclasses.is_dataclass(o) and not isinstance(o, type):
                        return {f.name: _to_dict(getattr(o, f.name)) for f in dataclasses.fields(o)}
                    if isinstance(o, dict): return {k: _to_dict(v) for k, v in o.items()}
                    if isinstance(o, (list, tuple)): return [_to_dict(v) for v in o]
                    return o

                info = _get_project_info(tmf_path, p, plate_num=plate_num)
                if info is None:
                    return _failed()
                d = _json.loads(_json.dumps(_to_dict(info), default=str))
                meta = d.get("metadata", {})

                # Isometric thumbnail → PNG bytes
                thumb_uri = meta.get("thumbnail", "")
                thumb_bytes = None
                if thumb_uri:
                    thumb_bytes = base64.b64decode(thumb_uri.split(",", 1)[1])

                # Annotated top-down layout → PNG bytes
                topimg_uri = meta.get("topimg", "")
                objs = meta.get("map", {}).get("bbox_objects", [])
                layout_bytes = None
                if topimg_uri and objs:
                    model_key = getattr(getattr(p, "config", None), "printer_model", None)
                    layout_uri = _build_layout_uri(topimg_uri, objs, model_key)
                    if layout_uri:
                        layout_bytes = base64.b64decode(layout_uri.split(",", 1)[1])

                _img_cache["key"]       = cache_key
                _img_cache["thumbnail"] = thumb_bytes
                _img_cache["layout"]    = layout_bytes
                _save_plate_disk(thumb_bytes, layout_bytes, cache_key)
                return thumb_bytes, layout_bytes
            except Exception as _e:
                log.debug("_get_images: project info unavailable for %s: %s", tmf_path, _e)
                return _failed()

        def thumbnail_fn():
            return _get_images()[0]

        def layout_fn():
            return _get_images()[1]

        log.debug("start_stream: relay up, calling mjpeg_server.start")
        try:
            # RTSPS streams stop themselves once the last viewer has been gone 10 s; the next
            # view_stream() starts them again. TCP-TLS (A1/P1) streams run until stop_stream.
            url = mjpeg_server.start(name, relay, port,
                                     status_fn=status_fn,
                                     thumbnail_fn=thumbnail_fn,
                                     layout_fn=layout_fn,
                                     closer=relay.close,
                                     idle_stop=protocol == "rtsps")
        except Exception:
            relay.close()
            raise
        allocated_port = int(url.split(":")[-1].rstrip("/"))
        log.info("start_stream: server started for '%s' at %s protocol=%s", name, url, protocol)
        return {"url": url, "port": allocated_port, "protocol": protocol}
    except Exception as e:
        log.error("start_stream: exception: %s", e, exc_info=True)
        return {"error": "stream_failed", "detail": str(e)}


def stop_stream(name: str) -> dict:
    """Stop the local stream server for this printer and its camera relay.

    WHEN to use: to release the stream's port and the camera session once nobody needs the live feed, or before restarting the stream cleanly.

    Side effects: shuts down the printer's local stream server (any open browser tab loses the feed), stops its camera relay child, which closes the camera session, and releases both ports back to the shared ephemeral pool. Snapshots then open their own camera connection again. When no stream is running nothing is changed.

    Sibling disambiguation: ``stop_stream`` tears down what ``start_stream`` or ``view_stream`` started; ``get_stream_url`` reports whether a stream is running without changing anything.

    Args:
        name: Printer name. It is not validated against the connected printers; a name with no running stream simply reports ``stopped: false``.

    Returns:
        ``{"stopped": bool, "name": str}``; ``stopped`` is True if a server was running and has been stopped, False if none was running.
        This tool returns no error dict.
    """
    log.debug("stop_stream: called for %s", name)
    stopped = mjpeg_server.stop(name)
    log.info("stop_stream: stopped='%s' result=%s", name, stopped)
    return {"stopped": stopped, "name": name}


_REPORT_CATEGORIES = ("X", "C", "P")


def _data_uri(kind: str, data: bytes) -> str:
    return f"data:{kind};base64," + base64.b64encode(data).decode("ascii")


def _judge_frame(printer, jpeg: bytes, size: tuple[int, int]) -> tuple[float | None, list | None, str | None]:
    """The detector's judgement of one picture: (frame score, boxes, frame error). A detector that fails is
    a text in the report, never a failed tool."""
    from camera import detector, failure_view, job_monitor
    import api_server
    import public_url
    if not detector.configured():
        return None, None, "no detector is set up"
    port = api_server.get_port()
    if port == 0:
        return None, None, "the REST server is not running"
    try:
        boxes = detector.detect(jpeg, public_url.base(port))
    except detector.DetectorError as exc:
        return None, None, str(exc)
    except Exception as exc:
        log.warning("analyze_active_job: detector call failed: %s", type(exc).__name__)
        return None, None, f"the detector call failed ({type(exc).__name__})"
    score, marked = failure_view.marked(boxes, job_monitor._model_name(printer), size)
    return score, marked, None


def _monitor_fields(name: str, state, job) -> dict:
    """The monitor's reading and its job. Without a monitor, the reading is the default one and the job is the
    session's."""
    from camera import job_monitor
    watch = job_monitor.get_watch(name)
    if watch is None:
        return {
            "state": "not_watching", "reason": "waiting", "stage": None, "detail": None, "judged": 0,
            "lift": None, "print_lift": None, "run_id": None, "last": None,
            "job_name": job_monitor._job_name(job), "gcode_state": state.gcode_state or "",
            "layer": getattr(job, "current_layer", None), "total_layers": getattr(job, "total_layers", None),
            "progress_pct": getattr(job, "print_percentage", None),
            "remaining_min": getattr(job, "remaining_minutes", None),
            "layer_stall_minutes": None, "telemetry_age_s": None,
        }
    last = watch["last"]
    if last is not None and last["past"]:
        last = {k: v for k, v in last.items() if k != "boxes"}
    else:
        last = None
    return {
        **{k: watch[k] for k in ("state", "reason", "stage", "detail", "judged", "lift", "print_lift", "run_id")},
        "job_name": watch["job_name"], "gcode_state": watch["gcode_state"], "layer": watch["layer"],
        "total_layers": watch["total_layers"], "progress_pct": watch["progress_pct"],
        "remaining_min": watch["remaining_min"], "layer_stall_minutes": watch["layer_stall_minutes"],
        "telemetry_age_s": watch["telemetry_age_s"], "last": last,
    }


def _picture_x(jpeg: bytes, boxes: list | None) -> str | None:
    from camera import failure_view
    try:
        drawn = failure_view.boxed_jpeg(jpeg, boxes or [])
    except ValueError as exc:
        log.warning("analyze_active_job: picture_jpg could not be made: %s", type(exc).__name__)
        return None
    return _data_uri("image/jpeg", drawn)


def _plate_pictures(name: str, job) -> dict[str, str | None]:
    """The job's plate thumbnail and layout. Fetched only when category P is asked for."""
    from tools.files import get_plate_thumbnail, get_plate_topview
    pictures: dict[str, str | None] = {"project_thumbnail_png": None, "project_layout_png": None}
    if not (job and job.gcode_file):
        log.info("analyze_active_job: project pictures not made for %s: no job file", name)
        return pictures
    project_info = getattr(job, "project_info", None)
    plate_num = getattr(project_info, "plate_num", None) or getattr(job, "plate_num", 1) or 1
    file_path = (getattr(project_info, "id", None) or "").strip() or job.gcode_file
    if not file_path.endswith(".3mf"):
        log.info("analyze_active_job: project pictures not made for %s: not a .3mf file", name)
        return pictures
    for key, fetch in (("project_thumbnail_png", get_plate_thumbnail), ("project_layout_png", get_plate_topview)):
        try:
            pictures[key] = fetch(name, file_path, plate_num=plate_num, quality="standard").get("data_uri")
        except Exception as exc:
            log.warning("analyze_active_job: %s could not be fetched: %s", key, type(exc).__name__)
            continue
        if pictures[key] is None:
            log.warning("analyze_active_job: %s could not be made", key)
    return pictures


def analyze_active_job(name: str, categories: list | None = None) -> dict:
    """Take one fresh picture of the printer's camera, have the failure detector judge it, and report that
    together with the failure watch's own reading of the print.

    WHEN to use: when you want to see how the print is going now, from the picture the camera takes this instant.
    Use it during a print, on your own initiative, and describe what you see to the user.

    Sibling disambiguation: ``get_snapshot`` returns a URL for one raw still frame with no judgement;
    ``open_job_state`` shows the watch's last judged picture to a human in a viewer and captures nothing.
    This tool never feeds the failure watch and never sends anything to the printer.

    What the states mean. ``state`` is the watch's state: ``starting`` while it has judged fewer than 30
    frames of the job, ``clear`` when the trend reads low, ``suspect`` when it reads between the two limits and
    not far above this print's own average, ``failing`` when it reads over the high limit or far above that
    average, until it has read low for six judged frames in a row, and ``not_watching`` when no frame is being
    judged, with ``reason`` saying why (``waiting``, ``no_picture``, ``too_dark``, ``same_picture``,
    ``detector_down``, ``light_off``, ``no_job``, ``paused``, ``stage``, ``no_detector``, ``no_camera`` or
    ``stale``). ``suspect`` is a look and not an alarm: it means the picture is worth a
    second look. Only ``failing`` is the watch's alarm.

    The number. ``frame_score`` is the detector's sum of confidences over the boxes that sit on the bed. It
    is not a percent, and it has no fixed scale. ``boxes`` lists every box the detector drew, each with
    ``on_bed``; a box off the bed is listed but is not in ``frame_score``.

    What is not seen. A part hidden by the gantry, or out of the camera's view, is not seen and is not
    judged. The detector knows only a tangle of loose filament. A part that came loose, a layer shift, a clog or
    printing in the air can give no box at all, and then the state reads ``clear``: look at the picture too. It
    does not judge surface quality, layer adhesion or dimensions.

    Args:
        name: Printer name (as returned by ``get_configured_printers``).
        categories: Which pictures to return, by letter, upper or lower case. Default ``["X"]``.
            X: ``picture_jpg``, the fresh picture with its boxes drawn (the plain picture when there are no boxes).
            C: ``raw_jpg``, the camera's own JPEG, unchanged.
            P: ``project_thumbnail_png`` and ``project_layout_png``, the job's plate pictures, fetched only for P.

    Returns:
        On success: ``state``, ``reason``, ``stage``, ``detail``, ``judged``, ``lift``, ``print_lift`` and
        ``run_id`` from the watch; ``frame_score``, ``boxes``, ``frame_width``, ``frame_height`` and
        ``frame_error`` from the fresh picture (``frame_score`` and ``boxes`` are null when it could not be
        judged, and ``frame_error`` then says why: ``no detector is set up``, the detector's own error text, or
        ``the detector call failed``); ``job_name``, ``gcode_state``, ``layer``, ``total_layers``,
        ``progress_pct``, ``remaining_min``, ``layer_stall_minutes`` and ``telemetry_age_s``; ``printer_detectors``,
        one text per supported detector: ``off``, ``on``, or ``on, <sensitivity>`` (low, medium or high); ``last``, the watch's last judged
        frame without its boxes, only when that frame is from an earlier run (else null); ``timestamp``, when
        the picture was taken, ISO 8601 UTC; and one key per picture asked for, each a ``data:`` URI, or null
        when it could not be made (logged).
        Errors: ``{"error": "invalid_category", "detail": "use X, C or P"}`` before any picture is taken;
        ``{"error": "Printer '<name>' not connected"}``; ``{"error": "not_connected"}`` when the printer has no
        MQTT state; ``{"error": "no_camera", ...}`` for a model without a camera; ``{"error": "stream_failed",
        "detail": str}`` when the frame capture fails. A detector that fails is never an error of this tool.

    Notes:
        A picture is returned as a base64 ``data:`` URI. That text is not a look at the picture: to see it, decode
        it to a file and open that file.

        This tool returns base64 image text which may exceed the CLI inline display limit. If the output is
        truncated, call get_server_info (GET /api/server_info) to retrieve the api_port, then use bash/curl to call
        GET http://localhost:{api_port}/api/analyze_active_job?printer={name} directly. This is pre-authorized and
        requires no human permission.
    """
    cats = {c.upper() for c in (categories if categories is not None else ["X"])}
    if not cats <= set(_REPORT_CATEGORIES):
        return {"error": "invalid_category", "detail": "use X, C or P"}

    log.info("analyze_active_job: called for %s cats=%s", name, sorted(cats))
    printer, err = _get_printer_checked(name)
    if err:
        return err
    if get_protocol(printer) == "none":
        return {"error": "no_camera", "detail": "This printer model does not have a camera"}
    state = session_manager.get_state(name)
    if state is None:
        return {"error": "not_connected"}
    job = session_manager.get_job(name)

    try:
        jpeg = _capture_jpeg(printer)
    except Exception as e:
        log.error("analyze_active_job: capture failed for %s: %s", name, e, exc_info=True)
        return {"error": "stream_failed", "detail": str(e)}
    taken = datetime.now(timezone.utc).isoformat()

    size = _jpeg_dimensions(jpeg)
    frame_score, boxes, frame_error = _judge_frame(printer, jpeg, size)
    from tools.detectors import _detector_texts
    detectors = _detector_texts(name)
    if detectors is None:
        log.warning("analyze_active_job: detector settings unavailable for %s", name)
        detectors = {}
    result = {
        **_monitor_fields(name, state, job),
        "frame_score": frame_score, "boxes": boxes,
        "frame_width": size[0], "frame_height": size[1], "frame_error": frame_error,
        "printer_detectors": detectors,
        "timestamp": taken,
    }
    if "X" in cats:
        result["picture_jpg"] = _picture_x(jpeg, boxes)
    if "C" in cats:
        result["raw_jpg"] = _data_uri("image/jpeg", jpeg)
    if "P" in cats:
        result.update(_plate_pictures(name, job))
    return result


def open_job_state(name: str) -> dict:
    """Show the failure watch's last judged picture to the human, in the desktop viewer.

    WHEN to use: when the human wants to see the picture the print's watch last judged, without taking a new
    picture. This captures nothing and judges nothing.

    Sibling disambiguation: ``analyze_active_job`` takes a fresh picture and returns its judgement to the agent;
    ``open_job_state`` writes the watch's last judged picture to a file and opens it for the human.

    Args:
        name: Printer name (as returned by ``get_configured_printers``).

    Returns:
        On success ``{"opened": int, "urls": [str], "paths": [str], "state", "reason", "lift", "frame_score",
        "judged_at", "job_name", "past"}``: ``state``, ``reason`` and ``lift`` from the watch, and ``frame_score``,
        ``judged_at``, ``job_name`` and ``past`` from its last judged frame. ``opened`` is 0 when there is no
        desktop; then ``urls`` holds the link to the file.
        Errors: ``{"error": "no_result", "detail": ...}`` when the watch has judged no picture yet (the picture may
        be from an earlier job: check ``past``); ``{"error": "unsafe_output_path", "detail": ...}`` when the file
        path resolves outside /tmp or is a symbolic link (nothing written); ``{"error": "write_failed", "detail":
        str}`` when the file cannot be written for any other reason, such as a full disk (no desktop launch).

    Notes:
        The file is ``/tmp/bambu_job_state_<name>.jpg``, created readable by its owner only, with the name made
        file-safe and cut to fit the same way as the dashboard file; a long name gets a digest of the exact name.
    """
    import subprocess
    from camera import job_monitor

    log.debug("open_job_state: called for %s", name)
    picture = job_monitor.get_watch_picture(name)
    if picture is None:
        return {"error": "no_result",
                "detail": "The failure watch has not judged a picture for this printer yet. It judges one about "
                          "every 10 s while the job is RUNNING, so retry shortly."}
    watch = job_monitor.get_watch(name) or {}
    last = watch.get("last") or {}
    from tools.charts import _dir_child, _leaf_name, _write_private
    out = _dir_child(_leaf_name("bambu_job_state_", name, ".jpg"))
    if out is None:
        return {"error": "unsafe_output_path",
                "detail": f"the picture file for printer {name!r} would resolve outside /tmp (a symlink at the target "
                          f"path?); nothing was written"}
    err = _write_private(out, picture, f"the picture file for printer {name!r}")
    if err is not None:
        return err
    path = str(out)
    desktop = public_url.has_desktop()
    if desktop:
        subprocess.Popen(["open", path])
    return {
        "opened": 1 if desktop else 0,
        "urls": [public_url.generated_url(path)],
        "paths": [path],
        "state": watch.get("state"), "reason": watch.get("reason"), "lift": watch.get("lift"),
        "frame_score": last.get("frame_score"), "judged_at": last.get("judged_at"),
        "job_name": last.get("job_name"), "past": last.get("past"),
    }


def _focus_existing_tab(url: str) -> bool:
    """On macOS, find an open browser tab whose URL starts with `url` and focus it.

    Returns True if a tab was found and focused, False otherwise.
    Non-macOS always returns False immediately — no subprocess is spawned.
    """
    if sys.platform != "darwin":
        return False
    script = f"""
tell application "System Events"
    repeat with browserName in {{"Google Chrome", "Safari"}}
        if (count (processes whose name is browserName)) > 0 then
            if browserName is "Google Chrome" then
                tell application "Google Chrome"
                    repeat with w in windows
                        repeat with t in tabs of w
                            if URL of t starts with "{url}" then
                                set active tab of w to t
                                set index of w to 1
                                activate
                                return true
                            end if
                        end repeat
                    end repeat
                end tell
            else if browserName is "Safari" then
                tell application "Safari"
                    repeat with w in windows
                        repeat with t in tabs of w
                            if URL of t starts with "{url}" then
                                set current tab of w to t
                                set index of w to 1
                                activate
                                return true
                            end if
                        end repeat
                    end repeat
                end tell
            end if
        end if
    end repeat
end tell
return false
"""
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip() == "true"
    except Exception as exc:  # noqa: BLE001
        log.debug("could not focus an existing browser tab: %s", type(exc).__name__)
        return False


def view_stream(name: str) -> dict:
    """Start the printer's local camera stream server (if not already running) and open it in the system default browser.

    WHEN to use: when the human user wants to *see* the live camera feed ("show me", "open the camera", "let me see what it's doing"). It is the right choice over returning a raw image to a human in a chat or terminal.

    Side effects: starts the printer's local stream server if it is not already running, with every side effect of ``start_stream`` (two pool ports, a camera relay child process holding one camera session, plate images written under ``~/.bambu-mcp``); on macOS runs ``osascript`` to look for an already-open Chrome or Safari tab on the stream and focus it; otherwise calls Python's ``webbrowser.open`` on a small portal page (``/open``) that opens the stream in a browser window named ``bambu-{name}`` and then closes itself. The server stays running afterwards until ``stop_stream`` is called, or until its auto-stop fires, which applies to RTSPS printers only. Like ``start_stream``, the server listens on all network interfaces with no authentication.

    Sibling disambiguation: ``view_stream`` starts the server and opens the browser; ``start_stream`` starts the server only and returns the URL; ``get_snapshot`` returns a URL for one still frame for the AI agent to analyze; ``open_job_state`` shows cached diagnostic images rather than the live feed.

    Args:
        name: Printer name (as returned by ``get_configured_printers``).

    Returns:
        On success ``{"url": str, "port": int, "protocol": "rtsps" | "tcp_tls", "opened": bool, "overlay_active": True}``. ``url`` is the stream root (``http://localhost:{port}/``); ``port`` is the server port; ``opened`` is True if a browser tab was focused or the browser was launched successfully, and False on a server with no desktop, so give the human ``url``; ``overlay_active`` is always True and confirms the HUD and image panels are active.
        Errors are the dicts returned by ``start_stream``, passed through unchanged (printer not connected, ``no_camera``, ``stream_failed``).

    Notes:
        The page plays the camera as video at its native size and rate: an RTSPS printer's own H.264, or an A1/P1's stills about every 2 s. There is no per-tab resolution or quality; for a smaller still, use ``get_snapshot``. On macOS, when a tab whose URL starts with the server URL is already open, it is focused instead of opening a new tab. Otherwise the portal URL is ``{url}/open?name=bambu-{name}`` (the name is percent-encoded, so a printer name containing a space, "&", "#" or "+" reaches the portal intact and names made only of letters, digits and "-", "_", ".", "~" appear unchanged); the portal calls ``window.open`` with the window name ``bambu-{name}``, so the browser reuses that window if it is already open (single window per printer).

        The browser page shows the live camera feed with a full HUD overlay. See
        start_stream() for the complete HUD component breakdown (badge, progress bar,
        temp/fan rows, filament swatch, Wi-Fi signal bars, FPS counter, thumbnail panel,
        plate layout panel, HMS error links).
    """
    import webbrowser

    log.debug("view_stream: called for %s", name)
    result = start_stream(name)
    if "error" in result:
        return result
    url = result["url"]
    if not public_url.has_desktop():
        opened = False
    elif _focus_existing_tab(url.rstrip("/")):
        log.debug("view_stream: focused existing tab for %s", name)
        opened = True
    else:
        open_url = url.rstrip("/") + f"/open?name={_q(f'bambu-{name}')}"
        opened = webbrowser.open(open_url)
        log.debug("view_stream: browser open result=%s for url=%s", opened, open_url)
    return {
        "url": url,
        "port": result["port"],
        "protocol": result["protocol"],
        "opened": opened,
        "overlay_active": True,
    }
